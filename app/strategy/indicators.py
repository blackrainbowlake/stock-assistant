"""Technical indicators, rolling correlation matrix, and A-share fee friction calculator."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from app import db


def sma(values: list[float], window: int) -> float | None:
    if len(values) < window or window <= 0:
        return None
    return sum(values[-window:]) / float(window)


def pearson(xs: list[float], ys: list[float]) -> float:
    n = len(xs)
    if n < 5:
        return 0.0
    mx, my = sum(xs) / n, sum(ys) / n
    num = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    dx = math.sqrt(sum((x - mx) ** 2 for x in xs))
    dy = math.sqrt(sum((y - my) ** 2 for y in ys))
    return round(num / (dx * dy), 2) if dx > 0 and dy > 0 else 0.0


def max_drawdown(navs: list[float]) -> float:
    if not navs:
        return 0.0
    peak = navs[0]
    mdd = 0.0
    for v in navs:
        if v > peak:
            peak = v
        if peak > 0:
            dd = (v - peak) / peak
            if dd < mdd:
                mdd = dd
    return round(mdd * 100.0, 2)


def sharpe_ratio(daily_rets: list[float]) -> float:
    if len(daily_rets) < 10:
        return 0.0
    m = sum(daily_rets) / len(daily_rets)
    var = sum((r - m) ** 2 for r in daily_rets) / len(daily_rets)
    sd = math.sqrt(var)
    return round((m / sd) * math.sqrt(242), 2) if sd > 0 else 0.0


def compute_asset_technicals(
    bars: list[dict[str, Any]],
    live_quote: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compute MA5/MA20/MA60, ATR14%, intraday position, and trend flags without lookahead."""
    if not bars and not live_quote:
        return {}
    closes = [float(b["close"]) for b in bars]
    highs = [float(b["high"]) for b in bars]
    lows = [float(b["low"]) for b in bars]
    last_bar_date = bars[-1]["date"] if bars else ""

    # Historical MAs up to previous completed bar (strictly no lookahead for intraday gating)
    prev_closes = closes
    if live_quote and bars and live_quote.get("trade_date") == last_bar_date:
        prev_closes = closes[:-1] if len(closes) > 1 else closes

    prev_close = prev_closes[-1] if prev_closes else (float(live_quote["prev_close"]) if live_quote else 0.0)
    prev_ma20 = sma(prev_closes, 20)
    prev_ma60 = sma(prev_closes, 60)

    # Current/live snapshot merged on top of history for end-of-day/tail checks
    if live_quote and live_quote.get("price", 0) > 0:
        cur_price = float(live_quote["price"])
        cur_high = float(live_quote.get("high") or cur_price)
        cur_low = float(live_quote.get("low") or cur_price)
        ref_prev = float(live_quote.get("prev_close") or prev_close or cur_price)
        pct_chg = float(live_quote.get("pct_chg", (cur_price - ref_prev) / ref_prev * 100.0 if ref_prev > 0 else 0.0))
        amp_pct = float(live_quote.get("amp_pct", (cur_high - cur_low) / ref_prev * 100.0 if ref_prev > 0 else 0.0))
        vwap = float(live_quote.get("vwap_est") or cur_price)
        eff_closes = prev_closes + [cur_price]
    else:
        b = bars[-1]
        cur_price = float(b["close"])
        cur_high = float(b["high"])
        cur_low = float(b["low"])
        ref_prev = float(bars[-2]["close"]) if len(bars) >= 2 else float(b["open"])
        pct_chg = round((cur_price - ref_prev) / ref_prev * 100.0, 2) if ref_prev > 0 else 0.0
        amp_pct = round((cur_high - cur_low) / ref_prev * 100.0, 2) if ref_prev > 0 else 0.0
        vwap = cur_price
        eff_closes = closes

    ma5 = sma(eff_closes, 5)
    ma20 = sma(eff_closes, 20)
    ma60 = sma(eff_closes, 60)

    # 14-day average true range (%)
    trs: list[float] = []
    for i in range(max(1, len(bars) - 14), len(bars)):
        pc = float(bars[i - 1]["close"])
        if pc > 0:
            tr = max(highs[i] - lows[i], abs(highs[i] - pc), abs(lows[i] - pc))
            trs.append(tr / pc * 100.0)
    atr14_pct = round(sum(trs) / len(trs), 2) if trs else round(amp_pct, 2)

    rng = cur_high - cur_low
    intraday_pos = round((cur_price - cur_low) / rng, 3) if rng > 1e-9 else 0.5
    vwap_dev_pct = round((cur_price - vwap) / vwap * 100.0, 3) if vwap > 0 else 0.0

    return {
        "price": round(cur_price, 4),
        "prev_close": round(prev_close, 4),
        "high": round(cur_high, 4),
        "low": round(cur_low, 4),
        "vwap": round(vwap, 4),
        "vwap_dev_pct": vwap_dev_pct,
        "pct_chg": round(pct_chg, 2),
        "amp_pct": round(amp_pct, 2),
        "intraday_pos": intraday_pos,
        "ma5": round(ma5, 4) if ma5 is not None else None,
        "ma20": round(ma20, 4) if ma20 is not None else None,
        "ma60": round(ma60, 4) if ma60 is not None else None,
        "prev_ma20": round(prev_ma20, 4) if prev_ma20 is not None else None,
        "prev_ma60": round(prev_ma60, 4) if prev_ma60 is not None else None,
        "prev_above_ma20": bool(prev_ma20 is not None and prev_close >= prev_ma20),
        "above_ma20": bool(ma20 is not None and cur_price >= ma20),
        "above_ma60": bool(ma60 is not None and cur_price >= ma60 * 0.98),
        "atr14_pct": atr14_pct,
        "lot_cost": round(cur_price * 100.0, 2),
    }


def estimate_round_trip_cost(
    trade_amount: float,
    asset_type: str,
    settings: dict[str, Any],
) -> dict[str, Any]:
    """Calculate exact A-share round-trip transaction cost (%) including min-5 RMB commission & stamp duty."""
    amt = max(100.0, float(trade_amount))
    is_etf = asset_type == "etf"
    if is_etf:
        rate = float(settings.get("etf_commission_rate", 0.0001))
        min_fee = float(settings.get("etf_min_commission", 5.0))
        stamp = 0.0
    else:
        rate = float(settings.get("stock_commission_rate", 0.00015))
        min_fee = float(settings.get("stock_min_commission", 5.0))
        stamp = amt * float(settings.get("stamp_duty_rate", 0.0005))

    buy_fee = max(min_fee, amt * rate)
    sell_fee = max(min_fee, amt * rate) + stamp
    slippage_rmb = amt * 0.0002  # 0.02% conservative spread/slippage
    total_fee = buy_fee + sell_fee + slippage_rmb
    cost_pct = round(total_fee / amt * 100.0, 3)
    return {
        "trade_amount": round(amt, 2),
        "buy_fee": round(buy_fee, 2),
        "sell_fee": round(sell_fee, 2),
        "total_fee": round(total_fee, 2),
        "cost_pct": cost_pct,
        "stamp_exempt": is_etf,
    }


def compute_correlation_matrix(
    assets: list[dict[str, Any]],
    lookback_days: int = 120,
    db_path: Path | str | None = None,
) -> dict[str, Any]:
    """Compute pairwise daily return correlation matrix over the past `lookback_days` trading days."""
    ret_maps: dict[str, dict[str, float]] = {}
    labels: list[str] = []
    syms: list[str] = []
    for a in assets:
        sym = a["symbol"]
        bars = db.get_daily_bars(sym, limit=lookback_days + 2, db_path=db_path)
        if len(bars) < 20:
            continue
        rm = {}
        for i in range(1, len(bars)):
            pc = float(bars[i - 1]["close"])
            if pc > 0:
                rm[bars[i]["date"]] = (float(bars[i]["close"]) - pc) / pc
        ret_maps[sym] = rm
        syms.append(sym)
        labels.append(a["name"])

    matrix: list[list[float]] = []
    for s1 in syms:
        row: list[float] = []
        for s2 in syms:
            if s1 == s2:
                row.append(1.0)
            else:
                cm = sorted(set(ret_maps[s1].keys()) & set(ret_maps[s2].keys()))
                row.append(pearson([ret_maps[s1][d] for d in cm], [ret_maps[s2][d] for d in cm]))
        matrix.append(row)

    return {"symbols": syms, "labels": labels, "lookback_days": lookback_days, "matrix": matrix}
