"""
TribunalPulse - LLM extraction layer.

Turns a raw scraped order into a clean, structured record using Azure OpenAI
(Azure AI Foundry). Uses Structured Outputs (json_schema) when the deployment
supports it and transparently falls back to JSON mode (json_object) otherwise.

A local fallback record is always available so a transient LLM failure can never
break the daily pipeline.
"""

from __future__ import annotations

import argparse
import json
import logging
from typing import Any, Dict, List, Optional

from openai import AzureOpenAI, BadRequestError

from config import BRAND_NAME, get_settings
from utils import LLMParseError, make_order_id, print_banner, setup_logging

logger = logging.getLogger("tribunalpulse.llm")

# Canonical schema for a parsed NCLT order.
ORDER_FIELDS: List[str] = [
    "case_number",
    "case_title",
    "bench",
    "order_date",
    "order_type",
    "parties",
    "summary",
    "key_directions",
    "next_listing_date",
    "status",
    "pdf_url",
]

# JSON Schema used for OpenAI Structured Outputs. All properties are required
# and additionalProperties is false, as mandated by strict structured outputs.
ORDER_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "case_number": {"type": "string", "description": "NCLT case/CP number, e.g. CP/12/2024."},
        "case_title": {"type": "string", "description": "Case title / parties short form."},
        "bench": {"type": "string", "description": "NCLT bench/court name."},
        "order_date": {"type": "string", "description": "Order date as shown, preferably ISO 8601."},
        "order_type": {
            "type": "string",
            "description": "Type of order, e.g. Admission, Hearing, Final, Interim.",
        },
        "parties": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Names of the parties involved.",
        },
        "summary": {"type": "string", "description": "One or two sentence neutral summary."},
        "key_directions": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Concise list of directions/outcomes ordered by the bench.",
        },
        "next_listing_date": {
            "type": "string",
            "description": "Next listing/hearing date for the case, if stated.",
        },
        "status": {
            "type": "string",
            "description": "Case status, e.g. Pending, Disposed, Reserved.",
        },
        "pdf_url": {"type": "string", "description": "URL of the order document, if any."},
    },
    "required": ORDER_FIELDS,
    "additionalProperties": False,
}

SYSTEM_PROMPT = f"""You are {BRAND_NAME}, an automated legal docket analyst for the \
National Company Law Tribunal (NCLT) in India.

Extract structured data from the supplied NCLT order listing row. Follow these rules:
- Never invent facts. If a field is absent from the source text, return an empty string or empty list.
- Preserve the case number and party names exactly as written.
- order_type must be one of the common NCLT order types if inferable, otherwise empty.
- summary must be neutral and no longer than two sentences.
- key_directions must contain only concrete directions/outcomes stated in the text.
- Return JSON matching the provided schema, and nothing else."""


def _raw_get(raw: Any, key: str) -> str:
    """Read a field from a RawOrder dataclass or a plain dict."""
    if isinstance(raw, dict):
        value = raw.get(key)
    else:
        value = getattr(raw, key, None)
    return str(value).strip() if value else ""


def _as_str(value: Any) -> str:
    """Coerce an arbitrary LLM value into a clean string."""
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        return "; ".join(str(item).strip() for item in value if str(item).strip())
    return str(value).strip()


def _as_list(value: Any) -> List[str]:
    """Coerce an arbitrary LLM value into a list of non-empty strings."""
    if value is None:
        return []
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]
    text = str(value).strip()
    return [text] if text else []


def normalize_record(data: Dict[str, Any], raw: Any = None) -> Dict[str, Any]:
    """
    Validate and normalise raw LLM JSON into the canonical record shape.

    Missing fields are back-filled from the scraped record so downstream code
    always receives a complete, typed dictionary.
    """
    if not isinstance(data, dict):
        data = {}

    record: Dict[str, Any] = {
        "case_number": _as_str(data.get("case_number")),
        "case_title": _as_str(data.get("case_title")),
        "bench": _as_str(data.get("bench")),
        "order_date": _as_str(data.get("order_date")),
        "order_type": _as_str(data.get("order_type")),
        "parties": _as_list(data.get("parties")),
        "summary": _as_str(data.get("summary")),
        "key_directions": _as_list(data.get("key_directions")),
        "next_listing_date": _as_str(data.get("next_listing_date")),
        "status": _as_str(data.get("status")),
        "pdf_url": _as_str(data.get("pdf_url")),
        "llm_parse_failed": False,
    }

    if raw is not None:
        record["case_number"] = record["case_number"] or _raw_get(raw, "case_no")
        record["case_title"] = record["case_title"] or _raw_get(raw, "title")
        record["bench"] = record["bench"] or _raw_get(raw, "bench")
        record["order_date"] = record["order_date"] or _raw_get(raw, "order_date")
        record["next_listing_date"] = record["next_listing_date"] or _raw_get(raw, "next_listing_date")
        record["status"] = record["status"] or _raw_get(raw, "status")
        record["pdf_url"] = record["pdf_url"] or _raw_get(raw, "pdf_url")

    return record


def fallback_record(raw: Any, reason: str = "") -> Dict[str, Any]:
    """Build a best-effort record directly from scraped data (no LLM)."""
    record: Dict[str, Any] = {
        "case_number": _raw_get(raw, "case_no"),
        "case_title": _raw_get(raw, "title"),
        "bench": _raw_get(raw, "bench"),
        "order_date": _raw_get(raw, "order_date"),
        "order_type": "",
        "parties": [],
        "summary": _raw_get(raw, "raw_text") or _raw_get(raw, "title"),
        "key_directions": [],
        "next_listing_date": _raw_get(raw, "next_listing_date"),
        "status": _raw_get(raw, "status"),
        "pdf_url": _raw_get(raw, "pdf_url"),
        "llm_parse_failed": True,
        "llm_error": reason,
    }
    record["_id"] = make_order_id(raw)
    return record


class OrderExtractor:
    """Azure OpenAI backed extractor for a single order record."""

    def __init__(self, settings=None) -> None:
        self.settings = settings or get_settings()
        self._client: Optional[AzureOpenAI] = None

    @property
    def client(self) -> AzureOpenAI:
        """Lazily construct the AzureOpenAI client."""
        if self._client is None:
            self._client = AzureOpenAI(
                api_key=self.settings.azure_api_key,
                azure_endpoint=self.settings.azure_endpoint,
                api_version=self.settings.azure_api_version,
            )
        return self._client

    def is_configured(self) -> bool:
        """True when all Azure OpenAI settings are present."""
        return not self.settings.missing_azure()

    def _build_user_prompt(self, raw: Any) -> str:
        """Render the scraped record into a compact prompt for the model."""
        if hasattr(raw, "to_text"):
            body = raw.to_text()
        elif isinstance(raw, dict):
            body = json.dumps(raw, ensure_ascii=False, indent=2)
        else:
            body = str(raw)
        return (
            "Extract the structured NCLT order record from the following listing data.\n\n"
            f"--- BEGIN SOURCE ---\n{body}\n--- END SOURCE ---"
        )

    def _call(self, messages: List[Dict[str, str]], structured: bool):
        """Call Azure OpenAI, using structured outputs when requested."""
        kwargs: Dict[str, Any] = {
            "model": self.settings.azure_deployment,
            "messages": messages,
            "temperature": 0.0,
        }
        if structured:
            kwargs["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": "nclt_order",
                    "schema": ORDER_SCHEMA,
                    "strict": True,
                },
            }
        else:
            kwargs["response_format"] = {"type": "json_object"}
        return self.client.chat.completions.create(**kwargs)

    def extract(self, raw: Any) -> Dict[str, Any]:
        """
        Run extraction for a single raw order and return a normalised record.

        Raises LLMParseError when the model output cannot be used.
        """
        if not self.is_configured():
            raise LLMParseError(
                "Azure OpenAI is not configured: " + ", ".join(self.settings.missing_azure())
            )

        messages = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": self._build_user_prompt(raw)},
        ]

        # Prefer strict structured outputs; fall back to JSON mode if the
        # deployment/API version does not support json_schema.
        try:
            response = self._call(messages, structured=True)
        except BadRequestError as exc:
            logger.warning("Structured outputs unsupported, using JSON mode: %s", exc)
            response = self._call(messages, structured=False)

        content = (response.choices[0].message.content or "").strip()
        if not content:
            raise LLMParseError("Azure OpenAI returned an empty response.")
        try:
            data = json.loads(content)
        except json.JSONDecodeError as exc:
            raise LLMParseError(f"Azure OpenAI returned invalid JSON: {exc}") from exc

        return normalize_record(data, raw)

    def parse_order(self, raw: Any, allow_fallback: bool = True) -> Dict[str, Any]:
        """
        Extract and attach the dedupe id. On failure, optionally fall back to a
        raw record instead of raising, keeping the pipeline alive.
        """
        try:
            record = self.extract(raw)
        except Exception as exc:  # noqa: BLE001 - we deliberately degrade gracefully
            logger.error("Azure OpenAI extraction failed: %s", exc)
            if not allow_fallback:
                raise
            record = fallback_record(raw, reason=str(exc))
        record["_id"] = make_order_id(raw)
        return record


# --------------------------------------------------------------------------- #
# Manual test entrypoint: python llm_parser.py --case-no ... --title ...
# --------------------------------------------------------------------------- #
def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="TribunalPulse Azure OpenAI extractor self-test")
    parser.add_argument("--case-no", default="CP/12/2024", help="Sample case number.")
    parser.add_argument("--title", default="Alpha Infra Pvt Ltd", help="Sample case title.")
    parser.add_argument("--bench", default="New Delhi Bench Court-II", help="Sample bench.")
    parser.add_argument("--date", default="2026-09-07", help="Sample order date.")
    parser.add_argument("--text", default="", help="Optional raw row text.")
    parser.add_argument("--log-level", default="DEBUG", help="Logging level.")
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    args = _build_parser().parse_args(argv)
    setup_logging(args.log_level)
    print_banner(["Module: llm_parser", f"Deployment: {get_settings().azure_deployment or '(unset)'}"])

    raw = {
        "case_no": args.case_no,
        "title": args.title,
        "bench": args.bench,
        "order_date": args.date,
        "raw_text": args.text or f"{args.case_no} | {args.title} | {args.bench} | {args.date}",
    }

    extractor = OrderExtractor()
    if not extractor.is_configured():
        logger.error("Azure OpenAI not configured. Missing: %s", ", ".join(get_settings().missing_azure()))
        return 1

    record = extractor.parse_order(raw)
    print(json.dumps(record, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
