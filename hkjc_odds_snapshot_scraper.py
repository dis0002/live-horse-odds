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
        """統一轉換為 YYYY-MM-DD 格式"""
        s = str(date_input).strip().replace("/", "-")
        dt = datetime.strptime(s, "%Y-%m-%d")
        return dt.strftime("%Y-%m-%d")

    @staticmethod
    def _extract_last_update(text):
        """從頁面文字擷取 'Last Update: 29/11/2026 14:26'"""
        m = re.search(r"Last\s*Update\s*:\s*(\d{1,2}/\d{1,2}/\d{4}\s+\d{1,2}:\d{2})", text, re.IGNORECASE)
        return m.group(1).strip() if m else ""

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

        # 備援：透過 RaceCard.aspx 確認本地馬場與場次選單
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

        # 偵測該本地賽馬日共有幾場 (通常 8-11 場)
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

    def _parse_race_conditions(self, body_text, html_content, iso_date, venue, race_no, last_update):
        """
        解析賽事條件字串，例如：
        '29/11, SUN, 13:45, Class 4, 1200m, TURF, CHEVALIER COLD STORAGE & LOGISTICS HANDICAP, "C" Course, GOOD'
        將每個項目拆分為獨立欄位。
        """
        dt_obj = datetime.strptime(iso_date, "%Y-%m-%d")
        default_short = dt_obj.strftime("%d/%m")
        default_dow = dt_obj.strftime("%a").upper()

        record = {
            "race_id": f"{iso_date.replace('-', '')}_{venue}_R{race_no:02d}",
            "race_date": iso_date,
            "venue": venue,
            "race_no": race_no,
            "date_short": default_short,
            "day_of_week": default_dow,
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

        # 尋找包含 "DD/MM, DAY, HH:MM, Class X, XXXXm, ..." 的特徵區塊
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

            # 截斷後續可能連帶的按鈕或選單文字
            tail_str = re.split(r'\b(?:Win|Place|Quinella|Last Update|Sectional|Race Card)\b', tail_str, maxsplit=1, flags=re.IGNORECASE)[0]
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
            # 備援逐項正則抽取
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
        載入網頁並同時攔截所有 GraphQL / JSON 回應；
        回傳 (captured_json_list, rendered_html, rendered_body_text, last_update_str)
        """
        captured_jsons = []

        def handle_response(response):
            try:
                if response.status == 200:
                    r_url = response.url.lower()
                    ctype = response.headers.get("content-type", "").lower()
                    if "graphql" in r_url or "json" in ctype or "/api/" in r_url:
                        data = response.json()
                        if data:
                            captured_jsons.append({"url": response.url, "data": data})
            except Exception:
                pass

        page.on("response", handle_response)
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=25000)
            try:
                page.wait_for_selector("table, [class*='odds'], [class*='pool'], [class*='turnover']", timeout=7000)
            except Exception:
                pass
            page.wait_for_timeout(wait_ms)
        finally:
            page.remove_listener("response", handle_response)

        html = page.content()
        body_text = self._clean_text(page.inner_text("body"))
        last_update = self._extract_last_update(body_text)
        return captured_jsons, html, body_text, last_update

    @staticmethod
    def _extract_odds_from_json_payloads(captured_jsons, pool_code):
        """
        嘗試從攔截到的 GraphQL / JSON 回應遞迴抽取賠率項目
        """
        items = []

        def walk(node):
            if isinstance(node, dict):
                # 常見 HKJC GraphQL 賠率節點結構: combString / odds / poolType / runnerNo
                comb = (
                    node.get("combString")
                    or node.get("combination")
                    or node.get("runnerNo")
                    or node.get("horseNo")
                    or node.get("id")
                )
                odds_val = (
                    node.get("odds")
                    or node.get("winOdds")
                    or node.get("currentOdds")
                    or node.get("value")
                )
                p_type = str(node.get("poolType") or node.get("oddsType") or "").lower()

                if comb is not None and odds_val is not None:
                    odds_str = str(odds_val).strip()
                    if re.match(r'^\d+(\.\d+)?$', odds_str) or odds_str in ("SCR", "REF"):
                        sub_pool = p_type if p_type else pool_code
                        items.append((sub_pool, str(comb).strip(), odds_str))

                # 專門處理 WP 同時包含 winOdds 與 placeOdds 的物件
                if "runnerNo" in node and ("winOdds" in node or "placeOdds" in node):
                    r_no = str(node["runnerNo"]).strip()
                    if node.get("winOdds") is not None:
                        items.append(("win", r_no, str(node["winOdds"]).strip()))
                    if node.get("placeOdds") is not None:
                        items.append(("pla", r_no, str(node["placeOdds"]).strip()))

                for v in node.values():
                    walk(v)
            elif isinstance(node, list):
                for elem in node:
                    walk(elem)

        for entry in captured_jsons:
            walk(entry["data"])

        # 去除重複並過濾無效雜訊
        seen = set()
        deduped = []
        for sp, cb, ov in items:
            if len(cb) <= 25 and (sp, cb, ov) not in seen:
                seen.add((sp, cb, ov))
                deduped.append((sp, cb, ov))
        return deduped

    @staticmethod
    def _extract_odds_from_html(html, pool_code):
        """
        HTML Fallback：當 GraphQL / JSON 無法解析時，直接從渲染後的 HTML 表格與元素擷取賠率
        """
        soup = BeautifulSoup(html, "html.parser")
        results = []

        # 1. 優先檢查帶明確 id / data 属性的賠率格子 (如 winOdds_1, qinOdds_1_2)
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

            # 情況 A: WP 獨贏及位置主表 (含 Horse No. / Win / Place)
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

            # 情況 B: WPQ 連贏 / 位置Q 二維矩陣表 (第一欄與第一列皆為馬號 1..14)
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

            # 情況 C: 通用組合列表型表格 (如 tri / tce / fct / ff / qtt / dbl / dt / tbl / 6up / jkc / tnc)
            for r in grid[1:]:
                if len(r) >= 2:
                    # 找出組合欄與賠率欄
                    comb_candidates = [c for c in r[:-1] if re.match(r"^[\dA-Za-z\-\>\+\/\(\)\s]{1,25}$", c) and c != ""]
                    odds_val = r[-1]
                    if comb_candidates and re.match(r"^\d+(\.\d+)?$|^(SCR|REF)$", odds_val.upper()):
                        comb_str = " | ".join(comb_candidates[:2])
                        results.append((pool_code, comb_str, odds_val))

        # 去重
        seen = set()
        deduped = []
        for sp, cb, ov in results:
            if (sp, cb, ov) not in seen:
                seen.add((sp, cb, ov))
                deduped.append((sp, cb, ov))
        return deduped

    @staticmethod
    def _extract_turnover(captured_jsons, html):
        """
        優先從 JSON 提取各彩池投注額，失敗則從 HTML 表格提取
        """
        turnover_rows = []

        # 1. JSON 嘗試
        def walk_to(node):
            if isinstance(node, dict):
                p_name = node.get("poolName") or node.get("poolType") or node.get("name")
                amt = node.get("turnover") or node.get("poolTotal") or node.get("investment") or node.get("amount")
                if p_name is not None and amt is not None:
                    amt_clean = re.sub(r"[^\d.]", "", str(amt))
                    if amt_clean and float(amt_clean) > 0:
                        turnover_rows.append((str(p_name).strip(), float(amt_clean), "JSON_API"))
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
            return out

        # 2. HTML Fallback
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
        return out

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

                # 1. 逐個單場彩池擷取 (wp 同時取得賽事條件)
                for pool_code in SINGLE_RACE_POOLS:
                    url = f"{self.base_url}/{pool_code}/{iso_date}/{venue}/{r_no}"
                    jsons, html, body_text, last_upd = self._navigate_and_capture(page, url, wait_ms=2000)

                    if pool_code == "wp":
                        cond_rec = self._parse_race_conditions(body_text, html, iso_date, venue, r_no, last_upd)
                        all_conditions.append(cond_rec)
                        print(f"  [賽事條件] {cond_rec['post_time']} | {cond_rec['race_class']} | {cond_rec['distance_m']}m | {cond_rec['surface']} | {cond_rec['course']} | {cond_rec['going']} | {cond_rec['race_name']}")

                    extracted = self._extract_odds_from_json_payloads(jsons, pool_code)
                    src_type = "JSON_API"
                    if not extracted:
                        extracted = self._extract_odds_from_html(html, pool_code)
                        src_type = "HTML_FALLBACK"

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

                    print(f"  -> 彩池 [{pool_code:<3}] 取得 {len(extracted):>3} 筆 ({src_type}) | Last Update: {last_upd or 'N/A'}")
                    time.sleep(self.delay_sec)

                # 2. 擷取該場次投注額 (Turnover)
                to_url = f"{self.base_url}/turnover/{iso_date}/{venue}/{r_no}"
                to_jsons, to_html, _, to_upd = self._navigate_and_capture(page, to_url, wait_ms=1800)
                to_items = self._extract_turnover(to_jsons, to_html)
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
                print(f"  -> 投注額 [turnover] 取得 {len(to_items):>2} 項 | Last Update: {to_upd or 'N/A'}")

                # 3. 嘗試擷取該場次對應的過關 / 騎師王 / 練馬師王彩池 (若該場無此彩池則自動略過)
                for m_pool in MULTI_AND_SPECIAL_POOLS:
                    m_url = f"{self.base_url}/{m_pool}/{iso_date}/{venue}/{r_no}"
                    m_jsons, m_html, m_text, m_upd = self._navigate_and_capture(page, m_url, wait_ms=1500)
                    if "NO INFORMATION" in m_text.upper() or "NOT AVAILABLE" in m_text.upper():
                        continue

                    m_extracted = self._extract_odds_from_json_payloads(m_jsons, m_pool)
                    m_src = "JSON_API"
                    if not m_extracted:
                        m_extracted = self._extract_odds_from_html(m_html, m_pool)
                        m_src = "HTML_FALLBACK"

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
                        print(f"  -> 特別/過關 [{m_pool:<3}] 取得 {len(m_extracted):>3} 筆 ({m_src}) | Last Update: {m_upd or 'N/A'}")

            browser.close()

        # 寫入三份結構化 CSV 檔案
        self._append_dedup_csv(all_conditions, self.conditions_csv, CONDITION_COLUMNS, ["race_id"])
        self._append_dedup_csv(all_odds, self.odds_csv, ODDS_COLUMNS, ["race_id", "pool", "combination", "last_update"])
        self._append_dedup_csv(all_turnovers, self.turnover_csv, TURNOVER_COLUMNS, ["race_id", "pool_name", "last_update"])

        print("\n" + "=" * 80)
        print(f"  快照儲存完成！")
        print(f"  - 賽事條件檔 : {self.conditions_csv} (+{len(all_conditions)} 場)")
        print(f"  - 全彩池賠率 : {self.odds_csv} (+{len(all_odds)} 筆)")
        print(f"  - 彩池投注額 : {self.turnover_csv} (+{len(all_turnovers)} 筆)")
        print("=" * 80)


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
