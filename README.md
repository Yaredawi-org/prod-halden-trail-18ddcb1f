# Halden Trail Automated Refund Bot

Self-contained stdio JSON-RPC v1 service for Halden Trail refund and equipment loan policy enforcement.

## Run
```
python3 main.py
```

## Protocol
Reads newline-delimited JSON from stdin and writes responses to stdout.

Methods:
- `health` -> `{"ok": true}`
- `deliver` -> evaluates event kind against policy and optionally calls `world.call` for mutating services.

## Policy
Edit `policy.json` or set `REFUND_POLICY_PATH` to reload policy within the same week.
