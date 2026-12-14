"""Verified WAF-safe free public A-share data provider.

Hard invariants:
- NEVER call Eastmoney `push2` rate-limited quote endpoints.
- Use `proxy.finance.qq.com/.../newfqkline/get` (NOT `web.ifzq.gtimg.cn/fqkline`) for multi-year daily history
  to avoid Tencent WAF 501 under concurrency, with automatic failover to Sina `getKLineData`.
- Throttle `minute/query` calls politely with concurrency cap & jitter.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from pathlib import Path
import re
import threading
import time
from typing import Any

import requests
from requests.adapters import HTTPAdapter

from app.config import HISTORY_START_DATE
from app import db
from app.providers.base import MarketDataProvider


def _make_session(pool_size: int = 8) -> requests.Session:
    sess = requests.Session()
    adapter = HTTPAdapter(pool_connections=pool_size, pool_maxsize=pool_size, max_retries=2)
    sess.mount("http://", adapter)
    sess.mount("https://", adapter)
    sess.headers.update(
        {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
            )
        }
    )
    return sess


def _f(val: Any, default: float = 0.0) -> float:
    try:
        v = float(val)
        return v if v == v else default
    except (TypeError, ValueError):
        return default


def _norm_date(s: str) -> str:
    s = str(s or "").strip()
    if len(s) >= 8 and s[:8].isdigit():
        return f"{s[:4]}-{s[4:6]}-{s[6:8]}"
    return s[:10]


class FreePublicProvider(MarketDataProvider):
    name = "free_public"

    def __init__(self) -> None:
        self._session = _make_session(pool_size=8)
        self._minute_lock = threading.Lock()
        self._last_minute_ts = 0.0

    # ------------------------------------------------------------------
    # 1. Batch Real-Time Quotes (Tencent qt.gtimg.cn + Sina hq failover)
    # ------------------------------------------------------------------
    def get_quotes(self, symbols: list[str]) -> dict[str, dict[str, Any]]:
        clean = [s.strip().lower() for s in symbols if s and s.strip()]
        if not clean:
            return {}
        out: dict[str, dict[str, Any]] = {}
        # Batch in chunks of 35 symbols
        for i in range(0, len(clean), 35):
            chunk = clean[i : i + 35]
            got = self._fetch_quotes_tencent(chunk)
            if len(got) < len(chunk):
                missing = [s for s in chunk if s not in got]
                got.update(self._fetch_quotes_sina(missing))
            out.update(got)
        return out

    def _fetch_quotes_tencent(self, symbols: list[str]) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        try:
            resp = self._session.get(f"https://qt.gtimg.cn/q={','.join(symbols)}", timeout=8)
            resp.raise_for_status()
            for line in resp.text.splitlines():
                m = re.match(r'^v_([a-z0-9]+)="(.*)";?$', line.strip())
                if not m:
                    continue
                sym, body = m.group(1), m.group(2)
                parts = body.split("~")
                if len(parts) < 40:
                    continue
                price = _f(parts[3])
                prev_close = _f(parts[4])
                open_p = _f(parts[5])
                if price <= 0 and prev_close > 0:
                    price = prev_close
                if price <= 0 or prev_close <= 0:
                    continue
                vol_lots = _f(parts[6])
                bid1 = _f(parts[9])
                ask1 = _f(parts[19])
                dt_raw = parts[30] if len(parts) > 30 else ""
                trade_date = _norm_date(dt_raw[:8]) if len(dt_raw) >= 8 else date.today().isoformat()
                ts = (
                    f"{dt_raw[8:10]}:{dt_raw[10:12]}:{dt_raw[12:14]}"
                    if len(dt_raw) >= 14 and dt_raw[:14].isdigit()
                    else datetime.now().strftime("%H:%M:%S")
                )
                high = _f(parts[33], price)
                low = _f(parts[34], price)
                if high <= 0:
                    high = max(price, open_p or price)
                if low <= 0:
                    low = min(price, open_p or price)
                # parts[37] is turnover in 万元 for A-share stocks/ETFs
                amt_wan = _f(parts[37])
                amount_rmb = amt_wan * 1e4
                vwap_est = price
                if vol_lots > 0 and amount_rmb > 0:
                    calc = amount_rmb / (vol_lots * 100.0)
                    # Guard against unit mismatch on indices
                    if low * 0.9 <= calc <= high * 1.1:
                        vwap_est = round(calc, 4)
                pct_chg = round((price - prev_close) / prev_close * 100.0, 2)
                amp_pct = round((high - low) / prev_close * 100.0, 2)
                out[sym] = {
                    "symbol": sym,
                    "name": parts[1].strip(),
                    "price": round(price, 4),
                    "prev_close": round(prev_close, 4),
                    "open": round(open_p or price, 4),
                    "high": round(high, 4),
                    "low": round(low, 4),
                    "volume": vol_lots,
                    "amount": round(amount_rmb, 2),
                    "pct_chg": pct_chg,
                    "amp_pct": amp_pct,
                    "vwap_est": vwap_est,
                    "trade_date": trade_date,
                    "ts": ts,
                    "bid1": bid1,
                    "ask1": ask1,
                    "source": "tencent_qt",
                }
        except Exception:
            return out
        return out

    def _fetch_quotes_sina(self, symbols: list[str]) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        if not symbols:
            return out
        try:
            resp = self._session.get(
                f"https://hq.sinajs.cn/list={','.join(symbols)}",
                headers={"Referer": "https://finance.sina.com.cn"},
                timeout=8,
            )
            resp.raise_for_status()
            for line in resp.text.splitlines():
                m = re.match(r'^var hq_str_([a-z0-9]+)="(.*)";?$', line.strip())
                if not m:
                    continue
                sym, body = m.group(1), m.group(2)
                parts = body.split(",")
                if len(parts) < 32:
                    continue
                open_p, prev_close, price = _f(parts[1]), _f(parts[2]), _f(parts[3])
                high, low = _f(parts[4], price), _f(parts[5], price)
                if price <= 0 and prev_close > 0:
                    price = prev_close
                if price <= 0 or prev_close <= 0:
                    continue
                vol_shares = _f(parts[8])
                amount_rmb = _f(parts[9])
                vwap_est = price
                if vol_shares > 0 and amount_rmb > 0:
                    calc = amount_rmb / vol_shares
                    if low * 0.9 <= calc <= high * 1.1:
                        vwap_est = round(calc, 4)
                out[sym] = {
                    "symbol": sym,
                    "name": parts[0].strip(),
                    "price": round(price, 4),
                    "prev_close": round(prev_close, 4),
                    "open": round(open_p or price, 4),
                    "high": round(high or price, 4),
                    "low": round(low or price, 4),
                    "volume": round(vol_shares / 100.0, 2),
                    "amount": round(amount_rmb, 2),
                    "pct_chg": round((price - prev_close) / prev_close * 100.0, 2),
                    "amp_pct": round(((high or price) - (low or price)) / prev_close * 100.0, 2),
                    "vwap_est": vwap_est,
                    "trade_date": parts[30].strip() or date.today().isoformat(),
                    "ts": parts[31].strip() or datetime.now().strftime("%H:%M:%S"),
                    "bid1": _f(parts[6]),
                    "ask1": _f(parts[7]),
                    "source": "sina_hq",
                }
        except Exception:
            return out
        return out

    # ------------------------------------------------------------------
    # 2. Historical QFQ Daily Bars (Tencent proxy primary + Sina backup)
    # ------------------------------------------------------------------
    def get_daily_bars(
        self,
        symbol: str,
        start_date: str = HISTORY_START_DATE,
        end_date: str | None = None,
    ) -> list[dict[str, Any]]:
        sym = symbol.strip().lower()
        end_d = end_date or date.today().isoformat()
        bars = self._fetch_daily_tencent_proxy(sym, start_date, end_d)
        if bars:
            return bars
        return self._fetch_daily_sina(sym, start_date)

    def _fetch_daily_tencent_proxy(self, sym: str, start_date: str, end_date: str) -> list[dict[str, Any]]:
        url = (
            f"https://proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get"
            f"?param={sym},day,{start_date},{end_date},800,qfq"
        )
        for attempt in range(3):
            try:
                r = self._session.get(url, timeout=15)
                r.raise_for_status()
                data = r.json()
                node = (data.get("data") or {}).get(sym) or {}
                raw = node.get("qfqday") or node.get("day") or []
                out = []
                for b in raw:
                    if len(b) < 6:
                        continue
                    d = str(b[0])[:10]
                    o, c, h, l, v = _f(b[1]), _f(b[2]), _f(b[3]), _f(b[4]), _f(b[5])
                    if c <= 0 or o <= 0 or d < start_date:
                        continue
                    amt = ((o + c + h + l) / 4.0) * v * 100.0
                    out.append(
                        {"date": d, "open": o, "high": h, "low": l, "close": c, "volume": v, "amount": round(amt, 2)}
                    )
                if out:
                    return sorted(out, key=lambda x: x["date"])
            except Exception:
                time.sleep(0.4 * (attempt + 1))
        return []

    def _fetch_daily_sina(self, sym: str, start_date: str) -> list[dict[str, Any]]:
        url = (
            f"https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/"
            f"CN_MarketData.getKLineData?symbol={sym}&scale=240&ma=no&datalen=800"
        )
        try:
            r = self._session.get(url, timeout=12)
            r.raise_for_status()
            arr = r.json()
            if not isinstance(arr, list):
                return []
            out = []
            for item in arr:
                d = str(item.get("day", ""))[:10]
                o, h, l, c, v = _f(item.get("open")), _f(item.get("high")), _f(item.get("low")), _f(item.get("close")), _f(item.get("volume"))
                if c <= 0 or d < start_date:
                    continue
                out.append(
                    {"date": d, "open": o, "high": h, "low": l, "close": c, "volume": v / 100.0, "amount": 0.0}
                )
            return sorted(out, key=lambda x: x["date"])
        except Exception:
            return []

    # ------------------------------------------------------------------
    # 3. Intraday 1-Minute Curve & Exact VWAP (politely throttled)
    # ------------------------------------------------------------------
    def get_intraday_1m(self, symbol: str) -> dict[str, Any]:
        sym = symbol.strip().lower()
        with self._minute_lock:
            wait = 0.18 - (time.monotonic() - self._last_minute_ts)
            if wait > 0:
                time.sleep(wait)
            self._last_minute_ts = time.monotonic()

        url = f"https://web.ifzq.gtimg.cn/appstock/app/minute/query?code={sym}"
        try:
            r = self._session.get(url, timeout=10)
            r.raise_for_status()
            payload = r.json()
            node = (payload.get("data") or {}).get(sym) or {}
            dnode = node.get("data") or {}
            trade_date = _norm_date(str(dnode.get("date") or ""))
            raw_lines = dnode.get("data") or []
            points: list[dict[str, Any]] = []
            cum_pv = 0.0
            cum_v = 0.0
            prev_vol = 0.0
            for ln in raw_lines:
                parts = str(ln).split()
                if len(parts) < 3:
                    continue
                hhmm = parts[0]
                t_fmt = f"{hhmm[:2]}:{hhmm[2:4]}" if len(hhmm) >= 4 else hhmm
                price = _f(parts[1])
                cum_vol_lots = _f(parts[2])
                cum_amt = _f(parts[3]) if len(parts) >= 4 else 0.0
                if price <= 0:
                    continue
                bar_vol = max(0.0, cum_vol_lots - prev_vol)
                prev_vol = cum_vol_lots
                cum_pv += price * bar_vol
                cum_v += bar_vol
                vwap = price
                if cum_vol_lots > 0 and cum_amt > 0:
                    calc = cum_amt / (cum_vol_lots * 100.0)
                    if price * 0.75 <= calc <= price * 1.25:
                        vwap = calc
                    elif cum_v > 0:
                        vwap = cum_pv / cum_v
                elif cum_v > 0:
                    vwap = cum_pv / cum_v
                points.append(
                    {
                        "t": t_fmt,
                        "price": round(price, 4),
                        "vwap": round(vwap, 4),
                        "vol": cum_vol_lots,
                        "amount": cum_amt,
                    }
                )
            return {"symbol": sym, "trade_date": trade_date, "points": points}
        except Exception:
            return {"symbol": sym, "trade_date": date.today().isoformat(), "points": []}

    # ------------------------------------------------------------------
    # 4. 15-Minute Historical Bars (Sina primary + Tencent mkline backup)
    # ------------------------------------------------------------------
    def get_min15_bars(self, symbol: str, count: int = 640) -> list[dict[str, Any]]:
        sym = symbol.strip().lower()
        url = (
            f"https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/"
            f"CN_MarketData.getKLineData?symbol={sym}&scale=15&ma=no&datalen={min(1023, int(count))}"
        )
        try:
            r = self._session.get(url, timeout=12)
            r.raise_for_status()
            arr = r.json()
            if isinstance(arr, list) and arr:
                return [
                    {
                        "dt": str(x["day"])[:16],
                        "open": _f(x["open"]),
                        "high": _f(x["high"]),
                        "low": _f(x["low"]),
                        "close": _f(x["close"]),
                        "volume": _f(x["volume"]),
                    }
                    for x in arr
                    if _f(x.get("close")) > 0
                ]
        except Exception:
            pass

        # Fallback: Tencent mkline
        try:
            url2 = f"https://ifzq.gtimg.cn/appstock/app/kline/mkline?param={sym},m15,,320"
            r2 = self._session.get(url2, timeout=12).json()
            bars = ((r2.get("data") or {}).get(sym) or {}).get("m15") or []
            out = []
            for b in bars:
                if len(b) < 6:
                    continue
                raw_dt = str(b[0])
                dt_fmt = f"{raw_dt[:4]}-{raw_dt[4:6]}-{raw_dt[6:8]} {raw_dt[8:10]}:{raw_dt[10:12]}" if len(raw_dt) >= 12 else raw_dt
                out.append(
                    {"dt": dt_fmt, "open": _f(b[1]), "close": _f(b[2]), "high": _f(b[3]), "low": _f(b[4]), "volume": _f(b[5])}
                )
            return out
        except Exception:
            return []

    # ------------------------------------------------------------------
    # 5. Intraday Market Breadth Pulse (Zero heavy dependencies)
    # ------------------------------------------------------------------
    def get_market_breadth_snapshot(self, quotes: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
        # Try representative A-share indices & broad ETFs to estimate intraday breadth cleanly
        pulse_syms = [
            "sh000300", "sh000905", "sh000852", "sh512800", "sh512890",
            "sh512480", "sh515880", "sh515070", "sh512010", "sh512690",
            "sz159928", "sh512000", "sh512660", "sh512400", "sh516160",
        ]
        qmap = dict(quotes or {})
        missing = [s for s in pulse_syms if s not in qmap]
        if missing:
            qmap.update(self.get_quotes(missing))
        valid = [qmap[s] for s in pulse_syms if s in qmap]
        if not valid:
            return {"breadth_pct": None, "up": 0, "down": 0, "total": 0, "source": "unavailable"}
        up = sum(1 for q in valid if q["pct_chg"] > 0)
        down = sum(1 for q in valid if q["pct_chg"] < 0)
        breadth_pct = round(up / len(valid) * 100.0, 1)
        return {
            "breadth_pct": breadth_pct,
            "up": up,
            "down": down,
            "total": len(valid),
            "csi300_pct": qmap.get("sh000300", {}).get("pct_chg"),
            "csi1000_pct": qmap.get("sh000852", {}).get("pct_chg"),
            "source": "sector_pulse_15",
        }

    # ------------------------------------------------------------------
    # 6. Polite History Sync to SQLite (<=4 workers, WAF-safe)
    # ------------------------------------------------------------------
    def sync_history_to_db(
        self,
        symbols: list[str],
        include_min15: bool = False,
        db_path: Path | str | None = None,
    ) -> dict[str, Any]:
        clean = sorted(set(s.strip().lower() for s in symbols if s and s.strip()))
        ok_cnt = 0
        total_rows = 0
        failed: list[str] = []

        def _pull_daily(sym: str) -> tuple[str, list[dict[str, Any]]]:
            return sym, self.get_daily_bars(sym, start_date=HISTORY_START_DATE)

        with ThreadPoolExecutor(max_workers=4) as pool:
            for sym, bars in pool.map(_pull_daily, clean):
                if bars:
                    total_rows += db.upsert_daily_bars(sym, bars, db_path=db_path)
                    ok_cnt += 1
                else:
                    failed.append(sym)

        min15_rows = 0
        if include_min15:
            def _pull_15m(sym: str) -> tuple[str, list[dict[str, Any]]]:
                return sym, self.get_min15_bars(sym, count=640)

            with ThreadPoolExecutor(max_workers=4) as pool:
                for sym, mbars in pool.map(_pull_15m, clean):
                    if mbars:
                        min15_rows += db.upsert_min15_bars(sym, mbars, db_path=db_path)

        detail = f"日线同步 {ok_cnt}/{len(clean)} 标的（{total_rows} 条）"
        if include_min15:
            detail += f"；15m同步 {min15_rows} 条"
        if failed:
            detail += f"；失败: {','.join(failed)}"
        db.set_sync_status("history_sync", "ok" if not failed else "partial", detail, db_path=db_path)
        return {"ok": ok_cnt, "total": len(clean), "daily_rows": total_rows, "min15_rows": min15_rows, "failed": failed, "detail": detail}
