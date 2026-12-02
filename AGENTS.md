# Mailbot notes

## Verify
- `python -m pytest -q` (all tests, offline, about 20 s).

## Deployment
- Live box: `ubuntu@172.245.111.30`, code in `/opt/mailbot`, systemd timers `mailbot-*.timer` running `scripts/job.sh <job>`.
- The server does not pull from git; pushing does not deploy.
- `.env` (main lane) and `.env.volume` (second account) live on the server only.

## Probing live data without touching it
- Snapshot: on the server, open `outreach.db` with `?mode=ro` and `sqlite3.backup` into `/tmp`, `scp` it into `cache/probe/` (gitignored), then delete the `/tmp` copy.
- `python -m src.scorecard --db cache/probe/live.db --out cache/probe/scorecard` gives segment tables and gate replays.
- IMAP probes must use `select(..., readonly=True)` and `BODY.PEEK`. Gmail's trash folder is `[Gmail]/Bin`.
