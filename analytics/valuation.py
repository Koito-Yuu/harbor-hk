from __future__ import annotations

import math
import statistics
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import requests
from bs4 import BeautifulSoup

from config import CORE_MAP
from db import get_conn, now_str, query, query_one, set_meta, get_meta

from .common import latest_quote_date, index_rows

LEGULEGU_BASE = "https://legulegu.com/stockdata/market/"
INDEX_SOURCES = {
    "HSI": ("hsi", "恒生指数"),
    "HSCEI": ("hscei", "恒生国企指数"),
}
_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0 Safari/537.36"}
_token_lock = threading.Lock()
_token_cache: tuple[str, str] | None = None


def _num(text) -> float | None:
    s = str(text or "").replace(",", "").strip()
    if not s or s in {"/", "-", "--", "—"}:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _parse_month(text: str) -> str | None:
    s = str(text or "").strip()
    if "年" in s and "月" in s:
        y, rest = s.split("年", 1)
        m = rest.split("月", 1)[0]
        if y.isdigit() and m.isdigit():
            return f"{int(y):04d}-{int(m):02d}"
    if len(s) >= 7 and s[4] == "-" and s[5:7].isdigit():
        return s[:7]
    return None


def _fetch_table(slug: str) -> list[dict]:
    resp = requests.get(
        LEGULEGU_BASE + slug,
        headers={**_UA, "Referer": "https://legulegu.com/"},
        timeout=25,
    )
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")
    table = soup.find("table")
    if not table:
        return []
    rows = []
    for tr in table.find_all("tr")[1:]:
        cells = [c.get_text(strip=True) for c in tr.find_all(["td", "th"])]
        if len(cells) < 3:
            continue
        date = _parse_month(cells[-3] if len(cells) >= 4 else cells[0])
        pe = _num(cells[-1])
        close = _num(cells[-2])
        if date and pe and 0 < pe < 200:
            rows.append({"date": date, "close": close, "pe": pe})
    # newest first; de-duplicate month keeping first occurrence
    seen = set()
    out = []
    for r in rows:
        if r["date"] in seen:
            continue
        seen.add(r["date"])
        out.append(r)
    return sorted(out, key=lambda x: x["date"])


def _legulegu_token() -> str:
    global _token_cache
    today = datetime.now().date().isoformat()
    with _token_lock:
        if _token_cache and _token_cache[0] == today:
            return _token_cache[1]
        import py_mini_racer
        from akshare.stock_feature.stock_a_pe_and_pb import hash_code

        js = py_mini_racer.MiniRacer()
        js.eval(hash_code)
        token = js.call("hex", today).lower()
        _token_cache = (today, token)
        return token


def _fetch_akshare_pe(code: str, token: str | None = None) -> list[dict]:
    """通过 AKShare 同源的乐咕接口读取指数市盈率；HSI/HSCEI 支持完整历史。"""
    from akshare.stock_feature.stock_a_pe_and_pb import get_cookie_csrf

    token = token or _legulegu_token()
    resp = requests.get(
        "https://legulegu.com/api/stockdata/index-basic-pe",
        params={"token": token, "indexCode": code},
        timeout=25,
        **get_cookie_csrf(url="https://legulegu.com/stockdata/sz50-ttm-lyr"),
    )
    resp.raise_for_status()
    data = (resp.json() or {}).get("data") or []
    out = {}
    for item in data:
        date = str(item.get("date") or "")[:7]
        pe = item.get("addLyrPe") or item.get("lyrPe") or item.get("ttmPe")
        try:
            pe = float(pe)
        except (TypeError, ValueError):
            continue
        if date and 0 < pe < 200:
            out[date] = round(pe, 4)
    return [{"date": d, "pe": out[d]} for d in sorted(out)]


def _fetch_monthly_closes(code: str) -> dict[str, float]:
    try:
        import akshare as ak
        import pandas as pd

        df = ak.stock_hk_index_daily_sina(symbol=code)
        if df is None or df.empty:
            return {}
        df["date"] = pd.to_datetime(df["date"], errors="coerce")
        df["close"] = pd.to_numeric(df["close"], errors="coerce")
        df = df.dropna(subset=["date", "close"]).sort_values("date")
        grouped = df.groupby(df["date"].dt.strftime("%Y-%m"))["close"].last()
        return {str(k): float(v) for k, v in grouped.items() if v and v > 0}
    except Exception:
        rows = query(
            "SELECT date, close FROM indices WHERE code=? AND close>0 ORDER BY date",
            (code,),
        )
        return {str(r["date"])[:7]: r["close"] for r in rows}


def ensure_index_valuation(force: bool = False) -> None:
    last = get_meta("index_valuation_last") or {}
    if not force and isinstance(last, dict):
        try:
            fresh = (datetime.now() - datetime.strptime(last.get("finished_at", ""), "%Y-%m-%d %H:%M:%S")).total_seconds() < 6 * 3600
            if fresh and query_one("SELECT COUNT(*) n FROM index_valuation WHERE code='HSI'")["n"] > 20:
                return
        except (TypeError, ValueError):
            pass
    changed = False
    try:
        token = _legulegu_token()
    except Exception:
        token = None
    with ThreadPoolExecutor(max_workers=4) as pool:
        pe_futures = {
            code: (pool.submit(_fetch_akshare_pe, code, token) if token else pool.submit(_fetch_table, slug))
            for code, (slug, _) in INDEX_SOURCES.items()
        }
        close_futures = {code: pool.submit(_fetch_monthly_closes, code) for code in INDEX_SOURCES}
        for code, (slug, _) in INDEX_SOURCES.items():
            rows = []
            try:
                rows = pe_futures[code].result()
            except Exception:
                rows = []
            if len(rows) < 10:
                try:
                    rows = _fetch_table(slug)
                except Exception:
                    rows = []
            if len(rows) < 10:
                continue
            try:
                closes = close_futures[code].result()
            except Exception:
                closes = {}
            for r in rows:
                r["close"] = closes.get(r["date"])
            conn = get_conn()
            conn.execute("DELETE FROM index_valuation WHERE code=?", (code,))
            conn.executemany(
                "INSERT OR REPLACE INTO index_valuation(code,date,close,pe) VALUES(?,?,?,?)",
                [(code, r["date"], r.get("close"), r["pe"]) for r in rows],
            )
            conn.commit()
            changed = True
    if changed:
        set_meta("index_valuation_last", {
            "finished_at": now_str(),
            "source": "akshare · legulegu index-basic-pe + sina daily",
            "rows": {
                code: query_one("SELECT COUNT(*) n FROM index_valuation WHERE code=?", (code,))["n"]
                for code in INDEX_SOURCES
            },
        })


def index_pe_points(code: str) -> list[dict]:
    rows = query(
        "SELECT date, close, pe FROM index_valuation WHERE code=? AND pe IS NOT NULL AND pe>0 ORDER BY date",
        (code,),
    )
    return rows


def erp_points(code: str = "HSI") -> list[dict]:
    return _erp_series(index_pe_points(code))


def _pct_rank(values: list[float], v: float | None) -> float | None:
    vals = [x for x in values if x is not None and math.isfinite(x)]
    if not vals or v is None:
        return None
    return sum(1 for x in vals if x <= v) / len(vals) * 100


def _quantile(values: list[float], q: float) -> float | None:
    vals = sorted(x for x in values if x is not None and math.isfinite(x))
    if not vals:
        return None
    pos = (len(vals) - 1) * q
    lo = int(pos)
    hi = min(lo + 1, len(vals) - 1)
    return vals[lo] + (vals[hi] - vals[lo]) * (pos - lo)


def _slice_months(points: list[dict], months: int | None) -> list[dict]:
    return points[-months:] if months else points


def _us10_monthly() -> dict[str, float]:
    rows = query("SELECT date, value FROM macro_series WHERE series='US10Y' AND value IS NOT NULL ORDER BY date")
    out = {}
    for r in rows:
        out[str(r["date"])[:7]] = r["value"]
    return out


def _erp_series(points: list[dict]) -> list[dict]:
    us10 = _us10_monthly()
    if not us10:
        return []
    months = sorted(us10)
    out = []
    prev = None
    for p in points:
        ym = p["date"][:7]
        # latest US10Y on or before this month
        candidates = [m for m in months if m <= ym]
        if not candidates:
            continue
        rate = us10[candidates[-1]]
        ey = 100 / p["pe"] if p["pe"] else None
        if ey is None:
            continue
        item = {"date": ym, "ey": ey, "us10": rate, "erp": ey - rate}
        if prev is not None and prev["us10"] == rate and abs(prev["ey"] - ey) < 1e-9:
            continue
        out.append(item)
        prev = item
    return out


def _price_stats(code: str) -> dict:
    rows = index_rows(code, 320)
    if not rows:
        return {"code": code, "has_data": False}
    closes = [r["close"] for r in rows if r["close"]]
    if not closes:
        return {"code": code, "has_data": False}
    last = closes[-1]

    def ret(n: int):
        return (last / closes[-n - 1] - 1) * 100 if len(closes) > n else None

    prev_year = [r for r in rows if r["date"] < f"{datetime.now().year}-01-01"]
    ytd = (last / prev_year[-1]["close"] - 1) * 100 if prev_year and prev_year[-1]["close"] else None
    highs = [r["high"] for r in rows if r["high"]]
    lows = [r["low"] for r in rows if r["low"]]
    high52 = max(highs[-260:]) if highs else None
    low52 = min(lows[-260:]) if lows else None
    pos = ((last - low52) / (high52 - low52) * 100) if high52 and low52 and high52 > low52 else None
    vols = []
    for n in (20, 60):
        if len(closes) > n:
            rets = [math.log(closes[i] / closes[i - 1]) for i in range(len(closes) - n, len(closes))]
            vols.append(statistics.stdev(rets) * math.sqrt(252) * 100)
        else:
            vols.append(None)
    return {
        "code": code,
        "has_data": True,
        "last": last,
        "last_date": rows[-1]["date"],
        "chg_pct": (last / closes[-2] - 1) * 100 if len(closes) > 1 else None,
        "ret_1m": ret(21), "ret_3m": ret(63), "ret_6m": ret(126), "ret_1y": ret(252),
        "ytd": ytd,
        "high52": high52, "low52": low52,
        "pos52": max(0, min(100, pos)) if pos is not None else None,
        "drawdown": ((last / high52 - 1) * 100) if high52 else None,
        "vol20": vols[0], "vol60": vols[1],
    }


def _market_cross_section() -> dict:
    qdate = latest_quote_date()
    rows = query(
        "SELECT pe,pb,dividend_yield,market_cap FROM quotes "
        "WHERE quote_date=? AND price>0 AND market_cap>=3e8 "
        "AND code IN (SELECT code FROM universe)",
        (qdate,),
    )
    pe_rows = [r for r in rows if r["pe"] and 0 < r["pe"] <= 100]
    pb_rows = [r for r in rows if r["pb"] and 0 < r["pb"] <= 20]
    div_rows = [r for r in rows if r["dividend_yield"] and 0 < r["dividend_yield"] <= 20]
    pe_vals = sorted(r["pe"] for r in pe_rows)
    pb_vals = sorted(r["pb"] for r in pb_rows)
    div_vals = sorted(r["dividend_yield"] for r in div_rows)
    mcap = sum(r["market_cap"] or 0 for r in pe_rows)
    earnings = sum((r["market_cap"] or 0) / r["pe"] for r in pe_rows if r["pe"])
    agg_pe = (mcap / earnings) if earnings > 0 else None
    pb_mcap = sum(r["market_cap"] or 0 for r in pb_rows)
    book = sum((r["market_cap"] or 0) / r["pb"] for r in pb_rows if r["pb"])
    agg_pb = (pb_mcap / book) if book > 0 else None
    div_cap = sum((r["market_cap"] or 0) * r["dividend_yield"] for r in div_rows)
    div_mcap = sum(r["market_cap"] or 0 for r in div_rows)
    agg_div = (div_cap / div_mcap) if div_mcap else None
    buckets = [(0, 5), (5, 8), (8, 10), (10, 12), (12, 15), (15, 20), (20, 30), (30, 50), (50, 999)]
    hist = []
    for lo, hi in buckets:
        hist.append({
            "label": f"{lo}-{hi}" if hi < 999 else f"{lo}+",
            "count": sum(1 for v in pe_vals if lo <= v < hi),
        })
    return {
        "as_of": qdate,
        "count": len(pe_rows),
        "pe_median": statistics.median(pe_vals) if pe_vals else None,
        "pe_agg": agg_pe,
        "pe_p20": _quantile(pe_vals, .2),
        "pe_p80": _quantile(pe_vals, .8),
        "pb_median": statistics.median(pb_vals) if pb_vals else None,
        "pb_agg": agg_pb,
        "pb_p20": _quantile(pb_vals, .2),
        "pb_p80": _quantile(pb_vals, .8),
        "div_median": statistics.median(div_vals) if div_vals else None,
        "div_agg": agg_div,
        "earnings_yield": (100 / agg_pe) if agg_pe else None,
        "histogram": hist,
    }


def _sector_valuation() -> list[dict]:
    codes = tuple(x["code"] for x in CORE_MAP.values())
    quotes = {r["code"]: r for r in query(
        "SELECT code,pe,pb,dividend_yield,market_cap FROM quotes WHERE code IN ({})".format(",".join("?" * len(codes))),
        codes,
    )} if codes else {}
    groups: dict[str, list[dict]] = {}
    for code, meta in CORE_MAP.items():
        q = quotes.get(code)
        if not q:
            continue
        groups.setdefault(meta["sector"], []).append(q)
    out = []
    for sector, rows in groups.items():
        pe = [r["pe"] for r in rows if r["pe"] and 0 < r["pe"] <= 100]
        pb = [r["pb"] for r in rows if r["pb"] and 0 < r["pb"] <= 20]
        if not pe:
            continue
        out.append({
            "sector": sector,
            "count": len(rows),
            "pe": statistics.median(pe),
            "pb": statistics.median(pb) if pb else None,
        })
    out.sort(key=lambda x: x["pe"])
    return out


def _index_block(code: str, name: str, points: list[dict], price: dict) -> dict:
    pe_vals = [p["pe"] for p in points]
    latest = points[-1] if points else None
    erp = _erp_series(points)
    eps_points = []
    for p in points:
        if p["pe"] and p["close"]:
            eps_points.append({"date": p["date"], "eps": p["close"] / p["pe"]})
    eps_latest = eps_points[-1]["eps"] if eps_points else None
    eps_yoy = None
    if len(eps_points) >= 13:
        prev = eps_points[-13]["eps"]
        if prev:
            eps_yoy = (eps_latest / prev - 1) * 100
    erp_latest = erp[-1] if erp else None
    erp_vals = [e["erp"] for e in erp]
    windows = {}
    for label, months in (("3y", 36), ("5y", 60), ("10y", 120)):
        subset = [p["pe"] for p in _slice_months(points, months)]
        if subset:
            windows[label] = _pct_rank(subset, latest["pe"] if latest else None)
    return {
        "code": code,
        "name": name,
        "has_pe": bool(points),
        "pe": latest["pe"] if latest else None,
        "date": latest["date"] if latest else None,
        "pe_pct_3y": windows.get("3y"),
        "pe_pct_5y": windows.get("5y"),
        "pe_pct_10y": windows.get("10y"),
        "pe_pct_all": _pct_rank(pe_vals, latest["pe"] if latest else None),
        "pe_band": {
            "p20": _quantile(pe_vals[-120:], .2),
            "p50": _quantile(pe_vals[-120:], .5),
            "p80": _quantile(pe_vals[-120:], .8),
        },
        "points": points,
        "erp_points": erp,
        "erp": erp_latest["erp"] if erp_latest else None,
        "erp_us10": erp_latest["us10"] if erp_latest else None,
        "erp_pct_3y": _pct_rank([e["erp"] for e in erp[-36:]], erp_latest["erp"] if erp_latest else None),
        "erp_pct_10y": _pct_rank([e["erp"] for e in erp[-120:]], erp_latest["erp"] if erp_latest else None),
        "erp_months": len(erp),
        "earnings_yield": (100 / latest["pe"]) if latest and latest["pe"] else None,
        "eps": eps_latest,
        "eps_yoy": eps_yoy,
        "months": len(points),
        "price": price,
    }


def _perf_series() -> dict:
    out = {}
    for code in ("HSI", "HSCEI", "HSTECH"):
        rows = index_rows(code, 520)
        rows = [r for r in rows if r["close"]]
        base = rows[0]["close"] if rows else None
        if not base:
            continue
        out[code] = [{"date": r["date"], "value": r["close"] / base * 100} for r in rows]
    return out


def _tech_median_pe() -> float | None:
    tech = [c for c, m in CORE_MAP.items() if m["sector"] in ("互联网平台", "硬科技/半导体")]
    if not tech:
        return None
    rows = query(
        "SELECT pe FROM quotes WHERE code IN ({}) AND pe>0 AND pe<=100".format(",".join("?" * len(tech))),
        tuple(tech),
    )
    vals = sorted(r["pe"] for r in rows)
    return statistics.median(vals) if vals else None


def _notes(blocks: dict, market: dict) -> list[dict]:
    out = []
    hsi = blocks.get("HSI") or {}
    if hsi.get("pe"):
        out.append({
            "tone": "neu" if (hsi.get("pe_pct_10y") or 0) < 70 else "warn",
            "title": "恒指估值位置",
            "text": f"PE {hsi['pe']:.2f} 倍，近10年 {hsi.get('pe_pct_10y') or 0:.0f}% 分位；"
                    f"盈利收益率 {hsi.get('earnings_yield') or 0:.2f}%。",
        })
    if hsi.get("erp") is not None:
        out.append({
            "tone": "pos" if hsi["erp"] >= 4 else "neu" if hsi["erp"] >= 2 else "warn",
            "title": "风险溢价",
            "text": f"恒指盈利收益率相对美债10Y（{hsi.get('erp_us10') or 0:.2f}%）的溢价为 "
                    f"{hsi['erp']:+.2f}pp，处于近3年 {hsi.get('erp_pct_3y') or 0:.0f}% 分位。",
        })
    if hsi.get("eps_yoy") is not None:
        tone = "pos" if hsi["eps_yoy"] > 5 else "neg" if hsi["eps_yoy"] < -5 else "neu"
        out.append({
            "tone": tone,
            "title": "指数盈利",
            "text": f"恒指点位/PE 隐含的 EPS(TTM) 同比 {hsi['eps_yoy']:+.1f}%，"
                    f"{'盈利上修' if hsi['eps_yoy'] > 0 else '盈利下修'}对估值形成{'支撑' if hsi['eps_yoy'] > 0 else '压力'}。",
        })
    if market.get("pe_median"):
        out.append({
            "tone": "neu",
            "title": "全市场估值",
            "text": f"全市场 PE 中位数 {market['pe_median']:.1f} 倍（20/80 分位 {market.get('pe_p20') or 0:.1f}/"
                    f"{market.get('pe_p80') or 0:.1f}），PB 中位数 {market.get('pb_median') or 0:.2f} 倍。",
        })
    return out[:4]


def valuation_dashboard() -> dict:
    ensure_index_valuation()
    hsi_points = index_pe_points("HSI")
    hscei_points = index_pe_points("HSCEI")
    blocks = {
        "HSI": _index_block("HSI", "恒生指数", hsi_points, _price_stats("HSI")),
        "HSCEI": _index_block("HSCEI", "恒生国企指数", hscei_points, _price_stats("HSCEI")),
    }
    tech_price = _price_stats("HSTECH")
    tech = {
        "code": "HSTECH",
        "name": "恒生科技指数",
        "has_pe": False,
        "price": tech_price,
        "tech_pe": _tech_median_pe(),
    }
    market = _market_cross_section()
    return {
        "as_of": market.get("as_of"),
        "source": "akshare · legulegu index-basic-pe + sina daily",
        "indices": [blocks["HSI"], blocks["HSCEI"], tech],
        "perf": _perf_series(),
        "market": market,
        "sectors": _sector_valuation(),
        "notes": _notes(blocks, market),
        "updated_at": (get_meta("index_valuation_last") or {}).get("finished_at"),
    }
