import json
import sys
from threading import Event
from types import SimpleNamespace

import numpy as np
import pytest

from autozuma.cli.ace import _next_frame
from autozuma.control.background import BackgroundWindow
from autozuma.control.execution import ExecutionStepType, build_command_execution_plan
from autozuma.core.models import Command, CommandType, Point
from autozuma.runtime.campaign import ADVENTURE, summarize_attempt
from autozuma.runtime.grade import OcrReading
from autozuma.runtime.menu import AdventureMenuParams, AdventureMenuState, run_adventure_menu_frame


def _fake_win32(monkeypatch, process="popcapgame1.exe"):
    sent = []
    process_api = SimpleNamespace(
        GetWindowThreadProcessId=lambda h: (42, 202),
        GetModuleFileNameEx=lambda proc, flags: process,
    )
    gui = SimpleNamespace(
        IsWindow=lambda h: h == 100,
        IsWindowVisible=lambda h: True,
        IsIconic=lambda h: False,
        GetWindowText=lambda h: "Zuma Deluxe",
        GetClientRect=lambda h: (0, 0, 640, 480),
        PostMessage=lambda *args: sent.append(args),
        SendMessageTimeout=lambda *args: sent.append(args),
    )
    api = SimpleNamespace(OpenProcess=lambda *args: SimpleNamespace(Close=lambda: None))
    monkeypatch.setitem(sys.modules, "win32gui", gui)
    monkeypatch.setitem(sys.modules, "win32process", process_api)
    monkeypatch.setitem(sys.modules, "win32api", api)
    monkeypatch.setattr("autozuma.control.background.time.sleep", lambda _: None)
    return sent, gui, process_api


def test_background_shot_swap_and_menu_only_address_bound_window(monkeypatch):
    sent, _, _ = _fake_win32(monkeypatch)
    driver = BackgroundWindow(100)
    driver.left_click(Point(135, 242))
    driver.right_click()
    driver.ui_click(Point(320, 383))
    assert [row[0] for row in sent] == [100] * 8
    assert [row[1] for row in sent] == [0x200, 0x201, 0x202, 0x204, 0x205, 0x200, 0x201, 0x202]
    assert sent[1][3] == (242 << 16) | 135
    plan = build_command_execution_plan(Command(command_type=CommandType.SWAP))
    assert [step.step_type for step in plan.steps] == [ExecutionStepType.RIGHT_CLICK]


def test_window_adapter_cannot_fall_back_to_global_input(monkeypatch):
    _fake_win32(monkeypatch, "other.exe")
    with pytest.raises(RuntimeError):
        BackgroundWindow(100)
    sent, gui, processes = _fake_win32(monkeypatch)
    stop = Event()
    driver = BackgroundWindow(100, stop)
    with pytest.raises(ValueError):
        driver.left_click(Point(641, 100))
    gui.IsIconic = lambda h: True
    with pytest.raises(RuntimeError):
        driver.right_click()
    gui.IsIconic = lambda h: False
    processes.GetWindowThreadProcessId = lambda h: (43, 303)
    with pytest.raises(RuntimeError):
        driver.ui_click(Point(32, 15))
    stop.set()
    with pytest.raises(InterruptedError):
        driver.left_click(Point(10, 20))
    assert sent == []


def test_menu_timeout_skips_click_and_leaves_driver_ready_for_new_observation(monkeypatch):
    sent, gui, _ = _fake_win32(monkeypatch)
    driver = BackgroundWindow(100)
    driver.ui_click(Point(320, 380))
    assert driver.last_ui_press is not None
    sent.clear()
    send = gui.SendMessageTimeout
    gui.error = OSError

    def fail(*args):
        exc = OSError()
        exc.winerror = 1460
        raise exc

    gui.SendMessageTimeout = fail
    driver.ui_click(Point(320, 380))
    assert not sent and driver.last_ui_press is None and driver.ui_timeouts == 1
    gui.SendMessageTimeout = send
    driver.ui_click(Point(80, 80))
    assert [r[1] for r in sent] == [0x200, 0x201, 0x202]
    assert all(r[3] == (80 << 16) | 80 for r in sent)


def test_frame_schedule_recovers_phase_without_replaying_missed_ticks():
    period = 1 / 30
    nominal = due = 0.0
    for index in range(300):
        actual = due + (0.044 if index % 12 == 4 else 0.0)
        nominal, due = _next_frame(nominal, actual, period)
        assert due - actual > 0.02
    assert due == pytest.approx(10.0)
    nominal, due = _next_frame(nominal, 11.0, period)
    assert nominal == due == pytest.approx(11.0 + period)


def test_title_automation_requires_both_anchors():
    frame = np.zeros((480, 640, 3), np.uint8)

    def inspect(second):
        mapping = {(24, 247): "Click here to play", (59, 226): second}
        reader = SimpleNamespace(
            recognize=lambda img, field_name: OcrReading(mapping.get(img.shape[:2], ""), 0.98)
        )
        return run_adventure_menu_frame(
            frame_bgr=frame,
            state=AdventureMenuState(),
            params=AdventureMenuParams(from_title=True),
            current_time=10.0,
            ocr_reader=reader,
        )

    assert not inspect("pause").detected
    assert inspect("DELUXE").command.primary_target == Point(320, 450)


@pytest.mark.parametrize(
    ("anchors", "target"),
    [
        ({(40, 234): "Continue?", (19, 90): "Continue"}, Point(250, 340)),
        ({(41, 232): "Get ready!", (22, 48): "Go"}, Point(323, 184)),
    ],
)
def test_resume_needs_explicit_opt_in_and_both_labels(anchors, target):
    def read(enabled, mapping):
        return run_adventure_menu_frame(
            frame_bgr=np.zeros((480, 640, 3), np.uint8),
            state=AdventureMenuState(),
            params=AdventureMenuParams(from_title=True, resume=enabled),
            current_time=10.0,
            ocr_reader=SimpleNamespace(
                recognize=lambda img, field_name: OcrReading(mapping.get(img.shape[:2], ""), 0.98)
            ),
        ).command.primary_target

    assert read(True, anchors) == target
    assert read(False, anchors) is None
    assert read(True, dict(list(anchors.items())[:1])) is None


def test_campaign_audit_keeps_sequence_misses_and_lost_lives(tmp_path):
    assert len(ADVENTURE) == 76
    assert ADVENTURE[0] == "1-1" and ADVENTURE[-1] == "13-1"
    entries = [
        {"event": "lives", "count": 2, "losses": 0},
        {"event": "lives", "count": 1, "losses": 1},
    ]
    for grade, t in [("1-1", 10), ("1-1", 25), ("1-3", 20)]:
        entries.append(
            {
                "event": "stats",
                "grade": grade,
                "your_time_seconds": t,
                "ace_time_seconds": 25,
                "level": "spiral",
            }
        )
    (tmp_path / "events.jsonl").write_text(
        "\n".join(map(json.dumps, entries)) + '\n{"event":', encoding="utf-8"
    )
    stats = summarize_attempt(tmp_path)
    assert not stats["complete_sequence"] and not stats["ordered_from_1_1"]
    assert stats["observed_life_losses"] == 1
    assert stats["misses"] == ["1-1"]
    assert stats["half_spare"] == 1
    assert "1-2" in stats["missing"]
    assert not stats["closed"]
    assert (tmp_path / "times.csv").is_file()
