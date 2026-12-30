import json

import cv2
import numpy as np
import pytest

from autozuma.cli.replay import client_frame
from autozuma.core.models import (
    LauncherTemplate,
    LauncherTemplateSet,
    Point,
    TrackControlPoint,
)
from autozuma.runtime.hud import (
    LifeTracker,
    PlayfieldEvidence,
    meter_full,
    playfield_visible,
    read_lives,
)
from autozuma.runtime.metrics import FrameMetrics
from autozuma.topology.geometry import build_track_geometry
from autozuma.vision.colors import classify_entity_color, classify_track_colors
from autozuma.vision.entities import _prepare_projection, _TrackKey
from autozuma.vision.launcher_state import detect_launcher_state


def test_tunnel_ends_at_flagged_point_and_preserves_first_visible_segment():
    control = tuple(TrackControlPoint(x * 100, 80, int(x == 2)) for x in range(4))
    track = build_track_geometry(0, control, samples_per_segment=10)
    assert track.visibility_region_ids == (0,) * 10 + (-1,) * 10 + (1,) * 10


def test_grid_matches_exhaustive_search_at_edges_crossings_and_tunnels():
    points = ((-3, 1), (93, 93), (47, 92), (47, 2), (8, 85), (120, 1))
    control = tuple(TrackControlPoint(x, y, int(i == 2)) for i, (x, y) in enumerate(points))
    track = build_track_geometry(0, control, samples_per_segment=50)
    proj = _prepare_projection(_TrackKey(track), (94, 100), 15)
    peaks = np.indices((94, 100))[::-1].reshape(2, -1).T.astype(np.float32)
    for radius in [12, 18, 28]:
        kept, chosen = proj.nearest(peaks, radius)
        d, indices = cv2.batchDistance(
            peaks, proj.visible_points, cv2.CV_32F, normType=cv2.NORM_L2SQR, K=1
        )
        assert np.array_equal(kept, np.flatnonzero(d[:, 0] <= radius**2))
        assert np.array_equal(chosen, proj.indices[indices[kept, 0]])


def test_batched_color_votes_agree_with_individual_samples_including_clipped_disks():
    rng = np.random.default_rng(83)
    image = rng.integers(0, 256, (121, 181, 3), dtype=np.uint8)
    for i, color in enumerate([(0, 0, 210), (0, 220, 220), (200, 90, 200), (210, 190, 210)]):
        cv2.circle(image, (i * 42 + 18, 55), 22, color, -1)
    centers = [(x, y) for x in range(0, 181, 6) for y in range(0, 121, 6)]
    expected = [
        classify_entity_color(
            image,
            x,
            y,
            radius=13,
            min_valid_fraction=0.25,
            min_dominant_fraction=0.5,
            reject_score_text=True,
        )
        for x, y in centers
    ]
    assert classify_track_colors(image, centers) == expected


def test_bright_highlight_on_loaded_purple_is_not_a_white_round():
    frame = np.zeros((120, 120, 3), np.uint8)
    mask = np.zeros((40, 40), np.uint8)
    mask[:5, :5] = 255
    template = LauncherTemplate(0, np.zeros_like(mask), mask, mask)
    templates = LauncherTemplateSet(20, 5, {0: template})
    cv2.circle(frame, (60, 88), 13, (190, 50, 190), -1)
    cv2.circle(frame, (60, 82), 4, (245, 240, 245), -1)
    assert classify_entity_color(frame, 60, 82, radius=4) == "white"
    assert detect_launcher_state(frame, Point(60, 60), templates).current_ball == "purple"


def test_hud_distinguishes_gameplay_pause_title_and_temple():
    f = np.zeros((480, 640, 3), np.uint8)
    f[5:18, 545:580] = (12, 175, 235)
    assert playfield_visible(f)
    assert not playfield_visible(f // 2)
    f[270:360, 242:598] = (49, 0, 0)
    assert not playfield_visible(f)
    f[270:360, 242:598] = 0
    f[5:18, 545:615] = (12, 175, 235)
    assert not playfield_visible(f)
    assert meter_full(f) is None
    f[6:14, 414:466] = (20, 150, 235)
    assert meter_full(f) is False
    f[6:14, 414:466] = (140, 235, 20)
    assert meter_full(f) is True


def test_lives_are_json_safe_and_single_bad_reading_does_not_count_as_death():
    f = np.zeros((26, 115, 3), np.uint8)
    assert read_lives(f) is None
    for x in (28, 54, 80):
        f[6:15, x : x + 12, 1] = 200
    assert json.dumps(read_lives(f)) == "3"
    tracker = LifeTracker()
    changes = [tracker.confirmed for x in [3, 3, 1, None, 4, 4, 3, 3] if tracker.observe(x)]
    assert changes == [3, 4, 3]
    assert tracker.losses == 1


def test_flash_and_rescue_have_bounded_memory():
    evidence, full, danger = PlayfieldEvidence().update(now=4, full=True, danger=True)
    assert full and not danger
    evidence, full, danger = evidence.update(now=4.04, full=False, danger=True)
    assert full and danger
    evidence, full, danger = evidence.update(now=4.35, full=False, danger=True)
    assert full and not danger
    _, full, danger = evidence.update(now=4.50, full=False, danger=False)
    assert not full and not danger


def test_replay_requires_explicit_capture_bounds_for_window_borders():
    frame = np.zeros((504, 640, 3), dtype=np.uint8)
    with pytest.raises(ValueError):
        client_frame(frame, None)
    with pytest.raises(ValueError):
        client_frame(frame, (0, 25, 640, 480))
    assert client_frame(frame, (2, 25, 636, 479)).shape == (480, 640, 3)


def test_frame_rate_excludes_menu_but_not_a_slow_gameplay_frame():
    m = FrameMetrics()
    m.observe(0.0, 12, playing=True)
    m.observe(0.04, 40, playing=True)
    m.observe(0.08, 400, playing=False)
    m.observe(1.0, 10, playing=True)
    result = m.summary(30)
    assert result["fps"] == 25
    assert result["half_budget_pct"] == pytest.approx(66.67)
    assert result["within_budget_pct"] == pytest.approx(66.67)


@pytest.mark.parametrize(
    ("digits", "expected"),
    [
        ("594111100594", "1-1"),
        ("5940594111100594", "11-1"),
        ("594059411120024549992", "11-4"),
        ("5940257A75111201366631", "12-7"),
        ("59411100008", None),
    ],
)
def test_level_profile_preserves_repeated_ones_and_rejects_partial_labels(digits, expected):
    from autozuma.runtime.hud import read_level_label

    frame = np.zeros((480, 640, 3), np.uint8)
    for x, count in enumerate("299A2358755541299A2200000" + digits, start=174):
        frame[5 : 5 + int(count, 16), x] = (0, 198, 220)
    assert read_level_label(frame) == expected
    assert read_level_label(frame // 2) == expected
    assert read_level_label(np.zeros_like(frame)) is None
