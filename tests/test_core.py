"""Offline unit & API tests for ashare-t-assistant (zero network required)."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
import tempfile
import unittest

from app import db, market_radar_bridge, portfolio
from app.notifiers.wechat import BaseNotifier, NotificationDispatcher
from app.strategy import backtest, indicators, regime, signals


class _FakeNotifier(BaseNotifier):
    def __init__(self, name: str, should_ok: bool = True):
        self.channel_name = name
        self.should_ok = should_ok
        self.calls: list[tuple[str, str]] = []

    def is_configured(self, settings: dict) -> bool:
        return True

    def send(self, title: str, content_md: str, settings: dict) -> tuple[bool, str]:
        self.calls.append((title, content_md))
        return (True, f"{self.channel_name} ok") if self.should_ok else (False, f"{self.channel_name} failed")


def _make_bars(start_price: float, count: int, step_pct: float = 0.0, start_date: str = "2026-01-02") -> list[dict]:
    from datetime import date
    d = date.fromisoformat(start_date)
    p = start_price
    out = []
    for _ in range(count):
        while d.weekday() >= 5:
            d += timedelta(days=1)
        o = p
        c = round(p * (1.0 + step_pct), 4)
        out.append({"date": d.isoformat(), "open": o, "high": round(max(o, c) * 1.01, 4), "low": round(min(o, c) * 0.99, 4), "close": c, "volume": 100000.0, "amount": 1e7})
        p = c
        d += timedelta(days=1)
    return out


class CoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "test.db"
        db.init_db(db_path=self.db_path)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_db_seed_and_settings(self) -> None:
        wl = db.get_watchlist(enabled_only=True, db_path=self.db_path)
        syms = {a["symbol"] for a in wl}
        self.assertIn("sh512800", syms)
        self.assertIn("sh512890", syms)
        self.assertIn("sh518880", syms)
        self.assertIn("sh512480", syms)
        # Ensure 3Y-failed liquor/pharma ETFs are NOT in default pool
        self.assertNotIn("sh512690", syms)
        self.assertNotIn("sh512010", syms)
        cfg = db.get_settings(db_path=self.db_path)
        self.assertEqual(cfg["notifier_primary"], "wxpusher")
        self.assertFalse(cfg["allow_chinext"])

    def test_bridge_fallback_when_db_missing(self) -> None:
        db.upsert_daily_bars("sh000300", _make_bars(4000.0, 70, 0.001), db_path=self.db_path)
        res = market_radar_bridge.get_three_layer_status(
            live_breadth_pct=75.0,
            override_db_path=str(Path(self.tmp.name) / "nonexistent.db"),
            db_path=self.db_path,
        )
        # Depending on whether default sibling market.db exists, either works cleanly; test direct fallback helper too
        fb = market_radar_bridge._fallback_three_layers(75.0, db_path=self.db_path)
        self.assertEqual(fb["source_mode"], "fallback_live")
        self.assertEqual(fb["layers"]["volatility"]["light"], "green")
        self.assertIn("layers", res)

    def test_regime_3day_hysteresis_and_window_matching(self) -> None:
        wl = db.get_watchlist(enabled_only=True, db_path=self.db_path)
        cfg = db.get_settings(db_path=self.db_path)
        # Build 30 flat bars then 2 up bars -> should NOT flip yet with confirm_days=3
        bars = _make_bars(4000.0, 30, -0.001)
        last_p = bars[-1]["close"]
        bars.append({"date": "2026-04-01", "open": last_p, "high": 4200, "low": last_p, "close": 4150.0, "volume": 10, "amount": 10})
        bars.append({"date": "2026-04-02", "open": 4150, "high": 4200, "low": 4140, "close": 4160.0, "volume": 10, "amount": 10})
        tl = {
            "layers": {
                "environment": {"light": "green"},
                "structure": {"light": "green"},
                "volatility": {"light": "red"},  # Fast red must NOT override green+green 75% macro cap!
            }
        }
        rg2 = regime.evaluate_regime(tl, bars, wl, cfg)
        self.assertEqual(rg2["macro_cap_pct"], 75.0)
        self.assertEqual(rg2["tilt_mode"], "defensive")  # Only 2 days above MA20

        # Add 3rd day above MA20 -> now flips to offensive!
        bars.append({"date": "2026-04-03", "open": 4160, "high": 4200, "low": 4150, "close": 4170.0, "volume": 10, "amount": 10})
        rg3 = regime.evaluate_regime(tl, bars, wl, cfg)
        self.assertEqual(rg3["tilt_mode"], "offensive")
        self.assertGreater(rg3["module_targets"]["offense"]["target_pct"], rg2["module_targets"]["offense"]["target_pct"])

    def test_commission_firewall_and_signals(self) -> None:
        cfg = db.get_settings(db_path=self.db_path)
        # Min-5 RMB commission on 1500 RMB ETF = 10/1500 = 0.667% + 0.02% slippage = 0.687%
        c_min5 = indicators.estimate_round_trip_cost(1500.0, "etf", {**cfg, "etf_min_commission": 5.0})
        c_no5 = indicators.estimate_round_trip_cost(1500.0, "etf", {**cfg, "etf_min_commission": 0.0})
        self.assertGreater(c_min5["cost_pct"], 0.65)
        self.assertLess(c_no5["cost_pct"], 0.06)

        # Populate uptrend bars for 512890 (above MA20 & MA60)
        bars_up = _make_bars(1.10, 70, 0.002)
        db.upsert_daily_bars("sh512890", bars_up, db_path=self.db_path)
        last_c = bars_up[-1]["close"]
        # Give user yesterday's base shares
        portfolio.set_position_manual("sh512890", total_shares=5000, avg_cost=1.20, available_shares=5000, db_path=self.db_path)

        # Live quote dips -0.8% below VWAP with rebound off low -> triggers Positive-T!
        vwap = round(last_c * 1.002, 4)
        price = round(vwap * 0.991, 4)
        quotes = {
            "sh512890": {
                "symbol": "sh512890", "name": "红利低波ETF", "price": price, "prev_close": last_c,
                "open": last_c, "high": vwap, "low": round(price * 0.998, 4),
                "pct_chg": round((price - last_c) / last_c * 100.0, 2), "amp_pct": 1.2,
                "vwap_est": vwap, "trade_date": "2026-12-14", "ts": "10:30:00",
            }
        }
        wl = db.get_watchlist(enabled_only=True, db_path=self.db_path)
        pos_map = portfolio.get_positions_map(today="2026-12-14", db_path=self.db_path)
        res = signals.evaluate_all_signals(
            watchlist=wl, quotes=quotes, intraday_curves={}, positions=pos_map,
            regime={"lights": {"environment": "green", "structure": "yellow"}, "asset_targets": {}},
            breadth_pct=50.0, settings={**cfg, "etf_min_commission": 0.0},
            now_dt=datetime(2026, 12, 14, 10, 30, 0), db_path=self.db_path,
        )
        pos_t_sigs = [s for s in res["signals"] if s["signal_type"] == "intraday_pos_t"]
        self.assertEqual(len(pos_t_sigs), 1)
        self.assertTrue(pos_t_sigs[0]["cost_pass"])

        # Same dip in a DOWNTREND (below MA20) must NOT fire Positive-T!
        bars_dn = _make_bars(1.50, 70, -0.003)
        db.upsert_daily_bars("sh512890", bars_dn, db_path=self.db_path)
        res_dn = signals.evaluate_all_signals(
            watchlist=wl, quotes=quotes, intraday_curves={}, positions=pos_map,
            regime={"lights": {"environment": "green", "structure": "yellow"}, "asset_targets": {}},
            breadth_pct=50.0, settings={**cfg, "etf_min_commission": 0.0},
            now_dt=datetime(2026, 12, 14, 10, 30, 0), db_path=self.db_path,
        )
        self.assertEqual(len([s for s in res_dn["signals"] if s["signal_type"] == "intraday_pos_t"]), 0)

    def test_portfolio_t1_and_cost_dilution(self) -> None:
        # T+1 stock buy today -> 0 available shares today, selling today raises ValueError
        portfolio.record_trade("buy", "sh512800", 1000, 0.900, trade_date="2026-12-14", db_path=self.db_path)
        pos = portfolio.get_positions_map(today="2026-12-14", db_path=self.db_path)["sh512800"]
        self.assertEqual(pos["total_shares"], 1000)
        self.assertEqual(pos["available_shares"], 0)
        with self.assertRaises(ValueError):
            portfolio.record_trade("sell", "sh512800", 500, 0.920, trade_date="2026-12-14", db_path=self.db_path)

        # Next trading day rollover unlocks T+1 shares automatically!
        pos_next = portfolio.get_positions_map(today="2026-12-15", db_path=self.db_path)["sh512800"]
        self.assertEqual(pos_next["available_shares"], 1000)

        # Native T+0 ETF (sh518880) CAN be bought and sold same day!
        portfolio.record_trade("buy", "sh518880", 200, 7.50, trade_date="2026-12-14", db_path=self.db_path)
        pos_g = portfolio.get_positions_map(today="2026-12-14", db_path=self.db_path)["sh518880"]
        self.assertEqual(pos_g["available_shares"], 200)

        # Positive-T on existing base dilutes avg_cost and sets today_t_done=1
        portfolio.set_position_manual("sh512890", total_shares=2000, avg_cost=1.250, available_shares=2000, db_path=self.db_path)
        db.update_settings({"etf_min_commission": 0.0}, db_path=self.db_path)
        res = portfolio.record_trade("pos_t", "sh512890", 1000, 1.240, sell_price=1.260, trade_date="2026-12-14", db_path=self.db_path)
        self.assertGreater(res["realized_pnl"], 18.0)
        p2 = res["position"]
        self.assertEqual(p2["total_shares"], 2000)
        self.assertEqual(p2["available_shares"], 1000)
        self.assertEqual(p2["today_t_done"], 1)
        self.assertLess(p2["avg_cost"], 1.250)  # Cost basis diluted!

    def test_notifier_failover_and_cooldown(self) -> None:
        wx_fail = _FakeNotifier("wxpusher", should_ok=False)
        pp_ok = _FakeNotifier("pushplus", should_ok=True)
        disp = NotificationDispatcher(registry={"wxpusher": wx_fail, "pushplus": pp_ok})
        cfg = db.get_settings(db_path=self.db_path)

        sig = {
            "created_at": "2026-12-14 10:15:00", "trade_date": "2026-12-14",
            "symbol": "sh512890", "name": "红利低波ETF", "signal_type": "intraday_pos_t",
            "direction": "buy_then_sell", "title": "测试正T", "trigger_price": 1.24,
            "cost_pass": True, "reasons": {},
        }
        r1 = disp.dispatch_signal(sig, cfg, now_dt=datetime(2026, 12, 14, 10, 15, 0), db_path=self.db_path)
        self.assertTrue(r1["pushed"])
        self.assertEqual(r1["channel"], "pushplus")  # Automatic failover from wxpusher!

        # 20 minutes later -> blocked by 60-min cooldown!
        sig2 = {**sig, "created_at": "2026-12-14 10:35:00"}
        r2 = disp.dispatch_signal(sig2, cfg, now_dt=datetime(2026, 12, 14, 10, 35, 0), db_path=self.db_path)
        self.assertFalse(r2["pushed"])
        self.assertIn("冷却", r2["reason"])

    def test_holiday_guard_skips_closed_weekdays(self) -> None:
        from app.scheduler import is_market_active_today
        stale_quotes = {"sh000300": {"trade_date": "2026-09-30"}, "sh512800": {"trade_date": "2026-09-30"}}
        self.assertFalse(is_market_active_today(stale_quotes, "2026-10-01"))
        live_quotes = {"sh000300": {"trade_date": "2026-10-08"}, "sh512800": {"trade_date": "2026-10-08"}}
        self.assertTrue(is_market_active_today(live_quotes, "2026-10-08"))

    def test_synthetic_backtest_runs_cleanly(self) -> None:
        for sym, step in [("sh000300", 0.0005), ("sh512800", 0.001), ("sh512890", 0.0008), ("sh518880", 0.0007), ("sh512480", 0.0012)]:
            db.upsert_daily_bars(sym, _make_bars(10.0, 140, step, start_date="2026-01-02"), db_path=self.db_path)
        bt = backtest.run_backtest("6m", db_path=self.db_path)
        self.assertTrue(bt["ok"])
        self.assertGreater(bt["trading_days"], 80)
        self.assertIn("combo", bt["summary"])


if __name__ == "__main__":
    unittest.main()
