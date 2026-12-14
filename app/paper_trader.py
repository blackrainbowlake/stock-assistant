"""Isolated Paper-Trading Engine, Live Strategy Diagnostics & Guardrailed Self-Optimizer.

Design invariants:
1. 100% isolated from the user's real manual portfolio (`positions`, `trade_ledger`, `app_settings`).
2. Realistic A-share execution: 100-share lots, T+1 available-share lock, adverse slippage (2 bps),
   exact broker commission/min-fee/stamp-duty, separate tracking for base vs open intraday-T vs tail legs.
3. Stability-first guardrailed optimization:
   - Never mutates parameters mid-session (prevents chasing intraday noise / lookahead).
   - At most ONE parameter adjusted by ONE bounded step per optimization cycle.
   - Dual-horizon validation (3Y full-cycle + 1Y recent-cycle) with strict anti-degradation gates.
   - Full version history, 1-click rollback, and explicit opt-in sync to main settings.
"""

from __future__ import annotations

from datetime import date, datetime
import json
from pathlib import Path
import threading
from typing import Any

from app.config import BENCHMARK_SYMBOL, DEFAULT_SETTINGS, MODULES
from app import db
from app.strategy import backtest as backtest_mod
from app.strategy import indicators as ind_mod
from app.strategy import regime as regime_mod
from app.strategy import signals as signals_mod

SLIPPAGE_RATE = 0.0002  # 2 bps adverse execution slippage per leg
DEFAULT_PAPER_CAPITAL = 30000.0

# Guardrailed tunable parameter definitions (bounds + max single-step size)
PAPER_PARAM_GUARDRAILS: dict[str, dict[str, Any]] = {
    "cash_reserve_pct": {
        "default": 30.0,
        "min": 20.0,
        "max": 45.0,
        "step": 2.5,
        "is_int": False,
        "sync_main": True,
        "label": "现金保底比例(%)",
        "desc": "控制最大回撤与牛市踏空之间的平衡",
    },
    "regime_confirm_days": {
        "default": 3,
        "min": 2,
        "max": 5,
        "step": 1,
        "is_int": True,
        "sync_main": True,
        "label": "均线趋势确认天数",
        "desc": "过滤震荡市锯齿换手，天数越长越稳但反转响应略慢",
    },
    "tail_drop_max_pct": {
        "default": -1.2,
        "min": -1.8,
        "max": -0.8,
        "step": 0.2,
        "is_int": False,
        "sync_main": True,
        "label": "尾盘低吸跌幅上限(%)",
        "desc": "决定尾盘急跌筛选门槛（越低越挑剔、胜率高但次数少）",
    },
    "tail_tp_pct": {
        "default": 1.2,
        "min": 0.8,
        "max": 2.0,
        "step": 0.2,
        "is_int": False,
        "sync_main": True,
        "label": "尾盘次日止盈(%)",
        "desc": "次日止盈目标，偏保守可提高兑现胜率",
    },
    "tail_sl_pct": {
        "default": -1.8,
        "min": -2.4,
        "max": -1.2,
        "step": 0.2,
        "is_int": False,
        "sync_main": True,
        "label": "尾盘次日止损(%)",
        "desc": "次日最大止损保护线",
    },
    "min_edge_cost_ratio": {
        "default": 2.5,
        "min": 2.0,
        "max": 3.5,
        "step": 0.25,
        "is_int": False,
        "sync_main": True,
        "label": "成本防火墙倍数",
        "desc": "预期收益须高于双边摩擦成本的最小倍数",
    },
    "t_thresh_scale": {
        "default": 1.0,
        "min": 0.8,
        "max": 1.3,
        "step": 0.1,
        "is_int": False,
        "sync_main": False,
        "label": "日内正T阈值缩放",
        "desc": "按实测胜率微调 VWAP 偏离触发门槛（>1 更严，<1 更松）",
    },
    "rebalance_drift_pct": {
        "default": 8.0,
        "min": 5.0,
        "max": 12.0,
        "step": 1.0,
        "is_int": False,
        "sync_main": False,
        "label": "底仓再平衡偏离阈值(%)",
        "desc": "模块实际权重偏离目标超过该值才调仓，减少无效磨损",
    },
}

DEFAULT_PAPER_PARAMS: dict[str, Any] = {k: v["default"] for k, v in PAPER_PARAM_GUARDRAILS.items()}

_PAPER_LOCK = threading.Lock()
_EVAL_CACHE: dict[tuple[str, str, str], dict[str, Any]] = {}


def _clamp_param(key: str, value: Any) -> Any:
    spec = PAPER_PARAM_GUARDRAILS[key]
    v = float(value)
    v = max(float(spec["min"]), min(float(spec["max"]), v))
    if spec.get("is_int"):
        return int(round(v))
    return round(v, 3)


def _normalize_params(raw: dict[str, Any] | None) -> dict[str, Any]:
    out = dict(DEFAULT_PAPER_PARAMS)
    if raw:
        for k, v in raw.items():
            if k in PAPER_PARAM_GUARDRAILS and v is not None:
                try:
                    out[k] = _clamp_param(k, v)
                except Exception:
                    continue
    return out


def _lot_shares(budget: float, price: float) -> int:
    if budget <= 0 or price <= 0:
        return 0
    return int(budget // (price * 100.0)) * 100


def _calc_fee(amount: float, is_etf: bool, is_sell: bool, settings: dict[str, Any]) -> float:
    rate = float(settings.get("etf_commission_rate" if is_etf else "stock_commission_rate", 0.0001))
    min_fee = float(settings.get("etf_min_commission" if is_etf else "stock_min_commission", 5.0))
    stamp = (0.0 if is_etf else float(settings.get("stamp_duty_rate", 0.0005))) if is_sell else 0.0
    return round(max(min_fee, amount * rate) + amount * stamp, 2)


# ---------------------------------------------------------------------------
# Account & Position CRUD
# ---------------------------------------------------------------------------
def ensure_paper_account(db_path: Path | str | None = None) -> dict[str, Any]:
    """Ensure the singleton paper_account row exists and return it with parsed params."""
    db.init_db(db_path=db_path)
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with db.get_conn(db_path) as conn:
        row = conn.execute("SELECT * FROM paper_account WHERE id = 1").fetchone()
        if row is None:
            params = dict(DEFAULT_PAPER_PARAMS)
            conn.execute(
                """
                INSERT INTO paper_account(
                    id, enabled, auto_optimize, initial_capital, cash, strategy_version,
                    params_json, last_rebalance_date, last_regime_tilt, last_opt_date,
                    created_at, updated_at
                ) VALUES (1, 1, 1, ?, ?, 1, ?, '', '', '', ?, ?)
                """,
                (DEFAULT_PAPER_CAPITAL, DEFAULT_PAPER_CAPITAL, json.dumps(params, ensure_ascii=False), now, now),
            )
            row = conn.execute("SELECT * FROM paper_account WHERE id = 1").fetchone()
        acct = dict(row)
    try:
        parsed = json.loads(acct.get("params_json") or "{}")
    except Exception:
        parsed = {}
    acct["params"] = _normalize_params(parsed)
    acct["enabled"] = bool(acct.get("enabled", 1))
    acct["auto_optimize"] = bool(acct.get("auto_optimize", 1))
    return acct


def update_paper_config(
    enabled: bool | None = None,
    auto_optimize: bool | None = None,
    db_path: Path | str | None = None,
) -> dict[str, Any]:
    acct = ensure_paper_account(db_path=db_path)
    new_en = acct["enabled"] if enabled is None else bool(enabled)
    new_opt = acct["auto_optimize"] if auto_optimize is None else bool(auto_optimize)
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with db.get_conn(db_path) as conn:
        conn.execute(
            "UPDATE paper_account SET enabled = ?, auto_optimize = ?, updated_at = ? WHERE id = 1",
            (1 if new_en else 0, 1 if new_opt else 0, now),
        )
    return ensure_paper_account(db_path=db_path)


def reset_paper_account(
    initial_capital: float = DEFAULT_PAPER_CAPITAL,
    keep_params: bool = False,
    db_path: Path | str | None = None,
) -> dict[str, Any]:
    """Reset paper holdings, trade ledger, and NAV curve to a fresh starting capital."""
    cap = max(5000.0, float(initial_capital))
    acct = ensure_paper_account(db_path=db_path)
    params = acct["params"] if keep_params else dict(DEFAULT_PAPER_PARAMS)
    ver = acct["strategy_version"] if keep_params else 1
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with _PAPER_LOCK:
        with db.get_conn(db_path) as conn:
            conn.execute("DELETE FROM paper_positions")
            conn.execute("DELETE FROM paper_trades")
            conn.execute("DELETE FROM paper_nav_history")
            if not keep_params:
                conn.execute("DELETE FROM paper_opt_logs")
            conn.execute(
                """
                UPDATE paper_account SET
                    initial_capital = ?, cash = ?, strategy_version = ?, params_json = ?,
                    last_rebalance_date = '', last_regime_tilt = '', last_opt_date = '',
                    created_at = ?, updated_at = ?
                WHERE id = 1
                """,
                (cap, cap, ver, json.dumps(params, ensure_ascii=False), now, now),
            )
    return ensure_paper_account(db_path=db_path)


def get_paper_positions_map(today: str | None = None, db_path: Path | str | None = None) -> dict[str, dict[str, Any]]:
    """Return paper positions, automatically rolling over T+1 shares & clearing stale intraday legs on new day."""
    cur_d = today or date.today().isoformat()
    with db.get_conn(db_path) as conn:
        rows = [dict(r) for r in conn.execute("SELECT * FROM paper_positions").fetchall()]
        out: dict[str, dict[str, Any]] = {}
        for r in rows:
            upd_d = (r.get("updated_at") or "")[:10]
            if upd_d and upd_d < cur_d:
                need_upd = (
                    r["available_shares"] != r["total_shares"]
                    or r["today_t_done"] != 0
                    or int(r.get("open_t_shares") or 0) > 0
                )
                if need_upd:
                    conn.execute(
                        """
                        UPDATE paper_positions SET
                            available_shares = total_shares,
                            today_t_done = 0,
                            today_t_date = '',
                            open_t_shares = 0,
                            open_t_buy_price = NULL,
                            open_t_target_price = NULL,
                            open_t_stop_price = NULL,
                            open_t_date = ''
                        WHERE symbol = ?
                        """,
                        (r["symbol"],),
                    )
                    r["available_shares"] = r["total_shares"]
                    r["today_t_done"] = 0
                    r["today_t_date"] = ""
                    r["open_t_shares"] = 0
                    r["open_t_buy_price"] = None
                    r["open_t_target_price"] = None
                    r["open_t_stop_price"] = None
                    r["open_t_date"] = ""
            out[r["symbol"]] = r
        return out


def _effective_paper_settings(base_settings: dict[str, Any], acct: dict[str, Any], total_equity: float | None = None) -> dict[str, Any]:
    merged = dict(DEFAULT_SETTINGS)
    merged.update(base_settings or {})
    params = acct["params"]
    for k, spec in PAPER_PARAM_GUARDRAILS.items():
        if spec.get("sync_main"):
            merged[k] = params[k]
    merged["total_capital"] = float(total_equity if total_equity and total_equity > 0 else acct["initial_capital"])
    merged["available_cash"] = float(acct["cash"])
    # Ensure paper simulator isn't blocked by small-account max_lot_cost when running 100k virtual capital
    if merged["total_capital"] >= 80000.0 and float(merged.get("max_lot_cost", 6000.0)) > 0:
        merged["max_lot_cost"] = max(float(merged.get("max_lot_cost", 6000.0)), 15000.0)
    return merged


def _scaled_watchlist(watchlist: list[dict[str, Any]], t_thresh_scale: float) -> list[dict[str, Any]]:
    out = []
    for a in watchlist:
        item = dict(a)
        if item.get("intraday_t_enabled"):
            item["t_thresh_pct"] = round(max(0.25, float(item.get("t_thresh_pct", 0.6)) * t_thresh_scale), 3)
        out.append(item)
    return out


def _get_asset_price(sym: str, quotes: dict[str, dict[str, Any]], db_path: Path | str | None = None) -> float:
    q = quotes.get(sym)
    if q and float(q.get("price") or 0) > 0:
        return float(q["price"])
    bars = db.get_daily_bars(sym, limit=2, db_path=db_path)
    if bars:
        return float(bars[-1]["close"])
    return 0.0


def _save_position(conn, pos: dict[str, Any]) -> None:
    if int(pos["total_shares"]) <= 0:
        conn.execute("DELETE FROM paper_positions WHERE symbol = ?", (pos["symbol"],))
        return
    conn.execute(
        """
        INSERT INTO paper_positions(
            symbol, total_shares, available_shares, avg_cost, t_profit_cum,
            today_t_done, today_t_date, open_t_shares, open_t_buy_price,
            open_t_target_price, open_t_stop_price, open_t_date,
            tail_shares, tail_entry_price, tail_entry_date, tail_tp_price, tail_sl_price,
            updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(symbol) DO UPDATE SET
            total_shares=excluded.total_shares,
            available_shares=excluded.available_shares,
            avg_cost=excluded.avg_cost,
            t_profit_cum=excluded.t_profit_cum,
            today_t_done=excluded.today_t_done,
            today_t_date=excluded.today_t_date,
            open_t_shares=excluded.open_t_shares,
            open_t_buy_price=excluded.open_t_buy_price,
            open_t_target_price=excluded.open_t_target_price,
            open_t_stop_price=excluded.open_t_stop_price,
            open_t_date=excluded.open_t_date,
            tail_shares=excluded.tail_shares,
            tail_entry_price=excluded.tail_entry_price,
            tail_entry_date=excluded.tail_entry_date,
            tail_tp_price=excluded.tail_tp_price,
            tail_sl_price=excluded.tail_sl_price,
            updated_at=excluded.updated_at
        """,
        (
            pos["symbol"],
            int(pos["total_shares"]),
            int(pos["available_shares"]),
            round(float(pos["avg_cost"]), 4),
            round(float(pos["t_profit_cum"]), 2),
            int(pos["today_t_done"]),
            pos.get("today_t_date") or "",
            int(pos.get("open_t_shares") or 0),
            pos.get("open_t_buy_price"),
            pos.get("open_t_target_price"),
            pos.get("open_t_stop_price"),
            pos.get("open_t_date") or "",
            int(pos.get("tail_shares") or 0),
            pos.get("tail_entry_price"),
            pos.get("tail_entry_date"),
            pos.get("tail_tp_price"),
            pos.get("tail_sl_price"),
            pos["updated_at"],
        ),
    )


def _insert_paper_trade(
    conn,
    trade_date: str,
    created_at: str,
    symbol: str,
    name: str,
    strategy_tag: str,
    action: str,
    shares: int,
    price: float,
    ref_price: float | None,
    fee: float,
    realized_pnl: float,
    pnl_pct: float | None,
    strategy_version: int,
    reason: str,
) -> dict[str, Any]:
    conn.execute(
        """
        INSERT INTO paper_trades(
            trade_date, created_at, symbol, name, strategy_tag, action, shares,
            price, ref_price, fee, realized_pnl, pnl_pct, strategy_version, reason
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            trade_date,
            created_at,
            symbol,
            name,
            strategy_tag,
            action,
            int(shares),
            round(float(price), 4),
            round(float(ref_price), 4) if ref_price is not None else None,
            round(float(fee), 2),
            round(float(realized_pnl), 2),
            round(float(pnl_pct), 3) if pnl_pct is not None else None,
            int(strategy_version),
            reason,
        ),
    )
    return {
        "trade_date": trade_date,
        "symbol": symbol,
        "name": name,
        "strategy_tag": strategy_tag,
        "action": action,
        "shares": int(shares),
        "price": round(float(price), 4),
        "fee": round(float(fee), 2),
        "realized_pnl": round(float(realized_pnl), 2),
        "pnl_pct": round(float(pnl_pct), 3) if pnl_pct is not None else None,
        "reason": reason,
    }


def _record_nav_snapshot(
    conn,
    acct: dict[str, Any],
    positions: dict[str, dict[str, Any]],
    quotes: dict[str, dict[str, Any]],
    today: str,
    now_str: str,
    tilt_mode: str,
    db_path: Path | str | None = None,
) -> dict[str, Any]:
    mv = 0.0
    for sym, p in positions.items():
        sh = int(p["total_shares"])
        if sh <= 0:
            continue
        px = _get_asset_price(sym, quotes, db_path=db_path) or float(p["avg_cost"])
        mv += sh * px
    cash = float(acct["cash"])
    equity = mv + cash
    init_cap = max(1.0, float(acct["initial_capital"]))
    nav = round(equity / init_cap, 4)

    # Benchmark NAV aligned to paper account's starting CSI300 level
    csi_px = _get_asset_price(BENCHMARK_SYMBOL, quotes, db_path=db_path)
    hist = [dict(r) for r in conn.execute("SELECT * FROM paper_nav_history ORDER BY trade_date ASC").fetchall()]
    prev_rows = [h for h in hist if h["trade_date"] < today]

    if hist and float(hist[0].get("benchmark_base_close") or 0) > 0:
        base_csi = float(hist[0]["benchmark_base_close"])
    else:
        base_csi = csi_px if csi_px > 0 else 1.0
    bench_nav = round(csi_px / base_csi, 4) if (csi_px > 0 and base_csi > 0) else 1.0

    prev_nav = float(prev_rows[-1]["nav"]) if prev_rows else 1.0
    daily_ret_pct = round((nav - prev_nav) / prev_nav * 100.0, 3) if prev_nav > 0 else 0.0
    peak_nav = max([1.0, nav] + [float(h["nav"]) for h in prev_rows])
    dd_pct = round((nav - peak_nav) / peak_nav * 100.0, 2) if peak_nav > 0 else 0.0

    conn.execute(
        """
        INSERT INTO paper_nav_history(
            trade_date, ts, total_equity, market_value, cash, nav,
            benchmark_nav, benchmark_base_close, daily_ret_pct, drawdown_pct,
            strategy_version, tilt_mode
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(trade_date) DO UPDATE SET
            ts=excluded.ts,
            total_equity=excluded.total_equity,
            market_value=excluded.market_value,
            cash=excluded.cash,
            nav=excluded.nav,
            benchmark_nav=excluded.benchmark_nav,
            daily_ret_pct=excluded.daily_ret_pct,
            drawdown_pct=excluded.drawdown_pct,
            strategy_version=excluded.strategy_version,
            tilt_mode=excluded.tilt_mode
        """,
        (
            today,
            now_str,
            round(equity, 2),
            round(mv, 2),
            round(cash, 2),
            nav,
            bench_nav,
            round(base_csi, 4),
            daily_ret_pct,
            dd_pct,
            int(acct["strategy_version"]),
            tilt_mode,
        ),
    )
    return {
        "trade_date": today,
        "total_equity": round(equity, 2),
        "market_value": round(mv, 2),
        "cash": round(cash, 2),
        "nav": nav,
        "benchmark_nav": bench_nav,
        "daily_ret_pct": daily_ret_pct,
        "drawdown_pct": dd_pct,
    }


# ---------------------------------------------------------------------------
# Auto-Execution Step (called from MonitorEngine or manual step)
# ---------------------------------------------------------------------------
def step_paper_trading(
    quotes: dict[str, dict[str, Any]],
    intraday_curves: dict[str, dict[str, Any]],
    three_layers: dict[str, Any],
    breadth_pct: float | None,
    base_settings: dict[str, Any] | None = None,
    now_dt: datetime | None = None,
    force_bootstrap: bool = False,
    db_path: Path | str | None = None,
) -> dict[str, Any]:
    """Execute one autonomous paper-trading tick using paper's own isolated rules & positions."""
    with _PAPER_LOCK:
        acct = ensure_paper_account(db_path=db_path)
        if not acct["enabled"] and not force_bootstrap:
            return {"ok": True, "skipped": "paper_disabled", "executed": []}

        now = now_dt or datetime.now()
        today = now.strftime("%Y-%m-%d")
        now_str = now.strftime("%Y-%m-%d %H:%M:%S")
        hhmm = now.strftime("%H:%M")

        cfg_base = base_settings or db.get_settings(db_path=db_path)
        watchlist = db.get_watchlist(enabled_only=True, db_path=db_path)
        wl_map = {a["symbol"]: a for a in watchlist}
        positions = get_paper_positions_map(today=today, db_path=db_path)

        # Estimate current paper total equity
        mv_cur = sum(
            int(p["total_shares"]) * (_get_asset_price(sym, quotes, db_path=db_path) or float(p["avg_cost"]))
            for sym, p in positions.items()
            if int(p["total_shares"]) > 0
        )
        total_equity = mv_cur + float(acct["cash"])
        paper_settings = _effective_paper_settings(cfg_base, acct, total_equity=total_equity)
        paper_wl = _scaled_watchlist(watchlist, float(acct["params"]["t_thresh_scale"]))

        csi_bars = db.get_daily_bars(BENCHMARK_SYMBOL, limit=300, db_path=db_path)
        reg = regime_mod.evaluate_regime(three_layers or {}, csi_bars, paper_wl, paper_settings)
        eval_res = signals_mod.evaluate_all_signals(
            watchlist=paper_wl,
            quotes=quotes,
            intraday_curves=intraday_curves,
            positions=positions,
            regime=reg,
            breadth_pct=breadth_pct,
            settings=paper_settings,
            now_dt=now,
            db_path=db_path,
        )

        executed: list[dict[str, Any]] = []
        cash = float(acct["cash"])
        ver = int(acct["strategy_version"])
        cash_floor_pct = float(acct["params"]["cash_reserve_pct"]) / 100.0
        drift_thresh = float(acct["params"]["rebalance_drift_pct"])

        def _empty_pos(sym: str) -> dict[str, Any]:
            return {
                "symbol": sym,
                "total_shares": 0,
                "available_shares": 0,
                "avg_cost": 0.0,
                "t_profit_cum": 0.0,
                "today_t_done": 0,
                "today_t_date": "",
                "open_t_shares": 0,
                "open_t_buy_price": None,
                "open_t_target_price": None,
                "open_t_stop_price": None,
                "open_t_date": "",
                "tail_shares": 0,
                "tail_entry_price": None,
                "tail_entry_date": None,
                "tail_tp_price": None,
                "tail_sl_price": None,
                "updated_at": now_str,
            }

        with db.get_conn(db_path) as conn:
            # --------------------------------------------------------------
            # 1. Next-Day Tail-Buy Exit (strictly sells ONLY tail_shares!)
            # --------------------------------------------------------------
            for sym, pos in list(positions.items()):
                t_sh = int(pos.get("tail_shares") or 0)
                t_dt = pos.get("tail_entry_date") or ""
                t_en = float(pos.get("tail_entry_price") or 0.0)
                if t_sh <= 0 or not t_dt or t_dt >= today or int(pos["available_shares"]) < t_sh:
                    continue
                q = quotes.get(sym)
                if not q or float(q.get("price") or 0) <= 0:
                    continue
                px = float(q["price"])
                tp_p = float(pos.get("tail_tp_price") or t_en * (1.0 + float(paper_settings["tail_tp_pct"]) / 100.0))
                sl_p = float(pos.get("tail_sl_price") or t_en * (1.0 + float(paper_settings["tail_sl_pct"]) / 100.0))

                exit_tag = ""
                if px >= tp_p:
                    exit_tag = "尾盘仓触达止盈"
                elif px <= sl_p:
                    exit_tag = "尾盘仓触及止损"
                elif hhmm >= "14:38":
                    exit_tag = "尾盘仓次日定时平出"
                if not exit_tag:
                    continue

                asset = wl_map.get(sym, {"name": sym, "asset_type": "etf", "is_t0": 0})
                is_etf = asset.get("asset_type") == "etf"
                fill_px = round(px * (1.0 - SLIPPAGE_RATE), 4)
                sell_amt = t_sh * fill_px
                sell_fee = _calc_fee(sell_amt, is_etf, True, paper_settings)
                est_buy_fee = _calc_fee(t_sh * t_en, is_etf, False, paper_settings)
                realized = (fill_px - t_en) * t_sh - est_buy_fee - sell_fee
                pnl_pct = (realized / (t_sh * t_en) * 100.0) if (t_sh * t_en) > 0 else 0.0

                cash += sell_amt - sell_fee
                old_tot = int(pos["total_shares"])
                rem_sh = old_tot - t_sh
                if rem_sh > 0:
                    rem_cost = (old_tot * float(pos["avg_cost"]) - (t_sh * t_en + est_buy_fee)) / rem_sh
                    if rem_cost > 0:
                        pos["avg_cost"] = round(rem_cost, 4)
                pos["total_shares"] = rem_sh
                pos["available_shares"] = max(0, int(pos["available_shares"]) - t_sh)
                pos["tail_shares"] = 0
                pos["tail_entry_price"] = None
                pos["tail_entry_date"] = None
                pos["tail_tp_price"] = None
                pos["tail_sl_price"] = None
                pos["updated_at"] = now_str
                _save_position(conn, pos)
                if pos["total_shares"] <= 0:
                    positions.pop(sym, None)

                executed.append(
                    _insert_paper_trade(
                        conn, today, now_str, sym, asset.get("name", sym), "tail_buy", "tail_sell",
                        t_sh, fill_px, t_en, sell_fee, realized, pnl_pct, ver,
                        f"{exit_tag} (买{t_en:.4f} -> 卖{fill_px:.4f})",
                    )
                )

            # --------------------------------------------------------------
            # 2. Intraday Positive-T Exit Leg (complete same-day round trip)
            # --------------------------------------------------------------
            for sym, pos in list(positions.items()):
                ot_sh = int(pos.get("open_t_shares") or 0)
                if ot_sh <= 0 or (pos.get("open_t_date") or "") != today:
                    continue
                q = quotes.get(sym)
                if not q or float(q.get("price") or 0) <= 0:
                    continue
                asset = wl_map.get(sym, {"name": sym, "asset_type": "etf", "is_t0": 0})
                is_t0 = bool(asset.get("is_t0"))
                if not is_t0 and int(pos["available_shares"]) < ot_sh:
                    continue
                px = float(q["price"])
                buy_px = float(pos.get("open_t_buy_price") or px)
                tp_p = float(pos.get("open_t_target_price") or buy_px * 1.005)
                sl_p = float(pos.get("open_t_stop_price") or buy_px * 0.992)

                exit_tag = ""
                if px >= tp_p:
                    exit_tag = "日内正T回抽均价止盈"
                elif px <= sl_p:
                    exit_tag = "日内正T触发盘中止损"
                elif hhmm >= "14:45":
                    exit_tag = "日内正T尾盘强制回补"
                if not exit_tag:
                    continue

                is_etf = asset.get("asset_type") == "etf"
                fill_px = round(px * (1.0 - SLIPPAGE_RATE), 4)
                sell_amt = ot_sh * fill_px
                sell_fee = _calc_fee(sell_amt, is_etf, True, paper_settings)
                buy_fee_est = _calc_fee(ot_sh * buy_px, is_etf, False, paper_settings)
                realized = (fill_px - buy_px) * ot_sh - buy_fee_est - sell_fee
                pnl_pct = (realized / (ot_sh * buy_px) * 100.0) if (ot_sh * buy_px) > 0 else 0.0

                cash += sell_amt - sell_fee
                pos["total_shares"] = max(0, int(pos["total_shares"]) - ot_sh)
                if not is_t0:
                    pos["available_shares"] = max(0, int(pos["available_shares"]) - ot_sh)
                else:
                    pos["available_shares"] = min(pos["total_shares"], max(0, int(pos["available_shares"]) - ot_sh))
                pos["t_profit_cum"] = round(float(pos["t_profit_cum"]) + realized, 2)
                if pos["total_shares"] > 0:
                    pos["avg_cost"] = max(0.001, round(float(pos["avg_cost"]) - realized / pos["total_shares"], 4))
                pos["today_t_done"] = 1
                pos["today_t_date"] = today
                pos["open_t_shares"] = 0
                pos["open_t_buy_price"] = None
                pos["open_t_target_price"] = None
                pos["open_t_stop_price"] = None
                pos["open_t_date"] = ""
                pos["updated_at"] = now_str
                _save_position(conn, pos)
                if pos["total_shares"] <= 0:
                    positions.pop(sym, None)

                executed.append(
                    _insert_paper_trade(
                        conn, today, now_str, sym, asset.get("name", sym), "intraday_t", "pos_t_sell",
                        ot_sh, fill_px, buy_px, sell_fee, realized, pnl_pct, ver,
                        f"{exit_tag} (买{buy_px:.4f} -> 卖{fill_px:.4f})",
                    )
                )

            # --------------------------------------------------------------
            # 3. Dynamic 4-Module Base Build & Controlled Drift/Tilt Rebalance
            # --------------------------------------------------------------
            is_empty_book = not any(int(p["total_shares"]) > 0 for p in positions.values())
            in_rebal_window = force_bootstrap or ("09:35" <= hhmm <= "14:50")

            # Compute current module drift
            cur_mv = sum(
                int(p["total_shares"]) * (_get_asset_price(s, quotes, db_path=db_path) or float(p["avg_cost"]))
                for s, p in positions.items()
                if int(p["total_shares"]) > 0
            )
            eq_now = cur_mv + cash
            mod_actual = {"defense": 0.0, "cross_asset": 0.0, "offense": 0.0}
            for s, p in positions.items():
                m = (wl_map.get(s) or {}).get("module", "")
                if m in mod_actual and int(p["total_shares"]) > 0:
                    mod_actual[m] += int(p["total_shares"]) * (_get_asset_price(s, quotes, db_path=db_path) or float(p["avg_cost"]))
            max_mod_drift = 0.0
            if eq_now > 0 and not is_empty_book:
                for m in mod_actual:
                    act_pct = mod_actual[m] / eq_now * 100.0
                    tgt_pct = float(((reg.get("module_targets") or {}).get(m) or {}).get("target_pct", 0.0))
                    max_mod_drift = max(max_mod_drift, abs(act_pct - tgt_pct))

            tilt_changed = bool(acct.get("last_regime_tilt")) and acct.get("last_regime_tilt") != reg["tilt_mode"]
            need_rebalance = is_empty_book or (
                acct.get("last_rebalance_date") != today
                and (tilt_changed or max_mod_drift >= drift_thresh)
            )

            if need_rebalance and in_rebal_window and eq_now > 0:
                rebal_reason = (
                    f"初始四模块建仓 ({reg['tilt_mode']})"
                    if is_empty_book
                    else (
                        f"均线状态切换调仓 ({acct.get('last_regime_tilt')} -> {reg['tilt_mode']})"
                        if tilt_changed
                        else f"模块权重偏离 {max_mod_drift:.1f}% >= {drift_thresh:.1f}% 再平衡"
                    )
                )
                min_trade_val = max(800.0, eq_now * 0.03)
                targets = reg.get("asset_targets") or {}
                did_rebal_trade = False

                # Pass A: trim overweight base holdings first (protecting tail_shares & open_t_shares)
                if not is_empty_book:
                    for sym, pos in list(positions.items()):
                        asset = wl_map.get(sym)
                        if not asset:
                            continue
                        px = _get_asset_price(sym, quotes, db_path=db_path)
                        if px <= 0:
                            continue
                        tgt_val = eq_now * float(targets.get(sym, 0.0)) / 100.0
                        protected = int(pos.get("tail_shares") or 0) + int(pos.get("open_t_shares") or 0)
                        base_sh = max(0, int(pos["total_shares"]) - protected)
                        cur_val = base_sh * px
                        excess_val = cur_val - tgt_val
                        if excess_val < min_trade_val:
                            continue
                        sellable = max(0, int(pos["available_shares"]) - protected)
                        sh_sell = min(sellable, _lot_shares(excess_val, px))
                        if sh_sell < 100:
                            continue

                        is_etf = asset.get("asset_type") == "etf"
                        fill_px = round(px * (1.0 - SLIPPAGE_RATE), 4)
                        amt = sh_sell * fill_px
                        fee = _calc_fee(amt, is_etf, True, paper_settings)
                        avg_c = float(pos["avg_cost"])
                        realized = (fill_px - avg_c) * sh_sell - fee
                        pnl_pct = (realized / (sh_sell * avg_c) * 100.0) if (sh_sell * avg_c) > 0 else 0.0

                        cash += amt - fee
                        pos["total_shares"] = int(pos["total_shares"]) - sh_sell
                        pos["available_shares"] = max(0, int(pos["available_shares"]) - sh_sell)
                        pos["updated_at"] = now_str
                        _save_position(conn, pos)
                        if pos["total_shares"] <= 0:
                            positions.pop(sym, None)
                        did_rebal_trade = True
                        executed.append(
                            _insert_paper_trade(
                                conn, today, now_str, sym, asset.get("name", sym), "base_rebalance", "sell",
                                sh_sell, fill_px, avg_c, fee, realized, pnl_pct, ver, rebal_reason,
                            )
                        )

                # Pass B: build/top-up underweight base holdings respecting cash reserve floor
                cash_floor = eq_now * cash_floor_pct
                for sym, tgt_pct in sorted(targets.items(), key=lambda kv: -kv[1]):
                    if tgt_pct <= 0:
                        continue
                    asset = wl_map.get(sym)
                    if not asset:
                        continue
                    px = _get_asset_price(sym, quotes, db_path=db_path)
                    if px <= 0:
                        continue
                    pos = positions.get(sym)
                    cur_base_sh = max(0, int(pos["total_shares"]) - int(pos.get("tail_shares") or 0) - int(pos.get("open_t_shares") or 0)) if pos else 0
                    tgt_val = eq_now * float(tgt_pct) / 100.0
                    deficit = tgt_val - cur_base_sh * px
                    spendable = max(0.0, cash - cash_floor)
                    if not is_empty_book and deficit < min_trade_val:
                        continue
                    buy_budget = min(deficit, spendable)
                    fill_px = round(px * (1.0 + SLIPPAGE_RATE), 4)
                    sh_buy = _lot_shares(buy_budget, fill_px)
                    if sh_buy < 100:
                        continue

                    is_etf = asset.get("asset_type") == "etf"
                    is_t0 = bool(asset.get("is_t0"))
                    amt = sh_buy * fill_px
                    fee = _calc_fee(amt, is_etf, False, paper_settings)
                    if amt + fee > cash:
                        sh_buy -= 100
                        if sh_buy < 100:
                            continue
                        amt = sh_buy * fill_px
                        fee = _calc_fee(amt, is_etf, False, paper_settings)

                    if pos is None:
                        pos = _empty_pos(sym)
                        positions[sym] = pos
                    old_sh = int(pos["total_shares"])
                    old_cost = float(pos["avg_cost"])
                    new_sh = old_sh + sh_buy
                    pos["avg_cost"] = round(((old_sh * old_cost) + amt + fee) / new_sh, 4)
                    pos["total_shares"] = new_sh
                    if is_t0:
                        pos["available_shares"] = int(pos["available_shares"]) + sh_buy
                    pos["updated_at"] = now_str
                    cash -= amt + fee
                    _save_position(conn, pos)
                    did_rebal_trade = True
                    executed.append(
                        _insert_paper_trade(
                            conn, today, now_str, sym, asset.get("name", sym), "base_rebalance", "buy",
                            sh_buy, fill_px, None, fee, 0.0, None, ver, rebal_reason,
                        )
                    )

                if did_rebal_trade or is_empty_book:
                    acct["last_rebalance_date"] = today
                    acct["last_regime_tilt"] = reg["tilt_mode"]

            # --------------------------------------------------------------
            # 4. Intraday Positive-T Entry Leg (09:35 ~ 14:25)
            # --------------------------------------------------------------
            if "09:35" <= hhmm <= "14:25":
                for sig in eval_res.get("signals") or []:
                    if sig.get("signal_type") != "intraday_pos_t" or not sig.get("cost_pass"):
                        continue
                    sym = sig["symbol"]
                    asset = wl_map.get(sym)
                    if not asset:
                        continue
                    pos = positions.get(sym)
                    is_t0 = bool(asset.get("is_t0"))
                    if pos and (int(pos.get("open_t_shares") or 0) > 0 or (pos.get("today_t_done") and pos.get("today_t_date") == today)):
                        continue
                    if not is_t0 and (not pos or int(pos["available_shares"]) < 100):
                        continue

                    px = float(sig["trigger_price"])
                    fill_px = round(px * (1.0 + SLIPPAGE_RATE), 4)
                    max_t_budget = min(cash * 0.6, eq_now * 0.15)
                    sh_t = _lot_shares(max_t_budget, fill_px)
                    if not is_t0 and pos:
                        sh_t = min(sh_t, int(pos["available_shares"]))
                    if sig.get("suggested_shares"):
                        sh_t = min(sh_t, int(sig["suggested_shares"]))
                    if sh_t < 100:
                        continue

                    is_etf = asset.get("asset_type") == "etf"
                    amt = sh_t * fill_px
                    fee = _calc_fee(amt, is_etf, False, paper_settings)
                    if amt + fee > cash:
                        continue

                    if pos is None:
                        pos = _empty_pos(sym)
                        positions[sym] = pos
                    cash -= amt + fee
                    if int(pos["total_shares"]) == 0:
                        pos["avg_cost"] = fill_px
                    pos["total_shares"] = int(pos["total_shares"]) + sh_t
                    if is_t0:
                        pos["available_shares"] = int(pos["available_shares"]) + sh_t
                    pos["open_t_shares"] = sh_t
                    pos["open_t_buy_price"] = fill_px
                    pos["open_t_target_price"] = float(sig.get("target_price") or round(fill_px * 1.006, 4))
                    pos["open_t_stop_price"] = float(sig.get("stop_price") or round(fill_px * 0.992, 4))
                    pos["open_t_date"] = today
                    pos["updated_at"] = now_str
                    _save_position(conn, pos)
                    executed.append(
                        _insert_paper_trade(
                            conn, today, now_str, sym, asset.get("name", sym), "intraday_t", "pos_t_buy",
                            sh_t, fill_px, None, fee, 0.0, None, ver,
                            f"顺势正T低吸 (VWAP偏离 {(sig.get('reasons') or {}).get('vwap_dev_pct', 0):.2f}%)",
                        )
                    )

            # --------------------------------------------------------------
            # 5. Tail-Buy Entry Leg (14:35 ~ 14:52, max 1 tail trade/day)
            # --------------------------------------------------------------
            if "14:35" <= hhmm <= "14:52":
                already_tail_today = any(
                    int(p.get("tail_shares") or 0) > 0 and (p.get("tail_entry_date") or "") == today
                    for p in positions.values()
                )
                if not already_tail_today:
                    tail_sigs = [
                        s for s in (eval_res.get("signals") or [])
                        if s.get("signal_type") == "tail_buy" and s.get("cost_pass")
                    ]
                    if tail_sigs:
                        best = tail_sigs[0]
                        sym = best["symbol"]
                        asset = wl_map.get(sym)
                        if asset:
                            px = float(best["trigger_price"])
                            fill_px = round(px * (1.0 + SLIPPAGE_RATE), 4)
                            tail_budget = min(cash * 0.85, eq_now * float(paper_settings["tail_buy_alloc_pct"]) / 100.0)
                            sh_buy = _lot_shares(tail_budget, fill_px)
                            if sh_buy >= 100:
                                is_etf = asset.get("asset_type") == "etf"
                                is_t0 = bool(asset.get("is_t0"))
                                amt = sh_buy * fill_px
                                fee = _calc_fee(amt, is_etf, False, paper_settings)
                                if amt + fee <= cash:
                                    pos = positions.get(sym)
                                    if pos is None:
                                        pos = _empty_pos(sym)
                                        positions[sym] = pos
                                    old_sh = int(pos["total_shares"])
                                    old_cost = float(pos["avg_cost"])
                                    new_sh = old_sh + sh_buy
                                    pos["avg_cost"] = round(((old_sh * old_cost) + amt + fee) / new_sh, 4)
                                    pos["total_shares"] = new_sh
                                    if is_t0:
                                        pos["available_shares"] = int(pos["available_shares"]) + sh_buy
                                    pos["tail_shares"] = int(pos.get("tail_shares") or 0) + sh_buy
                                    pos["tail_entry_price"] = fill_px
                                    pos["tail_entry_date"] = today
                                    pos["tail_tp_price"] = float(best.get("target_price") or round(fill_px * (1.0 + float(paper_settings["tail_tp_pct"]) / 100.0), 4))
                                    pos["tail_sl_price"] = float(best.get("stop_price") or round(fill_px * (1.0 + float(paper_settings["tail_sl_pct"]) / 100.0), 4))
                                    pos["updated_at"] = now_str
                                    cash -= amt + fee
                                    _save_position(conn, pos)
                                    executed.append(
                                        _insert_paper_trade(
                                            conn, today, now_str, sym, asset.get("name", sym), "tail_buy", "tail_buy",
                                            sh_buy, fill_px, None, fee, 0.0, None, ver,
                                            f"尾盘超跌低吸 (当日 {(best.get('reasons') or {}).get('pct_chg', 0):.2f}%)",
                                        )
                                    )

            acct["cash"] = round(cash, 2)
            conn.execute(
                """
                UPDATE paper_account SET
                    cash = ?, last_rebalance_date = ?, last_regime_tilt = ?, updated_at = ?
                WHERE id = 1
                """,
                (acct["cash"], acct.get("last_rebalance_date", ""), acct.get("last_regime_tilt", ""), now_str),
            )
            nav_row = _record_nav_snapshot(conn, acct, positions, quotes, today, now_str, reg["tilt_mode"], db_path=db_path)

        return {
            "ok": True,
            "trade_date": today,
            "executed_count": len(executed),
            "executed": executed,
            "nav": nav_row,
            "tilt_mode": reg["tilt_mode"],
        }


# ---------------------------------------------------------------------------
# Dual-Horizon Stability Scoring & Guardrailed Self-Optimizer
# ---------------------------------------------------------------------------
def evaluate_params_stability(
    params: dict[str, Any],
    base_settings: dict[str, Any],
    db_path: Path | str | None = None,
) -> dict[str, Any]:
    """Score a parameter set on BOTH 3Y full-cycle and 1Y recent-cycle backtests (stability-first)."""
    norm = _normalize_params(params)
    csi = db.get_daily_bars(BENCHMARK_SYMBOL, limit=2, db_path=db_path)
    last_bar_date = csi[-1]["date"] if csi else ""
    sim_cfg = dict(DEFAULT_SETTINGS)
    sim_cfg.update(base_settings or {})
    for k, spec in PAPER_PARAM_GUARDRAILS.items():
        if spec.get("sync_main"):
            sim_cfg[k] = norm[k]

    wl_sig = ",".join(
        f"{a['symbol']}:{a.get('target_weight_def', 0)}:{a.get('target_weight_off', 0)}:{a.get('tail_buy_enabled', 0)}"
        for a in db.get_watchlist(enabled_only=True, db_path=db_path)
    )
    cache_key = (str(db_path or "default"), last_bar_date + "|" + wl_sig, json.dumps(sim_cfg, sort_keys=True))
    if cache_key in _EVAL_CACHE:
        return _EVAL_CACHE[cache_key]

    bt3 = backtest_mod.run_backtest("3y", settings=sim_cfg, db_path=db_path)
    bt1 = backtest_mod.run_backtest("1y", settings=sim_cfg, db_path=db_path)
    if not bt3.get("ok") or not bt1.get("ok"):
        return {"ok": False, "error": bt3.get("error") or bt1.get("error") or "历史数据不足", "stability_score": 0.0}

    c3 = bt3["summary"]["combo"]
    b3 = bt3["summary"]["base_only"]
    m3 = bt3["summary"]["csi300"]
    c1 = bt1["summary"]["combo"]
    t3 = bt3["tail_stats"]
    t1 = bt1["tail_stats"]
    yearly = bt3.get("yearly") or []
    pos_years = sum(1 for y in yearly if float(y.get("combo_pct", 0.0)) > 0)
    pos_ratio = (pos_years / len(yearly)) if yearly else 0.0

    # Stability-first composite score: prioritizes Sharpe, drawdown control, and cross-year positivity
    pf_capped = min(float(t3.get("profit_factor", 0.0)), 4.0)
    score = (
        float(c3["sharpe"]) * 40.0
        + float(c1["sharpe"]) * 25.0
        - abs(float(c3["max_drawdown_pct"])) * 1.8
        - abs(float(c1["max_drawdown_pct"])) * 1.2
        + min(float(c3["annualized_pct"]), 40.0) * 0.45
        + pf_capped * 3.0
        + pos_ratio * 15.0
    )

    out = {
        "ok": True,
        "stability_score": round(score, 2),
        "sharpe_3y": float(c3["sharpe"]),
        "sharpe_1y": float(c1["sharpe"]),
        "return_3y": float(c3["total_return_pct"]),
        "ann_3y": float(c3["annualized_pct"]),
        "max_dd_3y": float(c3["max_drawdown_pct"]),
        "return_1y": float(c1["total_return_pct"]),
        "max_dd_1y": float(c1["max_drawdown_pct"]),
        "base_return_3y": float(b3["total_return_pct"]),
        "csi_return_3y": float(m3["total_return_pct"]),
        "csi_dd_3y": float(m3["max_drawdown_pct"]),
        "switches_3y": int(bt3.get("switches", 0)),
        "tail_trades_3y": int(t3.get("trade_count", 0)),
        "tail_win_rate_3y": float(t3.get("win_rate_pct", 0.0)),
        "tail_pf_3y": float(t3.get("profit_factor", 0.0)),
        "tail_trades_1y": int(t1.get("trade_count", 0)),
        "tail_win_rate_1y": float(t1.get("win_rate_pct", 0.0)),
        "pos_years": pos_years,
        "total_years": len(yearly),
        "yearly": yearly,
    }
    if len(_EVAL_CACHE) > 128:
        _EVAL_CACHE.clear()
    _EVAL_CACHE[cache_key] = out
    return out


def _compute_live_sub_stats(trades: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    tags = ("base_rebalance", "intraday_t", "tail_buy")
    stats: dict[str, dict[str, Any]] = {}
    for tag in tags:
        ts = [t for t in trades if t["strategy_tag"] == tag]
        closed = [t for t in ts if t.get("pnl_pct") is not None]
        wins = [t for t in closed if float(t["realized_pnl"]) > 0]
        losses = [t for t in closed if float(t["realized_pnl"]) <= 0]
        gross_win = sum(float(t["realized_pnl"]) for t in wins)
        gross_loss = abs(sum(float(t["realized_pnl"]) for t in losses))
        stats[tag] = {
            "total_orders": len(ts),
            "closed_trades": len(closed),
            "wins": len(wins),
            "win_rate_pct": round(len(wins) / len(closed) * 100.0, 1) if closed else None,
            "realized_pnl": round(sum(float(t["realized_pnl"]) for t in closed), 2),
            "avg_pnl_pct": round(sum(float(t["pnl_pct"]) for t in closed) / len(closed), 3) if closed else None,
            "profit_factor": round(gross_win / gross_loss, 2) if gross_loss > 0 else (99.0 if gross_win > 0 else None),
            "total_fee": round(sum(float(t["fee"]) for t in ts), 2),
        }
    return stats


def run_guardrailed_optimization(
    trigger: str = "manual",
    now_dt: datetime | None = None,
    db_path: Path | str | None = None,
) -> dict[str, Any]:
    """Run one guardrailed small-step optimization cycle (max 1 param x 1 step, dual-horizon verified)."""
    with _PAPER_LOCK:
        acct = ensure_paper_account(db_path=db_path)
        now = now_dt or datetime.now()
        today = now.strftime("%Y-%m-%d")
        now_str = now.strftime("%Y-%m-%d %H:%M:%S")
        base_settings = db.get_settings(db_path=db_path)
        cur_params = dict(acct["params"])
        cur_ver = int(acct["strategy_version"])

        cur_eval = evaluate_params_stability(cur_params, base_settings, db_path=db_path)
        if not cur_eval.get("ok"):
            return {"ok": False, "error": cur_eval.get("error", "回测数据不足，无法执行护栏优化")}

        with db.get_conn(db_path) as conn:
            trades = [dict(r) for r in conn.execute("SELECT * FROM paper_trades ORDER BY id DESC LIMIT 300").fetchall()]
            navs = [dict(r) for r in conn.execute("SELECT * FROM paper_nav_history ORDER BY trade_date ASC").fetchall()]
        sub_stats = _compute_live_sub_stats(trades)

        # 1) Check live-only telemetry guardrails first (intraday T threshold & rebalance drift)
        live_candidate: dict[str, Any] | None = None
        t_stat = sub_stats["intraday_t"]
        if t_stat["closed_trades"] >= 4 and (t_stat["win_rate_pct"] or 0.0) < 50.0:
            nxt = _clamp_param("t_thresh_scale", cur_params["t_thresh_scale"] + PAPER_PARAM_GUARDRAILS["t_thresh_scale"]["step"])
            if nxt != cur_params["t_thresh_scale"]:
                live_candidate = {
                    "key": "t_thresh_scale",
                    "old": cur_params["t_thresh_scale"],
                    "new": nxt,
                    "rationale": f"实测日内正T近期胜率偏低 ({t_stat['win_rate_pct']}% / {t_stat['closed_trades']}笔)，在护栏内小幅收紧 VWAP 偏离门槛 ({cur_params['t_thresh_scale']} -> {nxt}) 以减少假突破。",
                    "after_eval": cur_eval,
                }
        elif t_stat["closed_trades"] >= 6 and (t_stat["win_rate_pct"] or 0.0) >= 72.0 and float(t_stat["realized_pnl"]) > 0:
            nxt = _clamp_param("t_thresh_scale", cur_params["t_thresh_scale"] - PAPER_PARAM_GUARDRAILS["t_thresh_scale"]["step"])
            if nxt != cur_params["t_thresh_scale"]:
                live_candidate = {
                    "key": "t_thresh_scale",
                    "old": cur_params["t_thresh_scale"],
                    "new": nxt,
                    "rationale": f"实测日内正T胜率稳定 ({t_stat['win_rate_pct']}% / {t_stat['closed_trades']}笔)，小步放宽阈值系数 ({cur_params['t_thresh_scale']} -> {nxt}) 捕捉更多低波机会。",
                    "after_eval": cur_eval,
                }

        # Check excessive rebalance churn from live trades
        b_stat = sub_stats["base_rebalance"]
        fee_drag_pct = (b_stat["total_fee"] / max(1.0, float(acct["initial_capital"]))) * 100.0
        if live_candidate is None and b_stat["total_orders"] >= 12 and fee_drag_pct >= 0.35:
            nxt = _clamp_param("rebalance_drift_pct", cur_params["rebalance_drift_pct"] + PAPER_PARAM_GUARDRAILS["rebalance_drift_pct"]["step"])
            if nxt != cur_params["rebalance_drift_pct"]:
                live_candidate = {
                    "key": "rebalance_drift_pct",
                    "old": cur_params["rebalance_drift_pct"],
                    "new": nxt,
                    "rationale": f"实测底仓调仓费用磨损偏高 ({fee_drag_pct:.2f}%)，小幅放宽再平衡偏离阈值 ({cur_params['rebalance_drift_pct']}% -> {nxt}%) 降低换手损耗。",
                    "after_eval": cur_eval,
                }

        # 2) Dual-horizon backtest 1-step neighbor search across core strategy parameters
        bt_keys = [k for k, spec in PAPER_PARAM_GUARDRAILS.items() if spec.get("sync_main")]
        best_bt: dict[str, Any] | None = None
        cur_dd_live = min([0.0] + [float(n.get("drawdown_pct", 0.0)) for n in navs])
        min_gain = 0.35

        for key in bt_keys:
            spec = PAPER_PARAM_GUARDRAILS[key]
            old_v = cur_params[key]
            for direction in (-1, 1):
                cand_v = _clamp_param(key, float(old_v) + direction * float(spec["step"]))
                if cand_v == old_v:
                    continue
                # If live drawdown is elevated (>6%), forbid lowering cash reserve
                if key == "cash_reserve_pct" and cur_dd_live <= -6.0 and cand_v < old_v:
                    continue
                cand_params = dict(cur_params)
                cand_params[key] = cand_v
                ev = evaluate_params_stability(cand_params, base_settings, db_path=db_path)
                if not ev.get("ok"):
                    continue

                # Hard anti-degradation guardrails
                gain = ev["stability_score"] - cur_eval["stability_score"]
                if gain < min_gain:
                    continue
                if abs(ev["max_dd_3y"]) > abs(cur_eval["max_dd_3y"]) + 0.5:
                    continue
                if ev["sharpe_3y"] < cur_eval["sharpe_3y"] - 0.02:
                    continue
                if ev["pos_years"] < cur_eval["pos_years"]:
                    continue

                if best_bt is None or gain > best_bt["gain"]:
                    best_bt = {
                        "key": key,
                        "old": old_v,
                        "new": cand_v,
                        "gain": round(gain, 2),
                        "after_eval": ev,
                        "rationale": (
                            f"双周期稳定性护栏校验通过：将「{spec['label']}」由 {old_v} 微调为 {cand_v}，"
                            f"综合稳定分 {cur_eval['stability_score']:.2f} -> {ev['stability_score']:.2f} (+{gain:.2f})，"
                            f"3年夏普 {cur_eval['sharpe_3y']:.2f} -> {ev['sharpe_3y']:.2f}，"
                            f"最大回撤 {cur_eval['max_dd_3y']:.2f}% -> {ev['max_dd_3y']:.2f}%。"
                        ),
                    }

        chosen = live_candidate or best_bt
        action_tag = ("auto_tune" if trigger == "auto_postmarket" else "manual_tune") if chosen else "hold_steady"

        with db.get_conn(db_path) as conn:
            if chosen:
                new_params = dict(cur_params)
                new_params[chosen["key"]] = chosen["new"]
                new_ver = cur_ver + 1
                validation = {
                    "trigger": trigger,
                    "before": {
                        "stability_score": cur_eval["stability_score"],
                        "sharpe_3y": cur_eval["sharpe_3y"],
                        "max_dd_3y": cur_eval["max_dd_3y"],
                        "return_3y": cur_eval["return_3y"],
                    },
                    "after": {
                        "stability_score": chosen["after_eval"]["stability_score"],
                        "sharpe_3y": chosen["after_eval"]["sharpe_3y"],
                        "max_dd_3y": chosen["after_eval"]["max_dd_3y"],
                        "return_3y": chosen["after_eval"]["return_3y"],
                    },
                }
                conn.execute(
                    """
                    UPDATE paper_account SET
                        strategy_version = ?, params_json = ?, last_opt_date = ?, updated_at = ?
                    WHERE id = 1
                    """,
                    (new_ver, json.dumps(new_params, ensure_ascii=False), today, now_str),
                )
                conn.execute(
                    """
                    INSERT INTO paper_opt_logs(
                        created_at, trade_date, from_version, to_version, action,
                        param_key, old_value_json, new_value_json,
                        before_params_json, after_params_json, rationale, validation_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        now_str, today, cur_ver, new_ver, action_tag,
                        chosen["key"],
                        json.dumps(chosen["old"], ensure_ascii=False),
                        json.dumps(chosen["new"], ensure_ascii=False),
                        json.dumps(cur_params, ensure_ascii=False),
                        json.dumps(new_params, ensure_ascii=False),
                        chosen["rationale"],
                        json.dumps(validation, ensure_ascii=False),
                    ),
                )
                return {
                    "ok": True,
                    "changed": True,
                    "from_version": cur_ver,
                    "to_version": new_ver,
                    "param_key": chosen["key"],
                    "old_value": chosen["old"],
                    "new_value": chosen["new"],
                    "rationale": chosen["rationale"],
                    "validation": validation,
                }
            else:
                rationale = (
                    f"保持稳态 (v{cur_ver})：遍历全部受控参数的单步微调，均未在 3年+1年双周期护栏下实现 "
                    f">= +{min_gain:.2f} 的无劣化稳定性提升（当前稳定分 {cur_eval['stability_score']:.2f}，"
                    f"3年夏普 {cur_eval['sharpe_3y']:.2f}，最大回撤 {cur_eval['max_dd_3y']:.2f}%）。"
                )
                validation = {
                    "trigger": trigger,
                    "before": {
                        "stability_score": cur_eval["stability_score"],
                        "sharpe_3y": cur_eval["sharpe_3y"],
                        "max_dd_3y": cur_eval["max_dd_3y"],
                        "return_3y": cur_eval["return_3y"],
                    },
                    "after": {
                        "stability_score": cur_eval["stability_score"],
                        "sharpe_3y": cur_eval["sharpe_3y"],
                        "max_dd_3y": cur_eval["max_dd_3y"],
                        "return_3y": cur_eval["return_3y"],
                    },
                }
                conn.execute("UPDATE paper_account SET last_opt_date = ?, updated_at = ? WHERE id = 1", (today, now_str))
                conn.execute(
                    """
                    INSERT INTO paper_opt_logs(
                        created_at, trade_date, from_version, to_version, action,
                        param_key, old_value_json, new_value_json,
                        before_params_json, after_params_json, rationale, validation_json
                    ) VALUES (?, ?, ?, ?, 'hold_steady', '', '', '', ?, ?, ?, ?)
                    """,
                    (
                        now_str, today, cur_ver, cur_ver,
                        json.dumps(cur_params, ensure_ascii=False),
                        json.dumps(cur_params, ensure_ascii=False),
                        rationale,
                        json.dumps(validation, ensure_ascii=False),
                    ),
                )
                return {
                    "ok": True,
                    "changed": False,
                    "from_version": cur_ver,
                    "to_version": cur_ver,
                    "rationale": rationale,
                    "validation": validation,
                }


def rollback_paper_version(log_id: int, db_path: Path | str | None = None) -> dict[str, Any]:
    """Rollback paper strategy parameters to the snapshot stored before a given optimization log."""
    with _PAPER_LOCK:
        acct = ensure_paper_account(db_path=db_path)
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        today = now_str[:10]
        with db.get_conn(db_path) as conn:
            row = conn.execute("SELECT * FROM paper_opt_logs WHERE id = ?", (int(log_id),)).fetchone()
            if row is None:
                raise ValueError(f"未找到优化记录 #{log_id}")
            target_params = _normalize_params(json.loads(row["before_params_json"] or "{}"))
            cur_params = dict(acct["params"])
            cur_ver = int(acct["strategy_version"])
            new_ver = cur_ver + 1
            rationale = f"手动回滚至日志 #{log_id}（v{row['from_version']}）变更前的参数快照。"
            conn.execute(
                "UPDATE paper_account SET strategy_version = ?, params_json = ?, updated_at = ? WHERE id = 1",
                (new_ver, json.dumps(target_params, ensure_ascii=False), now_str),
            )
            conn.execute(
                """
                INSERT INTO paper_opt_logs(
                    created_at, trade_date, from_version, to_version, action,
                    param_key, old_value_json, new_value_json,
                    before_params_json, after_params_json, rationale, validation_json
                ) VALUES (?, ?, ?, ?, 'rollback', '', '', '', ?, ?, ?, '{}')
                """,
                (
                    now_str, today, cur_ver, new_ver,
                    json.dumps(cur_params, ensure_ascii=False),
                    json.dumps(target_params, ensure_ascii=False),
                    rationale,
                ),
            )
        return {"ok": True, "from_version": cur_ver, "to_version": new_ver, "params": target_params, "rationale": rationale}


def sync_paper_params_to_main(db_path: Path | str | None = None) -> dict[str, Any]:
    """Copy whitelisted strategy parameters from paper account into main app_settings (never touches cash/tokens)."""
    with _PAPER_LOCK:
        acct = ensure_paper_account(db_path=db_path)
        updates = {k: acct["params"][k] for k, spec in PAPER_PARAM_GUARDRAILS.items() if spec.get("sync_main")}
        saved = db.update_settings(updates, db_path=db_path)
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        today = now_str[:10]
        cur_ver = int(acct["strategy_version"])
        with db.get_conn(db_path) as conn:
            conn.execute(
                """
                INSERT INTO paper_opt_logs(
                    created_at, trade_date, from_version, to_version, action,
                    param_key, old_value_json, new_value_json,
                    before_params_json, after_params_json, rationale, validation_json
                ) VALUES (?, ?, ?, ?, 'sync_to_main', '', '', '', ?, ?, ?, '{}')
                """,
                (
                    now_str, today, cur_ver, cur_ver,
                    json.dumps(acct["params"], ensure_ascii=False),
                    json.dumps(acct["params"], ensure_ascii=False),
                    f"已将模拟盘 v{cur_ver} 的 {len(updates)} 项策略风控参数同步至主策略设置（不影响实盘资金与微信配置）。",
                ),
            )
        return {"ok": True, "synced_keys": list(updates.keys()), "synced_values": updates, "settings": saved}


# ---------------------------------------------------------------------------
# Strategy Diagnostics & Full Paper-Lab Dashboard Payload
# ---------------------------------------------------------------------------
def build_paper_overview(
    quotes: dict[str, dict[str, Any]],
    three_layers: dict[str, Any],
    base_settings: dict[str, Any] | None = None,
    db_path: Path | str | None = None,
) -> dict[str, Any]:
    """Assemble full Paper Lab overview: account, holdings, NAV curves, diagnostics, strengths/weaknesses, logs."""
    acct = ensure_paper_account(db_path=db_path)
    cfg_base = base_settings or db.get_settings(db_path=db_path)
    watchlist = db.get_watchlist(enabled_only=True, db_path=db_path)
    wl_map = {a["symbol"]: a for a in watchlist}
    positions = get_paper_positions_map(db_path=db_path)

    holdings: list[dict[str, Any]] = []
    market_val = 0.0
    total_cost_val = 0.0
    total_t_profit = 0.0
    mod_vals = {"defense": 0.0, "cross_asset": 0.0, "offense": 0.0}

    for sym, pos in positions.items():
        sh = int(pos["total_shares"])
        if sh <= 0:
            continue
        asset = wl_map.get(sym, {"name": sym, "module": "offense", "asset_type": "etf", "is_t0": 0})
        px = _get_asset_price(sym, quotes, db_path=db_path) or float(pos["avg_cost"])
        q = quotes.get(sym) or {}
        mv = px * sh
        cv = float(pos["avg_cost"]) * sh
        pnl = mv - cv
        pnl_pct = round(pnl / cv * 100.0, 2) if cv > 0 else 0.0
        market_val += mv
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
                "asset_type": asset.get("asset_type", "etf"),
                "is_t0": bool(asset.get("is_t0")),
                "total_shares": sh,
                "available_shares": int(pos["available_shares"]),
                "avg_cost": round(float(pos["avg_cost"]), 4),
                "cur_price": round(px, 4),
                "pct_chg": float(q.get("pct_chg", 0.0)),
                "market_value": round(mv, 2),
                "unrealized_pnl": round(pnl, 2),
                "unrealized_pnl_pct": pnl_pct,
                "t_profit_cum": round(float(pos.get("t_profit_cum", 0.0)), 2),
                "open_t_shares": int(pos.get("open_t_shares") or 0),
                "open_t_buy_price": pos.get("open_t_buy_price"),
                "open_t_target_price": pos.get("open_t_target_price"),
                "open_t_stop_price": pos.get("open_t_stop_price"),
                "tail_shares": int(pos.get("tail_shares") or 0),
                "tail_entry_price": pos.get("tail_entry_price"),
                "tail_entry_date": pos.get("tail_entry_date"),
                "tail_tp_price": pos.get("tail_tp_price"),
                "tail_sl_price": pos.get("tail_sl_price"),
            }
        )

    cash = float(acct["cash"])
    total_equity = market_val + cash
    init_cap = max(1.0, float(acct["initial_capital"]))
    total_return_pct = round((total_equity - init_cap) / init_cap * 100.0, 2)

    paper_settings = _effective_paper_settings(cfg_base, acct, total_equity=total_equity)
    paper_wl = _scaled_watchlist(watchlist, float(acct["params"]["t_thresh_scale"]))
    csi_bars = db.get_daily_bars(BENCHMARK_SYMBOL, limit=300, db_path=db_path)
    reg = regime_mod.evaluate_regime(three_layers or {}, csi_bars, paper_wl, paper_settings)

    for h in holdings:
        h["actual_weight_pct"] = round(h["market_value"] / total_equity * 100.0, 2) if total_equity > 0 else 0.0
        h["target_weight_pct"] = reg.get("asset_targets", {}).get(h["symbol"], 0.0)

    with db.get_conn(db_path) as conn:
        trades = [dict(r) for r in conn.execute("SELECT * FROM paper_trades ORDER BY id DESC LIMIT 100").fetchall()]
        nav_rows = [dict(r) for r in conn.execute("SELECT * FROM paper_nav_history ORDER BY trade_date ASC").fetchall()]
        opt_logs_raw = [dict(r) for r in conn.execute("SELECT * FROM paper_opt_logs ORDER BY id DESC LIMIT 30").fetchall()]

    opt_logs = []
    for row in opt_logs_raw:
        item = dict(row)
        try:
            item["validation"] = json.loads(item.get("validation_json") or "{}")
        except Exception:
            item["validation"] = {}
        try:
            item["before_params"] = json.loads(item.get("before_params_json") or "{}")
            item["after_params"] = json.loads(item.get("after_params_json") or "{}")
        except Exception:
            item["before_params"] = {}
            item["after_params"] = {}
        opt_logs.append(item)

    sub_stats = _compute_live_sub_stats(trades)
    total_fees = round(sum(float(t["fee"]) for t in trades), 2)
    total_realized = round(sum(float(t["realized_pnl"]) for t in trades if t.get("pnl_pct") is not None), 2)
    live_navs = [float(r["nav"]) for r in nav_rows] or [round(total_equity / init_cap, 4)]
    live_dd = ind_mod.max_drawdown(live_navs)
    bench_ret_pct = round((float(nav_rows[-1]["benchmark_nav"]) - 1.0) * 100.0, 2) if nav_rows else 0.0
    excess_ret_pct = round(total_return_pct - bench_ret_pct, 2)

    # Evaluate current paper params vs original v1 baseline for honest diagnostics
    cur_eval = evaluate_params_stability(acct["params"], cfg_base, db_path=db_path)
    base_eval = evaluate_params_stability(DEFAULT_PAPER_PARAMS, cfg_base, db_path=db_path)

    strengths, weaknesses, opt_outlook = _build_strategy_diagnosis(
        acct=acct,
        cur_eval=cur_eval,
        base_eval=base_eval,
        sub_stats=sub_stats,
        cfg_base=cfg_base,
        total_fees=total_fees,
        live_dd=live_dd,
        live_days=len(nav_rows),
        reg=reg,
    )

    # Parameter guardrail table with current vs baseline values
    param_rows = []
    for k, spec in PAPER_PARAM_GUARDRAILS.items():
        param_rows.append(
            {
                "key": k,
                "label": spec["label"],
                "desc": spec["desc"],
                "current": acct["params"][k],
                "baseline": spec["default"],
                "min": spec["min"],
                "max": spec["max"],
                "step": spec["step"],
                "sync_main": bool(spec["sync_main"]),
                "changed": acct["params"][k] != spec["default"],
            }
        )

    return {
        "account": {
            "enabled": acct["enabled"],
            "auto_optimize": acct["auto_optimize"],
            "initial_capital": round(init_cap, 2),
            "total_equity": round(total_equity, 2),
            "market_value": round(market_val, 2),
            "cash": round(cash, 2),
            "invested_pct": round(market_val / total_equity * 100.0, 1) if total_equity > 0 else 0.0,
            "cash_pct": round(cash / total_equity * 100.0, 1) if total_equity > 0 else 100.0,
            "total_return_pct": total_return_pct,
            "benchmark_return_pct": bench_ret_pct,
            "excess_return_pct": excess_ret_pct,
            "unrealized_pnl": round(market_val - total_cost_val, 2),
            "realized_pnl": total_realized,
            "total_t_profit": round(total_t_profit, 2),
            "total_fees": total_fees,
            "live_max_dd_pct": live_dd,
            "strategy_version": int(acct["strategy_version"]),
            "last_rebalance_date": acct.get("last_rebalance_date") or "",
            "last_opt_date": acct.get("last_opt_date") or "",
            "tilt_mode": reg["tilt_mode"],
            "tilt_label": reg["tilt_label"],
            "trading_days": len(nav_rows),
        },
        "holdings": sorted(holdings, key=lambda x: x["market_value"], reverse=True),
        "trades": trades[:40],
        "nav_history": {
            "dates": [r["trade_date"] for r in nav_rows],
            "paper_nav": [r["nav"] for r in nav_rows],
            "benchmark_nav": [r["benchmark_nav"] for r in nav_rows],
            "drawdown_pct": [r["drawdown_pct"] for r in nav_rows],
        },
        "sub_stats": sub_stats,
        "evaluation": cur_eval,
        "baseline_evaluation": base_eval,
        "diagnosis": {
            "strengths": strengths,
            "weaknesses": weaknesses,
            "outlook": opt_outlook,
        },
        "params": param_rows,
        "opt_logs": opt_logs,
    }


def _build_strategy_diagnosis(
    acct: dict[str, Any],
    cur_eval: dict[str, Any],
    base_eval: dict[str, Any],
    sub_stats: dict[str, dict[str, Any]],
    cfg_base: dict[str, Any],
    total_fees: float,
    live_dd: float,
    live_days: int,
    reg: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str]:
    """Generate honest, data-backed strengths, weaknesses, and next-step optimization outlook."""
    strengths: list[dict[str, Any]] = []
    weaknesses: list[dict[str, Any]] = []
    params = acct["params"]

    if cur_eval.get("ok"):
        dd_edge = round(abs(cur_eval["csi_dd_3y"]) - abs(cur_eval["max_dd_3y"]), 2)
        if dd_edge > 0:
            strengths.append(
                {
                    "tag": "回撤控制",
                    "title": f"跨周期回撤显著优于基准（最大回撤 {cur_eval['max_dd_3y']:.2f}% vs 基准 {cur_eval['csi_dd_3y']:.2f}%）",
                    "evidence": f"四模块负相关分散 + {params['cash_reserve_pct']:.1f}% 现金垫在近 3 年少回撤 {dd_edge:.2f}%，夏普比率 {cur_eval['sharpe_3y']:.2f}。",
                }
            )
        if cur_eval["total_years"] > 0 and cur_eval["pos_years"] == cur_eval["total_years"]:
            strengths.append(
                {
                    "tag": "跨牛熊稳定",
                    "title": f"近 {cur_eval['total_years']} 个自然年全部正收益",
                    "evidence": f"完整方案 3 年累计 +{cur_eval['return_3y']:.2f}%（年化 {cur_eval['ann_3y']:.2f}%），远超基准 +{cur_eval['csi_return_3y']:.2f}%，风格切换仅 {cur_eval['switches_3y']} 次。",
                }
            )
        if cur_eval["tail_trades_3y"] > 0 and cur_eval["tail_pf_3y"] >= 1.5:
            strengths.append(
                {
                    "tag": "尾盘增厚",
                    "title": f"尾盘均值回归子策略盈亏比优秀（PF {cur_eval['tail_pf_3y']:.2f}，胜率 {cur_eval['tail_win_rate_3y']:.1f}%）",
                    "evidence": f"3 年累计触发 {cur_eval['tail_trades_3y']} 笔，仅用闲置缓冲资金博弈次日修复，在不增加主仓波动前提下增厚组合收益。",
                }
            )
        if base_eval.get("ok") and acct["strategy_version"] > 1:
            delta_s = round(cur_eval["stability_score"] - base_eval["stability_score"], 2)
            if delta_s > 0:
                strengths.append(
                    {
                        "tag": "护栏演化",
                        "title": f"模拟盘演化版 (v{acct['strategy_version']}) 稳定分高于原版 (+{delta_s:.2f})",
                        "evidence": f"综合稳定分 {base_eval['stability_score']:.2f} -> {cur_eval['stability_score']:.2f}，且未劣化 3 年回撤与年度正收益约束。",
                    }
                )

        # Honest structural weaknesses
        weaknesses.append(
            {
                "severity": "medium",
                "title": f"趋势切换存在 {params['regime_confirm_days']} 日滞后，V 型急涨初期易踏空",
                "evidence": f"当前采用连续 {params['regime_confirm_days']} 日确认均线方向才切换进攻/防守倾斜，能过滤震荡假信号，但在突发 V 型反转头 2~3 天仓位偏保守。",
                "action_hint": "护栏允许在 2~5 天之间按双周期夏普与回撤自动微调，不建议降到 1 天防频繁打脸。",
            }
        )
        if float(params["cash_reserve_pct"]) >= 30.0:
            weaknesses.append(
                {
                    "severity": "low",
                    "title": f"常备 {params['cash_reserve_pct']:.1f}% 现金垫在单边强牛市中会拖累弹性",
                    "evidence": "高现金垫换来了更低回撤和随时低吸的弹药，但在持续单边上行阶段跑输满仓进攻组合。",
                    "action_hint": "保持稳定性优先；仅当双周期夏普提升且回撤不劣化时，优化器才会按 2.5% 步长微调现金比例。",
                }
            )
        if cur_eval["tail_trades_1y"] < 6:
            weaknesses.append(
                {
                    "severity": "medium",
                    "title": f"尾盘低吸触发偏稀疏（近 1 年仅 {cur_eval['tail_trades_1y']} 笔）",
                    "evidence": f"当前筛选要求站稳 MA60 且当日跌幅落入 [{cfg_base.get('tail_drop_min_pct', -3.5)}%, {params['tail_drop_max_pct']}%]，低波标的触发频率偏低。",
                    "action_hint": "优化器会结合 1 年/3 年胜率在 [-1.8%, -0.8%] 护栏内寻找频率与胜率平衡点。",
                }
            )

    # Live paper execution diagnostics
    if float(cfg_base.get("etf_min_commission", 5.0)) >= 5.0:
        weaknesses.append(
            {
                "severity": "medium",
                "title": "非免五佣金（最低 5 元/笔）会抬高小额日内正T门槛",
                "evidence": f"当前设置 ETF 最低佣金 ¥{cfg_base.get('etf_min_commission', 5.0)}，小金额做T时双边摩擦成本易触发 {params['min_edge_cost_ratio']}x 防火墙拦截。",
                "action_hint": f"当前模拟盘初始资金 ¥{float(acct['initial_capital']):,.0f}，已按真实小资金佣金摩擦测算；若实盘券商已开通免五，请在设置页将最低佣金改为 0。",
            }
        )

    t_stat = sub_stats["intraday_t"]
    if t_stat["closed_trades"] > 0:
        if (t_stat["win_rate_pct"] or 0.0) >= 60.0 and t_stat["realized_pnl"] >= 0:
            strengths.append(
                {
                    "tag": "实测正T",
                    "title": f"模拟盘日内正T实测有效（胜率 {t_stat['win_rate_pct']}%，净增厚 ¥{t_stat['realized_pnl']:+.2f}）",
                    "evidence": f"已完成 {t_stat['closed_trades']} 笔完整低买高卖闭环，均经过 2 bps 滑点与实时佣金扣除。",
                }
            )
        else:
            weaknesses.append(
                {
                    "severity": "high",
                    "title": f"模拟盘日内正T实测承压（胜率 {t_stat['win_rate_pct']}%，净盈亏 ¥{t_stat['realized_pnl']:+.2f}）",
                    "evidence": f"已完成 {t_stat['closed_trades']} 笔，存在盘中二次探底或 14:45 强制平出导致的磨损。",
                    "action_hint": "积累满 4 笔后，护栏优化器将自动小幅收紧 t_thresh_scale（要求更深 VWAP 偏离再介入）。",
                }
            )

    if live_dd <= -6.0:
        weaknesses.append(
            {
                "severity": "high",
                "title": f"模拟盘实测回撤达到 {live_dd:.2f}%，触发风控关注线",
                "evidence": f"当前总费用磨损 ¥{total_fees:.2f}，系统已开启回撤保护：禁止优化器降低现金保底比例。",
                "action_hint": "收盘后优化器将优先检验是否需提高现金垫或延长均线确认天数。",
            }
        )

    if live_days < 3:
        outlook = (
            f"模拟盘已启动（当前版本 v{acct['strategy_version']}，策略基调：{reg['tilt_mode']}），"
            f"盘中自动按现有规则与 2 bps 滑点执行并记账；每日 15:15 收盘同步日线后自动执行一轮护栏优化（单次最多微调 1 项参数 1 小步，绝不盘中乱改）。"
        )
    else:
        outlook = (
            f"已持续运行 {live_days} 个交易日（v{acct['strategy_version']}），"
            f"累计模拟费用 ¥{total_fees:.2f}、实测最大回撤 {live_dd:.2f}%；"
            f"下一轮盘后优化将继续结合实测胜率与 3年/1年双周期回测守住不劣化底线。"
        )
    return strengths, weaknesses, outlook
