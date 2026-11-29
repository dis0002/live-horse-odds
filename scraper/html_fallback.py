import logging
import re
from typing import Any, Dict, List, Optional
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright

from .config import BASE_WEB_URL, LOCAL_VENUES
from .parsers import parse_last_update, parse_race_conditions

logger = logging.getLogger(__name__)


class HKJCHtmlFallbackScraper:
    def __init__(self, headless: bool = True, timeout_ms: int = 25000):
        self.headless = headless
        self.timeout_ms = timeout_ms

    def scrape_page(
        self,
        date_str: str,
        venue: str,
        race_no: int,
        bet_slug: str,
    ) -> Optional[Dict[str, Any]]:
        venue = venue.upper()
        if venue not in LOCAL_VENUES:
            raise ValueError(f"Non-local venue '{venue}' excluded. Only {LOCAL_VENUES} are supported.")

        url = f"{BASE_WEB_URL}/{bet_slug}/{date_str}/{venue}/{race_no}"
        logger.info("Falling back to headless browser HTML scrape: %s", url)

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=self.headless)
            context = browser.new_context(
                viewport={"width": 1440, "height": 900},
                locale="en-HK",
                timezone_id="Asia/Hong_Kong",
            )
            page = context.new_page()

            try:
                page.goto(url, wait_until="networkidle", timeout=self.timeout_ms)
                # Wait for either odds table or Last Update indicator to hydrate
                page.wait_for_selector("text=/Last Update/i", timeout=10000)
            except Exception as exc:
                logger.warning("Timed out waiting for full hydration on %s: %s", url, exc)

            html = page.content()
            browser.close()

        return self._parse_html(html, date_str, venue, race_no, bet_slug)

    def _parse_html(
        self,
        html: str,
        date_str: str,
        venue: str,
        race_no: int,
        bet_slug: str,
    ) -> Dict[str, Any]:
        soup = BeautifulSoup(html, "html.parser")
        full_text = soup.get_text(" ", strip=True)

        # 1. Extract "Last Update: 29/11/2026 14:26"
        last_update = parse_last_update(full_text)

        # 2. Extract race conditions banner (matches pattern: DD/MM, DAY, HH:MM, Class...)
        banner_match = re.search(
            r"(\d{1,2}/\d{1,2}\s*,\s*(?:MON|TUE|WED|THU|FRI|SAT|SUN)\s*,\s*\d{1,2}:\d{2}[^|•\n]{10,180})",
            full_text,
            re.IGNORECASE,
        )
        raw_banner = banner_match.group(1) if banner_match else ""
        conditions = parse_race_conditions(raw_banner, venue, race_no)
        conditions["race_date"] = date_str

        odds_rows: List[Dict[str, Any]] = []
        turnover_rows: List[Dict[str, Any]] = []

        # 3. Parse tables from rendered DOM
        tables = soup.find_all("table")
        for idx, table in enumerate(tables):
            headers = [th.get_text(" ", strip=True) for th in table.find_all("th")]
            rows = table.find_all("tr")

            for tr in rows:
                cells = [td.get_text(" ", strip=True) for td in tr.find_all(["td", "th"])]
                if not cells or cells == headers:
                    continue

                if bet_slug.lower() == "turnover":
                    # Turnover table typically holds Pool Name and Investment Amount
                    if len(cells) >= 2 and re.search(r"\d", cells[-1]):
                        amount_clean = re.sub(r"[^\d.]", "", cells[-1])
                        turnover_rows.append(
                            {
                                **conditions,
                                "source": "html_fallback",
                                "pool_type": cells[0],
                                "pool_status": None,
                                "sell_status": None,
                                "turnover_hkd": float(amount_clean) if amount_clean else None,
                                "last_update": last_update,
                            }
                        )
                else:
                    # Odds table (WP, WPQ, TRI, TCE, FCT, FF, DT, TBL, DBL, QTT, 6UP)
                    row_record: Dict[str, Any] = {
                        **conditions,
                        "source": "html_fallback",
                        "bet_page": bet_slug,
                        "table_index": idx,
                        "last_update": last_update,
                    }
                    if headers and len(headers) == len(cells):
                        for h, val in zip(headers, cells):
                            col_key = re.sub(r"\W+", "_", h.lower()).strip("_") or f"col_{len(row_record)}"
                            row_record[col_key] = val
                    else:
                        for c_i, val in enumerate(cells):
                            row_record[f"col_{c_i}"] = val
                    odds_rows.append(row_record)

        return {
            "conditions": conditions,
            "last_update": last_update,
            "odds": odds_rows,
            "turnover": turnover_rows,
        }
