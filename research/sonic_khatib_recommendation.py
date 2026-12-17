#!/usr/bin/env python3
"""Paper-only observer for توصية الخطيب on completed XAUUSD M1 candles.

Heikin Ashi candles define trend, stop candle, doji, and wick weakening.
Real market OHLC prices define breakout execution, stops, and R targets.
Tracks two independent variants: a 25% opposing-wick research filter and no filter.
No broker orders are ever placed.
"""
import json
from datetime import datetime, timezone, timedelta
from pathlib import Path

STATE_PATH = Path("/data/khatib_recommendation.json")
SAUDI = timezone(timedelta(hours=3))
DOJI_BODY_MAX_FRACTION = 0.10
COUNTER_WICK_MAX_FRACTION = 0.25  # explicit research proxy; not specified by the strategy
MAX_HISTORY = 2000


def _new_variant():
    return {"pending_box": None, "trade": None, "trades": []}


def _fresh_state():
    return {
        "schema_version": 1,
        "candle_basis": "heikin_ashi",
        "initialized": False,
        "last_processed_t": 0,
        "variants": {
            "with_wick_filter_25pct": _new_variant(),
            "without_trend_wick_filter": _new_variant(),
        },
        "outbox": [],
        "sent_event_ids": [],
    }


def _load_state():
    try:
        value = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        if value.get("schema_version") == 1 and "variants" in value:
            return value
    except Exception:
        pass
    return _fresh_state()


_STATE = _load_state()
if _STATE.get("candle_basis") != "heikin_ashi":
    # Expire boxes created with the old raw-candle rules, while preserving trade history.
    for _variant_state in _STATE.get("variants", {}).values():
        _variant_state["pending_box"] = None
    _STATE["candle_basis"] = "heikin_ashi"
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    STATE_PATH.write_text(json.dumps(_STATE, ensure_ascii=False, indent=2), encoding="utf-8")


def _save():
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    temporary = STATE_PATH.with_suffix(".tmp")
    temporary.write_text(
        json.dumps(_STATE, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    temporary.replace(STATE_PATH)


def initialize(last_historical_bar):
    """Start prospectively; do not emit signals from the warmup history."""
    if not _STATE.get("initialized"):
        _STATE["initialized"] = True
        _STATE["last_processed_t"] = int(last_historical_bar["t"])
        _save()


def _queue(variant_key, bar_t, event_key, message):
    event_id = f"{variant_key}:{bar_t}:{event_key}"
    if event_id in _STATE["sent_event_ids"]:
        return
    if any(item["id"] == event_id for item in _STATE["outbox"]):
        return
    _STATE["outbox"].append({"id": event_id, "message": message})


def _flush(send_telegram):
    changed = False
    remaining = []
    for item in _STATE["outbox"]:
        try:
            sent = bool(send_telegram(item["message"]))
        except Exception:
            sent = False
        if sent:
            _STATE["sent_event_ids"].append(item["id"])
            changed = True
        else:
            remaining.append(item)
    _STATE["outbox"] = remaining
    if len(_STATE["sent_event_ids"]) > 4000:
        _STATE["sent_event_ids"] = _STATE["sent_event_ids"][-4000:]
        changed = True
    if changed:
        _save()


def _direction(bar):
    if bar["c"] > bar["o"]:
        return 1
    if bar["c"] < bar["o"]:
        return -1
    return 0


def _wicks(bar):
    upper = max(0.0, bar["h"] - max(bar["o"], bar["c"]))
    lower = max(0.0, min(bar["o"], bar["c"]) - bar["l"])
    return upper, lower


def _to_heikin_ashi(candles):
    """Convert market candles to Heikin Ashi while preserving each timestamp."""
    converted = []
    for bar in candles:
        ha_close = (bar["o"] + bar["h"] + bar["l"] + bar["c"]) / 4
        ha_open = (bar["o"] + bar["c"]) / 2 if not converted else (
            converted[-1]["o"] + converted[-1]["c"]
        ) / 2
        converted.append({
            **bar,
            "o": float(ha_open),
            "h": float(max(bar["h"], ha_open, ha_close)),
            "l": float(min(bar["l"], ha_open, ha_close)),
            "c": float(ha_close),
        })
    return converted


def _valid_doji(bar):
    width = bar["h"] - bar["l"]
    if width <= 0:
        return False
    body = abs(bar["c"] - bar["o"])
    upper, lower = _wicks(bar)
    return body / width <= DOJI_BODY_MAX_FRACTION and upper > 0 and lower > 0


def _find_doji_setup(candles, wick_filter):
    """Return setup only when the current closed bar is the doji."""
    if len(candles) < 7 or not _valid_doji(candles[-1]):
        return None
    stop_i = len(candles) - 2
    trend_end_i = stop_i - 1
    stop = candles[stop_i]
    previous = candles[trend_end_i]
    trend_side = _direction(previous)
    if trend_side == 0:
        return None

    stop_upper, stop_lower = _wicks(stop)
    prev_upper, prev_lower = _wicks(previous)
    if trend_side == 1:
        stop_ok = (
            stop_upper < prev_upper
            and stop["h"] <= previous["h"]
            and stop["c"] <= previous["h"]
        )
    else:
        stop_ok = (
            stop_lower < prev_lower
            and stop["l"] >= previous["l"]
            and stop["c"] >= previous["l"]
        )
    if not stop_ok:
        return None

    count = 0
    cursor = trend_end_i
    while cursor >= 0:
        bar = candles[cursor]
        if _direction(bar) != trend_side:
            break
        if cursor < trend_end_i and candles[cursor + 1]["t"] - bar["t"] != 60_000:
            break
        width = bar["h"] - bar["l"]
        if wick_filter and width > 0:
            upper, lower = _wicks(bar)
            counter_wick = lower if trend_side == 1 else upper
            if counter_wick / width > COUNTER_WICK_MAX_FRACTION:
                break
        count += 1
        cursor -= 1
    if count < 4:
        return None

    # Stop and doji must be consecutive completed M1 candles.
    if stop["t"] - previous["t"] != 60_000:
        return None
    if candles[-1]["t"] - stop["t"] != 60_000:
        return None
    return {
        "trend_side": trend_side,
        "trend_count": count,
        "doji_t": int(candles[-1]["t"]),
        "box_high": float(candles[-1]["h"]),
        "box_low": float(candles[-1]["l"]),
    }


def _variant_label(variant_key):
    if variant_key == "with_wick_filter_25pct":
        return "فلتر الذيل المعاكس ≤25% (تجريبي)"
    return "بدون فلتر ذيول الترند"


def _trade_message(variant_key, trade):
    side_ar = "شراء" if trade["side"] == 1 else "بيع"
    return (
        f"🧪 توصية الخطيب | ورقية | {_variant_label(variant_key)}\n"
        f"الاتجاه: {side_ar} · XAUUSD M1\n"
        f"الدخول بعد إغلاق الكسر: {trade['entry']:.3f}\n"
        f"بوكس الدوجي: {trade['box_low']:.3f} – {trade['box_high']:.3f}\n"
        f"الستوب الأولي: {trade['initial_stop']:.3f} (تأكيده بإغلاق الدقيقة خلف الطرف)\n"
        f"الهدف الأول 1R: {trade['target_1r']:.3f}\n"
        f"الترند السابق: {trade['trend_count']} شموع\n"
        "توصية تجريبية؛ لا ترسل أوامر للوسيط."
    )


def _close_trade(vstate, variant_key, bar, exit_price, reason):
    trade = vstate["trade"]
    signed = (exit_price - trade["entry"]) * trade["side"]
    r_multiple = signed / trade["risk"] if trade["risk"] else 0.0
    trade.update({
        "status": "closed",
        "exit_t": int(bar["t"]),
        "exit_price": round(float(exit_price), 5),
        "exit_reason": reason,
        "realized_R": round(r_multiple, 4),
    })
    vstate["trades"].append(trade)
    if len(vstate["trades"]) > MAX_HISTORY:
        del vstate["trades"][:-MAX_HISTORY]
    side_ar = "شراء" if trade["side"] == 1 else "بيع"
    _queue(
        variant_key, int(bar["t"]), "exit",
        f"📕 توصية الخطيب | إغلاق ورقي | {_variant_label(variant_key)}\n"
        f"{side_ar} · الخروج {exit_price:.3f} · النتيجة {r_multiple:+.2f}R\n"
        f"السبب: {reason}",
    )
    vstate["trade"] = None


def _manage_trade(vstate, variant_key, bar, ha_bar):
    trade = vstate["trade"]
    if not trade or int(bar["t"]) <= int(trade["entry_t"]):
        return

    side = trade["side"]
    stop = trade["initial_stop"]
    close_beyond_stop = bar["c"] < stop if side == 1 else bar["c"] > stop
    high_low_reached_1r = bar["h"] >= trade["target_1r"] if side == 1 else bar["l"] <= trade["target_1r"]

    if not trade["r1_reached"]:
        if close_beyond_stop:
            _close_trade(vstate, variant_key, bar, float(bar["c"]), "إغلاق دقيقة خلف الطرف المقابل للبوكس")
            return
        if high_low_reached_1r:
            trade["r1_reached"] = True
            trade["r1_t"] = int(bar["t"])
            upper, lower = _wicks(ha_bar)
            same_color = _direction(ha_bar) == side
            favorable_wick = upper if side == 1 else lower
            prior_wick = trade.get("last_same_color_wick")
            be_touched_same_bar = bar["l"] <= trade["entry"] if side == 1 else bar["h"] >= trade["entry"]
            if be_touched_same_bar:
                _close_trade(vstate, variant_key, bar, trade["entry"], "تأمين الدخول؛ عاد السعر إلى الدخول بعد بلوغ 1R")
                return
            _queue(
                variant_key, int(bar["t"]), "r1",
                f"🔒 توصية الخطيب | تحقق 1R | {_variant_label(variant_key)}\n"
                f"تم نقل الستوب إلى الدخول {trade['entry']:.3f} · متابعة حتى إشارة ضعف الذيل.",
            )
            if same_color and prior_wick is not None and favorable_wick < prior_wick:
                _close_trade(vstate, variant_key, bar, float(bar["c"]), "ذيل اتجاهي أقصر من ذيل الشمعة السابقة من اللون نفسه")
                return
        if _direction(ha_bar) == side:
            upper, lower = _wicks(ha_bar)
            trade["last_same_color_wick"] = upper if side == 1 else lower
        return

    # After 1R, the break-even stop is a touch order.
    be_touched = bar["l"] <= trade["entry"] if side == 1 else bar["h"] >= trade["entry"]
    if be_touched:
        _close_trade(vstate, variant_key, bar, trade["entry"], "ضُرب ستوب تأمين الدخول")
        return

    if _direction(ha_bar) == side:
        upper, lower = _wicks(ha_bar)
        favorable_wick = upper if side == 1 else lower
        prior_wick = trade.get("last_same_color_wick")
        if prior_wick is not None and favorable_wick < prior_wick:
            _close_trade(vstate, variant_key, bar, float(bar["c"]), "ذيل اتجاهي أقصر من ذيل الشمعة السابقة من اللون نفسه")
            return
        trade["last_same_color_wick"] = favorable_wick


def _activate_box(vstate, variant_key, bar, candles, wick_filter):
    if vstate["trade"] is not None:
        return
    setup = _find_doji_setup(candles, wick_filter)
    if setup:
        previous_box = vstate.get("pending_box")
        vstate["pending_box"] = setup
        if previous_box is not None:
            print(
                "Khatib pending box replaced:",
                variant_key,
                previous_box.get("doji_t"),
                setup.get("doji_t"),
            )


def _check_box_breakout(vstate, variant_key, bar, signal_bar):
    box = vstate["pending_box"]
    if not box or int(bar["t"]) <= int(box["doji_t"]):
        return
    if signal_bar["c"] > box["box_high"]:
        side = 1
    elif signal_bar["c"] < box["box_low"]:
        side = -1
    else:
        return

    # Signal confirmation uses Heikin Ashi. Entry logging uses the real market close.
    entry = float(bar["c"])
    initial_stop = box["box_low"] if side == 1 else box["box_high"]
    risk = entry - initial_stop if side == 1 else initial_stop - entry
    if risk <= 0:
        vstate["pending_box"] = None
        return
    trade = {
        **box,
        "side": side,
        "entry_t": int(bar["t"]),
        "entry": entry,
        "initial_stop": float(initial_stop),
        "risk": float(risk),
        "target_1r": float(entry + side * risk),
        "r1_reached": False,
        "last_same_color_wick": None,
        "status": "open",
        "variant": variant_key,
    }
    vstate["pending_box"] = None
    vstate["trade"] = trade
    _queue(variant_key, int(bar["t"]), "entry", _trade_message(variant_key, trade))


def process_bar(completed_bar, candles, send_telegram):
    """Advance each paper variant once per completed M1 candle."""
    if not _STATE.get("initialized"):
        initialize(completed_bar)
        return
    timestamp = int(completed_bar["t"])
    if timestamp <= int(_STATE.get("last_processed_t", 0)):
        _flush(send_telegram)
        return

    ha_candles = _to_heikin_ashi(candles)
    ha_bar = ha_candles[-1]
    for variant_key, vstate in _STATE["variants"].items():
        _manage_trade(vstate, variant_key, completed_bar, ha_bar)
        if vstate["trade"] is None:
            _check_box_breakout(vstate, variant_key, completed_bar, ha_bar)
        if vstate["trade"] is None:
            _activate_box(
                vstate, variant_key, completed_bar, ha_candles,
                wick_filter=(variant_key == "with_wick_filter_25pct"),
            )

    _STATE["last_processed_t"] = timestamp
    _save()
    _flush(send_telegram)
