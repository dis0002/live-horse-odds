import argparse
import logging
import time
from pathlib import Path
from typing import List
import pandas as pd

from scraper.config import LOCAL_VENUES
from scraper.graphql_client import HKJCGraphQLClient
from scraper.html_fallback import HKJCHtmlFallbackScraper
from scraper.parsers import normalize_date_str

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger(__name__)

ALL_BET_SLUGS = [
    "wp", "wpq", "tri", "tce", "fct", "ff",
    "dt", "tbl", "dbl", "qtt", "6up",
    "jkc", "tnc",
]


def scrape_meeting_races(
    date_str: str,
    venue: str,
    races: List[int],
    bet_slugs: List[str],
    output_dir: Path,
    delay_sec: float = 0.5,
) -> None:
    date_str = normalize_date_str(date_str)
    venue = venue.upper()
    if venue not in LOCAL_VENUES:
        raise ValueError(f"Venue '{venue}' is not a local Hong Kong venue (must be ST or HV).")

    gql_client = HKJCGraphQLClient()
    all_odds = []
    all_turnover = []

    with HKJCHtmlFallbackScraper(headless=True) as browser_scraper:
        for race_no in races:
            for slug in bet_slugs:
                logger.info("Scraping %s | %s | Race %d | Pool: %s", date_str, venue, race_no, slug)
                data = gql_client.fetch_race_data(date_str, venue, race_no, slug)

                if data is None or not data.get("odds"):
                    data = browser_scraper.scrape_page(date_str, venue, race_no, slug)

                if data and data.get("odds"):
                    all_odds.extend(data["odds"])

                time.sleep(delay_sec)

            logger.info("Scraping %s | %s | Race %d | Turnover", date_str, venue, race_no)
            turnover_data = gql_client.fetch_race_data(date_str, venue, race_no, "turnover")
            if turnover_data is None or not turnover_data.get("turnover"):
                turnover_data = browser_scraper.scrape_page(date_str, venue, race_no, "turnover")

            if turnover_data and turnover_data.get("turnover"):
                all_turnover.extend(turnover_data["turnover"])

            time.sleep(delay_sec)

    output_dir.mkdir(parents=True, exist_ok=True)

    if all_odds:
        odds_df = pd.DataFrame(all_odds)
        odds_path = output_dir / f"hkjc_odds_{date_str}_{venue}.csv"
        odds_df.to_csv(odds_path, index=False, encoding="utf-8-sig")
        logger.info("Saved %d odds rows -> %s", len(odds_df), odds_path)
    else:
        logger.warning("No odds rows collected for %s %s.", date_str, venue)

    if all_turnover:
        turnover_df = pd.DataFrame(all_turnover)
        turnover_path = output_dir / f"hkjc_turnover_{date_str}_{venue}.csv"
        turnover_df.to_csv(turnover_path, index=False, encoding="utf-8-sig")
        logger.info("Saved %d turnover rows -> %s", len(turnover_df), turnover_path)
    else:
        logger.warning("No turnover rows collected for %s %s.", date_str, venue)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="HKJC Local Horse Racing Odds & Turnover Scraper")
    parser.add_argument("--date", required=True, help="Race date in YYYY-MM-DD format (e.g., 2026-11-29)")
    parser.add_argument("--venue", required=True, choices=["ST", "HV"], help="Local venue code: ST or HV")
    parser.add_argument("--races", nargs="+", type=int, default=[1], help="Race numbers to scrape (e.g., 1 2 3)")
    parser.add_argument(
        "--pools",
        nargs="+",
        default=ALL_BET_SLUGS,
        choices=ALL_BET_SLUGS,
        help="Bet pool slugs to scrape",
    )
    parser.add_argument("--out", type=Path, default=Path("data"), help="Output directory for CSVs")
    args = parser.parse_args()

    scrape_meeting_races(
        date_str=args.date,
        venue=args.venue,
        races=args.races,
        bet_slugs=args.pools,
        output_dir=args.out,
    )
