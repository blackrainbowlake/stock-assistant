"""Unified real-time signal engine:
1. Low-vol tax-free ETF Trend-Gated Positive-T (MA20 uptrend + VWAP dip + rebound)
2. High-vol base holding extreme VWAP deviation alert (discretionary only)
3. Tail-Buy (14:30~14:55): 3-year verified MA60 stable/cross-asset ETF sharp dip (-1.2%~-3.5%)
4. Next-day Tail-Buy Exit Monitor (TP +1.2% / SL -1.8% / 14:40 time exit)
5. Commission friction firewall (rejects signals where expected edge < 2.5x actual round-trip cost)
"""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
from typing import Any

from app import db
from app.strategy.indicators import compute_asset_technicals, estimate_round_trip_cost


def _lot_shares(budget_rmb: float, price: float) -> int:
    if price <= 0 or budget_rmb <= 0:
        return 0
    return int(budget_rmb // (price * 100.0)) * 100


def _board_allowed(asset: dict[str, Any], settings: dict[str, Any]) -> bool:
    board = asset.get("board", "main")
    if board == "chinext" and not settings.get("allow_chinext", False):
        return False
    if board in ("star", "bj"):
        return False
    return True


def evaluate_all_signals(
    watchlist: list[dict[str, Any]],
    quotes: dict[str, dict[str, Any]],
    intraday_curves: dict[str, dict[str, Any]],
    positions: dict[str, dict[str, Any]],
    regime: dict[str, Any],
    breadth_pct: float | None,
    settings: dict[str, Any],
    now_dt: datetime | None = None,
    db_path: Path | str | None = None,
) -> dict[str, Any]:
    """Evaluate current intraday T, tail-buy, next-day tail exit, and pre-market stance."""
    now = now_dt or datetime.now()
    today = now.strftime("%Y-%m-%d")
    hhmm = now.strftime("%H:%M")

    total_cap = max(1000.0, float(settings.get("total_capital", 35000.0)))
    avail_cash = max(0.0, float(settings.get("available_cash", total_cap * 0.30)))
    tail_budget = min(avail_cash, total_cap * float(settings.get("tail_buy_alloc_pct", 20.0)) / 100.0)
    max_lot_cost = float(settings.get("max_lot_cost", 6000.0))
    min_ratio = float(settings.get("min_edge_cost_ratio", 2.5))

    require_ma60 = bool(settings.get("tail_require_ma60", True))
    drop_lo = float(settings.get("tail_drop_min_pct", -3.5))
    drop_hi = float(settings.get("tail_drop_max_pct", -1.2))
    tail_tp_pct = float(settings.get("tail_tp_pct", 1.2))
    tail_sl_pct = float(settings.get("tail_sl_pct", -1.8))
    allow_tech_tail = bool(settings.get("allow_tech_tail_when_ma60", False))

    lights = regime.get("lights") or {}
    macro_ok_for_tech = lights.get("environment") != "red" and lights.get("structure") != "red"

    signals: list[dict[str, Any]] = []
    asset_board: list[dict[str, Any]] = []
    tail_candidates: list[dict[str, Any]] = []

    for asset in watchlist:
        sym = asset["symbol"]
        if asset.get("module") == "benchmark" or not asset.get("enabled"):
            continue
        if not _board_allowed(asset, settings):
            continue

        bars = db.get_daily_bars(sym, limit=80, db_path=db_path)
        quote = quotes.get(sym)
        curve = intraday_curves.get(sym) or {}
        pts = curve.get("points") or []

        # Enrich quote with exact 1-min VWAP when available
        eff_quote = dict(quote) if quote else None
        if eff_quote and pts:
            eff_quote["vwap_est"] = pts[-1]["vwap"]
        tech = compute_asset_technicals(bars, eff_quote)
        if not tech:
            continue

        pos = positions.get(sym) or {}
        total_sh = int(pos.get("total_shares", 0))
        avail_sh = int(pos.get("available_shares", 0))
        today_t_done = bool(pos.get("today_t_done") and pos.get("today_t_date") == today)
        is_t0 = bool(asset.get("is_t0"))

        price = tech["price"]
        vwap = tech["vwap"]
        vwap_dev = tech["vwap_dev_pct"]
        lot_ok = (max_lot_cost <= 0) or (tech["lot_cost"] <= max_lot_cost) or (asset["asset_type"] == "etf")

        # Determine today's permitted T guidance for Morning Brief & UI table
        if asset.get("intraday_t_enabled"):
            if tech["prev_above_ma20"]:
                if is_t0 or avail_sh >= 100:
                    t_stance = f"允许日内正T（跌破VWAP -{asset['t_thresh_pct']:.2f}% 低吸）"
                else:
                    t_stance = "站稳MA20（无昨日底仓，待建仓后可正T）"
            else:
                t_stance = "弱于MA20 · 暂停正T防接飞刀"
        else:
            t_stance = f"仅极端偏离预警（±{asset['t_thresh_pct']:.1f}%）"

        asset_board.append(
            {
                **asset,
                **tech,
                "lot_ok": lot_ok,
                "total_shares": total_sh,
                "available_shares": avail_sh,
                "today_t_done": today_t_done,
                "t_stance": t_stance,
                "target_weight_pct": regime.get("asset_targets", {}).get(sym, 0.0),
            }
        )

        # ------------------------------------------------------------------
        # 1. Next-Day Tail-Buy Exit Monitor (Highest Priority!)
        # ------------------------------------------------------------------
        tail_entry = pos.get("tail_entry_price")
        tail_date = pos.get("tail_entry_date") or ""
        if tail_entry and tail_date and tail_date < today and avail_sh >= 100 and quote:
            tp_p = float(pos.get("tail_tp_price") or tail_entry * (1.0 + tail_tp_pct / 100.0))
            sl_p = float(pos.get("tail_sl_price") or tail_entry * (1.0 + tail_sl_pct / 100.0))
            pnl_pct = round((price - tail_entry) / tail_entry * 100.0, 2)
            if price >= tp_p:
                signals.append(
                    {
                        "created_at": now.strftime("%Y-%m-%d %H:%M:%S"),
                        "trade_date": today,
                        "symbol": sym,
                        "name": asset["name"],
                        "signal_type": "tail_exit_tp",
                        "direction": "sell",
                        "title": f"【尾盘仓止盈】{asset['name']} 触达止盈目标 ({pnl_pct:+.2f}%)",
                        "trigger_price": price,
                        "target_price": round(tp_p, 4),
                        "stop_price": round(sl_p, 4),
                        "suggested_shares": avail_sh,
                        "expected_edge_pct": pnl_pct,
                        "est_cost_pct": 0.04 if asset["asset_type"] == "etf" else 0.10,
                        "cost_pass": True,
                        "confidence": "high",
                        "reasons": {"entry": tail_entry, "entry_date": tail_date, "pnl_pct": pnl_pct},
                    }
                )
            elif price <= sl_p:
                signals.append(
                    {
                        "created_at": now.strftime("%Y-%m-%d %H:%M:%S"),
                        "trade_date": today,
                        "symbol": sym,
                        "name": asset["name"],
                        "signal_type": "tail_exit_sl",
                        "direction": "sell",
                        "title": f"【尾盘仓止损】{asset['name']} 触及止损线 ({pnl_pct:+.2f}%)",
                        "trigger_price": price,
                        "target_price": round(tp_p, 4),
                        "stop_price": round(sl_p, 4),
                        "suggested_shares": avail_sh,
                        "expected_edge_pct": pnl_pct,
                        "est_cost_pct": 0.04 if asset["asset_type"] == "etf" else 0.10,
                        "cost_pass": True,
                        "confidence": "high",
                        "reasons": {"entry": tail_entry, "entry_date": tail_date, "pnl_pct": pnl_pct},
                    }
                )
            elif hhmm >= "14:38":
                signals.append(
                    {
                        "created_at": now.strftime("%Y-%m-%d %H:%M:%S"),
                        "trade_date": today,
                        "symbol": sym,
                        "name": asset["name"],
                        "signal_type": "tail_exit_eod",
                        "direction": "sell",
                        "title": f"【尾盘仓时间平仓】{asset['name']} 次日尾盘退出 ({pnl_pct:+.2f}%)",
                        "trigger_price": price,
                        "target_price": round(tp_p, 4),
                        "stop_price": round(sl_p, 4),
                        "suggested_shares": avail_sh,
                        "expected_edge_pct": pnl_pct,
                        "est_cost_pct": 0.04 if asset["asset_type"] == "etf" else 0.10,
                        "cost_pass": True,
                        "confidence": "medium",
                        "reasons": {"entry": tail_entry, "entry_date": tail_date, "pnl_pct": pnl_pct},
                    }
                )

        # ------------------------------------------------------------------
        # 2. Low-Vol Tax-Free ETF Trend-Gated Positive-T (MA20> + VWAP dip)
        # ------------------------------------------------------------------
        thresh = float(asset.get("t_thresh_pct", 0.6))
        if (
            asset.get("intraday_t_enabled")
            and tech["prev_above_ma20"]
            and not today_t_done
            and (is_t0 or avail_sh >= 100)
            and quote
            and vwap > 0
            and vwap_dev <= -thresh
        ):
            # Rebound confirmation: price recovered at least 0.08% off intraday low OR last 1m bar ticking up
            off_low_pct = ((price - tech["low"]) / tech["low"] * 100.0) if tech["low"] > 0 else 0.0
            tick_up = len(pts) >= 2 and pts[-1]["price"] > pts[-2]["price"]
            if off_low_pct >= 0.08 or tick_up:
                t_shares = _lot_shares(min(avail_cash, avail_sh * price if avail_sh >= 100 else tail_budget), price)
                if avail_sh >= 100 and not is_t0:
                    t_shares = min(t_shares, avail_sh)
                if t_shares <= 0 and (is_t0 or avail_sh >= 100):
                    t_shares = 100
                trade_amt = max(t_shares * price, 1000.0)
                cost = estimate_round_trip_cost(trade_amt, asset["asset_type"], settings)
                expected_edge = round(abs(vwap_dev) + 0.10, 3)
                cost_pass = expected_edge >= cost["cost_pct"] * min_ratio
                signals.append(
                    {
                        "created_at": now.strftime("%Y-%m-%d %H:%M:%S"),
                        "trade_date": today,
                        "symbol": sym,
                        "name": asset["name"],
                        "signal_type": "intraday_pos_t",
                        "direction": "buy_then_sell",
                        "title": f"【顺势正T低吸】{asset['name']} 跌破均价 {vwap_dev:.2f}% 企稳",
                        "trigger_price": price,
                        "target_price": round(vwap * 1.001, 4),
                        "stop_price": round(price * (1.0 - max(0.007, thresh / 100.0 * 1.3)), 4),
                        "suggested_shares": t_shares,
                        "expected_edge_pct": expected_edge,
                        "est_cost_pct": cost["cost_pct"],
                        "cost_pass": cost_pass,
                        "confidence": "high" if cost_pass else "low",
                        "reasons": {
                            "vwap": vwap,
                            "vwap_dev_pct": vwap_dev,
                            "prev_ma20": tech["prev_ma20"],
                            "cost_detail": cost,
                            "firewall_note": "通过佣金防火墙" if cost_pass else f"预期毛利({expected_edge:.2f}%) < {min_ratio}x成本({cost['cost_pct']:.2f}%)，仅观察不推送",
                        },
                    }
                )

        # ------------------------------------------------------------------
        # 3. High-Beta Base Holding Extreme VWAP Deviation Alert
        # ------------------------------------------------------------------
        elif (
            not asset.get("intraday_t_enabled")
            and total_sh >= 100
            and not today_t_done
            and quote
            and abs(vwap_dev) >= thresh
        ):
            direction = "sell_trim" if vwap_dev > 0 else "buy_dip"
            if direction == "sell_trim" and avail_sh < 100:
                pass
            else:
                t_shares = max(100, (avail_sh // 200) * 100) if direction == "sell_trim" else _lot_shares(avail_cash * 0.4, price)
                cost = estimate_round_trip_cost(max(t_shares * price, 1000.0), asset["asset_type"], settings)
                expected_edge = round(abs(vwap_dev) * 0.6, 3)
                cost_pass = expected_edge >= cost["cost_pct"] * min_ratio
                tag = "急拉偏离减档参考" if direction == "sell_trim" else "急跌偏离低吸参考"
                signals.append(
                    {
                        "created_at": now.strftime("%Y-%m-%d %H:%M:%S"),
                        "trade_date": today,
                        "symbol": sym,
                        "name": asset["name"],
                        "signal_type": "extreme_vwap_alert",
                        "direction": direction,
                        "title": f"【极端偏离·{tag}】{asset['name']} 偏离均价 {vwap_dev:+.2f}%",
                        "trigger_price": price,
                        "target_price": round(vwap, 4),
                        "stop_price": None,
                        "suggested_shares": t_shares,
                        "expected_edge_pct": expected_edge,
                        "est_cost_pct": cost["cost_pct"],
                        "cost_pass": cost_pass,
                        "confidence": "medium" if cost_pass else "low",
                        "reasons": {"vwap": vwap, "vwap_dev_pct": vwap_dev, "note": "高波标的仅作人工波段参考，不强迫日内回补"},
                    }
                )

        # ------------------------------------------------------------------
        # 4. Tail-Buy Candidate Screening (3-Year Proven Stable/Cross-Asset ETFs)
        # ------------------------------------------------------------------
        is_primary_tail = bool(asset.get("tail_buy_enabled"))
        is_optional_tech_tail = (
            allow_tech_tail and macro_ok_for_tech and asset.get("module") == "offense" and asset.get("asset_type") == "etf"
        )
        if (is_primary_tail or is_optional_tech_tail) and lot_ok and quote:
            ma60_ok = (not require_ma60) or tech["above_ma60"]
            breadth_ok = breadth_pct is None or breadth_pct >= 15.0
            d_lo = -6.0 if is_optional_tech_tail and not is_primary_tail else drop_lo
            d_hi = -2.5 if is_optional_tech_tail and not is_primary_tail else drop_hi
            if ma60_ok and breadth_ok and (d_lo <= tech["pct_chg"] <= d_hi) and tech["intraday_pos"] >= 0.20:
                tp_use = 1.8 if (is_optional_tech_tail and not is_primary_tail) else tail_tp_pct
                sl_use = -2.5 if (is_optional_tech_tail and not is_primary_tail) else tail_sl_pct
                sh_buy = _lot_shares(tail_budget, price)
                cost = estimate_round_trip_cost(max(sh_buy * price, tail_budget, 1000.0), asset["asset_type"], settings)
                cost_pass = tp_use >= cost["cost_pct"] * min_ratio
                tail_candidates.append(
                    {
                        "symbol": sym,
                        "name": asset["name"],
                        "module": asset["module"],
                        "pct_chg": tech["pct_chg"],
                        "price": price,
                        "intraday_pos": tech["intraday_pos"],
                        "ma60": tech["ma60"],
                        "tp_price": round(price * (1.0 + tp_use / 100.0), 4),
                        "sl_price": round(price * (1.0 + sl_use / 100.0), 4),
                        "tp_pct": tp_use,
                        "sl_pct": sl_use,
                        "suggested_shares": sh_buy,
                        "cost": cost,
                        "cost_pass": cost_pass,
                        "is_primary_pool": is_primary_tail,
                    }
                )

    # Sort tail candidates: most oversold first, prefer primary 3Y-proven pool; emit top 1 signal
    tail_candidates.sort(key=lambda x: (0 if x["is_primary_pool"] else 1, x["pct_chg"]))
    if tail_candidates:
        best = tail_candidates[0]
        signals.append(
            {
                "created_at": now.strftime("%Y-%m-%d %H:%M:%S"),
                "trade_date": today,
                "symbol": best["symbol"],
                "name": best["name"],
                "signal_type": "tail_buy",
                "direction": "buy",
                "title": f"【尾盘低吸】{best['name']} 站MA60急跌 {best['pct_chg']:.2f}%（次日止盈+{best['tp_pct']:.1f}%）",
                "trigger_price": best["price"],
                "target_price": best["tp_price"],
                "stop_price": best["sl_price"],
                "suggested_shares": best["suggested_shares"],
                "expected_edge_pct": best["tp_pct"],
                "est_cost_pct": best["cost"]["cost_pct"],
                "cost_pass": best["cost_pass"],
                "confidence": "high" if best["cost_pass"] and best["is_primary_pool"] else "medium",
                "reasons": {
                    "pct_chg": best["pct_chg"],
                    "intraday_pos": best["intraday_pos"],
                    "ma60": best["ma60"],
                    "breadth_pct": breadth_pct,
                    "cost_detail": best["cost"],
                    "note": "3年全周期每年正收益策略（站MA60稳健/跨资产免税ETF急跌低吸），每日仅择最超跌1只",
                },
            }
        )

    return {
        "evaluated_at": now.strftime("%Y-%m-%d %H:%M:%S"),
        "trade_date": today,
        "signals": signals,
        "tail_candidates": tail_candidates,
        "asset_board": asset_board,
    }
