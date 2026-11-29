GRAPHQL_ENDPOINT = "https://info.cld.hkjc.com/graphql/base/"
BASE_WEB_URL = "https://bet.hkjc.com/en/racing"

LOCAL_VENUES = {"ST", "HV"}

# Parimutuel pools (pmPools)
PARIMUTUEL_POOL_MAP = {
    "wp": ["WIN", "PLA"],
    "wpq": ["WIN", "PLA", "QIN", "QPL"],
    "tri": ["TRI"],
    "tce": ["TCE"],
    "fct": ["FCT"],
    "ff": ["F-F"],
    "dt": ["D-T"],
    "tbl": ["T-T"],
    "dbl": ["DBL"],
    "qtt": ["QTT"],
    "6up": ["6UP"],
    "turnover": ["WIN", "PLA", "QIN", "QPL", "TRI", "TCE", "FCT", "F-F", "DBL", "D-T", "T-T", "QTT", "6UP"],
}

# Fixed-odds challenge pools (foPools)
FIXED_ODDS_POOL_MAP = {
    "jkc": ["JKC"],
    "tnc": ["TNC"],
}

POOL_TYPE_MAP = {**PARIMUTUEL_POOL_MAP, **FIXED_ODDS_POOL_MAP}

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Content-Type": "application/json",
    "Origin": "https://bet.hkjc.com",
    "Referer": "https://bet.hkjc.com/en/racing/wp/",
    "Sec-Fetch-Dest": "empty",
    "Sec-Fetch-Mode": "cors",
    "Sec-Fetch-Site": "same-site",
}
