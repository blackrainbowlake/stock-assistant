"""Offline unit & API tests for ashare-t-assistant (zero network required)."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
import tempfile
import unittest

from app import db, market_radar_bridge, paper_trader, portfolio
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
        self.assertEqual(cfg["notifier_primary"], "serverchan")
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
        sc_fail = _FakeNotifier("serverchan", should_ok=False)
        pp_ok = _FakeNotifier("pushplus", should_ok=True)
        disp = NotificationDispatcher(registry={"serverchan": sc_fail, "pushplus": pp_ok})
        cfg = db.get_settings(db_path=self.db_path)

        sig = {
            "created_at": "2026-12-14 10:15:00", "trade_date": "2026-12-14",
            "symbol": "sh512890", "name": "红利低波ETF", "signal_type": "intraday_pos_t",
            "direction": "buy_then_sell", "title": "测试正T", "trigger_price": 1.24,
            "cost_pass": True, "reasons": {},
        }
        r1 = disp.dispatch_signal(sig, cfg, now_dt=datetime(2026, 12, 14, 10, 15, 0), db_path=self.db_path)
        self.assertTrue(r1["pushed"])
        self.assertEqual(r1["channel"], "pushplus")  # Automatic failover from serverchan!

        # 20 minutes later -> blocked by 60-min cooldown!
        sig2 = {**sig, "created_at": "2026-12-14 10:35:00"}
        r2 = disp.dispatch_signal(sig2, cfg, now_dt=datetime(2026, 12, 14, 10, 35, 0), db_path=self.db_path)
        self.assertFalse(r2["pushed"])
        self.assertIn("冷却", r2["reason"])

        # Verify WxPusherNotifier recognizes SPT_ simple-push token without requiring UID
        from app.notifiers.wechat import WxPusherNotifier
        wx = WxPusherNotifier()
        self.assertTrue(wx.is_configured({"wxpusher_app_token": "SPT_dummy123", "wxpusher_uid": ""}))
        self.assertFalse(wx.is_configured({"wxpusher_app_token": "AT_dummy123", "wxpusher_uid": ""}))
        self.assertTrue(wx.is_configured({"wxpusher_app_token": "AT_dummy123", "wxpusher_uid": "UID_abc"}))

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

    def test_paper_isolation_and_initial_build(self) -> None:
        # Put a manual real holding + real token to guarantee 100% isolation
        portfolio.set_position_manual("sh512800", total_shares=500, avg_cost=0.95, available_shares=500, db_path=self.db_path)
        db.update_settings({"available_cash": 12345.0, "wxpusher_app_token": "AT_KEEP_SECRET"}, db_path=self.db_path)

        wl = db.get_watchlist(enabled_only=True, db_path=self.db_path)
        quotes = {}
        for a in wl:
            px = 4000.0 if a["symbol"] == "sh000300" else (1.20 if a["asset_type"] == "etf" else 8.0)
            bars = _make_bars(px, 90, 0.0005, start_date="2026-06-01")
            db.upsert_daily_bars(a["symbol"], bars, db_path=self.db_path)
            c = bars[-1]["close"]
            quotes[a["symbol"]] = {
                "symbol": a["symbol"], "name": a["name"], "price": c, "prev_close": c,
                "open": c, "high": round(c * 1.01, 4), "low": round(c * 0.99, 4),
                "pct_chg": 0.0, "amp_pct": 2.0, "vwap_est": c, "trade_date": "2026-12-14", "ts": "10:00:00",
            }

        tl = {"layers": {"environment": {"light": "green"}, "structure": {"light": "yellow"}, "volatility": {"light": "green"}}}
        res = paper_trader.step_paper_trading(
            quotes=quotes, intraday_curves={}, three_layers=tl, breadth_pct=60.0,
            now_dt=datetime(2026, 12, 14, 10, 0, 0), force_bootstrap=True, db_path=self.db_path,
        )
        self.assertTrue(res["ok"])
        self.assertGreater(res["executed_count"], 0)

        # Paper account built holdings and respected ~30% cash reserve
        ov = paper_trader.build_paper_overview(quotes=quotes, three_layers=tl, db_path=self.db_path)
        self.assertGreater(len(ov["holdings"]), 0)
        self.assertGreaterEqual(ov["account"]["cash_pct"], 28.0)
        self.assertEqual(len(ov["nav_history"]["dates"]), 1)

        # Real manual portfolio and settings remain 100% untouched
        real_pos = portfolio.get_positions_map(today="2026-12-14", db_path=self.db_path)
        self.assertEqual(real_pos["sh512800"]["total_shares"], 500)
        real_cfg = db.get_settings(db_path=self.db_path)
        self.assertEqual(real_cfg["available_cash"], 12345.0)
        self.assertEqual(real_cfg["wxpusher_app_token"], "AT_KEEP_SECRET")

    def test_paper_intraday_pos_t_two_leg_and_tail_separate_exit(self) -> None:
        paper_trader.ensure_paper_account(db_path=self.db_path)
        db.update_settings({"etf_min_commission": 0.0}, db_path=self.db_path)
        bars_up = _make_bars(1.10, 80, 0.002, start_date="2026-06-01")
        db.upsert_daily_bars("sh000300", _make_bars(4000.0, 80, 0.001, start_date="2026-06-01"), db_path=self.db_path)
        db.upsert_daily_bars("sh512890", bars_up, db_path=self.db_path)
        db.upsert_daily_bars("sh512800", bars_up, db_path=self.db_path)
        last_c = bars_up[-1]["close"]

        # Seed yesterday's base positions directly into paper_positions (prevents initial rebalance)
        with db.get_conn(self.db_path) as conn:
            for sym in ("sh512890", "sh512800"):
                conn.execute(
                    """
                    INSERT INTO paper_positions(
                        symbol, total_shares, available_shares, avg_cost, t_profit_cum,
                        today_t_done, today_t_date, updated_at
                    ) VALUES (?, 5000, 5000, ?, 0.0, 0, '', '2026-12-11 15:00:00')
                    """,
                    (sym, last_c),
                )
            conn.execute("UPDATE paper_account SET cash = 40000.0, last_rebalance_date = '2026-12-14', last_regime_tilt = 'offensive' WHERE id = 1")

        tl = {"layers": {"environment": {"light": "green"}, "structure": {"light": "green"}, "volatility": {"light": "green"}}}
        vwap = round(last_c * 1.002, 4)
        dip_px = round(vwap * 0.991, 4)

        # 1) Morning VWAP dip -> opens pos_t_buy leg
        q_dip = {
            "sh000300": {"symbol": "sh000300", "name": "沪深300", "price": 4300.0, "prev_close": 4300.0, "open": 4300.0, "high": 4310.0, "low": 4290.0, "pct_chg": 0.0, "amp_pct": 0.5, "vwap_est": 4300.0, "trade_date": "2026-12-14", "ts": "10:30:00"},
            "sh512890": {"symbol": "sh512890", "name": "红利低波ETF", "price": dip_px, "prev_close": last_c, "open": last_c, "high": vwap, "low": round(dip_px * 0.998, 4), "pct_chg": round((dip_px - last_c) / last_c * 100.0, 2), "amp_pct": 1.3, "vwap_est": vwap, "trade_date": "2026-12-14", "ts": "10:30:00"},
            "sh512800": {"symbol": "sh512800", "name": "银行ETF", "price": last_c, "prev_close": last_c, "open": last_c, "high": last_c, "low": last_c, "pct_chg": 0.0, "amp_pct": 0.2, "vwap_est": last_c, "trade_date": "2026-12-14", "ts": "10:30:00"},
        }
        r1 = paper_trader.step_paper_trading(quotes=q_dip, intraday_curves={}, three_layers=tl, breadth_pct=60.0, now_dt=datetime(2026, 12, 14, 10, 30, 0), db_path=self.db_path)
        self.assertTrue(any(t["action"] == "pos_t_buy" and t["symbol"] == "sh512890" for t in r1["executed"]))
        p_mid = paper_trader.get_paper_positions_map(today="2026-12-14", db_path=self.db_path)["sh512890"]
        self.assertGreater(p_mid["open_t_shares"], 0)
        self.assertGreater(p_mid["total_shares"], 5000)

        # 2) Afternoon rebound hits VWAP target -> closes pos_t_sell and dilutes base cost!
        q_reb = dict(q_dip)
        q_reb["sh512890"] = {**q_dip["sh512890"], "price": round(vwap * 1.002, 4), "ts": "13:30:00"}
        r2 = paper_trader.step_paper_trading(quotes=q_reb, intraday_curves={}, three_layers=tl, breadth_pct=60.0, now_dt=datetime(2026, 12, 14, 13, 30, 0), db_path=self.db_path)
        sell_legs = [t for t in r2["executed"] if t["action"] == "pos_t_sell" and t["symbol"] == "sh512890"]
        self.assertEqual(len(sell_legs), 1)
        self.assertGreater(sell_legs[0]["realized_pnl"], 0.0)
        p_after_t = paper_trader.get_paper_positions_map(today="2026-12-14", db_path=self.db_path)["sh512890"]
        self.assertEqual(p_after_t["total_shares"], 5000)
        self.assertEqual(p_after_t["open_t_shares"], 0)
        self.assertEqual(p_after_t["today_t_done"], 1)
        self.assertLess(p_after_t["avg_cost"], last_c)

        # 3) Tail window sharp dip (-2.0%) on sh512800 -> tail_buy adds dedicated tail_shares on top of 5000 base
        tail_px = round(last_c * 0.980, 4)
        q_tail = dict(q_reb)
        q_tail["sh512800"] = {
            **q_reb["sh512800"], "price": tail_px, "high": round(last_c * 1.002, 4),
            "low": round(last_c * 0.974, 4), "pct_chg": -2.0, "amp_pct": 2.8, "ts": "14:42:00",
        }
        r3 = paper_trader.step_paper_trading(quotes=q_tail, intraday_curves={}, three_layers=tl, breadth_pct=55.0, now_dt=datetime(2026, 12, 14, 14, 42, 0), db_path=self.db_path)
        self.assertTrue(any(t["action"] == "tail_buy" and t["symbol"] == "sh512800" for t in r3["executed"]))
        p_tail = paper_trader.get_paper_positions_map(today="2026-12-14", db_path=self.db_path)["sh512800"]
        added_tail = p_tail["tail_shares"]
        self.assertGreater(added_tail, 0)
        self.assertEqual(p_tail["total_shares"], 5000 + added_tail)

        # 4) Next trading day hits TP (+1.5%) -> tail_sell exits ONLY tail_shares, keeping 5000 base shares intact!
        tp_hit = round(tail_px * 1.015, 4)
        q_next = dict(q_tail)
        q_next["sh512800"] = {**q_tail["sh512800"], "price": tp_hit, "prev_close": tail_px, "pct_chg": 1.5, "trade_date": "2026-12-15", "ts": "10:15:00"}
        q_next["sh000300"] = {**q_tail["sh000300"], "trade_date": "2026-12-15", "ts": "10:15:00"}
        q_next["sh512890"] = {**q_tail["sh512890"], "trade_date": "2026-12-15", "ts": "10:15:00"}
        with db.get_conn(self.db_path) as conn:
            conn.execute("UPDATE paper_account SET last_rebalance_date = '2026-12-15' WHERE id = 1")
        r4 = paper_trader.step_paper_trading(quotes=q_next, intraday_curves={}, three_layers=tl, breadth_pct=55.0, now_dt=datetime(2026, 12, 15, 10, 15, 0), db_path=self.db_path)
        tail_exits = [t for t in r4["executed"] if t["action"] == "tail_sell" and t["symbol"] == "sh512800"]
        self.assertEqual(len(tail_exits), 1)
        self.assertEqual(tail_exits[0]["shares"], added_tail)
        self.assertGreater(tail_exits[0]["realized_pnl"], 0.0)
        p_final = paper_trader.get_paper_positions_map(today="2026-12-15", db_path=self.db_path)["sh512800"]
        self.assertEqual(p_final["total_shares"], 5000)
        self.assertEqual(p_final["tail_shares"], 0)

    def test_paper_guardrailed_optimizer_rollback_and_sync(self) -> None:
        paper_trader.ensure_paper_account(db_path=self.db_path)
        db.update_settings({"available_cash": 9999.0, "wxpusher_app_token": "AT_DO_NOT_TOUCH"}, db_path=self.db_path)
        for sym, step in [("sh000300", 0.0005), ("sh512800", 0.0009), ("sh512890", 0.0008), ("sh518880", 0.0007), ("sh512480", 0.0011)]:
            db.upsert_daily_bars(sym, _make_bars(10.0, 260, step, start_date="2025-06-01"), db_path=self.db_path)

        # Inject 5 losing live intraday_t closed trades -> optimizer should tighten t_thresh_scale by +0.1
        with db.get_conn(self.db_path) as conn:
            for idx in range(5):
                conn.execute(
                    """
                    INSERT INTO paper_trades(
                        trade_date, created_at, symbol, name, strategy_tag, action,
                        shares, price, ref_price, fee, realized_pnl, pnl_pct, strategy_version, reason
                    ) VALUES ('2026-12-14', '2026-12-14 14:45:00', 'sh512890', '红利低波ETF',
                              'intraday_t', 'pos_t_sell', 1000, 1.19, 1.20, 2.0, -12.0, -1.0, 1, 'test_loss')
                    """
                )

        res = paper_trader.run_guardrailed_optimization(trigger="manual", db_path=self.db_path)
        self.assertTrue(res["ok"])
        self.assertTrue(res["changed"])
        self.assertEqual(res["param_key"], "t_thresh_scale")
        self.assertEqual(res["old_value"], 1.0)
        self.assertEqual(res["new_value"], 1.1)
        self.assertEqual(res["to_version"], 2)

        # Rollback restores previous snapshot cleanly
        with db.get_conn(self.db_path) as conn:
            log_id = conn.execute("SELECT id FROM paper_opt_logs ORDER BY id DESC LIMIT 1").fetchone()["id"]
        rb = paper_trader.rollback_paper_version(log_id=log_id, db_path=self.db_path)
        self.assertEqual(rb["params"]["t_thresh_scale"], 1.0)
        self.assertEqual(rb["to_version"], 3)

        # Sync to main copies only strategy params, preserving real cash & WeChat tokens
        sync_res = paper_trader.sync_paper_params_to_main(db_path=self.db_path)
        self.assertTrue(sync_res["ok"])
        self.assertIn("cash_reserve_pct", sync_res["synced_keys"])
        self.assertNotIn("t_thresh_scale", sync_res["synced_keys"])
        cfg_after = db.get_settings(db_path=self.db_path)
        self.assertEqual(cfg_after["available_cash"], 9999.0)
        self.assertEqual(cfg_after["wxpusher_app_token"], "AT_DO_NOT_TOUCH")


if __name__ == "__main__":
    unittest.main()
