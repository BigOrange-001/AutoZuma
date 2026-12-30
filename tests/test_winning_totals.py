import json

import numpy as np
import pytest

from autozuma.runtime.campaign import ADVENTURE, summarize_attempt
from autozuma.runtime.totals import WinningTotals, read_winning_totals, verify_clock
from autozuma.vision.image_io import read_bgr_image, write_bgr_image


def _panel(time="42:05"):
    # Native column heights, rendered synthetically without game assets.
    glyphs = {
        "4": [1, 3, 5, 6, 5, 5, 11, 11, 11, 2],
        "2": [3, 4, 5, 7, 9, 11, 8, 5, 1],
        ":": [6, 6, 4],
        "0": [5, 8, 10, 6, 5, 4, 4, 6, 6, 10, 8, 5],
        "5": [2, 8, 8, 9, 9, 8, 5],
        "1": [9, 11, 4],
        "6": [5, 8, 10, 8, 7, 6, 7, 7, 4],
    }
    frame = np.zeros((480, 640, 3), np.uint8)
    for row, fields in enumerate(((time, "4"), ("2", "5"), ("1", "6"))):
        y = 232 + 19 * row
        for x, value in zip((257, 477), fields, strict=True):
            for digit in value:
                for height in glyphs[digit]:
                    frame[y : y + height, x] = (0, 160, 250)
                    x += 1
                x += 2
    return frame


def _stages():
    return [
        {
            "event": "stats",
            "level": "sample",
            "grade": grade,
            "your_time_seconds": 33,
            "ace_time_seconds": 60,
            "gaps": 4 if i == 0 else 0,
            "combos": 2 if i == 1 else 0,
            "max_chain": 5,
            "coins": 1 if i == 2 else 0,
            "max_combo": 6,
        }
        for i, grade in enumerate(ADVENTURE)
    ]


def test_winning_totals_need_complete_undamaged_panel():
    frame = _panel()
    assert read_winning_totals(frame) == WinningTotals(2525, 4, 2, 5, 1, 6)
    assert read_winning_totals(frame[:450]) is None
    assert read_winning_totals(_panel("42:65")) is None
    assert read_winning_totals(_panel("4205")) is None
    frame[270:, 475:] = 0
    assert read_winning_totals(frame) is None


def test_clock_requires_two_captures_and_agreement_with_all_stages(tmp_path):
    root = tmp_path / "结算复核"
    root.mkdir()
    first = root / "ending1.png"
    frame = _panel()
    write_bgr_image(first, frame)
    np.testing.assert_array_equal(read_bgr_image(first), frame)
    (root / "ending2.png").write_bytes(b"")
    rows = _stages()
    assert verify_clock(root, rows) is None
    write_bgr_image(root / "ending3.png", frame)
    assert verify_clock(root, rows) == 2525
    for field in ("coins", "gaps", "combos", "max_chain", "max_combo", "your_time_seconds"):
        changed = [dict(rows[0], **{field: 99}), *rows[1:]]
        assert verify_clock(root, changed) is None
    with pytest.raises(OSError):
        write_bgr_image(root / "missing" / "sample.png", frame)


def test_report_keeps_truncated_stage_sum_separate_from_final_clock(tmp_path):
    for i in range(2):
        write_bgr_image(tmp_path / f"ending{i}.png", _panel())
    rows = _stages()
    for resume in (True, False):
        log = [{"event": "start", "resume": resume}, *rows, {"event": "finish"}]
        (tmp_path / "events.jsonl").write_text("\n".join(map(json.dumps, log)), encoding="utf-8")
        result = summarize_attempt(tmp_path)
        assert result["total_seconds"] == 2508
        assert result["winning_time_seconds"] == (None if resume else 2525)
