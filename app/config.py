"""Portable configuration, 3-year empirically vetted asset pool, and default risk parameters."""

from __future__ import annotations

from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
DB_PATH = DATA_DIR / "assistant.db"

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8766

# Candidate relative paths to market-radar SQLite DB (read-only WAL bridge, no web service required)
MARKET_RADAR_DB_CANDIDATES: list[Path] = [
    BASE_DIR.parent / "market-radar" / "market-radar" / "data" / "market.db",
    BASE_DIR.parent / "market-radar" / "data" / "market.db",
]

# Fixed methodology constants aligned with market-radar AGENTS.md
VOLUME_RATIO_WINDOW = 20
HISTORY_START_DATE = "2023-08-01"  # Covers 3 full years + MA60 warmup
BENCHMARK_SYMBOL = "sh000300"

# Module metadata
MODULES: dict[str, dict[str, Any]] = {
    "defense": {
        "label": "模块A · A股防守基石",
        "short": "防守基石",
        "color": "#10b981",
        "desc": "唯一与科技3年负相关的A股权益压舱石；大盘跌时扛旗 + 低波ETF日内顺势正T",
    },
    "cross_asset": {
        "label": "模块B · 跨资产T+0稳定器",
        "short": "跨资产T+0",
        "color": "#f59e0b",
        "desc": "免印花税+原生场内T+0，摆脱单一A股周期绑定，且为3年连续盈利尾盘低吸主力池",
    },
    "offense": {
        "label": "模块C · 科技进攻引擎",
        "short": "科技进攻",
        "color": "#38bdf8",
        "desc": "半导体/AI算力高弹性引擎，严格受三层红绿灯与3日MA20滞后带控仓防大回撤",
    },
    "cash": {
        "label": "模块D · 机动现金与补仓池",
        "short": "现金弹药",
        "color": "#94a3b8",
        "desc": "常备30%现金（逆回购R-001/货基），最多20%供尾盘低吸，10%留作补仓安全垫",
    },
}

# 3-Year (2023-12 ~ 2026-12) empirically vetted default watchlist pool
# Note: All default ETFs are non-588xxx cross-market ETFs (NO 500k STAR board permission needed).
# All default stocks are Shanghai/Shenzhen Mainboard (60/00); ChiNext (300) is disabled by default.
DEFAULT_WATCHLIST: list[dict[str, Any]] = [
    # Benchmark (always synced for regime/correlation, not traded)
    {
        "symbol": "sh000300",
        "name": "沪深300",
        "asset_type": "index",
        "board": "index",
        "module": "benchmark",
        "is_t0": 0,
        "enabled": 1,
        "intraday_t_enabled": 0,
        "tail_buy_enabled": 0,
        "t_thresh_pct": 0.0,
        "target_weight_def": 0.0,
        "target_weight_off": 0.0,
        "note": "大盘趋势与3日MA20滞后带基准",
    },
    # Module A: A-Share Defense Core (3Y negative/low corr vs Tech, 3Y all-positive)
    {
        "symbol": "sh512800",
        "name": "银行ETF",
        "asset_type": "etf",
        "board": "etf",
        "module": "defense",
        "is_t0": 0,
        "enabled": 1,
        "intraday_t_enabled": 1,
        "tail_buy_enabled": 1,
        "t_thresh_pct": 0.60,
        "target_weight_def": 0.14,
        "target_weight_off": 0.08,
        "note": "3年+73.8%全正，夏普1.21，与半导体3年负相关(-0.21)，免印花税",
    },
    {
        "symbol": "sh512890",
        "name": "红利低波ETF",
        "asset_type": "etf",
        "board": "etf",
        "module": "defense",
        "is_t0": 0,
        "enabled": 1,
        "intraday_t_enabled": 1,
        "tail_buy_enabled": 1,
        "t_thresh_pct": 0.50,
        "target_weight_def": 0.14,
        "target_weight_off": 0.08,
        "note": "3年+35.3%全正，回撤仅-14.2%，日内顺势正T胜率87.5%",
    },
    {
        "symbol": "sh601398",
        "name": "工商银行",
        "asset_type": "stock",
        "board": "main",
        "module": "defense",
        "is_t0": 0,
        "enabled": 1,
        "intraday_t_enabled": 0,
        "tail_buy_enabled": 0,
        "t_thresh_pct": 2.00,
        "target_weight_def": 0.06,
        "target_weight_off": 0.04,
        "note": "主板大行红利，一手<1000元，3年+144.7%全正，跌日胜率57.5%",
    },
    {
        "symbol": "sh600900",
        "name": "长江电力",
        "asset_type": "stock",
        "board": "main",
        "module": "defense",
        "is_t0": 0,
        "enabled": 1,
        "intraday_t_enabled": 0,
        "tail_buy_enabled": 0,
        "t_thresh_pct": 1.80,
        "target_weight_def": 0.06,
        "target_weight_off": 0.04,
        "note": "主板水电红利，与沪深300零相关(0.00)，跌日胜率58.5%",
    },
    {
        "symbol": "sh601288",
        "name": "农业银行",
        "asset_type": "stock",
        "board": "main",
        "module": "defense",
        "is_t0": 0,
        "enabled": 0,
        "intraday_t_enabled": 0,
        "tail_buy_enabled": 0,
        "t_thresh_pct": 2.00,
        "target_weight_def": 0.0,
        "target_weight_off": 0.0,
        "note": "备选防守主板，一手~750元，3年夏普1.57",
    },
    {
        "symbol": "sh601088",
        "name": "中国神华",
        "asset_type": "stock",
        "board": "main",
        "module": "defense",
        "is_t0": 0,
        "enabled": 0,
        "intraday_t_enabled": 0,
        "tail_buy_enabled": 0,
        "t_thresh_pct": 2.20,
        "target_weight_def": 0.0,
        "target_weight_off": 0.0,
        "note": "备选高股息煤炭，3年+114%全正，均振幅2.78%",
    },
    # Module B: Cross-Asset Native T+0 Stabilizers (Exempt from stamp duty + intraday T+0!)
    {
        "symbol": "sh518880",
        "name": "黄金ETF",
        "asset_type": "etf",
        "board": "etf",
        "module": "cross_asset",
        "is_t0": 1,
        "enabled": 1,
        "intraday_t_enabled": 1,
        "tail_buy_enabled": 1,
        "t_thresh_pct": 0.65,
        "target_weight_def": 0.10,
        "target_weight_off": 0.10,
        "note": "场内原生T+0免税，3年+64.0%夏普0.87，与半导体3年低相关(+0.16)",
    },
    {
        "symbol": "sh513500",
        "name": "标普500ETF",
        "asset_type": "etf",
        "board": "etf",
        "module": "cross_asset",
        "is_t0": 1,
        "enabled": 1,
        "intraday_t_enabled": 0,
        "tail_buy_enabled": 1,
        "t_thresh_pct": 0.70,
        "target_weight_def": 0.07,
        "target_weight_off": 0.07,
        "note": "场内原生T+0免税，一手~250元，3年+62.2%全正，注意场内溢价风险",
    },
    {
        "symbol": "sh513100",
        "name": "纳指ETF",
        "asset_type": "etf",
        "board": "etf",
        "module": "cross_asset",
        "is_t0": 1,
        "enabled": 1,
        "intraday_t_enabled": 0,
        "tail_buy_enabled": 1,
        "t_thresh_pct": 0.80,
        "target_weight_def": 0.06,
        "target_weight_off": 0.07,
        "note": "场内原生T+0免税，一手~210元，3年+76.5%全正，注意场内溢价风险",
    },
    {
        "symbol": "sh511090",
        "name": "30年国债ETF",
        "asset_type": "etf",
        "board": "etf",
        "module": "cross_asset",
        "is_t0": 1,
        "enabled": 0,
        "intraday_t_enabled": 0,
        "tail_buy_enabled": 0,
        "t_thresh_pct": 0.40,
        "target_weight_def": 0.0,
        "target_weight_off": 0.0,
        "note": "真负相关(-0.25)长债T+0，但一手~1.24万元，适合资金>=10万时启用",
    },
    # Module C: Tech Offense Engine (High Beta, controlled strictly by 3-day MA20 regime)
    {
        "symbol": "sh512480",
        "name": "半导体ETF",
        "asset_type": "etf",
        "board": "etf",
        "module": "offense",
        "is_t0": 0,
        "enabled": 1,
        "intraday_t_enabled": 0,
        "tail_buy_enabled": 0,
        "t_thresh_pct": 2.20,
        "target_weight_def": 0.05,
        "target_weight_off": 0.10,
        "note": "免科创权限半导体ETF，3年+94%全正，均振幅3.38%，仅盘中极端偏离预警",
    },
    {
        "symbol": "sh515880",
        "name": "通信ETF",
        "asset_type": "etf",
        "board": "etf",
        "module": "offense",
        "is_t0": 0,
        "enabled": 1,
        "intraday_t_enabled": 0,
        "tail_buy_enabled": 0,
        "t_thresh_pct": 2.40,
        "target_weight_def": 0.0,
        "target_weight_off": 0.06,
        "note": "免科创权限AI算力/光模块ETF，一手~40元，3年+124.6%",
    },
    {
        "symbol": "sh515070",
        "name": "人工智能ETF",
        "asset_type": "etf",
        "board": "etf",
        "module": "offense",
        "is_t0": 0,
        "enabled": 1,
        "intraday_t_enabled": 0,
        "tail_buy_enabled": 0,
        "t_thresh_pct": 2.20,
        "target_weight_def": 0.0,
        "target_weight_off": 0.0,
        "note": "免科创权限AI主题ETF，3年+68.5%，联动观察标的",
    },
    {
        "symbol": "sz002156",
        "name": "通富微电",
        "asset_type": "stock",
        "board": "main",
        "module": "offense",
        "is_t0": 0,
        "enabled": 1,
        "intraday_t_enabled": 0,
        "tail_buy_enabled": 0,
        "t_thresh_pct": 2.80,
        "target_weight_def": 0.02,
        "target_weight_off": 0.06,
        "note": "主板半导体封测龙头，3年+83.6%全正，均振幅4.62%",
    },
    {
        "symbol": "sh601138",
        "name": "工业富联",
        "asset_type": "stock",
        "board": "main",
        "module": "offense",
        "is_t0": 0,
        "enabled": 1,
        "intraday_t_enabled": 0,
        "tail_buy_enabled": 0,
        "t_thresh_pct": 2.80,
        "target_weight_def": 0.0,
        "target_weight_off": 0.0,
        "note": "主板AI算力龙头，3年+176.2%，顺风观察与极端偏离预警",
    },
    {
        "symbol": "sh600584",
        "name": "长电科技",
        "asset_type": "stock",
        "board": "main",
        "module": "offense",
        "is_t0": 0,
        "enabled": 0,
        "intraday_t_enabled": 0,
        "tail_buy_enabled": 0,
        "t_thresh_pct": 2.80,
        "target_weight_def": 0.0,
        "target_weight_off": 0.0,
        "note": "备选主板半导体封测，3年+87.4%",
    },
    {
        "symbol": "sz002463",
        "name": "沪电股份",
        "asset_type": "stock",
        "board": "main",
        "module": "offense",
        "is_t0": 0,
        "enabled": 0,
        "intraday_t_enabled": 0,
        "tail_buy_enabled": 0,
        "t_thresh_pct": 3.00,
        "target_weight_def": 0.0,
        "target_weight_off": 0.0,
        "note": "备选主板AI PCB，3年+275%全正，一手~7800元适合大资金解锁",
    },
    # Optional consumer dividend white-horse (NOT liquor/pharma ETFs which failed 3Y test)
    {
        "symbol": "sh600887",
        "name": "伊利股份",
        "asset_type": "stock",
        "board": "main",
        "module": "defense",
        "is_t0": 0,
        "enabled": 0,
        "intraday_t_enabled": 0,
        "tail_buy_enabled": 0,
        "t_thresh_pct": 1.80,
        "target_weight_def": 0.0,
        "target_weight_off": 0.0,
        "note": "备选必选消费高股息，3年+54%夏普0.73（远强于白酒ETF）",
    },
]

# Default user-configurable platform settings (capital-agnostic, defaults tuned for 2~5w start)
DEFAULT_SETTINGS: dict[str, Any] = {
    "total_capital": 35000.0,
    "available_cash": 10500.0,
    "cash_reserve_pct": 30.0,
    "tail_buy_alloc_pct": 20.0,
    "allow_chinext": False,
    "max_lot_cost": 6000.0,  # Filters out single-lot stocks > 6000 RMB by default; 0 = unlimited
    "etf_commission_rate": 0.0001,
    "etf_min_commission": 5.0,  # Set to 0.0 if broker supports 免五
    "stock_commission_rate": 0.00015,
    "stock_min_commission": 5.0,
    "stamp_duty_rate": 0.0005,
    "min_edge_cost_ratio": 2.5,  # Expected gross edge must exceed 2.5x round-trip friction
    "regime_confirm_days": 3,  # 3-day MA20 confirmation hysteresis (prevents whipsaw)
    "tail_require_ma60": True,
    "tail_drop_min_pct": -3.5,
    "tail_drop_max_pct": -1.2,
    "tail_tp_pct": 1.2,
    "tail_sl_pct": -1.8,
    "allow_tech_tail_when_ma60": False,  # Conservative default: only stable/cross-asset ETFs for tail-buy
    "max_daily_intraday_pushes": 4,
    "signal_cooldown_minutes": 60,
    "enable_premarket_brief": True,
    "enable_tail_decision_push": True,
    "enable_postmarket_summary": True,
    "notifier_primary": "serverchan",  # serverchan | pushplus | wxpusher | webhook | none
    "wxpusher_app_token": "",
    "wxpusher_uid": "",
    "pushplus_token": "",
    "serverchan_key": "",
    "webhook_url": "",  # Optional WeCom/Feishu/DingTalk extension
    "data_provider": "free_public",
    "market_radar_db_override": "",
}


def find_market_radar_db(override: str = "") -> Path | None:
    if override:
        p = Path(override)
        if p.exists() and p.is_file():
            return p
    for cand in MARKET_RADAR_DB_CANDIDATES:
        if cand.exists() and cand.is_file():
            return cand
    return None
