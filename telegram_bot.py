"""
TribunalPulse - Telegram dispatch layer.

Formats brand-stamped, MarkdownV2-escaped alerts and pushes them asynchronously
via python-telegram-bot. DRY_RUN mode logs formatted alerts instead of sending,
so the whole pipeline can be tested without touching Telegram.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
from typing import Any, Dict, List, Optional

from telegram import Bot
from telegram.constants import ParseMode
from telegram.error import TelegramError
from telegram.helpers import escape_markdown

from config import BRAND_FOOTER, BRAND_NAME, BRAND_TAGLINE, get_settings
from utils import TelegramDispatchError, print_banner, setup_logging

logger = logging.getLogger("tribunalpulse.telegram")

DIVIDER = "────────────────────────"


def _esc(value: Any) -> str:
    """Escape a dynamic value for Telegram MarkdownV2."""
    return escape_markdown("" if value is None else str(value), version=2)


def _esc_url(url: str) -> str:
    """Escape only the characters that matter inside a MarkdownV2 link target."""
    return url.replace("\\", "\\\\").replace(")", "\\)")


def format_alert(order: Dict[str, Any]) -> str:
    """
    Render a single order as a brand-stamped Telegram MarkdownV2 message.

    Accepts either the normalised LLM record or a raw scraper-style dict.
    """
    case_number = _esc(order.get("case_number") or order.get("case_no") or "N/A")
    title = _esc(order.get("case_title") or order.get("title") or "N/A")
    bench = _esc(order.get("bench") or "N/A")
    order_date = _esc(order.get("order_date") or "N/A")
    order_type = _esc(order.get("order_type") or "N/A")

    lines = [
        f"*{_esc(BRAND_NAME)} Alert*",
        f"_{_esc(BRAND_TAGLINE)}_",
        DIVIDER,
        f"*Case No:* {case_number}",
        f"*Title:* {title}",
        f"*Bench:* {bench}",
        f"*Order Date:* {order_date}",
        f"*Order Type:* {order_type}",
    ]

    status = order.get("status")
    if status:
        lines.append(f"*Status:* {_esc(status)}")
    next_listing = order.get("next_listing_date")
    if next_listing:
        lines.append(f"*Next Listing:* {_esc(next_listing)}")

    parties = order.get("parties") or []
    if parties:
        joined = ", ".join(str(party) for party in parties)
        lines.append(f"*Parties:* {_esc(joined)}")

    summary = order.get("summary")
    if summary:
        lines += ["", "*Summary*", _esc(summary)]

    directions = order.get("key_directions") or []
    if directions:
        lines += ["", "*Key Directions*"]
        lines += [f"• {_esc(direction)}" for direction in directions]

    if order.get("llm_parse_failed"):
        lines += [
            "",
            f"_Note: {_esc(BRAND_NAME)} used raw listing data because automated extraction was unavailable._",
        ]

    pdf_url = order.get("pdf_url")
    if pdf_url:
        lines += ["", f"[Open order document]({_esc_url(str(pdf_url))})"]

    lines += [DIVIDER, _esc(BRAND_FOOTER)]
    return "\n".join(lines)


async def _send_all(messages: List[str], settings) -> int:
    """Send each message in a single bot session; return the number sent."""
    sent = 0
    async with Bot(token=settings.telegram_bot_token) as bot:
        for text in messages:
            try:
                await bot.send_message(
                    chat_id=settings.telegram_chat_id,
                    text=text,
                    parse_mode=ParseMode.MARKDOWN_V2,
                    disable_web_page_preview=True,
                )
                sent += 1
            except TelegramError as exc:
                # One failed message must not abort the remaining alerts.
                logger.error("Telegram dispatch failed for one alert: %s", exc)
    return sent


def dispatch_orders(orders: Optional[List[Dict[str, Any]]], settings=None) -> int:
    """
    Format and dispatch a batch of orders.

    Returns the number of alerts "delivered" (in DRY_RUN this counts formatted
    alerts that were logged instead of sent).
    """
    settings = settings or get_settings()
    orders = list(orders or [])
    if not orders:
        logger.info("No new orders to dispatch.")
        return 0

    messages = [format_alert(order) for order in orders]

    if settings.dry_run:
        logger.info("DRY_RUN enabled - %d alert(s) formatted but not sent.", len(messages))
        for message in messages:
            logger.info("DRY_RUN alert preview:\n%s", message)
        return len(messages)

    missing = settings.missing_telegram()
    if missing:
        raise TelegramDispatchError("Missing Telegram configuration: " + ", ".join(missing))

    try:
        return asyncio.run(_send_all(messages, settings))
    except TelegramError as exc:
        raise TelegramDispatchError(str(exc)) from exc


def _sample_order() -> Dict[str, Any]:
    """A representative order used by the --test self-check."""
    return {
        "case_number": "CP(IB)/123/2024",
        "case_title": "Alpha Infra Private Limited",
        "bench": "New Delhi Bench Court-II",
        "order_date": "2026-09-07",
        "order_type": "Admission",
        "parties": ["Alpha Infra Private Limited", "State Bank of India"],
        "summary": (
            "This is a TribunalPulse self-test message confirming that Telegram "
            "delivery is configured correctly."
        ),
        "key_directions": [
            "Registry to list the matter for the next hearing.",
            "Copy of the order to be served on the parties.",
        ],
        "pdf_url": "https://nclt.gov.in/",
        "llm_parse_failed": False,
    }


# --------------------------------------------------------------------------- #
# Manual test entrypoint: python telegram_bot.py --test
# --------------------------------------------------------------------------- #
def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="TribunalPulse Telegram self-test")
    parser.add_argument("--test", action="store_true", help="Send a branded sample alert.")
    parser.add_argument("--log-level", default="DEBUG", help="Logging level.")
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    args = _build_parser().parse_args(argv)
    settings = get_settings()
    setup_logging(args.log_level)
    print_banner(["Module: telegram_bot", f"DRY_RUN={settings.dry_run}"])

    if not args.test:
        logger.info("Nothing to do. Pass --test to send a sample alert.")
        return 0

    try:
        sent = dispatch_orders([_sample_order()], settings)
    except TelegramDispatchError as exc:
        logger.error("Telegram dispatch failed: %s", exc)
        return 1

    logger.info("TribunalPulse self-test complete. Alerts dispatched: %d", sent)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
