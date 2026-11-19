# Dev tools: integrated launch + live DB tail

No-install development loop for the tracker. Stdlib only, no `sudo`,
no `~/.local/bin` copy, no `systemd` unit.

## Components

* `dev-stack.sh` — one command: user-local extension check + tracker on a
  custom `--db-path` + live tail. Exports `TRACKER_DB_PATH` so tail/stats
  share the same DB.
* `db-tail.py` — read-only live view: latest `N` rows of `usage_log` plus
  deltas since the previous poll. When stdout is a TTY the snapshot and the
  last `--events` deltas are repainted in place (no scrolling); when piped/
  redirected it falls back to plain append output.
* `dbus-mock-runner.py` — existing headless seeder (no GNOME needed).
* `resource-budget.py` — NFR-1 resource-budget demonstrator: the
  2000-observation collector stress with the peak `VmHWM` asserted against
  30 MB, then the real `main()` loop on a scripted fake desktop with mean
  CPU asserted against 0.5 %. Also reports the informational full-loop peak
  (it includes the GLib runtime). Exit status 0/1/2 = pass/breach/run
  error; `--json` for monitoring agents.

## Quick start

```bash
# Live GNOME session: tracker + tail on an isolated DB
./tools/dev-stack.sh --db-path /tmp/timecraft-dev/usage.db --limit 20

# Headless / CI: seed a scratch DB, no display server
./tools/dev-stack.sh --db-path /tmp/mock.db --mock scripted
./tools/dev-stack.sh --db-path /tmp/mock.db --mock rapid \
  --mock-count 500
./tools/dev-stack.sh --db-path /tmp/mock.db --mock fuzz \
  --mock-count 500 --mock-seed 0

# Tail an already-running tracker DB
./tools/dev-stack.sh --db-path /tmp/timecraft-dev/usage.db --tail-only --limit 30

# Tracker only (no tail)
./tools/dev-stack.sh --db-path /tmp/timecraft-dev/usage.db --tracker-only --no-wait

# Standalone tail (same flags as via dev-stack)
python3 tools/db-tail.py --db-path /tmp/timecraft-dev/usage.db \
  --limit 20 --interval 1.0
python3 tools/db-tail.py --db-path /tmp/timecraft-dev/usage.db \
  --limit 50 --once

# NFR-1 resource budgets (headless, no GNOME): stress peak RSS + CPU
python3 tools/resource-budget.py
python3 tools/resource-budget.py --json --window 60   # CI/agent evidence
```

`Ctrl-C` stops tail and tracker together; the tracker closes open
sessions with reason `shutdown`.

## Running the Tauri desktop against the dev DB

The desktop reads the same DB via `TRACKER_DB_PATH`
(default `~/.local/share/timecraft-tracker/usage.db`). Point it at
the dev-stack DB:

```bash
# terminal 1: tracker + tail on an isolated DB
./tools/dev-stack.sh --db-path /tmp/timecraft-dev/usage.db --limit 20

# terminal 2: full desktop shell against the same DB
cd ../timecraft-desktop-linux
pnpm install # once; needs sibling ../timecraft-ts-shared checkout
TRACKER_DB_PATH=/tmp/timecraft-dev/usage.db pnpm tauri dev
```

* Use `pnpm tauri dev` (full shell), not `pnpm dev` (Vite-only,
  no Tauri IPC, so analytics `invoke` calls fail).
* Side by side: Dashboard/Details show day aggregates while
  `db-tail.py` shows raw `usage_log` rows for the same DB.
* Headless (no GNOME): seed first with
  `--mock scripted --db-path ...`, then launch the desktop
  against that DB.
* `processed.db` resolves next to `usage.db` unless
  `TRACKER_PROCESSED_DB_PATH` is set — keep both in one dir.

## What the tail shows

Each poll renders a single frame — `--- HH:MM:SS rows=N ---`, a snapshot,
and the last `--events` delta lines. On a TTY the frame replaces the
previous one in place; the startup header and trigger notes stay fixed
above it. Example snapshot:

```text
    id app_id                 start    end      dur      monitor        app_name
   101 org.firefox            10:01:02 OPEN     14s      id:0           Firefox
   102 org.code               10:01:16 10:01:40 24s      id:0           VS Code
```

`monitor` is the tracker's Monitor Key (`id:<n>`, else
`conn:<connector>`, else `unknown`); legacy DBs without the
monitor columns show `unknown`.

Delta lines between polls:

* `[NEW id=...]` — fresh `INSERT`.
* `[CLOSED id=... end None -> ts (HH:MM:SS) dur=Ns]` — `end_time`
  transition (`close_session()` / `heartbeat()` application `UPDATE`).
* `[START? ...]` / `[END ...]` — defensive; `start_time` is immutable.
* `[GONE id=...]` — row fell out of the `LIMIT` window.

On startup the tail lists SQLite triggers:

```text
[trigger] none (closes are app-level UPDATE end_time)
```

The stock schema defines no `TRIGGER` objects; session closes are
`UPDATE usage_log SET end_time = ? ... WHERE end_time IS NULL`
(`wayland-usage-tracker.py: CLOSE_SESSION_SQL`), so trigger visibility
means confirming that list plus watching the `NULL -> ts` transitions.

## Flags

`dev-stack.sh`:

| Flag | Default | Effect |
| --- | --- | --- |
| `--db-path PATH` | `/tmp/timecraft-dev/usage.db` | DB for tracker + tail; exported as `TRACKER_DB_PATH` |
| `--limit N` | `20` | tail latest-N |
| `--poll-interval N` | tracker default (`2`) | tracker poll cadence |
| `--heartbeat-interval N` | tracker default (`0`) | periodic `end_time` bump |
| `--tail-interval F` | `1.0` | tail poll seconds |
| `--tail-events N` | `10` | tail delta lines kept in view |
| `--no-extension` | off | skip extension sync/check |
| `--mock MODE` | off | `scripted\|rapid\|fuzz` seed, then exit |
| `--tail-only` | off | only tail (no tracker) |
| `--tracker-only` / `--no-tail` | off | only tracker (no tail) |
| `--no-wait` / `--no-subscribe` | off | passthrough to tracker |

`db-tail.py`: `--db-path` (falls back to `TRACKER_DB_PATH`, then
`~/.local/share/timecraft-tracker/usage.db`), `--limit`, `--interval`,
`--events`, `--once`.

`resource-budget.py`: `--warmup` (5 s), `--window` (30 s of CPU
measurement), `--stress-count` (2000), `--max-rss-mb` (30),
`--max-cpu-percent` (0.5), `--sample-interval` (1 s), `--poll-interval`
(tracker default), `--json`, `--keep` (retain the child log + stress DB).

## Safety

* Default DB is `/tmp/...`, never production
  (`~/.local/share/timecraft-tracker/usage.db`). Using the prod path
  prints a warning.
* Tail opens the DB read-only (`SELECT` + `busy_timeout`); safe against
  the tracker's WAL writer.
* Extension sync is user-local only:
  `~/.local/share/gnome-shell/extensions/focused-window-dbus@local/`
  * `gnome-extensions enable`. Best-effort: failures warn, never abort.
  On Wayland a logout/login is still required after first enable;
  meanwhile use `--no-wait` / `--mock`.

## Troubleshooting

* `D-Bus not answering` → log out/in once after enable, or run headless
  with `--mock scripted` + `--tail-only`.
* `[wait] db not yet created` → tracker hasn't `init_db()` yet; tail
  retries automatically.
* `database is locked` in other tools → keep `busy_timeout` (tail sets
  `5000 ms`); don't copy the `-wal` file mid-commit.
