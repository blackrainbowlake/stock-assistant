"""Read-only SQLite WAL bridge to market-radar/data/market.db for 3-layer traffic lights.

Zero runtime coupling: never starts or calls market-radar's FastAPI web server.
Gracefully degrades to local CSI 300 + live breadth fallback if market.db is absent or unreadable.
"""

from __future__ import annotations

from bisect import bisect_right
from collections import defaultdict
from datetime import date, datetime
import math
from pathlib import Path
import sqlite3
from typing import Any

from app.config import BENCHMARK_SYMBOL, VOLUME_RATIO_WINDOW, find_market_radar_db
from app import db


MR_START_DATE = "2018-01-01"


def _clean(vals: list[float | None]) -> list[float]:
    return [float(v) for v in vals if v is not None and not math.isnan(v) and not math.isinf(v)]


def _quantile(vals: list[float], q: float) -> float | None:
    if not vals:
        return None
    s = sorted(vals)
    idx = (len(s) - 1) * q
    lo, hi = int(math.floor(idx)), int(math.ceil(idx))
    return s[lo] if lo == hi else s[lo] + (s[hi] - s[lo]) * (idx - lo)


def _pct_rank(vals: list[float], v: float | None) -> float | None:
    if v is None or not vals:
        return None
    s = sorted(vals)
    return round(bisect_right(s, v) / len(s) * 100.0, 1)


def _ma(vals: list[float | None], window: int) -> list[float | None]:
    out: list[float | None] = []
    buf: list[float] = []
    for v in vals:
        if v is None or math.isnan(v):
            out.append(None)
            continue
        buf.append(float(v))
        if len(buf) > window:
            buf.pop(0)
        out.append(round(sum(buf) / len(buf), 4) if len(buf) >= max(2, window // 2) else None)
    return out


def _trend(vals: list[float | None], lookback: int = 20, threshold_pct: float = 1.5) -> str:
    c = _clean(vals)
    if len(c) < max(6, lookback):
        return "走平"
    recent = sum(c[-min(5, len(c)):]) / min(5, len(c))
    prev_slice = c[-lookback : -max(1, lookback // 3)]
    if not prev_slice:
        return "走平"
    prev = sum(prev_slice) / len(prev_slice)
    if prev == 0:
        return "走平"
    chg = (recent - prev) / abs(prev) * 100.0
    if chg > threshold_pct:
        return "上行"
    if chg < -threshold_pct:
        return "下行"
    return "走平"


def _latest(vals: list[float | None]) -> float | None:
    for v in reversed(vals):
        if v is not None:
            return float(v)
    return None


def _query_series(conn: sqlite3.Connection, metric: str, start_date: str | None = None) -> list[tuple[str, float]]:
    if start_date:
        rows = conn.execute(
            "SELECT date, value FROM series_points WHERE metric = ? AND date >= ? AND value IS NOT NULL ORDER BY date ASC",
            (metric, start_date),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT date, value FROM series_points WHERE metric = ? AND value IS NOT NULL ORDER BY date ASC",
            (metric,),
        ).fetchall()
    return [(str(r[0]), float(r[1])) for r in rows]


def _read_from_market_radar_db(mr_db_path: Path) -> dict[str, Any]:
    uri = f"file:{mr_db_path.as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    try:
        csi_rows = _query_series(conn, "csi300_close", MR_START_DATE)
        csi_map = {d: v for d, v in csi_rows}
        latest_date = csi_rows[-1][0] if csi_rows else None

        # --- LAYER 1: ENVIRONMENT ---
        env_score = 0
        pe_rows = _query_series(conn, "csi300_pe_ttm")
        pe_vals = [v for _, v in pe_rows]
        pe_lv = pe_vals[-1] if pe_vals else None
        pe_lpct = _pct_rank(pe_vals, pe_lv)
        if pe_lpct is not None:
            if pe_lpct <= 30:
                env_score += 1
            elif pe_lpct >= 70:
                env_score -= 1

        cn10_rows = _query_series(conn, "cn_10y_yield", MR_START_DATE)
        cn10_vals = [v for _, v in cn10_rows]
        cn10_lv = cn10_vals[-1] if cn10_vals else None
        cn10_trend = _trend(cn10_vals, 40, 2.0)
        if cn10_trend == "下行":
            env_score += 1
        elif cn10_trend == "上行":
            env_score -= 1

        dr_rows = _query_series(conn, "dr007", MR_START_DATE)
        omo_map = dict(_query_series(conn, "pboc_omo_7d", MR_START_DATE))
        dr_vals = [v for _, v in dr_rows]
        dr_ma20 = _ma(dr_vals, 20)
        dr_ma20_lv = _latest(dr_ma20)
        omo_lv = omo_map.get(dr_rows[-1][0]) if dr_rows else None
        if dr_ma20_lv is not None and omo_lv is not None:
            diff_bp = (dr_ma20_lv - omo_lv) * 100.0
            if diff_bp <= 15:
                env_score += 1
            elif diff_bp >= 35:
                env_score -= 1

        fx_rows = _query_series(conn, "usdcnh", MR_START_DATE)
        fx_vals = [v for _, v in fx_rows]
        fx_lv = fx_vals[-1] if fx_vals else None
        fx_trend = _trend(fx_vals, 20, 0.6)
        if fx_trend == "下行":
            env_score += 1
        elif fx_trend == "上行":
            env_score -= 1

        if env_score >= 2:
            env_light, env_label = "green", "流动性偏宽松 · 水位友好"
        elif env_score <= -2:
            env_light, env_label = "red", "资金面偏紧 · 外部约束升温"
        else:
            env_light, env_label = "yellow", "中性偏温和 · 紧平衡观察"

        # --- LAYER 2: STRUCTURE ---
        struct_val_score = 0
        struct_flow_score = 0

        buf_vals = [v for _, v in _query_series(conn, "buffett_ratio")]
        eq_vals = [v for _, v in _query_series(conn, "all_a_eq_pe")]
        buf_lpct = _pct_rank(buf_vals, buf_vals[-1] if buf_vals else None)
        eq_lpct = _pct_rank(eq_vals, eq_vals[-1] if eq_vals else None)
        if buf_lpct is not None and eq_lpct is not None:
            avg_pct = (buf_lpct + eq_lpct) / 2.0
            if avg_pct <= 35:
                struct_val_score += 1
            elif avg_pct >= 75:
                struct_val_score -= 1

        erp_vals = [v for _, v in _query_series(conn, "erp_spread")]
        erp_lv = erp_vals[-1] if erp_vals else None
        erp_p20, erp_p80 = _quantile(erp_vals, 0.20), _quantile(erp_vals, 0.80)
        if erp_lv is not None and erp_p80 is not None and erp_p20 is not None:
            if erp_lv >= erp_p80:
                struct_val_score += 2
            elif erp_lv <= erp_p20:
                struct_val_score -= 2

        # Broad-base ETF shares 1M growth rate
        etf_rows = conn.execute(
            "SELECT date, code, shares FROM etf_shares WHERE date >= ? ORDER BY date ASC", (MR_START_DATE,)
        ).fetchall()
        etf_by_d: dict[str, float] = defaultdict(float)
        for d, _, sh in etf_rows:
            if sh is not None:
                etf_by_d[str(d)] += float(sh)
        etf_dates = sorted(etf_by_d.keys())
        etf_totals = [etf_by_d[d] for d in etf_dates]
        etf_rates: list[float] = []
        for i, d in enumerate(etf_dates):
            cur = etf_totals[i]
            if cur <= 0:
                continue
            prev_val = None
            d_ord = int(d[:4]) * 365 + int(d[5:7]) * 30 + int(d[8:10])
            for j in range(i - 1, -1, -1):
                dj = etf_dates[j]
                if d_ord - (int(dj[:4]) * 365 + int(dj[5:7]) * 30 + int(dj[8:10])) >= 25:
                    prev_val = etf_totals[j]
                    break
            if prev_val and prev_val > 0:
                etf_rates.append(round((cur - prev_val) / prev_val * 100.0, 2))
        etf_rate_lv = etf_rates[-1] if etf_rates else None
        etf_p20, etf_p80 = _quantile(etf_rates, 0.20), _quantile(etf_rates, 0.80)
        if etf_rate_lv is not None and etf_p80 is not None and etf_p20 is not None:
            if etf_rate_lv >= etf_p80:
                struct_flow_score += 2
            elif etf_rate_lv <= etf_p20:
                struct_flow_score -= 2

        # IF Futures annualized basis
        if_rows = _query_series(conn, "if_main_close", MR_START_DATE)
        if_ann = []
        for d, fut in if_rows:
            sp = csi_map.get(d)
            if sp and sp > 0:
                if_ann.append((fut - sp) / sp * 12.0 * 100.0)
        if_ma20_lv = _latest(_ma(if_ann, 20))
        if if_ma20_lv is not None:
            if if_ma20_lv >= -1.0:
                struct_flow_score += 1
            elif if_ma20_lv <= -6.0:
                struct_flow_score -= 1

        # Hang Seng Index MA20/MA60
        hsi_vals = [v for _, v in _query_series(conn, "hsi_close", "2017-11-01")]
        hsi_lv = hsi_vals[-1] if hsi_vals else None
        hsi_m20 = _latest(_ma(hsi_vals, 20))
        hsi_m60 = _latest(_ma(hsi_vals, 60))
        if hsi_lv is not None and hsi_m20 is not None and hsi_m60 is not None:
            if hsi_lv > hsi_m20 and hsi_m20 >= hsi_m60:
                struct_flow_score += 1
            elif hsi_lv < hsi_m20 and hsi_lv < hsi_m60:
                struct_flow_score -= 1

        struct_total = struct_val_score + struct_flow_score
        if struct_flow_score >= 2 and struct_val_score >= 0:
            st_light, st_label = "green", "大资金呈流入迹象 · 结构偏暖"
        elif struct_total <= -2:
            st_light, st_label = "red", "资金流出/估值偏贵 · 结构承压"
        else:
            st_light, st_label = "yellow", "结构分化 · 局部轮动为主"

        # --- LAYER 3: VOLATILITY (Single signal family for breadth/diff/trin + Fixed N=20 VR + PCR) ---
        mb_row = conn.execute(
            "SELECT date, breadth, amount_breadth_diff, trin FROM market_breadth ORDER BY date DESC LIMIT 1"
        ).fetchone()
        br_lv = round(float(mb_row[1]) * 100.0, 1) if (mb_row and mb_row[1] is not None) else None
        diff_lv = round(float(mb_row[2]) * 100.0, 1) if (mb_row and mb_row[2] is not None) else None

        amt_rows = _query_series(conn, "total_market_amount", "2017-11-01")
        vr_lv = None
        if len(amt_rows) > VOLUME_RATIO_WINDOW:
            prev_n = [v for _, v in amt_rows[-(VOLUME_RATIO_WINDOW + 1):-1]]
            avg_n = sum(prev_n) / len(prev_n)
            if avg_n > 0:
                vr_lv = round(amt_rows[-1][1] / avg_n, 2)

        pcr_rows = conn.execute(
            "SELECT vol_pcr FROM option_pcr WHERE underlying = '510050' AND vol_pcr IS NOT NULL ORDER BY date ASC"
        ).fetchall()
        pcr_ma10_lv = _latest(_ma([float(r[0]) for r in pcr_rows], 10))

        if br_lv is not None and vr_lv is not None:
            if br_lv >= 70 and vr_lv >= 1.1:
                vl_light, vl_label = "green", "放量普涨 · 短期情绪强"
            elif br_lv <= 30:
                vl_light, vl_label = "red", "普跌偏弱 · 短期防守为主"
            elif diff_lv is not None and diff_lv >= 8:
                vl_light, vl_label = "yellow", "权重撑盘 · 谨防指数假红"
            else:
                vl_light, vl_label = "yellow", "结构分化 · 震荡整理"
        else:
            vl_light, vl_label = "yellow", "波动层数据待更新"

        # Freshness check
        stale_days = 0
        if latest_date:
            try:
                stale_days = max(0, (date.today() - date.fromisoformat(latest_date)).days)
            except ValueError:
                stale_days = 0

        return {
            "source_mode": "market_radar_db",
            "source_path": str(mr_db_path),
            "data_date": latest_date,
            "stale_days": stale_days,
            "is_stale": stale_days > 4,  # Accounts for weekends/holidays
            "checked_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "layers": {
                "environment": {
                    "title": "环境层(慢变量)",
                    "light": env_light,
                    "label": env_label,
                    "metrics": {
                        "csi300_pe_pct": f"{pe_lpct:.0f}%" if pe_lpct is not None else "--",
                        "cn10y": f"{cn10_lv:.2f}%" if cn10_lv is not None else "--",
                        "dr007_ma20": f"{dr_ma20_lv:.2f}%" if dr_ma20_lv is not None else "--",
                        "usdcnh": f"{fx_lv:.3f}" if fx_lv is not None else "--",
                    },
                },
                "structure": {
                    "title": "结构层(中变量)",
                    "light": st_light,
                    "label": st_label,
                    "metrics": {
                        "erp": f"{erp_lv:.2f}%" if erp_lv is not None else "--",
                        "etf_1m_rate": f"{etf_rate_lv:+.1f}%" if etf_rate_lv is not None else "--",
                        "if_ann_basis": f"{if_ma20_lv:+.1f}%" if if_ma20_lv is not None else "--",
                        "hsi": f"{hsi_lv:.0f}" if hsi_lv is not None else "--",
                    },
                },
                "volatility": {
                    "title": "波动层(快变量)",
                    "light": vl_light,
                    "label": vl_label,
                    "metrics": {
                        "breadth": f"{br_lv:.0f}%" if br_lv is not None else "--",
                        "diff": f"{diff_lv:+.1f}%" if diff_lv is not None else "--",
                        "vol_ratio_20": f"{vr_lv:.2f}" if vr_lv is not None else "--",
                        "option_pcr_10": f"{pcr_ma10_lv:.2f}" if pcr_ma10_lv is not None else "--",
                    },
                    "raw": {
                        "breadth": br_lv,
                        "diff": diff_lv,
                        "vol_ratio_20": vr_lv,
                        "option_pcr_10": pcr_ma10_lv,
                    },
                },
            },
        }
    finally:
        conn.close()


def _fallback_three_layers(
    live_breadth_pct: float | None = None,
    db_path: Path | str | None = None,
    reason: str = "未检测到 market-radar/data/market.db，已降级使用本地沪深300趋势与实时广度",
) -> dict[str, Any]:
    csi_bars = db.get_daily_bars(BENCHMARK_SYMBOL, limit=80, db_path=db_path)
    last_d = csi_bars[-1]["date"] if csi_bars else None
    closes = [b["close"] for b in csi_bars]
    ma20 = sum(closes[-20:]) / 20.0 if len(closes) >= 20 else None
    ma60 = sum(closes[-60:]) / 60.0 if len(closes) >= 60 else None
    cur = closes[-1] if closes else None

    if cur and ma60 and cur >= ma60 * 1.02:
        st_light, st_label = "green", "降级模式 · 沪深300站稳MA60"
    elif cur and ma60 and cur <= ma60 * 0.96:
        st_light, st_label = "red", "降级模式 · 沪深300弱于MA60"
    else:
        st_light, st_label = "yellow", "降级模式 · 沪深300区间震荡"

    if live_breadth_pct is not None:
        if live_breadth_pct >= 70:
            vl_light, vl_label = "green", f"实时广度 {live_breadth_pct:.0f}% · 短期偏强"
        elif live_breadth_pct <= 30:
            vl_light, vl_label = "red", f"实时广度 {live_breadth_pct:.0f}% · 短期防守"
        else:
            vl_light, vl_label = "yellow", f"实时广度 {live_breadth_pct:.0f}% · 结构分化"
    else:
        vl_light, vl_label = "yellow", "降级模式 · 震荡观察"

    return {
        "source_mode": "fallback_live",
        "source_path": "",
        "fallback_reason": reason,
        "data_date": last_d,
        "stale_days": 0,
        "is_stale": False,
        "checked_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "layers": {
            "environment": {
                "title": "环境层(慢变量)",
                "light": "yellow",
                "label": "降级中性 · 待连接市场雷达",
                "metrics": {"mode": "fallback"},
            },
            "structure": {
                "title": "结构层(中变量)",
                "light": st_light,
                "label": st_label,
                "metrics": {
                    "csi300": f"{cur:.1f}" if cur else "--",
                    "ma20": f"{ma20:.1f}" if ma20 else "--",
                    "ma60": f"{ma60:.1f}" if ma60 else "--",
                },
            },
            "volatility": {
                "title": "波动层(快变量)",
                "light": vl_light,
                "label": vl_label,
                "metrics": {"breadth": f"{live_breadth_pct:.0f}%" if live_breadth_pct is not None else "--"},
                "raw": {"breadth": live_breadth_pct, "diff": None, "vol_ratio_20": None, "option_pcr_10": None},
            },
        },
    }


def get_three_layer_status(
    live_breadth_pct: float | None = None,
    override_db_path: str = "",
    db_path: Path | str | None = None,
) -> dict[str, Any]:
    """Read 3-layer signals directly from market-radar SQLite (WAL read-only) with graceful fallback."""
    mr_db = find_market_radar_db(override_db_path)
    if mr_db is not None:
        try:
            payload = _read_from_market_radar_db(mr_db)
            if live_breadth_pct is not None:
                payload["live_intraday_breadth"] = round(live_breadth_pct, 1)
            return payload
        except Exception as exc:
            return _fallback_three_layers(live_breadth_pct, db_path=db_path, reason=f"读取 market.db 异常({exc})，已降级")
    return _fallback_three_layers(live_breadth_pct, db_path=db_path)


def get_historical_breadth_map(override_db_path: str = "", start_date: str = "2023-08-01") -> dict[str, float]:
    """Read historical daily market breadth (%) from market-radar DB for backtesting (returns {} if absent)."""
    mr_db = find_market_radar_db(override_db_path)
    if mr_db is None:
        return {}
    try:
        uri = f"file:{mr_db.as_posix()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=5.0)
        try:
            rows = conn.execute(
                "SELECT date, breadth FROM market_breadth WHERE date >= ? AND breadth IS NOT NULL", (start_date,)
            ).fetchall()
            return {str(r[0]): round(float(r[1]) * 100.0, 2) for r in rows}
        finally:
            conn.close()
    except Exception:
        return {}
