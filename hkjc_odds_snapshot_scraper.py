import os
import re
import sys
import json
import time
from datetime import datetime, timezone, timedelta
import pandas as pd
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright


SINGLE_RACE_POOLS = ["wp", "wpq", "tri", "tce", "fct", "ff", "qtt"]
MULTI_AND_SPECIAL_POOLS = ["dbl", "dt", "tbl", "6up", "jkc", "tnc"]

ALL_GRAPHQL_ODDS_TYPES = [
    "WIN", "PLA", "QIN", "QPL", "TRI", "TCE", "FCT", "F-F", "QTT",
    "DBL", "D-T", "TBL", "6UP", "JKC", "TNC"
]

POOL_CODE_NORMALIZE = {
    "WIN": "win",
    "PLA": "pla",
    "PLACE": "pla",
    "QIN": "qin",
    "QPL": "qpl",
    "TRI": "tri",
    "TCE": "tce",
    "FCT": "fct",
    "F-F": "ff",
    "FF": "ff",
    "QTT": "qtt",
    "DBL": "dbl",
    "D-T": "dt",
    "DT": "dt",
    "TBL": "tbl",
    "6UP": "6up",
    "JKC": "jkc",
    "TNC": "tnc"
}

VALID_GOINGS = (
    "GOOD TO FIRM", "GOOD TO YIELDING", "YIELDING TO SOFT",
    "WET FAST", "WET SLOW", "GOOD", "FIRM", "YIELDING",
    "SOFT", "HEAVY", "FAST", "SLOW"
)

CONDITION_COLUMNS = [
    "race_id", "race_date", "venue", "race_no",
    "date_short", "day_of_week", "post_time",
    "race_class", "distance_m", "surface",
    "race_name", "course", "going",
    "last_update", "scraped_at_hkt"
]

ODDS_COLUMNS = [
    "race_id", "race_date", "venue", "race_no",
    "pool", "combination", "odds_or_value",
    "source_type", "last_update", "scraped_at_hkt"
]

TURNOVER_COLUMNS = [
    "race_id", "race_date", "venue", "race_no",
    "pool_name", "turnover_hkd",
    "source_type", "last_update", "scraped_at_hkt"
]


class HKJCOddsSnapshotScraper:
    def __init__(
        self,
        headless=True,
        delay_sec=0.6,
        conditions_csv="hkjc_race_conditions.csv",
        odds_csv="hkjc_all_pool_odds.csv",
        turnover_csv="hkjc_pool_turnover.csv"
    ):
        self.headless = headless
        self.delay_sec = delay_sec
        self.conditions_csv = conditions_csv
        self.odds_csv = odds_csv
        self.turnover_csv = turnover_csv
        self.base_url = "https://bet.hkjc.com/en/racing"
        self.graphql_url = "https://info.cld.hkjc.com/graphql/base/v1/"

    @staticmethod
    def _now_hkt_str():
        return datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")

    @staticmethod
    def _clean_text(text):
        return re.sub(r"\s+", " ", text).strip() if text else ""

    @staticmethod
    def _normalize_date(date_input):
        s = str(date_input).strip().replace("/", "-")
        dt = datetime.strptime(s, "%Y-%m-%d")
        return dt.strftime("%Y-%m-%d")

    @staticmethod
    def _extract_last_update(text):
        m = re.search(r"Last\s*Update\s*:\s*(\d{1,2}/\d{1,2}/\d{4}\s+\d{1,2}:\d{2})", text, re.IGNORECASE)
        return m.group(1).strip() if m else ""

    @staticmethod
    def _format_iso_to_hk_ts(raw_ts):
        if not raw_ts:
            return ""
        s = str(raw_ts).strip()
        if re.match(r"^\d{1,2}/\d{1,2}/\d{4}\s+\d{1,2}:\d{2}", s):
            return s[:16]
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
            hk_dt = dt.astimezone(timezone(timedelta(hours=8)))
            return hk_dt.strftime("%d/%m/%Y %H:%M")
        except Exception:
            return s

    @staticmethod
    def _unwrap_scalar(val):
        if val is None:
            return None
        if isinstance(val, dict):
            for k in ("oddsValue", "value", "odds", "currentOdds", "amount", "turnover"):
                if val.get(k) is not None:
                    return str(val[k]).strip()
            return None
        return str(val).strip()

    @staticmethod
    def _norm_pool_name(raw_pool, fallback_code=""):
        if not raw_pool:
            return fallback_code
        up = str(raw_pool).strip().upper()
        return POOL_CODE_NORMALIZE.get(up, up.lower())

    def _parse_race_conditions(self, body_text, iso_date, venue, race_no, last_update):
        """
        精準解析賽事條件並嚴格截斷任何計算機/賠率表UI文字，確保各欄位純淨：
        例: '29/11, SUN, 13:45, Class 4, 1200m, TURF, CHEVALIER COLD STORAGE & LOGISTICS HANDICAP, "C" Course, GOOD'
        """
        dt_obj = datetime.strptime(iso_date, "%Y-%m-%d")
        record = {
            "race_id": f"{iso_date.replace('-', '')}_{venue}_R{race_no:02d}",
            "race_date": iso_date,
            "venue": venue,
            "race_no": race_no,
            "date_short": dt_obj.strftime("%d/%m"),
            "day_of_week": dt_obj.strftime("%a").upper(),
            "post_time": "",
            "race_class": "",
            "distance_m": "",
            "surface": "",
            "race_name": "",
            "course": "",
            "going": "",
            "last_update": last_update,
            "scraped_at_hkt": self._now_hkt_str()
        }

        ui_stop_regex = (
            r'\b(?:'
            r'Clear All|Add|Stake Calculator|No\.?\s*of Bets|Unit Bet|Bet Total|'
            r'No\.?\s*Colour|Horse Name|Jockey|Trainer|Win|Place|Quinella|'
            r'Last Update|Sectional|Race Card|All Up|Formula|Select All|Pool'
            r')\b'
        )
        cleaned_scope = re.split(ui_stop_regex, body_text, maxsplit=1, flags=re.IGNORECASE)[0]

        cond_pattern = re.search(
            r'(\d{1,2}/\d{1,2})\s*,\s*(MON|TUE|WED|THU|FRI|SAT|SUN)\s*,\s*(\d{1,2}:\d{2})\s*,\s*(.+)$',
            cleaned_scope,
            re.IGNORECASE
        )

        if cond_pattern:
            record["date_short"] = cond_pattern.group(1).strip()
            record["day_of_week"] = cond_pattern.group(2).strip().upper()
            record["post_time"] = cond_pattern.group(3).strip()
            tail_str = cond_pattern.group(4).strip()

            parts = [p.strip() for p in tail_str.split(",") if p.strip()]
            remaining_parts = []

            for p in parts:
                p_up = p.upper().strip()
                if re.match(r'^CLASS\s*\d', p_up) or "GRIFFIN" in p_up or "GROUP" in p_up or "RESTRICTED" in p_up:
                    record["race_class"] = p
                elif re.match(r'^\d{3,4}\s*M$', p_up):
                    record["distance_m"] = re.sub(r'[^\d]', '', p)
                elif p_up in ("TURF", "ALL WEATHER TRACK", "ALL WEATHER", "AWT"):
                    record["surface"] = "AWT" if ("WEATHER" in p_up or p_up == "AWT") else "TURF"
                elif "COURSE" in p_up or re.match(r'^"?[A-C](?:\+\d)?"?$', p_up):
                    record["course"] = p.replace('"', '').replace("Course", "").replace("course", "").strip().upper()
                elif p_up in VALID_GOINGS:
                    record["going"] = p_up
                else:
                    matched_g = None
                    for g_kw in VALID_GOINGS:
                        if p_up.endswith(" " + g_kw):
                            matched_g = g_kw
                            p = p[:-(len(g_kw))].strip(" ,-")
                            break
                    if matched_g and not record["going"]:
                        record["going"] = matched_g
                    if p:
                        remaining_parts.append(p)

            if remaining_parts:
                record["race_name"] = ", ".join(remaining_parts)

        return record

    def _fetch_all_via_batch_graphql(self, page, iso_date, venue_filter=None):
        """
        透過 Playwright context.request.post() 直接向 HKJC GraphQL 發送批次查詢，
        完全繞過瀏覽器頁面內 JS 的 CORS 限制，同時繼承瀏覽器 Session 與 Headers。
        """
        gql_query = """
        query BatchRaceMeetingOdds($date: String!, $venueCode: String, $oddsTypes: [OddsType]) {
          raceMeetings(date: $date, venueCode: $venueCode) {
            id
            date
            venueCode
            status
            races {
              no
              postTime
              raceName_en
              distance
              raceClass_en
              go_en
              course_en
              track_en
              runners {
                no
                name_en
                status
                winOdds
                plaOdds
              }
              pools {
                id
                oddsType
                status
                lastUpdateTime
                turnover
                oddsNodes {
                  combString
                  oddsValue
                }
              }
            }
            pmPools {
              id
              oddsType
              status
              lastUpdateTime
              turnover
              oddsNodes {
                combString
                oddsValue
              }
            }
          }
        }
        """

        variables = {
            "date": iso_date,
            "venueCode": venue_filter if venue_filter in ("ST", "HV") else None,
            "oddsTypes": ALL_GRAPHQL_ODDS_TYPES
        }

        try:
            api_resp = page.context.request.post(
                self.graphql_url,
                headers={
                    "content-type": "application/json",
                    "accept": "application/json",
                    "origin": "https://bet.hkjc.com",
                    "referer": "https://bet.hkjc.com/"
                },
                data={
                    "query": gql_query,
                    "variables": variables
                },
                timeout=20000
            )
            return {"status": api_resp.status, "body": api_resp.text()}
        except Exception as e:
            return {"status": 0, "body": str(e)}

    def _parse_batch_graphql_response(self, gql_resp, iso_date, venue_override=None, target_race_nos=None):
        """
        解析單次 Batch GraphQL 回應，回傳 (detected_venue, race_nos, conditions, odds_rows, turnover_rows, debug_msg)
        """
        if gql_resp.get("status") != 200:
            return None, [], [], [], [], f"HTTP {gql_resp.get('status')}: {gql_resp.get('body', '')[:220]}"

        try:
            payload = json.loads(gql_resp["body"])
        except Exception as e:
            return None, [], [], [], [], f"JSON解析失敗: {e}"

        if "errors" in payload and not payload.get("data"):
            err_msg = payload["errors"][0].get("message", "") if payload["errors"] else ""
            return None, [], [], [], [], f"GraphQL Schema 錯誤: {err_msg[:220]}"

        meetings = (payload.get("data") or {}).get("raceMeetings") or []
        local_meeting = None
        for m in meetings:
            v_code = str(m.get("venueCode") or "").upper()
            if v_code in ("ST", "HV"):
                if not venue_override or v_code == venue_override:
                    local_meeting = m
                    break

        if not local_meeting:
            return None, [], [], [], [], "Batch GraphQL 未回傳本地 ST/HV 賽馬日"

        venue = str(local_meeting["venueCode"]).upper()
        races = local_meeting.get("races") or []
        dt_obj = datetime.strptime(iso_date, "%Y-%m-%d")
        now_ts = self._now_hkt_str()

        conditions = []
        odds_rows = []
        turnover_rows = []
        available_races = []

        for r in races:
            r_no = int(r.get("no") or 0)
            if r_no <= 0:
                continue
            available_races.append(r_no)
            if target_race_nos and r_no not in target_race_nos:
                continue

            race_id = f"{iso_date.replace('-', '')}_{venue}_R{r_no:02d}"
            post_raw = str(r.get("postTime") or "")
            post_hhmm = ""
            if "T" in post_raw:
                try:
                    post_hhmm = datetime.fromisoformat(post_raw.replace("Z", "+00:00")).astimezone(
                        timezone(timedelta(hours=8))
                    ).strftime("%H:%M")
                except Exception:
                    post_hhmm = post_raw
            else:
                m_t = re.search(r"\b(\d{1,2}:\d{2})\b", post_raw)
                post_hhmm = m_t.group(1) if m_t else post_raw

            track_en = str(r.get("track_en") or "").upper()
            surface = "AWT" if ("ALL WEATHER" in track_en or "AWT" in track_en) else ("TURF" if track_en else "")
            course_raw = str(r.get("course_en") or "").replace('"', '').replace("Course", "").strip().upper()
            going_raw = str(r.get("go_en") or "").strip().upper()

            race_last_upd = ""
            for p_obj in (r.get("pools") or []):
                if p_obj.get("lastUpdateTime"):
                    race_last_upd = self._format_iso_to_hk_ts(p_obj["lastUpdateTime"])
                    break

            conditions.append({
                "race_id": race_id,
                "race_date": iso_date,
                "venue": venue,
                "race_no": r_no,
                "date_short": dt_obj.strftime("%d/%m"),
                "day_of_week": dt_obj.strftime("%a").upper(),
                "post_time": post_hhmm,
                "race_class": str(r.get("raceClass_en") or "").strip(),
                "distance_m": str(r.get("distance") or "").strip(),
                "surface": surface,
                "race_name": str(r.get("raceName_en") or "").strip(),
                "course": course_raw,
                "going": going_raw,
                "last_update": race_last_upd,
                "scraped_at_hkt": now_ts
            })

            for runner in (r.get("runners") or []):
                h_no = str(runner.get("no") or "").strip()
                if not h_no:
                    continue
                w_val = self._unwrap_scalar(runner.get("winOdds"))
                p_val = self._unwrap_scalar(runner.get("plaOdds"))
                if w_val:
                    odds_rows.append({
                        "race_id": race_id, "race_date": iso_date, "venue": venue, "race_no": r_no,
                        "pool": "win", "combination": h_no, "odds_or_value": w_val,
                        "source_type": "BATCH_GRAPHQL", "last_update": race_last_upd, "scraped_at_hkt": now_ts
                    })
                if p_val:
                    odds_rows.append({
                        "race_id": race_id, "race_date": iso_date, "venue": venue, "race_no": r_no,
                        "pool": "pla", "combination": h_no, "odds_or_value": p_val,
                        "source_type": "BATCH_GRAPHQL", "last_update": race_last_upd, "scraped_at_hkt": now_ts
                    })

            for pool_obj in (r.get("pools") or []):
                p_type_raw = str(pool_obj.get("oddsType") or "").upper()
                p_norm = self._norm_pool_name(p_type_raw, p_type_raw.lower())
                p_upd = self._format_iso_to_hk_ts(pool_obj.get("lastUpdateTime")) or race_last_upd

                to_val = self._unwrap_scalar(pool_obj.get("turnover"))
                if to_val:
                    to_clean = re.sub(r"[^\d.]", "", to_val)
                    if to_clean and float(to_clean) > 0:
                        turnover_rows.append({
                            "race_id": race_id, "race_date": iso_date, "venue": venue, "race_no": r_no,
                            "pool_name": p_type_raw or p_norm.upper(), "turnover_hkd": float(to_clean),
                            "source_type": "BATCH_GRAPHQL", "last_update": p_upd, "scraped_at_hkt": now_ts
                        })

                for node in (pool_obj.get("oddsNodes") or []):
                    comb = str(node.get("combString") or "").strip().replace(",", "-")
                    ov = self._unwrap_scalar(node.get("oddsValue"))
                    if comb and ov:
                        odds_rows.append({
                            "race_id": race_id, "race_date": iso_date, "venue": venue, "race_no": r_no,
                            "pool": p_norm, "combination": comb, "odds_or_value": ov,
                            "source_type": "BATCH_GRAPHQL", "last_update": p_upd, "scraped_at_hkt": now_ts
                        })

        for pm in (local_meeting.get("pmPools") or []):
            p_type_raw = str(pm.get("oddsType") or "").upper()
            p_norm = self._norm_pool_name(p_type_raw, p_type_raw.lower())
            p_upd = self._format_iso_to_hk_ts(pm.get("lastUpdateTime"))
            first_r = available_races[0] if available_races else 1
            race_id = f"{iso_date.replace('-', '')}_{venue}_R{first_r:02d}"

            to_val = self._unwrap_scalar(pm.get("turnover"))
            if to_val:
                to_clean = re.sub(r"[^\d.]", "", to_val)
                if to_clean and float(to_clean) > 0:
                    turnover_rows.append({
                        "race_id": race_id, "race_date": iso_date, "venue": venue, "race_no": first_r,
                        "pool_name": p_type_raw or p_norm.upper(), "turnover_hkd": float(to_clean),
                        "source_type": "BATCH_GRAPHQL", "last_update": p_upd, "scraped_at_hkt": now_ts
                    })

            for node in (pm.get("oddsNodes") or []):
                comb = str(node.get("combString") or "").strip().replace(",", "-")
                ov = self._unwrap_scalar(node.get("oddsValue"))
                if comb and ov:
                    odds_rows.append({
                        "race_id": race_id, "race_date": iso_date, "venue": venue, "race_no": first_r,
                        "pool": p_norm, "combination": comb, "odds_or_value": ov,
                        "source_type": "BATCH_GRAPHQL", "last_update": p_upd, "scraped_at_hkt": now_ts
                    })

        return venue, sorted(available_races), conditions, odds_rows, turnover_rows, "OK"

    def _extract_from_intercepted_jsons(self, captured_jsons, pool_code):
        """從網頁載入時自動攔截的原生 GraphQL JSON 回應中抽取賠率"""
        items = []

        def is_valid_odds(val_str):
            if not val_str:
                return False
            up = val_str.upper()
            return bool(re.match(r"^\d+(\.\d+)?$", up)) or up in ("SCR", "REF")

        def walk(node, inherited_pool=None):
            if isinstance(node, dict):
                cur_pool = inherited_pool
                for p_key in ("poolType", "oddsType", "poolCode", "pool"):
                    if isinstance(node.get(p_key), str) and node.get(p_key).strip():
                        cur_pool = self._norm_pool_name(node[p_key], pool_code)
                        break

                if isinstance(node.get("oddsNodes"), list):
                    for od in node["oddsNodes"]:
                        if isinstance(od, dict):
                            comb = od.get("combString") or od.get("combination") or od.get("runnerNo") or od.get("code")
                            val = self._unwrap_scalar(od.get("oddsValue") if od.get("oddsValue") is not None else od.get("odds"))
                            if comb is not None and is_valid_odds(val):
                                items.append((cur_pool or pool_code, str(comb).strip().replace(",", "-"), val))

                r_no_raw = node.get("no") or node.get("runnerNo") or node.get("horseNo")
                if r_no_raw is not None and any(k in node for k in ("winOdds", "plaOdds", "placeOdds")):
                    r_no = str(r_no_raw).strip()
                    w_val = self._unwrap_scalar(node.get("winOdds"))
                    p_val = self._unwrap_scalar(node.get("plaOdds") if node.get("plaOdds") is not None else node.get("placeOdds"))
                    if is_valid_odds(w_val):
                        items.append(("win", r_no, w_val))
                    if is_valid_odds(p_val):
                        items.append(("pla", r_no, p_val))

                if "combString" in node and ("oddsValue" in node or "odds" in node):
                    comb_clean = str(node["combString"]).strip().replace(",", "-")
                    val = self._unwrap_scalar(node.get("oddsValue") if node.get("oddsValue") is not None else node.get("odds"))
                    if is_valid_odds(val):
                        items.append((cur_pool or pool_code, comb_clean, val))

                for v in node.values():
                    walk(v, inherited_pool=cur_pool)
            elif isinstance(node, list):
                for elem in node:
                    walk(elem, inherited_pool=inherited_pool)

        for entry in captured_jsons:
            walk(entry)

        seen = set()
        deduped = []
        for sp, cb, ov in items:
            if len(cb) <= 30 and (sp, cb, ov) not in seen:
                seen.add((sp, cb, ov))
                deduped.append((sp, cb, ov))
        return deduped

    @staticmethod
    def _extract_odds_from_html(html, pool_code):
        """HTML DOM 備援擷取器"""
        soup = BeautifulSoup(html, "html.parser")
        results = []

        for el in soup.find_all(attrs={"id": re.compile(r"Odds_", re.IGNORECASE)}):
            el_id = el.get("id", "")
            val = re.sub(r"\s+", "", el.get_text())
            if val and (re.match(r"^\d+(\.\d+)?$", val) or val.upper() in ("SCR", "REF")):
                parts = el_id.split("_")
                sub_p = parts[0].replace("Odds", "").lower() if parts else pool_code
                comb = "-".join(parts[1:]) if len(parts) > 1 else el_id
                results.append((sub_p or pool_code, comb, val))

        if results:
            return results

        for t_idx, table in enumerate(soup.find_all("table")):
            rows = table.find_all("tr")
            if len(rows) < 2:
                continue

            grid = []
            for tr in rows:
                cells = [re.sub(r"\s+", " ", td.get_text(" ")).strip() for td in tr.find_all(["th", "td"])]
                if any(cells):
                    grid.append(cells)

            if len(grid) < 2:
                continue

            header = [c.upper() for c in grid[0]]

            if pool_code == "wp" and any("WIN" in h for h in header) and any("PLACE" in h or "PLA" in h for h in header):
                no_idx = next((i for i, h in enumerate(header) if "NO" in h or h == "#"), 0)
                win_idx = next((i for i, h in enumerate(header) if "WIN" in h), -1)
                pla_idx = next((i for i, h in enumerate(header) if "PLACE" in h or "PLA" in h), -1)

                for r in grid[1:]:
                    if len(r) > max(no_idx, win_idx, pla_idx) and r[no_idx].isdigit():
                        h_no = r[no_idx]
                        if win_idx >= 0 and re.match(r"^\d+(\.\d+)?$|^(SCR|REF)$", r[win_idx].upper()):
                            results.append(("win", h_no, r[win_idx]))
                        if pla_idx >= 0 and re.match(r"^\d+(\.\d+)?$|^(SCR|REF)$", r[pla_idx].upper()):
                            results.append(("pla", h_no, r[pla_idx]))
                continue

            if pool_code == "wpq" and len(grid) >= 5 and len(grid[0]) >= 5:
                col_nums = [c for c in grid[0][1:] if c.isdigit()]
                if len(col_nums) >= 4:
                    sub_pool_name = "qin" if t_idx == 0 else "qpl"
                    for r in grid[1:]:
                        if r and r[0].isdigit():
                            h1 = int(r[0])
                            for c_offset, val in enumerate(r[1:]):
                                if c_offset < len(grid[0]) - 1 and grid[0][c_offset + 1].isdigit():
                                    h2 = int(grid[0][c_offset + 1])
                                    if h1 != h2 and re.match(r"^\d+(\.\d+)?$", val):
                                        pair_key = f"{min(h1, h2)}-{max(h1, h2)}"
                                        results.append((sub_pool_name, pair_key, val))
                    continue

            for r in grid[1:]:
                if len(r) >= 2:
                    comb_candidates = [
                        c for c in r[:-1]
                        if re.match(r"^[\dA-Za-z\-\>\+\/\(\)\s]{1,25}$", c) and c != ""
                    ]
                    odds_val = r[-1]
                    if comb_candidates and re.match(r"^\d+(\.\d+)?$|^(SCR|REF)$", odds_val.upper()):
                        comb_str = " | ".join(comb_candidates[:2])
                        results.append((pool_code, comb_str, odds_val))

        seen = set()
        deduped = []
        for sp, cb, ov in results:
            if (sp, cb, ov) not in seen:
                seen.add((sp, cb, ov))
                deduped.append((sp, cb, ov))
        return deduped

    @staticmethod
    def _extract_turnover_from_html(html):
        soup = BeautifulSoup(html, "html.parser")
        turnover_rows = []
        for table in soup.find_all("table"):
            for tr in table.find_all("tr"):
                cells = [re.sub(r"\s+", " ", td.get_text(" ")).strip() for td in tr.find_all(["th", "td"])]
                if len(cells) >= 2:
                    label = cells[0]
                    num_str = re.sub(r"[^\d.]", "", cells[-1])
                    if label and num_str and not label.isdigit():
                        try:
                            val = float(num_str)
                            if val >= 100:
                                turnover_rows.append((label, val, "HTML_FALLBACK"))
                        except ValueError:
                            pass
        seen = set()
        out = []
        for pn, val, src in turnover_rows:
            if pn not in seen:
                seen.add(pn)
                out.append((pn, val, src))
        return out

    def _visit_page_with_json_sniffer(self, page, url, wait_ms=1800):
        """開啟單一網頁並同步側錄該頁原生的 GraphQL JSON 回應，兼具 API 精準度與 HTML 渲染兜底"""
        sniffed = []

        def on_resp(resp):
            try:
                if resp.status == 200 and ("graphql" in resp.url.lower() or "json" in resp.headers.get("content-type", "").lower()):
                    data = resp.json()
                    if data:
                        sniffed.append(data)
            except Exception:
                pass

        page.on("response", on_resp)
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=22000)
            try:
                page.wait_for_selector("table", timeout=5000)
            except Exception:
                pass
            page.wait_for_timeout(wait_ms)
        finally:
            page.remove_listener("response", on_resp)

        html = page.content()
        body_text = self._clean_text(page.inner_text("body"))
        last_upd = self._extract_last_update(body_text)
        return sniffed, html, body_text, last_upd

    @staticmethod
    def _append_dedup_csv(rows, csv_path, columns, subset_keys):
        if not rows:
            return
        new_df = pd.DataFrame(rows)
        for c in columns:
            if c not in new_df.columns:
                new_df[c] = ""
        new_df = new_df[columns]

        if os.path.exists(csv_path) and os.path.getsize(csv_path) > 0:
            old_df = pd.read_csv(csv_path, dtype=str)
            merged = pd.concat([old_df, new_df.astype(str)], ignore_index=True)
            merged = merged.drop_duplicates(subset=subset_keys, keep="last").reset_index(drop=True)
        else:
            merged = new_df

        merged.to_csv(csv_path, index=False, encoding="utf-8-sig")

    def scrape_raceday_snapshots(self, race_date_input=None, venue_override=None, target_race_nos=None):
        hk_today = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d")
        iso_date = self._normalize_date(race_date_input) if race_date_input else hk_today
        v_override = venue_override.strip().upper() if (venue_override and venue_override.strip().upper() in ("ST", "HV")) else None

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=self.headless)
            context = browser.new_context(
                user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
            )
            page = context.new_page()

            init_venue = v_override or "ST"
            page.goto(f"{self.base_url}/wp/{iso_date}/{init_venue}/1", wait_until="domcontentloaded", timeout=25000)
            page.wait_for_timeout(1200)

            print(f"[極速批次通道] 正在透過無 CORS 通道向 HKJC GraphQL 發送批次請求 ({iso_date})...")
            gql_resp = self._fetch_all_via_batch_graphql(page, iso_date, venue_filter=v_override)
            venue, auto_races, all_conditions, all_odds, all_turnovers, dbg_msg = self._parse_batch_graphql_response(
                gql_resp, iso_date, venue_override=v_override, target_race_nos=target_race_nos
            )

            if dbg_msg == "OK" and venue:
                print(f"[極速批次成功] 單次請求即取得 {iso_date} [{venue}] 共 {len(auto_races)} 場 | 賠率 {len(all_odds)} 筆 | 投注額 {len(all_turnovers)} 項")
                race_nos = target_race_nos if target_race_nos else auto_races
            else:
                print(f"[批次降級提示] {dbg_msg} -> 啟動自動偵測與原生 GraphQL 側錄 / HTML 補抓模式...")
                venue = v_override
                if not venue:
                    for cand in ("ST", "HV"):
                        page.goto(f"{self.base_url}/wp/{iso_date}/{cand}/1", wait_until="domcontentloaded", timeout=20000)
                        page.wait_for_timeout(1500)
                        txt = self._clean_text(page.inner_text("body")).upper()
                        if "RACE 1" in txt and ("WIN" in txt or "PLACE" in txt) and "NO RACE" not in txt:
                            venue = cand
                            break
                if not venue:
                    print(f"[提示] {iso_date} 並非本地賽馬日 (無 ST 或 HV 賽事)，跳過擷取。")
                    browser.close()
                    return

                if target_race_nos:
                    race_nos = target_race_nos
                else:
                    race_nos = []
                    for r_no in range(1, 12):
                        page.goto(f"{self.base_url}/wp/{iso_date}/{venue}/{r_no}", wait_until="domcontentloaded", timeout=15000)
                        page.wait_for_timeout(1000)
                        txt = self._clean_text(page.inner_text("body")).upper()
                        if f"RACE {r_no}" in txt and ("WIN" in txt or "PLACE" in txt):
                            race_nos.append(r_no)
                        elif r_no >= 8:
                            break

            existing_cond_ids = {c["race_id"] for c in all_conditions}
            existing_pool_pairs = {(o["race_id"], o["pool"]) for o in all_odds}
            existing_to_ids = {t["race_id"] for t in all_turnovers}

            for r_no in race_nos:
                race_id = f"{iso_date.replace('-', '')}_{venue}_R{r_no:02d}"

                for pool_code in SINGLE_RACE_POOLS:
                    expected_sub = {"wp": "win", "wpq": "qin"}.get(pool_code, pool_code)
                    need_cond = (pool_code == "wp" and race_id not in existing_cond_ids)
                    need_odds = ((race_id, expected_sub) not in existing_pool_pairs)

                    if not need_cond and not need_odds:
                        continue

                    url = f"{self.base_url}/{pool_code}/{iso_date}/{venue}/{r_no}"
                    sniffed, html, body_text, last_upd = self._visit_page_with_json_sniffer(page, url, wait_ms=1800)

                    if need_cond:
                        cond_rec = self._parse_race_conditions(body_text, iso_date, venue, r_no, last_upd)
                        all_conditions.append(cond_rec)
                        existing_cond_ids.add(race_id)
                        print(
                            f"  [賽事條件] R{r_no:02d} | {cond_rec['post_time']} | {cond_rec['race_class']} | "
                            f"{cond_rec['distance_m']}m | {cond_rec['surface']} | {cond_rec['course']} | "
                            f"{cond_rec['going']} | {cond_rec['race_name']}"
                        )

                    if need_odds:
                        extracted = self._extract_from_intercepted_jsons(sniffed, pool_code)
                        src_type = "SNIFFED_GRAPHQL"
                        if not extracted:
                            extracted = self._extract_odds_from_html(html, pool_code)
                            src_type = "HTML_FALLBACK"

                        now_ts = self._now_hkt_str()
                        for sub_pool, comb, val in extracted:
                            all_odds.append({
                                "race_id": race_id, "race_date": iso_date, "venue": venue, "race_no": r_no,
                                "pool": sub_pool, "combination": comb, "odds_or_value": val,
                                "source_type": src_type, "last_update": last_upd, "scraped_at_hkt": now_ts
                            })
                        print(f"  -> R{r_no:02d} [{pool_code:<3}] 取得 {len(extracted):>3} 筆 ({src_type:<15}) | Last Update: {last_upd or 'N/A'}")
                        time.sleep(self.delay_sec)

                if race_id not in existing_to_ids:
                    to_url = f"{self.base_url}/turnover/{iso_date}/{venue}/{r_no}"
                    _, to_html, to_text, _ = self._visit_page_with_json_sniffer(page, to_url, wait_ms=1500)
                    to_upd = self._extract_last_update(to_text)
                    to_items = self._extract_turnover_from_html(to_html)
                    now_ts = self._now_hkt_str()
                    for p_name, amt, src_type in to_items:
                        all_turnovers.append({
                            "race_id": race_id, "race_date": iso_date, "venue": venue, "race_no": r_no,
                            "pool_name": p_name, "turnover_hkd": amt, "source_type": src_type,
                            "last_update": to_upd, "scraped_at_hkt": now_ts
                        })
                    print(f"  -> R{r_no:02d} [turnover] 取得 {len(to_items):>2} 項 | Last Update: {to_upd or 'N/A'}")

                for m_pool in MULTI_AND_SPECIAL_POOLS:
                    if (race_id, m_pool) in existing_pool_pairs:
                        continue
                    m_url = f"{self.base_url}/{m_pool}/{iso_date}/{venue}/{r_no}"
                    m_sniffed, m_html, m_text, _ = self._visit_page_with_json_sniffer(page, m_url, wait_ms=1200)
                    if "NO INFORMATION" in m_text.upper() or "NOT AVAILABLE" in m_text.upper():
                        continue
                    m_upd = self._extract_last_update(m_text)
                    m_extracted = self._extract_from_intercepted_jsons(m_sniffed, m_pool)
                    m_src = "SNIFFED_GRAPHQL"
                    if not m_extracted:
                        m_extracted = self._extract_odds_from_html(m_html, m_pool)
                        m_src = "HTML_FALLBACK"

                    if m_extracted:
                        now_ts = self._now_hkt_str()
                        for sub_pool, comb, val in m_extracted:
                            all_odds.append({
                                "race_id": race_id, "race_date": iso_date, "venue": venue, "race_no": r_no,
                                "pool": sub_pool, "combination": comb, "odds_or_value": val,
                                "source_type": m_src, "last_update": m_upd, "scraped_at_hkt": now_ts
                            })
                        print(f"  -> R{r_no:02d} [{m_pool:<3}] 取得 {len(m_extracted):>3} 筆 ({m_src:<15}) | Last Update: {m_upd or 'N/A'}")

            browser.close()

        self._append_dedup_csv(all_conditions, self.conditions_csv, CONDITION_COLUMNS, ["race_id"])
        self._append_dedup_csv(all_odds, self.odds_csv, ODDS_COLUMNS, ["race_id", "pool", "combination", "last_update"])
        self._append_dedup_csv(all_turnovers, self.turnover_csv, TURNOVER_COLUMNS, ["race_id", "pool_name", "last_update"])

        batch_gql_cnt = sum(1 for x in all_odds if x.get("source_type") == "BATCH_GRAPHQL")
        sniff_gql_cnt = sum(1 for x in all_odds if x.get("source_type") == "SNIFFED_GRAPHQL")
        html_cnt = sum(1 for x in all_odds if x.get("source_type") == "HTML_FALLBACK")

        print("\n" + "=" * 86)
        print("  HKJC 全彩池快照擷取完成摘要")
        print("=" * 86)
        print(f"  - 賠率資料來源分佈 : Batch GraphQL = {batch_gql_cnt} 筆 | 側錄 GraphQL = {sniff_gql_cnt} 筆 | HTML = {html_cnt} 筆")
        print(f"  - 賽事條件檔 ({self.conditions_csv}) : +{len(all_conditions)} 場")
        print(f"  - 全彩池賠率 ({self.odds_csv})       : +{len(all_odds)} 筆")
        print(f"  - 彩池投注額 ({self.turnover_csv})   : +{len(all_turnovers)} 筆")
        print("=" * 86)


if __name__ == "__main__":
    date_arg = sys.argv[1].strip() if (len(sys.argv) > 1 and sys.argv[1].strip()) else None
    venue_arg = sys.argv[2].strip().upper() if (len(sys.argv) > 2 and sys.argv[2].strip() and sys.argv[2].upper() != "AUTO") else None
    races_arg = None
    if len(sys.argv) > 3 and sys.argv[3].strip():
        races_arg = [int(x.strip()) for x in sys.argv[3].split(",") if x.strip().isdigit()]

    scraper = HKJCOddsSnapshotScraper(headless=True, delay_sec=0.6)
    scraper.scrape_raceday_snapshots(
        race_date_input=date_arg,
        venue_override=venue_arg,
        target_race_nos=races_arg
    )
