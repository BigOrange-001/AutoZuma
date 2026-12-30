"""Regression cases for the fast native-resolution perception path."""

from dataclasses import replace

import cv2
import numpy as np
import pytest

from autozuma.assets.registry import load_asset_registry
from autozuma.core.models import (
    BallEntity,
    LauncherTemplate,
    LauncherTemplateSet,
    Point,
    TrackGeometry,
)
from autozuma.runtime.static_runtime import StaticRuntimeFrameParams, _update_active_coins
from autozuma.strategy.action_updates import CommandOutcomeState
from autozuma.vision.bursts import has_burst_texture, remove_burst_textures
from autozuma.vision.coins import (
    CoinTrackerState,
    CoinTrackingParams,
    update_active_coins_from_frame,
)
from autozuma.vision.colors import COLOR_PROFILES_BGR, UNKNOWN_COLOR, classify_entity_color
from autozuma.vision.entities import (
    _find_distance_transform_peaks,
    _track_peaks,
    detect_level_entities,
    detect_track_entities,
    locate_level_entities,
)
from autozuma.vision.image_io import match_background
from autozuma.vision.launcher_state import accuracy_beam_visible, detect_launcher_state
from autozuma.vision.level_recognition import detect_static_level
from autozuma.vision.powerups import detect_powerups
from autozuma.vision.roi import extract_game_roi
from autozuma.vision.world_state import detect_static_world_state_from_roi


@pytest.mark.parametrize(("size", "threshold"), [(7, 9.5), (11, 3.5)])
def test_foreground_crop_preserves_full_frame_peaks_at_each_border(size, threshold):
    mask = np.zeros((140, 190), dtype=np.uint8)
    for center in [None, (86, 72), (0, 72), (181, 0), (80, 139), (189, 132)]:
        if center:
            cv2.circle(mask, center, 17, 255, -1)
        closed = cv2.morphologyEx(
            mask, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (size, size))
        )
        opened = cv2.morphologyEx(
            closed, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3))
        )
        expected = _find_distance_transform_peaks(opened, threshold)
        np.testing.assert_array_equal(_track_peaks(mask, size, threshold), expected)


def test_reload_retains_positions_and_colors_without_matching_powerups(monkeypatch):
    level = load_asset_registry().levels["overunder"]
    frame = level.background.bgr.copy()
    track = level.geometry.tracks[0]
    for p in track.points[::130]:
        cv2.circle(frame, (round(p.x), round(p.y)), 15, COLOR_PROFILES_BGR["red"][0], -1)
    calls = []
    monkeypatch.setattr(
        "autozuma.vision.entities.detect_powerups",
        lambda frame, balls: calls.append(len(balls)) or {},
    )
    templates = LauncherTemplateSet(search_radius=5, step_degrees=5, templates={})
    tracking = detect_static_world_state_from_roi(frame, level, templates, tracking_only=True)
    assert tracking.entities and not calls
    assert detect_static_world_state_from_roi(frame, level, templates) == tracking
    assert calls == [len(tracking.entities)]


def test_native_track_entry_rejects_rail_centers_without_moving_partial_balls(monkeypatch):
    level = load_asset_registry().levels["spiral"]
    frame = level.background.bgr.copy()
    rail = [(0, 110), (639, 61), (523, 0), (508, 22), (130, 479)]
    playable = [(12, 115), (624, 61), (316, 30), (126, 464)]
    points = tuple(
        BallEntity(x, y, 0, i, "white") for i, (x, y) in enumerate(rail + playable)
    )
    monkeypatch.setattr("autozuma.vision.entities.detect_track_entities", lambda **kw: points)
    assert locate_level_entities(frame, level) == points[len(rail) :]


def test_batch_burst_filter_agrees_at_tile_and_image_boundaries():
    frame = np.zeros((120, 100, 3), np.uint8)
    balls = [
        BallEntity(x, y, 0, i, "red")
        for i, (x, y) in enumerate([(0, 30), (29, 12), (29, 35), (29, 58), (99, 119)])
    ]
    frame[26:46:3, 20:39:3] = 255
    frame[47, 19:39:2] = 255
    single = tuple(e for e in balls if not has_burst_texture(frame, e.x, e.y))
    assert single == (balls[0], balls[1], balls[3], balls[4])
    assert remove_burst_textures(frame, balls) == single
    assert remove_burst_textures(frame, []) == ()


def test_accuracy_beam_requires_cyan_light_along_the_observed_barrel():
    frame = np.zeros((480, 640, 3), np.uint8)
    pivot = Point(320, 240)
    cyan = (144, 139, 10)
    cv2.circle(frame, (393, 240), 8, cyan, -1)
    assert not accuracy_beam_visible(frame, pivot, np.pi / 2)
    cv2.line(frame, (370, 240), (488, 240), cyan, 12)
    assert accuracy_beam_visible(frame, pivot, np.pi / 2)
    assert not accuracy_beam_visible(frame, pivot, 0)
    assert not accuracy_beam_visible(frame, Point(610, 240), np.pi / 2)


def test_white_highlights_need_a_stronger_peak_before_removal():
    frame = np.full((60, 60, 3), 170, dtype=np.uint8)
    white = BallEntity(30, 30, 0, 10, "white")
    frame[22:39:5, 22:39:5] = 210
    assert not has_burst_texture(frame, 30, 30, "white")
    assert remove_burst_textures(frame, [white]) == (white,)
    frame[27, 27] = 255
    assert has_burst_texture(frame, 30, 30, "white")
    assert remove_burst_textures(frame, [white]) == ()


def test_space_tracks_lower_bend_and_ignores_decorative_frame():
    level = load_asset_registry().levels["space"]
    track = level.geometry.tracks[0]
    points = np.array([(p.x, p.y) for p in track.points])
    # Observed native centers along the outer bend, including both edges.
    centers = [(26, 289), (36, 400), (94, 449), (155, 432), (254, 383), (610, 420)]
    for center in centers:
        assert np.linalg.norm(points - center, axis=1).min() < 5.0

    frame = np.full((480, 640, 3), (51, 0, 36), dtype=np.uint8)
    frame[:31] = frame[467:] = 200
    frame[:, :12] = frame[:, 628:] = 200
    assert not detect_level_entities(frame, level)
    for center in centers:
        cv2.circle(frame, center, 15, COLOR_PROFILES_BGR["yellow"][0], -1)
    balls = detect_level_entities(frame, level)
    assert len(balls) == len(centers)
    for ball, (x, y) in zip(balls, centers, strict=True):
        assert ball.color == "yellow"
        assert abs(ball.x - x) <= 2 and abs(ball.y - y) <= 2


def test_dense_board_keeps_map_when_exposed_scenery_matches_across_quadrants():
    registry = load_asset_registry()
    level = registry.levels["overunder"]
    frame = level.background.bgr.copy()
    rng = np.random.default_rng(79)
    occluded = rng.random(frame.shape[:2]) < 0.57
    obscured = rng.integers(0, 2, size=frame.shape[:2], dtype=np.uint8) * 255
    frame[occluded] = obscured[occluded, None]
    score, _ = match_background(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY), level.background.gray)
    assert score < 0.22
    assert detect_static_level(frame, registry).level_id == level.level_id
    assert extract_game_roi(frame, level).confidence > 0.30
    frame[240:] = obscured[240:, :, None]
    assert detect_static_level(frame, registry) is None


@pytest.mark.parametrize(
    ("color", "height", "visible"),
    [((20, 190, 255), 18, True), ((255, 255, 255), 18, False), ((20, 190, 255), 8, False)],
)
def test_gold_check_for_early_coin_shots(color, height, visible):
    frame = np.zeros((80, 80, 3), np.uint8)
    frame[32 : 32 + height, 35:45] = color
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    state = CoinTrackerState()
    for now in (0.0, 0.10, 0.20):
        update = update_active_coins_from_frame(
            gray,
            np.zeros_like(gray),
            (Point(40, 40),),
            state,
            now,
            tracking_params=CoinTrackingParams(min_active_lifetime=0.18),
            verify_gold_bgr=frame,
        )
        assert bool(update.active_coins) == (visible and now > 0.18)
        state = update.state


def test_speedrun_admits_late_coin_but_leaves_time_for_flight():
    level = load_asset_registry().levels["spiral"]
    point = level.topology.treasure_points[0]
    x, y = int(point.x), int(point.y)
    frame = level.background.bgr.copy()
    frame[y - 12 : y + 12, x - 12 : x + 12] = (5, 205, 255)
    state = CommandOutcomeState()
    for time in (0, 8.5, 9.25):
        update = _update_active_coins(
            roi_frame_bgr=frame,
            level=level,
            state=state,
            current_time=time,
            params=StaticRuntimeFrameParams({"speedrun": 1}),
        )
        assert (point in update.active_coins) == (time == 8.5)
        state = replace(state, coin_tracker=update.state)


def test_native_background_correlation_matches_opencv_and_handles_flat_regions():
    rng = np.random.default_rng(12)
    base = rng.integers(0, 256, (80, 120), dtype=np.uint8)
    noisy = base.copy()
    noisy[20:30] = 83
    flat = np.full_like(base, 32)
    for frame, template in ((noisy, base), (255 - base, base), (base, flat), (flat, base)):
        score, position = match_background(frame, template)
        expected = cv2.matchTemplate(frame, template, cv2.TM_CCOEFF_NORMED)
        assert score == pytest.approx(float(expected[0, 0]), abs=1e-5)
        assert position == (0, 0)

    _, position = match_background(base, base[15:44, 43:74])
    assert position == (43, 15)


def test_isoluminant_balls_survive_channel_difference_and_projection_cache():
    red = COLOR_PROFILES_BGR["red"][0]
    gray = int(cv2.cvtColor(np.uint8([[red]]), cv2.COLOR_BGR2GRAY)[0, 0])
    bg = np.full((100, 150, 3), gray, dtype=np.uint8)
    frame = bg.copy()
    cv2.circle(frame, (43, 50), 14, red, -1)
    cv2.circle(frame, (92, 50), 14, red, -1)
    points = tuple(Point(x=x, y=50) for x in range(150))
    arc = tuple(float(i) for i in range(150))
    visible = TrackGeometry(0, points, arc)
    hidden = TrackGeometry(0, points, arc, visibility_region_ids=(-1,) * len(points))
    for track in (visible, hidden, visible):
        found = detect_track_entities(frame, bg, track)
        assert [e.color for e in found] == (["red", "red"] if track is visible else [])


def test_during_reload_and_zoom_do_not_report_a_loaded_projectile():
    frame = np.zeros((120, 120, 3), dtype=np.uint8)
    pivot = Point(60, 60)
    gray = np.zeros((20, 20), dtype=np.uint8)
    mask = np.full_like(gray, 255)
    template = LauncherTemplate(angle_degrees=0, gray=gray, match_mask=mask, sub_mask=gray)
    templates = LauncherTemplateSet(search_radius=10, step_degrees=5, templates={0: template})

    # The front of the old ball still intersects the sampling disk.
    cv2.circle(frame, (60, 99), 13, COLOR_PROFILES_BGR["yellow"][0], -1)
    state = detect_launcher_state(frame, pivot, templates)
    assert state.confidence == 1.0
    assert state.current_ball == UNKNOWN_COLOR

    cv2.circle(frame, (60, 88), 13, COLOR_PROFILES_BGR["green"][0], -1)
    cv2.circle(frame, (60, 35), 8, COLOR_PROFILES_BGR["white"][0], -1)
    frame[50:70, 50:70] = 55
    state = detect_launcher_state(frame, pivot, templates)
    assert state.current_ball == state.next_ball == UNKNOWN_COLOR
    assert state.angle_degrees is None


def test_sparse_yellow_score_text_on_the_track_is_not_a_marble():
    frame = np.zeros((60, 60, 3), dtype=np.uint8)
    for x in (21, 28, 35):
        frame[22:39, x : x + 3] = COLOR_PROFILES_BGR["yellow"][0]
    assert classify_entity_color(frame, 30, 30, radius=13) == "yellow"
    assert classify_entity_color(frame, 30, 30, radius=13, reject_score_text=True) == UNKNOWN_COLOR


def test_powerup_icons_match_with_center_jitter_without_leaking_across_tiles():
    img = np.zeros((74, 280, 3), np.uint8)
    bright, dark = (100, 175, 250), (5, 10, 20)
    for x in (30, 80, 130, 180, 230):
        cv2.circle(img, (x, 35), 15, bright, -1)
    cv2.circle(img, (30, 35), 7, dark, -1)
    cv2.circle(img, (80, 35), 9, dark, 3)
    cv2.circle(img, (80, 35), 3, dark, -1)
    cv2.circle(img, (130, 35), 12, dark, -1)
    for x in (124, 133):
        cv2.rectangle(img, (x, 28), (x + 3, 42), bright, -1)
    cv2.line(img, (169, 35), (183, 35), dark, 3)
    cv2.line(img, (178, 26), (191, 35), dark, 3)
    cv2.line(img, (178, 44), (191, 35), dark, 3)
    centers = (10, 32, 79, 131, 178, 230)
    balls = [BallEntity(x, 35, 0, i, "yellow") for i, x in enumerate(centers)]
    assert detect_powerups(img, balls) == {1: "bomb", 2: "accuracy", 3: "slow", 4: "reverse"}
    assert detect_powerups(img, [BallEntity(30, 35, 0, 0, UNKNOWN_COLOR)]) == {}
    assert detect_powerups(np.zeros_like(img), balls) == {}


def test_fading_space_palette_can_only_extend_an_established_final_level():
    from autozuma.vision.space_level import detect_space_level

    hsv = np.zeros((480, 640, 3), np.uint8)
    hsv[45:460, 18:340] = (145, 210, 42)
    hsv[45:460, 18:152] = (145, 210, 100)
    frame = cv2.cvtColor(hsv, cv2.COLOR_HSV2BGR)
    assert detect_space_level(frame) is None
    assert detect_space_level(frame, verified_final=True).level_id == "space"
    assert detect_space_level(frame // 3, verified_final=True) is None
    for level in load_asset_registry().levels.values():
        if level.background is not None:
            assert detect_space_level(level.background.bgr, verified_final=True) is None
