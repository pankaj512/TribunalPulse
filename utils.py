"""
TribunalPulse - shared utilities.

Holds cross-cutting concerns so the feature modules stay focused:
  * branded logging configuration,
  * startup banner rendering,
  * local seen-orders store load/save (data/seen_orders.json),
  * a tenacity retry wrapper tuned for unstable government endpoints,
  * the project's exception hierarchy.
"""

from __future__ import annotations

import hashlib
import json
import logging
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional

import requests
from tenacity import (
    before_sleep_log,
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

from config import (
    BRAND_BANNER_WIDTH,
    BRAND_NAME,
    BRAND_TAGLINE,
    BRAND_VERSION,
    get_settings,
)


# --------------------------------------------------------------------------- #
# Exception hierarchy
# --------------------------------------------------------------------------- #
class TribunalPulseError(RuntimeError):
    """Base class for all TribunalPulse runtime errors."""


class ScraperUnavailableError(TribunalPulseError):
    """NCLT source returned an error, maintenance page, or an empty/unparseable listing."""


class LLMParseError(TribunalPulseError):
    """Azure OpenAI extraction failed or returned unusable content."""


class TelegramDispatchError(TribunalPulseError):
    """Telegram delivery failed for a reason the caller should surface."""


# --------------------------------------------------------------------------- #
# Logging
# --------------------------------------------------------------------------- #
_log = logging.getLogger("tribunalpulse")
LOG_FORMAT = f"[{BRAND_NAME}] [%(levelname)s] [%(name)s] %(message)s"


def setup_logging(level: str = "INFO", log_dir: Optional[Path] = None) -> logging.Logger:
    """
    Configure the TribunalPulse logger with a branded console handler and a
    daily file handler under data/logs/. Safe to call more than once.
    """
    logger = logging.getLogger("tribunalpulse")
    logger.setLevel(getattr(logging, str(level).upper(), logging.INFO))
    # Keep TribunalPulse output out of the root logger to avoid duplicate lines.
    logger.propagate = False

    # Reset handlers so repeated calls (e.g. in tests) do not duplicate output.
    for handler in list(logger.handlers):
        logger.removeHandler(handler)

    formatter = logging.Formatter(LOG_FORMAT, datefmt="%Y-%m-%d %H:%M:%S")

    stream = logging.StreamHandler(sys.stdout)
    stream.setFormatter(formatter)
    logger.addHandler(stream)

    # File logging is best-effort: a read-only FS should not crash the run.
    try:
        directory = Path(log_dir) if log_dir else get_settings().logs_dir
        directory.mkdir(parents=True, exist_ok=True)
        logfile = directory / f"tribunalpulse_{datetime.now():%Y-%m-%d}.log"
        file_handler = logging.FileHandler(logfile, encoding="utf-8")
        file_handler.setFormatter(formatter)
        logger.addHandler(file_handler)
    except OSError as exc:  # pragma: no cover - environment dependent
        logger.warning("File logging disabled: %s", exc)

    return logger


# --------------------------------------------------------------------------- #
# Startup banner
# --------------------------------------------------------------------------- #
def build_banner(extra_lines: Optional[list] = None) -> str:
    """Return the branded multi-line startup banner as a string."""
    separator = "=" * BRAND_BANNER_WIDTH
    lines = [
        separator,
        f"  {BRAND_NAME}  v{BRAND_VERSION}",
        f"  {BRAND_TAGLINE}",
        f"  Started: {datetime.now().isoformat(timespec='seconds')}",
    ]
    for extra in extra_lines or []:
        lines.append(f"  {extra}")
    lines.append(separator)
    return "\n".join(lines)


def print_banner(extra_lines: Optional[list] = None) -> None:
    """Print the branded banner to stdout and log a compact one-liner."""
    print(build_banner(extra_lines), flush=True)
    _log.info("%s v%s initialised.", BRAND_NAME, BRAND_VERSION)


# --------------------------------------------------------------------------- #
# Seen-orders store
# --------------------------------------------------------------------------- #
def _seen_store_path(path: Optional[Path] = None) -> Path:
    return Path(path) if path else get_settings().seen_store_path


def load_seen_orders(path: Optional[Path] = None) -> Dict[str, Any]:
    """
    Load the seen-orders ledger. Returns a mapping of order-id -> metadata.

    The on-disk format is {"brand": ..., "updated_at": ..., "orders": {...}}.
    A legacy plain mapping is also accepted, and any read error degrades to an
    empty store rather than crashing the run.
    """
    store_path = _seen_store_path(path)
    if not store_path.exists():
        return {}
    try:
        with store_path.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (json.JSONDecodeError, OSError) as exc:
        _log.warning("Could not read seen-orders store (%s): %s", store_path, exc)
        return {}

    if isinstance(data, dict) and isinstance(data.get("orders"), dict):
        return data["orders"]
    if isinstance(data, dict):
        return data
    return {}


def save_seen_orders(seen: Dict[str, Any], path: Optional[Path] = None) -> None:
    """Atomically persist the seen-orders ledger to disk."""
    store_path = _seen_store_path(path)
    store_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "brand": BRAND_NAME,
        "updated_at": datetime.now().isoformat(timespec="seconds"),
        "orders": seen,
    }
    temp_path = store_path.with_suffix(".tmp")
    with temp_path.open("w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2, ensure_ascii=False)
    temp_path.replace(store_path)


def _record_get(record: Any, key: str) -> Any:
    """Read a field from either a dict-like record or a dataclass instance."""
    if isinstance(record, dict):
        return record.get(key)
    return getattr(record, key, None)


def make_order_id(record: Any) -> str:
    """
    Build a stable deduplication id for an order.

    Prefers the document URL (most stable); otherwise hashes the identifying
    fields. Works with both dicts and objects such as scraper.RawOrder. A
    `stable_id` field, when present, takes precedence so enrichment (which may
    replace pdf_url with the real order document) does not change the identity.
    """
    stable_id = _record_get(record, "stable_id")
    pdf_url = _record_get(record, "pdf_url")
    if stable_id:
        basis = f"stable::{stable_id}"
    elif pdf_url:
        basis = f"pdf::{pdf_url}"
    else:
        parts = (
            _record_get(record, "case_no"),
            _record_get(record, "case_number"),
            _record_get(record, "order_date"),
            _record_get(record, "title"),
            _record_get(record, "case_title"),
        )
        basis = "|".join(str(part or "") for part in parts)
    return hashlib.sha256(basis.encode("utf-8")).hexdigest()[:20]


# --------------------------------------------------------------------------- #
# Retry wrapper for flaky government endpoints
# --------------------------------------------------------------------------- #
def govt_retry(max_attempts: int = 3, min_wait: float = 1.0, max_wait: float = 20.0):
    """
    Return a tenacity retry decorator for government-site HTTP calls.

    Retries network errors and ScraperUnavailableError with exponential backoff,
    logging each retry attempt at WARNING level.
    """
    return retry(
        reraise=True,
        stop=stop_after_attempt(max(1, int(max_attempts))),
        wait=wait_exponential(multiplier=min_wait, min=min_wait, max=max_wait),
        retry=retry_if_exception_type((requests.RequestException, ScraperUnavailableError)),
        before_sleep=before_sleep_log(_log, logging.WARNING),
    )
