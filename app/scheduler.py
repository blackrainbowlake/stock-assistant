"""A-share trading-session aware variable-speed monitor & background scheduler."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
import threading
import time
from typing import Any

from app.config import BENCHMARK_SYMBOL
from app import db, market_radar_bridge, paper_trader, portfolio
from app.notifiers.wechat import (
    NotificationDispatcher,
    format_postmarket_summary,
    format_premarket_brief,
    format_tail_decision_pack,
)
from app.providers import get_provider
from app.strategy import regime as regime_mod
from app.strategy import signals as signals_mod


def is_market_active_today(quotes: dict[str, dict[str, Any]], today: str) -> bool:
    """Zero-maintenance holiday guard: A-share call auction updates quote trade_date to `today` by 09:25.

    On statutory holidays (Spring Festival, National Day, etc.), live quotes retain the prior
    trading day's date (< today), so all scheduled pushes and intraday alerts are cleanly skipped.
    """
    return any(str(q.get("trade_date") or "") == today for q in (quotes or {}).values())


def get_session_phase(now: datetime | None = None) -> str:
    """Classify current A-share session phase (Asia/Shanghai local clock)."""
    dt = now or datetime.now()
    if dt.weekday() >= 5:  # Saturday / Sunday
        return "idle"
    hm = dt.hour * 100 + dt.minute
    if 915 <= hm <= 929:
        return "premarket"
    if 930 <= hm <= 1132:
        return "morning"
    if 1133 <= hm <= 1258:
        return "noon"
    if 1259 <= hm <= 1434:
        return "afternoon"
    if 1435 <= hm <= 1455:
        return "tail_window"
    if 1456 <= hm <= 1503:
        return "closing"
    if 1510 <= hm <= 1530:
        return "postmarket"
    return "idle"


class MonitorEngine:
    """Thread-safe runtime state & background monitoring loop."""

    def __init__(self, db_path: Path | str | None = None) -> None:
        self.db_path = db_path
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self.dispatcher = NotificationDispatcher()

        self.latest_quotes: dict[str, dict[str, Any]] = {}
        self.latest_intraday: dict[str, dict[str, Any]] = {}
        self.latest_breadth: dict[str, Any] = {}
        self.latest_three_layers: dict[str, Any] = {}
        self.latest_regime: dict[str, Any] = {}
        self.latest_eval: dict[str, Any] = {}
        self.last_poll_at: str = ""
        self.last_error: str = ""
        self._last_intraday_fetch_ts: float = 0.0
        self._daily_sent_flags: dict[str, str] = {}  # {'premarket': 'YYYY-MM-DD', 'tail': ..., 'postmarket': ...}

    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        if self.is_running():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._loop, name="ashare-monitor", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=3.0)

    def poll_once(
        self,
        fetch_intraday: bool = True,
        dispatch_signals: bool = False,
        save_snapshots: bool = True,
        run_paper: bool = False,
        now_dt: datetime | None = None,
    ) -> dict[str, Any]:
        """Execute one full market-scan + strategy evaluation cycle."""
        now = now_dt or datetime.now()
        today = now.strftime("%Y-%m-%d")
        settings = db.get_settings(db_path=self.db_path)
        provider = get_provider(settings.get("data_provider", "free_public"))
        watchlist = db.get_watchlist(enabled_only=True, db_path=self.db_path)
        syms = [a["symbol"] for a in watchlist]
        if BENCHMARK_SYMBOL not in syms:
            syms.insert(0, BENCHMARK_SYMBOL)

        quotes = provider.get_quotes(syms)
        breadth = provider.get_market_breadth_snapshot(quotes=quotes)
        three_layers = market_radar_bridge.get_three_layer_status(
            live_breadth_pct=breadth.get("breadth_pct"),
            override_db_path=settings.get("market_radar_db_override", ""),
            db_path=self.db_path,
        )
        csi_bars = db.get_daily_bars(BENCHMARK_SYMBOL, limit=300, db_path=self.db_path)
        reg = regime_mod.evaluate_regime(three_layers, csi_bars, watchlist, settings)
        pos_map = portfolio.get_positions_map(today=today, db_path=self.db_path)

        # Fetch exact 1-min VWAP curves for intraday-T enabled, held assets, plus benchmark & offense anchor for the Seesaw chart
        intraday_curves = dict(self.latest_intraday)
        if fetch_intraday:
            vwap_set = [BENCHMARK_SYMBOL]
            for a in watchlist:
                if a["module"] != "benchmark" and (
                    a.get("intraday_t_enabled")
                    or a["symbol"] in pos_map
                    or a["symbol"] in ("sh512480", "sh515880")
                ):
                    if a["symbol"] not in vwap_set:
                        vwap_set.append(a["symbol"])
            for sym in vwap_set[:10]:
                curve = provider.get_intraday_1m(sym)
                if curve.get("points"):
                    intraday_curves[sym] = curve
            self._last_intraday_fetch_ts = time.monotonic()

        eval_res = signals_mod.evaluate_all_signals(
            watchlist=watchlist,
            quotes=quotes,
            intraday_curves=intraday_curves,
            positions=pos_map,
            regime=reg,
            breadth_pct=breadth.get("breadth_pct"),
            settings=settings,
            now_dt=now,
            db_path=self.db_path,
        )

        # Persist intraday snapshot for local chart/backtest accumulation
        if save_snapshots and quotes:
            ts_str = now.strftime("%H:%M")
            snaps = []
            for sym, q in quotes.items():
                pts = (intraday_curves.get(sym) or {}).get("points") or []
                vwap = pts[-1]["vwap"] if pts else q.get("vwap_est", q["price"])
                snaps.append(
                    {
                        "symbol": sym,
                        "trade_date": q.get("trade_date") or today,
                        "ts": ts_str,
                        "price": q["price"],
                        "prev_close": q["prev_close"],
                        "vwap": vwap,
                        "high": q["high"],
                        "low": q["low"],
                        "pct_chg": q["pct_chg"],
                        "amp_pct": q["amp_pct"],
                        "amount": q.get("amount", 0.0),
                    }
                )
            db.save_intraday_snapshots(snaps, db_path=self.db_path)

        dispatched = []
        if dispatch_signals and is_market_active_today(quotes, today):
            phase = get_session_phase(now)
            for sig in eval_res["signals"]:
                # Tail-buy individual push only happens inside tail_window (14:35+)
                if sig["signal_type"] == "tail_buy" and phase != "tail_window":
                    continue
                dispatched.append(self.dispatcher.dispatch_signal(sig, settings, now_dt=now, db_path=self.db_path))

        paper_res = None
        if run_paper and is_market_active_today(quotes, today):
            try:
                paper_res = paper_trader.step_paper_trading(
                    quotes=quotes,
                    intraday_curves=intraday_curves,
                    three_layers=three_layers,
                    breadth_pct=breadth.get("breadth_pct"),
                    base_settings=settings,
                    now_dt=now,
                    db_path=self.db_path,
                )
            except Exception as exc:
                self.last_error = f"paper_step: {exc}"

        with self._lock:
            self.latest_quotes = quotes
            self.latest_intraday = intraday_curves
            self.latest_breadth = breadth
            self.latest_three_layers = three_layers
            self.latest_regime = reg
            self.latest_eval = eval_res
            self.last_poll_at = now.strftime("%Y-%m-%d %H:%M:%S")
            if not paper_res or paper_res.get("ok"):
                self.last_error = ""

        return {
            "polled_at": self.last_poll_at,
            "quote_count": len(quotes),
            "signal_count": len(eval_res["signals"]),
            "dispatched": dispatched,
            "paper": paper_res,
        }

    def _loop(self) -> None:
        # Initial warm snapshot on startup (no push)
        try:
            self.poll_once(fetch_intraday=True, dispatch_signals=False, save_snapshots=False)
        except Exception as exc:
            self.last_error = str(exc)

        while not self._stop_event.is_set():
            now = datetime.now()
            today = now.strftime("%Y-%m-%d")
            phase = get_session_phase(now)
            hm = now.hour * 100 + now.minute

            try:
                settings = db.get_settings(db_path=self.db_path)
                # 09:26 (right after 09:25 call auction) confirms real trading day vs weekday holiday
                if phase == "premarket" and hm >= 926 and self._daily_sent_flags.get("premarket") != today:
                    self.poll_once(fetch_intraday=False, dispatch_signals=False, save_snapshots=False, now_dt=now)
                    if is_market_active_today(self.latest_quotes, today):
                        if settings.get("enable_premarket_brief", True):
                            title, body = format_premarket_brief(
                                self.latest_three_layers, self.latest_regime, self.latest_eval.get("asset_board") or []
                            )
                            self.dispatcher.send_message(title, body, settings)
                    self._daily_sent_flags["premarket"] = today

                elif phase in ("morning", "afternoon"):
                    need_1m = (time.monotonic() - self._last_intraday_fetch_ts) >= 180.0
                    self.poll_once(fetch_intraday=need_1m, dispatch_signals=True, save_snapshots=True, run_paper=True, now_dt=now)

                elif phase == "tail_window":
                    need_1m = (time.monotonic() - self._last_intraday_fetch_ts) >= 120.0
                    self.poll_once(fetch_intraday=need_1m, dispatch_signals=True, save_snapshots=True, run_paper=True, now_dt=now)
                    if hm >= 1440 and self._daily_sent_flags.get("tail") != today:
                        if is_market_active_today(self.latest_quotes, today) and settings.get("enable_tail_decision_push", True):
                            title, body = format_tail_decision_pack(
                                self.latest_eval.get("tail_candidates") or [],
                                self.latest_breadth.get("breadth_pct"),
                                self.latest_regime,
                            )
                            self.dispatcher.send_message(title, body, settings)
                        self._daily_sent_flags["tail"] = today

                elif phase == "postmarket" and hm >= 1515 and self._daily_sent_flags.get("postmarket") != today:
                    self.poll_once(fetch_intraday=False, dispatch_signals=False, save_snapshots=False, run_paper=True, now_dt=now)
                    if is_market_active_today(self.latest_quotes, today):
                        # Sync daily bars once after close & optionally send daily review
                        provider = get_provider(settings.get("data_provider", "free_public"))
                        wl = db.get_watchlist(enabled_only=True, db_path=self.db_path)
                        provider.sync_history_to_db([a["symbol"] for a in wl], include_min15=False, db_path=self.db_path)
                        # Guardrailed post-market small-step optimization for paper account (once per trading day)
                        try:
                            pa = paper_trader.ensure_paper_account(db_path=self.db_path)
                            if pa.get("auto_optimize") and pa.get("last_opt_date") != today:
                                paper_trader.run_guardrailed_optimization(
                                    trigger="auto_postmarket", now_dt=now, db_path=self.db_path
                                )
                        except Exception as exc:
                            self.last_error = f"paper_opt: {exc}"
                        if settings.get("enable_postmarket_summary", True):
                            ps = portfolio.build_portfolio_summary(
                                self.latest_quotes, wl, self.latest_regime, settings, db_path=self.db_path
                            )
                            title, body = format_postmarket_summary(ps, self.latest_eval.get("asset_board") or [])
                            self.dispatcher.send_message(title, body, settings)
                    self._daily_sent_flags["postmarket"] = today
            except Exception as exc:
                self.last_error = str(exc)

            # Variable-speed sleep: 30s in tail window, 60s intraday, 120s idle/noon (zero requests during idle!)
            sleep_sec = 30 if phase == "tail_window" else (60 if phase in ("morning", "afternoon", "premarket", "postmarket") else 120)
            self._stop_event.wait(timeout=sleep_sec)

    def get_live_bundle(self) -> dict[str, Any]:
        with self._lock:
            return {
                "quotes": dict(self.latest_quotes),
                "intraday": dict(self.latest_intraday),
                "breadth": dict(self.latest_breadth),
                "three_layers": dict(self.latest_three_layers),
                "regime": dict(self.latest_regime),
                "eval": dict(self.latest_eval),
                "last_poll_at": self.last_poll_at,
                "last_error": self.last_error,
                "session_phase": get_session_phase(),
                "daemon_running": self.is_running(),
            }
