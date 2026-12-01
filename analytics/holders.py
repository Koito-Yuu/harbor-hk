from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta

from config import CORE, CORE_MAP
from db import now_str, query, table_count

PRESETS = {
    "all": {"label": "全部披露"},
    "net_buy": {"label": "近12月净增持", "net": "buy"},
    "founder_buy": {"label": "创始人增持", "net": "buy", "focus": "founder"},
    "foreign_buy": {"label": "外资增持", "net": "buy", "focus": "foreign"},
    "concentrated": {"label": "高集中度", "top5_min": 50},
    "institution": {"label": "机构重仓", "inst_min": 30},
    "recent_sell": {"label": "近12月净减持", "net": "sell"},
}

SORT_DESC = {
    "net": True, "top5": True, "foreign": True, "founder": True,
    "mcap": True, "last": True, "holders": True,
}

TAG_TONES = {
    "净增持": "green", "创始人增持": "gold", "外资增持": "blue",
    "中资增持": "blue", "净减持": "red", "高集中度": "gold",
    "外资重仓": "blue", "机构重仓": "green", "近期减持": "red",
    "披露稳定": "blue",
}


def _unique_holders(holders: list[dict]) -> list[dict]:
    """与个股页一致的持股块去重口径。"""
    out: list[dict] = []
    seen: list[float] = []
    for h in sorted(holders, key=lambda x: x.get("pct") or 0, reverse=True):
        sh = h.get("shares") or 0
        if sh > 0 and any(s and abs(sh - s) <= s * 0.015 for s in seen):
            continue
        out.append(h)
        if sh > 0:
            seen.append(sh)
    return out


def _dedupe_notices(notices: list[dict]) -> list[dict]:
    """同一持股块常以家族信托/控股公司多个名义重复申报，按日期+股数+持股比例去重。"""
    out: list[dict] = []
    seen: set = set()
    for n in notices:
        key = (n.get("date"), n.get("change_shares"), n.get("after_pct"))
        if key in seen:
            continue
        seen.add(key)
        out.append(n)
    return out


def _signed(notice: dict) -> float:
    ch = notice.get("change_shares") or 0
    if notice.get("direction") == "增持":
        return ch
    if notice.get("direction") == "减持":
        return -ch
    return 0.0


def _quote_map() -> dict:
    return {r["code"]: r for r in query("SELECT code,name,price,change_pct,market_cap FROM quotes")}


def build_rows() -> tuple[list[dict], dict]:
    quotes = _quote_map()
    holders_by: dict[str, list] = {}
    for h in query("SELECT * FROM shareholders"):
        holders_by.setdefault(h["code"], []).append(h)
    notices_by: dict[str, list] = {}
    for n in query("SELECT * FROM shareholder_notices ORDER BY date DESC"):
        notices_by.setdefault(n["code"], []).append(n)
    metas = query("SELECT * FROM shareholder_meta WHERE error IS NULL ORDER BY fetched_at DESC")
    cutoff = (date.today() - timedelta(days=365)).isoformat()

    rows = []
    for meta in metas:
        code = meta["code"]
        raw_holders = holders_by.get(code, [])
        uniq = _unique_holders(raw_holders)
        if not uniq:
            continue
        notices = _dedupe_notices(notices_by.get(code, []))
        recent = [n for n in notices if n.get("date") and n["date"] >= cutoff and n.get("change_shares")]
        net_shares = sum(_signed(n) for n in recent)
        by_type: dict[str, float] = {"外资": 0.0, "中资": 0.0, "创始人": 0.0}
        for n in recent:
            s = _signed(n)
            t = n.get("holder_type") or ""
            if t in {"外资机构", "外资战略", "主权基金"}:
                by_type["外资"] += s
            elif t == "中资机构":
                by_type["中资"] += s
            elif t == "创始人/管理层":
                by_type["创始人"] += s

        q = quotes.get(code, {})
        price = q.get("price")
        mcap = q.get("market_cap")
        shares_out = (mcap / price) if price and mcap else None
        net_value = (net_shares * price) if price and net_shares else 0.0
        net_pct = (net_shares / shares_out * 100) if shares_out and net_shares else None

        foreign_pct = sum((h.get("pct") or 0) for h in uniq if h["holder_type"] in {"外资机构", "外资战略", "主权基金"})
        china_pct = sum((h.get("pct") or 0) for h in uniq if h["holder_type"] == "中资机构")
        founder_pct = sum((h.get("pct") or 0) for h in uniq if h["holder_type"] == "创始人/管理层")
        top5_pct = sum((h.get("pct") or 0) for h in uniq[:5])
        last = notices[0] if notices else None
        last_dir = last.get("direction") if last else "—"
        last_date = last.get("date") if last else None

        tags = []
        if net_value >= 1e8:
            tags.append("净增持")
        if by_type["创始人"] > 0:
            tags.append("创始人增持")
        if by_type["外资"] > 0:
            tags.append("外资增持")
        if by_type["中资"] > 0:
            tags.append("中资增持")
        if net_value <= -1e8:
            tags.append("净减持")
        if top5_pct >= 50:
            tags.append("高集中度")
        if foreign_pct >= 15:
            tags.append("外资重仓")
        if foreign_pct + china_pct >= 30:
            tags.append("机构重仓")
        if last_dir == "减持" and net_value < 0:
            tags.append("近期减持")
        if not tags:
            tags.append("披露稳定")

        core = CORE_MAP.get(code, {})
        rows.append({
            "code": code,
            "name": q.get("name") or meta.get("corp_name") or core.get("name") or code,
            "sector": core.get("sector") or "其他",
            "price": price,
            "change_pct": q.get("change_pct"),
            "market_cap": mcap,
            "top5_pct": round(min(100.0, top5_pct), 2),
            "foreign_pct": round(min(100.0, foreign_pct), 2),
            "china_pct": round(min(100.0, china_pct), 2),
            "founder_pct": round(min(100.0, founder_pct), 2),
            "holder_count": len(raw_holders),
            "unique_count": len(uniq),
            "foreign_count": sum(1 for h in uniq if h["holder_type"] in {"外资机构", "外资战略", "主权基金"}),
            "net_shares": net_shares,
            "net_value": net_value,
            "net_pct": net_pct,
            "founder_net": by_type["创始人"],
            "foreign_net": by_type["外资"],
            "china_net": by_type["中资"],
            "buy_count": sum(1 for n in recent if n.get("direction") == "增持"),
            "sell_count": sum(1 for n in recent if n.get("direction") == "减持"),
            "last_date": last_date,
            "last_direction": last_dir,
            "last_holder": last.get("name") if last else None,
            "top_holder": uniq[0].get("name") if uniq else None,
            "top_holder_pct": round(uniq[0].get("pct") or 0, 2) if uniq else 0,
            "tags": tags[:4],
        })

    covered = {m["code"] for m in metas}
    core_codes = [c["code"] for c in CORE]
    core_loaded = sum(1 for c in core_codes if c in covered)
    summary = {
        "total_loaded": table_count("shareholder_meta"),
        "core_total": len(core_codes),
        "core_loaded": core_loaded,
        "net_buy": sum(1 for r in rows if r["net_value"] > 0),
        "founder_buy": sum(1 for r in rows if r["founder_net"] > 0),
        "concentrated": sum(1 for r in rows if r["top5_pct"] >= 50),
        "institution": sum(1 for r in rows if r["foreign_pct"] + r["china_pct"] >= 30),
        "last_fetch": metas[0]["fetched_at"] if metas else None,
    }
    return rows, summary


def _sort_value(row: dict, key: str):
    return {
        "net": row["net_value"],
        "top5": row["top5_pct"],
        "foreign": row["foreign_pct"],
        "founder": row["founder_pct"],
        "mcap": row["market_cap"] or 0,
        "last": row["last_date"] or "",
        "holders": row["unique_count"],
    }.get(key, row["net_value"])


def screen_holders(params: dict) -> dict:
    preset_name = params.get("preset") or "all"
    preset = PRESETS.get(preset_name, PRESETS["all"])
    merged = dict(preset)
    for k, v in params.items():
        if v not in (None, "", "all"):
            merged[k] = v

    rows, summary = build_rows()
    mcap_min = float(merged.get("mcap_min") or 0) * 1e8
    top5_min = float(merged["top5_min"]) if merged.get("top5_min") not in (None, "") else None
    inst_min = float(merged["inst_min"]) if merged.get("inst_min") not in (None, "") else None
    net = merged.get("net")
    focus = merged.get("focus")
    sector = merged.get("sector")
    q = (merged.get("q") or "").strip().lower()

    filtered = []
    for r in rows:
        if (r["market_cap"] or 0) < mcap_min:
            continue
        if top5_min is not None and r["top5_pct"] < top5_min:
            continue
        if inst_min is not None and r["foreign_pct"] + r["china_pct"] < inst_min:
            continue
        if net == "buy" and r["net_value"] <= 0:
            continue
        if net == "sell" and r["net_value"] >= 0:
            continue
        if focus == "founder" and r["founder_net"] <= 0:
            continue
        if focus == "foreign" and r["foreign_net"] <= 0:
            continue
        if sector and r["sector"] != sector:
            continue
        if q and q not in r["name"].lower() and q not in r["code"].lower():
            continue
        filtered.append(r)

    sort = merged.get("sort") or "net"
    filtered.sort(key=lambda x: _sort_value(x, sort), reverse=SORT_DESC.get(sort, True))
    limit = int(merged.get("limit") or 100)
    return {
        "rows": filtered[:limit],
        "count": len(filtered),
        "summary": summary,
        "preset": preset_name,
        "presets": [{"key": k, "label": v["label"]} for k, v in PRESETS.items()],
        "sectors": sorted({r["sector"] for r in rows if r.get("sector")}),
        "tag_tones": TAG_TONES,
        "filters": {k: v for k, v in merged.items() if k in {
            "mcap_min", "top5_min", "inst_min", "net", "focus", "sector", "sort", "q",
        }},
    }


# ---------------- 后台补齐核心池股东数据 ----------------
_STATE = {
    "running": False, "total": 0, "done": 0, "ok": 0, "failed": 0,
    "current": "", "message": "待启动", "started_at": None, "finished_at": None,
}
_LOCK = threading.Lock()


def refresh_state() -> dict:
    with _LOCK:
        return dict(_STATE)


def _fresh_codes(days: int = 7) -> set:
    cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    rows = query("SELECT code FROM shareholder_meta WHERE error IS NULL AND fetched_at >= ?", (cutoff,))
    return {r["code"] for r in rows}


def pending_codes() -> list[str]:
    loaded = _fresh_codes(7)
    return [c["code"] for c in CORE if c["code"] not in loaded]


def start_refresh(codes: list[str] | None = None) -> bool:
    targets = codes if codes else pending_codes()
    targets = [str(c).zfill(5) for c in targets]
    with _LOCK:
        if _STATE["running"]:
            return False
        if not targets:
            _STATE.update({"message": "核心池已是最新", "finished_at": now_str()})
            return False
        _STATE.update({
            "running": True, "total": len(targets), "done": 0, "ok": 0, "failed": 0,
            "current": "", "message": f"准备同步 {len(targets)} 只", "started_at": now_str(),
            "finished_at": None,
        })

    def worker():
        from ingest.shareholders import get_shareholders
        ok = failed = 0
        try:
            with ThreadPoolExecutor(max_workers=5) as ex:
                futs = {ex.submit(get_shareholders, c): c for c in targets}
                for fut in as_completed(futs):
                    code = futs[fut]
                    try:
                        fut.result()
                        ok += 1
                    except Exception:
                        failed += 1
                    with _LOCK:
                        _STATE.update({
                            "done": ok + failed, "ok": ok, "failed": failed, "current": code,
                            "message": f"已同步 {ok + failed}/{len(targets)}",
                        })
        finally:
            with _LOCK:
                _STATE.update({
                    "running": False, "current": "", "finished_at": now_str(),
                    "message": f"完成 · 成功 {ok} / 失败 {failed}",
                })

    threading.Thread(target=worker, daemon=True).start()
    return True
