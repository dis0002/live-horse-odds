import logging
from typing import Any, Dict, List, Optional
import requests

from .config import (
    DEFAULT_HEADERS,
    FIXED_ODDS_POOL_MAP,
    GRAPHQL_ENDPOINT,
    LOCAL_VENUES,
    POOL_TYPE_MAP,
)
from .parsers import parse_last_update, parse_race_conditions

logger = logging.getLogger(__name__)

PM_ODDS_QUERY = """
query racing($date: String, $venueCode: String, $raceNo: Int, $oddsTypes: [OddsType]) {
  raceMeetings(date: $date, venueCode: $venueCode) {
    id
    date
    venueCode
    races(raceNo: $raceNo) {
      no
      postTime
      raceName_en
      distance
      raceClass_en
      go_en
      track_en
      course_en
      runners {
        no
        name_en
        barrierDrawNumber
        jockey {
          code
          name_en
        }
        trainer {
          code
          name_en
        }
        scratched
      }
    }
    pmPools(raceNo: $raceNo, oddsTypes: $oddsTypes) {
      id
      oddsType
      status
      sellStatus
      lastUpdateTime
      investment
      oddsNodes {
        combString
        oddsValue
        hotFavourite
        oddsDropValue
      }
    }
  }
}
"""

FO_ODDS_QUERY = """
query racing($date: String, $venueCode: String, $oddsTypes: [OddsType]) {
  raceMeetings(date: $date, venueCode: $venueCode) {
    id
    date
    venueCode
    races {
      no
      postTime
      raceName_en
      distance
      raceClass_en
      go_en
      track_en
      course_en
    }
    foPools(oddsTypes: $oddsTypes) {
      id
      oddsType
      status
      sellStatus
      lastUpdateTime
      oddsNodes {
        combString
        name_en
        oddsValue
        hotFavourite
        scratched
      }
    }
  }
}
"""


class HKJCGraphQLClient:
    def __init__(self, timeout: int = 15):
        self.session = requests.Session()
        self.session.headers.update(DEFAULT_HEADERS)
        self.timeout = timeout

    def fetch_race_data(
        self,
        date_str: str,
        venue: str,
        race_no: int,
        bet_slug: str,
    ) -> Optional[Dict[str, Any]]:
        venue = venue.upper()
        bet_slug = bet_slug.lower()

        if venue not in LOCAL_VENUES:
            raise ValueError(f"Non-local venue '{venue}' excluded. Only {LOCAL_VENUES} are supported.")

        odds_types = POOL_TYPE_MAP.get(bet_slug)
        if not odds_types:
            raise ValueError(f"Unsupported bet slug '{bet_slug}'. Valid: {list(POOL_TYPE_MAP.keys())}")

        self.session.headers["Referer"] = f"https://bet.hkjc.com/en/racing/{bet_slug}/{date_str}/{venue}/{race_no}"

        is_fixed_odds = bet_slug in FIXED_ODDS_POOL_MAP
        query_str = FO_ODDS_QUERY if is_fixed_odds else PM_ODDS_QUERY
        variables: Dict[str, Any] = {
            "date": date_str,
            "venueCode": venue,
            "oddsTypes": odds_types,
        }
        if not is_fixed_odds:
            variables["raceNo"] = int(race_no)

        payload = {
            "operationName": "racing",
            "query": query_str,
            "variables": variables,
        }

        try:
            resp = self.session.post(GRAPHQL_ENDPOINT, json=payload, timeout=self.timeout)
            if resp.status_code != 200:
                logger.warning(
                    "GraphQL HTTP %s for %s %s R%s (%s): %s",
                    resp.status_code, date_str, venue, race_no, bet_slug, resp.text[:200]
                )
                return None
            body = resp.json()
        except Exception as exc:
            logger.warning("GraphQL HTTP/JSON failure for %s %s R%s (%s): %s", date_str, venue, race_no, bet_slug, exc)
            return None

        if "errors" in body or not body.get("data", {}).get("raceMeetings"):
            logger.warning("GraphQL rejected or returned empty meetings: %s", body.get("errors"))
            return None

        meetings = body["data"]["raceMeetings"]
        local_meetings = [m for m in meetings if m.get("venueCode", "").upper() in LOCAL_VENUES]
        if not local_meetings:
            return None

        return self._normalize_response(local_meetings[0], date_str, venue, race_no, bet_slug)

    def _normalize_response(
        self,
        meeting: Dict[str, Any],
        date_str: str,
        venue: str,
        race_no: int,
        bet_slug: str,
    ) -> Optional[Dict[str, Any]]:
        races = meeting.get("races") or []
        race_info = next((r for r in races if int(r.get("no", -1)) == int(race_no)), races[0] if races else None)
        if not race_info:
            return None

        dt_parts = date_str.split("-")
        short_date = f"{dt_parts[2]}/{dt_parts[1]}" if len(dt_parts) == 3 else date_str
        post_time = ""
        if race_info.get("postTime") and "T" in race_info["postTime"]:
            post_time = race_info["postTime"].split("T")[1][:5]

        synthesized_banner = ", ".join(
            filter(
                None,
                [
                    short_date,
                    post_time,
                    race_info.get("raceClass_en"),
                    f"{race_info['distance']}m" if race_info.get("distance") else None,
                    race_info.get("track_en"),
                    race_info.get("raceName_en"),
                    f'"{race_info["course_en"]}" Course' if race_info.get("course_en") else None,
                    race_info.get("go_en"),
                ],
            )
        )
        conditions = parse_race_conditions(synthesized_banner, venue, race_no)
        conditions["race_date"] = date_str

        runner_map = {}
        for r in race_info.get("runners") or []:
            jockey_obj = r.get("jockey") or {}
            trainer_obj = r.get("trainer") or {}
            runner_map[str(r["no"])] = {
                "horse_name": r.get("name_en"),
                "draw": r.get("barrierDrawNumber"),
                "jockey": jockey_obj.get("name_en"),
                "trainer": trainer_obj.get("name_en"),
                "scratched": r.get("scratched", False),
            }

        odds_rows: List[Dict[str, Any]] = []
        turnover_rows: List[Dict[str, Any]] = []
        latest_update_ts: Optional[str] = None

        if bet_slug in FIXED_ODDS_POOL_MAP:
            fo_pools = meeting.get("foPools") or []
            if not fo_pools:
                return None

            for pool in fo_pools:
                pool_type = pool.get("oddsType")
                pool_update = parse_last_update(pool.get("lastUpdateTime"))
                if pool_update:
                    latest_update_ts = pool_update

                for node in pool.get("oddsNodes") or []:
                    participant_name = node.get("name_en")
                    odds_rows.append(
                        {
                            **conditions,
                            "source": "graphql",
                            "bet_page": bet_slug,
                            "pool_type": pool_type,
                            "combination": str(node.get("combString", "")),
                            "participant_name": participant_name,
                            "horse_name": None,
                            "draw": None,
                            "jockey": participant_name if pool_type == "JKC" else None,
                            "trainer": participant_name if pool_type == "TNC" else None,
                            "scratched": node.get("scratched", False),
                            "odds": node.get("oddsValue"),
                            "hot_favourite": node.get("hotFavourite"),
                            "odds_drop": None,
                            "last_update": pool_update,
                        }
                    )
        else:
            pools = meeting.get("pmPools") or []
            if not pools:
                return None

            for pool in pools:
                pool_type = pool.get("oddsType")
                pool_update = parse_last_update(pool.get("lastUpdateTime"))
                if pool_update:
                    latest_update_ts = pool_update

                turnover_rows.append(
                    {
                        **conditions,
                        "source": "graphql",
                        "pool_type": pool_type,
                        "pool_status": pool.get("status"),
                        "sell_status": pool.get("sellStatus"),
                        "turnover_hkd": pool.get("investment"),
                        "last_update": pool_update,
                    }
                )

                for node in pool.get("oddsNodes") or []:
                    comb = str(node.get("combString", ""))
                    runner_meta = runner_map.get(comb, {})
                    odds_rows.append(
                        {
                            **conditions,
                            "source": "graphql",
                            "bet_page": bet_slug,
                            "pool_type": pool_type,
                            "combination": comb,
                            "participant_name": None,
                            "horse_name": runner_meta.get("horse_name"),
                            "draw": runner_meta.get("draw"),
                            "jockey": runner_meta.get("jockey"),
                            "trainer": runner_meta.get("trainer"),
                            "scratched": runner_meta.get("scratched"),
                            "odds": node.get("oddsValue"),
                            "hot_favourite": node.get("hotFavourite"),
                            "odds_drop": node.get("oddsDropValue"),
                            "last_update": pool_update,
                        }
                    )

        return {
            "conditions": conditions,
            "last_update": latest_update_ts,
            "odds": odds_rows,
            "turnover": turnover_rows,
        }
