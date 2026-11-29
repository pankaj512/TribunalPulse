"""
TribunalPulse - configuration layer.

Centralises every tunable value for the MVP:
  * brand identity constants (single source of truth for all output),
  * environment loading via python-dotenv,
  * strict validation helpers so callers can fail fast with clear messages.

Nothing in this module imports other TribunalPulse modules, which keeps it safe
to import from anywhere (and avoids circular imports).
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import date
from functools import lru_cache
from pathlib import Path
from typing import List

from dotenv import load_dotenv

# Load a local .env file if present. Values already exported in the shell win,
# because python-dotenv does not override existing environment variables.
load_dotenv()

# --------------------------------------------------------------------------- #
# Brand identity - every log header, alert and banner reads from here.
# --------------------------------------------------------------------------- #
BRAND_NAME = "TribunalPulse"
BRAND_TAGLINE = "NCLT Docket & Order Tracker"
BRAND_VERSION = "0.1.0"
BRAND_FOOTER = f"{BRAND_NAME} | {BRAND_TAGLINE}"
BRAND_BANNER_WIDTH = 66


class ConfigError(RuntimeError):
    """Raised when required configuration is missing or malformed."""


# --------------------------------------------------------------------------- #
# Small, defensive environment parsers.
# --------------------------------------------------------------------------- #
def _env_bool(name: str, default: bool = False) -> bool:
    """Parse a truthy/falsey environment variable."""
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "y", "on"}


def _env_int(name: str, default: int) -> int:
    """Parse an integer environment variable or raise a branded ConfigError."""
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ConfigError(f"Environment variable {name} must be an integer (got {raw!r}).") from exc


def _env_float(name: str, default: float) -> float:
    """Parse a float environment variable or raise a branded ConfigError."""
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return float(raw)
    except ValueError as exc:
        raise ConfigError(f"Environment variable {name} must be a number (got {raw!r}).") from exc


@dataclass(frozen=True)
class Settings:
    """Immutable snapshot of the runtime configuration."""

    # Azure OpenAI (Azure AI Foundry) credentials.
    azure_api_key: str
    azure_endpoint: str
    azure_api_version: str
    azure_deployment: str

    # Telegram delivery.
    telegram_bot_token: str
    telegram_chat_id: str

    # NCLT source.
    nclt_base_url: str
    nclt_order_path: str
    nclt_bench: str
    nclt_order_date: str
    nclt_start_date: str
    nclt_end_date: str
    nclt_max_pages: int
    nclt_fetch_details: bool

    # Runtime behaviour.
    request_timeout: float
    max_retries: int
    dry_run: bool
    log_level: str
    data_dir: Path

    @classmethod
    def from_env(cls) -> "Settings":
        """Build a Settings object from the current environment."""
        project_root = Path(__file__).resolve().parent
        return cls(
            azure_api_key=os.getenv("AZURE_OPENAI_API_KEY", "").strip(),
            azure_endpoint=os.getenv("AZURE_OPENAI_ENDPOINT", "").strip(),
            azure_api_version=os.getenv("AZURE_OPENAI_API_VERSION", "2024-10-21").strip(),
            azure_deployment=os.getenv("AZURE_OPENAI_DEPLOYMENT", "").strip(),
            telegram_bot_token=os.getenv("TELEGRAM_BOT_TOKEN", "").strip(),
            telegram_chat_id=os.getenv("TELEGRAM_CHAT_ID", "").strip(),
            nclt_base_url=os.getenv("NCLT_BASE_URL", "https://nclt.gov.in").strip(),
            nclt_order_path=os.getenv("NCLT_ORDER_PATH", "/order-date-wise").strip(),
            nclt_bench=os.getenv("NCLT_BENCH", "New Delhi Bench Court-II").strip(),
            nclt_order_date=os.getenv("NCLT_ORDER_DATE", "").strip(),
            nclt_start_date=os.getenv("NCLT_START_DATE", "").strip(),
            nclt_end_date=os.getenv("NCLT_END_DATE", "").strip(),
            nclt_max_pages=_env_int("NCLT_MAX_PAGES", 25),
            nclt_fetch_details=_env_bool("NCLT_FETCH_DETAILS", True),
            request_timeout=_env_float("REQUEST_TIMEOUT", 30.0),
            max_retries=_env_int("MAX_RETRIES", 3),
            dry_run=_env_bool("DRY_RUN", False),
            log_level=os.getenv("LOG_LEVEL", "INFO").strip().upper(),
            data_dir=Path(os.getenv("TRIBUNALPULSE_DATA_DIR", str(project_root / "data"))).expanduser(),
        )

    # -- validation helpers ------------------------------------------------- #
    def missing_azure(self) -> List[str]:
        """Return the list of missing Azure OpenAI variable names."""
        required = {
            "AZURE_OPENAI_API_KEY": self.azure_api_key,
            "AZURE_OPENAI_ENDPOINT": self.azure_endpoint,
            "AZURE_OPENAI_API_VERSION": self.azure_api_version,
            "AZURE_OPENAI_DEPLOYMENT": self.azure_deployment,
        }
        return [name for name, value in required.items() if not value]

    def missing_telegram(self) -> List[str]:
        """Return the list of missing Telegram variable names."""
        required = {
            "TELEGRAM_BOT_TOKEN": self.telegram_bot_token,
            "TELEGRAM_CHAT_ID": self.telegram_chat_id,
        }
        return [name for name, value in required.items() if not value]

    def missing_required(self) -> List[str]:
        """Return every missing required variable (Azure + Telegram)."""
        return self.missing_azure() + self.missing_telegram()

    def validate(self) -> None:
        """Raise ConfigError listing all missing required variables."""
        missing = self.missing_required()
        if missing:
            raise ConfigError(
                "Missing required environment variables: " + ", ".join(missing)
            )

    # -- derived values ----------------------------------------------------- #
    @property
    def order_url(self) -> str:
        """Fully qualified NCLT order-date-wise listing URL."""
        return f"{self.nclt_base_url.rstrip('/')}/{self.nclt_order_path.strip('/')}"

    @property
    def effective_order_date(self) -> str:
        """Order date to query: explicit env value or today (ISO format)."""
        return self.nclt_order_date or date.today().isoformat()

    @property
    def effective_date_range(self) -> tuple:
        """
        Resolve the (start_date, end_date) to query.

        If NCLT_START_DATE / NCLT_END_DATE are set, they define a range (each
        defaults to the other). Otherwise a single-day range is returned based
        on NCLT_ORDER_DATE or today.
        """
        if self.nclt_start_date or self.nclt_end_date:
            start = self.nclt_start_date or self.nclt_end_date
            end = self.nclt_end_date or self.nclt_start_date
            return start, end
        single = self.effective_order_date
        return single, single

    @property
    def logs_dir(self) -> Path:
        return self.data_dir / "logs"

    @property
    def seen_store_path(self) -> Path:
        return self.data_dir / "seen_orders.json"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return a cached Settings instance for the current process."""
    return Settings.from_env()
