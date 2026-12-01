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
        delay_sec=0.8,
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
        self.racecard_url = "https://racing.hkjc.com/racing/information/English/Racing/RaceCard.aspx"

    @staticmethod
    def _now_hkt_str():
        return datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")

    @staticmethod
    def _clean_text(text):
        return re.sub(r"\s+", " ", text).strip() if text else ""

    @staticmethod
    def _normalize_date(date_input):
        """統一轉換為 YYYY-MM-DD 格式（相容 YYYY/MM/DD 與 YYYY-MM-DD）"""
        s = str(date_input).strip().replace("/", "-")
        dt = datetime.strptime(s, "%Y-%m-%d")
        return dt.strftime("%Y-%m-%d")

    @staticmethod
    def _extract_last_update(text):
        """從頁面文字擷取 'Last Update: 29/11/2026 14:26'"""
        m = re.search(r"Last\s*Update\s*:\s*(\d{1,2}/\d{1,2}/\d{4}\s+\d{1,2}:\d{2})", text, re.IGNORECASE)
        return m.group(1).strip() if m else ""

    @staticmethod
    def _unwrap_scalar(val):
        """解包馬會 GraphQL 可能回傳的巢狀值，例如 {'oddsValue': '4.2'} 或直接字串"""
        if val is None:
            return None
        if isinstance(val, dict):
            for k in ("oddsValue", "value", "odds", "currentOdds", "amount", "turnover"):
                if val.get(k) is not None:
                    return str(val[k]).strip()
            return None
        return str(val).strip()

    @staticmethod
    def _norm_pool_name(raw_pool, fallback_code):
        if not raw_pool:
            return fallback_code
        up = str(raw_pool).strip().upper()
        return POOL_CODE_NORMALIZE.get(up, up.lower())

    def detect_local_venue_and_races(self, page, iso_date):
        """
        僅偵測本地賽事 (ST 或 HV) 與總場數，自動排除海外轉播賽
        """
        slash_date = iso_date.replace("-", "/")
        detected_venue = None

        for cand in ("ST", "HV"):
            probe_url = f"{self.base_url}/wp/{iso_date}/{cand}/1"
            try:
                page.goto(probe_url, wait_until="domcontentloaded", timeout=25000)
                page.wait_for_timeout(2000)
                txt = self._clean_text(page.inner_text("body")).upper()
                if ("RACE 1" in txt or "WIN" in txt) and ("NO RACE" not in txt and "NOT AVAILABLE" not in txt):
                    if cand == "ST" and ("SHA TIN" in txt or "ST" in txt):
                        detected_venue = "ST"
                        break
                    if cand == "HV" and ("HAPPY VALLEY" in txt or "HV" in txt):
                        detected_venue = "HV"
                        break
            except Exception:
                continue

        if not detected_venue:
            for cand in ("ST", "HV"):
                rc_url = f"{self.racecard_url}?RaceDate={slash_date}&Racecourse={cand}&RaceNo=1"
                try:
                    page.goto(rc_url, wait_until="domcontentloaded", timeout=20000)
                    page.wait_for_selector("table.starter, table.draggable", timeout=6000)
                    detected_venue = cand
                    break
                except Exception:
                    continue

        if not detected_venue:
            return None, []

        max_race = 11 if detected_venue == "ST" else 9
        valid_races = []
        for r_no in range(1, max_race + 1):
            check_url = f"{self.base_url}/wp/{iso_date}/{detected_venue}/{r_no}"
            try:
                page.goto(check_url, wait_until="domcontentloaded", timeout=15000)
                page.wait_for_timeout(1200)
                txt = self._clean_text(page.inner_text("body")).upper()
                if f"RACE {r_no}" in txt and ("WIN" in txt or "PLACE" in txt):
                    valid_races.append(r_no)
                elif r_no >= 8:
                    break
            except Exception:
                if r_no >= 8:
                    break

        if not valid_races:
            valid_races = list(range(1, (10 if detected_venue == "ST" else 8) + 1))

        return detected_venue, valid_races

    def _parse_race_conditions(self, body_text, iso_date, venue, race_no, last_update):
        """
        解析賽事條件字串並將每個項目拆分為獨立欄位：
        '29/11, SUN, 13:45, Class 4, 1200m, TURF, CHEVALIER COLD STORAGE & LOGISTICS HANDICAP, "C" Course, GOOD'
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

        cond_pattern = re.search(
            r'(\d{1,2}/\d{1,2})\s*,\s*(MON|TUE|WED|THU|FRI|SAT|SUN)\s*,\s*(\d{1,2}:\d{2})\s*,\s*([^|\n]+)',
            body_text,
            re.IGNORECASE
        )

        if cond_pattern:
            record["date_short"] = cond_pattern.group(1).strip()
            record["day_of_week"] = cond_pattern.group(2).strip().upper()
            record["post_time"] = cond_pattern.group(3).strip()
            tail_str = cond_pattern.group(4).strip()

            tail_str = re.split(
                r'\b(?:Win|Place|Quinella|Last Update|Sectional|Race Card)\b',
                tail_str,
                maxsplit=1,
                flags=re.IGNORECASE
            )[0]
            parts = [p.strip() for p in tail_str.split(",") if p.strip()]

            remaining_parts = []
            for p in parts:
                p_up = p.upper()
                if re.match(r'^CLASS\s*\d', p_up) or "GRIFFIN" in p_up or "GROUP" in p_up or "RESTRICTED" in p_up:
                    record["race_class"] = p
                elif re.match(r'^\d{3,4}\s*M$', p_up):
                    record["distance_m"] = re.sub(r'[^\d]', '', p)
                elif p_up in ("TURF", "ALL WEATHER TRACK", "ALL WEATHER", "AWT"):
                    record["surface"] = "AWT" if "WEATHER" in p_up or p_up == "AWT" else "TURF"
                elif "COURSE" in p_up or re.match(r'^"[A-C](?:\+\d)?"$', p_up):
                    record["course"] = p.replace('"', '').replace("Course", "").replace("course", "").strip()
                elif p_up in (
                    "GOOD", "GOOD TO FIRM", "FIRM", "GOOD TO YIELDING",
                    "YIELDING", "YIELDING TO SOFT", "SOFT", "HEAVY",
                    "WET FAST", "WET SLOW", "FAST", "SLOW"
                ):
                    record["going"] = p_up
                else:
                    remaining_parts.append(p)

            if remaining_parts:
                record["race_name"] = ", ".join(remaining_parts)
        else:
            t_m = re.search(r'\b(\d{1,2}:\d{2})\b', body_text[:1200])
            if t_m:
                record["post_time"] = t_m.group(1)
            c_m = re.search(r'\b(Class\s+\d|Group\s+\d|Griffin)\b', body_text[:1200], re.IGNORECASE)
            if c_m:
                record["race_class"] = c_m.group(1)
            d_m = re.search(r'\b(\d{4})m\b', body_text[:1200], re.IGNORECASE)
            if d_m:
                record["distance_m"] = d_m.group(1)
            if "ALL WEATHER" in body_text[:1200].upper() or "AWT" in body_text[:1200].upper():
                record["surface"] = "AWT"
            elif "TURF" in body_text[:1200].upper():
                record["surface"] = "TURF"
            crs_m = re.search(r'"([A-C](?:\+\d)?)"\s*Course', body_text[:1200], re.IGNORECASE)
            if crs_m:
                record["course"] = crs_m.group(1).upper()
            g_m = re.search(
                r'\b(GOOD TO FIRM|GOOD TO YIELDING|YIELDING TO SOFT|WET FAST|WET SLOW|GOOD|FIRM|YIELDING|SOFT|HEAVY)\b',
                body_text[:1200],
                re.IGNORECASE
            )
            if g_m:
                record["going"] = g_m.group(1).upper()

        return record

    def _navigate_and_capture(self, page, url, wait_ms=2200):
        """
        載入網頁並同步攔截 HTTP GraphQL/JSON 回應與 WebSocket JSON 幀；
        回傳 (captured_json_list, debug_meta, rendered_html, rendered_body_text, last_update_str)
        """
        captured_jsons = []
        debug_meta = {"http_200": 0, "http_400": 0, "ws_frames": 0, "top_keys": set()}

        def record_payload(src_url, data_obj, channel="HTTP"):
            if isinstance(data_obj, dict):
                if "errors" in data_obj and not data_obj.get("data"):
                    debug_meta["http_400"] += 1
                    return
                for k in data_obj.keys():
                    debug_meta["top_keys"].add(str(k))
                if isinstance(data_obj.get("data"), dict):
                    for k in data_obj["data"].keys():
                        debug_meta["top_keys"].add(f"data.{k}")
            captured_jsons.append({"url": src_url, "channel": channel, "data": data_obj})

        def handle_response(response):
            try:
                r_url = response.url.lower()
                ctype = response.headers.get("content-type", "").lower()
                if "graphql" in r_url or "json" in ctype or "/api/" in r_url:
                    if response.status == 200:
                        data = response.json()
                        if data:
                            debug_meta["http_200"] += 1
                            record_payload(response.url, data, channel="HTTP")
                    elif response.status >= 400:
                        debug_meta["http_400"] += 1
            except Exception:
                pass

        def handle_websocket(ws):
            def on_frame_received(payload):
                try:
                    if isinstance(payload, str) and "{" in payload:
                        start_idx = payload.find("{")
                        parsed = json.loads(payload[start_idx:])
                        debug_meta["ws_frames"] += 1
                        record_payload(ws.url, parsed, channel="WS")
                except Exception:
                    pass

            ws.on("framereceived", on_frame_received)

        page.on("response", handle_response)
        page.on("websocket", handle_websocket)
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=25000)
            try:
                page.wait_for_selector("table", timeout=6000)
            except Exception:
                pass
            page.wait_for_timeout(wait_ms)
        finally:
            page.remove_listener("response", handle_response)
            page.remove_listener("websocket", handle_websocket)

        html = page.content()
        body_text = self._clean_text(page.inner_text("body"))
        last_update = self._extract_last_update(body_text)
        return captured_jsons, debug_meta, html, body_text, last_update

    def _extract_odds_from_json_payloads(self, captured_jsons, pool_code):
        """
        對齊馬會 GraphQL 實際鍵名結構：
        1. poolOdds -> oddsNodes: [{'combString': '1,2', 'oddsValue': '12.5'}, ...]
        2. runners: [{'no': '1', 'winOdds': {'oddsValue': '3.4'}, 'plaOdds': {'oddsValue': '1.5'}}, ...]
        3. 騎師王 / 練馬師王: jkc / tnc 節點中的 code / name 與 oddsValue
        """
        items = []
        matched_schemas = set()

        def is_valid_odds_token(val_str):
            if not val_str:
                return False
            up = val_str.upper()
            return bool(re.match(r"^\d+(\.\d+)?$", up)) or up in ("SCR", "REF", "---")

        def walk(node, inherited_pool=None):
            if isinstance(node, dict):
                cur_pool = inherited_pool
                for p_key in ("poolType", "oddsType", "poolCode", "pool"):
                    if isinstance(node.get(p_key), str) and node.get(p_key).strip():
                        cur_pool = self._norm_pool_name(node[p_key], pool_code)
                        break

                # 模式 A: 馬會標準 poolOdds 結構 (含 oddsNodes 列表)
                if isinstance(node.get("oddsNodes"), list):
                    matched_schemas.add("oddsNodes")
                    for od in node["oddsNodes"]:
                        if not isinstance(od, dict):
                            continue
                        comb = (
                            od.get("combString")
                            or od.get("combination")
                            or od.get("runnerNo")
                            or od.get("code")
                        )
                        val = self._unwrap_scalar(
                            od.get("oddsValue") if od.get("oddsValue") is not None else od.get("odds")
                        )
                        if comb is not None and is_valid_odds_token(val):
                            comb_clean = str(comb).strip().replace(",", "-")
                            items.append((cur_pool or pool_code, comb_clean, val))

                # 模式 B: 馬匹出賽列表 runners (含 winOdds / plaOdds / placeOdds)
                r_no_raw = node.get("no") or node.get("runnerNo") or node.get("horseNo") or node.get("code")
                if r_no_raw is not None and any(k in node for k in ("winOdds", "plaOdds", "placeOdds")):
                    r_no = str(r_no_raw).strip()
                    w_val = self._unwrap_scalar(node.get("winOdds"))
                    p_val = self._unwrap_scalar(
                        node.get("plaOdds") if node.get("plaOdds") is not None else node.get("placeOdds")
                    )
                    if is_valid_odds_token(w_val):
                        matched_schemas.add("runners.winOdds")
                        items.append(("win", r_no, w_val))
                    if is_valid_odds_token(p_val):
                        matched_schemas.add("runners.plaOdds")
                        items.append(("pla", r_no, p_val))

                # 模式 C: 通用組合節點 (combString + oddsValue / odds)
                if "combString" in node and ("oddsValue" in node or "odds" in node):
                    comb_clean = str(node["combString"]).strip().replace(",", "-")
                    val = self._unwrap_scalar(
                        node.get("oddsValue") if node.get("oddsValue") is not None else node.get("odds")
                    )
                    if is_valid_odds_token(val):
                        matched_schemas.add("combString.oddsValue")
                        items.append((cur_pool or pool_code, comb_clean, val))

                # 模式 D: 騎師王 / 練馬師王 (jockeyCode / trainerCode + oddsValue)
                jt_code = node.get("jockeyCode") or node.get("trainerCode") or node.get("contestantNo")
                if jt_code is not None and ("oddsValue" in node or "odds" in node):
                    val = self._unwrap_scalar(
                        node.get("oddsValue") if node.get("oddsValue") is not None else node.get("odds")
                    )
                    if is_valid_odds_token(val):
                        matched_schemas.add("jkc_tnc.oddsValue")
                        items.append((cur_pool or pool_code, str(jt_code).strip(), val))

                for v in node.values():
                    walk(v, inherited_pool=cur_pool)

            elif isinstance(node, list):
                for elem in node:
                    walk(elem, inherited_pool=inherited_pool)

        for entry in captured_jsons:
            walk(entry["data"])

        seen = set()
        deduped = []
        for sp, cb, ov in items:
            if len(cb) <= 30 and (sp, cb, ov) not in seen:
                seen.add((sp, cb, ov))
                deduped.append((sp, cb, ov))

        return deduped, sorted(list(matched_schemas))

    @staticmethod
    def _extract_odds_from_html(html, pool_code):
        """
        HTML Fallback：當 GraphQL / JSON 尚未載入或未命中時，從渲染後的 DOM / 表格擷取賠率
        """
        soup = BeautifulSoup(html, "html.parser")
        results = []

        # 1. 優先檢查帶明確 id 屬性的賠率元素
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

        # 2. 掃描所有 HTML <table> 結構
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

            # 情況 A: WP 獨贏及位置主表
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

            # 情況 B: WPQ 連贏 / 位置Q 二維矩陣表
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

            # 情況 C: 通用組合列表型表格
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

    def _extract_turnover(self, captured_jsons, html):
        """
        對齊馬會 GraphQL poolTurnovers / turnover 結構提取各彩池投注額，失敗則降級 HTML
        """
        turnover_rows = []
        matched_keys = set()

        def walk_to(node):
            if isinstance(node, dict):
                p_name = (
                    node.get("poolType")
                    or node.get("poolName")
                    or node.get("name")
                    or node.get("poolCode")
                )
                amt_raw = (
                    node.get("turnover")
                    if node.get("turnover") is not None
                    else (
                        node.get("totalInvestment")
                        if node.get("totalInvestment") is not None
                        else (
                            node.get("poolTotal")
                            if node.get("poolTotal") is not None
                            else node.get("investment")
                        )
                    )
                )
                amt_val = self._unwrap_scalar(amt_raw)
                if p_name is not None and amt_val is not None:
                    amt_clean = re.sub(r"[^\d.]", "", str(amt_val))
                    if amt_clean:
                        try:
                            num = float(amt_clean)
                            if num > 0:
                                matched_keys.add("GraphQL.turnover")
                                turnover_rows.append((str(p_name).strip(), num, "JSON_API"))
                        except ValueError:
                            pass

                for v in node.values():
                    walk_to(v)
            elif isinstance(node, list):
                for el in node:
                    walk_to(el)

        for entry in captured_jsons:
            walk_to(entry["data"])

        if turnover_rows:
            seen = set()
            out = []
            for pn, val, src in turnover_rows:
                if pn not in seen:
                    seen.add(pn)
                    out.append((pn, val, src))
            return out, sorted(list(matched_keys))

        # HTML Fallback
        soup = BeautifulSoup(html, "html.parser")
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
        return out, ["HTML_TABLE"]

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

        all_conditions = []
        all_odds = []
        all_turnovers = []

        json_hit_pools = 0
        html_fallback_pools = 0

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=self.headless)
            context = browser.new_context(
                user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
            )
            page = context.new_page()

            if venue_override and venue_override.strip().upper() in ("ST", "HV"):
                venue = venue_override.strip().upper()
                _, auto_races = self.detect_local_venue_and_races(page, iso_date)
                race_nos = target_race_nos if target_race_nos else (auto_races or list(range(1, 11)))
            else:
                venue, auto_races = self.detect_local_venue_and_races(page, iso_date)
                if not venue:
                    print(f"[提示] {iso_date} 並非本地賽馬日 (無 ST 或 HV 賽事)，跳過擷取。")
                    browser.close()
                    return
                race_nos = target_race_nos if target_race_nos else auto_races

            print(f"[快照擷取器] 鎖定本地賽馬日: {iso_date} [{venue}] | 場次: {race_nos}")

            for r_no in race_nos:
                race_id = f"{iso_date.replace('-', '')}_{venue}_R{r_no:02d}"
                print(f"\n--- 正在擷取 {iso_date} [{venue}] 第 {r_no} 場 ({race_id}) ---")

                # 1. 逐個單場彩池擷取
                for pool_code in SINGLE_RACE_POOLS:
                    url = f"{self.base_url}/{pool_code}/{iso_date}/{venue}/{r_no}"
                    jsons, dbg, html, body_text, last_upd = self._navigate_and_capture(page, url, wait_ms=2000)

                    if pool_code == "wp":
                        cond_rec = self._parse_race_conditions(body_text, iso_date, venue, r_no, last_upd)
                        all_conditions.append(cond_rec)
                        print(
                            f"  [賽事條件] {cond_rec['post_time']} | {cond_rec['race_class']} | "
                            f"{cond_rec['distance_m']}m | {cond_rec['surface']} | {cond_rec['course']} | "
                            f"{cond_rec['going']} | {cond_rec['race_name']}"
                        )

                    extracted, schemas = self._extract_odds_from_json_payloads(jsons, pool_code)
                    if extracted:
                        src_type = "JSON_API"
                        json_hit_pools += 1
                        schema_note = f"schema={','.join(schemas)}"
                    else:
                        extracted = self._extract_odds_from_html(html, pool_code)
                        src_type = "HTML_FALLBACK"
                        html_fallback_pools += 1
                        top_k = sorted(list(dbg["top_keys"]))[:4]
                        schema_note = f"HTTP200={dbg['http_200']},WS={dbg['ws_frames']},keys={top_k}"

                    now_ts = self._now_hkt_str()
                    for sub_pool, comb, val in extracted:
                        all_odds.append({
                            "race_id": race_id,
                            "race_date": iso_date,
                            "venue": venue,
                            "race_no": r_no,
                            "pool": sub_pool,
                            "combination": comb,
                            "odds_or_value": val,
                            "source_type": src_type,
                            "last_update": last_upd,
                            "scraped_at_hkt": now_ts
                        })

                    print(
                        f"  -> 彩池 [{pool_code:<3}] 取得 {len(extracted):>3} 筆 ({src_type:<13} | {schema_note}) "
                        f"| Last Update: {last_upd or 'N/A'}"
                    )
                    time.sleep(self.delay_sec)

                # 2. 擷取該場次投注額 (Turnover)
                to_url = f"{self.base_url}/turnover/{iso_date}/{venue}/{r_no}"
                to_jsons, to_dbg, to_html, _, to_upd = self._navigate_and_capture(page, to_url, wait_ms=1800)
                to_items, to_schemas = self._extract_turnover(to_jsons, to_html)
                now_ts = self._now_hkt_str()
                for p_name, amt, src_type in to_items:
                    all_turnovers.append({
                        "race_id": race_id,
                        "race_date": iso_date,
                        "venue": venue,
                        "race_no": r_no,
                        "pool_name": p_name,
                        "turnover_hkd": amt,
                        "source_type": src_type,
                        "last_update": to_upd,
                        "scraped_at_hkt": now_ts
                    })
                to_src_label = to_items[0][2] if to_items else "EMPTY"
                print(
                    f"  -> 投注額 [turnover] 取得 {len(to_items):>2} 項 ({to_src_label:<13} | {','.join(to_schemas)}) "
                    f"| Last Update: {to_upd or 'N/A'}"
                )

                # 3. 嘗試擷取該場次對應的過關 / 騎師王 / 練馬師王彩池
                for m_pool in MULTI_AND_SPECIAL_POOLS:
                    m_url = f"{self.base_url}/{m_pool}/{iso_date}/{venue}/{r_no}"
                    m_jsons, m_dbg, m_html, m_text, m_upd = self._navigate_and_capture(page, m_url, wait_ms=1500)
                    if "NO INFORMATION" in m_text.upper() or "NOT AVAILABLE" in m_text.upper():
                        continue

                    m_extracted, m_schemas = self._extract_odds_from_json_payloads(m_jsons, m_pool)
                    if m_extracted:
                        m_src = "JSON_API"
                        json_hit_pools += 1
                        m_note = f"schema={','.join(m_schemas)}"
                    else:
                        m_extracted = self._extract_odds_from_html(m_html, m_pool)
                        m_src = "HTML_FALLBACK"
                        if m_extracted:
                            html_fallback_pools += 1
                        m_note = f"HTTP200={m_dbg['http_200']},WS={m_dbg['ws_frames']}"

                    if m_extracted:
                        now_ts = self._now_hkt_str()
                        for sub_pool, comb, val in m_extracted:
                            all_odds.append({
                                "race_id": race_id,
                                "race_date": iso_date,
                                "venue": venue,
                                "race_no": r_no,
                                "pool": sub_pool,
                                "combination": comb,
                                "odds_or_value": val,
                                "source_type": m_src,
                                "last_update": m_upd,
                                "scraped_at_hkt": now_ts
                            })
                        print(
                            f"  -> 特別/過關 [{m_pool:<3}] 取得 {len(m_extracted):>3} 筆 ({m_src:<13} | {m_note}) "
                            f"| Last Update: {m_upd or 'N/A'}"
                        )

            browser.close()

        # 寫入三份結構化 CSV 檔案
        self._append_dedup_csv(all_conditions, self.conditions_csv, CONDITION_COLUMNS, ["race_id"])
        self._append_dedup_csv(all_odds, self.odds_csv, ODDS_COLUMNS, ["race_id", "pool", "combination", "last_update"])
        self._append_dedup_csv(all_turnovers, self.turnover_csv, TURNOVER_COLUMNS, ["race_id", "pool_name", "last_update"])

        total_pools = max(json_hit_pools + html_fallback_pools, 1)
        json_pct = (json_hit_pools / total_pools) * 100.0

        print("\n" + "=" * 86)
        print("  HKJC 全彩池快照擷取與 GraphQL 命中除錯摘要")
        print("=" * 86)
        print(f"  - GraphQL / WS JSON 直接命中 : {json_hit_pools} 個彩池 ({json_pct:.1f}%)")
        print(f"  - HTML DOM 渲染備援命中      : {html_fallback_pools} 個彩池 ({100.0 - json_pct:.1f}%)")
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

    scraper = HKJCOddsSnapshotScraper(headless=True, delay_sec=0.8)
    scraper.scrape_raceday_snapshots(
        race_date_input=date_arg,
        venue_override=venue_arg,
        target_race_nos=races_arg
    )
