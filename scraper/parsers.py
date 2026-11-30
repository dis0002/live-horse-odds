import re
from datetime import datetime
from typing import Dict, Optional


def normalize_date_str(date_input: str) -> str:
    """
    Converts '2026/11/29' or '29/11/2026' into canonical 'YYYY-MM-DD' ('2026-11-29').
    """
    cleaned = date_input.strip().replace("/", "-")
    # Handle DD-MM-YYYY -> YYYY-MM-DD
    if re.match(r"^\d{2}-\d{2}-\d{4}$", cleaned):
        dd, mm, yyyy = cleaned.split("-")
        return f"{yyyy}-{mm}-{dd}"
    if re.match(r"^\d{4}-\d{2}-\d{2}$", cleaned):
        return cleaned
    raise ValueError(f"Invalid date format '{date_input}'. Expected YYYY-MM-DD (e.g. 2026-11-29).")


def parse_race_conditions(raw_text: str, venue: str, race_no: int) -> Dict[str, Optional[str]]:
    """
    Splits HKJC race condition banner into discrete columns.
    Example input:
    '29/11, SUN, 13:45, Class 4, 1200m, TURF, CHEVALIER COLD STORAGE & LOGISTICS HANDICAP, "C" Course, GOOD'
    """
    cleaned = re.sub(r"\s+", " ", raw_text).strip()
    parts = [p.strip() for p in cleaned.split(",")]

    result = {
        "venue": venue.upper(),
        "race_no": race_no,
        "race_date_short": None,
        "day_of_week": None,
        "post_time": None,
        "race_class": None,
        "distance": None,
        "surface": None,
        "race_name": None,
        "course": None,
        "going": None,
        "raw_conditions": cleaned,
    }

    if not parts:
        return result

    # Standard positional slots when full banner is present
    if len(parts) >= 1 and re.match(r"^\d{1,2}/\d{1,2}$", parts[0]):
        result["race_date_short"] = parts[0]
    if len(parts) >= 2 and parts[1].upper() in {"MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN"}:
        result["day_of_week"] = parts[1].upper()
    if len(parts) >= 3 and re.match(r"^\d{1,2}:\d{2}$", parts[2]):
        result["post_time"] = parts[2]

    # Classify remaining tokens by pattern so missing course (e.g. All Weather Track) never shifts columns
    remaining = parts[3:] if len(parts) > 3 else []
    unassigned = []

    for token in remaining:
        upper_tok = token.upper()
        if re.search(r"\b(CLASS\s*\d|GROUP\s*\d|GRIFFIN|RESTRICTED|4YO)\b", upper_tok):
            result["race_class"] = token
        elif re.match(r"^\d{3,4}M$", upper_tok):
            result["distance"] = token
        elif upper_tok in {"TURF", "ALL WEATHER TRACK", "AWT"}:
            result["surface"] = token
        elif "COURSE" in upper_tok:
            result["course"] = token
        elif upper_tok in {
            "GOOD", "GOOD TO FIRM", "FIRM", "GOOD TO YIELDING",
            "YIELDING", "YIELDING TO SOFT", "SOFT", "HEAVY", "FAST", "WET FAST", "SLOW"
        }:
            result["going"] = token
        else:
            unassigned.append(token)

    if unassigned:
        result["race_name"] = ", ".join(unassigned)

    return result


def parse_last_update(text_or_iso: Optional[str]) -> Optional[str]:
    """
    Normalizes either a DOM string ('Last Update: 29/11/2026 14:26')
    or an ISO-8601 API timestamp ('2026-11-29T14:26:12+08:00') into 'DD/MM/YYYY HH:MM'.
    """
    if not text_or_iso:
        return None

    # Match DOM pattern: Last Update: 29/11/2026 14:26
    dom_match = re.search(r"(\d{2}/\d{2}/\d{4}\s+\d{2}:\d{2})", text_or_iso)
    if dom_match:
        return dom_match.group(1)

    # Match ISO-8601 API timestamp
    try:
        dt = datetime.fromisoformat(text_or_iso.replace("Z", "+00:00"))
        return dt.strftime("%d/%m/%Y %H:%M")
    except ValueError:
        return text_or_iso.strip()
