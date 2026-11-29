"""
TribunalPulse - NCLT scraper.

Fetches the order-date-wise listing from the NCLT website, submits the search
form when the listing is form-driven, and parses table rows into RawOrder
records. This module performs no LLM work: it is deliberately a dumb, testable
HTML -> records boundary.
"""

from __future__ import annotations

import argparse
import base64
import html as html_lib
import json
import logging
import re
import sys
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

from config import BRAND_NAME, get_settings
from utils import (
    ScraperUnavailableError,
    govt_retry,
    make_order_id,
    print_banner,
    setup_logging,
)

try:  # POSIX-only terminal control; guarded so imports never fail elsewhere.
    import termios
    import tty
except ImportError:  # pragma: no cover - non-POSIX platforms
    termios = None
    tty = None

logger = logging.getLogger("tribunalpulse.scraper")

# A realistic desktop UA helps against basic bot filtering on govt sites.
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36 "
    f"TribunalPulse/0.1 (+https://nclt.gov.in)"
)

# Matches dates such as 07/09/2026, 7-9-26 or 07.09.2026.
DATE_RE = re.compile(r"\b\d{1,2}[/\-.]\d{1,2}[/\-.]\d{2,4}\b")
# Matches case numbers such as CP/12/2024, 123/2026, C.P. No. 45/2025.
CASE_RE = re.compile(r"(?:[A-Z][A-Z.\s]{0,6}\s*)?\d+\s*[/\-]\s*\d{2,4}", re.I)
# Markers that indicate the site is down or actively blocking us. Note: the
# string "captcha" is intentionally excluded because NCLT embeds captcha JS on
# otherwise valid pages; a client-side captcha is not a server-side gate.
BLOCK_MARKERS = (
    "access denied",
    "service unavailable",
    "site is under maintenance",
    "502 bad gateway",
    "503 service",
    "temporarily unavailable",
)


def _b64(value: str) -> str:
    """Base64-encode a filter value the way NCLT's client-side JS (btoa) does."""
    return base64.b64encode(value.encode("utf-8")).decode("ascii")


@dataclass
class RawOrder:
    """A single order row exactly as scraped, before any LLM interpretation."""

    title: str = ""
    case_no: str = ""
    bench: str = ""
    order_date: str = ""
    pdf_url: str = ""
    source_url: str = ""
    raw_text: str = ""
    # Populated by case-details enrichment (see NCLTScraper.fetch_case_details).
    case_details_url: str = ""
    stable_id: str = ""
    status: str = ""
    next_listing_date: str = ""
    filing_no: str = ""
    details: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    def to_text(self) -> str:
        """Compact textual representation fed to the LLM extractor."""
        lines = [
            f"Case No: {self.case_no or 'N/A'}",
            f"Title: {self.title or 'N/A'}",
            f"Bench: {self.bench or 'N/A'}",
            f"Order/Listing Date: {self.order_date or 'N/A'}",
            f"Document URL: {self.pdf_url or 'N/A'}",
        ]
        if self.status:
            lines.append(f"Case Status: {self.status}")
        if self.next_listing_date:
            lines.append(f"Next Listing Date: {self.next_listing_date}")
        details = self.details or {}
        if details.get("filing_no"):
            lines.append(f"Filing No: {details['filing_no']}")
        if details.get("petitioners"):
            lines.append("Petitioner(s): " + "; ".join(details["petitioners"]))
        if details.get("respondents"):
            lines.append("Respondent(s): " + "; ".join(details["respondents"]))
        if details.get("petitioner_advocates"):
            lines.append(f"Petitioner Advocate(s): {details['petitioner_advocates']}")
        if details.get("respondent_advocates"):
            lines.append(f"Respondent Advocate(s): {details['respondent_advocates']}")
        lines.append(f"Raw Row: {self.raw_text or 'N/A'}")
        return "\n".join(lines)


class NCLTScraper:
    """Thin, retrying HTTP client + heuristic parser for NCLT order listings."""

    def __init__(
        self,
        base_url: Optional[str] = None,
        order_path: Optional[str] = None,
        timeout: Optional[float] = None,
        max_retries: Optional[int] = None,
        max_pages: Optional[int] = None,
        fetch_details: Optional[bool] = None,
        session: Optional[requests.Session] = None,
    ) -> None:
        settings = get_settings()
        self.base_url = (base_url or settings.nclt_base_url).rstrip("/")
        self.order_path = (order_path or settings.nclt_order_path).strip("/")
        self.timeout = timeout or settings.request_timeout
        self.max_retries = max_retries or settings.max_retries
        self.max_pages = max_pages or settings.nclt_max_pages
        self.fetch_details = settings.nclt_fetch_details if fetch_details is None else fetch_details
        self.session = session or requests.Session()
        self.session.headers.update(
            {
                "User-Agent": USER_AGENT,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-IN,en;q=0.9",
            }
        )

    # -- HTTP --------------------------------------------------------------- #
    @property
    def listing_url(self) -> str:
        return f"{self.base_url}/{self.order_path}"

    def _request(self, method: str, url: str, **kwargs) -> requests.Response:
        """Perform a retrying HTTP request, surfacing 5xx as unavailable."""

        @govt_retry(self.max_retries)
        def _do() -> requests.Response:
            response = self.session.request(method, url, timeout=self.timeout, **kwargs)
            if response.status_code >= 500:
                raise ScraperUnavailableError(
                    f"NCLT returned HTTP {response.status_code} for {url}"
                )
            return response

        return _do()

    def fetch_listing(
        self,
        order_date: Optional[str] = None,
        bench: Optional[str] = None,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
    ) -> str:
        """
        Retrieve the listing HTML.

        Strategy: GET the listing page, parse it directly if it already contains
        rows, otherwise locate the search form, inject the date/bench filters and
        submit it. Falls back to the initial page on form failure. A single
        `order_date` sets both bounds; `start_date`/`end_date` request a range.
        """
        url = self.listing_url
        logger.info(
            "Fetching NCLT listing: %s (start=%s, end=%s, bench=%s)",
            url,
            start_date or order_date or "default",
            end_date or order_date or "default",
            bench or "all",
        )
        response = self._request("GET", url)
        if response.status_code >= 400:
            raise ScraperUnavailableError(
                f"NCLT listing returned HTTP {response.status_code} for {url}"
            )
        html = response.text
        if self._looks_blocked(html):
            raise ScraperUnavailableError("NCLT returned a maintenance/blocking page.")

        # Some deployments render the table server-side on the initial GET.
        if self.parse_orders(html, bench=bench or "", order_date=order_date or ""):
            return html

        form = self._find_form(html)
        if form is not None:
            action, method, payload, select_maps = form
            payload = self._apply_filters(
                payload, order_date, bench, select_maps, start_date=start_date, end_date=end_date
            )
            # Some NCLT search forms (e.g. /order-date-wise) base64-encode the
            # filter values in their client-side JS before submitting. The
            # captcha on those pages is validated only in the browser, so we
            # simply replicate the encoding the server actually expects.
            if self._uses_btoa_encoding(html):
                payload = {
                    key: (_b64(value) if re.search(r"bench|court|date", key, re.I) else value)
                    for key, value in payload.items()
                    if value
                }
                logger.debug("Applied client-side base64 filter encoding.")
            target = urljoin(url, action)
            logger.info("Submitting NCLT search form: %s %s", method.upper(), target)
            if method == "get":
                submitted = self._request("GET", target, params=payload)
            else:
                submitted = self._request("POST", target, data=payload)
            if submitted.status_code < 400 and not self._looks_blocked(submitted.text):
                return submitted.text
            logger.warning(
                "Form submission returned HTTP %s; using initial page.", submitted.status_code
            )
        return html

    def fetch_orders(
        self,
        order_date: Optional[str] = None,
        bench: Optional[str] = None,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
    ) -> List[RawOrder]:
        """
        Fetch and parse the listing, following pagination and raising if nothing
        usable was found.

        Pass a single `order_date` for one day, or `start_date`/`end_date` for a
        range. `order_date` is also used as the display/fallback date.
        """
        first_page = self.fetch_listing(
            order_date=order_date, bench=bench, start_date=start_date, end_date=end_date
        )
        display_date = order_date or start_date or ""
        pages = [first_page]
        pages.extend(self._fetch_extra_pages(first_page))

        orders: List[RawOrder] = []
        seen_ids: set = set()
        for page_html in pages:
            for order in self.parse_orders(page_html, bench=bench or "", order_date=display_date):
                order_id = make_order_id(order)
                if order_id in seen_ids:
                    continue
                seen_ids.add(order_id)
                orders.append(order)

        if not orders:
            raise ScraperUnavailableError(
                "No order rows could be parsed from the NCLT listing "
                "(the page layout may have changed or the site is down)."
            )
        logger.info("Collected %d order(s) across %d listing page(s).", len(orders), len(pages))

        if self.fetch_details:
            self._enrich_with_case_details(orders)

        return orders

    def _enrich_with_case_details(self, orders: List[RawOrder]) -> None:
        """
        Fetch each order's case-details page and attach richer fields.

        Enrichment is best-effort: a failure on one case never aborts the run.
        """
        enriched = 0
        for order in orders:
            if not order.case_details_url:
                continue
            try:
                details = self.fetch_case_details(order.case_details_url)
            except ScraperUnavailableError as exc:
                logger.warning(
                    "Case-details fetch failed for %r: %s", order.case_no or order.title, exc
                )
                continue
            self._apply_details(order, details)
            enriched += 1
        logger.info("Enriched %d/%d order(s) with case details.", enriched, len(orders))

    def fetch_case_details(self, url: str) -> Dict[str, Any]:
        """
        Fetch and parse an NCLT case-details page.

        Returns a dictionary with key/value fields, parties, advocates, listing
        history (including the real order PDF links), IA/MA and connected matters.
        """
        target = urljoin(self.listing_url, url)
        response = self._request("GET", target)
        if response.status_code >= 400:
            raise ScraperUnavailableError(
                f"Case details returned HTTP {response.status_code} for {target}"
            )
        if self._looks_blocked(response.text):
            raise ScraperUnavailableError("Case details returned a blocking page.")

        soup = BeautifulSoup(response.text, "lxml")
        details: Dict[str, Any] = {"case_details_url": target}
        tables = soup.find_all("table")

        # 1) Key/value summary table (Filing Number, Case Number, dates, status...).
        for table in tables:
            for row in table.find_all("tr"):
                cells = [html_lib.unescape(c.get_text(" ", strip=True)) for c in row.find_all(["td", "th"])]
                self._collect_kv_pairs(cells, details)

        # 2) Named section tables, detected by their header text.
        for table in tables:
            headers = self._table_headers(table)
            header_text = " ".join(headers)
            rows = self._table_data_rows(table)
            if "petitioner" in headers and "respondent" in headers and "advocate" not in header_text:
                self._collect_parties(rows, details)
            elif "date of listing" in header_text and "order" in header_text:
                details["listing_history"] = self._collect_listing_history(table)
            elif "filing no." in header_text and "case number" in header_text:
                details["ia_ma"] = self._collect_simple_rows(rows, headers)
            elif "diary no." in header_text:
                details["connected_matters"] = self._collect_simple_rows(rows, headers)

        return details

    @staticmethod
    def _table_headers(table) -> List[str]:
        header_row = table.find("tr")
        if not header_row:
            return []
        return [html_lib.unescape(c.get_text(" ", strip=True)).lower() for c in header_row.find_all(["th", "td"])]

    @staticmethod
    def _table_data_rows(table) -> List[List[str]]:
        rows = table.find_all("tr")
        data: List[List[str]] = []
        for row in rows[1:]:
            cells = [html_lib.unescape(c.get_text(" ", strip=True)) for c in row.find_all(["td", "th"])]
            if cells:
                data.append(cells)
        return data

    _KV_LABELS = {
        "filing number": "filing_no",
        "filing date": "filing_date",
        "party name": "party_name",
        "petitioner advocate(s)": "petitioner_advocates",
        "respondent advocate(s)": "respondent_advocates",
        "case number": "case_number",
        "registered on": "registered_on",
        "last listed": "last_listed",
        "next listing date": "next_listing_date",
        "case status": "status",
    }

    @classmethod
    def _collect_kv_pairs(cls, cells: List[str], details: Dict[str, Any]) -> None:
        """Map label/value cell pairs (2- or 4-column layouts) into details."""
        pairs = []
        if len(cells) >= 4:
            pairs = [(cells[0], cells[1]), (cells[2], cells[3])]
        elif len(cells) == 2:
            pairs = [(cells[0], cells[1])]
        for label, value in pairs:
            key = cls._KV_LABELS.get(label.strip().lower())
            if key and value:
                details[key] = value

    @staticmethod
    def _collect_parties(rows: List[List[str]], details: Dict[str, Any]) -> None:
        for row in rows:
            if len(row) >= 2:
                details.setdefault("petitioners", []).extend(
                    name.strip() for name in row[0].split(",") if name.strip()
                )
                details.setdefault("respondents", []).extend(
                    name.strip() for name in row[1].split(",") if name.strip()
                )

    def _collect_listing_history(self, table) -> List[Dict[str, str]]:
        """Parse the Listing History (Orders) table, capturing real PDF links."""
        history: List[Dict[str, str]] = []
        rows = table.find_all("tr")
        for row in rows[1:]:
            cells = row.find_all(["td", "th"])
            texts = [html_lib.unescape(cell.get_text(" ", strip=True)) for cell in cells]
            if not any(texts):
                continue
            entry = {
                "s_no": texts[0] if len(texts) > 0 else "",
                "date_of_listing": texts[1] if len(texts) > 1 else "",
                "date_of_upload": texts[2] if len(texts) > 2 else "",
                "pdf_url": "",
            }
            for cell in cells:
                anchor = cell.find("a", href=True)
                if anchor and re.search(r"gen_pdf|\.pdf|download", anchor["href"], re.I):
                    entry["pdf_url"] = urljoin(self.listing_url, anchor["href"].strip())
                    break
            history.append(entry)
        return history

    @staticmethod
    def _collect_simple_rows(rows: List[List[str]], headers: List[str]) -> List[Dict[str, str]]:
        collected = []
        for row in rows:
            if not any(cell.strip() for cell in row):
                continue
            collected.append(
                {headers[i] if i < len(headers) else f"col{i}": row[i] for i in range(len(row))}
            )
        return collected

    @staticmethod
    def _apply_details(order: RawOrder, details: Dict[str, Any]) -> None:
        """Copy enriched fields onto the order and pick the matching order PDF."""
        order.details = details
        order.status = details.get("status", "")
        order.next_listing_date = details.get("next_listing_date", "")
        order.filing_no = details.get("filing_no", "")
        if details.get("party_name") and len(order.title) < 5:
            order.title = details["party_name"]

        history = details.get("listing_history") or []
        matched = NCLTScraper._select_order_pdf(history, order.order_date)
        if matched:
            order.pdf_url = matched

    @staticmethod
    def _select_order_pdf(history: List[Dict[str, str]], order_date: str) -> str:
        """Pick the order PDF for the listing date, else the most recent one."""
        for entry in history:
            if order_date and entry.get("date_of_listing") == order_date and entry.get("pdf_url"):
                return entry["pdf_url"]
        for entry in history:
            if entry.get("pdf_url"):
                return entry["pdf_url"]
        return ""

    def _fetch_extra_pages(self, first_page_html: str) -> List[str]:
        """
        Follow pagination links (e.g. ?page=1, ?page=2) discovered on the first
        results page. Bounded by self.max_pages as a safety valve.
        """
        soup = BeautifulSoup(first_page_html, "lxml")
        page_urls: Dict[int, str] = {}
        for anchor in soup.find_all("a", href=True):
            href = anchor["href"]
            if "page=" not in href:
                continue
            match = re.search(r"page=(\d+)", href)
            if not match:
                continue
            page_urls[int(match.group(1))] = urljoin(self.listing_url, href.strip())

        if not page_urls:
            return []

        pages: List[str] = []
        for page_number in sorted(page_urls):
            if len(pages) >= self.max_pages:
                logger.warning("Reached page cap (%d); remaining pages skipped.", self.max_pages)
                break
            page_url = page_urls[page_number]
            logger.debug("Fetching listing page %d: %s", page_number, page_url)
            try:
                response = self._request("GET", page_url)
            except ScraperUnavailableError as exc:
                logger.warning("Pagination fetch failed for page %d: %s", page_number, exc)
                break
            if response.status_code < 400 and not self._looks_blocked(response.text):
                pages.append(response.text)
        return pages

    # -- Form handling ------------------------------------------------------ #
    @staticmethod
    def _looks_blocked(html: str) -> bool:
        lowered = html.lower()
        return any(marker in lowered for marker in BLOCK_MARKERS)

    @staticmethod
    def _uses_btoa_encoding(html: str) -> bool:
        """
        Detect NCLT pages that base64-encode filter values client-side.

        The /order-date-wise form defines ValidCaptcha() and calls btoa() on the
        bench and date fields before submitting; the captcha itself is compared
        only in the browser and never sent to the server.
        """
        return "ValidCaptcha" in html and "btoa" in html

    def _find_form(self, html: str) -> Optional[Tuple[str, str, Dict[str, str], Dict[str, Dict[str, str]]]]:
        """
        Find the most likely search form and pre-fill its default values.

        Scores each form by whether it has a date-like and a bench-like field,
        which is robust to changing field names on the NCLT portal. Also returns
        a mapping of select field -> {option text (lower): option value} so that
        human-readable values (e.g. a bench name) can be translated to the codes
        the portal actually expects (e.g. "delhi_2").
        """
        soup = BeautifulSoup(html, "lxml")
        best: Optional[Tuple[int, str, str, Dict[str, str], Dict[str, Dict[str, str]]]] = None
        for form in soup.find_all("form"):
            candidate: Dict[str, str] = {}
            select_maps: Dict[str, Dict[str, str]] = {}
            for field in form.find_all(["input", "select"]):
                name = field.get("name")
                if not name:
                    continue
                if field.name == "select":
                    options = field.find_all("option")
                    option_map = {
                        option.get_text(strip=True).lower(): (option.get("value") or option.get_text(strip=True))
                        for option in options
                        if option.get_text(strip=True)
                    }
                    select_maps[name] = option_map
                    selected = field.find("option", selected=True) or (options[0] if options else None)
                    candidate[name] = "" if selected is None else (selected.get("value") or selected.get_text(strip=True))
                else:
                    input_type = (field.get("type") or "text").lower()
                    if input_type in {"submit", "button", "reset", "file", "image"}:
                        continue
                    candidate[name] = field.get("value", "")
            if not candidate:
                continue
            has_date = any(re.search(r"date", key, re.I) for key in candidate)
            has_bench = any(re.search(r"bench|court", key, re.I) for key in candidate)
            score = int(has_date) + int(has_bench)
            if best is None or score > best[0]:
                action = form.get("action") or self.listing_url
                method = (form.get("method") or "post").strip().lower()
                if method not in {"get", "post"}:
                    method = "post"
                best = (score, action, method, candidate, select_maps)
        if best is None:
            return None
        _, action, method, candidate, select_maps = best
        return action, method, candidate, select_maps

    @staticmethod
    def _apply_filters(
        payload: Dict[str, str],
        order_date: Optional[str],
        bench: Optional[str],
        select_maps: Optional[Dict[str, Dict[str, str]]] = None,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
    ) -> Dict[str, str]:
        """Inject date/bench values into a form payload using field-name hints."""
        select_maps = select_maps or {}
        updated = dict(payload)

        # Resolve the effective date range. A single date sets both bounds.
        if start_date or end_date:
            range_start = start_date or end_date
            range_end = end_date or start_date
        else:
            range_start = range_end = order_date

        for key in list(updated):
            lowered = key.lower()
            if re.search(r"date", lowered):
                if "start" in lowered or "from" in lowered:
                    updated[key] = range_start or ""
                elif "end" in lowered or "to" in lowered:
                    updated[key] = range_end or ""
                else:
                    updated[key] = range_start or ""
            elif bench and re.search(r"bench|court", lowered):
                updated[key] = NCLTScraper._translate_option(select_maps.get(key), bench)

        if range_start and not any(re.search(r"date", key, re.I) for key in updated):
            updated["order_date"] = range_start
        if bench and not any(re.search(r"bench|court", key, re.I) for key in updated):
            updated["bench"] = NCLTScraper._translate_option(select_maps.get("bench"), bench)
        return updated

    @staticmethod
    def _translate_option(option_map: Optional[Dict[str, str]], value: str) -> str:
        """
        Translate a human-readable value to a select option's code.

        Matches the option text case-insensitively; falls back to the original
        value (and to a code-like value the caller may already have supplied).
        """
        if not option_map:
            return value
        if value in option_map.values():
            return value
        return option_map.get(value.strip().lower(), value)

    # -- Parsing ------------------------------------------------------------ #
    def parse_orders(
        self, html: str, bench: str = "", order_date: str = ""
    ) -> List[RawOrder]:
        """Parse every table into RawOrder rows, de-duplicating within the page."""
        soup = BeautifulSoup(html, "lxml")
        orders: List[RawOrder] = []
        seen_ids: set = set()

        for table in soup.find_all("table"):
            for row in table.find_all("tr"):
                cells = row.find_all(["td", "th"])
                if len(cells) < 2:
                    continue
                texts = [html_lib.unescape(cell.get_text(" ", strip=True)) for cell in cells]
                joined = " ".join(texts)
                if not joined:
                    continue
                # Skip header rows (contain "S.No"/"Serial" but no date).
                if re.search(r"s\.?\s*no|serial|sl\.?\s*no", joined, re.I) and not DATE_RE.search(joined):
                    continue

                links = self._find_links(cells)
                pdf_url, case_details_url = self._classify_links(links)
                case_no = self._guess_case_no(texts)
                date_value = self._guess_date(texts) or order_date
                title = self._guess_title(texts, case_no, date_value, bench)

                # Require at least one meaningful signal to treat the row as an order.
                if not (case_no or pdf_url or case_details_url or len(title) > 5):
                    continue

                record = RawOrder(
                    title=title,
                    case_no=case_no,
                    bench=bench,
                    order_date=date_value,
                    pdf_url=pdf_url,
                    source_url=self.listing_url,
                    raw_text=" | ".join(texts),
                    case_details_url=case_details_url,
                    stable_id=case_details_url or pdf_url,
                )
                order_id = make_order_id(record)
                if order_id in seen_ids:
                    continue
                seen_ids.add(order_id)
                orders.append(record)

        logger.debug("Parsed %d candidate order row(s).", len(orders))
        return orders

    def _find_links(self, cells) -> List[str]:
        """Return every usable link found in a row (absolute URLs)."""
        links: List[str] = []
        for cell in cells:
            for anchor in cell.find_all("a", href=True):
                href = anchor["href"].strip()
                if not href or href.lower().startswith(("javascript:", "#", "mailto:")):
                    continue
                links.append(urljoin(self.listing_url, href))
        return links

    @staticmethod
    def _classify_links(links: List[str]) -> Tuple[str, str]:
        """
        Split row links into (document_pdf_url, case_details_url).

        NCLT order-date-wise rows link to a case-details page, while case-details
        pages link to gen_pdf.php order documents. Falls back to treating the
        first link as the document when neither pattern matches.
        """
        pdf_url = ""
        case_details_url = ""
        for link in links:
            if re.search(r"case-details|case_details", link, re.I):
                case_details_url = case_details_url or link
            elif re.search(r"gen_pdf|\.pdf|download", link, re.I):
                pdf_url = pdf_url or link
        if not pdf_url and not case_details_url and links:
            pdf_url = links[0]
        return pdf_url, case_details_url

    @staticmethod
    def _guess_case_no(texts: List[str]) -> str:
        """Best-effort extraction of the case number from a row's cells."""
        for text in texts:
            candidate = text.strip()
            if not candidate or DATE_RE.fullmatch(candidate):
                continue
            if re.fullmatch(r"\d{1,4}", candidate):  # serial number
                continue
            if re.search(r"[A-Za-z]", candidate) and CASE_RE.search(candidate):
                return candidate
        for text in texts:
            if CASE_RE.search(text):
                return text.strip()
        return ""

    @staticmethod
    def _guess_date(texts: List[str]) -> str:
        for text in texts:
            match = DATE_RE.search(text)
            if match:
                return match.group(0)
        return ""

    @staticmethod
    def _guess_title(texts: List[str], case_no: str, date_value: str, bench: str = "") -> str:
        """Pick the most title-like cell that is not the case number, bench or date."""
        bench_norm = bench.strip().lower()
        candidates = []
        for text in texts:
            candidate = text.strip()
            if not candidate or candidate == case_no:
                continue
            if bench_norm and candidate.lower() == bench_norm:
                continue
            if re.fullmatch(r"\d{1,4}", candidate):
                continue
            if DATE_RE.search(candidate) and len(candidate) < 14:
                continue
            candidates.append(candidate)
        if not candidates:
            return ""
        # Prefer cells that look like party names (Pvt/Ltd/Limited/vs/&), else longest.
        def _score(value: str) -> int:
            bonus = 1 if re.search(r"\b(pvt|ltd|limited|llp|vs\.?|versus|&\b)", value, re.I) else 0
            return bonus * 1000 + len(value)

        return max(candidates, key=_score)


# --------------------------------------------------------------------------- #
# Bench registry (cached locally because the NCLT bench list rarely changes)
# --------------------------------------------------------------------------- #
BENCH_STORE_NAME = "benches.json"
# Sentinel used by argparse when `--bench` is passed without a value.
LIST_BENCHES = "__list_benches__"


def bench_store_path() -> Path:
    return get_settings().data_dir / BENCH_STORE_NAME


def load_benches() -> List[Dict[str, str]]:
    """Load the cached bench list, degrading to an empty list on any error."""
    path = bench_store_path()
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        logger.warning("Could not read bench cache (%s): %s", path, exc)
        return []
    if isinstance(data, dict):
        benches = data.get("benches", [])
    else:
        benches = data
    return [b for b in benches if isinstance(b, dict) and b.get("name")]


def save_benches(benches: List[Dict[str, str]]) -> None:
    """Atomically persist the bench list for future runs."""
    path = bench_store_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "brand": BRAND_NAME,
        "updated_at": datetime.now().isoformat(timespec="seconds"),
        "benches": benches,
    }
    temp_path = path.with_suffix(".tmp")
    temp_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    temp_path.replace(path)


def parse_benches(html: str) -> List[Dict[str, str]]:
    """Extract {code, name} bench options from the NCLT search form."""
    soup = BeautifulSoup(html, "lxml")
    benches: List[Dict[str, str]] = []
    seen: set = set()
    for select in soup.find_all("select"):
        field_name = (select.get("name") or "").lower()
        if "bench" not in field_name and "court" not in field_name:
            continue
        for option in select.find_all("option"):
            code = (option.get("value") or "").strip()
            name = option.get_text(strip=True)
            if not code or not name or name.lower().startswith("select"):
                continue
            if code in seen:
                continue
            seen.add(code)
            benches.append({"code": code, "name": name})
    return benches


def fetch_benches() -> List[Dict[str, str]]:
    """Fetch the live bench list from the NCLT search form."""
    scraper = NCLTScraper(fetch_details=False)
    response = scraper._request("GET", scraper.listing_url)
    if response.status_code >= 400:
        raise ScraperUnavailableError(
            f"NCLT listing returned HTTP {response.status_code} for {scraper.listing_url}"
        )
    return parse_benches(response.text)


def get_benches(refresh: bool = False) -> List[Dict[str, str]]:
    """
    Return the bench list, using the local cache unless `refresh` is set.

    Falls back to the cache if a refresh attempt fails.
    """
    cached = load_benches()
    if cached and not refresh:
        return cached
    try:
        benches = fetch_benches()
    except ScraperUnavailableError as exc:
        if cached:
            logger.warning("Bench refresh failed (%s); using cached list.", exc)
            return cached
        raise
    if benches:
        save_benches(benches)
        logger.info("Cached %d bench(es) at %s", len(benches), bench_store_path())
    return benches or cached


def print_benches(benches: List[Dict[str, str]]) -> None:
    """Print the bench list in a stable, indexable format."""
    if not benches:
        print("No benches available.")
        return
    print(f"\n{BRAND_NAME} - {len(benches)} NCLT bench(es) available")
    print(f"(cached at {bench_store_path()})\n")
    for index, bench in enumerate(benches, start=1):
        print(f"  {index:>2}. {bench['name']}  [{bench['code']}]")
    print()


# --------------------------------------------------------------------------- #
# Interactive terminal helpers
# --------------------------------------------------------------------------- #
def _read_key() -> str:
    """Read one key from a raw-mode terminal, normalising arrow keys."""
    char = sys.stdin.read(1)
    if char == "\x1b":
        sequence = sys.stdin.read(2)
        return {"[A": "up", "[B": "down"}.get(sequence, "esc")
    if char in ("\r", "\n"):
        return "enter"
    if char == "\x03":
        return "ctrl-c"
    if char == "k":
        return "up"
    if char == "j":
        return "down"
    return char


def select_bench_interactive(
    benches: List[Dict[str, str]],
    title: str = "Select an NCLT bench",
    page_size: int = 15,
) -> str:
    """
    Show an arrow-key menu and return the selected bench name (or "" if cancelled).

    Falls back to a clear error when stdin is not a TTY (e.g. piped/cron).
    """
    if not benches:
        return ""
    if termios is None or not sys.stdin.isatty():
        logger.error("Interactive bench selection needs a TTY. Pass --bench <name> instead.")
        print_benches(benches)
        return ""

    options = [bench["name"] for bench in benches]
    codes = [bench["code"] for bench in benches]
    index = 0
    lines_rendered = 0
    fd = sys.stdin.fileno()
    old_settings = termios.tcgetattr(fd)
    try:
        tty.setraw(fd)
        print(f"\n{title} (Up/Down, Enter to select, q to cancel):")
        while True:
            total = len(options)
            start = max(0, min(index - page_size // 2, max(0, total - page_size)))
            end = min(total, start + page_size)
            output = []
            if lines_rendered:
                output.append(f"\x1b[{lines_rendered}A")
            for position in range(start, end):
                pointer = "> " if position == index else "  "
                output.append("\x1b[2K" + f"{pointer}{options[position]}  [{codes[position]}]")
            output.append("\x1b[2K" + f"  ({index + 1}/{total})")
            sys.stdout.write("\n".join(output) + "\n")
            sys.stdout.flush()
            lines_rendered = (end - start) + 1

            key = _read_key()
            if key == "up":
                index = (index - 1) % total
            elif key == "down":
                index = (index + 1) % total
            elif key == "enter":
                return options[index]
            elif key in ("q", "esc", "ctrl-c"):
                return ""
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)


def confirm_fetch(
    bench: str,
    date_label: str,
    fetch_details: bool,
    target: str,
) -> bool:
    """Show a summary of the pending fetch and require explicit confirmation."""
    print()
    print(f"{BRAND_NAME} is about to fetch NCLT order data:")
    print(f"  Bench        : {bench}")
    print(f"  Date range   : {date_label}")
    print(f"  Case details : {'on' if fetch_details else 'off'}")
    print(f"  Source       : {target}")
    try:
        answer = input("Proceed with this fetch? [y/N]: ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        return False
    return answer in ("y", "yes")


def format_date_range(start_date: str, end_date: str) -> str:
    """Human-readable date range label for confirmation prompts."""
    if start_date and end_date and start_date == end_date:
        return start_date
    return f"{start_date or '...'} -> {end_date or '...'}"


# --------------------------------------------------------------------------- #
# Manual test entrypoint: python scraper.py --date 2026-09-07 --bench "..."
# --------------------------------------------------------------------------- #
def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="TribunalPulse NCLT scraper self-test")
    parser.add_argument("--date", help="Single order date to query (YYYY-MM-DD).")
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
        nargs="?",
        const=LIST_BENCHES,
        default=None,
        help="NCLT bench name. Pass with no value (--bench) to list available benches.",
    )
    parser.add_argument(
        "--refresh-benches",
        action="store_true",
        help="Refresh the locally cached bench list from NCLT.",
    )
    parser.add_argument(
        "--html-file",
        help="Parse a saved NCLT listing HTML file instead of hitting the network (offline test).",
    )
    parser.add_argument(
        "--no-details",
        action="store_true",
        help="Skip per-case details enrichment (faster; no order PDF links).",
    )
    parser.add_argument(
        "--yes",
        "-y",
        action="store_true",
        help="Skip the confirmation prompt and fetch immediately.",
    )
    parser.add_argument("--log-level", default="DEBUG", help="Logging level.")
    return parser


def _log_orders(orders: List[RawOrder]) -> None:
    logger.info("Parsed %d order(s):", len(orders))
    for index, order in enumerate(orders, start=1):
        logger.info(
            "%d. case_no=%r title=%r date=%r status=%r next=%r pdf=%s",
            index,
            order.case_no,
            order.title[:80],
            order.order_date,
            order.status or "-",
            order.next_listing_date or "-",
            order.pdf_url or "-",
        )


def main(argv: Optional[List[str]] = None) -> int:
    args = _build_parser().parse_args(argv)
    settings = get_settings()
    setup_logging(args.log_level)
    print_banner(["Module: scraper"])

    # -- Offline fixture path (no network, no confirmation) ----------------- #
    if args.html_file:
        logger.info("Offline fixture: %s", args.html_file)
        with open(args.html_file, "r", encoding="utf-8") as handle:
            html = handle.read()
        orders = NCLTScraper(fetch_details=False).parse_orders(
            html,
            bench=args.bench if args.bench not in (None, LIST_BENCHES) else settings.nclt_bench,
            order_date=args.date or settings.effective_order_date,
        )
        _log_orders(orders)
        return 0

    # -- `--bench` with no value: list and cache the available benches ------ #
    if args.bench == LIST_BENCHES:
        try:
            benches = get_benches(refresh=args.refresh_benches)
        except ScraperUnavailableError as exc:
            logger.error("Could not fetch bench list from NCLT: %s", exc)
            return 1
        print_benches(benches)
        return 0

    # Optional explicit refresh of the cache before continuing.
    if args.refresh_benches:
        try:
            print_benches(get_benches(refresh=True))
        except ScraperUnavailableError as exc:
            logger.warning("Bench refresh failed: %s", exc)

    # -- Resolve the bench (interactive when omitted) ----------------------- #
    if args.bench:
        bench = args.bench
    else:
        try:
            benches = get_benches()
        except ScraperUnavailableError as exc:
            logger.error("No bench supplied and the bench list could not be fetched: %s", exc)
            return 1
        if not benches:
            logger.error("No benches available. Run `python scraper.py --bench` to fetch them.")
            return 1
        bench = select_bench_interactive(benches)
        if not bench:
            logger.info("No bench selected. Exiting without fetching.")
            return 0

    # -- Resolve the date range (single --date or --from/--to) ------------- #
    if args.start_date or args.end_date:
        start_date = args.start_date or args.end_date
        end_date = args.end_date or args.start_date
        order_date = start_date
    else:
        start_date = end_date = args.date or settings.effective_order_date
        order_date = start_date
    fetch_details = not args.no_details
    date_label = format_date_range(start_date, end_date)

    # -- Confirmation gate: nothing is fetched until the user agrees -------- #
    if not args.yes and not confirm_fetch(bench, date_label, fetch_details, settings.order_url):
        logger.info("Aborted by user. No data was fetched.")
        return 0

    scraper = NCLTScraper(fetch_details=fetch_details)
    try:
        orders = scraper.fetch_orders(
            order_date=order_date,
            bench=bench,
            start_date=start_date,
            end_date=end_date,
        )
    except ScraperUnavailableError as exc:
        logger.warning("NCLT source unavailable: %s", exc)
        return 0

    _log_orders(orders)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
