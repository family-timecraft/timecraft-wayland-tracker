#!/bin/bash
# Integrated dev launcher: extension check + tracker on custom DB + live DB tail.
# No system-wide install: no sudo, no ~/.local/bin copy, no systemd unit.
# Usage: ./tools/dev-stack.sh [--db-path PATH] [--limit N] [other flags]
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TRACKER="$REPO_ROOT/wayland-usage-tracker.py"
DB_TAIL="$REPO_ROOT/tools/db-tail.py"
MOCK_RUNNER="$REPO_ROOT/tools/dbus-mock-runner.py"
# Sibling repo in the meta-workspace; absent in standalone checkouts.
EXT_SRC_CANDIDATES=(
    "$REPO_ROOT/../gnome-shell-extension-focused-window"
    "$REPO_ROOT/gnome-shell-extension-focused-window"
)
EXT_UUID="focused-window-dbus@local"
EXT_USER_DIR="$HOME/.local/share/gnome-shell/extensions/$EXT_UUID"
PROD_DB="$HOME/.local/share/timecraft-tracker/usage.db"

DB_PATH="/tmp/timecraft-dev/usage.db"
LIMIT=20
POLL_INTERVAL=""
HEARTBEAT_INTERVAL=""
TAIL_INTERVAL="1.0"
TAIL_EVENTS=10
NO_EXTENSION=0
NO_TAIL=0
TRACKER_ONLY=0
TAIL_ONLY=0
NO_WAIT=0
NO_SUBSCRIBE=0
MOCK_MODE=""
MOCK_COUNT=500
MOCK_SEED=0

usage() {
    cat <<'EOF'
Usage: dev-stack.sh [options]

Options:
  --db-path PATH        tracker DB to use (default /tmp/timecraft-dev/usage.db)
                        also exported as TRACKER_DB_PATH for tail/stats
  --limit N             db-tail latest-N rows (default 20)
  --poll-interval N     tracker poll seconds (default: tracker default 2)
  --heartbeat-interval N tracker heartbeat seconds (default: tracker default 0)
  --tail-interval F     db-tail poll seconds (default 1.0)
  --tail-events N       db-tail delta lines kept in view (default 10)
  --no-extension        skip GNOME extension user-install/check
  --mock MODE           seed DB via dbus-mock-runner (scripted|rapid|fuzz), then exit
  --mock-count N        mock event count (default 500)
  --mock-seed N         fuzz seed (default 0)
  --tail-only           only run db-tail on --db-path (no tracker)
  --tracker-only        only run tracker (no tail); implies --no-extension safe to combine
  --no-tail             same as --tracker-only
  --no-wait             tracker: skip D-Bus wait at startup
  --no-subscribe        tracker: poll-only, no signal subscription
  -h, --help            this help
EOF
}

while [ $# -gt 0 ]; do
    case "$1" in
        --db-path) DB_PATH="$2"; shift 2 ;;
        --limit) LIMIT="$2"; shift 2 ;;
        --poll-interval) POLL_INTERVAL="$2"; shift 2 ;;
        --heartbeat-interval) HEARTBEAT_INTERVAL="$2"; shift 2 ;;
        --tail-interval) TAIL_INTERVAL="$2"; shift 2 ;;
        --tail-events) TAIL_EVENTS="$2"; shift 2 ;;
        --no-extension) NO_EXTENSION=1; shift ;;
        --mock) MOCK_MODE="$2"; shift 2 ;;
        --mock-count) MOCK_COUNT="$2"; shift 2 ;;
        --mock-seed) MOCK_SEED="$2"; shift 2 ;;
        --tail-only) TAIL_ONLY=1; shift ;;
        --tracker-only|--no-tail) TRACKER_ONLY=1; shift ;;
        --no-wait) NO_WAIT=1; shift ;;
        --no-subscribe) NO_SUBSCRIBE=1; shift ;;
        -h|--help) usage; exit 0 ;;
        *) echo "Unknown option: $1" >&2; usage >&2; exit 2 ;;
    esac
done

if [ "$TAIL_ONLY" -eq 1 ] && [ "$TRACKER_ONLY" -eq 1 ]; then
    echo "error: --tail-only and --tracker-only are mutually exclusive" >&2
    exit 2
fi
case "$MOCK_MODE" in
    ""|scripted|rapid|fuzz) ;;
    *) echo "error: --mock must be scripted|rapid|fuzz" >&2; exit 2 ;;
esac

export TRACKER_DB_PATH="$DB_PATH"
echo "dev-stack: db=$DB_PATH (TRACKER_DB_PATH exported)"
if [ "$DB_PATH" = "$PROD_DB" ]; then
    echo "warning: DEV DB equals production DB ($PROD_DB); use --db-path /tmp/... to isolate" >&2
fi
mkdir -p "$(dirname "$DB_PATH")"

# --- Mock seed mode: headless, no GNOME needed ---
if [ -n "$MOCK_MODE" ]; then
    # shellcheck disable=SC2086
    exec python3 "$MOCK_RUNNER" --mode "$MOCK_MODE" --count "$MOCK_COUNT" \
        --seed "$MOCK_SEED" --db-path "$DB_PATH"
fi

# --- Extension user-local check (best-effort, never fatal) ---
maybe_extension() {
    if [ "$NO_EXTENSION" -eq 1 ] || [ "$TAIL_ONLY" -eq 1 ]; then
        return 0
    fi
    local src=""
    local cand
    for cand in "${EXT_SRC_CANDIDATES[@]}"; do
        if [ -f "$cand/extension.js" ] && [ -f "$cand/metadata.json" ]; then
            src="$cand"
            break
        fi
    done
    if [ -z "$src" ]; then
        echo "dev-stack: extension source not found; skipping install check" >&2
    else
        mkdir -p "$EXT_USER_DIR"
        cp -f "$src/extension.js" "$src/metadata.json" "$EXT_USER_DIR/"
        echo "dev-stack: extension synced to $EXT_USER_DIR (user install, no root)"
        if command -v gnome-extensions >/dev/null 2>&1; then
            gnome-extensions enable "$EXT_UUID" >/dev/null 2>&1 || \
                echo "dev-stack: gnome-extensions enable failed (enable manually)" >&2
        fi
    fi
    if command -v gdbus >/dev/null 2>&1; then
        if gdbus call --session --dest "org.gnome.Shell.Extensions.FocusedWindow" \
            --object-path /org/gnome/Shell/Extensions/FocusedWindow \
            --method org.gnome.Shell.Extensions.FocusedWindow.Get \
            >/dev/null 2>&1; then
            echo "dev-stack: extension D-Bus Get() OK"
        else
            echo "dev-stack: extension D-Bus not answering (log out/in on Wayland, or use --no-wait/--mock)" >&2
        fi
    fi
}

# --- Tail-only mode ---
if [ "$TAIL_ONLY" -eq 1 ]; then
    exec python3 "$DB_TAIL" --db-path "$DB_PATH" --limit "$LIMIT" --interval "$TAIL_INTERVAL" \
        --events "$TAIL_EVENTS"
fi

maybe_extension

# --- Build tracker args on the custom DB ---
TRACKER_ARGS=(--db-path "$DB_PATH")
if [ -n "$POLL_INTERVAL" ]; then TRACKER_ARGS+=(--poll-interval "$POLL_INTERVAL"); fi
if [ -n "$HEARTBEAT_INTERVAL" ]; then TRACKER_ARGS+=(--heartbeat-interval "$HEARTBEAT_INTERVAL"); fi
if [ "$NO_WAIT" -eq 1 ]; then TRACKER_ARGS+=(--no-wait); fi
if [ "$NO_SUBSCRIBE" -eq 1 ]; then TRACKER_ARGS+=(--no-subscribe); fi

if [ "$TRACKER_ONLY" -eq 1 ]; then
    echo "dev-stack: starting tracker only: python3 $TRACKER ${TRACKER_ARGS[*]}"
    exec python3 "$TRACKER" "${TRACKER_ARGS[@]}"
fi

# --- Default: tracker (background) + tail (foreground), joint cleanup ---
echo "dev-stack: starting tracker: python3 $TRACKER ${TRACKER_ARGS[*]}"
python3 "$TRACKER" "${TRACKER_ARGS[@]}" &
TRACKER_PID=$!

cleanup() {
    echo "dev-stack: stopping (tracker pid $TRACKER_PID)..."
    kill -TERM "$TRACKER_PID" 2>/dev/null || true
    wait "$TRACKER_PID" 2>/dev/null || true
}
trap cleanup EXIT INT TERM

# Give the tracker a moment to init_db() so tail finds the table.
sleep 1
echo "dev-stack: tailing latest $LIMIT rows (Ctrl-C stops both)"
python3 "$DB_TAIL" --db-path "$DB_PATH" --limit "$LIMIT" --interval "$TAIL_INTERVAL" \
    --events "$TAIL_EVENTS" || true
# tail exit (or Ctrl-C) triggers cleanup trap which stops the tracker.
