"""Unified CLI entrypoint for ashare-t-assistant.

Usage:
  python run.py                      # Start Web UI + background monitor (http://127.0.0.1:8766)
  python run.py --no-browser         # Start Web UI + background monitor without opening browser
  python run.py --headless           # Pure background daemon (no browser; Web API still optional via --no-web)
  python run.py --sync               # Sync 3-year daily history into data/assistant.db and exit
  python run.py --sync --min15       # Also sync 15-minute bars
  python run.py --test-push          # Send a test personal WeChat notification and exit
"""

from __future__ import annotations

import argparse
import sys
import threading
import time
import webbrowser

from app.config import DATA_DIR, DEFAULT_HOST, DEFAULT_PORT

# pythonw.exe (silent daemon) has no console: sys.stdout/stderr are None, which crashes
# uvicorn's logging (`.isatty()` on None). Redirect both to a size-capped rotating log file (2 MB x 2).
class _RotatingLogStream:
    MAX_BYTES = 2 * 1024 * 1024

    def __init__(self, path):
        self._path = path
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = open(self._path, "a", encoding="utf-8", buffering=1)

    def _rotate_if_needed(self) -> None:
        try:
            if self._path.exists() and self._path.stat().st_size >= self.MAX_BYTES:
                self._fh.close()
                backup = self._path.with_suffix(".log.1")
                if backup.exists():
                    backup.unlink()
                self._path.rename(backup)
                self._fh = open(self._path, "a", encoding="utf-8", buffering=1)
        except Exception:
            pass

    def write(self, data: str) -> int:
        self._rotate_if_needed()
        return self._fh.write(data)

    def flush(self) -> None:
        self._fh.flush()

    def isatty(self) -> bool:
        return False


if sys.stdout is None or sys.stderr is None:
    _stream = _RotatingLogStream(DATA_DIR / "logs" / "daemon.log")
    sys.stdout = _stream
    sys.stderr = _stream

from app import db
from app.notifiers.wechat import NotificationDispatcher
from app.providers import get_provider
from app.scheduler import MonitorEngine


def main() -> int:
    parser = argparse.ArgumentParser(description="A股多模块联动辅助荐股与做T平台")
    parser.add_argument("--host", default=DEFAULT_HOST, help=f"Web server bind host (default: {DEFAULT_HOST})")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"Web server port (default: {DEFAULT_PORT})")
    parser.add_argument("--no-browser", action="store_true", help="Do not auto-open web browser on startup")
    parser.add_argument("--headless", action="store_true", help="Run background monitor daemon only (no web server)")
    parser.add_argument("--sync", action="store_true", help="Sync 3-year daily bars for enabled watchlist and exit")
    parser.add_argument("--min15", action="store_true", help="Include 15-minute historical bars during --sync")
    parser.add_argument("--test-push", action="store_true", help="Send a test WeChat notification and exit")
    args = parser.parse_args()

    db.init_db()
    settings = db.get_settings()

    if args.sync:
        provider = get_provider(settings.get("data_provider", "free_public"))
        wl = db.get_watchlist(enabled_only=True)
        syms = [a["symbol"] for a in wl]
        print(f"[sync] 正在同步 {len(syms)} 个标的的近 3 年历史行情...")
        res = provider.sync_history_to_db(syms, include_min15=args.min15)
        print(f"[sync] 完成: {res['detail']}")
        return 0 if not res["failed"] else 1

    if args.test_push:
        dispatcher = NotificationDispatcher()
        res = dispatcher.send_message(
            "【测试推送】A股多模块做T助手连通正常",
            "### 恭喜，个人微信推送已连通！\n- 主通道将按交易时段自动推送盘前晨报、盘中低波正T与 14:40 尾盘决策包。\n- 可随时打开本地看板 `http://127.0.0.1:8766` 查看持仓与回测。",
            settings,
        )
        print(f"[test-push] ok={res['ok']} channel={res['channel']} msg={res['message']}")
        return 0 if res["ok"] else 1

    if args.headless:
        print("[daemon] 正在以无界面后台守护模式运行（按 Ctrl+C 退出）...")
        engine = MonitorEngine()
        engine.start()
        try:
            while True:
                time.sleep(5)
        except KeyboardInterrupt:
            engine.stop()
            print("[daemon] 已安全停止。")
        return 0

    import uvicorn
    from app.server import app as fastapi_app

    url = f"http://{args.host}:{args.port}"
    print(f"[web] A股多模块辅助荐股与做T平台启动中: {url}")
    if not args.no_browser:
        threading.Timer(1.2, lambda: webbrowser.open(url)).start()

    uvicorn.run(fastapi_app, host=args.host, port=args.port, log_level="warning")
    return 0


if __name__ == "__main__":
    sys.exit(main())
