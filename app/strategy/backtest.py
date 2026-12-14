"""3-Year / 1-Year / 6-Month Rolling Strategy Backtester (100% aligned with live strategy rules).

Strict no-lookahead guarantees:
- Regime switch uses strictly yesterday's close vs yesterday's 20-day MA + N-day confirmation.
- Tail-buy uses strictly day-T close / MA60 / intraday_pos; exits on day T+1 with conservative worst-case tie-breaking.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from app.config import BENCHMARK_SYMBOL
from app import db, market_radar_bridge
from app.strategy.indicators import max_drawdown, sharpe_ratio


def run_backtest(
    horizon: str = "3y",
    settings: dict[str, Any] | None = None,
    db_path: Path | str | None = None,
) -> dict[str, Any]:
    """Run deterministic historical simulation directly from local SQLite daily_bars."""
    cfg = settings or db.get_settings(db_path=db_path)
    watchlist = db.get_watchlist(enabled_only=True, db_path=db_path)
    csi = db.get_daily_bars(BENCHMARK_SYMBOL, db_path=db_path)
    if len(csi) < 80:
        return {"ok": False, "error": "本地历史日线数据不足，请先点击「同步3年历史行情」。"}

    last_dt = date.fromisoformat(csi[-1]["date"])
    if horizon == "6m":
        start_cutoff = (last_dt - timedelta(days=185)).isoformat()
    elif horizon == "1y":
        start_cutoff = (last_dt - timedelta(days=366)).isoformat()
    else:
        horizon = "3y"
        start_cutoff = (last_dt - timedelta(days=1098)).isoformat()

    # Load all enabled tradable asset bars
    bars_map: dict[str, list[dict[str, Any]]] = {BENCHMARK_SYMBOL: csi}
    ret_map: dict[str, dict[str, float]] = {}
    tradable = [a for a in watchlist if a["module"] in ("defense", "cross_asset", "offense")]
    for a in tradable:
        bs = db.get_daily_bars(a["symbol"], db_path=db_path)
        if len(bs) >= 65:
            bars_map[a["symbol"]] = bs

    for sym, bs in bars_map.items():
        ret_map[sym] = {
            bs[i]["date"]: (float(bs[i]["close"]) - float(bs[i - 1]["close"])) / float(bs[i - 1]["close"])
            for i in range(1, len(bs))
            if float(bs[i - 1]["close"]) > 0
        }

    # Normalize defensive & offensive base weights to (1 - cash_reserve_pct)
    cash_pct = max(0.10, min(0.60, float(cfg.get("cash_reserve_pct", 30.0)) / 100.0))
    base_cap = 1.0 - cash_pct

    def _norm_weights(col: str) -> dict[str, float]:
        raw = {a["symbol"]: max(0.0, float(a.get(col, 0.0))) for a in tradable if a["symbol"] in bars_map}
        s = sum(raw.values())
        return {k: (v / s * base_cap) for k, v in raw.items() if v > 0} if s > 0 else {}

    w_def = _norm_weights("target_weight_def")
    w_off = _norm_weights("target_weight_off")
    if not w_def:
        return {"ok": False, "error": "当前启用标的的目标权重总和为 0，无法运行回测。"}

    # Precompute tail-buy sleeve (MA60 stable/cross-asset tax-free ETFs)
    tail_syms = [a["symbol"] for a in tradable if a.get("tail_buy_enabled") and a["symbol"] in bars_map]
    breadth_map = market_radar_bridge.get_historical_breadth_map(cfg.get("market_radar_db_override", ""))
    require_ma60 = bool(cfg.get("tail_require_ma60", True))
    d_lo = float(cfg.get("tail_drop_min_pct", -3.5))
    d_hi = float(cfg.get("tail_drop_max_pct", -1.2))
    tp_r = float(cfg.get("tail_tp_pct", 1.2)) / 100.0
    sl_r = float(cfg.get("tail_sl_pct", -1.8)) / 100.0
    tail_alloc = min(cash_pct, float(cfg.get("tail_buy_alloc_pct", 20.0)) / 100.0)
    etf_fee = float(cfg.get("etf_commission_rate", 0.0001)) * 2 + 0.0002

    idx_maps = {s: {b["date"]: k for k, b in enumerate(bars_map[s])} for s in tail_syms}
    tail_pnl_by_exit: dict[str, float] = defaultdict(float)
    tail_trades: list[dict[str, Any]] = []

    for i in range(60, len(csi) - 1):
        d = csi[i]["date"]
        if d < start_cutoff:
            continue
        d_next = csi[i + 1]["date"]
        br = breadth_map.get(d)
        if br is not None and br < 15.0:
            continue
        cands = []
        for sym in tail_syms:
            im = idx_maps[sym]
            if d not in im or d_next not in im:
                continue
            k = im[d]
            if k < 60:
                continue
            bs = bars_map[sym]
            b = bs[k]
            pc = float(bs[k - 1]["close"])
            if pc <= 0:
                continue
            r_t = (float(b["close"]) - pc) / pc * 100.0
            rng = float(b["high"]) - float(b["low"])
            pos = (float(b["close"]) - float(b["low"])) / rng if rng > 1e-9 else 0.5
            if require_ma60:
                ma60 = sum(float(x["close"]) for x in bs[k - 59 : k + 1]) / 60.0
                if float(b["close"]) < ma60 * 0.98:
                    continue
            if d_lo <= r_t <= d_hi and pos >= 0.20:
                cands.append((r_t, sym, b, bs[im[d_next]]))
        if not cands:
            continue
        cands.sort(key=lambda x: x[0])
        _, sym, b, nxt = cands[0]
        entry = float(b["close"])
        tp_p, sl_p = entry * (1.0 + tp_r), entry * (1.0 + sl_r)
        no, nh, nl, nc = float(nxt["open"]), float(nxt["high"]), float(nxt["low"]), float(nxt["close"])
        if no >= tp_p:
            ex = no
        elif no <= sl_p:
            ex = no
        elif nh >= tp_p and nl <= sl_p:
            ex = sl_p  # Conservative tie-break
        elif nh >= tp_p:
            ex = tp_p
        elif nl <= sl_p:
            ex = sl_p
        else:
            ex = nc
        net = (ex - entry) / entry - etf_fee
        tail_pnl_by_exit[d_next] += net * tail_alloc
        tail_trades.append({"date": d, "exit_date": d_next, "symbol": sym, "net_pct": round(net * 100.0, 3)})

    # Simulate equity curves over horizon
    confirm_days = max(1, int(cfg.get("regime_confirm_days", 3)))
    csi_idx = {b["date"]: i for i, b in enumerate(csi)}
    dates = [b["date"] for b in csi if b["date"] >= start_cutoff]
    cash_daily = 0.015 / 242.0

    regime_state = "defensive"
    st_ab = st_bl = 0
    switches = 0
    nav_combo = nav_base = nav_csi = 1.0
    curve_combo = [1.0]
    curve_base = [1.0]
    curve_csi = [1.0]
    rets_combo: list[float] = []
    rets_base: list[float] = []
    rets_csi: list[float] = []
    by_year: dict[str, dict[str, list[float]]] = defaultdict(lambda: {"combo": [], "base": [], "csi": []})

    for d in dates[1:]:
        i = csi_idx[d]
        pc = float(csi[i - 1]["close"])
        ma20 = sum(float(x["close"]) for x in csi[max(0, i - 20) : i]) / min(20, i)
        if pc >= ma20:
            st_ab += 1
            st_bl = 0
        else:
            st_bl += 1
            st_ab = 0
        cost = 0.0
        if regime_state == "defensive" and st_ab >= confirm_days:
            regime_state = "offensive"
            switches += 1
            cost = 0.0003
        elif regime_state == "offensive" and st_bl >= confirm_days:
            regime_state = "defensive"
            switches += 1
            cost = 0.0003

        w = w_off if regime_state == "offensive" else w_def
        r_base = cash_pct * cash_daily + sum(wt * ret_map[s].get(d, 0.0) for s, wt in w.items()) - cost
        r_combo = r_base + tail_pnl_by_exit.get(d, 0.0)
        r_csi = ret_map[BENCHMARK_SYMBOL].get(d, 0.0)

        nav_base *= 1.0 + r_base
        nav_combo *= 1.0 + r_combo
        nav_csi *= 1.0 + r_csi

        curve_base.append(round(nav_base, 4))
        curve_combo.append(round(nav_combo, 4))
        curve_csi.append(round(nav_csi, 4))
        rets_base.append(r_base)
        rets_combo.append(r_combo)
        rets_csi.append(r_csi)

        yr = d[:4]
        by_year[yr]["combo"].append(r_combo)
        by_year[yr]["base"].append(r_base)
        by_year[yr]["csi"].append(r_csi)

    def _summarize(nav: float, navs: list[float], drets: list[float]) -> dict[str, Any]:
        days = max(1, len(drets))
        tot = (nav - 1.0) * 100.0
        ann = (nav ** (242.0 / days) - 1.0) * 100.0 if nav > 0 else -100.0
        return {
            "total_return_pct": round(tot, 2),
            "annualized_pct": round(ann, 2),
            "max_drawdown_pct": max_drawdown(navs),
            "sharpe": sharpe_ratio(drets),
        }

    wins = [t["net_pct"] for t in tail_trades if t["net_pct"] > 0]
    losses = [t["net_pct"] for t in tail_trades if t["net_pct"] <= 0]
    pf = round(sum(wins) / abs(sum(losses)), 2) if losses and sum(losses) != 0 else (99.0 if wins else 0.0)

    yearly_breakdown = []
    for yr in sorted(by_year.keys()):
        def _comp(rs: list[float]) -> float:
            n = 1.0
            for r in rs:
                n *= 1.0 + r
            return round((n - 1.0) * 100.0, 2)
        yearly_breakdown.append(
            {
                "year": yr,
                "days": len(by_year[yr]["combo"]),
                "combo_pct": _comp(by_year[yr]["combo"]),
                "base_pct": _comp(by_year[yr]["base"]),
                "csi300_pct": _comp(by_year[yr]["csi"]),
            }
        )

    return {
        "ok": True,
        "horizon": horizon,
        "start_date": dates[0],
        "end_date": dates[-1],
        "trading_days": len(dates) - 1,
        "switches": switches,
        "summary": {
            "combo": _summarize(nav_combo, curve_combo, rets_combo),
            "base_only": _summarize(nav_base, curve_base, rets_base),
            "csi300": _summarize(nav_csi, curve_csi, rets_csi),
        },
        "tail_stats": {
            "trade_count": len(tail_trades),
            "win_rate_pct": round(len(wins) / len(tail_trades) * 100.0, 1) if tail_trades else 0.0,
            "avg_net_pct": round(sum(t["net_pct"] for t in tail_trades) / len(tail_trades), 3) if tail_trades else 0.0,
            "profit_factor": pf,
            "recent_trades": tail_trades[-15:][::-1],
        },
        "yearly": yearly_breakdown,
        "curves": {
            "dates": dates,
            "combo": curve_combo,
            "base_only": curve_base,
            "csi300": curve_csi,
        },
    }
