"""The shipped user unit's directives: owner-only umask, refused manual stops."""

import configparser
import os

UNIT_FILE = os.path.join(os.path.dirname(__file__), "..", "timecraft-tracker.service")


def unit_service_section():
    # strict=False: systemd allows a directive to repeat (Environment=),
    # configparser does not.
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    parser.optionxform = str  # directive names keep their case
    parser.read(UNIT_FILE)
    return parser["Service"]


def test_unit_sets_owner_only_umask():
    assert unit_service_section().get("UMask") == "0077"


def test_unit_refuses_a_deliberate_stop():
    assert unit_service_section().get("RefuseManualStop") == "yes"
