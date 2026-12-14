"""Personal WeChat & Webhook notification clients with automatic failover and cooldown throttling.

Primary channel: WxPusher (100% free, unlimited personal push via official WeChat service account).
Backup channels: PushPlus (200/day free), ServerChan, and optional WeCom/Feishu/DingTalk Webhook.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
import requests

from app import db


class BaseNotifier:
    channel_name: str = "base"

    def is_configured(self, settings: dict[str, Any]) -> bool:
        return False

    def send(self, title: str, content_md: str, settings: dict[str, Any]) -> tuple[bool, str]:
        raise NotImplementedError


class WxPusherNotifier(BaseNotifier):
    channel_name = "wxpusher"

    @staticmethod
    def _is_spt(token: str) -> bool:
        return token.startswith("SPT_")

    def is_configured(self, settings: dict[str, Any]) -> bool:
        token = str(settings.get("wxpusher_app_token") or "").strip()
        if not token:
            return False
        if self._is_spt(token):
            return True
        return bool(str(settings.get("wxpusher_uid") or "").strip())

    def send(self, title: str, content_md: str, settings: dict[str, Any]) -> tuple[bool, str]:
        token = str(settings.get("wxpusher_app_token") or "").strip()
        if not token:
            return False, "WxPusher 未配置 APP_TOKEN 或 SPT"

        # Auto-support WxPusher Simple Push Token (SPT_xxx) via /simple-push endpoint
        if self._is_spt(token):
            spts = [s.strip() for s in token.replace(";", ",").split(",") if s.strip()]
            payload: dict[str, Any] = {
                "content": content_md,
                "summary": title[:96],
                "contentType": 3,  # 3 = Markdown
            }
            if len(spts) == 1:
                payload["spt"] = spts[0]
            else:
                payload["sptList"] = spts[:10]
            url = "https://wxpusher.zjiecode.com/api/send/message/simple-push"
            ok_msg = "WxPusher 极简推送(SPT)成功"
        else:
            uids_raw = str(settings.get("wxpusher_uid") or "").strip()
            uids = [u.strip() for u in uids_raw.replace(";", ",").split(",") if u.strip()]
            if not uids:
                return False, "WxPusher 使用 AT_ 应用 Token 时必须同时配置 UID"
            payload = {
                "appToken": token,
                "content": content_md,
                "summary": title[:96],
                "contentType": 3,  # 3 = Markdown
                "uids": uids,
            }
            url = "https://wxpusher.zjiecode.com/api/send/message"
            ok_msg = "WxPusher 推送成功"

        try:
            r = requests.post(url, json=payload, timeout=12)
            r.raise_for_status()
            data = r.json()
            if data.get("success") or data.get("code") == 1000:
                return True, ok_msg
            return False, f"WxPusher 返回错误: {data.get('msg') or data}"
        except Exception as exc:
            return False, f"WxPusher 网络异常: {exc}"


class PushPlusNotifier(BaseNotifier):
    channel_name = "pushplus"

    def is_configured(self, settings: dict[str, Any]) -> bool:
        return bool(str(settings.get("pushplus_token") or "").strip())

    def send(self, title: str, content_md: str, settings: dict[str, Any]) -> tuple[bool, str]:
        token = str(settings.get("pushplus_token") or "").strip()
        if not token:
            return False, "PushPlus 未配置 Token"
        payload = {"token": token, "title": title[:80], "content": content_md, "template": "markdown"}
        try:
            r = requests.post("https://www.pushplus.plus/send", json=payload, timeout=12)
            r.raise_for_status()
            data = r.json()
            if data.get("code") == 200:
                return True, "PushPlus 推送成功"
            return False, f"PushPlus 返回错误: {data.get('msg') or data}"
        except Exception as exc:
            return False, f"PushPlus 网络异常: {exc}"


class ServerChanNotifier(BaseNotifier):
    channel_name = "serverchan"

    def is_configured(self, settings: dict[str, Any]) -> bool:
        return bool(str(settings.get("serverchan_key") or "").strip())

    def send(self, title: str, content_md: str, settings: dict[str, Any]) -> tuple[bool, str]:
        key = str(settings.get("serverchan_key") or "").strip()
        if not key:
            return False, "Server酱未配置 SendKey"
        try:
            r = requests.post(
                f"https://sctapi.ftqq.com/{key}.send",
                data={"title": title[:80], "desp": content_md},
                timeout=12,
            )
            r.raise_for_status()
            data = r.json()
            if data.get("code") == 0:
                return True, "Server酱推送成功"
            return False, f"Server酱返回错误: {data.get('message') or data}"
        except Exception as exc:
            return False, f"Server酱网络异常: {exc}"


class WebhookNotifier(BaseNotifier):
    channel_name = "webhook"

    def is_configured(self, settings: dict[str, Any]) -> bool:
        return bool(str(settings.get("webhook_url") or "").strip())

    def send(self, title: str, content_md: str, settings: dict[str, Any]) -> tuple[bool, str]:
        url = str(settings.get("webhook_url") or "").strip()
        if not url:
            return False, "未配置 Webhook URL"
        # Auto-adapt payload for Feishu / DingTalk / WeCom
        if "feishu" in url or "larksuite" in url:
            payload = {"msg_type": "text", "content": {"text": f"{title}\n\n{content_md}"}}
        elif "dingtalk" in url:
            payload = {"msgtype": "markdown", "markdown": {"title": title, "text": f"### {title}\n\n{content_md}"}}
        else:
            payload = {"msgtype": "markdown", "markdown": {"content": f"### {title}\n\n{content_md}"}}
        try:
            r = requests.post(url, json=payload, timeout=12)
            r.raise_for_status()
            return True, "Webhook 推送成功"
        except Exception as exc:
            return False, f"Webhook 推送失败: {exc}"


CHANNEL_REGISTRY: dict[str, BaseNotifier] = {
    "wxpusher": WxPusherNotifier(),
    "pushplus": PushPlusNotifier(),
    "serverchan": ServerChanNotifier(),
    "webhook": WebhookNotifier(),
}


class NotificationDispatcher:
    """Dispatches messages with primary->backup automatic failover and per-symbol cooldown throttling."""

    def __init__(self, registry: dict[str, BaseNotifier] | None = None) -> None:
        self.registry = registry or CHANNEL_REGISTRY

    def _ordered_channels(self, settings: dict[str, Any]) -> list[BaseNotifier]:
        primary = str(settings.get("notifier_primary") or "wxpusher")
        if primary == "none":
            return []
        order = [primary] + [k for k in ("wxpusher", "pushplus", "serverchan", "webhook") if k != primary]
        return [self.registry[k] for k in order if k in self.registry and self.registry[k].is_configured(settings)]

    def send_message(self, title: str, content_md: str, settings: dict[str, Any]) -> dict[str, Any]:
        channels = self._ordered_channels(settings)
        if not channels:
            return {"ok": False, "channel": "", "message": "未配置任何微信/IM推送通道（请到设置页填写 WxPusher 或 PushPlus Token）"}
        errors = []
        for ch in channels:
            ok, msg = ch.send(title, content_md, settings)
            if ok:
                return {"ok": True, "channel": ch.channel_name, "message": msg}
            errors.append(f"{ch.channel_name}: {msg}")
        return {"ok": False, "channel": "", "message": "全部推送通道失败 -> " + " | ".join(errors)}

    def can_push_signal(
        self,
        sig: dict[str, Any],
        settings: dict[str, Any],
        now_dt: datetime | None = None,
        db_path: Path | str | None = None,
    ) -> tuple[bool, str]:
        """Enforce commission firewall, daily push quota, and per-symbol cooldown."""
        if not sig.get("cost_pass", True):
            return False, "未通过佣金摩擦防火墙"

        sig_type = sig["signal_type"]
        urgent = sig_type in ("tail_exit_tp", "tail_exit_sl", "tail_exit_eod")
        now = now_dt or datetime.now()
        today = sig.get("trade_date") or now.strftime("%Y-%m-%d")

        # Cooldown check per (symbol, signal_type)
        cooldown_min = max(5, int(settings.get("signal_cooldown_minutes", 60)))
        recent_same = db.get_recent_pushed_signals(today, symbol=sig["symbol"], signal_type=sig_type, db_path=db_path)
        if recent_same:
            try:
                last_dt = datetime.strptime(recent_same[0]["created_at"], "%Y-%m-%d %H:%M:%S")
                if now - last_dt < timedelta(minutes=cooldown_min):
                    return False, f"冷却中（{cooldown_min}分钟内已推过同类信号）"
            except ValueError:
                pass

        # Daily intraday cap (urgent exit alerts always bypass cap!)
        if not urgent and sig_type in ("intraday_pos_t", "extreme_vwap_alert"):
            max_cap = max(1, int(settings.get("max_daily_intraday_pushes", 4)))
            all_today = [
                x
                for x in db.get_recent_pushed_signals(today, db_path=db_path)
                if x["signal_type"] in ("intraday_pos_t", "extreme_vwap_alert")
            ]
            if len(all_today) >= max_cap:
                return False, f"已达当日盘中推送上限 ({max_cap} 条)"

        return True, "允许推送"

    def dispatch_signal(
        self,
        sig: dict[str, Any],
        settings: dict[str, Any],
        now_dt: datetime | None = None,
        db_path: Path | str | None = None,
    ) -> dict[str, Any]:
        sig_id = db.insert_signal(sig, db_path=db_path)
        allowed, reason = self.can_push_signal(sig, settings, now_dt=now_dt, db_path=db_path)
        if not allowed:
            return {"signal_id": sig_id, "pushed": False, "reason": reason}
        body = format_signal_alert(sig)
        res = self.send_message(sig["title"], body, settings)
        if res["ok"]:
            db.mark_signal_pushed(sig_id, res["channel"], db_path=db_path)
        return {"signal_id": sig_id, "pushed": res["ok"], "channel": res["channel"], "reason": res["message"]}


# ---------------------------------------------------------------------------
# Concise Chinese Markdown Message Formatters
# ---------------------------------------------------------------------------
LIGHT_ICON = {"green": "🟢", "yellow": "🟡", "red": "🔴"}


def format_premarket_brief(
    three_layers: dict[str, Any],
    regime: dict[str, Any],
    asset_board: list[dict[str, Any]],
) -> tuple[str, str]:
    layers = three_layers.get("layers") or {}
    e = layers.get("environment") or {}
    s = layers.get("structure") or {}
    v = layers.get("volatility") or {}
    title = f"【盘前晨报】{LIGHT_ICON.get(e.get('light','yellow'),'🟡')}{LIGHT_ICON.get(s.get('light','yellow'),'🟡')}{LIGHT_ICON.get(v.get('light','yellow'),'🟡')} {regime.get('tilt_mode','').upper()} · 目标底仓{regime.get('effective_base_cap_pct',70):.0f}%"

    lines = [
        f"### 一、大盘三层风控（数据日：{three_layers.get('data_date') or '--'}）",
        f"- 环境层：{LIGHT_ICON.get(e.get('light','yellow'),'🟡')} {e.get('label','')}",
        f"- 结构层：{LIGHT_ICON.get(s.get('light','yellow'),'🟡')} {s.get('label','')}",
        f"- 波动层：{LIGHT_ICON.get(v.get('light','yellow'),'🟡')} {v.get('label','')}",
        f"- **今日仓位基调**：{regime.get('macro_stance')} ｜ {regime.get('tilt_label')}",
        "",
        "### 二、今日各标的做T许可清单",
    ]
    for a in asset_board:
        if a.get("intraday_t_enabled") or a.get("total_shares", 0) > 0:
            lines.append(f"- **{a['name']}** (`{a['symbol']}`)：{a.get('t_stance')}")
    lines.append("\n> 免责提示：量化客观辅助提醒，非投资建议，请结合盘口确认执行。")
    return title, "\n".join(lines)


def format_signal_alert(sig: dict[str, Any]) -> str:
    lines = [
        f"### {sig['title']}",
        f"- **标的**：{sig['name']} (`{sig['symbol']}`)",
        f"- **触发现价**：`{sig['trigger_price']:.4f}`",
    ]
    if sig.get("target_price"):
        lines.append(f"- **参考止盈/卖回价**：`{sig['target_price']:.4f}`")
    if sig.get("stop_price"):
        lines.append(f"- **参考硬止损价**：`{sig['stop_price']:.4f}`")
    if sig.get("suggested_shares"):
        lines.append(f"- **建议操作股数**：`{sig['suggested_shares']}` 股")
    lines.append(
        f"- **预期空间 vs 成本**：毛利 `{sig.get('expected_edge_pct', 0):+.2f}%` / 估测双边成本 `{sig.get('est_cost_pct', 0):.2f}%`"
    )
    reasons = sig.get("reasons") or {}
    if reasons.get("note"):
        lines.append(f"- **策略依据**：{reasons['note']}")
    lines.append(f"- **时间**：{sig.get('created_at')}")
    return "\n".join(lines)


def format_tail_decision_pack(
    tail_candidates: list[dict[str, Any]],
    breadth_pct: float | None,
    regime: dict[str, Any],
) -> tuple[str, str]:
    br_txt = f"{breadth_pct:.0f}%" if breadth_pct is not None else "--"
    if not tail_candidates:
        title = "【14:40 尾盘决策】今日无高胜率机会 · 空仓守现金"
        body = (
            f"### 今日尾盘扫描结果：空仓观望\n"
            f"- 实时板块广度：`{br_txt}` ｜ 当前模式：{regime.get('tilt_label')}\n"
            f"- 3年全周期验证池（站稳MA60的银行/红利低波/黄金/标普/纳指ETF）今日均未出现 `-1.2%~-3.5%` 急跌承接黄金坑。\n"
            f"- **建议**：尾盘闲钱可做 1 天期国债逆回购（R-001）吃隔夜息，绝不追高。"
        )
        return title, body

    best = tail_candidates[0]
    title = f"【14:40 尾盘低吸】{best['name']} ({best['pct_chg']:.2f}%) 触发买点"
    lines = [
        f"### 优选尾盘低吸标的：{best['name']} (`{best['symbol']}`)",
        f"- **当前价 / 跌幅**：`{best['price']:.4f}` (`{best['pct_chg']:+.2f}%`)",
        f"- **技术确认**：站稳 MA60 (`{best['ma60']}`) ｜ 日内承接分位 `{best['intraday_pos']*100:.0f}%` ｜ 市场广度 `{br_txt}`",
        f"- **建议仓位**：`{best['suggested_shares']}` 股（机动现金最多 20%）",
        f"- **次日预设挂单**：止盈 **`{best['tp_price']:.4f}`** (`+{best['tp_pct']:.1f}%`) ｜ 止损 **`{best['sl_price']:.4f}`** (`{best['sl_pct']:.1f}%`)",
        f"- **双边摩擦成本**：约 `{best['cost']['cost_pct']:.2f}%`（{'通过' if best['cost_pass'] else '注意：单笔金额偏小佣金占比偏高'}）",
    ]
    if len(tail_candidates) > 1:
        others = "、".join(f"{x['name']}({x['pct_chg']:.2f}%)" for x in tail_candidates[1:4])
        lines.append(f"- **备选观察**：{others}")
    lines.append("\n> 纪律提醒：每日最多操作 1 只最超跌标的；次日 14:40 若未触发止盈止损则按市价退出。")
    return title, "\n".join(lines)


def format_postmarket_summary(
    portfolio_summary: dict[str, Any],
    asset_board: list[dict[str, Any]],
) -> tuple[str, str]:
    title = f"【盘后复盘】总权益 ¥{portfolio_summary.get('total_equity', 0):,.0f} ｜ 累计T收益 ¥{portfolio_summary.get('total_t_profit', 0):+,.1f}"
    by_mod: dict[str, list[float]] = {"defense": [], "cross_asset": [], "offense": []}
    for a in asset_board:
        m = a.get("module")
        if m in by_mod:
            by_mod[m].append(float(a.get("pct_chg", 0.0)))
    def _avg(xs: list[float]) -> str:
        return f"{sum(xs)/len(xs):+.2f}%" if xs else "--"
    lines = [
        "### 四模块今日跷跷板表现",
        f"- 🛡️ 防守基石（银行/红利/大行水电）：`{_avg(by_mod['defense'])}`",
        f"- 🌐 跨资产T+0（黄金/标普/纳指）：`{_avg(by_mod['cross_asset'])}`",
        f"- 🚀 科技进攻（半导体/通信/AI）：`{_avg(by_mod['offense'])}`",
        "",
        "### 持仓账本小结",
        f"- 持仓市值：`¥{portfolio_summary.get('market_value', 0):,.2f}` ({portfolio_summary.get('invested_pct', 0):.1f}%) ｜ 可用现金：`¥{portfolio_summary.get('available_cash', 0):,.2f}`",
        f"- 当前浮盈：`¥{portfolio_summary.get('unrealized_pnl', 0):+,.2f}` ｜ 历史累计做T增厚：`¥{portfolio_summary.get('total_t_profit', 0):+,.2f}`",
    ]
    hints = portfolio_summary.get("rebalance_hints") or []
    if hints:
        lines.append("\n### 仓位再平衡提醒")
        for h in hints:
            lines.append(f"- {h}")
    return title, "\n".join(lines)
