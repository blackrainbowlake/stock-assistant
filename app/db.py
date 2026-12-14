"""SQLite WAL storage, schema management, and CRUD helpers for ashare-t-assistant."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime
import json
from pathlib import Path
import sqlite3
from typing import Any, Iterator

from app.config import DB_PATH, DEFAULT_SETTINGS, DEFAULT_WATCHLIST


def _resolve_db(db_path: Path | str | None = None) -> Path:
    p = Path(db_path) if db_path is not None else DB_PATH
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


@contextmanager
def get_conn(db_path: Path | str | None = None) -> Iterator[sqlite3.Connection]:
    p = _resolve_db(db_path)
    conn = sqlite3.connect(str(p), timeout=20.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db(db_path: Path | str | None = None) -> None:
    with get_conn(db_path) as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS watchlist_assets (
                symbol TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                asset_type TEXT NOT NULL,
                board TEXT NOT NULL,
                module TEXT NOT NULL,
                is_t0 INTEGER NOT NULL DEFAULT 0,
                enabled INTEGER NOT NULL DEFAULT 1,
                intraday_t_enabled INTEGER NOT NULL DEFAULT 0,
                tail_buy_enabled INTEGER NOT NULL DEFAULT 0,
                t_thresh_pct REAL NOT NULL DEFAULT 0.6,
                target_weight_def REAL NOT NULL DEFAULT 0.0,
                target_weight_off REAL NOT NULL DEFAULT 0.0,
                note TEXT DEFAULT ''
            );

            CREATE TABLE IF NOT EXISTS positions (
                symbol TEXT PRIMARY KEY,
                total_shares INTEGER NOT NULL DEFAULT 0,
                available_shares INTEGER NOT NULL DEFAULT 0,
                avg_cost REAL NOT NULL DEFAULT 0.0,
                t_profit_cum REAL NOT NULL DEFAULT 0.0,
                today_t_done INTEGER NOT NULL DEFAULT 0,
                today_t_date TEXT DEFAULT '',
                tail_entry_price REAL,
                tail_entry_date TEXT,
                tail_tp_price REAL,
                tail_sl_price REAL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS trade_ledger (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                trade_date TEXT NOT NULL,
                created_at TEXT NOT NULL,
                symbol TEXT NOT NULL,
                action TEXT NOT NULL,
                shares INTEGER NOT NULL,
                price REAL NOT NULL,
                sell_price REAL,
                fee REAL NOT NULL DEFAULT 0.0,
                realized_pnl REAL NOT NULL DEFAULT 0.0,
                note TEXT DEFAULT ''
            );
            CREATE INDEX IF NOT EXISTS idx_ledger_date ON trade_ledger(trade_date DESC);

            CREATE TABLE IF NOT EXISTS daily_bars (
                symbol TEXT NOT NULL,
                date TEXT NOT NULL,
                open REAL NOT NULL,
                high REAL NOT NULL,
                low REAL NOT NULL,
                close REAL NOT NULL,
                volume REAL NOT NULL DEFAULT 0.0,
                amount REAL NOT NULL DEFAULT 0.0,
                PRIMARY KEY (symbol, date)
            );
            CREATE INDEX IF NOT EXISTS idx_daily_date ON daily_bars(symbol, date);

            CREATE TABLE IF NOT EXISTS min15_bars (
                symbol TEXT NOT NULL,
                dt TEXT NOT NULL,
                open REAL NOT NULL,
                high REAL NOT NULL,
                low REAL NOT NULL,
                close REAL NOT NULL,
                volume REAL NOT NULL DEFAULT 0.0,
                PRIMARY KEY (symbol, dt)
            );

            CREATE TABLE IF NOT EXISTS intraday_snapshots (
                symbol TEXT NOT NULL,
                trade_date TEXT NOT NULL,
                ts TEXT NOT NULL,
                price REAL NOT NULL,
                prev_close REAL NOT NULL,
                vwap REAL NOT NULL,
                high REAL NOT NULL,
                low REAL NOT NULL,
                pct_chg REAL NOT NULL,
                amp_pct REAL NOT NULL,
                amount REAL NOT NULL DEFAULT 0.0,
                PRIMARY KEY (symbol, trade_date, ts)
            );

            CREATE TABLE IF NOT EXISTS signal_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                trade_date TEXT NOT NULL,
                symbol TEXT NOT NULL,
                name TEXT NOT NULL,
                signal_type TEXT NOT NULL,
                direction TEXT NOT NULL,
                title TEXT NOT NULL,
                trigger_price REAL NOT NULL,
                target_price REAL,
                stop_price REAL,
                suggested_shares INTEGER DEFAULT 0,
                expected_edge_pct REAL DEFAULT 0.0,
                est_cost_pct REAL DEFAULT 0.0,
                cost_pass INTEGER NOT NULL DEFAULT 1,
                confidence TEXT NOT NULL DEFAULT 'medium',
                pushed INTEGER NOT NULL DEFAULT 0,
                push_channel TEXT DEFAULT '',
                user_status TEXT NOT NULL DEFAULT 'pending',
                reason_json TEXT DEFAULT '{}'
            );
            CREATE INDEX IF NOT EXISTS idx_signals_date ON signal_events(trade_date DESC, created_at DESC);

            CREATE TABLE IF NOT EXISTS app_settings (
                key TEXT PRIMARY KEY,
                value_json TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS sync_status (
                key TEXT PRIMARY KEY,
                status TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                detail TEXT DEFAULT ''
            );

            -- Isolated Paper Trading & Guardrailed Self-Optimizer tables (zero impact on real portfolio)
            CREATE TABLE IF NOT EXISTS paper_account (
                id INTEGER PRIMARY KEY CHECK(id = 1),
                enabled INTEGER NOT NULL DEFAULT 1,
                auto_optimize INTEGER NOT NULL DEFAULT 1,
                initial_capital REAL NOT NULL DEFAULT 30000.0,
                cash REAL NOT NULL DEFAULT 30000.0,
                strategy_version INTEGER NOT NULL DEFAULT 1,
                params_json TEXT NOT NULL DEFAULT '{}',
                last_rebalance_date TEXT DEFAULT '',
                last_regime_tilt TEXT DEFAULT '',
                last_opt_date TEXT DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS paper_positions (
                symbol TEXT PRIMARY KEY,
                total_shares INTEGER NOT NULL DEFAULT 0,
                available_shares INTEGER NOT NULL DEFAULT 0,
                avg_cost REAL NOT NULL DEFAULT 0.0,
                t_profit_cum REAL NOT NULL DEFAULT 0.0,
                today_t_done INTEGER NOT NULL DEFAULT 0,
                today_t_date TEXT DEFAULT '',
                open_t_shares INTEGER NOT NULL DEFAULT 0,
                open_t_buy_price REAL,
                open_t_target_price REAL,
                open_t_stop_price REAL,
                open_t_date TEXT DEFAULT '',
                tail_shares INTEGER NOT NULL DEFAULT 0,
                tail_entry_price REAL,
                tail_entry_date TEXT,
                tail_tp_price REAL,
                tail_sl_price REAL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS paper_trades (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                trade_date TEXT NOT NULL,
                created_at TEXT NOT NULL,
                symbol TEXT NOT NULL,
                name TEXT NOT NULL DEFAULT '',
                strategy_tag TEXT NOT NULL,
                action TEXT NOT NULL,
                shares INTEGER NOT NULL,
                price REAL NOT NULL,
                ref_price REAL,
                fee REAL NOT NULL DEFAULT 0.0,
                realized_pnl REAL NOT NULL DEFAULT 0.0,
                pnl_pct REAL,
                strategy_version INTEGER NOT NULL DEFAULT 1,
                reason TEXT DEFAULT ''
            );
            CREATE INDEX IF NOT EXISTS idx_paper_trades_date ON paper_trades(trade_date DESC, id DESC);

            CREATE TABLE IF NOT EXISTS paper_nav_history (
                trade_date TEXT PRIMARY KEY,
                ts TEXT NOT NULL,
                total_equity REAL NOT NULL,
                market_value REAL NOT NULL,
                cash REAL NOT NULL,
                nav REAL NOT NULL,
                benchmark_nav REAL NOT NULL DEFAULT 1.0,
                benchmark_base_close REAL NOT NULL DEFAULT 0.0,
                daily_ret_pct REAL NOT NULL DEFAULT 0.0,
                drawdown_pct REAL NOT NULL DEFAULT 0.0,
                strategy_version INTEGER NOT NULL DEFAULT 1,
                tilt_mode TEXT DEFAULT ''
            );

            CREATE TABLE IF NOT EXISTS paper_opt_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                trade_date TEXT NOT NULL,
                from_version INTEGER NOT NULL,
                to_version INTEGER NOT NULL,
                action TEXT NOT NULL,
                param_key TEXT NOT NULL DEFAULT '',
                old_value_json TEXT DEFAULT '',
                new_value_json TEXT DEFAULT '',
                before_params_json TEXT NOT NULL,
                after_params_json TEXT NOT NULL,
                rationale TEXT NOT NULL,
                validation_json TEXT NOT NULL DEFAULT '{}'
            );
            CREATE INDEX IF NOT EXISTS idx_paper_opt_date ON paper_opt_logs(id DESC);
            """
        )

        # Seed default watchlist (insert-ignore so user edits survive restarts)
        for item in DEFAULT_WATCHLIST:
            conn.execute(
                """
                INSERT OR IGNORE INTO watchlist_assets(
                    symbol, name, asset_type, board, module, is_t0, enabled,
                    intraday_t_enabled, tail_buy_enabled, t_thresh_pct,
                    target_weight_def, target_weight_off, note
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    item["symbol"],
                    item["name"],
                    item["asset_type"],
                    item["board"],
                    item["module"],
                    int(item["is_t0"]),
                    int(item["enabled"]),
                    int(item["intraday_t_enabled"]),
                    int(item["tail_buy_enabled"]),
                    float(item["t_thresh_pct"]),
                    float(item["target_weight_def"]),
                    float(item["target_weight_off"]),
                    item["note"],
                ),
            )

        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        for k, v in DEFAULT_SETTINGS.items():
            conn.execute(
                "INSERT OR IGNORE INTO app_settings(key, value_json, updated_at) VALUES (?, ?, ?)",
                (k, json.dumps(v, ensure_ascii=False), now),
            )


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------
def get_settings(db_path: Path | str | None = None) -> dict[str, Any]:
    out = dict(DEFAULT_SETTINGS)
    with get_conn(db_path) as conn:
        for row in conn.execute("SELECT key, value_json FROM app_settings").fetchall():
            try:
                out[row["key"]] = json.loads(row["value_json"])
            except Exception:
                continue
    return out


def update_settings(updates: dict[str, Any], db_path: Path | str | None = None) -> dict[str, Any]:
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with get_conn(db_path) as conn:
        for k, v in updates.items():
            conn.execute(
                """
                INSERT INTO app_settings(key, value_json, updated_at) VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at
                """,
                (k, json.dumps(v, ensure_ascii=False), now),
            )
    return get_settings(db_path)


# ---------------------------------------------------------------------------
# Watchlist
# ---------------------------------------------------------------------------
def get_watchlist(enabled_only: bool = False, db_path: Path | str | None = None) -> list[dict[str, Any]]:
    sql = "SELECT * FROM watchlist_assets"
    if enabled_only:
        sql += " WHERE enabled = 1"
    sql += " ORDER BY CASE module WHEN 'benchmark' THEN 0 WHEN 'defense' THEN 1 WHEN 'cross_asset' THEN 2 WHEN 'offense' THEN 3 ELSE 4 END, enabled DESC, symbol ASC"
    with get_conn(db_path) as conn:
        return [dict(r) for r in conn.execute(sql).fetchall()]


def upsert_watchlist_asset(asset: dict[str, Any], db_path: Path | str | None = None) -> None:
    with get_conn(db_path) as conn:
        conn.execute(
            """
            INSERT INTO watchlist_assets(
                symbol, name, asset_type, board, module, is_t0, enabled,
                intraday_t_enabled, tail_buy_enabled, t_thresh_pct,
                target_weight_def, target_weight_off, note
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(symbol) DO UPDATE SET
                name=excluded.name,
                asset_type=excluded.asset_type,
                board=excluded.board,
                module=excluded.module,
                is_t0=excluded.is_t0,
                enabled=excluded.enabled,
                intraday_t_enabled=excluded.intraday_t_enabled,
                tail_buy_enabled=excluded.tail_buy_enabled,
                t_thresh_pct=excluded.t_thresh_pct,
                target_weight_def=excluded.target_weight_def,
                target_weight_off=excluded.target_weight_off,
                note=excluded.note
            """,
            (
                asset["symbol"],
                asset["name"],
                asset.get("asset_type", "stock"),
                asset.get("board", "main"),
                asset.get("module", "offense"),
                int(asset.get("is_t0", 0)),
                int(asset.get("enabled", 1)),
                int(asset.get("intraday_t_enabled", 0)),
                int(asset.get("tail_buy_enabled", 0)),
                float(asset.get("t_thresh_pct", 1.5)),
                float(asset.get("target_weight_def", 0.0)),
                float(asset.get("target_weight_off", 0.0)),
                asset.get("note", ""),
            ),
        )


def set_watchlist_enabled(symbol: str, enabled: bool, db_path: Path | str | None = None) -> None:
    with get_conn(db_path) as conn:
        conn.execute("UPDATE watchlist_assets SET enabled = ? WHERE symbol = ?", (1 if enabled else 0, symbol))


# ---------------------------------------------------------------------------
# Daily & 15m Bars + Intraday Snapshots
# ---------------------------------------------------------------------------
def upsert_daily_bars(symbol: str, bars: list[dict[str, Any]], db_path: Path | str | None = None) -> int:
    if not bars:
        return 0
    rows = [
        (
            symbol,
            b["date"],
            float(b["open"]),
            float(b["high"]),
            float(b["low"]),
            float(b["close"]),
            float(b.get("volume", b.get("vol", 0.0))),
            float(b.get("amount", 0.0)),
        )
        for b in bars
    ]
    with get_conn(db_path) as conn:
        conn.executemany(
            """
            INSERT INTO daily_bars(symbol, date, open, high, low, close, volume, amount)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(symbol, date) DO UPDATE SET
                open=excluded.open, high=excluded.high, low=excluded.low,
                close=excluded.close, volume=excluded.volume, amount=excluded.amount
            """,
            rows,
        )
    return len(rows)


def get_daily_bars(symbol: str, start_date: str | None = None, limit: int | None = None, db_path: Path | str | None = None) -> list[dict[str, Any]]:
    params: list[Any] = [symbol]
    sql = "SELECT date, open, high, low, close, volume, amount FROM daily_bars WHERE symbol = ?"
    if start_date:
        sql += " AND date >= ?"
        params.append(start_date)
    if limit:
        sql = f"SELECT * FROM ({sql} ORDER BY date DESC LIMIT ?) ORDER BY date ASC"
        params.append(int(limit))
    else:
        sql += " ORDER BY date ASC"
    with get_conn(db_path) as conn:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]


def upsert_min15_bars(symbol: str, bars: list[dict[str, Any]], db_path: Path | str | None = None) -> int:
    if not bars:
        return 0
    rows = [
        (symbol, b["dt"], float(b["open"]), float(b["high"]), float(b["low"]), float(b["close"]), float(b.get("volume", 0.0)))
        for b in bars
    ]
    with get_conn(db_path) as conn:
        conn.executemany(
            """
            INSERT INTO min15_bars(symbol, dt, open, high, low, close, volume)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(symbol, dt) DO UPDATE SET
                open=excluded.open, high=excluded.high, low=excluded.low,
                close=excluded.close, volume=excluded.volume
            """,
            rows,
        )
    return len(rows)


def get_min15_bars(symbol: str, limit: int = 1200, db_path: Path | str | None = None) -> list[dict[str, Any]]:
    with get_conn(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM (SELECT dt, open, high, low, close, volume FROM min15_bars WHERE symbol = ? ORDER BY dt DESC LIMIT ?) ORDER BY dt ASC",
            (symbol, limit),
        ).fetchall()
        return [dict(r) for r in rows]


def save_intraday_snapshots(snaps: list[dict[str, Any]], db_path: Path | str | None = None) -> int:
    if not snaps:
        return 0
    rows = [
        (
            s["symbol"],
            s["trade_date"],
            s["ts"],
            float(s["price"]),
            float(s["prev_close"]),
            float(s["vwap"]),
            float(s["high"]),
            float(s["low"]),
            float(s["pct_chg"]),
            float(s["amp_pct"]),
            float(s.get("amount", 0.0)),
        )
        for s in snaps
    ]
    with get_conn(db_path) as conn:
        conn.executemany(
            """
            INSERT OR REPLACE INTO intraday_snapshots(
                symbol, trade_date, ts, price, prev_close, vwap, high, low, pct_chg, amp_pct, amount
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )
    return len(rows)


def get_intraday_snapshots(trade_date: str, symbols: list[str] | None = None, db_path: Path | str | None = None) -> list[dict[str, Any]]:
    params: list[Any] = [trade_date]
    sql = "SELECT * FROM intraday_snapshots WHERE trade_date = ?"
    if symbols:
        marks = ",".join("?" for _ in symbols)
        sql += f" AND symbol IN ({marks})"
        params.extend(symbols)
    sql += " ORDER BY ts ASC"
    with get_conn(db_path) as conn:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]


# ---------------------------------------------------------------------------
# Signals & Sync Status
# ---------------------------------------------------------------------------
def insert_signal(sig: dict[str, Any], db_path: Path | str | None = None) -> int:
    with get_conn(db_path) as conn:
        cur = conn.execute(
            """
            INSERT INTO signal_events(
                created_at, trade_date, symbol, name, signal_type, direction, title,
                trigger_price, target_price, stop_price, suggested_shares,
                expected_edge_pct, est_cost_pct, cost_pass, confidence,
                pushed, push_channel, user_status, reason_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                sig["created_at"],
                sig["trade_date"],
                sig["symbol"],
                sig["name"],
                sig["signal_type"],
                sig["direction"],
                sig["title"],
                float(sig["trigger_price"]),
                sig.get("target_price"),
                sig.get("stop_price"),
                int(sig.get("suggested_shares", 0)),
                float(sig.get("expected_edge_pct", 0.0)),
                float(sig.get("est_cost_pct", 0.0)),
                1 if sig.get("cost_pass", True) else 0,
                sig.get("confidence", "medium"),
                1 if sig.get("pushed", False) else 0,
                sig.get("push_channel", ""),
                sig.get("user_status", "pending"),
                json.dumps(sig.get("reasons", {}), ensure_ascii=False),
            ),
        )
        return int(cur.lastrowid or 0)


def get_signals(trade_date: str | None = None, limit: int = 100, db_path: Path | str | None = None) -> list[dict[str, Any]]:
    params: list[Any] = []
    sql = "SELECT * FROM signal_events"
    if trade_date:
        sql += " WHERE trade_date = ?"
        params.append(trade_date)
    sql += " ORDER BY created_at DESC, id DESC LIMIT ?"
    params.append(int(limit))
    with get_conn(db_path) as conn:
        out = []
        for r in conn.execute(sql, params).fetchall():
            item = dict(r)
            try:
                item["reasons"] = json.loads(item.get("reason_json") or "{}")
            except Exception:
                item["reasons"] = {}
            out.append(item)
        return out


def update_signal_status(signal_id: int, status: str, db_path: Path | str | None = None) -> None:
    with get_conn(db_path) as conn:
        conn.execute("UPDATE signal_events SET user_status = ? WHERE id = ?", (status, int(signal_id)))


def mark_signal_pushed(signal_id: int, channel: str, db_path: Path | str | None = None) -> None:
    with get_conn(db_path) as conn:
        conn.execute("UPDATE signal_events SET pushed = 1, push_channel = ? WHERE id = ?", (channel, int(signal_id)))


def get_recent_pushed_signals(trade_date: str, symbol: str | None = None, signal_type: str | None = None, db_path: Path | str | None = None) -> list[dict[str, Any]]:
    params: list[Any] = [trade_date]
    sql = "SELECT * FROM signal_events WHERE trade_date = ? AND pushed = 1"
    if symbol:
        sql += " AND symbol = ?"
        params.append(symbol)
    if signal_type:
        sql += " AND signal_type = ?"
        params.append(signal_type)
    sql += " ORDER BY created_at DESC"
    with get_conn(db_path) as conn:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]


def set_sync_status(key: str, status: str, detail: str = "", db_path: Path | str | None = None) -> None:
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with get_conn(db_path) as conn:
        conn.execute(
            """
            INSERT INTO sync_status(key, status, updated_at, detail) VALUES (?, ?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET status=excluded.status, updated_at=excluded.updated_at, detail=excluded.detail
            """,
            (key, status, now, detail),
        )


def get_all_sync_status(db_path: Path | str | None = None) -> dict[str, dict[str, Any]]:
    with get_conn(db_path) as conn:
        return {r["key"]: dict(r) for r in conn.execute("SELECT * FROM sync_status").fetchall()}
