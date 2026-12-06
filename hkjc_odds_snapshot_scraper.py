import os
import re
import sys
import json
import time
import urllib.request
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
    "FCT", "FFTOP", "QTTTOP"
]

ALL_GRAPHQL_ODDS_TYPES = [
    "WIN", "PLA", "QIN", "QPL",
    "CWA", "CWB", "CWC", "IWN",
    "TRI", "TRITOP", "TCE", "TCETOP",
    "FCT", "FF", "FFTOP", "QTT", "QTTTOP",
    "DBL", "DT", "TBL", "TT", "SixUP"
]

POOL_CODE_NORMALIZE = {
    "WIN": "win", "PLA": "pla", "PLACE": "pla", "QIN": "qin", "QPL": "qpl",
    "CWA": "cwa", "CWB": "cwb", "CWC": "cwc", "IWN": "iwn",
    "TRI": "tri", "TRITOP": "tritop", "TCE": "tce", "TCETOP": "tcetop",
    "FCT": "fct", "F-F": "ff", "FF": "ff", "FFTOP": "fftop",
    "QTT": "qtt", "QTTTOP": "qtttop", "DBL": "dbl", "D-T": "dt", "DT": "dt",
    "TBL": "tbl", "T-T": "tt", "TT": "tt", "SIXUP": "6up", "6UP": "6up",
    "JKC": "jkc", "TNC": "tnc"
}

STATUS_SHORT_MAP = {
    "UNAVAILABLE": "UNAVBL",
    "DECLARED": "DECL",
    "DEFINED": "DEF",
    "CLOSED": "CLSD",
    "FINAL": "FIN",
    "ABANDONED": "ABND",
    "OPEN": "OPEN",
    "PAY": "PAY"
}

VALID_GOINGS = (
    "GOOD TO FIRM", "GOOD TO YIELDING", "YIELDING TO SOFT",
    "WET FAST", "WET SLOW", "GOOD", "FIRM", "YIELDING",
    "SOFT", "HEAVY", "FAST", "SLOW"
)

# 瘦身版三張 CSV 欄位定義
CONDITION_COLUMNS = [
    "race_id", "race_date", "venue", "race_no",
    "post_time", "status", "race_class", "rating_type",
    "distance_m", "surface", "course", "going",
    "penetrometer", "hammer", "field_size",
    "comingle_status", "change_histories", "meeting_turnover", "last_update"
]

ODDS_COLUMNS = [
    "race_id", "leg_races", "stage", "mins_to_post",
    "pool", "combination", "name_or_members", "odds",
    "status", "src", "last_update"
]

TURNOVER_COLUMNS = [
    "race_id", "leg_races", "stage", "mins_to_post",
    "pool_code", "turnover_hkd", "jackpot_hkd", "est_div_hkd",
    "status", "comingle_status", "last_update"
]


class HKJCOddsSnapshotScraper:
    def __init__(
        self,
        headless=True,
        delay_sec=0.4,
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
    def _now_hk_dt():
        return datetime.now(timezone(timedelta(hours=8)))

    def _now_hk_short_ts(self):
        return self._now_hk_dt().strftime("%d/%m/%Y %H:%M")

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
    def _shorten_status(raw):
        if not raw:
            return ""
        up = str(raw).strip().upper()
        return STATUS_SHORT_MAP.get(up, up)

    @staticmethod
    def _unwrap_scalar(val):
        if val is None:
            return None
        if isinstance(val, dict):
            for k in ("oddsValue", "value", "odds", "currentOdds", "amount", "turnover", "investment"):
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

    def _compute_stage_and_minutes(self, iso_date, post_hhmm, status_short="", stage_override="AUTO"):
        now_dt = self._now_hk_dt()
        st_up = str(status_short or "").strip().upper()
        ov_up = str(stage_override or "AUTO").strip().upper()

        mins_to_post = ""
        diff_min = None
        if post_hhmm and re.match(r"^\d{1,2}:\d{2}$", post_hhmm.strip()):
            try:
                post_dt = datetime.strptime(f"{iso_date} {post_hhmm.strip()}", "%Y-%m-%d %H:%M").replace(
                    tzinfo=timezone(timedelta(hours=8))
                )
                diff_min = round((now_dt - post_dt).total_seconds() / 60.0, 1)
                mins_to_post = f"{diff_min:+.1f}" if diff_min != 0 else "0.0"
            except Exception:
                diff_min = None

        if ov_up in ("E", "PRE", "POST", "PROBE"):
            return ov_up, mins_to_post

        if st_up in ("CLSD", "FIN", "PAY", "ABND", "VOID"):
            return "POST", mins_to_post

        if diff_min is not None:
            if diff_min >= 0:
                return "POST", mins_to_post
            elif diff_min >= -45.0:
                return "PRE", mins_to_post
            else:
                return "E", mins_to_post

        return "PRE", mins_to_post

    def _query_official_race_meetings_schema(self, page, iso_date, venue):
        gql_query = """
        fragment raceFragment on Race {
          id
          no
          status
          postTime
          distance
          wageringFieldSize
          go_en
          ratingType
          raceTrack { description_en }
          raceCourse { description_en displayCode }
          raceClass_en
        }
        query raceMeetings($date: String, $venueCode: String) {
          raceMeetings(date: $date, venueCode: $venueCode) {
            id
            status
            venueCode
            date
            totalNumberOfRace
            totalInvestment
            races {
              ...raceFragment
              runners {
                no
                status
                winOdds
              }
            }
            obSt: pmPools(oddsTypes: [WIN PLA]) {
              leg { races }
              oddsType
              comingleStatus
            }
            jpEsts: pmPools(oddsTypes: [WIN PLA TCE TRI FF QTT DT TT SixUP], filters: ["jackpot", "estimatedDividend"]) {
              leg { number races }
              oddsType
              jackpot
              estimatedDividend
            }
            poolInvs: pmPools(oddsTypes: [WIN PLA QIN QPL CWA CWB CWC IWN FCT TCE TRI FF QTT DBL TBL DT TT SixUP]) {
              leg { number races }
              status
              sellStatus
              oddsType
              investment
              lastUpdateTime
            }
            penetrometerReadings(filters: ["first"]) {
              reading
            }
            hammerReadings(filters: ["first"]) {
              reading
            }
            changeHistories(filters: ["top3"]) {
              type
              time
              raceNo
              runnerNo
              horseName_en
              jockeyName_en
              scratchHorseName_en
              handicapWeight
            }
            jkcInstNo: foPools(oddsTypes: [JKC], filters: ["top"]) {
              instNo
            }
            tncInstNo: foPools(oddsTypes: [TNC], filters: ["top"]) {
              instNo
            }
          }
        }
        """
        try:
            resp = page.context.request.post(
                self.graphql_url,
                headers={
                    "content-type": "application/json",
                    "accept": "application/json",
                    "origin": "https://bet.hkjc.com",
                    "referer": "https://bet.hkjc.com/"
                },
                data={
                    "operationName": "raceMeetings",
                    "query": gql_query,
                    "variables": {"date": iso_date, "venueCode": venue}
                },
                timeout=20000
            )
            if resp.status == 200:
                return resp.json()
        except Exception:
            pass
        return None

    def _capture_and_replay_all_pools(self, page, iso_date, venue, pool_mode="CORE", probe_only=False):
        captured_requests = []
        captured_responses = []
        page_last_updates = []

        official_rm = self._query_official_race_meetings_schema(page, iso_date, venue)
        if official_rm and "errors" not in official_rm:
            captured_responses.append(official_rm)
            if probe_only:
                return captured_responses, 0, self._now_hk_short_ts()

        target_gql_types = CORE_GRAPHQL_ODDS_TYPES if pool_mode == "CORE" else ALL_GRAPHQL_ODDS_TYPES

        def on_request(req):
            try:
                if "graphql" in req.url.lower() and req.method == "POST":
                    post_data = req.post_data
                    if post_data:
                        captured_requests.append({
                            "url": req.url,
                            "headers": req.headers,
                            "payload": json.loads(post_data)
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
                f"{self.base_url}/tri/{iso_date}/{venue}/1",
                f"{self.base_url}/jkc/{iso_date}/{venue}/1",
                f"{self.base_url}/tnc/{iso_date}/{venue}/1",
            ]
            if pool_mode == "ALL":
                entry_paths.extend([
                    f"{self.base_url}/cwa/{iso_date}/{venue}/1",
                    f"{self.base_url}/iwn/{iso_date}/{venue}/1",
                ])

            for ep in entry_paths:
                try:
                    page.goto(ep, wait_until="domcontentloaded", timeout=20000)
                    page.wait_for_timeout(1200)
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

        def expand_single_gql_item(item):
            if not isinstance(item, dict):
                return None
            variables = item.get("variables")
            if not isinstance(variables, dict):
                return None
            op_name = str(item.get("operationName") or "")
            sig = f"{op_name}_{sorted(list(variables.keys()))}"
            if sig in seen_signatures:
                return None
            seen_signatures.add(sig)

            if any(k in variables for k in ("oddsTypes", "raceNo", "raceNumbers", "instNo")):
                mod_vars = json.loads(json.dumps(variables))
                if "oddsTypes" in mod_vars and isinstance(mod_vars["oddsTypes"], list):
                    existing_upper = {str(x).upper() for x in mod_vars["oddsTypes"]}
                    if not (existing_upper & {"JKC", "TNC"}):
                        mod_vars["oddsTypes"] = target_gql_types
                if "raceNumbers" in mod_vars and isinstance(mod_vars["raceNumbers"], list):
                    mod_vars["raceNumbers"] = list(range(1, 12))
                if "raceNo" in mod_vars:
                    mod_vars.pop("raceNo", None)
                return {
                    "operationName": item.get("operationName"),
                    "query": item.get("query"),
                    "variables": mod_vars
                }
            return None

        for cap in captured_requests:
            raw_payload = cap["payload"]
            is_batch_list = isinstance(raw_payload, list)
            items = raw_payload if is_batch_list else [raw_payload]

            mod_items = [ex for it in items if (ex := expand_single_gql_item(it)) is not None]
            if not mod_items:
                continue

            send_body = mod_items if is_batch_list else mod_items[0]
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
                r = page.context.request.post(cap["url"], headers=req_headers, data=send_body, timeout=20000)
                if r.status == 200:
                    j_data = r.json()
                    if j_data:
                        captured_responses.append(j_data)
                        replayed_count += 1
            except Exception:
                pass

        fallback_last_upd = page_last_updates[-1] if page_last_updates else self._now_hk_short_ts()
        return captured_responses, replayed_count, fallback_last_upd

    @staticmethod
    def _extract_group_members_str(od_dict):
        for mk in ("runners", "members", "horses", "selections", "runnerNos"):
            val = od_dict.get(mk)
            if isinstance(val, list) and val:
                items = [
                    str(x.get("no") or x.get("runnerNo") or x.get("code") or "") if isinstance(x, dict) else str(x)
                    for x in val
                ]
                cleaned = [i.strip() for i in items if i.strip()]
                if cleaned:
                    return ",".join(cleaned)
            elif isinstance(val, str) and val.strip():
                return val.strip()
        desc = od_dict.get("description_en") or od_dict.get("groupName_en") or od_dict.get("name_en")
        return str(desc).strip() if desc else ""

    def _parse_all_captured_json_tree(
        self, json_list, iso_date, venue, pool_mode="CORE",
        target_race_nos=None, fallback_last_upd="", stage_override="AUTO"
    ):
        cond_map = {}
        odds_rows = []
        turnover_rows = []
        detected_races = set()
        race_latest_upd_map = {}
        race_post_time_map = {}
        race_status_map = {}

        meeting_meta = {
            "penetrometer": "",
            "hammer": "",
            "meeting_turnover": "",
            "comingle_by_race": {},
            "jp_detail_by_race_pool": {},
            "changes_by_race": {}
        }

        flat_payloads = []
        for p in json_list:
            if isinstance(p, list):
                flat_payloads.extend(p)
            elif isinstance(p, dict):
                flat_payloads.append(p)

        for payload in flat_payloads:
            rms = ((payload or {}).get("data") or {}).get("raceMeetings") or []
            for rm in rms:
                if str(rm.get("venueCode") or "").upper() != venue:
                    continue
                if rm.get("totalInvestment") is not None:
                    meeting_meta["meeting_turnover"] = str(rm["totalInvestment"])

                pens = rm.get("penetrometerReadings") or []
                if pens and isinstance(pens[0], dict):
                    meeting_meta["penetrometer"] = str(pens[0].get("reading") or "")

                hams = rm.get("hammerReadings") or []
                if hams and isinstance(hams[0], dict):
                    meeting_meta["hammer"] = str(hams[0].get("reading") or "")

                for ob in (rm.get("obSt") or []):
                    legs = ((ob.get("leg") or {}).get("races") or [])
                    c_st = self._shorten_status(ob.get("comingleStatus"))
                    for r_idx in legs:
                        if str(r_idx).isdigit() and c_st:
                            meeting_meta["comingle_by_race"][int(r_idx)] = c_st

                for jp in (rm.get("jpEsts") or []):
                    legs = ((jp.get("leg") or {}).get("races") or [])
                    p_up = str(jp.get("oddsType") or "").upper()
                    jp_val = jp.get("jackpot")
                    ed_val = jp.get("estimatedDividend")
                    for r_idx in legs:
                        if str(r_idx).isdigit():
                            meeting_meta["jp_detail_by_race_pool"][(int(r_idx), p_up)] = (jp_val, ed_val)

                for ch in (rm.get("changeHistories") or []):
                    r_idx = ch.get("raceNo")
                    if str(r_idx).isdigit():
                        ri = int(r_idx)
                        c_type = str(ch.get("type") or "")
                        h_no = str(ch.get("runnerNo") or "")
                        h_name = str(ch.get("scratchHorseName_en") or ch.get("horseName_en") or "")
                        j_name = str(ch.get("jockeyName_en") or "")
                        wt = str(ch.get("handicapWeight") or "")
                        c_time = self._format_iso_to_hk_ts(ch.get("time"))
                        summary = f"[{c_time}] {c_type} #{h_no} {h_name} (J:{j_name}, Wt:{wt})".strip()
                        meeting_meta["changes_by_race"].setdefault(ri, []).append(summary)

        def is_valid_odds(val_str):
            if not val_str:
                return False
            up = val_str.upper()
            return bool(re.match(r"^\d+(\.\d+)?$", up)) or up in ("SCR", "REF")

        def walk(node, cur_race_no=None, cur_pool=None, cur_upd="", cur_leg_str=""):
            if isinstance(node, dict):
                if isinstance(node.get("leg"), dict) and isinstance(node["leg"].get("races"), list):
                    leg_races = [int(x) for x in node["leg"]["races"] if str(x).isdigit()]
                    if leg_races:
                        cur_race_no = leg_races[0]
                        cur_leg_str = "-".join(str(x) for x in leg_races)
                        for lr in leg_races:
                            if 1 <= lr <= 12:
                                detected_races.add(lr)

                r_candidate = node.get("raceNo") if node.get("raceNo") is not None else (
                    node.get("no") if ("runners" in node or "pools" in node or "postTime" in node or "distance" in node) else None
                )
                if r_candidate is not None and str(r_candidate).isdigit():
                    r_int = int(r_candidate)
                    if 1 <= r_int <= 12:
                        cur_race_no = r_int
                        if not cur_leg_str:
                            cur_leg_str = str(r_int)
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

                # 1. 提取賽事條件 (瘦身版)
                if cur_race_no and ("postTime" in node or "distance" in node or "go_en" in node):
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

                        if post_hhmm:
                            race_post_time_map[cur_race_no] = post_hhmm
                        r_status = self._shorten_status(node.get("status"))
                        if r_status:
                            race_status_map[cur_race_no] = r_status

                        track_desc = ""
                        if isinstance(node.get("raceTrack"), dict):
                            track_desc = str(node["raceTrack"].get("description_en") or "").upper()
                        surface = "AWT" if ("ALL WEATHER" in track_desc or "AWT" in track_desc) else ("TURF" if track_desc else "")

                        course_raw = ""
                        if isinstance(node.get("raceCourse"), dict):
                            course_raw = str(node["raceCourse"].get("displayCode") or node["raceCourse"].get("description_en") or "").strip().upper()

                        going_raw = str(node.get("go_en") or "").strip().upper()
                        prev = cond_map.get(r_id, {})

                        cond_map[r_id] = {
                            "race_id": r_id,
                            "race_date": iso_date,
                            "venue": venue,
                            "race_no": cur_race_no,
                            "post_time": post_hhmm or prev.get("post_time", ""),
                            "status": r_status or prev.get("status", ""),
                            "race_class": str(node.get("raceClass_en") or prev.get("race_class", "")).strip(),
                            "rating_type": str(node.get("ratingType") or prev.get("rating_type", "")).strip(),
                            "distance_m": str(node.get("distance") or prev.get("distance_m", "")).strip(),
                            "surface": surface or prev.get("surface", ""),
                            "course": course_raw or prev.get("course", ""),
                            "going": going_raw or prev.get("going", ""),
                            "penetrometer": meeting_meta["penetrometer"],
                            "hammer": meeting_meta["hammer"],
                            "field_size": str(node.get("wageringFieldSize") or prev.get("field_size", "")).strip(),
                            "comingle_status": meeting_meta["comingle_by_race"].get(cur_race_no, ""),
                            "change_histories": " | ".join(meeting_meta["changes_by_race"].get(cur_race_no, [])),
                            "meeting_turnover": meeting_meta["meeting_turnover"],
                            "last_update": cur_upd or prev.get("last_update", "")
                        }

                # 2. 提取彩池投注額 (瘦身版)
                to_raw = (
                    node.get("investment") if node.get("investment") is not None else (
                        node.get("turnover") if node.get("turnover") is not None else (
                            node.get("totalInvestment") if node.get("totalInvestment") is not None else node.get("poolTotal")
                        )
                    )
                )
                to_val = self._unwrap_scalar(to_raw)
                if to_val and (cur_pool or node.get("oddsType") or node.get("poolName") or node.get("name")):
                    to_clean = re.sub(r"[^\d.]", "", str(to_val))
                    if to_clean and float(to_clean) > 0:
                        use_r = cur_race_no or 1
                        if not target_race_nos or use_r in target_race_nos:
                            r_id = f"{iso_date.replace('-', '')}_{venue}_R{use_r:02d}"
                            p_label = str(node.get("oddsType") or node.get("poolName") or node.get("name") or cur_pool).upper()
                            p_code_norm = self._norm_pool_name(p_label, cur_pool or p_label.lower())
                            jp_v, ed_v = meeting_meta["jp_detail_by_race_pool"].get((use_r, p_label), ("", ""))
                            turnover_rows.append({
                                "race_id": r_id,
                                "leg_races": cur_leg_str or str(use_r),
                                "stage": "",
                                "mins_to_post": "",
                                "pool_code": p_code_norm,
                                "turnover_hkd": float(to_clean),
                                "jackpot_hkd": jp_v or "",
                                "est_div_hkd": ed_v or "",
                                "status": self._shorten_status(node.get("sellStatus") or node.get("status")),
                                "comingle_status": meeting_meta["comingle_by_race"].get(use_r, ""),
                                "last_update": cur_upd
                            })

                # 3. 提取 oddsNodes 列表 (瘦身版)
                if isinstance(node.get("oddsNodes"), list):
                    use_r = cur_race_no or 1
                    is_jt_pool = cur_pool in ("jkc", "tnc")
                    if (is_jt_pool or not target_race_nos or use_r in target_race_nos) and cur_pool and self._is_pool_allowed(cur_pool, pool_mode):
                        r_id = f"{iso_date.replace('-', '')}_{venue}_R{use_r:02d}"
                        st_short = self._shorten_status(node.get("sellStatus") or node.get("status"))
                        for od in node["oddsNodes"]:
                            if not isinstance(od, dict):
                                continue
                            comb = (
                                od.get("combString") or od.get("combination") or
                                od.get("runnerNo") or od.get("no") or od.get("code")
                            )
                            ov = self._unwrap_scalar(od.get("oddsValue") if od.get("oddsValue") is not None else od.get("odds"))
                            c_name = str(od.get("name_en") or od.get("jockeyName_en") or od.get("trainerName_en") or "").strip()
                            g_members = self._extract_group_members_str(od) if cur_pool in ("cwa", "cwb", "cwc") else ""
                            name_or_mem = c_name or g_members
                            if comb is not None and is_valid_odds(ov):
                                odds_rows.append({
                                    "race_id": r_id,
                                    "leg_races": cur_leg_str or str(use_r),
                                    "stage": "",
                                    "mins_to_post": "",
                                    "pool": cur_pool,
                                    "combination": str(comb).strip().replace(",", "-"),
                                    "name_or_members": name_or_mem,
                                    "odds": ov,
                                    "status": st_short,
                                    "src": "GQL",
                                    "last_update": cur_upd
                                })

                # 4. 提取 foPools (JKC / TNC) 選項節點
                if cur_pool in ("jkc", "tnc") and self._is_pool_allowed(cur_pool, pool_mode):
                    for list_key in ("runners", "contestants", "options", "lines", "selections"):
                        if isinstance(node.get(list_key), list):
                            use_r = cur_race_no or 1
                            r_id = f"{iso_date.replace('-', '')}_{venue}_R{use_r:02d}"
                            st_short = self._shorten_status(node.get("sellStatus") or node.get("status"))
                            for item in node[list_key]:
                                if not isinstance(item, dict):
                                    continue
                                comb = (
                                    item.get("no") or item.get("runnerNo") or item.get("contestantNo") or
                                    item.get("combString") or item.get("code") or
                                    (item.get("jockey", {}).get("code") if isinstance(item.get("jockey"), dict) else None) or
                                    (item.get("trainer", {}).get("code") if isinstance(item.get("trainer"), dict) else None)
                                )
                                ov = self._unwrap_scalar(
                                    item.get("oddsValue") if item.get("oddsValue") is not None else (
                                        item.get("odds") if item.get("odds") is not None else item.get("currentOdds")
                                    )
                                )
                                c_name = str(
                                    item.get("name_en") or
                                    (item.get("jockey", {}).get("name_en") if isinstance(item.get("jockey"), dict) else "") or
                                    (item.get("trainer", {}).get("name_en") if isinstance(item.get("trainer"), dict) else "")
                                ).strip()
                                if comb is not None and is_valid_odds(ov):
                                    odds_rows.append({
                                        "race_id": r_id,
                                        "leg_races": str(use_r),
                                        "stage": "",
                                        "mins_to_post": "",
                                        "pool": cur_pool,
                                        "combination": str(comb).strip(),
                                        "name_or_members": c_name,
                                        "odds": ov,
                                        "status": st_short,
                                        "src": "GQL",
                                        "last_update": cur_upd
                                    })

                # 5. 提取一般賽事 runners 獨贏/位置/保險獨贏
                r_no_raw = node.get("no") or node.get("runnerNo") or node.get("horseNo")
                if r_no_raw is not None and any(k in node for k in ("winOdds", "plaOdds", "placeOdds", "iwnOdds")) and cur_pool not in ("jkc", "tnc"):
                    use_r = cur_race_no or 1
                    if not target_race_nos or use_r in target_race_nos:
                        r_id = f"{iso_date.replace('-', '')}_{venue}_R{use_r:02d}"
                        h_no = str(r_no_raw).strip()
                        r_st = self._shorten_status(node.get("status"))
                        for fld, p_code in (("winOdds", "win"), ("plaOdds", "pla"), ("placeOdds", "pla"), ("iwnOdds", "iwn")):
                            val = self._unwrap_scalar(node.get(fld))
                            if is_valid_odds(val) and self._is_pool_allowed(p_code, pool_mode):
                                odds_rows.append({
                                    "race_id": r_id,
                                    "leg_races": str(use_r),
                                    "stage": "",
                                    "mins_to_post": "",
                                    "pool": p_code,
                                    "combination": h_no,
                                    "name_or_members": "",
                                    "odds": val,
                                    "status": r_st,
                                    "src": "GQL",
                                    "last_update": cur_upd
                                })

                for v in node.values():
                    walk(v, cur_race_no=cur_race_no, cur_pool=cur_pool, cur_upd=cur_upd, cur_leg_str=cur_leg_str)

            elif isinstance(node, list):
                for elem in node:
                    walk(elem, cur_race_no=cur_race_no, cur_pool=cur_pool, cur_upd=cur_upd, cur_leg_str=cur_leg_str)

        for payload in flat_payloads:
            walk(payload)

        global_upd = (
            race_latest_upd_map.get("GLOBAL") or
            (next(iter(race_latest_upd_map.values())) if race_latest_upd_map else "") or
            fallback_last_upd or self._now_hk_short_ts()
        )

        for row in odds_rows:
            r_no = int(row["race_id"].split("_R")[-1])
            if not row["last_update"]:
                row["last_update"] = race_latest_upd_map.get(r_no) or global_upd
            st_check = row["status"] or race_status_map.get(r_no, "")
            stage, mins = self._compute_stage_and_minutes(
                iso_date, race_post_time_map.get(r_no, ""), st_check, stage_override=stage_override
            )
            row["stage"] = stage
            row["mins_to_post"] = mins

        for row in turnover_rows:
            r_no = int(row["race_id"].split("_R")[-1])
            if not row["last_update"]:
                row["last_update"] = race_latest_upd_map.get(r_no) or global_upd
            st_check = row["status"] or race_status_map.get(r_no, "")
            stage, mins = self._compute_stage_and_minutes(
                iso_date, race_post_time_map.get(r_no, ""), st_check, stage_override=stage_override
            )
            row["stage"] = stage
            row["mins_to_post"] = mins

        for c in cond_map.values():
            r_no = c["race_no"]
            if not c["last_update"]:
                c["last_update"] = race_latest_upd_map.get(r_no) or global_upd

        return sorted(list(detected_races)), list(cond_map.values()), odds_rows, turnover_rows, race_post_time_map, race_status_map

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
            for c in columns:
                if c not in old_df.columns:
                    old_df[c] = ""
            old_df = old_df[columns]
            merged = pd.concat([old_df, new_df.astype(str)], ignore_index=True)
            merged = merged.drop_duplicates(subset=subset_keys, keep="last").reset_index(drop=True)
        else:
            merged = new_df

        merged.to_csv(csv_path, index=False, encoding="utf-8-sig")

    @staticmethod
    def _push_to_gas_webhook(stage, conditions, odds, turnover):
        webhook_url = os.environ.get("GAS_WEBHOOK_URL", "").strip()
        webhook_secret = os.environ.get("GAS_WEBHOOK_SECRET", "").strip()
        if not webhook_url:
            return

        payload = {
            "secret": webhook_secret,
            "stage": stage,
            "conditions": [[c.get(col, "") for col in CONDITION_COLUMNS] for c in conditions],
            "odds": [[o.get(col, "") for col in ODDS_COLUMNS] for o in odds],
            "turnover": [[t.get(col, "") for col in TURNOVER_COLUMNS] for t in turnover]
        }

        try:
            req = urllib.request.Request(
                webhook_url,
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST"
            )
            with urllib.request.urlopen(req, timeout=30) as resp:
                print(f"[GAS 同步回傳] HTTP {resp.status} | {resp.read().decode('utf-8')[:150]}")
        except Exception as e:
            print(f"[GAS 同步異常] {e}")

    def scrape_raceday_snapshots(
        self, race_date_input=None, venue_override=None, target_race_nos=None,
        pool_mode="CORE", stage_override="AUTO"
    ):
        hk_today = self._now_hk_dt().strftime("%Y-%m-%d")
        iso_date = self._normalize_date(race_date_input) if race_date_input else hk_today
        v_override = venue_override.strip().upper() if (venue_override and venue_override.strip().upper() in ("ST", "HV")) else None
        mode = pool_mode.strip().upper() if pool_mode else "CORE"
        if mode not in ("CORE", "ALL"):
            mode = "CORE"
        stage_ov = stage_override.strip().upper() if stage_override else "AUTO"
        is_probe = (stage_ov == "PROBE")

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=self.headless)
            context = browser.new_context(
                user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
            )
            page = context.new_page()

            venue = v_override
            if not venue:
                for cand in ("ST", "HV"):
                    rm_test = self._query_official_race_meetings_schema(page, iso_date, cand)
                    rms = ((rm_test or {}).get("data") or {}).get("raceMeetings") or []
                    if rms and rms[0].get("races"):
                        venue = cand
                        break

            if not venue:
                print(f"[提示] {iso_date} 並非本地賽馬日 (無 ST 或 HV 賽事)，跳過擷取。")
                browser.close()
                return

            print(f"[GraphQL 批次擷取] 日期: {iso_date} [{venue}] | 模式: {mode} | 階段: {stage_ov}")
            captured_jsons, replayed_cnt, fb_last_upd = self._capture_and_replay_all_pools(
                page, iso_date, venue, pool_mode=mode, probe_only=is_probe
            )
            detected_races, all_conditions, all_odds, all_turnovers, _, _ = self._parse_all_captured_json_tree(
                captured_jsons, iso_date, venue, pool_mode=mode,
                target_race_nos=target_race_nos, fallback_last_upd=fb_last_upd, stage_override=stage_ov
            )
            browser.close()

        # 若為 PROBE 探測模式：僅記錄賽事時間表並回傳 GAS 建立動態觸發器，不寫入早市賠率
        if is_probe:
            self._append_dedup_csv(all_conditions, self.conditions_csv, CONDITION_COLUMNS, ["race_id"])
            self._push_to_gas_webhook("PROBE", all_conditions, [], [])
            print(f"[PROBE 探測完成] {iso_date} [{venue}] 共 {len(all_conditions)} 場，已回傳至 GAS 排定 E / PRE / POST 觸發器。")
            return

        self._append_dedup_csv(all_conditions, self.conditions_csv, CONDITION_COLUMNS, ["race_id"])
        self._append_dedup_csv(all_odds, self.odds_csv, ODDS_COLUMNS, ["race_id", "leg_races", "pool", "combination", "stage"])
        self._append_dedup_csv(all_turnovers, self.turnover_csv, TURNOVER_COLUMNS, ["race_id", "leg_races", "pool_code", "stage"])
        self._push_to_gas_webhook(stage_ov, all_conditions, all_odds, all_turnovers)

        pools_summary = sorted(list({x["pool"] for x in all_odds}))
        stages_summary = sorted(list({x["stage"] for x in all_odds}))

        print("\n" + "=" * 86)
        print(f"  HKJC 瘦身版快照擷取完成摘要 (模式: {mode} | 階段: {', '.join(stages_summary)})")
        print("=" * 86)
        print(f"  - 涵蓋彩池清單     : {', '.join(pools_summary)}")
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
    mode_arg = sys.argv[4].strip().upper() if (len(sys.argv) > 4 and sys.argv[4].strip()) else "CORE"
    stage_arg = sys.argv[5].strip().upper() if (len(sys.argv) > 5 and sys.argv[5].strip()) else "AUTO"

    scraper = HKJCOddsSnapshotScraper(headless=True, delay_sec=0.4)
    scraper.scrape_raceday_snapshots(
        race_date_input=date_arg,
        venue_override=venue_arg,
        target_race_nos=races_arg,
        pool_mode=mode_arg,
        stage_override=stage_arg
    )
