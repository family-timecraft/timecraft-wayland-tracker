# TimeCraft Wayland Tracker — Desktop integration

How the collector reaches TimeCraft Desktop's data: the storage seam
behind its write and bookkeeping-read methods, the heartbeat semantics
that keep `last_seen` honest, and what each execution mode does with
the data it produces. The collector stays a **session process** in
every mode — it is never absorbed into the desktop daemon.

## Why the collector stays in the session

The focused-window data comes from a GNOME Shell extension on the
**session bus**, and the session bus lives under `/run/user/<uid>`
(`0700`), which a system service cannot enter. The collector therefore
runs where the bus is: as a `systemd --user` unit inside the graphical
session (`graphical-session.target`), with the same lifecycle as the
desktop shell it feeds. Tracking also keeps working when the desktop
window is closed — that is the point of having a separate process at
all.

What crosses into the system instance is not the process but its
**writes**, and only in the mode where the daemon owns the store.

## The storage seam

Every collector write and bookkeeping read goes through one seam —
[`storage.py`](../storage.py) — with two implementations chosen at
startup:

| Implementation | Selected when | What it does |
| :--- | :--- | :--- |
| `SqliteStore` | the daemon socket does not answer `ping` (local mode), or `--dev` | the collector's Python SQL, unchanged — direct access to `usage.db` |
| `IpcStore` | the socket answers `ping` (managed mode) | marshals each operation into a whitelisted `activity.*` request over the daemon's Unix socket |

The **mode probe** is the socket answering `ping` within a one-second
budget; `TRACKER_SOCKET_PATH` overrides the endpoint. `--dev` is local
by definition — its promise is an isolated temporary database.

### The managed-mode contract

`IpcStore` sends newline-delimited JSON, **one connection per
operation** (nothing to keep alive, nothing to lose when the daemon
restarts, and the uid the daemon sees is always the collector's own
peer credential), with a five-second per-call timeout. The operations
are a fixed whitelist — the daemon executes them with its own SQL
against the user's store; no SQL ever crosses the wire:

| Collector operation | Wire action |
| :--- | :--- |
| ensure an open instance for `(pid, proc_start_time)` | `activity.instance_ensure` |
| advance `last_seen` on an open instance | `activity.instance_touch` |
| close an instance (with reason) | `activity.instance_close` |
| append a focus marker/event | `activity.focus_append` |
| list open instances (the liveness sweep) | `activity.open_instances` |
| latest row of one stream | `activity.stream_tip` |
| the known monitor keys | `activity.monitor_keys` |
| look up an instance by identity | `activity.instance_find` |
| mode probe | `ping` |

The daemon owns schema and directories in this mode, so the collector
skips `init_db()` entirely and **never writes under `$HOME`** — which
is what lets the packaged unit run with `ProtectHome=true`. Field units
are part of the contract and mirror the local schema exactly:
`usage_log` times are epoch **seconds**, `focus_events.focus_time` is
epoch **milliseconds**.

A refused or unreachable call raises `StoreUnavailable` — the same
propagation a SQLite error has in local mode, so the policy decision
(retry, restart, report) stays with the caller and the unit's restart
behavior rather than being swallowed by the seam. Both implementations
return identical Python-native values; a parity test runs one fixture
through both stores and compares the answers column for column, which
is what makes the mode switch invisible to the collector's logic.

## Heartbeat

Two different things are called "heartbeat" here, and they answer
different questions:

- **`last_seen` freshness (the collector's own).** An open `usage_log`
  row is billed to `now` by every reader, so a row that never advances
  would bill a dead process forever. The collector's heartbeat advances
  `last_seen` for every verified-alive open instance (a `/proc` liveness
  check first — it never advances a dead one). The packaged unit ships
  `TRACKER_HEARTBEAT_INTERVAL=0`, so the periodic bump is off:
  steady-state freshness comes from `observe()`'s touch (at most one
  write per `TRACKER_TOUCH_INTERVAL`) and dead-process handling from
  the reap sweep, which runs on its own `REAP_INTERVAL` independently
  of the heartbeat. The knobs and their defaults are in
  [Configuration](configuration.md#environment-variables).
- **Producer liveness (toward the daemon).** In managed mode every
  collector operation is its own short connection from the session's
  uid, and the daemon counts a live connection as demonstrated
  activity — so ongoing writes are ongoing, attributable traffic on
  the socket rather than a claim that has to be trusted. The desktop
  shell additionally reports its own producer heartbeat from the
  session; neither is the collector's job to fabricate, because the
  daemon stamps what it observes with its own clock — a delayed
  request can confirm liveness but never forge it.

## Per-mode storage

| Mode | Where the data lives | Who owns it |
| :--- | :--- | :--- |
| Local (`SqliteStore`) | `TRACKER_DB_PATH` (default `~/.local/share/timecraft-tracker/usage.db`), created `0700`/`0600` regardless of umask | the collector, directly |
| Managed (`IpcStore`) | `/var/lib/timecraft/users/<uid>/usage.db`, provisioned and tightened by the daemon | the daemon — the collector holds no handle at all |
| `--dev` | an isolated temp directory, discarded | the process |

In local mode the collector owns the file end to end: it creates the
schema, sets `journal_mode=WAL`, `busy_timeout=5000`,
`synchronous=NORMAL`, and honors the legacy path overrides for
compatibility. In managed mode none of that exists — schema creation,
directories, permissions, backups, and integrity scanning are the
daemon's, and the collector's `$HOME` is invisible to it by unit
hardening rather than by convention.

The desktop reader side consumes the same two stores through the same
contract: `usage.db` (the append-only `usage_log` and `focus_events`
streams) is the collector's to write and the desktop's to read;
`processed.db` (derived tags) belongs to the desktop application and
the collector never touches it.

## See also

- [Overview](overview.md) — session lifecycle and the extension's D-Bus
  contract
- [Configuration](configuration.md) — environment variables, CLI flags,
  resource budgets, state-file permissions
- [Workflows](workflows.md) — testing, debugging, service management
