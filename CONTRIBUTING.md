# Contributing to TimeCraft Wayland Tracker

Code contributions are not currently accepted; suggestions, bug reports, and
comments are welcome. Use the issue forms in this repository to file feedback.

Organization-wide policy (commit conventions, review hygiene, linking rules)
lives in the
[family-timecraft contributing guide](https://github.com/family-timecraft/.github/blob/main/CONTRIBUTING.md);
this file covers only this repository.

## Development environment

- Linux with GNOME 45+ on Wayland for live runs; Python 3 standard library
  and the system `dbus` module only — no pip packages, ever.
- `pytest` for the test suite (headless; no GNOME session required).

## Workflows

```bash
./wayland-usage-tracker.py --dev   # isolated temp DB, stderr logs
python3 -m pytest tests/ -q        # headless test suite
```

Debug tooling (dev stack, live DB tail, headless D-Bus mock) is documented in
[tools/README.md](./tools/README.md); test, debug, service, and style
workflows are in [docs/workflows.md](./docs/workflows.md).

## Maintainer working agreements

In addition to the organization agreements:

- **Zero dependencies:** standard library plus system `dbus` only.
- **Contract-bound:** the D-Bus surface consumed from the GNOME Shell
  extension follows the canonical contract in `gnome-shell-extension-focused-window`
  ([contract reference](https://github.com/family-timecraft/gnome-shell-extension-focused-window/blob/main/docs/dbus-reference.md));
  the persisted `usage_log` shape is the contract with the desktop
  application.
- Architecture and configuration changes are reflected in `docs/` in the
  same change (`docs/overview.md`, `docs/configuration.md`,
  `docs/integration.md`).
- The behavioral domain logic is settled; changes to session lifecycle or
  persistence semantics need tests in `tests/` before they land.
