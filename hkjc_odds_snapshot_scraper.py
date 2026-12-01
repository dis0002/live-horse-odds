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

ALL_ODDS_TYPES_BATCH = [
    "WIN", "PLA", "QIN", "QPL", "TRI", "TCE", "FCT", "F-F", "QTT",
    "DBL", "D-T", "TBL", "6UP"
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

    def _capture_and_replay_all_pools(self, page, iso_date, venue):
        """
        核心：打開首頁時直接側錄瀏覽器發出的真實 GraphQL Request Payload（100% 合法 Schema），
        然後自動把所有場次 (1-11) 與所有彩池代號注入 Variables 並一次重放，實現單次秒殺全晚所有彩池！
        """
        captured_requests = []
        captured_responses = []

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
            # 訪問 wp 與 wpq 兩個入口即可捕獲完整單場與過關 GraphQL 查詢模板
            page.goto(f"{self.base_url}/wp/{iso_date}/{venue}/1", wait_until="domcontentloaded", timeout=25000)
            page.wait_for_timeout(1800)
            page.goto(f"{self.base_url}/wpq/{iso_date}/{venue}/1", wait_until="domcontentloaded", timeout=20000)
            page.wait_for_timeout(1500)
        finally:
            page.remove_listener("request", on_request)
            page.remove_listener("response", on_response)

        # 對捕獲到的帶 oddsTypes 變數的 GraphQL 請求進行「全場次 + 全彩池」擴充重放
        replayed_count = 0
        for cap in captured_requests:
            payload = cap["payload"]
            if not isinstance(payload, dict):
                continue
            variables = payload.get("variables")
            if not isinstance(variables, dict):
                continue

            if "oddsTypes" in variables or "raceNo" in variables or "raceNumbers" in variables:
                mod_vars = json.loads(json.dumps(variables))
                if "oddsTypes" in mod_vars and isinstance(mod_vars["oddsTypes"], list):
                    mod_vars["oddsTypes"] = ALL_ODDS_TYPES_BATCH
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

        return captured_responses, replayed_count

    def _parse_all_captured_json_tree(self, json_list, iso_date, venue, target_race_nos=None):
        """
        從所有捕獲與批次重放的 JSON 樹中，一次性解析出全部場次的：
        1. 賽事條件 (conditions)
        2. 全彩池賠率 (odds_rows)
        3. 各彩池投注額 (turnover_rows)
        """
        dt_obj = datetime.strptime(iso_date, "%Y-%m-%d")
        now_ts = self._now_hkt_str()

        cond_map = {}
        odds_rows = []
        turnover_rows = []
        detected_races = set()

        def is_valid_odds(val_str):
            if not val_str:
                return False
            up = val_str.upper()
            return bool(re.match(r"^\d+(\.\d+)?$", up)) or up in ("SCR", "REF")

        def walk(node, cur_race_no=None, cur_pool=None, cur_upd=""):
            if isinstance(node, dict):
                # 偵測場次編號
                r_candidate = node.get("raceNo") if node.get("raceNo") is not None else (
                    node.get("no") if ("runners" in node or "pools" in node or "raceName_en" in node or "distance" in node) else None
                )
                if r_candidate is not None and str(r_candidate).isdigit():
                    r_int = int(r_candidate)
                    if 1 <= r_int <= 12:
                        cur_race_no = r_int
                        detected_races.add(r_int)

                # 偵測彩池類型
                for pk in ("oddsType", "poolType", "poolCode", "pool"):
                    if isinstance(node.get(pk), str) and node.get(pk).strip():
                        cur_pool = self._norm_pool_name(node[pk], cur_pool or "")
                        break

                # 偵測最後更新時間
                for uk in ("lastUpdateTime", "lastUpdate", "updateTime"):
                    if node.get(uk):
                        cur_upd = self._format_iso_to_hk_ts(node[uk])
                        break

                # 提取賽事條件結構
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

                # 提取彩池投注額 (turnover / totalInvestment / poolTotal)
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

                # 提取 oddsNodes 列表
                if isinstance(node.get("oddsNodes"), list):
                    use_r = cur_race_no or 1
                    if not target_race_nos or use_r in target_race_nos:
                        r_id = f"{iso_date.replace('-', '')}_{venue}_R{use_r:02d}"
                        for od in node["oddsNodes"]:
                            if not isinstance(od, dict):
                                continue
                            comb = od.get("combString") or od.get("combination") or od.get("runnerNo") or od.get("code")
                            ov = self._unwrap_scalar(od.get("oddsValue") if od.get("oddsValue") is not None else od.get("odds"))
                            if comb is not None and is_valid_odds(ov) and cur_pool:
                                odds_rows.append({
                                    "race_id": r_id, "race_date": iso_date, "venue": venue, "race_no": use_r,
                                    "pool": cur_pool, "combination": str(comb).strip().replace(",", "-"),
                                    "odds_or_value": ov, "source_type": "BATCH_GRAPHQL",
                                    "last_update": cur_upd, "scraped_at_hkt": now_ts
                                })

                # 提取 runners 獨贏/位置
                r_no_raw = node.get("no") or node.get("runnerNo") or node.get("horseNo")
                if r_no_raw is not None and any(k in node for k in ("winOdds", "plaOdds", "placeOdds")):
                    use_r = cur_race_no or 1
                    if not target_race_nos or use_r in target_race_nos:
                        r_id = f"{iso_date.replace('-', '')}_{venue}_R{use_r:02d}"
                        h_no = str(r_no_raw).strip()
                        w_val = self._unwrap_scalar(node.get("winOdds"))
                        p_val = self._unwrap_scalar(node.get("plaOdds") if node.get("plaOdds") is not None else node.get("placeOdds"))
                        if is_valid_odds(w_val):
                            odds_rows.append({
                                "race_id": r_id, "race_date": iso_date, "venue": venue, "race_no": use_r,
                                "pool": "win", "combination": h_no, "odds_or_value": w_val,
                                "source_type": "BATCH_GRAPHQL", "last_update": cur_upd, "scraped_at_hkt": now_ts
                            })
                        if is_valid_odds(p_val):
                            odds_rows.append({
                                "race_id": r_id, "race_date": iso_date, "venue": venue, "race_no": use_r,
                                "pool": "pla", "combination": h_no, "odds_or_value": p_val,
                                "source_type": "BATCH_GRAPHQL", "last_update": cur_upd, "scraped_at_hkt": now_ts
                            })

                for v in node.values():
                    walk(v, cur_race_no=cur_race_no, cur_pool=cur_pool, cur_upd=cur_upd)

            elif isinstance(node, list):
                for elem in node:
                    walk(elem, cur_race_no=cur_race_no, cur_pool=cur_pool, cur_upd=cur_upd)

        for payload in json_list:
            walk(payload)

        return sorted(list(detected_races)), list(cond_map.values()), odds_rows, turnover_rows

    @staticmethod
    def _extract_odds_from_html(html, pool_code):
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

    def _visit_page_with_json_sniffer(self, page, url, wait_ms=1500):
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

            # 1. 自動偵測本地賽馬場 (ST 或 HV)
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

            print(f"[原生批次擷取] 正在捕獲並重放 {iso_date} [{venue}] 全場次/全彩池 GraphQL 請求...")
            captured_jsons, replayed_cnt = self._capture_and_replay_all_pools(page, iso_date, venue)
            detected_races, all_conditions, all_odds, all_turnovers = self._parse_all_captured_json_tree(
                captured_jsons, iso_date, venue, target_race_nos=target_race_nos
            )

            if target_race_nos:
                race_nos = target_race_nos
            elif detected_races:
                race_nos = detected_races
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

            print(
                f"[一次批次結果] 重放 {replayed_cnt} 次全彩池查詢 | 覆蓋場次: {race_nos} | "
                f"已直接取得條件 {len(all_conditions)} 場、賠率 {len(all_odds)} 筆、投注額 {len(all_turnovers)} 項"
            )

            # 2. 僅針對尚未在批次結果中的缺漏項（例如 jkc 騎師王、tnc 練馬師王）快速補抓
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
                    sniffed, html, body_text, last_upd = self._visit_page_with_json_sniffer(page, url, wait_ms=1500)

                    if need_cond:
                        cond_rec = self._parse_race_conditions(body_text, iso_date, venue, r_no, last_upd)
                        all_conditions.append(cond_rec)
                        existing_cond_ids.add(race_id)

                    if need_odds:
                        _, _, extra_odds, extra_to = self._parse_all_captured_json_tree(
                            sniffed, iso_date, venue, target_race_nos=[r_no]
                        )
                        if extra_odds:
                            all_odds.extend(extra_odds)
                        else:
                            extracted = self._extract_odds_from_html(html, pool_code)
                            now_ts = self._now_hkt_str()
                            for sub_pool, comb, val in extracted:
                                all_odds.append({
                                    "race_id": race_id, "race_date": iso_date, "venue": venue, "race_no": r_no,
                                    "pool": sub_pool, "combination": comb, "odds_or_value": val,
                                    "source_type": "HTML_FALLBACK", "last_update": last_upd, "scraped_at_hkt": now_ts
                                })
                        all_turnovers.extend(extra_to)
                        time.sleep(self.delay_sec)

                if race_id not in existing_to_ids:
                    to_url = f"{self.base_url}/turnover/{iso_date}/{venue}/{r_no}"
                    _, to_html, to_text, _ = self._visit_page_with_json_sniffer(page, to_url, wait_ms=1200)
                    to_upd = self._extract_last_update(to_text)
                    to_items = self._extract_turnover_from_html(to_html)
                    now_ts = self._now_hkt_str()
                    for p_name, amt, src_type in to_items:
                        all_turnovers.append({
                            "race_id": race_id, "race_date": iso_date, "venue": venue, "race_no": r_no,
                            "pool_name": p_name, "turnover_hkd": amt, "source_type": src_type,
                            "last_update": to_upd, "scraped_at_hkt": now_ts
                        })

            # 3. 騎師王 (jkc) 與練馬師王 (tnc) 屬整日彩池，只需在首場抓一次即可，無需每場重複開啟
            first_r = race_nos[0] if race_nos else 1
            first_race_id = f"{iso_date.replace('-', '')}_{venue}_R{first_r:02d}"
            for sp_pool in ("jkc", "tnc"):
                if (first_race_id, sp_pool) not in existing_pool_pairs:
                    sp_url = f"{self.base_url}/{sp_pool}/{iso_date}/{venue}/{first_r}"
                    sp_sniffed, sp_html, sp_text, _ = self._visit_page_with_json_sniffer(page, sp_url, wait_ms=1200)
                    if "NO INFORMATION" not in sp_text.upper() and "NOT AVAILABLE" not in sp_text.upper():
                        sp_upd = self._extract_last_update(sp_text)
                        _, _, sp_odds, _ = self._parse_all_captured_json_tree(
                            sp_sniffed, iso_date, venue, target_race_nos=[first_r]
                        )
                        if sp_odds:
                            all_odds.extend(sp_odds)
                        else:
                            sp_extracted = self._extract_odds_from_html(sp_html, sp_pool)
                            now_ts = self._now_hkt_str()
                            for sub_pool, comb, val in sp_extracted:
                                all_odds.append({
                                    "race_id": first_race_id, "race_date": iso_date, "venue": venue, "race_no": first_r,
                                    "pool": sub_pool, "combination": comb, "odds_or_value": val,
                                    "source_type": "HTML_FALLBACK", "last_update": sp_upd, "scraped_at_hkt": now_ts
                                })
                        print(f"  -> 整日特別彩池 [{sp_pool:<3}] 擷取完成 | Last Update: {sp_upd or 'N/A'}")

            browser.close()

        self._append_dedup_csv(all_conditions, self.conditions_csv, CONDITION_COLUMNS, ["race_id"])
        self._append_dedup_csv(all_odds, self.odds_csv, ODDS_COLUMNS, ["race_id", "pool", "combination", "last_update"])
        self._append_dedup_csv(all_turnovers, self.turnover_csv, TURNOVER_COLUMNS, ["race_id", "pool_name", "last_update"])

        batch_gql_cnt = sum(1 for x in all_odds if x.get("source_type") == "BATCH_GRAPHQL")
        html_cnt = sum(1 for x in all_odds if x.get("source_type") == "HTML_FALLBACK")

        print("\n" + "=" * 86)
        print("  HKJC 全彩池快照擷取完成摘要")
        print("=" * 86)
        print(f"  - 賠率資料來源分佈 : 一次批次 GraphQL = {batch_gql_cnt} 筆 | HTML 兜底 = {html_cnt} 筆")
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

    scraper = HKJCOddsSnapshotScraper(headless=True, delay_sec=0.5)
    scraper.scrape_raceday_snapshots(
        race_date_input=date_arg,
        venue_override=venue_arg,
        target_race_nos=races_arg
    )
