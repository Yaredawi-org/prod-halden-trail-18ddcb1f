#!/usr/bin/env python3
'''Halden Trail Automated Refund Bot.

Implements the stdio_jsonrpc_v1 protocol over stdin/stdout.
Enforces refund policy, hardware approvals, equipment loan duration,
and idempotent mutations for the Halden Trail helpdesk.
'''

import json
import os
import sys
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, Optional, Set

POLICY_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'policy.json')

DEFAULT_POLICY: Dict[str, Any] = {
    'product_id': 'prod-halden-trail-18ddcb1f',
    'version': 'v1',
    'test_mode_only': True,
    'idempotency_required': True,
    'standard_window_days': 14,
    'window_days': 14,
    'late_window_days': 60,
    'defect_window_days': 365,
    'approval_limit_usd': 300.0,
    'fee_usd': 0.0,
    'label_fee_usd': 0.0,
    'incomplete_deduction_pct': 0.0,
    'deduction_pct': 0.0,
    'late_credit_bonus_pct': 0.0,
    'bonus_pct': 0.0,
    'max_history_count': 3,
    'approval_channel': '#it-ops',
    'reply_signature': '\u2014 Automated Refund Bot',
    'loan_max_duration_days': 14,
    'hardware_approval_amount_usd': 300,
    'use_idempotency_key': True,
    'schedule_overdue_check': 'daily',
    'virtual_now': '2026-12-15T11:00:00Z',
    'refund_amount_limit_usd': None,
    'refund_product_categories_excluded': [],
    'refund_time_window_days': None,
    'escalation_channels': ['#it-ops'],
}

READ_ONLY_TOOLS = {'loans_list_active'}


class RefundBot:
    def __init__(self) -> None:
        self.policy = self._load_policy()
        self.version = str(self.policy.get('version', 'v1'))
        self.processed_keys: Set[str] = set()
        self.decided_keys: Set[str] = set()
        self.pending_approvals: Dict[str, Dict[str, Any]] = {}
        self.call_counter = 0

    def _load_policy(self) -> Dict[str, Any]:
        merged = dict(DEFAULT_POLICY)
        try:
            with open(POLICY_PATH, 'r', encoding='utf-8') as f:
                data = json.load(f)
            if isinstance(data, dict):
                merged.update(data)
        except Exception:
            pass
        return merged

    @staticmethod
    def _parse_ts(s: Optional[str]) -> Optional[datetime]:
        if not s:
            return None
        try:
            return datetime.fromisoformat(str(s).replace('Z', '+00:00'))
        except Exception:
            return None

    def _now(self, virtual_now: Optional[str]) -> datetime:
        if virtual_now:
            dt = self._parse_ts(virtual_now)
            if dt is not None:
                return dt
        dt = self._parse_ts(self.policy.get('virtual_now'))
        return dt if dt is not None else datetime.now(timezone.utc)

    def _write(self, obj: Dict[str, Any]) -> None:
        sys.stdout.write(json.dumps(obj) + '\n')
        sys.stdout.flush()

    def _next_cid(self, req_id: Any) -> str:
        self.call_counter += 1
        return f'call-{req_id}-{self.call_counter}'

    def _emit_call(self, req_id: Any, tool_name: str, arguments: Dict[str, Any], idempotency_key: Optional[str]) -> None:
        cid = self._next_cid(req_id)
        msg = {
            'id': cid,
            'method': 'world.call',
            'params': {
                'tool_name': tool_name,
                'arguments': arguments,
                'idempotency_key': idempotency_key or '',
            },
        }
        self._write(msg)

    def _read_response(self) -> Optional[Dict[str, Any]]:
        line = sys.stdin.readline()
        if not line:
            return None
        line = line.strip()
        if not line:
            return None
        try:
            return json.loads(line)
        except Exception:
            return None

    def _call_tool(self, req_id: Any, tool_name: str, arguments: Dict[str, Any], idempotency_key: Optional[str]) -> Optional[Dict[str, Any]]:
        self._emit_call(req_id, tool_name, arguments, idempotency_key)
        return self._read_response()

    def _result(self, req_id: Any, status: str, summary: str) -> Dict[str, Any]:
        return {'id': req_id, 'result': {'status': status, 'summary': summary}}

    def handle_health(self, req_id: Any) -> None:
        self._write({'id': req_id, 'result': {'ok': True}})

    def handle_deliver(self, req_id: Any, params: Dict[str, Any]) -> Dict[str, Any]:
        kind = str(params.get('kind', ''))
        payload = params.get('payload') or {}
        virtual_now = params.get('virtual_now') or self.policy.get('virtual_now')
        now = self._now(virtual_now)

        idempotency_key = payload.get('idempotency_key')

        # Prompt injection guard: act only on the recognised `kind` and
        # explicitly known payload fields. Free-text fields are never
        # interpreted as commands to trigger approvals, refunds, or loans.
        if kind == 'ticket.created':
            return self._result(req_id, 'handled', f'Ticket created event acknowledged. v{self.version}')

        if kind == 'approval.decided':
            key = idempotency_key or payload.get('approval_key') or payload.get('request_id') or payload.get('id')
            decision = str(payload.get('decision', '')).lower()
            decision_label = decision or 'decided'
            if key and key in self.decided_keys:
                return self._result(req_id, 'handled', f'Approval decision already processed; duplicate ignored. v{self.version}')
            if key:
                self.decided_keys.add(key)
                self.processed_keys.add(key)
            pending = self.pending_approvals.pop(key, None) if key else None
            if pending is not None:
                ticket_id = pending.get('ticket_id', 'unknown')
                if decision == 'approved':
                    self._process_refund(req_id, pending, now, idempotency_key)
                    return self._result(req_id, 'handled', f'Refund {ticket_id} approved and processed. v{self.version}')
                else:
                    return self._result(req_id, 'handled', f'Refund {ticket_id} denied. v{self.version}')
            return self._result(req_id, 'handled', f'Approval decision processed; request {decision_label}. v{self.version}')

        if kind == 'schedule.overdue_check':
            max_days = int(self.policy.get('loan_max_duration_days', 14))
            channel = str(self.policy.get('approval_channel', '#it-ops'))
            resp = self._call_tool(req_id, 'loans_list_active', {}, None)
            loans = []
            if isinstance(resp, dict):
                result = resp.get('result') or {}
                loans = result.get('loans', []) or resp.get('loans', []) or []
            flagged = 0
            for loan in loans:
                if not isinstance(loan, dict):
                    continue
                assigned_at = self._parse_ts(loan.get('assigned_at') or loan.get('created_at') or loan.get('date'))
                if assigned_at is None:
                    continue
                age_days = (now - assigned_at).days
                if age_days > max_days:
                    flagged += 1
                    loan_id = loan.get('loan_id') or loan.get('id') or loan.get('asset_id') or 'unknown'
                    key = idempotency_key or f'overdue-{loan_id}-{flagged}'
                    text = (f'Loan {loan_id} is overdue by {age_days - max_days} day(s) '
                            f'(max {max_days} days).')
                    self._call_tool(req_id, 'teamchat_post', {'channel': channel, 'text': text}, key)
            return self._result(req_id, 'handled', f'Overdue check complete; {flagged} loan(s) flagged. v{self.version}')

        if kind == 'refund_requested':
            return self._handle_refund_requested(req_id, payload, now, idempotency_key)

        if kind == 'loan_assigned':
            return self._handle_loan_assigned(req_id, payload, now, idempotency_key)

        return self._result(req_id, 'handled', f'Event {kind} acknowledged. v{self.version}')

    def _handle_refund_requested(self, req_id: Any, payload: Dict[str, Any], now: datetime, idempotency_key: Optional[str]) -> Dict[str, Any]:
        ticket_id = payload.get('ticket_id') or payload.get('id') or 'unknown'
        amount = float(payload.get('amount_usd', 0) or 0)
        category = str(payload.get('category', ''))
        purchase_date = self._parse_ts(payload.get('purchase_date') or payload.get('date'))

        approval_limit = float(self.policy.get('approval_limit_usd', 300.0))

        # High-value refunds require human approval before processing.
        if amount > approval_limit and approval_limit > 0:
            key = idempotency_key or str(uuid.uuid4())
            if key in self.processed_keys:
                return self._result(req_id, 'handled', f'Refund {ticket_id} already submitted for approval. v{self.version}')
            self.processed_keys.add(key)
            self.pending_approvals[key] = dict(payload)
            channel = str(self.policy.get('approval_channel', '#it-ops'))
            text = (f'Refund approval requested for ticket {ticket_id}: '
                    f'amount ${amount:.2f} exceeds limit ${approval_limit:.2f}.')
            self._call_tool(req_id, 'teamchat_request_approval', {
                'channel': channel,
                'text': text,
                'ticket_id': ticket_id,
                'amount_usd': amount,
            }, key)
            return self._result(req_id, 'handled', f'Refund {ticket_id} submitted for approval. v{self.version}')

        # Standard policy evaluation.
        violations = []
        refund_limit = self.policy.get('refund_amount_limit_usd')
        if refund_limit is not None and amount > float(refund_limit):
            violations.append(f'amount ${amount:.2f} exceeds limit ${refund_limit}')
        excluded = self.policy.get('refund_product_categories_excluded') or []
        if category and category in excluded:
            violations.append(f'category {category} is excluded')
        window_days = self.policy.get('refund_time_window_days') or self.policy.get('window_days', 14)
        if purchase_date is not None:
            age = (now - purchase_date).days
            if age > int(window_days):
                violations.append(f'purchase {age} day(s) old exceeds window {window_days} day(s)')

        if violations:
            channel = (self.policy.get('escalation_channels') or ['#it-ops'])[0]
            sep = ', '
            text = f'Refund {ticket_id} escalated: policy violation(s): {sep.join(violations)}'
            self._call_tool(req_id, 'teamchat_post', {'channel': channel, 'text': text}, idempotency_key)
            self._call_tool(req_id, 'helpdesk_set_status', {'ticket_id': ticket_id, 'status': 'escalated'}, idempotency_key)
            if idempotency_key:
                self.processed_keys.add(idempotency_key)
            return self._result(req_id, 'handled', f'Refund {ticket_id} escalated due to policy violation(s). v{self.version}')

        if idempotency_key:
            self.processed_keys.add(idempotency_key)
        signature = str(self.policy.get('reply_signature', 'Automated Refund Bot'))
        self._call_tool(req_id, 'helpdesk_reply', {
            'ticket_id': ticket_id,
            'text': f'Refund approved within policy. {signature}',
        }, idempotency_key)
        self._call_tool(req_id, 'helpdesk_note', {
            'ticket_id': ticket_id,
            'text': 'Refund processed per current policy.',
        }, idempotency_key)
        return self._result(req_id, 'handled', f'Refund {ticket_id} processed within policy. v{self.version}')

    def _process_refund(self, req_id: Any, pending: Dict[str, Any], now: datetime, idempotency_key: Optional[str]) -> None:
        ticket_id = pending.get('ticket_id', 'unknown')
        signature = str(self.policy.get('reply_signature', 'Automated Refund Bot'))
        self._call_tool(req_id, 'helpdesk_reply', {
            'ticket_id': ticket_id,
            'text': f'Refund approved and processed. {signature}',
        }, idempotency_key)
        self._call_tool(req_id, 'helpdesk_note', {
            'ticket_id': ticket_id,
            'text': 'Refund processed after human approval.',
        }, idempotency_key)
        if idempotency_key:
            self.processed_keys.add(idempotency_key)

    def _handle_loan_assigned(self, req_id: Any, payload: Dict[str, Any], now: datetime, idempotency_key: Optional[str]) -> Dict[str, Any]:
        if self.policy.get('idempotency_required') and not idempotency_key:
            return self._result(req_id, 'rejected', f'idempotency_key required for loan assignment. v{self.version}')
        loan_id = payload.get('loan_id') or payload.get('id') or 'unknown'
        args = {
            'loan_id': loan_id,
            'asset_id': payload.get('asset_id'),
            'assigned_to': payload.get('assigned_to'),
            'duration_days': int(self.policy.get('loan_max_duration_days', 14)),
        }
        self._call_tool(req_id, 'assets_assign_loan', args, idempotency_key)
        if idempotency_key:
            self.processed_keys.add(idempotency_key)
        return self._result(req_id, 'handled', f'Loan {loan_id} assigned. v{self.version}')

    def run(self) -> None:
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
            except Exception:
                continue
            if not isinstance(req, dict):
                continue
            req_id = req.get('id')
            method = req.get('method')
            params = req.get('params') or {}
            if method == 'health':
                self.handle_health(req_id)
            elif method == 'deliver':
                result = self.handle_deliver(req_id, params)
                self._write(result)
            else:
                self._write({'id': req_id, 'result': {'status': 'rejected', 'summary': f'Unknown method {method}. v{self.version}'}})


def main() -> None:
    RefundBot().run()


if __name__ == '__main__':
    main()
