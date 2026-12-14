# AGENTS.md — A-Share T+0 & Tail-Buy Assistant Architecture Guide

This folder (`ashare-t-assistant/`) is a **100% standalone, portable** Python + FastAPI + SQLite WAL + single-page ECharts 5 platform for multi-module A-share position management, trend-gated intraday Positive-T, and tail-buy overnight alerts.

## 1. Architecture & File Map

```text
ashare-t-assistant/
├── AGENTS.md                   # You are here — keep updated on schema/provider changes
├── README.md                   # End-user quickstart & WxPusher 2-min WeChat setup
├── .gitignore                  # Protects personal data/assistant.db, tokens, logs, .venv
├── requirements.txt            # Minimal runtime deps (fastapi, uvicorn, pydantic, requests)
├── requirements-dev.txt        # Dev/test extras (httpx for FastAPI TestClient, pytest)
├── run.py                      # Unified CLI + 2MB rotating log stream for pythonw.exe
├── start_web.bat               # Windows interactive launcher (pure ASCII + CRLF)
├── start_daemon.vbs            # Windows zero-console silent daemon (pure ASCII + CRLF)
├── stop_daemon.bat             # Stops silent daemon instances started from this folder
├── install_autostart.bat       # Registers weekday 09:15 Task Scheduler job
├── uninstall_autostart.bat     # Removes scheduled job
├── Dockerfile                  # Cross-platform Linux / NAS / VPS container
├── app/
│   ├── config.py               # BASE_DIR, 3-year vetted 4-module defaults, risk/fee defaults
│   ├── db.py                   # SQLite WAL schema & CRUD (data/assistant.db, incl. isolated paper_* tables)
│   ├── market_radar_bridge.py  # Read-only WAL reader for market-radar/data/market.db + fallback
│   ├── paper_trader.py         # Isolated auto paper-trading engine, diagnostics & guardrailed self-optimizer
│   ├── portfolio.py            # Lightweight T+1 position ledger, T+0 cost dilution, drift alerts
│   ├── scheduler.py            # A-share session-phase variable-speed monitor & push scheduler
│   ├── server.py               # FastAPI REST API (port 8766) & static UI host
│   ├── providers/
│   │   ├── base.py             # MarketDataProvider ABC (hot-swap paid feeds cleanly)
│   │   ├── free_public.py      # Verified WAF-safe Tencent proxy/qt + Sina failover provider
│   │   └── paid_stub.py        # Stub for future Tushare Pro / QMT / MyQuant upgrade
│   ├── strategy/
│   │   ├── indicators.py       # MA/ATR/VWAP, rolling correlation matrix, exact fee calculator
│   │   ├── regime.py           # 3-layer macro ceiling + 3-day CSI300 MA20 hysteresis
│   │   ├── signals.py          # Low-vol Positive-T, Tail-Buy MA60, Next-Day TP/SL, Fee Firewall
│   │   └── backtest.py         # Deterministic 6M/1Y/3Y backtester sharing exact live rules
│   └── static/
│       ├── index.html          # Zero-build single-page ECharts 5 workbench (dark/light)
│       └── echarts.min.js      # Bundled offline ECharts 5
├── tests/
│   └── test_core.py            # Offline unit & strategy tests (no network required)
└── data/
    └── assistant.db            # Local SQLite WAL database
```

## 2. Hard Engineering & Methodology Invariants

1. **Portability**: Never hardcode absolute paths. Derive all paths from `app.config.BASE_DIR`.
2. **NO Eastmoney `push2` & NO Tencent `web.ifzq` burst**:
   - Never call Eastmoney `push2` quote endpoints.
   - Multi-year daily history MUST use `proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get` (concurrency `<= 4`) with Sina `getKLineData` failover — never burst `web.ifzq.gtimg.cn/fqkline` (triggers Tencent WAF `501`).
   - `minute/query` calls MUST remain rate-limited via `_minute_lock` (`>= 0.18s` spacing).
3. **Zero Runtime Coupling with `market-radar`**: Read `market-radar/data/market.db` strictly in SQLite URI `mode=ro` (WAL-safe); never require `market-radar`'s HTTP server to be running, and always keep `_fallback_three_layers` functional.
4. **Window Matching & No Lookahead**:
   - Fast volatility signals must never override slow/medium (`environment` + `structure`) macro position ceilings.
   - All regime flips (`confirm_days=3`), MA20 trend-gating, and backtest decisions must use strictly prior completed bars (`<= T-1`).
5. **Account, Fee & Holiday Guardrails**:
   - Default universe excludes ChiNext (`300`, configurable toggle), STAR (`688`), BSE, ST, and `588xxx` ETFs requiring STAR permission.
   - Every T+0 and tail-buy signal passes through `estimate_round_trip_cost()` (supporting both `min_commission=5` and `0` 免五) before WeChat dispatch.
   - All scheduled pushes and intraday alerts check `is_market_active_today()` (real quote `trade_date == today`, premarket triggered at `09:26` after call auction) so statutory weekday holidays never trigger false notifications.
   - All `.bat` and `.vbs` files MUST remain pure ASCII + CRLF so Windows `cmd.exe` never misparses UTF-8/LF lines.

## 3. Verification Commands

Run inside `D:\anti_main\ashare-t-assistant`:
```powershell
python -m unittest discover -s tests -v
python run.py --sync
python run.py --no-browser --port 8766
```
