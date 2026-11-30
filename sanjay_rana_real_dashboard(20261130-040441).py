# ============================================================
# SANJAY RANA - DELTA REAL TRADING DASHBOARD
# COMPLETE CONSOLIDATED FILE — QUANTITY-ONLY LOGIC PATCH
# ============================================================

import os
import math
import time
import json
import hmac
import hashlib
import re
import uuid
from datetime import datetime, timezone, timedelta

import requests
import pandas as pd
import streamlit as st
import streamlit.components.v1 as components
from urllib.parse import urlsplit

# ============================================================
# FIXED XAUT ORDER SIZE
# Each entry/re-entry is exactly one Delta contract (0.001 XAUT), independent of wallet balance.
# ============================================================
# ============================================================
# ADDITIVE DISCORD ALERTS — does not alter trading/order logic
# Configure DISCORD_WEBHOOK_URL in Streamlit Secrets or environment.
# ============================================================
def _load_discord_webhook_url():
    value = os.getenv("DISCORD_WEBHOOK_URL", "")
    if value:
        return str(value).strip()
    try:
        return str(st.secrets.get("DISCORD_WEBHOOK_URL", "") or "").strip()
    except Exception:
        return ""


DISCORD_WEBHOOK_URL = _load_discord_webhook_url()


def _discord_alert(alert_id, title, color, fields, footer="Trading Bot • Delta Exchange"):
    """Send one Discord embed for a newly detected live event; never replay history."""
    if not DISCORD_WEBHOOK_URL:
        return False
    sent = st.session_state.setdefault("_discord_alert_ids", set())
    if alert_id in sent:
        return False
    payload = {"embeds": [{"title": title, "color": color, "fields": fields,
                           "footer": {"text": footer},
                           "timestamp": datetime.now(timezone.utc).isoformat()}]}
    try:
        response = requests.post(DISCORD_WEBHOOK_URL, json=payload, timeout=5)
        if response.status_code in (200, 204):
            sent.add(alert_id)
            return True
        print(f"Discord alert failed: HTTP {response.status_code}")
    except Exception as exc:
        print(f"Discord webhook error: {exc}")
    return False


def _discord_field(name, value, inline=True):
    return {"name": str(name), "value": str(value)[:1024] or "-", "inline": inline}


def _discord_register_cycle_event(cycle_key, event_type, event_key):
    """Count each exchange-confirmed target/re-entry once inside its SuperTrend cycle."""
    cycle_key = str(cycle_key or "NO_CYCLE")
    event_type = str(event_type).upper()
    counts_by_cycle = st.session_state.setdefault("_discord_cycle_event_counts", {})
    seen_by_cycle = st.session_state.setdefault("_discord_cycle_counted_event_keys", {})
    counts = counts_by_cycle.setdefault(cycle_key, {"REENTRY": 0, "TARGET": 0, "REENTRY_TARGET": 0})
    seen = seen_by_cycle.setdefault(cycle_key, set())
    unique_key = f"{event_type}|{event_key}"
    if unique_key not in seen:
        seen.add(unique_key)
        counts[event_type] = int(counts.get(event_type, 0)) + 1
    return dict(counts)


def _discord_cycle_count_fields(cycle_key, counts):
    return [
        _discord_field("🔁 SIGNAL CYCLE", str(cycle_key), inline=False),
        _discord_field("📊 RE-ENTRY COUNT THIS SIGNAL", counts.get("REENTRY", 0)),
        _discord_field("🎯 TARGET COUNT THIS SIGNAL", counts.get("TARGET", 0)),
        _discord_field("🔄 RE-ENTRY TARGET COUNT", counts.get("REENTRY_TARGET", 0)),
    ]


def _discord_exact(value, default="-"):
    """Keep exchange-provided decimal precision; never round for display."""
    if value in (None, ""):
        return default
    try:
        from decimal import Decimal
        number_value = Decimal(str(value))
        if not number_value.is_finite():
            return default
        # Decimal(str(...)) preserves the source decimal digits without binary-float rounding.
        return format(number_value, "f")
    except Exception:
        return str(value)[:100]


def _discord_order_text(order, live_price=None):
    """Build a concise order line using only values returned by Delta."""
    oid = order.get("id", order.get("order_id", "-"))
    side = str(order.get("side", "-")).upper()
    order_type = str(order.get("order_type", order.get("type", "-"))).upper()
    state = str(order.get("state", order.get("status", "-"))).upper()
    price = order.get("limit_price", order.get("price", order.get("average_fill_price")))
    qty = order.get("size", order.get("quantity", order.get("order_size", "-")))
    filled = order.get("filled_size", order.get("filled_quantity", order.get("executed_size", 0)))
    remaining = order.get("unfilled_size", order.get("remaining_size"))
    label = order.get("client_order_id", order.get("client_id", order.get("label", "")))
    if remaining in (None, ""):
        try:
            remaining = max(0, float(qty) - float(filled or 0))
        except Exception:
            remaining = "-"
    parts = [f"ID `{oid}` | {side} {order_type} | {state}",
             f"Price `{_discord_exact(price)}` | Qty `{_discord_exact(qty)}`",
             f"Filled `{_discord_exact(filled, '0')}` | Remaining `{_discord_exact(remaining)}`"]
    if live_price is not None:
        parts.append(f"Active Price `{_discord_exact(live_price)}`")
    if label:
        parts.append(f"Tag `{str(label)[:70]}`")
    return "\n".join(parts)


def _discord_send_panel(account_id, panel_name, rows, live_price=None, color=3447003, note=""):
    """Baseline silently, then post only when the real exchange snapshot changes."""
    if not DISCORD_WEBHOOK_URL:
        return False
    rows = list(rows or [])
    lines = [_discord_order_text(row, live_price) for row in rows[:8] if isinstance(row, dict)]
    if not lines:
        lines = ["इस श्रेणी में अभी कोई वास्तविक Exchange रिकॉर्ड नहीं है।"]
    description = "\n\n".join(lines)
    if note:
        description = f"{note}\n\n{description}"
    # Hash order state without the changing live ticker, so a five-second price
    # update does not flood Discord. The current price is included when an order
    # state actually changes and a new panel message is sent.
    stable_lines = [_discord_order_text(row, None) for row in rows[:8] if isinstance(row, dict)]
    stable_description = "\n\n".join(stable_lines) if stable_lines else "इस श्रेणी में अभी कोई वास्तविक Exchange रिकॉर्ड नहीं है।"
    if note:
        stable_description = f"{note}\n\n{stable_description}"
    import hashlib as _hashlib
    snapshot_hash = _hashlib.sha256(stable_description.encode("utf-8")).hexdigest()[:20]
    state_key = f"_discord_panel_state_{str(account_id).replace(' ', '_')}_{panel_name}"
    # First snapshot is only a baseline. Never send old orders/history that
    # already existed before this live session started.
    if state_key not in st.session_state:
        st.session_state[state_key] = snapshot_hash
        return False
    if st.session_state.get(state_key) == snapshot_hash:
        return False
    payload = {"embeds": [{
        "title": f"{account_id} • {panel_name}",
        "description": description[:4000],
        "color": int(color),
        "footer": {"text": "Delta Exchange India • Real API data only • Decimal precision preserved"},
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }]}
    try:
        response = requests.post(DISCORD_WEBHOOK_URL, json=payload, timeout=5)
        if response.status_code in (200, 204):
            st.session_state[state_key] = snapshot_hash
            return True
        print(f"Discord {panel_name} panel failed: HTTP {response.status_code}")
    except Exception as exc:
        print(f"Discord {panel_name} panel webhook error: {type(exc).__name__}")
    return False


def _discord_fee_from_fill(fill):
    """Read a fee only when an actual exchange fill/order record supplies it."""
    fee_keys = (
        "commission", "commission_amount", "commission_paid", "commission_fee",
        "fee", "fee_amount", "fill_fee", "trading_fee", "transaction_fee",
        "maker_fee", "taker_fee", "fees",
    )
    for key in fee_keys:
        value = fill.get(key)
        if value not in (None, "") and not isinstance(value, (dict, list)):
            try:
                from decimal import Decimal
                Decimal(str(value))
                return key, _discord_exact(value)
            except Exception:
                continue
    # Some API wrappers nest the fee inside a metadata object.
    meta = fill.get("meta_data") if isinstance(fill.get("meta_data"), dict) else {}
    for key in fee_keys:
        value = meta.get(key)
        if value not in (None, "") and not isinstance(value, (dict, list)):
            try:
                from decimal import Decimal
                Decimal(str(value))
                return f"meta_data.{key}", _discord_exact(value)
            except Exception:
                continue
    return None, None


def _discord_touch_alert(order, live_price, level_price, touch_time):
    """Send one colourful Discord embed only when a live observed price crosses an active order level."""
    oid = order.get("id", order.get("order_id", "-"))
    side = str(order.get("side", "-")).upper()
    label = str(order.get("client_order_id", order.get("client_id", order.get("label", ""))))
    label_upper = label.upper()
    if "_TGT_" in label_upper or "TARGET" in label_upper or order.get("reduce_only"):
        role, title, color, emoji = "TARGET TOUCH", "🎯 TARGET PRICE TOUCHED", 3066993, "🎯"
    elif "_RE_" in label_upper or "REENTRY" in label_upper:
        role, title, color, emoji = "RE-ENTRY TOUCH", "🔁 RE-ENTRY PRICE TOUCHED", 10181046, "🔁"
    elif "_ENT_" in label_upper or "ENTRY" in label_upper:
        role, title, color, emoji = "ENTRY TOUCH", "📍 ENTRY PRICE TOUCHED", 3447003, "📍"
    elif side == "BUY":
        role, title, color, emoji = "BUY ORDER TOUCH", "🟢 BUY LIMIT PRICE TOUCHED", 5763719, "🟢"
    else:
        role, title, color, emoji = "SELL ORDER TOUCH", "🔴 SELL LIMIT PRICE TOUCHED", 15158332, "🔴"

    alert_id = f"TOUCH_{oid}_{_discord_exact(level_price)}_{touch_time}"
    return _discord_alert(
        alert_id,
        f"{emoji} {title}",
        color,
        [
            _discord_field("Event", role),
            _discord_field("Exchange Order ID", oid),
            _discord_field("Side / Type", f"{side} / {str(order.get('order_type', order.get('type', 'LIMIT'))).upper()}"),
            _discord_field("Order Level", _discord_exact(level_price)),
            _discord_field("Live Market Price at Touch", _discord_exact(live_price)),
            _discord_field("Quantity", _discord_exact(order.get("size", order.get("quantity", order.get("order_size", "-"))))),
            _discord_field("Order Tag", label or "-", inline=False),
            _discord_field("Observed Touch Time", touch_time, inline=False),
            _discord_field("Important", "यह केवल लाइव मार्केट-price touch alert है; इससे order fill की पुष्टि नहीं होती। Fill status Delta Exchange record से अलग verify होगा।", inline=False),
        ],
        "Delta Exchange India • Live observed price touch",
    )


def _discord_check_live_order_touches(open_orders, live_price):
    """Alert only on a price crossing observed during this active dashboard session.

    First observation establishes a baseline and never sends historical/stale alerts.
    A newly seen order is also baseline-only. Reopening the dashboard therefore does
    not replay old touches or old Exchange history.
    """
    try:
        price = float(live_price)
        if not math.isfinite(price) or price <= 0:
            return
    except (TypeError, ValueError):
        return

    active_states = {"open", "pending", "active", "partially_filled", "partiallyfilled", "triggered"}
    current = {}
    for order in (open_orders or []):
        if not isinstance(order, dict):
            continue
        state = str(order.get("state", order.get("status", ""))).lower().replace("-", "_")
        if state and state not in active_states:
            continue
        oid = order.get("id", order.get("order_id"))
        raw_level = order.get("limit_price", order.get("price"))
        if oid in (None, "") or raw_level in (None, ""):
            continue
        try:
            level = float(raw_level)
            if not math.isfinite(level) or level <= 0:
                continue
        except (TypeError, ValueError):
            continue
        current[str(oid)] = (order, level)

    tracker = st.session_state.get("_discord_live_touch_tracker")
    now_text = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")
    if not isinstance(tracker, dict) or not isinstance(tracker.get("orders"), dict):
        st.session_state["_discord_live_touch_tracker"] = {"last_price": price, "orders": {k: v[1] for k, v in current.items()}}
        return

    previous_price = tracker.get("last_price")
    previous_orders = tracker.get("orders", {})
    try:
        previous_price = float(previous_price)
    except (TypeError, ValueError):
        previous_price = None

    if previous_price is not None:
        for oid, (order, level) in current.items():
            # Only monitor orders already observed on the prior active refresh.
            if oid not in previous_orders:
                continue
            try:
                previous_level = float(previous_orders[oid])
            except (TypeError, ValueError):
                continue
            if abs(previous_level - level) > max(1e-12, abs(level) * 1e-10):
                continue  # changed order price: establish the new level first
            crossed = (previous_price < level <= price) or (previous_price > level >= price)
            if crossed:
                _discord_touch_alert(order, price, level, now_text)

    st.session_state["_discord_live_touch_tracker"] = {"last_price": price, "orders": {k: v[1] for k, v in current.items()}}


def _discord_check_order_lifecycle(open_orders, closed_orders, live_price=None):
    """Post one colourful, separate Discord embed per NEW order/state transition.

    The first exchange snapshot is baseline-only to prevent replaying old history
    when the dashboard opens. Later changes are based on real Delta order records.
    """
    if not DISCORD_WEBHOOK_URL:
        return
    current = {}
    for bucket, rows in (("OPEN", open_orders or []), ("HISTORY", closed_orders or [])):
        for row in rows:
            if not isinstance(row, dict):
                continue
            nested = row.get("order") if isinstance(row.get("order"), dict) else {}
            oid = row.get("id", row.get("order_id", nested.get("id")))
            if oid in (None, ""):
                continue
            oid = str(oid)
            state = str(row.get("state", row.get("status", "open" if bucket == "OPEN" else "unknown"))).upper().replace("-", "_")
            side = str(row.get("side", nested.get("side", "-"))).upper()
            typ = str(row.get("order_type", row.get("type", nested.get("order_type", "LIMIT")))).upper()
            tag = str(row.get("client_order_id", row.get("client_id", row.get("label", ""))) or "")
            price = row.get("limit_price", row.get("price", row.get("average_fill_price")))
            qty = row.get("size", row.get("quantity", row.get("order_size", "-")))
            filled = row.get("filled_size", row.get("filled_quantity", row.get("executed_size", row.get("filled", 0))))
            role_text = tag.upper()
            if any(x in role_text for x in ("_TGT_", "_TARGET_", "_TP_")) or row.get("reduce_only"):
                role = "TARGET / EXIT"
            elif "_RE_" in role_text or "REENTRY" in role_text:
                role = "RE-ENTRY"
            elif "_ENT_" in role_text or "_ENTRY_" in role_text:
                role = "ENTRY"
            else:
                role = "GRID ORDER"
            # Include fill amount in the signature so partial fills are reported too.
            signature = "|".join((bucket, state, side, typ, _discord_exact(price), _discord_exact(qty), _discord_exact(filled, "0"), tag, role))
            current[oid] = {"signature": signature, "bucket": bucket, "state": state, "side": side,
                            "type": typ, "tag": tag, "price": price, "qty": qty, "filled": filled,
                            "role": role, "row": row}

    state_key = "_discord_order_lifecycle_tracker_v2"
    previous = st.session_state.get(state_key)
    if not isinstance(previous, dict):
        # Do not announce old exchange orders/history at first dashboard load.
        st.session_state[state_key] = {k: v["signature"] for k, v in current.items()}
        return

    for oid, item in current.items():
        old_signature = previous.get(oid)
        if old_signature == item["signature"]:
            continue
        # New order on the exchange: it is pending/open, not executed.
        if old_signature is None and item["bucket"] == "OPEN":
            title, color, status = "🟡 PENDING ORDER — EXCHANGE पर लगाया गया", 0xF1C40F, "LIMIT ऑर्डर एक्सचेंज पर मौजूद है; अभी पूर्ण Execute होने की पुष्टि नहीं है।"
        elif item["state"] in {"FILLED", "CLOSED", "COMPLETED"} or (item["bucket"] == "HISTORY" and str(item["filled"]) not in {"0", "0.0", "None", ""}):
            if item["role"] == "TARGET / EXIT":
                title, color, status = "🎯 TARGET ORDER EXECUTED — TARGET HIT", 0x00BFFF, "एक्सचेंज रिकॉर्ड में Target/Exit ऑर्डर Execute/close हुआ है। Entry/Exit और Net P/L का अलग trade-detail संदेश तभी आएगा जब वास्तविक fill/fee डेटा उपलब्ध हो।"
            else:
                title, color, status = "🟢 ORDER EXECUTED — EXCHANGE FILL", 0x2ECC71, "एक्सचेंज रिकॉर्ड में ऑर्डर Fill/Execute हुआ है।"
        elif item["state"] in {"CANCELLED", "CANCELED", "REJECTED", "FAILED", "EXPIRED"}:
            title, color, status = "🔴 ORDER CANCELLED / REJECTED", 0xE74C3C, "एक्सचेंज रिकॉर्ड के अनुसार ऑर्डर Cancel/Reject/Expire हुआ है।"
        elif old_signature is not None and item["state"] in {"OPEN", "PENDING", "ACTIVE", "PARTIALLY_FILLED", "PARTIALLYFILLED"} and str(item["filled"]) not in {"0", "0.0", "None", ""}:
            title, color, status = "🟠 ORDER PARTIALLY FILLED", 0xE67E22, "ऑर्डर का कुछ हिस्सा Execute हुआ है; शेष मात्रा अभी बाकी हो सकती है।"
        elif old_signature is None:
            # New history record with unknown status: don't mislabel as executed.
            title, color, status = "🔵 EXCHANGE ORDER UPDATE", 0x3498DB, "एक्सचेंज से नया ऑर्डर रिकॉर्ड प्राप्त हुआ है; स्थिति नीचे दी गई है।"
        else:
            # Avoid sending routine state noise for unchanged/open records.
            if old_signature.split("|")[1:3] == item["signature"].split("|")[1:3]:
                continue
            title, color, status = "🔵 ORDER STATUS UPDATED", 0x3498DB, "एक्सचेंज पर ऑर्डर की स्थिति बदली है।"

        _discord_alert(
            f"ORDER_LIFECYCLE_{oid}_{hashlib.sha256(item['signature'].encode('utf-8')).hexdigest()[:12]}",
            f"{title} · {item['role']}", color,
            [
                _discord_field("वर्तमान स्थिति", status, inline=False),
                _discord_field("ऑर्डर का प्रकार", item["role"], inline=False),
                _discord_field("Side / Order Type", f"{item['side']} / {item['type']}"),
                _discord_field("Exchange Order ID", oid),
                _discord_field("Order Price", _decimal_7(item["price"])),
                _discord_field("Quantity", _decimal_7(item["qty"])),
                _discord_field("Filled Quantity", _decimal_7(item["filled"], "0.0000000")),
                _discord_field("Live Price at Update", _decimal_7(live_price) if live_price is not None else "उपलब्ध नहीं"),
                _discord_field("Order Tag", item["tag"] or "-", inline=False),
                _discord_field("Exchange Update Time (IST)", datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST"), inline=False),
            ],
            "DELTA EXCHANGE INDIA • REAL ORDER STATUS • EACH EVENT IN ITS OWN BLOCK",
        )
    st.session_state[state_key] = {k: v["signature"] for k, v in current.items()}


def _discord_send_order_lifecycle_panels(account_id, open_orders, closed_orders, fills, live_price=None):
    """Separate open-entry, pending, exit, filled, closed, cancelled/rejected, and fee panels."""
    open_orders = [x for x in (open_orders or []) if isinstance(x, dict)]
    closed_orders = [x for x in (closed_orders or []) if isinstance(x, dict)]
    fills = [x for x in (fills or []) if isinstance(x, dict)]

    def state_of(row):
        return str(row.get("state", row.get("status", ""))).lower().replace("-", "_")

    def filled_qty(row):
        for key in ("filled_size", "filled_quantity", "executed_size", "filled"):
            if row.get(key) not in (None, ""):
                try:
                    return float(row[key])
                except Exception:
                    pass
        return 0.0

    def is_exit(row):
        label = " ".join(str(row.get(k, "")) for k in ("client_order_id", "client_id", "label", "reduce_only", "order_type")).lower()
        return bool(row.get("reduce_only")) or any(x in label for x in ("target", "exit", "close", "tp_"))

    active = [o for o in open_orders if state_of(o) in {"open", "pending", "active", "partially_filled", "partiallyfilled"}]
    pending = [o for o in active if filled_qty(o) <= 0 and not is_exit(o)]
    exit_orders = [o for o in active if is_exit(o)]
    open_entry = [o for o in active if not is_exit(o)]
    filled_orders = [o for o in closed_orders if state_of(o) in {"filled", "closed", "completed"} or filled_qty(o) > 0]
    closed_only = [o for o in closed_orders if state_of(o) in {"closed", "filled", "completed"}]
    cancelled_rejected = [o for o in closed_orders if state_of(o) in {"cancelled", "canceled", "rejected", "failed", "expired"}]

    _discord_send_panel(account_id, "OPEN ENTRY / RE-ENTRY ORDERS", open_entry, live_price, 3066993,
                        f"Active entry/re-entry orders: {len(open_entry)}")
    _discord_send_panel(account_id, "PENDING ORDERS", pending, live_price, 16776960,
                        f"Unfilled entry orders waiting on the exchange: {len(pending)}")
    _discord_send_panel(account_id, "EXIT / TARGET ORDERS", exit_orders, live_price, 15158332,
                        f"Active exit/target orders: {len(exit_orders)}")
    _discord_send_panel(account_id, "FILLED ORDERS", filled_orders, live_price, 5763719,
                        f"Exchange history records with execution: {len(filled_orders)}")
    _discord_send_panel(account_id, "CLOSED TRADES / ORDERS", closed_only, live_price, 3447003,
                        f"Exchange closed/filled records: {len(closed_only)}")
    _discord_send_panel(account_id, "CANCELLED / REJECTED ORDERS", cancelled_rejected, live_price, 10038562,
                        f"Cancelled/rejected/expired records: {len(cancelled_rejected)}")

    # One separate fee report, sourced only from actual fill fee fields.
    fee_lines = []
    gross_realized_values = []
    actual_fee_values = []
    fee_currency_seen = set()
    for fill in fills[-8:]:
        fee_key, fee_value = _discord_fee_from_fill(fill)
        oid = fill.get("order_id", (fill.get("order") or {}).get("id", "-"))
        fill_id = fill.get("id", fill.get("fill_id", "-"))
        fee_currency = fill.get("fee_currency", fill.get("commission_asset", fill.get("currency", fill.get("settling_asset_symbol", ""))))
        pnl_value = next((fill.get(k) for k in ("realized_pnl", "realized_profit", "realized_pnl_usd", "realized_profit_loss") if fill.get(k) not in (None, "")), None)
        if pnl_value is not None:
            try:
                from decimal import Decimal as _Decimal
                gross_realized_values.append(_Decimal(str(pnl_value)))
            except Exception:
                pass
        if fee_value is not None:
            try:
                from decimal import Decimal as _Decimal
                actual_fee_values.append(_Decimal(str(fee_value)))
                if fee_currency:
                    fee_currency_seen.add(str(fee_currency))
            except Exception:
                pass
        if fee_value is None and pnl_value is None:
            continue
        fee_lines.append(
            f"Fill ID `{fill_id}` | Order ID `{oid}` | Side `{str(fill.get('side', '-')).upper()}`\n"
            f"Fill Price `{_discord_exact(fill.get('price'))}` | Qty `{_discord_exact(fill.get('size', fill.get('quantity')))}`\n"
            f"Actual {fee_key} `{fee_value}` {fee_currency}" if fee_value is not None else
            f"Fill ID `{fill_id}` | Order ID `{oid}` | Realized P/L `{_discord_exact(pnl_value)}`"
        )
    if gross_realized_values:
        gross_total = sum(gross_realized_values)
        fee_total = sum(actual_fee_values) if actual_fee_values else None
        fee_currency_label = ", ".join(sorted(fee_currency_seen)) or "API fee currency not specified"
        fee_lines.insert(0, f"Gross realized P/L reported by fills: `{format(gross_total, 'f')}`")
        if fee_total is not None:
            fee_lines.insert(1, f"Actual fill fees summed: `{format(fee_total, 'f')}` {fee_currency_label}")
            fee_lines.insert(2, f"Net realized P/L (gross less listed fees): `{format(gross_total - fee_total, 'f')}` {fee_currency_label}")
        else:
            fee_lines.insert(1, "Net P/L not calculated: actual fee fields were not returned for these fills.")
    else:
        fee_lines.insert(0, "Exchange fill rows did not expose a recognized realized-P/L field; net profit is not guessed.")
    _discord_send_panel(account_id, "ACTUAL FILL FEES & NET P/L", [], live_price, 15105570,
                        "\n\n".join(fee_lines) if fee_lines else
                        "Delta fills API ने कोई fill record नहीं लौटाया; अनुमानित फीस या P/L नहीं दिखाया गया।")


def _decimal_7(value, default="UNAVAILABLE"):
    """Format numeric exchange values to seven decimal places (0.0000001 precision)."""
    if value in (None, ""):
        return default
    try:
        from decimal import Decimal, InvalidOperation
        number_value = Decimal(str(value))
        if not number_value.is_finite():
            return default
        return format(number_value, ".7f")
    except Exception:
        return default


def _discord_supertrend_signal(symbol, action, position_status, price, quantity, candle_time,
                               old_signal="UNKNOWN", actual_action="Signal detected; exchange order status is reported separately"):
    """Send one rich, colour-coded SuperTrend flip embed; never claim an unverified fill."""
    action, position_status = str(action).upper(), str(position_status).upper()
    old_signal = str(old_signal or "UNKNOWN").upper()
    colors = {"BUY": 0x2ECC71, "SELL": 0xE74C3C}
    icon = "🟢" if action == "BUY" else "🔴"
    return _discord_alert(
        f"ST_{symbol}_{old_signal}_{action}_{position_status}_{candle_time}",
        f"{icon} SUPERTREND SIGNAL CHANGE — {old_signal} → {action} · {symbol}",
        colors.get(action, 0x3498DB),
        [
            _discord_field("🚦 SIGNAL CHANGE", f"**{old_signal} → {action}**", inline=False),
            _discord_field("⏱️ STRATEGY SETTINGS", "Timeframe: **1M** · ATR: **10** · Multiplier: **3.0** · Source: **HL2** · Confirmed candle close", inline=False),
            _discord_field("🕯️ CONFIRMED CANDLE TIME (IST)", candle_time, inline=False),
            _discord_field("🎬 ACTUAL ACTION", actual_action, inline=False),
            _discord_field("📍 SIGNAL PRICE", _discord_exact(price)),
            _discord_field("📦 SIGNAL QUANTITY", f"{quantity} {symbol}"),
            _discord_field("🧭 BOT POSITION STATUS", position_status),
            _discord_field("🔄 NEW SIGNAL CYCLE", "New confirmed 1-minute signal; reverse position if direction changes", inline=False),
            _discord_field("🕒 ALERT TIME (IST)", datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST"), inline=False),
        ],
        "🟣 DELTA EXCHANGE INDIA • SUPERTREND SIGNAL • CONFIRMED CANDLE")


def _discord_target_hit(symbol, level, target_price, current_price, quantity, trigger_time, alert_type="TARGET", cycle_key="", cycle_counts=None):
    return _discord_alert(
        f"{alert_type}_{symbol}_L{level}_{trigger_time}",
        f"🎯 {alert_type.replace('_', ' ')} HIT: L{level} {symbol}", 3066993,
        [_discord_field("Status", f"L{level} HIT"),
         _discord_field("Target Price", f"{_discord_exact(target_price)}"),
         _discord_field("Current Market Price", f"{_discord_exact(current_price)}"),
         _discord_field("Quantity Executed", f"{quantity} contracts"),
         *_discord_cycle_count_fields(cycle_key, cycle_counts or {}),
         _discord_field("Trigger Time", trigger_time),
         _discord_field("Alert Time", datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST"))],
        "Trading Bot • Target Hit Alert")


def _discord_reentry(symbol, action, level, price, quantity, candle_time, cycle_key="", cycle_counts=None):
    action = str(action).upper()
    return _discord_alert(
        f"REENTRY_{symbol}_{action}_L{level}_{candle_time}",
        f"🔄 RE-ENTRY ALERT: {action} {symbol}", 3066993 if action == "BUY" else 15158332,
        [_discord_field("Action", f"{action} RE-ENTRY"), _discord_field("Level", f"L-{level}"),
         _discord_field("Position Status", "OPEN / FILLED"),
         _discord_field("Re-Entry Price", f"{_discord_exact(price)}"),
         _discord_field("Quantity", f"{quantity} contracts"),
         *_discord_cycle_count_fields(cycle_key, cycle_counts or {}),
         _discord_field("Candle Time", candle_time)],
        "Trading Bot • Re-Entry Alert")


# ============================================================
# SETTINGS
# ============================================================

# ============================================================
# REAL PRODUCTION ENVIRONMENT ONLY — no production switch.
# Use REAL_OWNER_API_KEY and REAL_OWNER_API_SECRET in Secrets/env.
# ============================================================
TRADING_MODE = "REAL"
BASE_URL = "https://api.india.delta.exchange"
PUBLIC_WS_URL = "wss://public-socket.india.delta.exchange"
PUBLIC_REST_V2_URL = BASE_URL + "/v2"

def _read_secret(name, default=""):
    """Read a credential from Streamlit Secrets first, then environment."""
    try:
        value = st.secrets.get(name, default)
    except Exception:
        value = os.getenv(name, default)
    if value in (None, ""):
        value = os.getenv(name, default)
    return str(value or "")


def _load_owner_credentials():
    """Load production credentials only; never fall back to other keys."""
    return _read_secret("REAL_OWNER_API_KEY"), _read_secret("REAL_OWNER_API_SECRET")

SYMBOL = "XAUTUSD"  # XAUTUSD-only REAL dashboard
PRODUCT_ID = int(os.getenv("DELTA_PRODUCT_ID", "-1"))
PRODUCT_VERIFIED = False
PRODUCT_DETAILS = {}
PRODUCT_ERROR = f"{TRADING_MODE} XAUTUSD product has not been verified yet."

# ------------------------------------------------------------
# SUPERTREND REMOTE CONTROL DEFAULTS
# ------------------------------------------------------------
# Fixed strategy settings used by the signal engine and dashboard.
TIMEFRAME = "1m"
ATR_PERIOD = 10
MULTIPLIER = 3.0

_TIMEFRAME_SECONDS = {"1m": 60}
CANDLE_SECONDS = _TIMEFRAME_SECONDS.get(TIMEFRAME, 60)

REFRESH_SECONDS = 5

# Mode flags are derived from the one switch above; do not edit separately.
REAL_MARKET_ONLY = True

# ============================================================
# DEFAULT REMOTE CONTROL SETTINGS
# ============================================================

DEFAULT_BUY_OFFSET = int(
    os.getenv("BUY_OFFSET", "0")
)

DEFAULT_SELL_OFFSET = int(
    os.getenv("SELL_OFFSET", "0")
)

# ============================================================
# FIXED ORDER QUANTITY
# This setting is visible in the dashboard and can be changed
# without editing the Python file.
# 1 Delta contract = 0.001 XAUT per signal entry (fixed).
# ============================================================
CONTRACT_XAUT = 0.001

# ============================================================
# OWNER ACCOUNT — SINGLE ACCOUNT SETTINGS
# ============================================================
OWNER_DEFAULT_QTY = 0.001  # XAUT units per order: one contract

# Fixed quantity: one exchange contract per order.
OWNER_ORDER_QTY = 0.001
ACCOUNT_VIEW = "OWNER ACCOUNT"

def _qty_to_contracts(qty_xaut):
    """Convert XAUT units to whole Delta contracts using verified product unit."""
    total = float(qty_xaut) / CONTRACT_XAUT
    if abs(total - round(total)) > 1e-8:
        raise ValueError("XAUTUSD quantity must be an exact multiple of 0.001 XAUT per contract")
    return int(round(total))

OWNER_ORDER_SIZE = 1  # fixed one lot per order; product metadata is verified below

# ============================================================
# OWNER ACCOUNT DIRECTION REMOTE CONTROL
# ============================================================
_DIRECTION_OPTIONS = ["SUPER TREND"]
OWNER_DIRECTION_MODE = "SUPER TREND"
st.caption("Trading direction is controlled only by the confirmed 1-minute SuperTrend signal.")

OWNER_EFFECTIVE_DIRECTION = ""

def _resolve_account_direction(mode, supertrend_direction):
    mode = str(mode or "SUPER TREND").upper().strip()
    st_dir = str(supertrend_direction or "").upper().strip()
    return st_dir if st_dir in ("BUY", "SELL") else ""

# Backward-compatible names used by the existing engine.
ORDER_QTY = float(OWNER_ORDER_QTY)
DEFAULT_ORDER_SIZE = 1  # fixed 1 Delta contract = 0.001 XAUT per order

# Signal entries are sent immediately after a confirmed candle-close flip.
DEFAULT_LIMIT_TIMEOUT = int(
    os.getenv("LIMIT_TIMEOUT", "6000000")
)

# ============================================================
# PAGE
# ============================================================

st.set_page_config(
    page_title="Sanjay Rana XAUTUSD Real Trading",
    page_icon="📈",
    layout="wide"
)

# ============================================================
# SUPERTREND REMOTE CONTROL — MAIN DASHBOARD (VISIBLE)
# ============================================================
st.markdown(
    """
    <div style="margin-top:10px;padding:14px 16px;border-radius:14px;
    background:linear-gradient(135deg,#0f172a,#172554);
    border:2px solid #38bdf8;box-shadow:0 0 16px rgba(56,189,248,.18);">
      <div style="font-size:22px;font-weight:950;color:#38bdf8;">🎛️ SUPERTREND REMOTE CONTROL</div>
      <div style="margin-top:4px;font-size:13px;font-weight:700;color:#cbd5e1;">
        Fixed setting: 1-minute candle, ATR 10, Multiplier 3.0, HL2. Signals are confirmed only after candle close.
      </div>
    </div>
    """,
    unsafe_allow_html=True,
)

# Fixed single SuperTrend configuration: 1M / ATR 10 / Multiplier 3.0 / HL2.
TIMEFRAME = "1m"
ATR_PERIOD = 10
MULTIPLIER = 3.0
CANDLE_SECONDS = 60

st.markdown(
    "<div style='margin:6px 0 14px 0;padding:9px 12px;border-radius:9px;background:#111827;border:1px solid #334155;color:#e2e8f0;font-weight:900;'>🎯 ACTIVE SUPERTREND: <span style='color:#22c55e;'>1M</span> &nbsp;|&nbsp; ATR <span style='color:#38bdf8;'>10</span> &nbsp;|&nbsp; MULTIPLIER <span style='color:#facc15;'>3.0</span> &nbsp;|&nbsp; HL2 &nbsp;|&nbsp; Confirmed Candle Close</div>",
    unsafe_allow_html=True,
)


st.markdown(
    f"""
    <style>
    .sr-banner {{
        position: relative; width: 100%; overflow: hidden;
        border-radius: 12px; margin: 0 0 16px 0;
    }}
    .sr-banner img {{display:block;width:100%;height:auto;}}
    .sr-banner-title {{
        position:absolute; top:2%; left:50%; transform:translateX(-50%);
        width:max-content; max-width:96%; text-align:center;
        font-size:clamp(15px, 2.5vw, 39px); font-weight:900;
        color:#ffffff; text-shadow:0 2px 7px #000, 0 0 12px #000;
        background:rgba(0,0,0,.72); border-radius:9px;
        padding:8px 15px; letter-spacing:.5px;
    }}
    @media(max-width:600px) {{
        .sr-banner-title {{font-size:clamp(10px,3.15vw,18px);padding:5px 7px;top:1%;}}
    }}
    </style>
    <div class="sr-banner">
      <div class="sr-banner-title">SANJAY RANA REAL SUPERTREND DASHBOARD</div>
    </div>
    """,
    unsafe_allow_html=True,
)


# ------------------------------------------------------------
# Removed decorative SANJAY RANA / animated SuperTrend BUY-SELL panel (not real market data).

st.caption("SUPERTREND FIXED SETTING: 1M | ATR 10 | MULTIPLIER 3.0 | HL2 | CONFIRMED CANDLE CLOSE")


# ============================================================
# INDIAN TIME
# ============================================================

IST = timezone(timedelta(hours=5, minutes=30))


def indian_time(timestamp):
    try:
        ts = int(float(timestamp))

        if ts > 10_000_000_000:
            ts = ts // 1000

        return datetime.fromtimestamp(
            ts,
            tz=timezone.utc
        ).astimezone(IST).strftime(
            "%Y-%m-%d %H:%M:%S IST"
        )

    except Exception:
        return "-"


# ============================================================
# DISPLAY HELPERS
# ============================================================

def number(value, default=None):
    try:
        if value is None:
            return default
        return float(value)
    except Exception:
        return default


def show_price(value):
    value = number(value)

    if value is None:
        return "-"

    return f"{value:,.6f}"


# ============================================================
# ADDITIVE ORDER LIFECYCLE TRACKING
# Existing trading logic is intentionally left unchanged.
# ============================================================

def _order_epoch(value):
    if value is None:
        return None
    try:
        ts = float(value)
        if ts > 10_000_000_000:
            ts /= 1000.0
        return ts
    except Exception:
        return None


def _order_event_epoch(order, keys):
    for key in keys:
        if key in order and order.get(key) not in [None, ""]:
            ts = _order_epoch(order.get(key))
            if ts is not None:
                return ts
    return None


def _format_epoch(ts):
    if ts is None:
        return "-"
    return indian_time(ts)


def _duration_text(seconds):
    if seconds is None:
        return "-"
    try:
        seconds = max(0, int(seconds))
    except Exception:
        return "-"
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    if days:
        return f"{days}d {hours}h {minutes}m {secs}s"
    if hours:
        return f"{hours}h {minutes}m {secs}s"
    if minutes:
        return f"{minutes}m {secs}s"
    return f"{secs}s"


def _ensure_order_tracking():
    if "order_tracking" not in st.session_state:
        st.session_state["order_tracking"] = {}
    return st.session_state["order_tracking"]


def _remember_sent_order(order_id, data):
    if order_id is None:
        return
    tracking = _ensure_order_tracking()
    tracking[str(order_id)] = dict(data)


def _order_status_label(order):
    state = str(order.get("state", "")).lower()
    if state in {"filled", "closed"}:
        return "EXECUTED / CLOSED"
    if state in {"cancelled", "canceled"}:
        return "CANCELLED"
    if state in {"rejected", "failed"}:
        return "REJECTED"
    if state in {"open", "pending", "active", "partially_filled"}:
        return "PENDING"
    return str(order.get("state", "-")).upper()


def _order_sent_epoch(order):
    return _order_event_epoch(
        order,
        (
            "created_at_ts",
            "created_at",
            "created_time",
            "timestamp"
        )
    )


def _order_final_epoch(order):
    return _order_event_epoch(
        order,
        (
            "filled_at",
            "executed_at",
            "closed_at",
            "cancelled_at",
            "canceled_at",
            "updated_at"
        )
    )


# ============================================================
# DELTA API
# ============================================================

class DeltaAPI:

    def __init__(self, api_key=None, api_secret=None):
        # Credentials belong to this client instance. Do not mutate module-level
        # credentials when a Member status check is performed.
        self.api_key = str(api_key if api_key is not None else globals().get("API_KEY", "") or "").strip()
        self.api_secret = str(api_secret if api_secret is not None else globals().get("API_SECRET", "") or "").strip()
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": "Sanjay-Rana-Real-Trading-Bot",
            "Accept": "application/json"
        })

    def _redact_text(self, value):
        """Remove this client's credentials from any returned/logged error text."""
        text = str(value)
        for secret_value in (self.api_key, self.api_secret):
            if secret_value:
                text = text.replace(secret_value, "[REDACTED]")
        return text

    def _redact_payload(self, value):
        if isinstance(value, dict):
            return {key: self._redact_payload(item) for key, item in value.items()}
        if isinstance(value, list):
            return [self._redact_payload(item) for item in value]
        if isinstance(value, str):
            return self._redact_text(value)
        return value

    # --------------------------------------------------------
    # HMAC SIGNATURE
    # --------------------------------------------------------
    def make_signature(self, method, timestamp, path, query_string="", body=""):
        message = method.upper() + str(timestamp) + path + query_string + body
        return hmac.new(
            self.api_secret.encode("utf-8"),
            message.encode("utf-8"),
            hashlib.sha256
        ).hexdigest()

    # --------------------------------------------------------
    # REQUEST
    # --------------------------------------------------------
    def request(self, method, path, params=None, body=None, private=False):
        params = params or {}
        body = body or {}
        payload = json.dumps(body, separators=(",", ":")) if body else ""
        headers = {
            "Accept": "application/json",
            "User-Agent": "Sanjay-Rana-Real-Trading-Bot"
        }

        # Sign the same encoded query string that requests will put on the URL.
        query_string = ""
        if params:
            prepared = requests.Request(
                method.upper(), BASE_URL + path, params=params
            ).prepare()
            encoded_query = urlsplit(prepared.url).query
            if encoded_query:
                query_string = "?" + encoded_query

        if private:
            if not self.api_key or not self.api_secret:
                return {
                    "success": False,
                    "error": {"code": "missing_credentials", "message": "API credentials are not configured."}
                }
            timestamp = str(int(time.time()))
            signature = self.make_signature(method, timestamp, path, query_string, payload)
            headers.update({
                "api-key": self.api_key,
                "timestamp": timestamp,
                "signature": signature,
                "Content-Type": "application/json"
            })

        try:
            response = self.session.request(
                method.upper(), BASE_URL + path,
                params=params,
                data=payload if payload else None,
                headers=headers,
                timeout=15
            )
            try:
                data = response.json()
            except Exception:
                return {
                    "success": False,
                    "error": {
                        "code": "non_json_response",
                        "message": f"Delta API returned a non-JSON response (HTTP {response.status_code})."
                    }
                }

            # A non-2xx HTTP status must never count as a successful connection.
            if not response.ok:
                if isinstance(data, dict):
                    data = dict(data)
                    data["success"] = False
                    data.setdefault("error", {
                        "code": f"http_{response.status_code}",
                        "message": f"Delta API returned HTTP {response.status_code}."
                    })
                else:
                    data = {
                        "success": False,
                        "error": {
                            "code": f"http_{response.status_code}",
                            "message": f"Delta API returned HTTP {response.status_code}."
                        }
                    }
            return self._redact_payload(data)
        except requests.exceptions.Timeout:
            return {"success": False, "error": {"code": "timeout", "message": "Delta API request timed out."}}
        except requests.exceptions.RequestException as exc:
            return {"success": False, "error": {"code": "network_error", "message": self._redact_text(type(exc).__name__)}}
        except Exception as exc:
            return {"success": False, "error": {"code": "request_error", "message": self._redact_text(type(exc).__name__)}}

    # --------------------------------------------------------
    # PUBLIC
    # --------------------------------------------------------

    def candles(self):

        # Keep the existing candle source/logic, but fetch enough completed
        # Completed 1-minute candles for the fixed SuperTrend 10,3 calculation and chart.
        end = int(time.time())
        chunk = 500 * CANDLE_SECONDS
        all_rows = []

        for _n in range(4):
            start = end - chunk
            response = self.request(
                "GET",
                "/v2/history/candles",
                params={
                    "symbol": SYMBOL,
                    "resolution": TIMEFRAME,
                    "start": start,
                    "end": end
                }
            )
            if not isinstance(response, dict) or not response.get("success"):
                if all_rows:
                    break
                return response
            result = response.get("result")
            if isinstance(result, list):
                all_rows.extend(result)
            end = start

        return {
            "success": True,
            "result": all_rows
        }


    def ticker(self):

        return self.request(
            "GET",
            f"/v2/tickers/{SYMBOL}"
        )


    # --------------------------------------------------------
    # PRIVATE
    # --------------------------------------------------------

    def open_orders(self):

        if not PRODUCT_VERIFIED:
            return {"success": False, "error": {"code": "product_unverified", "message": PRODUCT_ERROR}}

        # FIX: Delta's /v2/orders endpoint defaults to page_size=10 when no
        # page_size is sent. The previous implementation never sent page_size
        # and never followed the "after" cursor, so only the first 10 open
        # orders were ever returned here — even though many more orders were
        # genuinely active on the exchange order book. This caused upper/later-created
        # levels to silently disappear from the dashboard while still being
        # fully live on the exchange order book.
        rows = []
        cursor = None
        seen_cursors = set()
        last_response = None

        for _page in range(10):
            params = {
                "product_id": PRODUCT_ID,
                "state": "open",
                "page_size": 100,
            }
            if cursor:
                params["after"] = cursor

            response = self.request(
                "GET",
                "/v2/orders",
                params=params,
                private=True
            )
            last_response = response

            if not isinstance(response, dict) or response.get("success") is not True:
                if rows:
                    break
                return response if isinstance(response, dict) else {
                    "success": False,
                    "error": "Invalid open orders response"
                }

            result = response.get("result", [])
            if isinstance(result, list):
                rows.extend(item for item in result if isinstance(item, dict))

            meta = response.get("meta", {})
            next_cursor = meta.get("after") if isinstance(meta, dict) else None
            if not next_cursor or str(next_cursor) in seen_cursors:
                break
            seen_cursors.add(str(next_cursor))
            cursor = str(next_cursor)

        return {
            "success": True,
            "result": rows,
            "meta": {"pages_limit": 10, "rows_loaded": len(rows)}
        }


    def _fetch_product_history_pages(self, path):
        """Fetch up to 5 cursor pages so older fills/orders are not silently missed.

        Delta removed the old `total` metadata field; `meta.after` is the
        cursor used for the next page. This is read-only and never submits or
        cancels an order.
        """
        if not PRODUCT_VERIFIED:
            return {"success": False, "error": {"code": "product_unverified", "message": PRODUCT_ERROR}}

        rows = []
        cursor = None
        seen_cursors = set()
        last_response = None
        for _page in range(5):
            params = {"product_ids": str(PRODUCT_ID), "page_size": 50}
            if cursor:
                params["after"] = cursor
            response = self.request("GET", path, params=params, private=True)
            last_response = response
            if not isinstance(response, dict) or response.get("success") is not True:
                if rows:
                    break
                return response if isinstance(response, dict) else {"success": False, "error": "Invalid history response"}

            result = response.get("result", [])
            if isinstance(result, list):
                rows.extend(item for item in result if isinstance(item, dict))
            elif isinstance(result, dict):
                nested = result.get("orders", result.get("fills", []))
                if isinstance(nested, list):
                    rows.extend(item for item in nested if isinstance(item, dict))

            meta = response.get("meta", {})
            next_cursor = meta.get("after") if isinstance(meta, dict) else None
            if not next_cursor or str(next_cursor) in seen_cursors:
                break
            seen_cursors.add(str(next_cursor))
            cursor = str(next_cursor)

        return {"success": True, "result": rows, "meta": {"pages_limit": 5, "rows_loaded": len(rows)}}


    def closed_orders(self):
        """Fetch recent closed/cancelled order history with cursor pagination."""
        return self._fetch_product_history_pages("/v2/orders/history")


    def fills(self):
        """Fetch real execution records with cursor pagination."""
        return self._fetch_product_history_pages("/v2/fills")


    def get_order_by_client_id(self, client_order_id):
        """Direct per-order lookup; does NOT depend on bulk list/pagination.

        Delta's GET /v2/orders/client_order_id/{client_oid} returns a single
        order's latest state (open/closed/cancelled) regardless of whether it
        appeared yet in bulk open/closed-order pages. Used only as a fallback
        verification step when an instantly-filled marketable LIMIT order
        would otherwise appear "missing" from both feeds.
        """
        if not client_order_id:
            return {"success": False, "error": "client_order_id is required"}
        return self.request(
            "GET",
            f"/v2/orders/client_order_id/{client_order_id}",
            private=True
        )


    def position(self):

        if not PRODUCT_VERIFIED:
            return {"success": False, "error": {"code": "product_unverified", "message": PRODUCT_ERROR}}


        return self.request(
            "GET",
            "/v2/positions",
            params={
                "product_id": PRODUCT_ID
            },
            private=True
        )


    # --------------------------------------------------------
    # real account BALANCE / MARGIN / LEVERAGE
    # production account snapshot methods
    # --------------------------------------------------------

    def wallet_balances(self):

        return self.request(
            "GET",
            "/v2/wallet/balances",
            private=True
        )


    def order_leverage(self):

        if not PRODUCT_VERIFIED:
            return {"success": False, "error": {"code": "product_unverified", "message": PRODUCT_ERROR}}


        return self.request(
            "GET",
            f"/v2/products/{PRODUCT_ID}/orders/leverage",
            private=True
        )


    def margined_positions(self):

        if not PRODUCT_VERIFIED:
            return {"success": False, "error": {"code": "product_unverified", "message": PRODUCT_ERROR}}


        return self.request(
            "GET",
            "/v2/positions/margined",
            params={
                "product_id": PRODUCT_ID
            },
            private=True
        )


    # --------------------------------------------------------
    # PLACE LIMIT ORDER
    # --------------------------------------------------------

    def place_market_order(self, side, size, client_order_id=None):
        if not PRODUCT_VERIFIED:
            return {"success": False, "error": {"code": "product_unverified", "message": PRODUCT_ERROR}}

        body = {
            "product_id": PRODUCT_ID,
            "product_symbol": SYMBOL,
            "size": int(abs(size)),
            "side": side,
            "order_type": "market_order",
            "reduce_only": False,
        }

        if client_order_id:
            body["client_order_id"] = str(client_order_id)[:32]

        return self.request(
            "POST",
            "/v2/orders",
            body=body,
            private=True
        )


    def place_limit_order(
        self,
        side,
        size,
        limit_price,
        take_profit_price=None,
        client_order_id=None,
        reduce_only=False
    ):
        if not PRODUCT_VERIFIED:
            return {"success": False, "error": {"code": "product_unverified", "message": PRODUCT_ERROR}}

        body = {

            "product_id": PRODUCT_ID,

            "product_symbol": SYMBOL,

            "limit_price": str(
                limit_price
            ),

            "size": int(size),

            "side": side,

            "order_type": "limit_order",

            "time_in_force": "gtc",

            "post_only": False,

            # Delta REST v2 defines reduce_only as a JSON boolean. Sending the
            # string "true" can be rejected or ignored by strict validators,
            # which leaves the target absent on the exchange.
            "reduce_only": bool(reduce_only)
        }

        # Delta supports a bracket take-profit attached directly to a
        # new LIMIT order. This keeps TP visible with the pending entry
        # instead of waiting for a separate TP order after the fill.
        if False and take_profit_price is not None:
            body["bracket_take_profit_price"] = str(
                take_profit_price
            )
            body["bracket_take_profit_limit_price"] = str(
                take_profit_price
            )
            body["bracket_stop_trigger_method"] = (
                "last_traded_price"
            )

        if client_order_id:
            body["client_order_id"] = str(
                client_order_id
            )

        return self.request(
            "POST",
            "/v2/orders",
            body=body,
            private=True
        )


    # --------------------------------------------------------
    # MARKET REDUCE-ONLY ORDER — CLOSE OPPOSITE POSITION
    # --------------------------------------------------------

    def place_market_reduce_only(self, side, size, client_order_id=None):
        if not PRODUCT_VERIFIED:
            return {"success": False, "error": {"code": "product_unverified", "message": PRODUCT_ERROR}}

        body = {
            "product_id": PRODUCT_ID,
            "product_symbol": SYMBOL,
            "size": int(abs(size)),
            "side": side,
            "order_type": "market_order",
            "reduce_only": True,
        }

        if client_order_id:
            body["client_order_id"] = str(client_order_id)[:32]

        return self.request(
            "POST",
            "/v2/orders",
            body=body,
            private=True
        )


    # --------------------------------------------------------
    # CANCEL ORDER
    # --------------------------------------------------------

    def cancel_order(self, order_id):
        # Fail closed: never send a cancellation request with an unknown
        # or unverified non-production product ID.
        if not PRODUCT_VERIFIED or PRODUCT_ID <= 0:
            return {"success": False, "error": {"code": "product_unverified", "message": PRODUCT_ERROR}}

        # Delta Exchange India REST v2 cancellation uses DELETE /v2/orders
        # with the order id/product id in the request body.  Keep this as
        # the canonical single-order cancellation path so manual orders
        # created outside this bot can also be cancelled reliably.
        return self.request(
            "DELETE",
            "/v2/orders",
            body={
                "id": int(order_id),
                "product_id": PRODUCT_ID,
            },
            private=True
        )


    def cancel_all_open_orders_for_product(self):
        # Fail closed: do not cancel against an unknown/invalid product ID.
        if not PRODUCT_VERIFIED or PRODUCT_ID <= 0:
            return {"success": False, "error": {"code": "product_unverified", "message": PRODUCT_ERROR}}

        # Delta Exchange India REST v2 supports account-local cancellation
        # for one product.  All three filters are enabled deliberately so
        # reversal cleanup includes limit, stop/trigger and reduce-only
        # active orders belonging to THIS API account/product.
        return self.request(
            "DELETE",
            "/v2/orders/all",
            body={
                "product_id": PRODUCT_ID,
                "cancel_limit_orders": True,
                "cancel_stop_orders": True,
                "cancel_reduce_only_orders": True,
            },
            private=True
        )


# ============================================================
# API CREDENTIALS (OWNER ONLY FROM GITHUB SECRETS)
# ============================================================
# यह कोड GitHub Secrets से कीज़ खुद ले लेता है
OWNER_API_KEY, OWNER_API_SECRET = _load_owner_credentials()

OWNER_KEY = OWNER_API_KEY
OWNER_SECRET = OWNER_API_SECRET




API_KEY = OWNER_KEY
API_SECRET = OWNER_SECRET


def _resolve_exchange_product(symbol=SYMBOL):
    """Resolve the symbol from the selected exchange catalog; never reuse IDs across modes."""
    try:
        response = requests.get(
            f"{BASE_URL}/v2/products",
            params={"symbol": symbol},
            headers={"Accept": "application/json"},
            timeout=8,
        )
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict) or not payload.get("success"):
            return -1, False, {}, f"Exchange product lookup failed: {payload}"

        result = payload.get("result", [])
        if isinstance(result, dict):
            products = [result]
        elif isinstance(result, list):
            products = result
        else:
            products = []

        product = next(
            (item for item in products
             if isinstance(item, dict)
             and str(item.get("symbol", "")).upper() == str(symbol).upper()),
            None,
        )
        if not product:
            return -1, False, {}, f"Symbol {symbol} was not found in the exchange product catalog."

        product_id = product.get("id")
        if product_id is None:
            return -1, False, product, "Exchange product response did not contain an ID."

        # Do not permit REAL orders unless the exchange confirms the exact
        # contract unit the user selected: 1 lot = 0.001 XAUT.
        try:
            contract_value = float(product.get("contract_value"))
            tick_size = float(product.get("tick_size"))
        except (TypeError, ValueError):
            return int(product_id), False, product, "XAUTUSD metadata is missing contract_value or tick_size."
        contract_unit = str(product.get("contract_unit_currency", "")).upper().strip()
        if abs(contract_value - 0.001) > 1e-10 or contract_unit != "XAUT":
            return int(product_id), False, product, (
                f"XAUTUSD contract metadata mismatch: exchange reports "
                f"{contract_value} {contract_unit} per contract; configured one lot is 0.001 XAUT."
            )
        if tick_size <= 0:
            return int(product_id), False, product, "XAUTUSD exchange tick_size is invalid."

        state = str(product.get("state", "")).lower()
        trading_status = str(product.get("trading_status", "")).lower()
        # Delta product payloads commonly use state=live. If trading_status
        # is present, reject explicit non-operational statuses as well.
        if state != "live":
            return int(product_id), False, product, f"Exchange contract state is '{state or 'unknown'}', not 'live'."
        if trading_status and trading_status not in {"operational", "live", "trading"}:
            return int(product_id), False, product, f"Exchange trading status is '{trading_status}', not operational."

        return int(product_id), True, product, ""
    except Exception as exc:
        return -1, False, {}, f"Exchange product lookup error: {exc}"


PRODUCT_ID, PRODUCT_VERIFIED, PRODUCT_DETAILS, PRODUCT_ERROR = _resolve_exchange_product(SYMBOL)

api = DeltaAPI()



# ============================================================
if True:
    # BASIC STATUS (real / non-production ONLY)
    # ============================================================

    st.info(
        "🔴 REAL LIVE MODE — orders are routed to Delta Exchange India production."
    )
    if PRODUCT_VERIFIED:
        st.success(
            f"✅ REAL product verified: {SYMBOL} • Product ID {PRODUCT_ID} • State: {PRODUCT_DETAILS.get('state', 'live')}"
        )
    else:
        st.error(
            f"🛑 {TRADING_MODE} product NOT verified: {PRODUCT_ERROR} New orders are blocked until the contract is verified."
        )

        # ============================================================
    # OWNER API CONTROL
    # PLACE THIS DIRECTLY BELOW PART 1
    # ============================================================

    st.divider()

    # ============================================================
    # OWNER API
    # ============================================================

    st.header("👑 OWNER API")

    # ============================================================
# STREAMLIT CLOUD PUBLIC IP STATUS
# ============================================================

    # OWNER ACCOUNT STATUS — live private API, wallet balances, host IP
    with st.expander("👑 OWNER ACCOUNT STATUS — विवरण देखने के लिए टैप करें", expanded=False):
        st.subheader("👑 OWNER ACCOUNT STATUS")

        STREAMLIT_PUBLIC_IP = None
        try:
            _ip_response = requests.get("https://api.ipify.org", timeout=5)
            _ip_response.raise_for_status()
            _candidate_ip = _ip_response.text.strip()
            # Validate that the response is an IP address rather than arbitrary text.
            import ipaddress as _ipaddress
            STREAMLIT_PUBLIC_IP = str(_ipaddress.ip_address(_candidate_ip))
        except Exception:
            STREAMLIT_PUBLIC_IP = None

        _owner_api_status = "UNKNOWN"
        _owner_api_error = ""
        _owner_wallet_result = None
        _owner_balance_rows = []
        _owner_last_success = st.session_state.get("owner_last_successful_api_check", "-")
        _owner_whitelist_status = "UNKNOWN"

        OWNER_API_KEY, OWNER_API_SECRET = _load_owner_credentials()
        if not OWNER_API_KEY or not OWNER_API_SECRET:
            _owner_api_status = "DISCONNECTED"
            _owner_api_error = "Owner API credentials missing in the Streamlit hosting environment."
        else:
            try:
                owner_client = DeltaAPI(OWNER_API_KEY, OWNER_API_SECRET)
                _owner_wallet_result = owner_client.wallet_balances()
                if isinstance(_owner_wallet_result, dict) and _owner_wallet_result.get("success") is True:
                    _owner_api_status = "CONNECTED"
                    _owner_whitelist_status = "ACCEPTED / VERIFIED (authenticated private request succeeded)"
                    _owner_last_success = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")
                    st.session_state["owner_last_successful_api_check"] = _owner_last_success
                    st.session_state["owner_api_connected"] = True
                    _wallet_payload = _owner_wallet_result.get("result")
                    if isinstance(_wallet_payload, dict):
                        # Some API response variants wrap balances in a "balances" list.
                        _wallet_payload = _wallet_payload.get("balances", [_wallet_payload])
                    if isinstance(_wallet_payload, list):
                        _owner_balance_rows = [row for row in _wallet_payload if isinstance(row, dict)]
                else:
                    st.session_state["owner_api_connected"] = False
                    _err = _owner_wallet_result.get("error", {}) if isinstance(_owner_wallet_result, dict) else {}
                    if isinstance(_err, dict):
                        _err_code = str(_err.get("code", ""))
                        _err_msg = str(_err.get("message", ""))
                    else:
                        _err_code, _err_msg = "", str(_err)
                    _owner_api_error = (f"{_err_code}: {_err_msg}".strip(": ")) or "Delta did not confirm authenticated private API access."
                    _owner_error_lower = _owner_api_error.lower()
                    if any(term in _owner_error_lower for term in ("ip whitelist", "ip_whitelist", "ip restriction", "whitelist", "ip not allowed", "not allowed from this ip")):
                        _owner_whitelist_status = "IP RESTRICTION DETECTED"
                    else:
                        _owner_whitelist_status = "UNKNOWN"
            except Exception as _owner_exc:
                st.session_state["owner_api_connected"] = False
                _owner_api_error = f"Connection check failed ({type(_owner_exc).__name__}); sensitive details hidden."
                _owner_whitelist_status = "UNKNOWN"

        # Render the actual settlement wallet row: prefer USDT if present; otherwise
        # show Delta's actual USD wallet as USD (never mislabel USD as USDT).
        _balance_values_shown = False
        def _wallet_currency(_row):
            return str(
                _row.get("asset_symbol") or _row.get("currency")
                or _row.get("asset") or _row.get("symbol") or ""
            ).upper().strip()

        _balance_currency = "USDT"
        _balance_row = next((row for row in _owner_balance_rows if _wallet_currency(row) == "USDT"), None)
        if _balance_row is None:
            _balance_row = next((row for row in _owner_balance_rows if _wallet_currency(row) == "USD"), None)
            _balance_currency = "USD"

        if _balance_row is not None:
            _total = next((_balance_row.get(k) for k in ("balance", "total_balance", "total", "wallet_balance") if _balance_row.get(k) is not None), None)
            _available = next((_balance_row.get(k) for k in ("available_balance", "available", "available_to_withdraw", "available_balance_for_trade") if _balance_row.get(k) is not None), None)
            _reserved = next((_balance_row.get(k) for k in ("reserved_balance", "reserved", "locked_balance", "order_margin") if _balance_row.get(k) is not None), None)
            if any(v is not None for v in (_total, _available, _reserved)):
                _balance_values_shown = True
                st.caption(f"एक्सचेंज वॉलेट का वास्तविक बैलेंस — {_balance_currency}")
                _bc = st.columns(3)
                for _col, _label, _value in (
                    (_bc[0], f"कुल बैलेंस ({_balance_currency})", _total),
                    (_bc[1], f"उपलब्ध बैलेंस ({_balance_currency})", _available),
                    (_bc[2], f"आरक्षित बैलेंस ({_balance_currency})", _reserved),
                ):
                    with _col:
                        if _value is None:
                            st.metric(_label, "API में उपलब्ध नहीं")
                        else:
                            _numeric_value = number(_value)
                            st.metric(_label, f"{_numeric_value:,.8f} {_balance_currency}" if _numeric_value is not None else "API मान अमान्य")
        # Leverage is shown only when returned by the authenticated exchange API.
        _owner_leverage_text = "API से सत्यापित मान उपलब्ध नहीं"
        try:
            _lev_client = DeltaAPI(OWNER_API_KEY, OWNER_API_SECRET)
            _lev_response = _lev_client.order_leverage() if PRODUCT_VERIFIED else {"success": False}
            if isinstance(_lev_response, dict) and _lev_response.get("success") is True:
                _lev_payload = _lev_response.get("result", _lev_response)
                _lev_value = None
                def _find_leverage_value(_obj):
                    if isinstance(_obj, dict):
                        for _key in ("leverage", "order_leverage", "leverage_value"):
                            if _obj.get(_key) not in (None, ""):
                                return _obj.get(_key)
                        for _nested in _obj.values():
                            _found = _find_leverage_value(_nested)
                            if _found is not None:
                                return _found
                    elif isinstance(_obj, list):
                        for _nested in _obj:
                            _found = _find_leverage_value(_nested)
                            if _found is not None:
                                return _found
                    return None
                _lev_value = _find_leverage_value(_lev_payload)
                if _lev_value is not None:
                    _lev_number = float(_lev_value)
                    if math.isfinite(_lev_number) and _lev_number > 0:
                        _owner_leverage_text = f"{_lev_number:g}×"
        except Exception:
            pass
        st.metric("एक्सचेंज Leverage", _owner_leverage_text)


        if _owner_api_status == "CONNECTED":
            st.success("🟢 DELTA API CONNECTION: CONNECTED — authenticated private wallet request succeeded.")
        else:
            st.error("🔴 DELTA API CONNECTION: DISCONNECTED" if _owner_api_status == "DISCONNECTED" else "🟡 DELTA API CONNECTION: UNKNOWN")
        if not _balance_values_shown:
            st.info("USDT बैलेंस API में नहीं मिला। किसी अन्य मुद्रा (USD/INR/BTC/XAUT आदि) को USDT मानकर नहीं दिखाया जाएगा।")
        if STREAMLIT_PUBLIC_IP:
            st.write(f"🌐 **SERVER PUBLIC IP:** `{STREAMLIT_PUBLIC_IP}`")
        else:
            st.warning("🌐 **SERVER PUBLIC IP: IP UNAVAILABLE**")

        if _owner_whitelist_status == "ACCEPTED / VERIFIED (authenticated private request succeeded)":
            st.success("🟢 IP WHITELIST STATUS: Accepted / verified by successful authenticated private request.")
        elif _owner_whitelist_status == "IP RESTRICTION DETECTED":
            st.error("🔴 IP WHITELIST STATUS: IP restriction detected in the Delta API error.")
        else:
            st.warning("🟡 IP WHITELIST STATUS: Unknown — Delta's response did not confirm an IP restriction or whitelist acceptance.")

        st.write(f"**Last Successful API Check:** {_owner_last_success}")
        # Sanitize before any error text is rendered.
        _safe_display_error = str(_owner_api_error or "None on the latest check")
        for _secret_value in (OWNER_API_KEY, OWNER_API_SECRET):
            if _secret_value:
                _safe_display_error = _safe_display_error.replace(_secret_value, "[REDACTED]")
        st.write(f"**Last API Error:** {_safe_display_error}")

        # Never persist API credentials in Streamlit session_state.
        st.session_state.pop("owner_api_key", None)
        st.session_state.pop("owner_api_secret", None)


        # ============================================================
        # FIVE MEMBER API CONNECTION STATUS — MONITORING ONLY
        # Configure real_MEMBER1_API_KEY / real_MEMBER1_API_SECRET ... MEMBER5
        # or REAL_MEMBER1_API_KEY / REAL_MEMBER1_API_SECRET ... MEMBER5
        # This block does NOT place, cancel, or route any trading orders.
        # ============================================================
    st.divider()
    with st.expander("👥 MEMBER DETAILS — सभी Member की जानकारी देखने के लिए टैप करें", expanded=False):
        st.subheader("👥 MEMBER DETAILS — टैप करके खोलें")
        st.caption(
            "हर Member का API connection अलग-अलग verify होता है। "
            "यह केवल status monitor है; Member accounts पर orders नहीं भेजता।"
        )

        def _load_member_credentials(member_no):
            prefix = f"REAL_MEMBER{member_no}"
            key = _read_secret(f"{prefix}_API_KEY")
            secret = _read_secret(f"{prefix}_API_SECRET")
            # Optional compatibility names for deployments that use MEMBER1_API_KEY.
            if not key:
                key = _read_secret(f"MEMBER{member_no}_API_KEY")
            if not secret:
                secret = _read_secret(f"MEMBER{member_no}_API_SECRET")
            return key, secret

        _member_status_columns = st.columns(2)
        for _member_no in range(1, 6):
            _member_key, _member_secret = _load_member_credentials(_member_no)
            _member_status = "DISCONNECTED"
            _member_reason = ""
            if not _member_key or not _member_secret:
                _member_reason = (
                    f"API key/secret missing: "
                    f"REAL_MEMBER{_member_no}_API_KEY / "
                    f"REAL_MEMBER{_member_no}_API_SECRET"
                )
            else:
                try:
                    # This read-only client keeps its own Member credentials isolated.
                    _member_client = DeltaAPI(_member_key, _member_secret)
                    _member_response = _member_client.wallet_balances()
                    if isinstance(_member_response, dict) and _member_response.get("success") is True:
                        _member_status = "CONNECTED"
                        _member_reason = "API authentication successful"
                    else:
                        _member_error = str(
                            _member_response.get("error", _member_response)
                            if isinstance(_member_response, dict)
                            else _member_response
                        )
                        _member_lower_error = _member_error.lower()
                        if "ip" in _member_lower_error or "whitelist" in _member_lower_error:
                            _member_reason = "IP whitelist/network restriction suspected; check the host public IP in Delta API settings."
                        elif any(x in _member_lower_error for x in ("api key", "signature", "unauthorized", "authentication", "permission", "forbidden")):
                            _member_reason = "API authentication/permission failed; verify the key pair and permissions."
                        else:
                            _member_reason = "Delta did not confirm authenticated access; check host network and API settings."
                except Exception as _member_exc:
                    _member_reason = "Connection check failed; sensitive error details hidden."

            with _member_status_columns[(_member_no - 1) % 2]:
                if _member_status == "CONNECTED":
                    st.success(f"Member {_member_no}: CONNECTED 🟢")
                else:
                    st.error(f"Member {_member_no}: DISCONNECTED 🔴")
                st.caption(_member_reason)

        # Member status clients do not alter Owner credentials; no restoration needed.


    # ============================================================
    # CONNECTION DISCONNECT / RECONNECT TIME TRACKER
    # ============================================================
    # यह केवल connection status का monitoring block है।
    # Existing trading/order logic को नहीं बदलता।

    _now_connection_ist = datetime.now(timezone.utc).astimezone(IST)
    _now_connection_text = _now_connection_ist.strftime("%Y-%m-%d %H:%M:%S IST")

    if "connection_was_connected" not in st.session_state:
        st.session_state["connection_was_connected"] = None

    if "disconnect_started_at" not in st.session_state:
        st.session_state["disconnect_started_at"] = ""

    if "last_reconnected_at" not in st.session_state:
        st.session_state["last_reconnected_at"] = ""

    if "last_connection_check_at" not in st.session_state:
        st.session_state["last_connection_check_at"] = ""

    _current_connection_ok = bool(
        st.session_state.get("owner_api_connected", False)
    )

    if _current_connection_ok:
        # अगर पहले disconnect था और अब connection वापस आया है
        if (
            st.session_state["connection_was_connected"] is False
            and st.session_state["disconnect_started_at"]
        ):
            st.session_state["last_reconnected_at"] = _now_connection_text

        st.session_state["connection_was_connected"] = True
        st.session_state["last_connection_check_at"] = _now_connection_text

    else:
        # पहली बार disconnect detect होने का exact समय
        if st.session_state["connection_was_connected"] is not False:
            st.session_state["disconnect_started_at"] = _now_connection_text

        st.session_state["connection_was_connected"] = False
        st.session_state["last_connection_check_at"] = _now_connection_text

    with st.expander("📡 CONNECTION DISCONNECT MONITOR — विवरण देखने के लिए टैप करें", expanded=False):
        st.divider()
        st.subheader("📡 CONNECTION DISCONNECT MONITOR")

        if _current_connection_ok:
            st.success("🟢 CONNECTION: CONNECTED")

            st.write(
                "Last Successful Connection: "
                f"**{st.session_state['last_connection_check_at']}**"
            )

            if st.session_state["last_reconnected_at"]:
                st.info(
                    "🟢 RECONNECTED AT: "
                    f"**{st.session_state['last_reconnected_at']}**"
                )

                if st.session_state["disconnect_started_at"]:
                    st.write(
                        "Previous Disconnect Started At: "
                        f"**{st.session_state['disconnect_started_at']}**"
                    )
            else:
                st.write(
                    "Disconnect History: **No disconnect detected in this session**"
                )

        else:
            st.error("🔴 CONNECTION: DISCONNECTED")

            st.write(
                "Disconnected At: "
                f"**{st.session_state['disconnect_started_at']}**"
            )

            st.write(
                "Last Connection Check: "
                f"**{st.session_state['last_connection_check_at']}**"
            )


    # ============================================================
# MEMBER API / MEMBER SUMMARY REMOVED
# OWNER API ONLY
# ============================================================

# ============================================================
# END — OWNER API BLOCK
# ============================================================
# CANDLE DATA + SUPERTREND ENGINE
# ============================================================

def get_result(data):

    if not data:
        return None

    if not data.get("success"):
        return None

    return data.get("result")


def make_dataframe(data):

    result = get_result(data)

    if not isinstance(result, list):
        return pd.DataFrame()

    rows = []

    for candle in result:
        try:
            rows.append({
                "time": int(candle["time"]),
                "open": float(candle["open"]),
                "high": float(candle["high"]),
                "low": float(candle["low"]),
                "close": float(candle["close"]),
                "volume": float(candle.get("volume", 0))
            })
        except Exception:
            continue

    if not rows:
        return pd.DataFrame()

    df = pd.DataFrame(rows)

    df = (
        df
        .drop_duplicates("time")
        .sort_values("time")
        .reset_index(drop=True)
    )

    return df


# ============================================================
# GET CANDLES
# ============================================================

candle_response = api.candles()

df = make_dataframe(candle_response)

if df.empty:
    st.error("Delta se candle data nahi mila.")
    st.stop()


# ============================================================
# ONLY FULLY CLOSED 1-MINUTE CANDLES MAY GENERATE SUPERTREND SIGNALS
# ============================================================
# Delta candle "time" is the candle OPEN timestamp (Unix seconds/ms).
# A candle is eligible only after its full 1-minute interval has elapsed.
# At 08:30, the 07:30 candle is therefore confirmed and the new 08:30
# candle is excluded until 09:30. This prevents intrabar signal changes.
_now_epoch = int(time.time())
if not df.empty:
    _candle_starts = pd.to_numeric(df["time"], errors="coerce")
    _candle_starts = _candle_starts.where(
        _candle_starts <= 10_000_000_000,
        _candle_starts / 1000.0
    )
    _closed_mask = (_candle_starts + int(CANDLE_SECONDS)) <= _now_epoch
    df = df.loc[_closed_mask].copy()

df = df.reset_index(drop=True)

if len(df) < ATR_PERIOD + 5:
    st.error("SuperTrend ke liye enough candles nahi hain.")
    st.stop()


# ============================================================
# ============================================================
# STANDARD TRADINGVIEW SUPERTREND REMOTE-CONTROL ENGINE
# ============================================================
# Reference chart: regular Delta XAUTUSD candles for the selected timeframe,
# SuperTrend uses the selected ATR period/multiplier, Source = HL2.
#
# This is NOT Heikin-Ashi.
# ATR = TradingView-style Wilder/RMA.
# Only completed 1-minute Delta candles reach this engine.
# ============================================================

prev_close = df["close"].shift(1)

tr1 = df["high"] - df["low"]
tr2 = (df["high"] - prev_close).abs()
tr3 = (df["low"] - prev_close).abs()
df["TR"] = pd.concat([tr1, tr2, tr3], axis=1).max(axis=1)

df["ATR"] = float("nan")

if len(df) >= ATR_PERIOD:
    df.loc[ATR_PERIOD - 1, "ATR"] = (
        df["TR"].iloc[:ATR_PERIOD].mean()
    )

    for i in range(ATR_PERIOD, len(df)):
        df.loc[i, "ATR"] = (
            df.loc[i - 1, "ATR"] * (ATR_PERIOD - 1)
            + df.loc[i, "TR"]
        ) / ATR_PERIOD

df["HL2"] = (df["high"] + df["low"]) / 2.0

df["BASIC_UPPER"] = float("nan")
df["BASIC_LOWER"] = float("nan")
df["FINAL_UPPER"] = float("nan")
df["FINAL_LOWER"] = float("nan")
df["SUPERTREND"] = float("nan")
df["ST_DIRECTION"] = 0
df["SIGNAL"] = ""

prev_final_upper = None
prev_final_lower = None
prev_supertrend = None
prev_direction = 1

for i in range(len(df)):
    atr = df.loc[i, "ATR"]

    if pd.isna(atr):
        continue

    hl2 = float(df.loc[i, "HL2"])
    close = float(df.loc[i, "close"])

    basic_upper = hl2 + MULTIPLIER * float(atr)
    basic_lower = hl2 - MULTIPLIER * float(atr)

    df.loc[i, "BASIC_UPPER"] = basic_upper
    df.loc[i, "BASIC_LOWER"] = basic_lower

    if i == ATR_PERIOD - 1 or prev_final_upper is None:
        final_upper = basic_upper
        final_lower = basic_lower
    else:
        previous_close = float(df.loc[i - 1, "close"])

        if (
            basic_upper < prev_final_upper
            or previous_close > prev_final_upper
        ):
            final_upper = basic_upper
        else:
            final_upper = prev_final_upper

        if (
            basic_lower > prev_final_lower
            or previous_close < prev_final_lower
        ):
            final_lower = basic_lower
        else:
            final_lower = prev_final_lower

    df.loc[i, "FINAL_UPPER"] = final_upper
    df.loc[i, "FINAL_LOWER"] = final_lower

    if i == ATR_PERIOD - 1 or prev_supertrend is None:
        direction = 1
        supertrend = final_upper
    else:
        if prev_supertrend == prev_final_upper:
            if close <= final_upper:
                direction = 1
                supertrend = final_upper
            else:
                direction = -1
                supertrend = final_lower
        else:
            if close >= final_lower:
                direction = -1
                supertrend = final_lower
            else:
                direction = 1
                supertrend = final_upper

    df.loc[i, "ST_DIRECTION"] = direction
    df.loc[i, "SUPERTREND"] = supertrend

    if i > 0 and prev_direction != direction:
        if direction == -1:
            df.loc[i, "SIGNAL"] = "BUY"
        elif direction == 1:
            df.loc[i, "SIGNAL"] = "SELL"

    prev_final_upper = final_upper
    prev_final_lower = final_lower
    prev_supertrend = supertrend
    prev_direction = direction

# Compatibility with the existing dashboard.
df["M_TREND"] = df["ST_DIRECTION"]


# ============================================================
# SIGNAL HISTORY
# ============================================================


# ============================================================

signal_rows = df[
    df["SIGNAL"].isin(
        ["BUY", "SELL"]
    )
].copy()

# Signal rows are generated only from the fully closed 1-minute candles above.
# The latest flip's candle CLOSE is the immutable Signal/Entry Reference Price.
# The following 1-minute candle may OPEN at a different price; that OPEN is never
# substituted for the confirmed signal candle CLOSE.
signal_rows = df[df["SIGNAL"].isin(["BUY", "SELL"])].copy()

# ============================================================
# CURRENT CANDLE
# ============================================================

last_candle = df.iloc[-1]

current_trend = int(
    last_candle["M_TREND"]
)

current_close = float(
    last_candle["close"]
)

current_supertrend = float(
    last_candle["SUPERTREND"]
)

current_signal = str(
    last_candle["SIGNAL"]
)

# Discord signal alert: only for a newly observed confirmed SuperTrend flip.
if current_signal in ("BUY", "SELL"):
    _discord_signal_time = indian_time(last_candle["time"])
    _discord_signal_key = f"{SYMBOL}_{current_signal}_{_discord_signal_time}"
    # First dashboard run: baseline the already-existing signal silently. This
    # prevents delayed alerts for old confirmed signals after a restart.
    if "_discord_seen_st_signals" not in st.session_state:
        st.session_state["_discord_seen_st_signals"] = {_discord_signal_key}
        st.session_state["_discord_last_st_direction"] = current_signal
    _discord_seen_signals = st.session_state.setdefault("_discord_seen_st_signals", set())
    _discord_last_direction = str(st.session_state.get("_discord_last_st_direction", current_signal)).upper()
    # Only a real BUY<->SELL direction flip qualifies. A new candle with the
    # same continuing direction must not produce another signal-change message.
    if current_signal != _discord_last_direction and _discord_signal_key not in _discord_seen_signals:
        _discord_old_signal = "UNKNOWN"
        try:
            _signal_history = signal_rows.copy()
            _signal_history["_signal_ts"] = pd.to_datetime(_signal_history["time"], errors="coerce")
            _current_ts = pd.to_datetime(last_candle["time"], errors="coerce")
            _prior_rows = _signal_history[_signal_history["_signal_ts"] < _current_ts]
            for _, _prior_row in _prior_rows.iloc[::-1].iterrows():
                _candidate_signal = str(_prior_row.get("SIGNAL", "")).upper()
                if _candidate_signal in ("BUY", "SELL") and _candidate_signal != current_signal:
                    _discord_old_signal = _candidate_signal
                    break
        except Exception:
            pass
        _discord_actual_action = (
            f"Confirmed SuperTrend {current_signal} signal detected. Bot position status: OPEN; "
            "order placement/fill is announced separately only from Delta Exchange order records."
        )
        _discord_supertrend_signal(
            SYMBOL, current_signal, "OPEN", float(last_candle["close"]),
            OWNER_DEFAULT_QTY, _discord_signal_time,
            old_signal=_discord_old_signal, actual_action=_discord_actual_action,
        )
        _discord_seen_signals.add(_discord_signal_key)
        st.session_state["_discord_last_st_direction"] = current_signal


# ============================================================
# LIVE MARKET PRICE — ADDITIVE ONLY
# ------------------------------------------------------------
# Strategy/SuperTrend calculations continue to use completed 1-minute candles.
# This separate value is the live Delta ticker price used only for the
# live-price display/line on the existing chart. The normal 5-second
# Streamlit refresh keeps this price updating while the dashboard is open.
# ============================================================

live_price = current_close
try:
    _live_ticker_response = api.ticker()
    _live_ticker_result = (
        _live_ticker_response.get("result")
        if isinstance(_live_ticker_response, dict)
        else None
    )

    if isinstance(_live_ticker_result, dict):
        for _live_key in (
            "close",
            "last_price",
            "mark_price",
            "spot_price",
            "price"
        ):
            _live_value = _live_ticker_result.get(_live_key)
            if _live_value is not None and str(_live_value).strip() != "":
                live_price = float(_live_value)
                break
except Exception:
    live_price = current_close

if not isinstance(live_price, (int, float)) or live_price <= 0:
    live_price = current_close


# ============================================================
# CURRENT DIRECTION
# ============================================================

if current_trend == -1:

    current_direction = "BUY / BULLISH 🟢"

else:

    current_direction = "SELL / BEARISH 🔴"


# ============================================================
# CURRENT ENTRY
# ============================================================

if len(signal_rows) >= 1:

    current_entry = signal_rows.iloc[-1]

    signal_direction = str(
        current_entry["SIGNAL"]
    )

    # Entry reference = CLOSE of the confirmed signal candle (not next candle OPEN).
    signal_entry_price = float(
        current_entry["close"]
    )

    signal_supertrend = float(
        current_entry["SUPERTREND"]
    )

    signal_time = indian_time(
        current_entry["time"]
    )

else:

    signal_direction = ""

    signal_entry_price = current_close

    signal_supertrend = current_supertrend

    signal_time = indian_time(
        last_candle["time"]
    )


# ============================================================
# PREVIOUS ENTRY
# ============================================================

if len(signal_rows) >= 2:

    previous_entry = signal_rows.iloc[-2]

    previous_entry_signal = str(
        previous_entry["SIGNAL"]
    )

    previous_entry_price = float(
        previous_entry["close"]
    )

    previous_entry_st = float(
        previous_entry["SUPERTREND"]
    )

    previous_entry_time = indian_time(
        previous_entry["time"]
    )

else:

    previous_entry_signal = ""

    previous_entry_price = None

    previous_entry_st = None

    previous_entry_time = "-"


# ============================================================
# PSPBES — VISIBLE SIGNAL-PAIR MONITOR (ALWAYS VISIBLE)
# This panel is informational; the actual order permission is enforced
# inside the owner signal-only engine below.
# ============================================================
_pspbes_ui_pending = st.session_state.get("pspbes_pending_pair")
_pspbes_ui_pair_ok = (
    signal_direction in {"BUY", "SELL"}
    and previous_entry_signal in {"BUY", "SELL"}
    and previous_entry_signal != signal_direction
    and previous_entry_price is not None
    and float(previous_entry_price) > 0
)
with st.container():
    st.subheader("ℹ️ PREVIOUS SIGNAL CROSSING — DISABLED")
    if isinstance(_pspbes_ui_pending, dict):
        _ui_cross = float(_pspbes_ui_pending.get("crossing_price", 0) or 0)
        _ui_dir = str(_pspbes_ui_pending.get("direction", signal_direction)).upper()
        _ui_signal_close = float(signal_entry_price)
        _ui_hit = (
            (_ui_dir == "BUY" and _ui_signal_close >= _ui_cross)
            or (_ui_dir == "SELL" and _ui_signal_close <= _ui_cross)
            or (_ui_dir == "BUY" and float(live_price) >= _ui_cross)
            or (_ui_dir == "SELL" and float(live_price) <= _ui_cross)
        ) if _ui_cross > 0 else False
        _ui_status = "CROSSING ALREADY CONFIRMED — ENTRY PERMISSION RELEASED" if _ui_hit else "WAITING — ENTRY BLOCKED"
        _ui_previous = str(_pspbes_ui_pending.get("previous_signal", previous_entry_signal))
        _ui_previous_time = str(_pspbes_ui_pending.get("previous_signal_time", previous_entry_time))
        _ui_current = _ui_dir
    elif _pspbes_ui_pair_ok:
        _ui_cross = float(previous_entry_price)
        _ui_previous = previous_entry_signal
        _ui_previous_time = str(previous_entry_time)
        _ui_current = signal_direction
        _ui_signal_close = float(signal_entry_price)
        _ui_hit = (
            (_ui_current == "BUY" and _ui_signal_close >= _ui_cross)
            or (_ui_current == "SELL" and _ui_signal_close <= _ui_cross)
            or (_ui_current == "BUY" and float(live_price) >= _ui_cross)
            or (_ui_current == "SELL" and float(live_price) <= _ui_cross)
        )
        _ui_status = (
            "CROSSING ALREADY CONFIRMED — ENTRY PERMISSION RELEASED"
            if _ui_hit else "PAIR VISIBLE — WAITING FOR CROSSING"
        )
    else:
        _ui_cross = None
        _ui_previous = previous_entry_signal or "NOT AVAILABLE"
        _ui_previous_time = str(previous_entry_time)
        _ui_current = signal_direction or "NOT AVAILABLE"
        _ui_status = "WAITING FOR TWO OPPOSITE CONFIRMED SIGNALS"

    _p1, _p2, _p3, _p4 = st.columns(4)
    with _p1:
        st.metric("PREVIOUS SIGNAL", _ui_previous)
    with _p2:
        st.metric("CURRENT SIGNAL", _ui_current)
    with _p3:
        st.metric("CROSSING PRICE", show_price(_ui_cross) if _ui_cross else "—")
    with _p4:
        st.metric("LIVE PRICE", show_price(live_price))
    if _ui_status.startswith("WAITING —"):
        st.warning("⏳ " + _ui_status)
    elif _ui_status.startswith("CROSSING"):
        st.success("✅ " + _ui_status)
    elif _ui_status.startswith("PAIR VISIBLE"):
        st.info("ℹ️ " + _ui_status)
    else:
        st.info("ℹ️ " + _ui_status)
    st.caption(
        f"Previous signal time: {_ui_previous_time} | "
        f"Current signal close: {show_price(signal_entry_price)} | "
        f"Current SuperTrend/ATR anchor: {show_price(signal_supertrend)}. "
        "Current confirmed signal candle close यदि previous opposite signal close पार कर चुका है, "
        "तो entry permission तुरंत release होती है; live ticker केवल fallback check है। "
        "हर confirmed 1-minute BUY/SELL flip पर ही position बदलती है।"
    )


with st.expander(f"📈 SUPERTREND — {TIMEFRAME.upper()} · विवरण देखने के लिए टैप करें", expanded=False):
    st.header(f"📈 SUPERTREND — {TIMEFRAME.upper()}")

    c1, c2, c3 = st.columns(3)

    with c1:

        st.metric(
            "CURRENT DIRECTION",
            current_direction
        )

    with c2:

        st.metric(
            "CURRENT CLOSE",
            show_price(current_close)
        )

    with c3:

        st.metric(
            "SUPERTREND",
            show_price(current_supertrend)
        )


    # ============================================================
    # CURRENT ENTRY
    # ============================================================

    st.subheader("🎯 CURRENT ENTRY")

    if signal_direction == "BUY":

        st.success(
            f"🟢🚦🔉 BUY | "
            f"ENTRY: {show_price(signal_entry_price)} | "
            f"SUPERTREND: {show_price(signal_supertrend)}"
        )

    elif signal_direction == "SELL":

        st.error(
            f"🔴🚦🔉 SELL | "
            f"ENTRY: {show_price(signal_entry_price)} | "
            f"SUPERTREND: {show_price(signal_supertrend)}"
        )

    else:

        st.info(
            "No confirmed SuperTrend entry."
        )


    st.write(
        f"Signal Candle: **{signal_time}**"
    )


# ============================================================
# LIVE 1-MINUTE CANDLE COUNTDOWN
# ------------------------------------------------------------
# Existing Entry / Live Price / Points display is intentionally untouched.
# TSL uses the SAME confirmed SuperTrend line already used by the strategy.
# The countdown is display-only and follows the real browser clock.
# This panel is display-only and does not place or modify orders.
# ============================================================

_tsl_tracking_price = float(current_supertrend)
_tsl_tracking_direction = (
    "BUY / BULLISH" if current_trend == -1
    else "SELL / BEARISH"
)
_tsl_tracking_icon = "🟢" if current_trend == -1 else "🔴"
_tsl_tracking_color = "#22c55e" if current_trend == -1 else "#ff3b30"

components.html(
    f"""
<!doctype html>
<html>
<head>
<meta charset="utf-8">
<style>
body {{
    margin:0;
    padding:0;
    background:transparent;
    font-family:Arial,sans-serif;
}}
.track-wrap {{
    display:grid;
    grid-template-columns:minmax(0,1.15fr) minmax(0,1fr);
    gap:12px;
    margin:16px 0 8px 0;
}}
.track-card {{
    min-height:142px;
    box-sizing:border-box;
    border-radius:18px;
    padding:18px 16px;
    background:linear-gradient(135deg,#0b1220,#111827);
    border:2px solid #334155;
    box-shadow:0 0 18px rgba(0,0,0,.20);
    text-align:center;
}}
.tsl-card {{
    border-color:{_tsl_tracking_color};
}}
.label {{
    font-size:clamp(16px,3.5vw,21px);
    font-weight:950;
    letter-spacing:.7px;
    color:#cbd5e1;
    margin-bottom:7px;
}}
.tsl-price {{
    font-size:clamp(34px,8vw,54px);
    line-height:1.05;
    font-weight:1000;
    color:{_tsl_tracking_color};
    text-shadow:0 0 12px rgba(255,255,255,.08);
}}
.sub {{
    margin-top:7px;
    font-size:clamp(12px,2.8vw,15px);
    font-weight:800;
    color:#94a3b8;
}}
.count {{
    font-size:clamp(38px,9vw,58px);
    line-height:1.0;
    font-weight:1000;
    color:#facc15;
    letter-spacing:1px;
    margin-top:7px;
}}
.time {{
    font-size:clamp(12px,2.8vw,15px);
    color:#93c5fd;
    font-weight:800;
    margin-top:8px;
}}
@media (max-width: 620px) {{
    .track-wrap {{
        grid-template-columns:1fr;
    }}
    .track-card {{
        min-height:128px;
    }}
}}
</style>
</head>
<body>
<div class="track-wrap">

  <div class="track-card">
    <div class="label">⏱️ CURRENT {TIMEFRAME.upper()} CANDLE</div>
    <div class="count" id="countdown">00:59</div>
    <div class="time" id="candleTime">Calculating...</div>
  </div>

</div>

<script>
function pad2(n) {{
    return String(n).padStart(2, "0");
}}

function updateCandleCountdown() {{
    // 1-minute candles begin at every minute boundary in IST.
    const nowMs = Date.now();
    const IST_OFFSET_MS = (5 * 60 + 30) * 60000;
    const MINUTE_MS = 60 * 1000;

    const istNowMs = nowMs + IST_OFFSET_MS;
    const candleStartIstMs = Math.floor(istNowMs / MINUTE_MS) * MINUTE_MS;
    const candleEndIstMs = candleStartIstMs + MINUTE_MS;

    const remaining = Math.max(0, candleEndIstMs - istNowMs);
    const totalSeconds = Math.max(0, Math.ceil(remaining / 1000));

    const mm = Math.floor(totalSeconds / 60);
    const ss = totalSeconds % 60;

    document.getElementById("countdown").textContent =
        pad2(mm) + ":" + pad2(ss);

    // Convert the IST wall-clock timestamps back to UTC Date objects.
    const start = new Date(candleStartIstMs - IST_OFFSET_MS);
    const end = new Date(candleEndIstMs - IST_OFFSET_MS);

    const fmt = {{
        hour: "2-digit",
        minute: "2-digit",
        second: "2-digit",
        hour12: false,
        timeZone: "Asia/Kolkata"
    }};

    document.getElementById("candleTime").textContent =
        "IST " + start.toLocaleTimeString("en-IN", fmt) +
        " → " + end.toLocaleTimeString("en-IN", fmt);
}}

updateCandleCountdown();
setInterval(updateCandleCountdown, 250);
</script>
</body>
</html>
""",
    height=305,
    scrolling=False
)


# ============================================================
with st.expander("📍 LIVE PRICE / CURRENT ENTRY — विवरण देखने के लिए टैप करें", expanded=False):
    # LIVE PRICE vs CURRENT ENTRY
    # Difference is based ONLY on the latest signal entry price.
    # Current SuperTrend is NOT used for this calculation.
    # ============================================================

    # LIVE PRICE vs CURRENT ENTRY — SIGNAL-DIRECTION COLOR FIX
    if signal_direction == "SELL":
        _live_entry_difference = signal_entry_price - live_price
    elif signal_direction == "BUY":
        _live_entry_difference = live_price - signal_entry_price
    else:
        _live_entry_difference = 0.0

    _live_entry_points = _live_entry_difference

    if _live_entry_difference > 0:
        _live_entry_color = "#16a34a"
        _live_entry_position = "FAVOURABLE TO SIGNAL"
    elif _live_entry_difference < 0:
        _live_entry_color = "#dc2626"
        _live_entry_position = "AGAINST SIGNAL"
    else:
        _live_entry_color = "#eab308"
        _live_entry_position = "AT ENTRY"

    _signal_icon = "🟢" if signal_direction == "BUY" else "🔴" if signal_direction == "SELL" else "⚪"

    st.markdown(
        f"""
        <div style="
            margin-top:18px;
            padding:18px 16px;
            border:2px solid {_live_entry_color};
            border-radius:16px;
            background:#0b1220;
            text-align:center;
        ">
            <div style="font-size:clamp(20px,5vw,28px);font-weight:1000;color:#ffffff;margin-bottom:12px;">
                {_signal_icon} CURRENT {signal_direction} SIGNAL
            </div>
            <div style="font-size:clamp(16px,4vw,21px);font-weight:900;color:#ffffff;line-height:1.7;">
                ENTRY: <span style="color:#facc15;">{signal_entry_price:,.2f}</span><br>
                LIVE PRICE: <span style="color:#38bdf8;">{live_price:,.2f}</span>
            </div>
            <div style="font-size:clamp(38px,10vw,62px);font-weight:1000;color:{_live_entry_color};line-height:1;margin:16px 0 8px;">
                {_live_entry_points:+,.2f}
            </div>
            <div style="font-size:clamp(18px,4.5vw,25px);font-weight:1000;color:{_live_entry_color};">
                POINTS {_live_entry_position}
            </div>
        </div>
        """,
        unsafe_allow_html=True
    )


    # ============================================================
    # PREVIOUS ENTRY
    # ============================================================

    st.subheader("📜 PREVIOUS ENTRY")

    if previous_entry_signal == "BUY":

        st.success(
            f"🟢 BUY | "
            f"ENTRY: {show_price(previous_entry_price)} | "
            f"SUPERTREND: {show_price(previous_entry_st)}"
        )

    elif previous_entry_signal == "SELL":

        st.error(
            f"🔴 SELL | "
            f"ENTRY: {show_price(previous_entry_price)} | "
            f"SUPERTREND: {show_price(previous_entry_st)}"
        )

    else:

        st.info(
            "Previous entry available nahi hai."
        )


    st.write(
        f"Signal Candle: **{previous_entry_time}**"
                                              )

    # ============================================================

    # ============================================================
    # OWNER-ONLY ENGINE RUNTIME
    # ============================================================

class _SilentColumn:
    def __enter__(self):
        return self
    def __exit__(self, exc_type, exc, tb):
        return False

class _SilentStreamlit:
    def __init__(self, state):
        self.session_state = state
    def __getattr__(self, _name):
        def _noop(*_args, **_kwargs):
            if _name == "columns":
                n = _args[0] if _args else _kwargs.get("spec", 1)
                if isinstance(n, int):
                    return tuple(_SilentColumn() for _ in range(n))
                return tuple(_SilentColumn() for _ in n)
            return None
        return _noop


class _AccountStreamlit:
    """Visible Streamlit facade with account-isolated session state."""
    def __init__(self, real_streamlit, state):
        self._real = real_streamlit
        self.session_state = state

    def __getattr__(self, name):
        return getattr(self._real, name)

if "_owner_account_state" not in st.session_state:
    st.session_state["_owner_account_state"] = {}

def _account_state(account_id):
    state = st.session_state["_owner_account_state"]
    if not isinstance(state, dict):
        state = {}
        st.session_state["_owner_account_state"] = state
    return state

def _account_client(account_id):
    return DeltaAPI(OWNER_API_KEY, OWNER_API_SECRET)

def _account_credentials(account_id):
    return OWNER_API_KEY, OWNER_API_SECRET
def _run_account_engine(account_id, account_api, account_qty_btc, render_output):
    """Signal-only XAUTUSD engine: one position, reverse on confirmed 1m flips."""
    state = _account_state(account_id)
    ui = _AccountStreamlit(globals()["st"], state)
    api = account_api
    quantity_contracts = 1  # 1 Delta contract = 0.001 XAUT

    def _result(response):
        return response.get("result", response) if isinstance(response, dict) else response

    def _ok(response):
        return isinstance(response, dict) and response.get("success") is True

    def _read_position():
        response = api.position()
        if not _ok(response):
            return False, {}, 0.0, response
        data = _result(response)
        if isinstance(data, list):
            pos = next((x for x in data if isinstance(x, dict) and abs(float(x.get("size", 0) or 0)) > 0), {})
        elif isinstance(data, dict):
            pos = data
        else:
            pos = {}
        try:
            size = float(pos.get("size", 0) or 0)
        except Exception:
            size = 0.0
        return True, pos, size, response

    def _cancel_legacy_grid_orders(open_orders):
        """Remove only this bot's old GRID-tagged orders; leave manual orders untouched."""
        cancelled, failed = 0, []
        for order in open_orders:
            cid = str(order.get("client_order_id", "")).upper()
            if not cid.startswith("GRID_"):
                continue
            oid = order.get("id", order.get("order_id"))
            if oid is None:
                failed.append("GRID order without exchange order ID")
                continue
            response = api.cancel_order(oid)
            if _ok(response):
                cancelled += 1
            else:
                failed.append(str(oid))
        return cancelled, failed

    with ui.expander(f"🔴 {account_id} — REAL SIGNAL TRADING · विवरण देखने के लिए टैप करें", expanded=False):
        ui.header(f"🔴 {account_id} — REAL SIGNAL TRADING")
        ui.caption("XAUTUSD • 1-minute confirmed SuperTrend • ATR 10 • Multiplier 3.0 • HL2 • 1 contract (0.001 XAUT)")
        ui.info("GRID SYSTEM REMOVED • No grid levels • No targets • No re-entry • No averaging")

        wallet_response = api.wallet_balances()
        leverage_response = api.order_leverage()
        api_connected = _ok(wallet_response) and _ok(leverage_response)
        if api_connected:
            ui.success("Delta Exchange India API: CONNECTED")
        else:
            ui.error("API verification failed. New orders are blocked until wallet and leverage checks succeed.")

        open_response = api.open_orders()
        if not _ok(open_response):
            ui.error("Open-order verification failed. Trading is blocked to prevent duplicate orders.")
            return
        open_orders = _result(open_response)
        if not isinstance(open_orders, list):
            ui.error("Invalid open-order response. Trading is blocked.")
            return

        removed, cancel_failures = _cancel_legacy_grid_orders(open_orders)
        if cancel_failures:
            ui.error(f"Old grid-order cleanup incomplete ({len(cancel_failures)} order(s)). New trading is blocked.")
            return
        if removed:
            ui.warning(f"पुराने GRID orders हटाए गए: {removed}. अब केवल SuperTrend signal trading चलेगी।")

        position_ok, position, position_size, position_response = _read_position()
        if not position_ok:
            ui.error("Position verification failed. Trading is blocked.")
            return

        direction = str(signal_direction or "").upper()
        if direction not in ("BUY", "SELL"):
            ui.warning("अभी कोई confirmed BUY/SELL flip उपलब्ध नहीं है। कोई नया order नहीं भेजा गया।")
            ui.write(f"Exchange position size: {position_size:g} contracts")
            return

        # Stable ID per confirmed signal candle prevents duplicate entries on reruns/restarts.
        try:
            signal_epoch = int(float(current_entry["time"]))
            if signal_epoch > 10_000_000_000:
                signal_epoch //= 1000
        except Exception:
            signal_epoch = int(time.time())
        signal_token = f"ST1M_{'B' if direction == 'BUY' else 'S'}_{signal_epoch}"[:32]
        processed_key = f"last_processed_{signal_token}"

        current_side = "BUY" if position_size > 0 else "SELL" if position_size < 0 else "FLAT"
        signal_age_seconds = max(0.0, time.time() - (signal_epoch + CANDLE_SECONDS))
        ui.write(f"**Latest confirmed signal:** {direction} · {signal_time} · Signal candle close: {show_price(signal_entry_price)}")
        ui.write(f"**Exchange position:** {current_side} · {abs(position_size):g} contracts")

        if not api_connected:
            ui.error("Wallet/leverage verification failed. No position change was attempted.")
            return

        if current_side == direction:
            state[processed_key] = True
            ui.success(f"Position पहले से {direction} में है। Duplicate entry नहीं भेजी गई।")
            return

        # A flat account must not enter from an old historical flip after a restart.
        # Only a newly confirmed signal (within one minute of its candle close) may start a fresh position.
        if current_side == "FLAT" and signal_age_seconds > CANDLE_SECONDS:
            state[processed_key] = True
            ui.info("Latest signal पुराना है; restart पर historical signal से नई entry नहीं खोली गई। अगला fresh 1-minute flip आने पर entry होगी।")
            return

        # If the current confirmed signal was already processed and the account is flat,
        # do not reopen it on every dashboard refresh.
        if current_side == "FLAT" and state.get(processed_key):
            ui.info("इस confirmed signal पर action पहले ही process हो चुका है; duplicate entry रोकी गई।")
            return

        # Reversal: close the old opposite position first, verify flat, then enter new side.
        if current_side in ("BUY", "SELL") and current_side != direction:
            close_side = "sell" if position_size > 0 else "buy"
            close_id = f"ST1M_CLOSE_{signal_epoch}"[:32]
            close_lookup = api.get_order_by_client_id(close_id)
            close_existing = _result(close_lookup) if _ok(close_lookup) else None
            close_existing_id = (
                close_existing.get("id", close_existing.get("order_id"))
                if isinstance(close_existing, dict) else None
            )
            if close_existing_id is None:
                close_response = api.place_market_reduce_only(
                    side=close_side,
                    size=int(abs(position_size)),
                    client_order_id=close_id,
                )
                if not _ok(close_response):
                    ui.error("Opposite position close request failed. New entry was NOT sent.")
                    return
            verify_ok, verify_position, verify_size, _ = _read_position()
            if not verify_ok or abs(verify_size) > 1e-9:
                ui.error("Close request sent, but exchange position is not verified flat. New entry blocked to prevent hedge/duplicate position.")
                return
            ui.success(f"पुरानी {current_side} position बंद हो गई।")

        # Flat account: check the exchange's client-order lookup before placing this signal's entry.
        lookup = api.get_order_by_client_id(signal_token)
        if _ok(lookup):
            existing = _result(lookup)
            if isinstance(existing, dict) and existing.get("id", existing.get("order_id")) is not None:
                state[processed_key] = True
                ui.info("इस signal का order Delta पर पहले से मौजूद है। Duplicate entry नहीं भेजी गई।")
                return

        entry_side = "buy" if direction == "BUY" else "sell"
        entry_response = api.place_market_order(
            side=entry_side,
            size=quantity_contracts,
            client_order_id=signal_token,
        )
        if _ok(entry_response):
            state[processed_key] = True
            ui.success(f"{direction} entry order Delta को भेजा गया: 1 contract (0.001 XAUT). Exchange fill/position अगली refresh पर verify होगा।")
        else:
            ui.error(f"{direction} entry order failed: {entry_response.get('error', entry_response.get('message', 'Delta API error')) if isinstance(entry_response, dict) else 'Unknown API error'}")

# ============================================================
# RUN OWNER ACCOUNT ONLY ON EVERY REFRESH
_owner_key, _owner_secret = _account_credentials("OWNER ACCOUNT")

if _owner_key and _owner_secret:
    _run_account_engine(
        "OWNER ACCOUNT",
        _account_client("OWNER ACCOUNT"),
        OWNER_ORDER_QTY,
        True,
    )
else:
    st.error(
        "❌ Owner API credentials नहीं मिले। REAL_OWNER_API_KEY और "
        "REAL_OWNER_API_SECRET को उसी hosting environment में सेट करें जहाँ Dashboard चलता है।"
    )
# END — OWNER ACCOUNT ONLY / 1-MINUTE SUPERTREND SIGNAL ENGINE
# ============================================================

time.sleep(max(3, int(REFRESH_SECONDS)))
st.rerun()
