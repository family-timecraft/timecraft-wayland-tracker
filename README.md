# TimeCraft Wayland Tracker

Unprivileged Linux systemd session-tracking daemon (Usage Capture context).
Polls the GNOME Shell `focused-window-dbus@local` extension over D-Bus,
keeps one active Usage Session per monitor, and persists raw sessions into
`usage.db` (WAL). Tag derivation and enforcement live downstream and are
deliberately out of scope — `usage_log` is the contract.

## Quick start

Requires Ubuntu 24.04+ with GNOME 45+ on Wayland. Python 3 stdlib +
system `dbus` only — no pip packages.

```bash
./wayland-usage-tracker.py --dev        # isolated temp DB, stderr logs
python3 -m pytest tests/ -q             # headless, no GNOME session needed
```

Install as a user service:

```bash
mkdir -p ~/.local/bin ~/.local/share/timecraft-tracker
cp wayland-usage-tracker.py ~/.local/bin/
cp timecraft-tracker.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now timecraft-tracker.service
journalctl --user -u timecraft-tracker -f
```

Legacy path compatibility (old DB location):

```bash
TRACKER_DB_PATH=~/.local/share/wayland-usage/usage.db systemctl --user restart timecraft-tracker
```

## Docs

- [Overview](docs/overview.md) — architecture, session lifecycle, D-Bus contract
- [Configuration](docs/configuration.md) — env vars, CLI flags, resource budgets
- [Workflows](docs/workflows.md) — testing, debugging, service management
- [Desktop integration](docs/integration.md) — storage seam, managed-mode
  contract, heartbeat, per-mode storage

---

## Contributing

Code contributions are not currently accepted; suggestions, bug reports, and
comments are welcome. See the
[organization contributing guide](https://github.com/family-timecraft/.github/blob/main/CONTRIBUTING.md)
and this repository's [CONTRIBUTING.md](./CONTRIBUTING.md).
