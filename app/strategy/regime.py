"""3-Layer Market-Radar risk gating + 3-day MA20 confirmation hysteresis regime engine."""

from __future__ import annotations

from typing import Any

from app.config import MODULES


def evaluate_regime(
    three_layers: dict[str, Any],
    csi_bars: list[dict[str, Any]],
    watchlist: list[dict[str, Any]],
    settings: dict[str, Any],
) -> dict[str, Any]:
    """Combine market-radar 3-layer traffic lights with 3-day CSI300 MA20 hysteresis.

    Returns:
      - macro_cap_pct: Total base position ceiling (45% ~ 75%), leaving 25% ~ 55% cash reserve
      - tilt_mode: 'offensive' | 'defensive' (switched only after N consecutive closes vs MA20)
      - module_targets: target allocation (%) per module (defense, cross_asset, offense, cash)
      - asset_targets: target allocation (%) per enabled tradable asset
    """
    layers = three_layers.get("layers") or {}
    env_light = (layers.get("environment") or {}).get("light", "yellow")
    st_light = (layers.get("structure") or {}).get("light", "yellow")
    vl_light = (layers.get("volatility") or {}).get("light", "yellow")

    # 1. Macro ceiling from slow (environment) + medium (structure) layers ONLY (window matching invariant!)
    light_pts = {"green": 1, "yellow": 0, "red": -1}
    macro_score = light_pts.get(env_light, 0) + light_pts.get(st_light, 0)
    if macro_score >= 2:
        macro_cap = 0.75
        macro_stance = "双绿顺风 · 允许75%底仓"
    elif macro_score == 1:
        macro_cap = 0.70
        macro_stance = "水位友好 · 标准70%底仓 + 30%现金"
    elif macro_score == 0:
        macro_cap = 0.65
        macro_stance = "中性震荡 · 建议65%底仓 + 35%现金"
    elif macro_score == -1:
        macro_cap = 0.55
        macro_stance = "单红承压 · 收缩至55%底仓 + 45%现金"
    else:
        macro_cap = 0.45
        macro_stance = "双红防守 · 严控45%底仓 + 55%现金"

    # Respect user's minimum cash reserve setting
    user_min_cash = max(0.10, min(0.60, float(settings.get("cash_reserve_pct", 30.0)) / 100.0))
    effective_cap = min(macro_cap, 1.0 - user_min_cash)

    # 2. 3-day MA20 confirmation hysteresis on CSI 300 (strictly historical closes, anti-whipsaw)
    confirm_days = max(1, int(settings.get("regime_confirm_days", 3)))
    tilt_mode = "defensive"
    streak_above = 0
    streak_below = 0
    last_switch_date = ""
    switches_1y = 0
    csi_close = None
    csi_ma20 = None

    if len(csi_bars) >= 25:
        closes = [float(b["close"]) for b in csi_bars]
        dates = [b["date"] for b in csi_bars]
        cutoff_1y_idx = max(20, len(csi_bars) - 245)
        for i in range(20, len(csi_bars)):
            ma20_i = sum(closes[i - 20 : i]) / 20.0
            c_i = closes[i]
            if c_i >= ma20_i:
                streak_above += 1
                streak_below = 0
            else:
                streak_below += 1
                streak_above = 0
            if tilt_mode == "defensive" and streak_above >= confirm_days:
                tilt_mode = "offensive"
                last_switch_date = dates[i]
                if i >= cutoff_1y_idx:
                    switches_1y += 1
            elif tilt_mode == "offensive" and streak_below >= confirm_days:
                tilt_mode = "defensive"
                last_switch_date = dates[i]
                if i >= cutoff_1y_idx:
                    switches_1y += 1
        csi_close = round(closes[-1], 2)
        csi_ma20 = round(sum(closes[-20:]) / 20.0, 2)

    # Volatility red-light short-term guardrail: block aggressive offense ramp if macro also non-green
    if vl_light == "red" and macro_score <= 0 and tilt_mode == "offensive":
        tilt_mode = "defensive"

    # 3. Compute per-asset & per-module target weights scaled cleanly to effective_cap
    tradable = [a for a in watchlist if a.get("enabled") and a.get("module") in ("defense", "cross_asset", "offense")]
    w_key = "target_weight_off" if tilt_mode == "offensive" else "target_weight_def"
    raw_weights = {a["symbol"]: max(0.0, float(a.get(w_key, 0.0))) for a in tradable}
    raw_sum = sum(raw_weights.values())

    asset_targets: dict[str, float] = {}
    module_totals = {"defense": 0.0, "cross_asset": 0.0, "offense": 0.0, "cash": 0.0}
    if raw_sum > 0:
        scale = effective_cap / raw_sum
        for a in tradable:
            sym = a["symbol"]
            w_pct = round(raw_weights[sym] * scale * 100.0, 2)
            asset_targets[sym] = w_pct
            module_totals[a["module"]] = round(module_totals[a["module"]] + w_pct, 2)
    invested_pct = round(sum(asset_targets.values()), 2)
    module_totals["cash"] = round(max(0.0, 100.0 - invested_pct), 2)

    tilt_label = "顺风进攻倾斜（科技放大 / 防守适度降配）" if tilt_mode == "offensive" else "逆风防守倾斜（银行红利加厚 / 科技缩仓防回撤）"
    return {
        "tilt_mode": tilt_mode,
        "tilt_label": tilt_label,
        "macro_stance": macro_stance,
        "macro_cap_pct": round(macro_cap * 100.0, 1),
        "effective_base_cap_pct": round(effective_cap * 100.0, 1),
        "cash_target_pct": module_totals["cash"],
        "confirm_days": confirm_days,
        "streak_above_ma20": streak_above,
        "streak_below_ma20": streak_below,
        "last_switch_date": last_switch_date,
        "switches_1y": switches_1y,
        "csi300_close": csi_close,
        "csi300_ma20": csi_ma20,
        "lights": {"environment": env_light, "structure": st_light, "volatility": vl_light},
        "module_targets": {
            k: {"target_pct": module_totals[k], **MODULES[k]} for k in ("defense", "cross_asset", "offense", "cash")
        },
        "asset_targets": asset_targets,
    }
