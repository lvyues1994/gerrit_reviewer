import pytest

from gerrit_reviewer.gerrit.capabilities import capabilities_for, parse_version


@pytest.mark.parametrize(
    ("version", "expected"),
    [
        ("3.12.2", (3, 12, 2)),
        ("3.15.0-rc4-413-g4140b4d506", (3, 15, 0)),
        ("v3.9", (3, 9, 0)),
        ("unknown", None),
        (None, None),
    ],
)
def test_parse_version(version, expected):
    assert parse_version(version) == expected


@pytest.mark.parametrize(
    ("version", "fix", "ai"),
    [
        ("3.9.5", False, False),
        ("3.10.0", True, False),
        ("3.14.1", True, False),
        ("3.15.0", True, True),
        (None, False, False),
    ],
)
def test_capabilities_by_version(version, fix, ai):
    caps = capabilities_for(version)
    assert (caps.fix_suggestions, caps.is_ai) == (fix, ai)


def test_overrides_win_and_unknown_names_fail():
    assert capabilities_for("3.9.0", {"fix_suggestions": True}).fix_suggestions
    assert not capabilities_for("3.15.0", {"is_ai": False}).is_ai
    with pytest.raises(ValueError):
        capabilities_for("3.15.0", {"nope": True})
