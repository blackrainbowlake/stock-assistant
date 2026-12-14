"""FastAPI web server & REST API for ashare-t-assistant."""

from __future__ import annotations

from collections import defaultdict
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app.config import BENCHMARK_SYMBOL, MODULES
from app import db, market_radar_bridge, paper_trader, portfolio
from app.notifiers.wechat import (
    NotificationDispatcher,
    format_premarket_brief,
    format_tail_decision_pack,
)
from app.providers import get_provider
from app.scheduler import MonitorEngine
from app.strategy import backtest as backtest_mod
from app.strategy import indicators as ind_mod
from app.strategy import regime as regime_mod
from app.strategy import signals as signals_mod

STATIC_DIR = Path(__file__).resolve().parent / "static"
engine = MonitorEngine()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    db.init_db()
    engine.start()
    try:
        yield
    finally:
        engine.stop()


app = FastAPI(title="Multi-Module Console", version="1.0.0", lifespan=lifespan)
if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


# ---------------------------------------------------------------------------
# Request Models
# ---------------------------------------------------------------------------
class PositionSetReq(BaseModel):
    symbol: str
    total_shares: int = Field(ge=0)
    avg_cost: float = Field(ge=0.0)
    available_shares: int | None = None
    t_profit_cum: float | None = None


class TradeRecordReq(BaseModel):
    action: str  # buy | sell | pos_t | rev_t | tail_buy | tail_sell
    symbol: str
    shares: int = Field(gt=0)
    price: float = Field(gt=0.0)
    sell_price: float | None = None
    trade_date: str | None = None
    note: str = ""
    signal_id: int | None = None


class SignalStatusReq(BaseModel):
    status: str  # pending | done | ignored


class WatchlistUpdateReq(BaseModel):
    symbol: str
    name: str | None = None
    asset_type: str | None = None
    board: str | None = None
    module: str | None = None
    is_t0: int | None = None
    enabled: int | None = None
    intraday_t_enabled: int | None = None
    tail_buy_enabled: int | None = None
    t_thresh_pct: float | None = None
    target_weight_def: float | None = None
    target_weight_off: float | None = None
    note: str | None = None


class SettingsUpdateReq(BaseModel):
    updates: dict[str, Any]


class BriefSendReq(BaseModel):
    kind: str = "tail"  # premarket | tail


class PaperConfigReq(BaseModel):
    enabled: bool | None = None
    auto_optimize: bool | None = None


class PaperResetReq(BaseModel):
    initial_capital: float = Field(default=30000.0, ge=5000.0, le=100000000.0)
    keep_params: bool = False


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _build_seesaw_intraday_chart(
    watchlist: list[dict[str, Any]],
    intraday_curves: dict[str, dict[str, Any]],
    quotes: dict[str, dict[str, Any]],
    db_path: Path | str | None = None,
) -> dict[str, Any]:
    """Build normalized intraday % change curves per module for the Seesaw ECharts view."""
    # Prefer live 1m points if available; otherwise fall back to persisted intraday_snapshots
    mod_by_sym = {a["symbol"]: a["module"] for a in watchlist if a.get("enabled")}
    prev_close_by_sym = {sym: q["prev_close"] for sym, q in quotes.items() if q.get("prev_close", 0) > 0}

    time_mod_vals: dict[str, dict[str, list[float]]] = defaultdict(lambda: defaultdict(list))
    trade_date = ""

    # Use 1-minute curves when present
    for sym, curve in intraday_curves.items():
        pts = curve.get("points") or []
        pc = prev_close_by_sym.get(sym)
        mod = mod_by_sym.get(sym)
        if not pts or not pc or pc <= 0 or not mod:
            continue
        if not trade_date:
            trade_date = curve.get("trade_date") or ""
        for pt in pts:
            pct = round((pt["price"] - pc) / pc * 100.0, 2)
            time_mod_vals[pt["t"]][mod].append(pct)

    # Supplement with DB snapshots for modules without 1m curves
    snap_date = trade_date or next((q.get("trade_date") for q in quotes.values() if q.get("trade_date")), date.today().isoformat())
    snaps = db.get_intraday_snapshots(snap_date, db_path=db_path)
    for s in snaps:
        mod = mod_by_sym.get(s["symbol"])
        if mod and s["ts"] not in time_mod_vals:
            time_mod_vals[s["ts"]][mod].append(float(s["pct_chg"]))

    times = sorted(time_mod_vals.keys())
    series_out: dict[str, list[float | None]] = {"defense": [], "cross_asset": [], "offense": [], "benchmark": []}
    for t in times:
        bucket = time_mod_vals[t]
        for k in series_out:
            vals = bucket.get(k)
            series_out[k].append(round(sum(vals) / len(vals), 2) if vals else None)

    return {"trade_date": snap_date, "times": times, "series": series_out}


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------
@app.get("/")
def serve_index():
    idx = STATIC_DIR / "index.html"
    if not idx.exists():
        raise HTTPException(status_code=404, detail="index.html not found")
    return FileResponse(str(idx))


@app.get("/api/dashboard")
def api_dashboard(corr_days: int = Query(default=120, ge=30, le=800)):
    db.init_db()
    settings = db.get_settings()
    watchlist = db.get_watchlist()
    bundle = engine.get_live_bundle()

    # If background thread hasn't finished initial warm-up yet, build clean local-only snapshot immediately
    quotes = bundle["quotes"]
    three_layers = bundle["three_layers"]
    if not three_layers:
        three_layers = market_radar_bridge.get_three_layer_status(
            override_db_path=settings.get("market_radar_db_override", "")
        )
    csi_bars = db.get_daily_bars(BENCHMARK_SYMBOL, limit=300)
    reg = bundle["regime"] or regime_mod.evaluate_regime(three_layers, csi_bars, watchlist, settings)
    eval_res = bundle["eval"]
    if not eval_res:
        pos_map = portfolio.get_positions_map()
        eval_res = signals_mod.evaluate_all_signals(
            watchlist=watchlist,
            quotes=quotes,
            intraday_curves=bundle["intraday"],
            positions=pos_map,
            regime=reg,
            breadth_pct=(bundle["breadth"] or {}).get("breadth_pct"),
            settings=settings,
        )

    port_summary = portfolio.build_portfolio_summary(quotes, watchlist, reg, settings)
    enabled_tradable = [a for a in watchlist if a["enabled"] and a["module"] != "benchmark"]
    corr = ind_mod.compute_correlation_matrix(enabled_tradable, lookback_days=corr_days)
    seesaw = _build_seesaw_intraday_chart(watchlist, bundle["intraday"], quotes)

    # Module live summary
    mod_live = {}
    for mod_key in ("defense", "cross_asset", "offense"):
        items = [a for a in eval_res.get("asset_board", []) if a["module"] == mod_key]
        avg_chg = round(sum(x["pct_chg"] for x in items) / len(items), 2) if items else 0.0
        avg_amp = round(sum(x["amp_pct"] for x in items) / len(items), 2) if items else 0.0
        mod_live[mod_key] = {
            **MODULES[mod_key],
            "count": len(items),
            "avg_pct_chg": avg_chg,
            "avg_amp_pct": avg_amp,
        }

    return {
        "runtime": {
            "session_phase": bundle["session_phase"],
            "last_poll_at": bundle["last_poll_at"],
            "daemon_running": bundle["daemon_running"],
            "last_error": bundle["last_error"],
        },
        "three_layers": three_layers,
        "regime": reg,
        "breadth": bundle["breadth"],
        "module_live": mod_live,
        "eval": eval_res,
        "signal_history": db.get_signals(limit=40),
        "portfolio": port_summary,
        "seesaw_chart": seesaw,
        "correlation": corr,
        "watchlist": watchlist,
        "settings": settings,
        "sync_status": db.get_all_sync_status(),
    }


@app.post("/api/refresh")
def api_refresh():
    try:
        res = engine.poll_once(fetch_intraday=True, dispatch_signals=False, save_snapshots=True)
        return {"ok": True, **res}
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.post("/api/sync_history")
def api_sync_history(include_min15: bool = False):
    settings = db.get_settings()
    provider = get_provider(settings.get("data_provider", "free_public"))
    wl = db.get_watchlist(enabled_only=True)
    syms = [a["symbol"] for a in wl]
    if BENCHMARK_SYMBOL not in syms:
        syms.insert(0, BENCHMARK_SYMBOL)
    res = provider.sync_history_to_db(syms, include_min15=include_min15)
    # Refresh in-memory strategy evaluation after sync
    try:
        engine.poll_once(fetch_intraday=False, dispatch_signals=False, save_snapshots=False)
    except Exception:
        pass
    return {"ok": len(res["failed"]) == 0, **res}


@app.get("/api/backtest")
def api_backtest(horizon: str = Query(default="3y", pattern="^(6m|1y|3y)$")):
    return backtest_mod.run_backtest(horizon=horizon)


@app.get("/api/correlation")
def api_correlation(days: int = Query(default=120, ge=30, le=800)):
    wl = [a for a in db.get_watchlist(enabled_only=True) if a["module"] != "benchmark"]
    return ind_mod.compute_correlation_matrix(wl, lookback_days=days)


@app.post("/api/positions/set")
def api_set_position(req: PositionSetReq):
    try:
        pos = portfolio.set_position_manual(
            symbol=req.symbol,
            total_shares=req.total_shares,
            avg_cost=req.avg_cost,
            available_shares=req.available_shares,
            t_profit_cum=req.t_profit_cum,
        )
        return {"ok": True, "position": pos}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/trades")
def api_record_trade(req: TradeRecordReq):
    try:
        res = portfolio.record_trade(
            action=req.action,
            symbol=req.symbol,
            shares=req.shares,
            price=req.price,
            sell_price=req.sell_price,
            trade_date=req.trade_date,
            note=req.note,
            signal_id=req.signal_id,
        )
        return {"ok": True, **res}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/signals/{signal_id}/status")
def api_signal_status(signal_id: int, req: SignalStatusReq):
    if req.status not in ("pending", "done", "ignored"):
        raise HTTPException(status_code=400, detail="状态必须是 pending / done / ignored")
    db.update_signal_status(signal_id, req.status)
    return {"ok": True}


@app.post("/api/watchlist")
def api_upsert_watchlist(req: WatchlistUpdateReq):
    sym = req.symbol.strip().lower()
    if not (sym.startswith(("sh", "sz")) and len(sym) == 8):
        raise HTTPException(status_code=400, detail="代码格式需为 sh/sz + 6位数字，例如 sh512800 或 sz002156")
    existing = {a["symbol"]: a for a in db.get_watchlist()}.get(sym)
    merged = dict(existing) if existing else {
        "symbol": sym,
        "name": req.name or sym,
        "asset_type": "etf" if sym.startswith(("sh51", "sh58", "sz15")) else "stock",
        "board": "etf" if sym.startswith(("sh51", "sh58", "sz15")) else ("chinext" if sym.startswith("sz30") else ("star" if sym.startswith("sh688") else "main")),
        "module": "offense",
        "is_t0": 0,
        "enabled": 1,
        "intraday_t_enabled": 0,
        "tail_buy_enabled": 0,
        "t_thresh_pct": 1.8,
        "target_weight_def": 0.0,
        "target_weight_off": 0.0,
        "note": "",
    }
    for k, v in req.model_dump(exclude_none=True).items():
        if k != "symbol":
            merged[k] = v
    db.upsert_watchlist_asset(merged)
    return {"ok": True, "asset": merged}


@app.post("/api/settings")
def api_update_settings(req: SettingsUpdateReq):
    saved = db.update_settings(req.updates)
    return {"ok": True, "settings": saved}


@app.post("/api/notify/test")
def api_notify_test():
    settings = db.get_settings()
    dispatcher = NotificationDispatcher()
    res = dispatcher.send_message(
        "【测试消息】A股多模块做T助手推送连通成功",
        "### 微信推送测试通过！\n- 主通道已配置成功，交易日将按 09:20 盘前晨报 / 盘中低频正T / 14:40 尾盘决策包节律低打扰推送。\n- 本消息由本地看板 `http://127.0.0.1:8766` 手动触发。",
        settings,
    )
    return res


@app.post("/api/notify/send_brief")
def api_notify_send_brief(req: BriefSendReq):
    settings = db.get_settings()
    bundle = engine.get_live_bundle()
    dispatcher = NotificationDispatcher()
    if req.kind == "premarket":
        title, body = format_premarket_brief(
            bundle["three_layers"] or market_radar_bridge.get_three_layer_status(),
            bundle["regime"] or {},
            (bundle["eval"] or {}).get("asset_board") or [],
        )
    else:
        title, body = format_tail_decision_pack(
            (bundle["eval"] or {}).get("tail_candidates") or [],
            (bundle["breadth"] or {}).get("breadth_pct"),
            bundle["regime"] or {},
        )
    return dispatcher.send_message(title, body, settings)


# ---------------------------------------------------------------------------
# Isolated Paper Trading & Guardrailed Self-Optimizer Routes
# ---------------------------------------------------------------------------
@app.get("/api/paper/overview")
def api_paper_overview():
    db.init_db()
    settings = db.get_settings()
    bundle = engine.get_live_bundle()
    three_layers = bundle["three_layers"] or market_radar_bridge.get_three_layer_status(
        override_db_path=settings.get("market_radar_db_override", "")
    )
    return paper_trader.build_paper_overview(
        quotes=bundle["quotes"] or {},
        three_layers=three_layers,
        base_settings=settings,
    )


@app.post("/api/paper/config")
def api_paper_config(req: PaperConfigReq):
    acct = paper_trader.update_paper_config(enabled=req.enabled, auto_optimize=req.auto_optimize)
    return {"ok": True, "account": acct}


@app.post("/api/paper/step")
def api_paper_step():
    try:
        settings = db.get_settings()
        bundle = engine.get_live_bundle()
        if not bundle["quotes"]:
            engine.poll_once(fetch_intraday=True, dispatch_signals=False, save_snapshots=False, run_paper=False)
            bundle = engine.get_live_bundle()
        three_layers = bundle["three_layers"] or market_radar_bridge.get_three_layer_status(
            override_db_path=settings.get("market_radar_db_override", "")
        )
        res = paper_trader.step_paper_trading(
            quotes=bundle["quotes"] or {},
            intraday_curves=bundle["intraday"] or {},
            three_layers=three_layers,
            breadth_pct=(bundle["breadth"] or {}).get("breadth_pct"),
            base_settings=settings,
            force_bootstrap=True,
        )
        return res
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.post("/api/paper/optimize")
def api_paper_optimize():
    res = paper_trader.run_guardrailed_optimization(trigger="manual")
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=res.get("error", "优化执行失败"))
    return res


@app.post("/api/paper/rollback/{log_id}")
def api_paper_rollback(log_id: int):
    try:
        return paper_trader.rollback_paper_version(log_id=log_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@app.post("/api/paper/sync_to_main")
def api_paper_sync_to_main():
    return paper_trader.sync_paper_params_to_main()


@app.post("/api/paper/reset")
def api_paper_reset(req: PaperResetReq):
    acct = paper_trader.reset_paper_account(initial_capital=req.initial_capital, keep_params=req.keep_params)
    return {"ok": True, "account": acct}
