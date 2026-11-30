import logging
import re
from typing import Any, Dict, List, Optional
from bs4 import BeautifulSoup
from playwright.sync_api import Browser, BrowserContext, Response, sync_playwright

from .config import BASE_WEB_URL, LOCAL_VENUES
from .parsers import normalize_date_str, parse_last_update, parse_race_conditions

logger = logging.getLogger(__name__)


class HKJCHtmlFallbackScraper:
    def __init__(self, headless: bool = True, timeout_ms: int = 30000):
        self.headless = headless
        self.timeout_ms = timeout_ms
        self._playwright = None
        self._browser: Optional[Browser] = None
        self._context: Optional[BrowserContext] = None

    def __enter__(self):
        self._playwright = sync_playwright().start()
        self._browser = self._playwright.chromium.launch(
            headless=self.headless,
            args=["--disable-blink-features=AutomationControlled"],
        )
        self._context = self._browser.new_context(
            viewport={"width": 1440, "height": 900},
            locale="en-HK",
            timezone_id="Asia/Hong_Kong",
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
        )
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        if self._context:
            self._context.close()
        if self._browser:
            self._browser.close()
        if self._playwright:
            self._playwright.stop()

    def scrape_page(
        self,
        date_str: str,
        venue: str,
        race_no: int,
        bet_slug: str,
    ) -> Optional[Dict[str, Any]]:
        date_str = normalize_date_str(date_str)
        venue = venue.upper()
        if venue not in LOCAL_VENUES:
            raise ValueError(f"Non-local venue '{venue}' excluded. Only {LOCAL_VENUES} are supported.")

        if self._context is None:
            raise RuntimeError("HKJCHtmlFallbackScraper must be used inside a 'with' context manager.")

        url = f"{BASE_WEB_URL}/{bet_slug}/{date_str}/{venue}/{race_no}"
        logger.info("Browser scraping (XHR + DOM): %s", url)

        captured_gql_payloads: List[Dict[str, Any]] = []
        page = self._context.new_page()

        def handle_response(response: Response):
            if "graphql" in response.url and response.status == 200:
                try:
                    data = response.json()
                    if isinstance(data, dict) and "data" in data:
                        captured_gql_payloads.append(data["data"])
                except Exception:
                    pass

        page.on("response", handle_response)

        try:
            page.goto(url, wait_until="domcontentloaded", timeout=self.timeout_ms)
            # Wait for either odds table or Last Update banner to render
            page.wait_for_selector("table, text=/Last Update/i", timeout=15000)
            page.wait_for_timeout(1200)  # allow final odds XHRs to settle
        except Exception as exc:
            logger.warning("Partial load on %s: %s", url, exc)

        html = page.content()
        page.close()

        return self._parse_combined(html, captured_gql_payloads, date_str, venue, race_no, bet_slug)

    def _parse_combined(
        self,
        html: str,
        gql_payloads: List[Dict[str, Any]],
        date_str: str,
        venue: str,
        race_no: int,
        bet_slug: str,
    ) -> Dict[str, Any]:
        soup = BeautifulSoup(html, "html.parser")
        full_text = soup.get_text(" ", strip=True)

        # 1. Extract "Last Update: DD/MM/YYYY HH:MM"
        last_update = parse_last_update(full_text)

        # 2. Extract race conditions banner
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

        # 3. First extract structured pools from intercepted browser GraphQL responses
        for payload in gql_payloads:
            meetings = payload.get("raceMeetings") or []
            for m in meetings:
                if m.get("venueCode", "").upper() != venue:
                    continue

                # Update conditions from API if DOM banner was missing
                races = m.get("races") or []
                race_info = next((r for r in races if int(r.get("no", -1)) == int(race_no)), None)
                if race_info and not conditions.get("race_name"):
                    conditions["race_name"] = race_info.get("raceName_en")
                    conditions["race_class"] = race_info.get("raceClass_en")
                    conditions["distance"] = f"{race_info['distance']}m" if race_info.get("distance") else None
                    conditions["surface"] = race_info.get("track_en")
                    conditions["course"] = f'"{race_info["course_en"]}" Course' if race_info.get("course_en") else None
                    conditions["going"] = race_info.get("go_en")

                # Parimutuel pools (pmPools)
                for pool in m.get("pmPools") or []:
                    pool_type = pool.get("oddsType")
                    pool_ts = parse_last_update(pool.get("lastUpdateTime")) or last_update
                    if pool_ts:
                        last_update = pool_ts

                    if pool.get("investment") is not None:
                        turnover_rows.append(
                            {
                                **conditions,
                                "source": "browser_graphql",
                                "pool_type": pool_type,
                                "pool_status": pool.get("status"),
                                "sell_status": pool.get("sellStatus"),
                                "turnover_hkd": pool.get("investment"),
                                "last_update": pool_ts,
                            }
                        )

                    for node in pool.get("oddsNodes") or []:
                        odds_rows.append(
                            {
                                **conditions,
                                "source": "browser_graphql",
                                "bet_page": bet_slug,
                                "pool_type": pool_type,
                                "combination": str(node.get("combString", "")),
                                "odds": node.get("oddsValue"),
                                "hot_favourite": node.get("hotFavourite"),
                                "odds_drop": node.get("oddsDropValue"),
                                "last_update": pool_ts,
                            }
                        )

                # Fixed-odds challenge pools (foPools: JKC / TNC)
                for pool in m.get("foPools") or []:
                    pool_type = pool.get("oddsType")
                    pool_ts = parse_last_update(pool.get("lastUpdateTime")) or last_update
                    if pool_ts:
                        last_update = pool_ts

                    for node in pool.get("oddsNodes") or []:
                        odds_rows.append(
                            {
                                **conditions,
                                "source": "browser_graphql",
                                "bet_page": bet_slug,
                                "pool_type": pool_type,
                                "combination": str(node.get("combString", "")),
                                "participant_name": node.get("name_en"),
                                "odds": node.get("oddsValue"),
                                "hot_favourite": node.get("hotFavourite"),
                                "last_update": pool_ts,
                            }
                        )

        # 4. If browser GraphQL interception yielded no rows, parse rendered HTML tables
        if (bet_slug == "turnover" and not turnover_rows) or (bet_slug != "turnover" and not odds_rows):
            tables = soup.find_all("table")
            for idx, table in enumerate(tables):
                headers = [th.get_text(" ", strip=True) for th in table.find_all("th")]
                for tr in table.find_all("tr"):
                    cells = [td.get_text(" ", strip=True) for td in tr.find_all(["td", "th"])]
                    if not cells or cells == headers:
                        continue

                    if bet_slug == "turnover":
                        if len(cells) >= 2 and re.search(r"\d", cells[-1]):
                            amount_clean = re.sub(r"[^\d.]", "", cells[-1])
                            turnover_rows.append(
                                {
                                    **conditions,
                                    "source": "html_dom",
                                    "pool_type": cells[0],
                                    "turnover_hkd": float(amount_clean) if amount_clean else None,
                                    "last_update": last_update,
                                }
                            )
                    else:
                        row_record: Dict[str, Any] = {
                            **conditions,
                            "source": "html_dom",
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
