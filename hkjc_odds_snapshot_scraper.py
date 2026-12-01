import os
import re
import sys
import json
import time
from datetime import datetime, timezone, timedelta
import pandas as pd
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright


CORE_TARGET_POOLS = {
    "pla", "qin", "qpl", "tritop", "tcetop",
    "fct", "fftop", "qtttop", "jkc", "tnc"
}

CORE_GRAPHQL_ODDS_TYPES = [
    "PLA", "QIN", "QPL", "TRITOP", "TCETOP",
    "FCT", "FFTOP", "QTTTOP", "JKC", "TNC"
]

ALL_GRAPHQL_ODDS_TYPES = [
    "WIN", "PLA", "QIN", "QPL", "TRI", "TRITOP", "TCE", "TCETOP",
    "FCT", "F-F", "FFTOP", "QTT", "QTTTOP", "DBL", "D-T", "TBL", "6UP", "JKC", "TNC"
]

POOL_CODE_NORMALIZE = {
    "WIN": "win",
    "PLA": "pla",
    "PLACE": "pla",
    "QIN": "qin",
    "QPL": "qpl",
    "TRI": "tri",
    "TRITOP": "tritop",
    "TCE": "tce",
    "TCETOP": "tcetop",
    "FCT": "fct",
    "F-F": "ff",
    "FF": "ff",
    "FFTOP": "fftop",
    "QTT": "qtt",
    "QTTTOP": "qtttop",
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
        delay_sec=0.5,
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

    @staticmethod
    def _now_hkt_str():
        return datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")

    @staticmethod
    def _now_hk_short_ts():
        return datetime.now(timezone(timedelta(hours=8))).strftime("%d/%m/%Y %H:%M")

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

    def _is_pool_allowed(self, pool_norm, pool_mode):
        if pool_mode == "ALL":
            return True
        return pool_norm.lower() in CORE_TARGET_POOLS

    def _parse_race_conditions(self, body_text, iso_date, venue, race_no, last_update):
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
            "last_update": last_update or self._now_hk_short_ts(),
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

    def _capture_and_replay_all_pools(self, page, iso_date, venue, pool_mode="CORE"):
        captured_requests = []
        captured_responses = []
        page_last_updates = []

        target_gql_types = CORE_GRAPHQL_ODDS_TYPES if pool_mode == "CORE" else ALL_GRAPHQL_ODDS_TYPES

        def on_request(req):
            try:
                if "graphql" in req.url.lower() and req.method == "POST":
                    post_data = req.post_data
                    if post_data:
                        parsed = json.loads(post_data)
                        captured_requests.append({
                            "url": req.url,
                            "headers": req.headers,
                            "payload": parsed
                        })
            except Exception:
                pass

        def on_response(resp):
            try:
                if resp.status == 200 and ("graphql" in resp.url.lower() or "json" in resp.headers.get("content-type", "").lower()):
                    data = resp.json()
                    if data:
                        captured_responses.append(data)
            except Exception:
                pass

        page.on("request", on_request)
        page.on("response", on_response)
        try:
            entry_paths = [
                f"{self.base_url}/wp/{iso_date}/{venue}/1",
                f"{self.base_url}/wpq/{iso_date}/{venue}/1",
                f"{self.base_url}/jkc/{iso_date}/{venue}/1",
                f"{self.base_url}/tnc/{iso_date}/{venue}/1",
            ]
            for ep in entry_paths:
                try:
                    page.goto(ep, wait_until="domcontentloaded", timeout=20000)
                    page.wait_for_timeout(1300)
                    lu = self._extract_last_update(self._clean_text(page.inner_text("body")))
                    if lu:
                        page_last_updates.append(lu)
                except Exception:
                    continue
        finally:
            page.remove_listener("request", on_request)
            page.remove_listener("response", on_response)

        replayed_count = 0
        seen_signatures = set()

        for cap in captured_requests:
            payload = cap["payload"]
            if not isinstance(payload, dict):
                continue
            variables = payload.get("variables")
            if not isinstance(variables, dict):
                continue

            op_name = str(payload.get("operationName") or "")
            if op_name in seen_signatures and "oddsTypes" not in variables:
                continue
            seen_signatures.add(op_name)

            if "oddsTypes" in variables or "raceNo" in variables or "raceNumbers" in variables:
                mod_vars = json.loads(json.dumps(variables))
                if "oddsTypes" in mod_vars and isinstance(mod_vars["oddsTypes"], list):
                    mod_vars["oddsTypes"] = target_gql_types
                if "raceNumbers" in mod_vars and isinstance(mod_vars["raceNumbers"], list):
                    mod_vars["raceNumbers"] = list(range(1, 12))
                if "raceNo" in mod_vars:
                    mod_vars.pop("raceNo", None)

                mod_payload = {
                    "operationName": payload.get("operationName"),
                    "query": payload.get("query"),
                    "variables": mod_vars
                }
                req_headers = {
                    "content-type": "application/json",
                    "accept": "application/json",
                    "origin": "https://bet.hkjc.com",
                    "referer": "https://bet.hkjc.com/"
                }
                for hk, hv in cap["headers"].items():
                    if hk.lower().startswith("x-") or hk.lower() in ("authorization", "apollographql-client-name", "apollographql-client-version"):
                        req_headers[hk] = hv

                try:
                    r = page.context.request.post(cap["url"], headers=req_headers, data=mod_payload, timeout=20000)
                    if r.status == 200:
                        j_data = r.json()
                        if j_data and "errors" not in j_data:
                            captured_responses.append(j_data)
                            replayed_count += 1
                except Exception:
                    pass

        fallback_last_upd = page_last_updates[-1] if page_last_updates else self._now_hk_short_ts()
        return captured_responses, replayed_count, fallback_last_upd

    def _parse_all_captured_json_tree(
        self, json_list, iso_date, venue, pool_mode="CORE", target_race_nos=None, fallback_last_upd=""
    ):
        dt_obj = datetime.strptime(iso_date, "%Y-%m-%d")
        now_ts = self._now_hkt_str()

        cond_map = {}
        odds_rows = []
        turnover_rows = []
        detected_races = set()
        race_latest_upd_map = {}

        def is_valid_odds(val_str):
            if not val_str:
                return False
            up = val_str.upper()
            return bool(re.match(r"^\d+(\.\d+)?$", up)) or up in ("SCR", "REF")

        def walk(node, cur_race_no=None, cur_pool=None, cur_upd=""):
            if isinstance(node, dict):
                r_candidate = node.get("raceNo") if node.get("raceNo") is not None else (
                    node.get("no") if ("runners" in node or "pools" in node or "raceName_en" in node or "distance" in node) else None
                )
                if r_candidate is not None and str(r_candidate).isdigit():
                    r_int = int(r_candidate)
                    if 1 <= r_int <= 12:
                        cur_race_no = r_int
                        detected_races.add(r_int)

                for pk in ("oddsType", "poolType", "poolCode", "pool"):
                    if isinstance(node.get(pk), str) and node.get(pk).strip():
                        cur_pool = self._norm_pool_name(node[pk], cur_pool or "")
                        break

                for uk in ("lastUpdateTime", "lastUpdate", "updateTime", "lastUpdated"):
                    if node.get(uk):
                        formatted = self._format_iso_to_hk_ts(node[uk])
                        if formatted:
                            cur_upd = formatted
                            if cur_race_no:
                                race_latest_upd_map[cur_race_no] = formatted
                            else:
                                race_latest_upd_map["GLOBAL"] = formatted
                        break

                if cur_race_no and ("raceName_en" in node or "distance" in node or "go_en" in node):
                    if not target_race_nos or cur_race_no in target_race_nos:
                        r_id = f"{iso_date.replace('-', '')}_{venue}_R{cur_race_no:02d}"
                        post_raw = str(node.get("postTime") or "")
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

                        track_en = str(node.get("track_en") or "").upper()
                        surface = "AWT" if ("ALL WEATHER" in track_en or "AWT" in track_en) else ("TURF" if track_en else "")
                        course_raw = str(node.get("course_en") or "").replace('"', '').replace("Course", "").strip().upper()
                        going_raw = str(node.get("go_en") or "").strip().upper()

                        prev = cond_map.get(r_id, {})
                        cond_map[r_id] = {
                            "race_id": r_id,
                            "race_date": iso_date,
                            "venue": venue,
                            "race_no": cur_race_no,
                            "date_short": dt_obj.strftime("%d/%m"),
                            "day_of_week": dt_obj.strftime("%a").upper(),
                            "post_time": post_hhmm or prev.get("post_time", ""),
                            "race_class": str(node.get("raceClass_en") or prev.get("race_class", "")).strip(),
                            "distance_m": str(node.get("distance") or prev.get("distance_m", "")).strip(),
                            "surface": surface or prev.get("surface", ""),
                            "race_name": str(node.get("raceName_en") or prev.get("race_name", "")).strip(),
                            "course": course_raw or prev.get("course", ""),
                            "going": going_raw or prev.get("going", ""),
                            "last_update": cur_upd or prev.get("last_update", ""),
                            "scraped_at_hkt": now_ts
                        }

                to_raw = (
                    node.get("turnover") if node.get("turnover") is not None else (
                        node.get("totalInvestment") if node.get("totalInvestment") is not None else node.get("poolTotal")
                    )
                )
                to_val = self._unwrap_scalar(to_raw)
                if to_val and (cur_pool or node.get("poolName") or node.get("name")):
                    to_clean = re.sub(r"[^\d.]", "", str(to_val))
                    if to_clean and float(to_clean) > 0:
                        use_r = cur_race_no or 1
                        if not target_race_nos or use_r in target_race_nos:
                            r_id = f"{iso_date.replace('-', '')}_{venue}_R{use_r:02d}"
                            p_label = str(node.get("oddsType") or node.get("poolName") or node.get("name") or cur_pool).upper()
                            turnover_rows.append({
                                "race_id": r_id, "race_date": iso_date, "venue": venue, "race_no": use_r,
                                "pool_name": p_label, "turnover_hkd": float(to_clean),
                                "source_type": "BATCH_GRAPHQL", "last_update": cur_upd, "scraped_at_hkt": now_ts
                            })

                if isinstance(node.get("oddsNodes"), list):
                    use_r = cur_race_no or 1
                    if (not target_race_nos or use_r in target_race_nos) and cur_pool and self._is_pool_allowed(cur_pool, pool_mode):
                        r_id = f"{iso_date.replace('-', '')}_{venue}_R{use_r:02d}"
                        for od in node["oddsNodes"]:
                            if not isinstance(od, dict):
                                continue
                            comb = od.get("combString") or od.get("combination") or od.get("runnerNo") or od.get("code")
                            ov = self._unwrap_scalar(od.get("oddsValue") if od.get("oddsValue") is not None else od.get("odds"))
                            if comb is not None and is_valid_odds(ov):
                                odds_rows.append({
                                    "race_id": r_id, "race_date": iso_date, "venue": venue, "race_no": use_r,
                                    "pool": cur_pool, "combination": str(comb).strip().replace(",", "-"),
                                    "odds_or_value": ov, "source_type": "BATCH_GRAPHQL",
                                    "last_update": cur_upd, "scraped_at_hkt": now_ts
                                })

                r_no_raw = node.get("no") or node.get("runnerNo") or node.get("horseNo")
                if r_no_raw is not None and any(k in node for k in ("winOdds", "plaOdds", "placeOdds")):
                    use_r = cur_race_no or 1
                    if not target_race_nos or use_r in target_race_nos:
                        r_id = f"{iso_date.replace('-', '')}_{venue}_R{use_r:02d}"
                        h_no = str(r_no_raw).strip()
                        w_val = self._unwrap_scalar(node.get("winOdds"))
                        p_val = self._unwrap_scalar(node.get("plaOdds") if node.get("plaOdds") is not None else node.get("placeOdds"))
                        if is_valid_odds(w_val) and self._is_pool_allowed("win", pool_mode):
                            odds_rows.append({
                                "race_id": r_id, "race_
