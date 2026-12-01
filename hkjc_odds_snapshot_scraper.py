import os
import re
import sys
import json
from datetime import datetime, timezone, timedelta
import pandas as pd
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright


CORE_TARGET_POOLS = {
    "pla", "qin", "qpl", "tritop", "tcetop",
    "fct", "fftop", "qtttop", "jkc", "tnc"
}

CORE_PM_ODDS_TYPES = [
    "PLA", "QIN", "QPL", "TRITOP", "TCETOP", "FCT", "FFTOP", "QTTTOP"
]

ALL_PM_ODDS_TYPES = [
    "WIN", "PLA", "QIN", "QPL", "TRI", "TRITOP", "TCE", "TCETOP",
    "FCT", "FF", "FFTOP", "QTT", "QTTTOP", "DBL", "DT", "TBL", "SixUP"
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
    "SIXUP": "6up",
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
        conditions_csv="hkjc_race_conditions.csv",
        odds_csv="hkjc_all_pool_odds.csv",
        turnover_csv="hkjc_pool_turnover.csv"
    ):
        self.headless = headless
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
    def _normalize_date(date_input):
        s = str(date_input).strip().replace("/", "-")
        dt = datetime.strptime(s, "%Y-%m-%d")
        return dt.strftime("%Y-%m-%d")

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
    def _format_post_time_hhmm(raw_pt):
        if not raw_pt:
            return ""
        s = str(raw_pt).strip()
        if "T" in s:
            try:
                dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
                return dt.astimezone(timezone(timedelta(hours=8))).strftime("%H:%M")
            except Exception:
                pass
        m = re.search(r"\b(\d{1,2}:\d{2})\b", s)
        return m.group(1) if m else s

    @staticmethod
    def _unwrap_scalar(val):
        if val is None:
            return None
        if isinstance(val, dict):
            for k in ("oddsValue", "value", "odds", "currentOdds", "amount", "investment", "turnover"):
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

    @staticmethod
    def _is_pool_allowed(pool_norm, pool_mode):
        if pool_mode == "ALL":
            return True
        return pool_norm.lower() in CORE_TARGET_POOLS

    @staticmethod
    def _inject_all_pools_into_native_query(native_query, pm_odds_types):
        """
        在瀏覽器自身發出的原生 GraphQL Query 中，無縫注入完整 pmPools(oddsTypes:[...]) { oddsNodes { combString oddsValue } }，
        完全保留原有的 operationName、variables、片段與驗證標頭，100% 通過 RBAC 與 Schema 驗證。
        """
        pm_enum_str = " ".join(pm_odds_types)
        extra_block = (
            f" pmOddsBatch:pmPools(oddsTypes:[{pm_enum_str}])"
            f"{{id leg{{number races}}status oddsType lastUpdateTime oddsNodes{{combString oddsValue}}}}"
        )
        # 插入在 raceMeetings(date:$date venueCode:$venueCode){...} 內部的 poolInvs:pmPools 之前
        if "poolInvs:pmPools" in native_query:
            return native_query.replace("poolInvs:pmPools", extra_block.strip() + " poolInvs:pmPools", 1)
        return native_query

    def _visit_with_query_injection(self, page, url, pm_odds_types, wait_ms=2200):
        """
        透過 page.route 攔截頁面自身發出的 GraphQL 請求，注入全彩池查詢字段後直接放行，
        並側錄完整回傳的 JSON 回應。
        """
        captured_jsons = []

        def handle_route(route):
            req = route.request
            if req.method == "POST" and "graphql" in req.url.lower():
                try:
                    post_data = req.post_data
                    if post_data:
                        payload = json.loads(post_data)
                        q_str = payload.get("query") or ""
                        if "raceMeetings" in q_str and "pmOddsBatch" not in q_str:
                            payload["query"] = self._inject_all_pools_into_native_query(q_str, pm_odds_types)
                            route.continue_(post_data=json.dumps(payload))
                            return
                except Exception:
                    pass
            route.continue_()

        def on_response(resp):
            try:
                if resp.status == 200 and "graphql" in resp.url.lower():
                    data = resp.json()
                    if data:
                        captured_jsons.append(data)
            except Exception:
                pass

        page.route("**/graphql/**", handle_route)
        page.on("response", on_response)
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=25000)
            page.wait_for_timeout(wait_ms)
            body_text = re.sub(r"\s+", " ", page.inner_text("body")).strip()
        finally:
            page.remove_listener("response", on_response)
            page.unroute("**/graphql/**", handle_route)

        return captured_jsons, body_text

    def _parse_official_graphql_data(
        self, json_list, iso_date, venue, pool_mode="CORE", target_race_nos=None
    ):
        dt_obj = datetime.strptime(iso_date, "%Y-%m-%d")
        now_ts = self._now_hkt_str()
        fallback_short_ts = self._now_hk_short_ts()

        target_meeting = None
        for payload in json_list:
            meetings = ((payload.get("data") or {}).get("raceMeetings")) or []
            if isinstance(meetings, list):
                for m in meetings:
                    if isinstance(m, dict) and str(m.get("venueCode") or "").upper() == venue and m.get("races"):
                        target_meeting = m
                        break
            if target_meeting:
                break

        if not target_meeting:
            return [], [], [], []

        race_upd_map = {}
        global_latest_upd = ""

        for inv in (target_meeting.get("poolInvs") or []):
            upd_str = self._format_iso_to_hk_ts(inv.get("lastUpdateTime"))
            if upd_str:
                global_latest_upd = upd_str
                leg_races = (inv.get("leg") or {}).get("races") or []
                for r_item in leg_races:
                    if str(r_item).isdigit():
                        race_upd_map[int(r_item)] = upd_str

        for pm in (target_meeting.get("pmOddsBatch") or []):
            upd_str = self._format_iso_to_hk_ts(pm.get("lastUpdateTime"))
            if upd_str:
                global_latest_upd = upd_str
                leg_races = (pm.get("leg") or {}).get("races") or []
                for r_item in leg_races:
                    if str(r_item).isdigit():
                        race_upd_map[int(r_item)] = upd_str

        if not global_latest_upd:
            global_latest_upd = fallback_short_ts

        conditions = []
        odds_rows = []
        available_races = []

        for r in (target_meeting.get("races") or []):
            r_no = int(r.get("no") or 0)
            if r_no <= 0:
                continue
            available_races.append(r_no)
            if target_race_nos and r_no not in target_race_nos:
                continue

            race_id = f"{iso_date.replace('-', '')}_{venue}_R{r_no:02d}"
            r_upd = race_upd_map.get(r_no) or global_latest_upd

            track_desc = str(((r.get("raceTrack") or {}).get("description_en")) or "").upper()
            surface = "AWT" if ("ALL WEATHER" in track_desc or "AWT" in track_desc) else ("TURF" if track_desc else "")
            course_code = str(((r.get("raceCourse") or {}).get("displayCode")) or "").strip().upper()
            if not course_code:
                course_desc = str(((r.get("raceCourse") or {}).get("description_en")) or "")
                course_code = course_desc.replace('"', '').replace("Course", "").replace("course", "").strip().upper()

            conditions.append({
                "race_id": race_id,
                "race_date": iso_date,
                "venue": venue,
                "race_no": r_no,
                "date_short": dt_obj.strftime("%d/%m"),
                "day_of_week": str(target_meeting.get("dateOfWeek") or dt_obj.strftime("%a")).upper()[:3],
                "post_time": self._format_post_time_hhmm(r.get("postTime")),
                "race_class": str(r.get("raceClass_en") or "").strip(),
                "distance_m": str(r.get("distance") or "").strip(),
                "surface": surface,
                "race_name": str(r.get("raceName_en") or "").strip(),
                "course": course_code,
                "going": str(r.get("go_en") or "").strip().upper(),
                "last_update": r_upd,
                "scraped_at_hkt": now_ts
            })

            if self._is_pool_allowed("win", pool_mode):
                for runner in (r.get("runners") or []):
                    h_no = str(runner.get("no") or "").strip()
                    w_val = self._unwrap_scalar(runner.get("winOdds"))
                    if h_no and w_val:
                        odds_rows.append({
                            "race_id": race_id, "race_date": iso_date, "venue": venue, "race_no": r_no,
                            "pool": "win", "combination": h_no, "odds_or_value": w_val,
                            "source_type": "BATCH_GRAPHQL", "last_update": r_upd, "scraped_at_hkt": now_ts
                        })

        available_races = sorted(available_races)
        first_race_no = (target_race_nos[0] if target_race_nos else (available_races[0] if available_races else 1))

        turnover_rows = []
        for inv in (target_meeting.get("poolInvs") or []):
            p_type_raw = str(inv.get("oddsType") or "").strip().upper()
            amt_raw = inv.get("investment")
            if not p_type_raw or amt_raw is None:
                continue
            try:
                amt_val = float(re.sub(r"[^\d.]", "", str(amt_raw)))
            except ValueError:
                continue
            if amt_val <= 0:
                continue

            leg_races = (inv.get("leg") or {}).get("races") or []
            use_r = int(leg_races[0]) if (leg_races and str(leg_races[0]).isdigit()) else first_race_no
            if target_race_nos and use_r not in target_race_nos:
                continue

            race_id = f"{iso_date.replace('-', '')}_{venue}_R{use_r:02d}"
            upd_str = self._format_iso_to_hk_ts(inv.get("lastUpdateTime")) or race_upd_map.get(use_r) or global_latest_upd

            turnover_rows.append({
                "race_id": race_id,
                "race_date": iso_date,
                "venue": venue,
                "race_no": use_r,
                "pool_name": p_type_raw,
                "turnover_hkd": amt_val,
                "source_type": "BATCH_GRAPHQL",
                "last_update": upd_str,
                "scraped_at_hkt": now_ts
            })

        # 解析注入批次取得的所有平分彩池賠率 (pmOddsBatch + 頁面原有的 pmPools)
        all_pm_lists = list(target_meeting.get("pmOddsBatch") or []) + list(target_meeting.get("pmPools") or [])
        for payload in json_list:
            sub_meetings = ((payload.get("data") or {}).get("raceMeetings")) or []
            if isinstance(sub_meetings, list):
                for sm in sub_meetings:
                    if isinstance(sm, dict) and str(sm.get("venueCode") or "").upper() == venue:
                        all_pm_lists.extend(sm.get("pmPools") or [])

        seen_odds_keys = set()
        for pm in all_pm_lists:
            if not isinstance(pm, dict):
                continue
            p_type_raw = str(pm.get("oddsType") or "").strip().upper()
            p_norm = self._norm_pool_name(p_type_raw, p_type_raw.lower())
            if not p_norm or not self._is_pool_allowed(p_norm, pool_mode):
                continue

            leg_races = (pm.get("leg") or {}).get("races") or []
            use_r = int(leg_races[0]) if (leg_races and str(leg_races[0]).isdigit()) else first_race_no
            if target_race_nos and use_r not in target_race_nos:
                continue

            race_id = f"{iso_date.replace('-', '')}_{venue}_R{use_r:02d}"
            upd_str = (
                self._format_iso_to_hk_ts(pm.get("lastUpdateTime"))
                or race_upd_map.get(use_r)
                or global_latest_upd
            )

            for node in (pm.get("oddsNodes") or []):
                if not isinstance(node, dict):
                    continue
                comb = str(node.get("combString") or "").strip().replace(",", "-")
                ov = self._unwrap_scalar(node.get("oddsValue"))
                if comb and ov:
                    dedup_k = (race_id, p_norm, comb)
                    if dedup_k not in seen_odds_keys:
                        seen_odds_keys.add(dedup_k)
                        odds_rows.append({
                            "race_id": race_id,
                            "race_date": iso_date,
                            "venue": venue,
                            "race_no": use_r,
                            "pool": p_norm,
                            "combination": comb,
                            "odds_or_value": ov,
                            "source_type": "BATCH_GRAPHQL",
                            "last_update": upd_str,
                            "scraped_at_hkt": now_ts
                        })

        return available_races, conditions, odds_rows, turnover_rows

    def _fetch_jkc_tnc_via_sniffer_or_html(self, page, iso_date, venue, first_r, sp_pool, default_upd):
        url = f"{self.base_url}/{sp_pool}/{iso_date}/{venue}/{first_r}"
        sniffed_jsons = []

        def on_resp(resp):
            try:
                if resp.status == 200 and "graphql" in resp.url.lower():
                    data = resp.json()
                    if data:
                        sniffed_jsons.append(data)
            except Exception:
                pass

        page.on("response", on_resp)
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=20000)
            page.wait_for_timeout(1600)
        finally:
            page.remove_listener("response", on_resp)

        html = page.content()
        body_text = re.sub(r"\s+", " ", page.inner_text("body")).strip()
        if "NO INFORMATION" in body_text.upper() or "NOT AVAILABLE" in body_text.upper():
            return []

        m_upd = re.search(r"Last\s*Update\s*:\s*(\d{1,2}/\d{1,2}/\d{4}\s+\d{1,2}:\d{2})", body_text, re.IGNORECASE)
        upd_ts = m_upd.group(1).strip() if m_upd else default_upd
        now_ts = self._now_hkt_str()
        first_race_id = f"{iso_date.replace('-', '')}_{venue}_R{first_r:02d}"

        gql_rows = []

        def walk_fo(node):
            if isinstance(node, dict):
                comb = (
                    node.get("combString")
                    or node.get("contestantNo")
                    or node.get("jockeyCode")
                    or node.get("trainerCode")
                    or node.get("code")
                )
                ov = self._unwrap_scalar(
                    node.get("oddsValue")
                    if node.get("oddsValue") is not None
                    else (node.get("currentOdds") if node.get("currentOdds") is not None else node.get("odds"))
                )
                if comb is not None and ov and re.match(r"^\d+(\.\d+)?$|^(SCR|REF)$", ov.upper()):
                    comb_s = str(comb).strip()
                    if len(comb_s) <= 20:
                        gql_rows.append((comb_s, ov))
                for v in node.values():
                    walk_fo(v)
            elif isinstance(node, list):
                for el in node:
                    walk_fo(el)

        for j_obj in sniffed_jsons:
            walk_fo(j_obj)

        if gql_rows:
            seen = set()
            out = []
            for cb, val in gql_rows:
                if cb not in seen:
                    seen.add(cb)
                    out.append({
                        "race_id": first_race_id, "race_date": iso_date, "venue": venue, "race_no": first_r,
                        "pool": sp_pool, "combination": cb, "odds_or_value": val,
                        "source_type": "BATCH_GRAPHQL", "last_update": upd_ts, "scraped_at_hkt": now_ts
                    })
            return out

        soup = BeautifulSoup(html, "html.parser")
        rows = []
        for el in soup.find_all(attrs={"id": re.compile(r"odds_", re.IGNORECASE)}):
            el_id = el.get("id", "")
            val = re.sub(r"\s+", "", el.get_text())
            if val and (re.match(r"^\d+(\.\d+)?$", val) or val.upper() in ("SCR", "REF")):
                parts = [p for p in el_id.split("_") if p]
                if len(parts) >= 3 and parts[0].lower() == "odds":
                    sub_p = self._norm_pool_name(parts[1], sp_pool)
                    comb = "-".join(parts[2:])
                else:
                    sub_p = sp_pool
                    comb = parts[-1] if parts else el_id
                if sub_p == sp_pool:
                    rows.append({
                        "race_id": first_race_id, "race_date": iso_date, "venue": venue, "race_no": first_r,
                        "pool": sp_pool, "combination": comb, "odds_or_value": val,
                        "source_type": "HTML_FALLBACK", "last_update": upd_ts, "scraped_at_hkt": now_ts
                    })
        return rows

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

    def scrape_raceday_snapshots(self, race_date_input=None, venue_override=None, target_race_nos=None, pool_mode="CORE"):
        hk_today = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d")
        iso_date = self._normalize_date(race_date_input) if race_date_input else hk_today
        v_override = venue_override.strip().upper() if (venue_override and venue_override.strip().upper() in ("ST", "HV")) else None
        mode = pool_mode.strip().upper() if pool_mode else "CORE"
        if mode not in ("CORE", "ALL"):
            mode = "CORE"

        pm_list = CORE_PM_ODDS_TYPES if mode == "CORE" else ALL_PM_ODDS_TYPES

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=self.headless)
            context = browser.new_context(
                user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
            )
            page = context.new_page()

            venue = v_override
            captured_jsons = []

            candidates = [venue] if venue else ["ST", "HV"]
            for cand in candidates:
                print(f"[原生路由注入批次查詢] 正在載入並攔截 {iso_date} [{cand}] (模式: {mode})...")
                jsons, body_txt = self._visit_with_query_injection(
                    page, f"{self.base_url}/wp/{iso_date}/{cand}/1", pm_list, wait_ms=2200
                )
                has_meeting = False
                for payload in jsons:
                    meetings = ((payload.get("data") or {}).get("raceMeetings")) or []
                    if isinstance(meetings, list):
                        for m in meetings:
                            if isinstance(m, dict) and str(m.get("venueCode") or "").upper() == cand and m.get("races"):
                                has_meeting = True
                                break
                    if has_meeting:
                        break

                if has_meeting or ("RACE 1" in body_txt.upper() and ("WIN" in body_txt.upper() or "PLACE" in body_txt.upper()) and "NO RACE" not in body_txt.upper()):
                    venue = cand
                    captured_jsons = jsons
                    break

            if not venue:
                print(f"[提示] {iso_date} 並非本地賽馬日 (無 ST 或 HV 賽事)，跳過擷取。")
                browser.close()
                return

            available_races, all_conditions, all_odds, all_turnovers = self._parse_official_graphql_data(
                captured_jsons, iso_date, venue, pool_mode=mode, target_race_nos=target_race_nos
            )

            first_r = target_race_nos[0] if target_race_nos else (available_races[0] if available_races else 1)
            default_upd = all_conditions[0]["last_update"] if all_conditions else self._now_hk_short_ts()

            for sp_pool in ("jkc", "tnc"):
                if self._is_pool_allowed(sp_pool, mode):
                    sp_rows = self._fetch_jkc_tnc_via_sniffer_or_html(page, iso_date, venue, first_r, sp_pool, default_upd)
                    all_odds.extend(sp_rows)

            browser.close()

        self._append_dedup_csv(all_conditions, self.conditions_csv, CONDITION_COLUMNS, ["race_id"])
        self._append_dedup_csv(all_odds, self.odds_csv, ODDS_COLUMNS, ["race_id", "pool", "combination", "last_update"])
        self._append_dedup_csv(all_turnovers, self.turnover_csv, TURNOVER_COLUMNS, ["race_id", "pool_name", "last_update"])

        batch_gql_cnt = sum(1 for x in all_odds if x.get("source_type") == "BATCH_GRAPHQL")
        html_cnt = sum(1 for x in all_odds if x.get("source_type") == "HTML_FALLBACK")
        pools_summary = sorted(list({x["pool"] for x in all_odds}))
        empty_upd_cnt = sum(1 for x in all_odds if not str(x.get("last_update", "")).strip())

        print("\n" + "=" * 86)
        print(f"  HKJC 單次 GraphQL 全彩池快照完成摘要 (日期: {iso_date} | 馬場: {venue} | 模式: {mode})")
        print("=" * 86)
        print(f"  - 涵蓋場次         : {target_race_nos or available_races}")
        print(f"  - 涵蓋彩池清單     : {', '.join(pools_summary)}")
        print(f"  - 資料來源分佈     : BATCH_GRAPHQL = {batch_gql_cnt} 筆 | HTML_FALLBACK = {html_cnt} 筆")
        print(f"  - 空白時間戳檢查   : {empty_upd_cnt} 筆 (已確保 fftop/qtttop 100% 補齊 last_update)")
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

    scraper = HKJCOddsSnapshotScraper(headless=True)
    scraper.scrape_raceday_snapshots(
        race_date_input=date_arg,
        venue_override=venue_arg,
        target_race_nos=races_arg,
        pool_mode=mode_arg
    )
