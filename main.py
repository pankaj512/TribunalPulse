"""
TribunalPulse - orchestration entrypoint.

Daily workflow:
  load config + seen orders
    -> scrape NCLT order-date-wise listing
    -> filter already-seen orders
    -> Azure OpenAI extraction (per-order isolated)
    -> Telegram dispatch
    -> persist the seen store

Designed to run from a terminal (`python main.py`) and, later, from cron
(`python main.py --once`). Government-site downtime exits cleanly with code 0
so scheduled runs can simply retry next time.
"""

from __future__ import annotations

import argparse
import logging
import sys
from datetime import datetime
from typing import List, Optional

from config import BRAND_FOOTER, BRAND_NAME, BRAND_TAGLINE, ConfigError, get_settings
from llm_parser import OrderExtractor, fallback_record
from scraper import NCLTScraper
from telegram_bot import dispatch_orders
from utils import (
    ScraperUnavailableError,
    load_seen_orders,
    make_order_id,
    print_banner,
    save_seen_orders,
    setup_logging,
)

logger = logging.getLogger("tribunalpulse.main")

EXIT_OK = 0
EXIT_CONFIG = 1
EXIT_FATAL = 2


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="tribunalpulse",
        description=f"{BRAND_NAME} - {BRAND_TAGLINE}",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run a single pass and exit (default; cron-friendly).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Scrape and format alerts without sending them to Telegram.",
    )
    parser.add_argument(
        "--date",
        help="Single order date to fetch (YYYY-MM-DD). Defaults to NCLT_ORDER_DATE or today.",
    )
    parser.add_argument(
        "--from",
        dest="start_date",
        help="Start date for a range query (YYYY-MM-DD).",
    )
    parser.add_argument(
        "--to",
        dest="end_date",
        help="End date for a range query (YYYY-MM-DD).",
    )
    parser.add_argument(
        "--bench",
        help="NCLT bench name to filter, e.g. 'New Delhi Bench Court-II'.",
    )
    parser.add_argument(
        "--no-llm",
        action="store_true",
        help="Skip Azure OpenAI extraction and emit raw scraped records.",
    )
    parser.add_argument(
        "--no-details",
        action="store_true",
        help="Skip per-case details enrichment (faster; no order PDF links).",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=0,
        help="Maximum number of new orders to process (0 = no limit).",
    )
    parser.add_argument(
        "--log-level",
        default=None,
        help="Logging level override (DEBUG, INFO, WARNING, ERROR).",
    )
    return parser.parse_args(argv)


def run(args: argparse.Namespace) -> int:
    """Execute one full TribunalPulse pass. Returns a process exit code."""
    settings = get_settings()
    dry_run = bool(args.dry_run or settings.dry_run)
    use_llm = not args.no_llm
    bench = args.bench or settings.nclt_bench

    # Resolve the date range: explicit --from/--to wins, then --date, then env.
    if args.start_date or args.end_date:
        start_date = args.start_date or args.end_date
        end_date = args.end_date or args.start_date
    elif args.date:
        start_date = end_date = args.date
    else:
        start_date, end_date = settings.effective_date_range
    order_date = start_date

    date_label = start_date if start_date == end_date else f"{start_date} -> {end_date}"

    print_banner(
        [
            f"Mode: {'DRY-RUN' if dry_run else 'LIVE'} | LLM: {'on' if use_llm else 'off'}",
            f"Date: {date_label} | Bench: {bench or 'all'}",
        ]
    )

    # -- Configuration validation ------------------------------------------ #
    if not dry_run:
        if use_llm:
            missing_azure = settings.missing_azure()
            if missing_azure:
                logger.error("Missing Azure OpenAI configuration: %s", ", ".join(missing_azure))
                return EXIT_CONFIG
        missing_telegram = settings.missing_telegram()
        if missing_telegram:
            logger.error("Missing Telegram configuration: %s", ", ".join(missing_telegram))
            return EXIT_CONFIG
    elif use_llm and settings.missing_azure():
        logger.warning("Azure OpenAI not configured - falling back to raw records for this dry run.")
        use_llm = False

    # -- Phase 2: scrape ---------------------------------------------------- #
    scraper = NCLTScraper(fetch_details=not args.no_details)
    try:
        raw_orders = scraper.fetch_orders(
            order_date=order_date,
            bench=bench,
            start_date=start_date,
            end_date=end_date,
        )
    except ScraperUnavailableError as exc:
        logger.warning("NCLT source unavailable: %s", exc)
        logger.warning("Exiting cleanly so the next scheduled run can retry.")
        return EXIT_OK

    logger.info("Parsed %d order row(s) from NCLT.", len(raw_orders))

    # -- Deduplicate against the seen store --------------------------------- #
    seen = load_seen_orders()
    new_orders = [order for order in raw_orders if make_order_id(order) not in seen]
    logger.info(
        "%d new order(s) after deduplication (%d already seen).",
        len(new_orders),
        len(raw_orders) - len(new_orders),
    )

    if args.limit and args.limit > 0:
        new_orders = new_orders[: args.limit]

    if not new_orders:
        logger.info("Nothing new to dispatch. %s signing off.", BRAND_NAME)
        return EXIT_OK

    # -- Phase 3: LLM extraction (per-order error isolation) ---------------- #
    extractor = OrderExtractor(settings) if use_llm else None
    records = []
    for raw in new_orders:
        try:
            if extractor is not None and extractor.is_configured():
                record = extractor.parse_order(raw)
            else:
                record = fallback_record(raw, reason="LLM disabled or not configured")
        except Exception as exc:  # noqa: BLE001 - isolate a single bad order
            logger.error("Per-order processing failed for %r: %s", raw.case_no or raw.title, exc)
            record = fallback_record(raw, reason=str(exc))
        records.append(record)

    # -- Phase 4: Telegram dispatch ----------------------------------------- #
    try:
        sent = dispatch_orders(records, settings)
    except Exception as exc:  # noqa: BLE001 - surface as a fatal exit code
        logger.error("Telegram dispatch failed: %s", exc)
        return EXIT_FATAL

    # -- Persist the seen store --------------------------------------------- #
    if dry_run:
        logger.info("DRY_RUN complete - seen-orders store left untouched.")
    elif sent == len(records):
        now = datetime.now().isoformat(timespec="seconds")
        for record in records:
            seen[record["_id"]] = {
                "first_seen": now,
                "case_no": record.get("case_number", ""),
                "title": record.get("case_title", ""),
            }
        save_seen_orders(seen)
        logger.info("Recorded %d order(s) in the seen store.", len(records))
    else:
        logger.warning(
            "Only %d/%d alert(s) sent; seen store left unchanged so the rest retry next run.",
            sent,
            len(records),
        )

    logger.info("%s run complete. %s", BRAND_NAME, BRAND_FOOTER)
    return EXIT_OK


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    settings = get_settings()
    setup_logging(args.log_level or settings.log_level)
    try:
        return run(args)
    except ConfigError as exc:
        logger.error("Configuration error: %s", exc)
        return EXIT_CONFIG
    except KeyboardInterrupt:
        logger.warning("Interrupted by user.")
        return EXIT_OK
    except Exception:  # noqa: BLE001 - top-level safety net
        logger.exception("Unhandled %s failure.", BRAND_NAME)
        return EXIT_FATAL


if __name__ == "__main__":
    sys.exit(main())
