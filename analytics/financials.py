from __future__ import annotations

import bisect
import json
import math
import statistics
import threading
import time
from datetime import datetime

from db import execute, now_str, query, query_one

CACHE_DAYS = 7
_MAX_QUARTERS = 24
_state: dict[str, dict] = {}
_lock = threading.Lock()

INCOME_ITEMS = {
    "profit": ["股东应占溢利", "本公司拥有人应占溢利", "归属于母公司股东的净利润",
               "除税后溢利", "净利润", "持续经营业务税后利润"],
    "eps": ["每股基本盈利", "每股摊薄盈利"],
    "revenue": ["营业额", "营运收入", "经营收入总额", "营业收入"],
}
BALANCE_ITEMS = {
    "equity": ["股东权益", "股东权益合计", "归属于母公司股东权益", "总权益", "净资产", "权益总额"],
}


def _item_map(df, names: list[str]):
    for name in names:
        sub = df[df["STD_ITEM_NAME"] == name]
        if not sub.empty:
            out = {}
            for _, r in sub.iterrows():
                d = r["REPORT_DATE"]
                if d not in out:
                    out[d] = r["AMOUNT"]
            return out
    return {}


def _fiscal_starts(inc) -> dict[str, str]:
    if "START_DATE" not in inc.columns:
        return {}
    sub = inc[inc["STD_ITEM_NAME"].isin(INCOME_ITEMS["profit"])]
    out = {}
    for _, r in sub.iterrows():
        out.setdefault(r["REPORT_DATE"], r["START_DATE"])
    return out


def _single_quarters(values: dict[str, float], starts: dict[str, str]) -> dict[str, float]:
    out = {}
    prev = None
    for d in sorted(values):
        v = values[d]
        start = starts.get(d)
        if prev and start and prev[1] == start and v is not None and prev[0] is not None:
            out[d] = v - prev[0]
        else:
            out[d] = v
        prev = (v, start)
    return out


def _ttm(values: dict[str, float], dates: list[str], i: int) -> float | None:
    if i < 3:
        return None
    window = [values.get(d) for d in dates[i - 3:i + 1]]
    if any(v is None for v in window):
        return None
    return sum(window)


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


def _market_context() -> dict:
    rows = query(
        "SELECT pe,pb,market_cap FROM quotes WHERE price>0 AND market_cap>=3e8 "
        "AND code IN (SELECT code FROM universe)"
    )
    pe_vals = sorted(r["pe"] for r in rows if r["pe"] and 0 < r["pe"] <= 100)
    pb_vals = sorted(r["pb"] for r in rows if r["pb"] and 0 < r["pb"] <= 20)
    roe_vals = sorted(r["roe"] for r in query("SELECT roe FROM fundamentals")
                      if r["roe"] is not None and 0 < r["roe"] <= 100)
    return {
        "pe_median": statistics.median(pe_vals) if pe_vals else None,
        "pb_median": statistics.median(pb_vals) if pb_vals else None,
        "roe_median": statistics.median(roe_vals) if roe_vals else None,
        "pe_vals": pe_vals,
        "pb_vals": pb_vals,
        "roe_vals": roe_vals,
    }


def _fetch_statements(code: str):
    import akshare as ak
    import pandas as pd

    frames = {}
    for key, symbol in (("income", "利润表"), ("balance", "资产负债表")):
        df = ak.stock_financial_hk_report_em(stock=code, symbol=symbol, indicator="报告期")
        if df is None or df.empty:
            return None
        for col in ("REPORT_DATE", "START_DATE"):
            if col in df.columns:
                df[col] = pd.to_datetime(df[col]).dt.strftime("%Y-%m-%d")
        frames[key] = df
    return frames


def _build(code: str) -> dict:
    frames = _fetch_statements(code)
    if not frames:
        raise RuntimeError("未获取到定期报告数据")
    inc, bal = frames["income"], frames["balance"]
    profit = _item_map(inc, INCOME_ITEMS["profit"])
    eps = _item_map(inc, INCOME_ITEMS["eps"])
    revenue = _item_map(inc, INCOME_ITEMS["revenue"])
    equity = _item_map(bal, BALANCE_ITEMS["equity"])
    starts = _fiscal_starts(inc)
    if not profit or not equity:
        raise RuntimeError("定期报告缺少利润或净资产科目")

    dates = sorted(d for d in profit if profit[d] is not None)
    single_profit = _single_quarters(profit, starts)
    single_eps = _single_quarters(eps, starts) if eps else {}
    single_rev = _single_quarters(revenue, starts) if revenue else {}

    quote = query_one("SELECT price, market_cap, pe, pb FROM quotes WHERE code=?", (code,))
    shares = None
    if quote and quote.get("price") and quote.get("market_cap"):
        shares = quote["market_cap"] / quote["price"]

    krows = query("SELECT date, close FROM klines WHERE code=? ORDER BY date", (code,))
    kdates = [r["date"] for r in krows]
    kcloses = [r["close"] for r in krows]

    def price_at(d: str) -> float | None:
        i = bisect.bisect_right(kdates, d)
        return kcloses[i - 1] if i else None

    rows = []
    for i, d in enumerate(dates):
        ttm_profit = _ttm(single_profit, dates, i)
        ttm_eps = _ttm(single_eps, dates, i) if single_eps else None
        ttm_rev = _ttm(single_rev, dates, i) if single_rev else None
        eq = equity.get(d)
        if ttm_profit is None or eq is None or eq <= 0:
            continue
        eps_ttm = ttm_eps if ttm_eps is not None else (ttm_profit / shares if shares else None)
        bvps = eq / shares if shares else None
        price = price_at(d)
        pe = price / eps_ttm if price and eps_ttm and eps_ttm > 0 else None
        pb = price / bvps if price and bvps and bvps > 0 else None
        roe = ttm_profit / eq * 100
        try:
            year_ago = f"{int(d[:4]) - 1}{d[4:]}"
        except ValueError:
            year_ago = ""
        prev = next((r for r in reversed(rows) if year_ago and r["date"] <= year_ago), None)
        eps_yoy = (eps_ttm / prev["eps"] - 1) * 100 if prev and prev.get("eps") and eps_ttm is not None else None
        rev_yoy = (ttm_rev / prev["revenue"] - 1) * 100 if prev and prev.get("revenue") and ttm_rev is not None else None
        rows.append({
            "date": d,
            "pe": pe,
            "pb": pb,
            "roe": roe,
            "eps": eps_ttm,
            "bvps": bvps,
            "revenue": ttm_rev,
            "profit": ttm_profit,
            "eps_yoy": eps_yoy,
            "revenue_yoy": rev_yoy,
            "price": price,
        })

    rows = rows[-_MAX_QUARTERS:]
    if not rows:
        raise RuntimeError("财务历史区间不足")
    latest = rows[-1]

    def stat(key: str, window: int | None = None) -> dict:
        src = rows[-window:] if window else rows
        vals = [r[key] for r in src if r.get(key) is not None]
        val = next((r[key] for r in reversed(src) if r.get(key) is not None), None)
        return {
            "value": val,
            "median": statistics.median(vals) if vals else None,
            "p20": _quantile(vals, .2),
            "p80": _quantile(vals, .8),
            "pct": _pct_rank(vals, val),
            "count": len(vals),
        }

    pe_stat = stat("pe")
    pb_stat = stat("pb")
    roe_stat = stat("roe", 20)
    market = _market_context()
    return {
        "code": code,
        "updated_at": now_str(),
        "rows": rows,
        "latest": {
            "date": latest["date"],
            "pe": latest["pe"],
            "pb": latest["pb"],
            "roe": latest["roe"],
            "eps": latest["eps"],
            "bvps": latest["bvps"],
            "revenue": latest["revenue"],
            "profit": latest["profit"],
            "eps_yoy": latest["eps_yoy"],
            "revenue_yoy": latest["revenue_yoy"],
        },
        "stats": {"pe": pe_stat, "pb": pb_stat, "roe": roe_stat},
        "market": {
            "pe_median": market["pe_median"],
            "pb_median": market["pb_median"],
            "roe_median": market["roe_median"],
            "pe_pct": _pct_rank(market["pe_vals"], quote.get("pe") if quote else None),
            "pb_pct": _pct_rank(market["pb_vals"], quote.get("pb") if quote else None),
            "roe_pct": _pct_rank(market["roe_vals"], latest["roe"]),
        },
        "window": {
            "pe_pb": f"{len([r for r in rows if r['pe'] is not None])} 个季度",
            "roe": f"{len(rows[-20:])} 个季度",
        },
    }


def _cache_row(code: str) -> dict | None:
    row = query_one("SELECT payload, updated_at FROM financial_snapshots WHERE code=?", (code,))
    if not row:
        return None
    try:
        payload = json.loads(row["payload"])
    except (TypeError, ValueError):
        return None
    payload["updated_at"] = row["updated_at"]
    return payload


def _is_fresh(updated_at: str | None) -> bool:
    if not updated_at:
        return False
    try:
        return (datetime.now() - datetime.strptime(updated_at, "%Y-%m-%d %H:%M:%S")).total_seconds() < CACHE_DAYS * 86400
    except ValueError:
        return False


def _run(code: str) -> None:
    try:
        payload = _build(code)
        execute(
            "INSERT INTO financial_snapshots(code,payload,updated_at) VALUES(?,?,?) "
            "ON CONFLICT(code) DO UPDATE SET payload=excluded.payload, updated_at=excluded.updated_at",
            (code, json.dumps(payload, ensure_ascii=False), payload["updated_at"]),
        )
        with _lock:
            _state[code] = {"status": "ready"}
    except Exception as exc:
        with _lock:
            _state[code] = {"status": "error", "message": str(exc) or "财务数据获取失败", "until": time.time() + 60}


def _start(code: str) -> None:
    with _lock:
        cur = _state.get(code)
        if isinstance(cur, dict) and cur.get("status") in {"loading", "ready"}:
            return
        if isinstance(cur, dict) and cur.get("status") == "error" and (cur.get("until") or 0) > time.time():
            return
        _state[code] = {"status": "loading", "started_at": time.time()}
    threading.Thread(target=_run, args=(code,), daemon=True).start()


def stock_financials(code: str) -> dict:
    cached = _cache_row(code)
    if cached and _is_fresh(cached.get("updated_at")):
        return {**cached, "status": "ready", "cached": True}
    if cached:
        _start(code)
        return {**cached, "status": "refreshing", "cached": True}
    _start(code)
    state = _state.get(code) or {}
    if state.get("status") == "loading" and time.time() - (state.get("started_at") or time.time()) > 40:
        with _lock:
            _state[code] = {"status": "error", "message": "数据源响应超时，请稍后重试", "until": time.time() + 120}
        return {"code": code, "status": "error", "message": "数据源响应超时，请稍后重试"}
    if state.get("status") == "error":
        return {"code": code, "status": "error", "message": state.get("message") or "财务数据获取失败"}
    return {"code": code, "status": "loading"}
