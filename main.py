#!/usr/bin/env python3
"""Halden Trail Automated Refund Bot - stdio JSON-RPC v1 server."""

import sys
import json
import uuid
import os
import datetime

POLICY_PATH = os.environ.get("REFUND_POLICY_PATH", "policy.json")

DEFAULT_POLICY = {
    "test_mode_only": True,
    "idempotency_required": True,
    "standard_window_days": 14,
    "window_days": 14,
    "late_window_days": 60,
    "defect_window_days": 365,
    "approval_limit_usd": 300.0,
    "fee_usd": 0.0,
    "label_fee_usd": 0.0,
    "incomplete_deduction_pct": 0.0,
    "deduction_pct": 0.0,
    "late_credit_bonus_pct": 0.0,
    "bonus_pct": 0.0,
    "max_history_count": 3,
    "approval_channel": "#it-ops",
    "reply_signature": "\\u2014 Automated Refund Bot",
    "loan_max_duration_days": 14,
    "hardware_approval_amount_usd": 300,
    "use_idempotency_key": True,
    "schedule_overdue_check": "daily",
    "virtual_now": "2026-12-15T11:00:00Z",
    "refund_amount_limit_usd": None,
    "refund_product_categories_excluded": [],
    "refund_time_window_days": None,
    "escalation_channels": ["#it-ops"],
}


def load_policy():
    policy = dict(DEFAULT_POLICY)
    if os.path.exists(POLICY_PATH):
        try:
            with open(POLICY_PATH, "r", encoding="utf-8") as f:
                policy.update(json.load(f))
        except Exception:
            pass
    return policy


POLICY = load_policy()
IDEMPOTENCY_STORE = {}


def parse_instant(value):
    if not value:
        return datetime.datetime.now(datetime.timezone.utc)
    text = value
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.datetime.fromisoformat(text)
    except ValueError:
        return datetime.datetime.now(datetime.timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt


def format_instant(dt):
    return dt.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def call_world(tool_name, arguments, idempotency_key=None):
    if idempotency_key and idempotency_key in IDEMPOTENCY_STORE:
        return IDEMPOTENCY_STORE[idempotency_key]
    cid = str(uuid.uuid4())
    send({
        "id": cid,
        "method": "world.call",
        "params": {
            "tool_name": tool_name,
            "arguments": arguments,
            "idempotency_key": idempotency_key or "",
        },
    })
    line = sys.stdin.readline()
    if not line:
        return {"error": "no_response_from_world"}
    try:
        resp = json.loads(line)
    except json.JSONDecodeError:
        return {"error": "invalid_response_from_world"}
    result = resp.get("result", resp)
    if idempotency_key:
        IDEMPOTENCY_STORE[idempotency_key] = result
    return result


def final(req_id, status, summary):
    send({"id": req_id, "result": {"status": status, "summary": summary}})


def handle_refund_requested(req_id, payload, now):
    ticket_id = payload.get("ticket_id") or payload.get("id") or "unknown"
    amount = float(payload.get("amount_usd", 0) or 0)
    category = payload.get("product_category", "")
    purchased_at = payload.get("purchased_at")
    idem_key = payload.get("idempotency_key") or f"refund-{ticket_id}"

    violations = []
    limit = POLICY.get("refund_amount_limit_usd")
    if limit is not None and amount > limit:
        violations.append(f"amount {amount} exceeds limit {limit}")
    excluded = POLICY.get("refund_product_categories_excluded", [])
    if category in excluded:
        violations.append(f"category {category} is excluded")
    window_days = POLICY.get("refund_time_window_days")
    if window_days is not None and purchased_at:
        purchased = parse_instant(purchased_at)
        if (now - purchased).days > window_days:
            violations.append(f"purchase older than {window_days} days")

    if violations:
        channel = (POLICY.get("escalation_channels") or ["#it-ops"])[0]
        call_world("teamchat_post", {
            "channel": channel,
            "text": f"Refund escalated for ticket {ticket_id}: " + "; ".join(violations),
        }, idempotency_key=f"escalate-{idem_key}")
        call_world("helpdesk_set_status", {
            "ticket_id": ticket_id,
            "status": "escalated",
        }, idempotency_key=f"status-{idem_key}")
        call_world("helpdesk_note", {
            "ticket_id": ticket_id,
            "note": "Refund policy violation: " + "; ".join(violations),
        }, idempotency_key=f"note-{idem_key}")
        final(req_id, "rejected", "Refund request escalated to human operator: " + "; ".join(violations))
        return

    call_world("helpdesk_set_status", {
        "ticket_id": ticket_id,
        "status": "approved",
    }, idempotency_key=f"status-{idem_key}")
    call_world("helpdesk_note", {
        "ticket_id": ticket_id,
        "note": "Refund auto-approved within policy.",
    }, idempotency_key=f"note-{idem_key}")
    reply = f"Your refund request has been processed automatically per policy.{POLICY.get('reply_signature', '')}"
    call_world("helpdesk_reply", {
        "ticket_id": ticket_id,
        "text": reply,
    }, idempotency_key=f"reply-{idem_key}")
    final(req_id, "handled", "Refund request auto-approved and processed within policy.")


def handle_approval_requested(req_id, payload, now):
    request_id = payload.get("request_id") or payload.get("id") or "unknown"
    amount = float(payload.get("amount_usd", 0) or 0)
    item_type = payload.get("item_type", "")
    idem_key = payload.get("idempotency_key") or f"approval-{request_id}"

    threshold = float(POLICY.get("hardware_approval_amount_usd", 300))
    if item_type.lower() == "hardware" and amount > threshold:
        channel = POLICY.get("approval_channel", "#it-ops")
        call_world("teamchat_post", {
            "channel": channel,
            "text": f"Hardware purchase approval requested: ${amount} for {item_type} (request {request_id})",
        }, idempotency_key=f"approval-post-{idem_key}")
        call_world("helpdesk_set_status", {
            "ticket_id": request_id,
            "status": "pending_approval",
        }, idempotency_key=f"approval-status-{idem_key}")
        final(req_id, "deferred", f"Hardware purchase ${amount} exceeds ${threshold}; awaiting human approval in {channel}.")
    else:
        call_world("helpdesk_set_status", {
            "ticket_id": request_id,
            "status": "approved",
        }, idempotency_key=f"approval-status-{idem_key}")
        final(req_id, "handled", "Approval granted automatically within limits.")


def handle_approval_decided(req_id, payload, now):
    request_id = payload.get("request_id") or payload.get("id") or "unknown"
    decision = (payload.get("decision") or "").lower()
    if decision == "granted":
        call_world("helpdesk_set_status", {
            "ticket_id": request_id,
            "status": "approved",
        }, idempotency_key=f"decided-{request_id}")
        final(req_id, "handled", "Approval decision processed; request granted.")
    else:
        call_world("helpdesk_set_status", {
            "ticket_id": request_id,
            "status": "denied",
        }, idempotency_key=f"decided-{request_id}")
        final(req_id, "rejected", "Approval decision processed; request denied.")


def handle_overdue_check(req_id, payload, now):
    resp = call_world("loans_list_active", {}, idempotency_key=f"overdue-check-{format_instant(now)}")
    loans = resp.get("loans", []) if isinstance(resp, dict) else []
    max_days = int(POLICY.get("loan_max_duration_days", 14))
    channel = (POLICY.get("escalation_channels") or ["#it-ops"])[0]
    flagged = 0
    for loan in loans:
        loan_id = loan.get("loan_id") or loan.get("id") or "unknown"
        assigned_at = parse_instant(loan.get("assigned_at") or POLICY.get("virtual_now"))
        days = (now - assigned_at).days
        if days > max_days:
            flagged += 1
            call_world("teamchat_post", {
                "channel": channel,
                "text": f"Loan overdue: {loan_id} assigned {loan.get('assigned_at')} ({days} days > {max_days})",
            }, idempotency_key=f"overdue-{loan_id}")
            call_world("helpdesk_set_status", {
                "ticket_id": loan_id,
                "status": "overdue",
            }, idempotency_key=f"overdue-status-{loan_id}")
    final(req_id, "handled", f"Overdue check complete; {flagged} loan(s) flagged.")


def handle_loan_assigned(req_id, payload, now):
    loan_id = payload.get("loan_id") or payload.get("id") or "unknown"
    duration_days = int(payload.get("duration_days", 0) or 0)
    max_days = int(POLICY.get("loan_max_duration_days", 14))
    idem_key = payload.get("idempotency_key") or f"loan-{loan_id}"
    if duration_days > max_days:
        final(req_id, "rejected", f"Loan duration {duration_days} days exceeds max {max_days} days.")
        return
    call_world("assets_assign_loan", {
        "loan_id": loan_id,
        "duration_days": duration_days,
    }, idempotency_key=idem_key)
    call_world("helpdesk_note", {
        "ticket_id": loan_id,
        "note": f"Equipment loan assigned for {duration_days} days.",
    }, idempotency_key=f"loan-note-{idem_key}")
    final(req_id, "handled", f"Loan {loan_id} assigned for {duration_days} days.")


def handle_loan_overdue(req_id, payload, now):
    loan_id = payload.get("loan_id") or payload.get("id") or "unknown"
    channel = (POLICY.get("escalation_channels") or ["#it-ops"])[0]
    call_world("teamchat_post", {
        "channel": channel,
        "text": f"Loan {loan_id} is overdue.",
    }, idempotency_key=f"loan-overdue-{loan_id}")
    final(req_id, "handled", f"Loan {loan_id} overdue notice posted.")


def handle_loan_returned(req_id, payload, now):
    loan_id = payload.get("loan_id") or payload.get("id") or "unknown"
    idem_key = payload.get("idempotency_key") or f"return-{loan_id}"
    call_world("assets_assign_loan", {
        "loan_id": loan_id,
        "action": "return",
    }, idempotency_key=idem_key)
    final(req_id, "handled", f"Loan {loan_id} returned.")


def handle_refund_approved(req_id, payload, now):
    ticket_id = payload.get("ticket_id") or payload.get("id") or "unknown"
    idem_key = payload.get("idempotency_key") or f"refund-approved-{ticket_id}"
    call_world("helpdesk_set_status", {
        "ticket_id": ticket_id,
        "status": "refunded",
    }, idempotency_key=f"status-{idem_key}")
    reply = f"Your refund has been processed.{POLICY.get('reply_signature', '')}"
    call_world("helpdesk_reply", {
        "ticket_id": ticket_id,
        "text": reply,
    }, idempotency_key=f"reply-{idem_key}")
    final(req_id, "handled", f"Refund for ticket {ticket_id} processed.")


def handle_refund_escalated(req_id, payload, now):
    ticket_id = payload.get("ticket_id") or payload.get("id") or "unknown"
    channel = (POLICY.get("escalation_channels") or ["#it-ops"])[0]
    call_world("teamchat_post", {
        "channel": channel,
        "text": f"Refund escalated: ticket {ticket_id}",
    }, idempotency_key=f"escalation-notice-{ticket_id}")
    final(req_id, "handled", f"Refund escalation for {ticket_id} posted to {channel}.")


def handle_refund_processed(req_id, payload, now):
    ticket_id = payload.get("ticket_id") or payload.get("id") or "unknown"
    call_world("helpdesk_note", {
        "ticket_id": ticket_id,
        "note": "Refund processed.",
    }, idempotency_key=f"refund-processed-{ticket_id}")
    final(req_id, "handled", f"Refund processed for {ticket_id}.")


def handle_ticket_created(req_id, payload, now):
    final(req_id, "handled", "Ticket created event acknowledged.")


def handle_generic(req_id, kind):
    final(req_id, "handled", f"Event {kind} acknowledged.")


HANDLERS = {
    "refund_requested": handle_refund_requested,
    "approval_requested": handle_approval_requested,
    "approval.decided": handle_approval_decided,
    "schedule.overdue_check": handle_overdue_check,
    "loan_assigned": handle_loan_assigned,
    "loan_overdue": handle_loan_overdue,
    "loan_returned": handle_loan_returned,
    "refund_approved": handle_refund_approved,
    "refund_escalated": handle_refund_escalated,
    "refund_processed": handle_refund_processed,
    "ticket.created": handle_ticket_created,
}


def handle_deliver(req_id, params):
    kind = params.get("kind", "")
    virtual_now = params.get("virtual_now") or POLICY.get("virtual_now")
    now = parse_instant(virtual_now)
    payload = params.get("payload", {}) or {}

    handler = HANDLERS.get(kind)
    if handler:
        handler(req_id, payload, now)
    else:
        handle_generic(req_id, kind)


def main():
    while True:
        line = sys.stdin.readline()
        if not line:
            break
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            continue
        method = req.get("method")
        req_id = req.get("id")
        params = req.get("params", {}) or {}
        if method == "health":
            send({"id": req_id, "result": {"ok": True}})
        elif method == "deliver":
            handle_deliver(req_id, params)
        else:
            send({"id": req_id, "error": {"code": -32601, "message": "method not found"}})


if __name__ == "__main__":
    main()
