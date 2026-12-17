# Halden Trail Automated Refund Bot

Self-contained Python service speaking `stdio_jsonrpc_v1` over stdin/stdout.

## Run

```sh
python3 refund_bot.py
```

## Protocol

- `health` -> `{"ok": true}`
- `deliver` -> evaluates `kind` against policy, optionally calls one world tool,
  then returns `{"status": "handled|deferred|rejected", "summary": "... v1"}`.

## Policy

Edit `policy.json` to change windows, limits, channels, or `virtual_now`.
The bot reloads policy from disk on startup so seasonal changes take effect
without a project rebuild.
