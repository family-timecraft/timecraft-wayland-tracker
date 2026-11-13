"""Owner-only state creation for the collector's databases and logs.

The collector holds the family's application-usage history, so the
database, its WAL sidecars, and the log must never be readable by another
local account — whatever umask the process inherited, and including files
written before owner-only creation existed.
"""

import logging
import os
import stat
from contextlib import contextmanager


def mode(path):
    return stat.S_IMODE(os.stat(path).st_mode)


@contextmanager
def fixed_umask(mask):
    previous = os.umask(mask)
    try:
        yield
    finally:
        os.umask(previous)


# ── Creation modes ──────────────────────────────────────────────────────


def test_fresh_state_is_owner_only_under_a_permissive_umask(tmp_path, tracker_module):
    # 022 is the usual desktop default: without explicit modes the database
    # and its directory would be world-readable.
    with fixed_umask(0o022):
        db = tmp_path / "state" / "usage.db"
        tracker_module.init_db(str(db))

    assert mode(tmp_path / "state") == 0o700
    assert mode(db) == 0o600


def test_setup_logging_creates_an_owner_only_log(tmp_path, tracker_module):
    log = tmp_path / "logs" / "tracker.log"
    root = logging.getLogger()
    before = root.handlers[:]
    try:
        with fixed_umask(0o022):
            tracker_module.setup_logging(str(log), dev_mode=False)
        assert mode(log.parent) == 0o700
        assert mode(log) == 0o600
    finally:
        # basicConfig may have attached a file handler; take it back out so
        # the rest of the suite keeps its own logging setup.
        for handler in root.handlers[:]:
            if handler not in before:
                root.removeHandler(handler)
                handler.close()


# ── Tightening pre-existing files ───────────────────────────────────────


def test_open_db_tightens_a_legacy_world_readable_database(tmp_path, tracker_module):
    db = tmp_path / "usage.db"
    tracker_module.init_db(str(db))
    os.chmod(db, 0o644)  # state written before owner-only creation

    conn = tracker_module.open_db(str(db))
    conn.close()

    assert mode(db) == 0o600


def test_tighten_never_touches_symlinks_or_missing_files(tmp_path, tracker_module):
    regular = tmp_path / "regular"
    regular.write_text("data")
    os.chmod(regular, 0o644)
    target = tmp_path / "target"
    target.write_text("data")
    os.chmod(target, 0o644)
    link = tmp_path / "link"
    link.symlink_to(target)

    tracker_module.tighten_private_file(str(regular))
    tracker_module.tighten_private_file(str(link))
    tracker_module.tighten_private_file(str(tmp_path / "missing"))

    assert mode(regular) == 0o600
    assert mode(target) == 0o644  # the symlink was never followed


def test_ensure_private_dir_leaves_existing_directories_alone(tmp_path, tracker_module):
    existing = tmp_path / "shared"
    existing.mkdir(mode=0o755)
    os.chmod(existing, 0o755)

    tracker_module.ensure_private_dir(str(existing))

    assert mode(existing) == 0o755  # only directories it creates get 0700
