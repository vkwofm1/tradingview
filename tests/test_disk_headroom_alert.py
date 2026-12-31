import importlib
import json
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
alert = importlib.import_module("disk_headroom_alert")


def space(free, inodes=0.13):
    return {"free": int(free * alert.GIB), "total": 399 * alert.GIB, "inode_ratio": inodes}


@pytest.fixture
def harness(monkeypatch, tmp_path):
    sent = []
    current = {}
    monkeypatch.setattr(alert, "usage", lambda: current["state"])
    monkeypatch.setattr(alert, "notify", sent.append)

    def tick(state, now):
        current["state"] = state
        return alert.run(tmp_path / "state.json", now)

    return tick, sent, tmp_path / "state.json"


@pytest.mark.parametrize("free,inodes,previous,expected", [
    (50, .13, 0, 0), (40, .13, 0, 0), (39.9, .13, 0, 1), (27.9, .13, 0, 2),
    (44, .13, 1, 1), (45, .13, 1, 0), (32, .13, 2, 2), (33, .13, 2, 1), (60, .13, 2, 0),
    (100, .86, 0, 1), (100, .94, 0, 2), (100, .84, 1, 1), (100, .82, 1, 0),
])
def test_levels_rise_immediately_and_fall_with_margin(free, inodes, previous, expected):
    assert alert.next_level(space(free, inodes), previous) == expected


def test_alerts_once_per_level_then_reminds(harness):
    tick, sent, _ = harness
    assert tick(space(50), 1000) == 0
    assert sent == []
    tick(space(39), 1120)
    tick(space(39), 1240)
    assert len(sent) == 1 and "주의" in sent[0]
    tick(space(20), 1360)
    assert len(sent) == 2 and "긴급" in sent[1]
    tick(space(20), 1360 + alert.REMINDER_SECONDS)
    assert len(sent) == 3
    tick(space(80), 1500 + alert.REMINDER_SECONDS)
    assert len(sent) == 3
    tick(space(39), 1620 + alert.REMINDER_SECONDS)
    assert len(sent) == 4


def test_failed_delivery_retries_without_leaking_the_error(harness, monkeypatch, capsys):
    tick, sent, state_path = harness

    def broken(_):
        raise RuntimeError("https://hooks.slack.com/services/SECRET")

    monkeypatch.setattr(alert, "notify", broken)
    assert tick(space(20), 1000) == 1
    assert "SECRET" not in capsys.readouterr().out
    assert json.loads(state_path.read_text())["level"] == "ok"
    monkeypatch.setattr(alert, "notify", sent.append)
    assert tick(space(20), 1120) == 0
    assert len(sent) == 1


def test_unwritable_state_never_sends_repeatedly(harness, monkeypatch):
    tick, sent, _ = harness

    def full(*_):
        raise OSError("no space")

    monkeypatch.setattr(alert, "save", full)
    for now in (1000, 1030):
        with pytest.raises(OSError):
            tick(space(20), now)
    assert sent == []


@pytest.mark.parametrize("content", ["", "[]", '{"level":"unknown","notified_at":0}', '{"level":"warning"}'])
def test_corrupt_state_still_alerts(harness, content):
    tick, sent, state_path = harness
    state_path.write_text(content)
    assert tick(space(39), 1000) == 0
    assert len(sent) == 1
    assert json.loads(state_path.read_text())["level"] == "warning"


def test_clock_moved_backwards_does_not_silence_reminders(harness):
    tick, sent, _ = harness
    tick(space(39), 10_000)
    tick(space(39), 5_000)
    assert len(sent) == 2


def test_usage_reads_the_real_filesystem():
    state = alert.usage()
    assert 0 < state["free"] < state["total"]
    assert 0 <= state["inode_ratio"] <= 1
