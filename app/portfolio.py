"""Lightweight manual portfolio & T+0 ledger with T+1 available-share tracking and cost dilution."""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
from typing import Any

from app import db
from app.strategy.indicators import estimate_round_trip_cost


def get_positions_map(today: str | None = None, db_path: Path | str | None = None) -> dict[str, dict[str, Any]]:
    """Return all positions, automatically rolling over T+1 available shares on a new trading date."""
    cur_d = today or date.today().isoformat()
    with db.get_conn(db_path) as conn:
        rows = [dict(r) for r in conn.execute("SELECT * FROM positions").fetchall()]
        out: dict[str, dict[str, Any]] = {}
        for r in rows:
            upd_d = (r.get("updated_at") or "")[:10]
            if upd_d and upd_d < cur_d:
                # New trading day: all shares from prior days become T+1 available; reset daily T lock
                if r["available_shares"] != r["total_shares"] or r["today_t_done"] != 0:
                    conn.execute(
                        "UPDATE positions SET available_shares = total_shares, today_t_done = 0, today_t_date = '' WHERE symbol = ?",
                        (r["symbol"],),
                    )
                    r["available_shares"] = r["total_shares"]
                    r["today_t_done"] = 0
                    r["today_t_date"] = ""
            out[r["symbol"]] = r
        return out


def set_position_manual(
    symbol: str,
    total_shares: int,
    avg_cost: float,
    available_shares: int | None = None,
    t_profit_cum: float | None = None,
    db_path: Path | str | None = None,
) -> dict[str, Any]:
    """Manually create or overwrite a base position in the ledger."""
    sym = symbol.strip().lower()
    tot = max(0, int(total_shares))
    avail = tot if available_shares is None else max(0, min(tot, int(available_shares)))
    cost = max(0.0, float(avg_cost))
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with db.get_conn(db_path) as conn:
        if tot == 0:
            conn.execute("DELETE FROM positions WHERE symbol = ?", (sym,))
            return {"symbol": sym, "total_shares": 0, "available_shares": 0, "avg_cost": 0.0}
        existing = conn.execute("SELECT t_profit_cum FROM positions WHERE symbol = ?", (sym,)).fetchone()
        cum_t = float(t_profit_cum) if t_profit_cum is not None else (float(existing["t_profit_cum"]) if existing else 0.0)
        conn.execute(
            """
            INSERT INTO positions(symbol, total_shares, available_shares, avg_cost, t_profit_cum, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(symbol) DO UPDATE SET
                total_shares=excluded.total_shares,
                available_shares=excluded.available_shares,
                avg_cost=excluded.avg_cost,
                t_profit_cum=excluded.t_profit_cum,
                updated_at=excluded.updated_at
            """,
            (sym, tot, avail, cost, cum_t, now),
        )
    return get_positions_map(db_path=db_path).get(sym, {})


def record_trade(
    action: str,
    symbol: str,
    shares: int,
    price: float,
    sell_price: float | None = None,
    trade_date: str | None = None,
    note: str = "",
    signal_id: int | None = None,
    db_path: Path | str | None = None,
) -> dict[str, Any]:
    """Record a buy / sell / pos_t / rev_t / tail_buy / tail_sell and update positions & cash."""
    sym = symbol.strip().lower()
    sh = int(shares)
    p = float(price)
    if sh <= 0 or p <= 0:
        raise ValueError("股数与价格必须大于 0")

    td = trade_date or date.today().isoformat()
    now_time = datetime.now().strftime("%H:%M:%S")
    now = f"{td} {now_time}"
    settings = db.get_settings(db_path=db_path)
    wl_map = {x["symbol"]: x for x in db.get_watchlist(db_path=db_path)}
    asset = wl_map.get(sym, {"asset_type": "etf" if sym.startswith(("sh51", "sh58", "sz15")) else "stock", "is_t0": 0})
    is_t0 = bool(asset.get("is_t0"))
    is_etf = asset.get("asset_type") == "etf"

    positions = get_positions_map(today=td, db_path=db_path)
    pos = positions.get(
        sym,
        {
            "symbol": sym,
            "total_shares": 0,
            "available_shares": 0,
            "avg_cost": 0.0,
            "t_profit_cum": 0.0,
            "today_t_done": 0,
            "today_t_date": "",
            "tail_entry_price": None,
            "tail_entry_date": None,
            "tail_tp_price": None,
            "tail_sl_price": None,
        },
    )

    rate = float(settings["etf_commission_rate" if is_etf else "stock_commission_rate"])
    min_fee = float(settings["etf_min_commission" if is_etf else "stock_min_commission"])
    stamp_rate = 0.0 if is_etf else float(settings["stamp_duty_rate"])

    avail_cash = float(settings.get("available_cash", 0.0))
    fee = 0.0
    realized_pnl = 0.0
    tot_sh = int(pos["total_shares"])
    avail_sh = int(pos["available_shares"])
    avg_cost = float(pos["avg_cost"])
    t_cum = float(pos["t_profit_cum"])
    t_done = int(pos["today_t_done"])
    t_date = pos["today_t_date"]
    tail_entry = pos.get("tail_entry_price")
    tail_date = pos.get("tail_entry_date")
    tail_tp = pos.get("tail_tp_price")
    tail_sl = pos.get("tail_sl_price")

    if action in ("buy", "tail_buy"):
        amt = sh * p
        fee = max(min_fee, amt * rate)
        new_tot = tot_sh + sh
        avg_cost = ((tot_sh * avg_cost) + amt + fee) / new_tot
        tot_sh = new_tot
        if is_t0:
            avail_sh += sh
        avail_cash = max(0.0, avail_cash - amt - fee)
        if action == "tail_buy":
            tail_entry = p
            tail_date = td
            tail_tp = round(p * (1.0 + float(settings.get("tail_tp_pct", 1.2)) / 100.0), 4)
            tail_sl = round(p * (1.0 + float(settings.get("tail_sl_pct", -1.8)) / 100.0), 4)

    elif action in ("sell", "tail_sell"):
        if avail_sh < sh:
            raise ValueError(f"T+1 校验拦截：{sym} 今日可卖仅 {avail_sh} 股，无法卖出 {sh} 股")
        amt = sh * p
        fee = max(min_fee, amt * rate) + amt * stamp_rate
        realized_pnl = (p - avg_cost) * sh - fee
        tot_sh -= sh
        avail_sh -= sh
        avail_cash += amt - fee
        if action == "tail_sell" or tot_sh == 0:
            tail_entry = tail_date = tail_tp = tail_sl = None

    elif action in ("pos_t", "rev_t"):
        if sell_price is None or float(sell_price) <= 0:
            raise ValueError("做T必须同时提供买入价(price)与卖出价(sell_price)")
        sp = float(sell_price)
        if not is_t0 and avail_sh < sh:
            raise ValueError(f"T+1 校验拦截：{sym} 可用底仓仅 {avail_sh} 股，无法完成 {sh} 股日内做T")
        buy_amt = sh * p
        sell_amt = sh * sp
        buy_fee = max(min_fee, buy_amt * rate)
        sell_fee = max(min_fee, sell_amt * rate) + sell_amt * stamp_rate
        fee = buy_fee + sell_fee
        realized_pnl = (sp - p) * sh - fee
        t_cum += realized_pnl
        # Net position unchanged, available shares consumed if not native T+0, and cost basis diluted!
        if not is_t0:
            avail_sh -= sh
        if tot_sh > 0:
            avg_cost = max(0.001, avg_cost - realized_pnl / tot_sh)
        avail_cash += realized_pnl
        t_done = 1
        t_date = td
    else:
        raise ValueError(f"不支持的交易类型: {action}")

    with db.get_conn(db_path) as conn:
        conn.execute(
            """
            INSERT INTO trade_ledger(trade_date, created_at, symbol, action, shares, price, sell_price, fee, realized_pnl, note)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (td, now, sym, action, sh, p, sell_price, round(fee, 2), round(realized_pnl, 2), note),
        )
        if tot_sh <= 0:
            conn.execute("DELETE FROM positions WHERE symbol = ?", (sym,))
        else:
            conn.execute(
                """
                INSERT INTO positions(
                    symbol, total_shares, available_shares, avg_cost, t_profit_cum,
                    today_t_done, today_t_date, tail_entry_price, tail_entry_date,
                    tail_tp_price, tail_sl_price, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(symbol) DO UPDATE SET
                    total_shares=excluded.total_shares,
                    available_shares=excluded.available_shares,
                    avg_cost=excluded.avg_cost,
                    t_profit_cum=excluded.t_profit_cum,
                    today_t_done=excluded.today_t_done,
                    today_t_date=excluded.today_t_date,
                    tail_entry_price=excluded.tail_entry_price,
                    tail_entry_date=excluded.tail_entry_date,
                    tail_tp_price=excluded.tail_tp_price,
                    tail_sl_price=excluded.tail_sl_price,
                    updated_at=excluded.updated_at
                """,
                (sym, tot_sh, avail_sh, round(avg_cost, 4), round(t_cum, 2), t_done, t_date, tail_entry, tail_date, tail_tp, tail_sl, now),
            )
    db.update_settings({"available_cash": round(avail_cash, 2)}, db_path=db_path)
    if signal_id is not None:
        db.update_signal_status(signal_id, "done", db_path=db_path)

    return {
        "symbol": sym,
        "action": action,
        "shares": sh,
        "fee": round(fee, 2),
        "realized_pnl": round(realized_pnl, 2),
        "available_cash": round(avail_cash, 2),
        "position": get_positions_map(today=td, db_path=db_path).get(sym),
    }


def get_trade_ledger(limit: int = 50, db_path: Path | str | None = None) -> list[dict[str, Any]]:
    with db.get_conn(db_path) as conn:
        return [
            dict(r)
            for r in conn.execute("SELECT * FROM trade_ledger ORDER BY trade_date DESC, id DESC LIMIT ?", (limit,)).fetchall()
        ]


def build_portfolio_summary(
    quotes: dict[str, dict[str, Any]],
    watchlist: list[dict[str, Any]],
    regime: dict[str, Any],
    settings: dict[str, Any],
    db_path: Path | str | None = None,
) -> dict[str, Any]:
    """Compute live equity, module allocation drift, and T-diluted PnL across all holdings."""
    pos_map = get_positions_map(db_path=db_path)
    wl_map = {a["symbol"]: a for a in watchlist}
    avail_cash = float(settings.get("available_cash", 0.0))

    holdings: list[dict[str, Any]] = []
    market_val_total = 0.0
    total_cost_val = 0.0
    total_t_profit = 0.0
    mod_vals = {"defense": 0.0, "cross_asset": 0.0, "offense": 0.0}

    for sym, pos in pos_map.items():
        sh = int(pos["total_shares"])
        if sh <= 0:
            continue
        asset = wl_map.get(sym, {"name": sym, "module": "offense", "asset_type": "stock", "is_t0": 0})
        q = quotes.get(sym)
        if q and q.get("price", 0) > 0:
            cur_p = float(q["price"])
            pct_chg = float(q.get("pct_chg", 0.0))
        else:
            bars = db.get_daily_bars(sym, limit=2, db_path=db_path)
            cur_p = float(bars[-1]["close"]) if bars else float(pos["avg_cost"])
            pct_chg = 0.0

        mv = cur_p * sh
        cv = float(pos["avg_cost"]) * sh
        pnl = mv - cv
        pnl_pct = round(pnl / cv * 100.0, 2) if cv > 0 else 0.0
        market_val_total += mv
        total_cost_val += cv
        total_t_profit += float(pos.get("t_profit_cum", 0.0))
        mod = asset.get("module", "offense")
        if mod in mod_vals:
            mod_vals[mod] += mv

        holdings.append(
            {
                "symbol": sym,
                "name": asset.get("name", sym),
                "module": mod,
                "asset_type": asset.get("asset_type", "stock"),
                "is_t0": bool(asset.get("is_t0")),
                "total_shares": sh,
                "available_shares": int(pos["available_shares"]),
                "avg_cost": round(float(pos["avg_cost"]), 4),
                "cur_price": round(cur_p, 4),
                "pct_chg": pct_chg,
                "market_value": round(mv, 2),
                "unrealized_pnl": round(pnl, 2),
                "unrealized_pnl_pct": pnl_pct,
                "t_profit_cum": round(float(pos.get("t_profit_cum", 0.0)), 2),
                "today_t_done": bool(pos.get("today_t_done") and pos.get("today_t_date") == date.today().isoformat()),
                "tail_entry_price": pos.get("tail_entry_price"),
                "tail_entry_date": pos.get("tail_entry_date"),
                "tail_tp_price": pos.get("tail_tp_price"),
                "tail_sl_price": pos.get("tail_sl_price"),
                "target_weight_pct": regime.get("asset_targets", {}).get(sym, 0.0),
            }
        )

    total_equity = market_val_total + avail_cash
    ref_total = total_equity if total_equity > 0 else max(1.0, float(settings.get("total_capital", 35000.0)))
    for h in holdings:
        h["actual_weight_pct"] = round(h["market_value"] / ref_total * 100.0, 2)

    module_drift = {}
    rebalance_hints: list[str] = []
    mod_targets = regime.get("module_targets") or {}
    for mod in ("defense", "cross_asset", "offense", "cash"):
        actual_val = avail_cash if mod == "cash" else mod_vals.get(mod, 0.0)
        actual_pct = round(actual_val / ref_total * 100.0, 1)
        target_pct = float((mod_targets.get(mod) or {}).get("target_pct", 0.0))
        diff = round(actual_pct - target_pct, 1)
        module_drift[mod] = {
            "label": (mod_targets.get(mod) or {}).get("short", mod),
            "actual_pct": actual_pct,
            "target_pct": target_pct,
            "diff_pct": diff,
            "actual_value": round(actual_val, 2),
        }
        if total_equity > 0 and market_val_total > 0 and abs(diff) >= 8.0 and mod != "cash":
            verb = "偏重（可择机高抛降档）" if diff > 0 else "偏轻（可逢回踩补仓）"
            rebalance_hints.append(f"{module_drift[mod]['label']}实际 {actual_pct:.1f}% vs 目标 {target_pct:.1f}%（{diff:+.1f}%），{verb}")

    return {
        "total_equity": round(total_equity, 2),
        "market_value": round(market_val_total, 2),
        "available_cash": round(avail_cash, 2),
        "invested_pct": round(market_val_total / ref_total * 100.0, 1) if total_equity > 0 else 0.0,
        "cash_pct": round(avail_cash / ref_total * 100.0, 1) if total_equity > 0 else 100.0,
        "unrealized_pnl": round(market_val_total - total_cost_val, 2),
        "total_t_profit": round(total_t_profit, 2),
        "holdings": sorted(holdings, key=lambda x: x["market_value"], reverse=True),
        "module_drift": module_drift,
        "rebalance_hints": rebalance_hints,
        "recent_ledger": get_trade_ledger(limit=25, db_path=db_path),
    }
