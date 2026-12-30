from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest

from autozuma.core.models import (
    BallEntity,
    CommandType,
    GameRoiResult,
    LauncherState,
    LevelGeometry,
    LevelRuntimeAssets,
    LevelTopology,
    Point,
    TargetCandidate,
    TrackGeometry,
    WorldState,
)
from autozuma.decision.static_frame import (
    StatefulStaticFrameDecisionParams,
    StaticFrameDecisionParams,
    decide_stateful_static_frame_from_world,
    decide_static_frame_from_world,
)
from autozuma.strategy.action_updates import CommandOutcomeParams, CommandOutcomeState
from autozuma.strategy.chain import cascade
from autozuma.strategy.impact import trace_shots, unobstructed_exit
from autozuma.strategy.motion import (
    Flight,
    contact_delay,
    exclude_bursts,
    exclude_projectiles,
    observe_motion,
    project_ball,
)
from autozuma.strategy.targets import TargetScoringParams, score_basic_targets
from autozuma.vision.clusters import build_topological_clusters

ROI = GameRoiResult(np.zeros((480, 640, 3), np.uint8), Point(0, 0), 1.0)
SPEED = StaticFrameDecisionParams(speedrun=True)
TIMED = StatefulStaticFrameDecisionParams(
    frame_decision=SPEED,
    outcome=CommandOutcomeParams(fire_cooldown=0.23),
    swap_cooldown=0.2,
)


def _level(spacing=1.0):
    points = tuple(Point(i * spacing, 80) for i in range(round(640 / spacing)))
    track = TrackGeometry(0, points, tuple(point.x for point in points))
    return LevelRuntimeAssets(
        "test",
        LevelTopology("test", Point(320, 320), (), (), Path("test.json")),
        LevelGeometry("test", (track,)),
        None,
    )


def _world(level, colors, current="red", following="unknown", x=128):
    pitch = level.geometry.tracks[0].cumulative_distances[1]
    entities = tuple(
        BallEntity(x + i * 32, 80, 0, round((x + i * 32) / pitch), color)
        for i, color in enumerate(colors)
    )
    return WorldState(
        "test",
        LauncherState(current, following, None),
        entities,
        build_topological_clusters(entities, tracks=level.geometry.tracks),
    )


def test_prefer_setup_that_can_join_neighbors_even_without_known_follow_up():
    level = _level()
    board = _world(level, ["blue", "blue", "red", "blue", "yellow", "red"], x=192)
    shot = decide_static_frame_from_world(ROI, board, level, SPEED)
    assert shot.selected_target.target_type == "PAIR"
    assert shot.selected_target.cluster_start_idx == 256
    # With two red balls at the other end an immediate pop is preferable.
    board = _world(level, ["blue", "blue", "red", "blue", "yellow", "red", "red"], x=192)
    shot = decide_static_frame_from_world(ROI, board, level, SPEED)
    assert shot.selected_target.target_type == "ELIM"


def test_opening_bonus_needs_known_next_color_and_a_single_blocker():
    level = _level()
    far = level.geometry.tracks[0]
    near = replace(far, track_id=1, points=tuple(Point(p.x, 166) for p in far.points))
    mid = replace(far, track_id=2, points=tuple(Point(p.x, 120) for p in far.points))
    tracks = (far, near, mid)
    level = replace(level, geometry=LevelGeometry("test", tracks))
    blue = _world(level, ["blue", "blue"], x=304)
    front = tuple(replace(e, y=166, track_id=1, color="red") for e in blue.entities)
    for color, obstruction, opens in [
        ("blue", (), True),
        ("yellow", (), False),
        ("unknown", (), False),
        ("blue", (BallEntity(320, 120, 2, 320, "unknown"),), False),
    ]:
        entities = blue.entities + front + obstruction
        board = replace(
            blue,
            entities=entities,
            clusters=build_topological_clusters(entities, tracks=tracks),
            launcher=LauncherState("red", color, None),
        )
        shot = decide_static_frame_from_world(ROI, board, level, SPEED)
        assert shot.selected_target.track_id == 1
        assert ("opens second shot" in shot.selected_target.reason) == opens


@pytest.mark.parametrize("coin", [False, True])
def test_second_shot_through_a_pending_shot_needs_visual_acknowledgement(coin):
    level = _level()
    far = level.geometry.tracks[0]
    near = replace(far, track_id=1, points=tuple(Point(p.x, 150) for p in far.points))
    level = replace(level, geometry=LevelGeometry("test", (far, near)))
    blue = _world(level, ["blue", "blue"], x=304)
    front = tuple(replace(e, y=150, track_id=1, color="red") for e in blue.entities)
    entities = front if coin else blue.entities + front
    world = replace(
        blue,
        entities=entities,
        clusters=build_topological_clusters(entities, tracks=(far, near)),
        launcher=LauncherState("red", "blue", None, confidence=0.96),
    )
    params = replace(
        TIMED,
        frame_decision=replace(SPEED, active_coins=(Point(320, 80),) if coin else ()),
        outcome=replace(TIMED.outcome, bullet_speed=550),
    )

    def step(state, now, color, board=world):
        frame = replace(board, launcher=LauncherState(color, "unknown", None, confidence=0.9))
        return decide_stateful_static_frame_from_world(ROI, frame, level, state, now, params)

    first = step(CommandOutcomeState(), 1.0, "red")
    assert first.state.pending_shot
    assert not first.state.pending_shot.acknowledged
    wait = step(first.state, 1.10, "unknown")
    assert wait.state.pending_shot.acknowledged
    shot = step(wait.state, 1.24, "blue")
    assert shot.decision.selected_target.depends_on_previous
    assert shot.decision.selected_target.target_type == ("direct_coin" if coin else "ELIM")
    assert shot.state.pending_shot is None
    for state, now in ((first.state, 1.24), (wait.state, 1.60)):
        target = step(state, now, "blue").decision.selected_target
        assert not target or not target.depends_on_previous
    shifted = replace(
        world, clusters=tuple(replace(g, start_idx=g.start_idx - 30) for g in world.clusters)
    )
    target = step(wait.state, 1.24, "blue", shifted).decision.selected_target
    assert not target or not target.depends_on_previous


def test_cascade_invariant_to_sampling_and_hidden_sections():
    for spacing in (0.25, 1.0, 2.0):
        level = _level(spacing)
        track = level.geometry.tracks[0]
        w = _world(level, ["blue", "green", "green", "red", "red", "green", "blue", "blue"])
        outcome = cascade(w.clusters, 2, track)
        assert (outcome.removed, outcome.depth) == (8, 2)
        left, center, right = w.clusters[1:4]
        assert not cascade((left, center, replace(right, visibility_region=1)), 1, track).depth
        assert not cascade((left, center, replace(right, color="unknown")), 1, track).depth
        moved = replace(right, start_idx=right.start_idx + round(60 / spacing))
        assert not cascade((left, center, moved), 1, track).depth


def test_matching_second_ball_can_finish_a_visible_setup_before_first_contact():
    level = _level()
    board = _world(level, ["red"], "red", "red", x=320)
    params = replace(TIMED, outcome=replace(TIMED.outcome, bullet_speed=600))

    def step(world, state, t):
        return decide_stateful_static_frame_from_world(ROI, world, level, state, t, params)

    first = step(board, CommandOutcomeState(), 2.0)
    assert first.decision.selected_target.target_type == "PAIR"
    wait = step(
        replace(board, launcher=LauncherState("unknown", "unknown", None, confidence=0.85)),
        first.state,
        2.10,
    )
    second = step(board, wait.state, 2.24)
    assert second.decision.selected_target.target_type == "ELIM"
    assert second.decision.selected_target.depends_on_previous
    assert second.state.pending_shot is None
    assert second.decision.world_state == board
    for world, state, now in [
        (board, first.state, 2.24),
        (board, wait.state, 2.47),
        (replace(board, launcher=LauncherState("green", "red", None)), wait.state, 2.24),
        (_world(level, ["red"], x=368), wait.state, 2.24),
    ]:
        target = step(world, state, now).decision.selected_target
        assert not target or not target.depends_on_previous


def test_projectile_rejection_preserves_a_stationary_target_and_other_colors():
    level = _level()
    frog = level.topology.frog_pivot
    shot = Flight(3.0, "red", Point(320, 80), 600)
    flying = BallEntity(320, 215, 0, 250, "red")
    neighbor = replace(flying, color="blue", x=322)
    target = replace(flying, y=80)
    observed = flying, neighbor, target
    before = observe_motion(None, level, (neighbor, target), 3.1)
    assert exclude_projectiles(observed, before, frog, (shot,), 3.2) == (neighbor, target)
    established = observe_motion(None, level, observed, 3.1)
    assert exclude_projectiles(observed, established, frog, (shot,), 3.2) == observed
    assert exclude_projectiles(observed, before, frog, (shot,), 3.4) == observed
    assert exclude_projectiles(observed, None, frog, (shot,), 3.2) == observed


def test_classic_priority_penalty_never_boosts_elimination_or_crosses_tracks():
    level = _level()
    w = _world(level, ["red", "red", "green", "green", "blue", "blue", "green"])
    weights = TargetScoringParams(elim_priority=10, pair_priority=1000)
    base = score_basic_targets(replace(w, clusters=w.clusters[:1]), level, weights)[0]
    punished = score_basic_targets(w, level, weights)[0]
    assert punished.score < base.score
    other = (w.clusters[0],) + tuple(replace(group, track_id=1) for group in w.clusters[1:])
    assert score_basic_targets(replace(w, clusters=other), level, weights)[0].score == base.score


def test_classic_swap_compares_only_reachable_final_rays(monkeypatch):
    level = _level()
    w = _world(level, ["yellow"], "red", "blue", x=320)
    w = replace(w, entities=(replace(w.entities[0], x=320, y=200, track_id=1),))
    blocked = TargetCandidate(320, 70, 800, "ELIM")
    clear = TargetCandidate(100, 250, 50, "ELIM")
    monkeypatch.setattr("autozuma.decision.static_frame.score_basic_targets", lambda **kw: (clear,))
    monkeypatch.setattr(
        "autozuma.decision.static_frame.score_basic_targets_for_color", lambda **kw: (blocked,)
    )
    result = decide_static_frame_from_world(ROI, w, level)
    assert result.selected_target == clear
    assert not result.used_fallback
    assert result.roi_command.command_type is CommandType.SHOOT


def test_classic_discard_records_fallback_even_without_candidates():
    level = _level()
    result = decide_static_frame_from_world(ROI, _world(level, ["blue"]), level)
    assert result.used_fallback and result.selected_target.target_type == "DISCARD"


def test_swap_requires_new_observation_and_does_not_lock_the_shot():
    level = _level()
    w = _world(level, ["blue", "blue"], "red", "blue")
    state = CommandOutcomeState(last_fire_time=1.0)
    choice = decide_stateful_static_frame_from_world(ROI, w, level, state, 5.0, TIMED)
    assert choice.decision.screen_command.command_type is CommandType.SWAP
    assert choice.decision.screen_command.primary_target is None
    assert choice.state.last_swap_time == 5.0
    assert choice.state.next_fire_ready_time == pytest.approx(5.055)
    assert choice.state.last_fire_time == 1.0
    assert choice.state.action_tracker == state.action_tracker
    after = replace(w, launcher=LauncherState("blue", "red", None))
    waiting = decide_stateful_static_frame_from_world(ROI, after, level, choice.state, 5.03, TIMED)
    assert waiting.decision.screen_command.command_type is CommandType.NO_OP
    fired = decide_stateful_static_frame_from_world(ROI, after, level, waiting.state, 5.07, TIMED)
    assert fired.decision.screen_command.command_type is CommandType.SHOOT
    assert fired.state.last_fire_time == 5.07
    no_swap = decide_stateful_static_frame_from_world(ROI, w, level, fired.state, 5.14, TIMED)
    assert no_swap.decision.screen_command.command_type is CommandType.NO_OP


def test_early_swap_release_requires_expected_color_confidence_and_no_other_cooldown():
    level = _level()
    w = _world(level, ["blue", "blue"], "red", "blue")
    choice = decide_stateful_static_frame_from_world(ROI, w, level, CommandOutcomeState(), 5, TIMED)
    state = choice.state
    assert state.swap_expected == "blue"
    after = replace(w, launcher=LauncherState("blue", "red", None, confidence=0.95))
    early = decide_stateful_static_frame_from_world(ROI, after, level, state, 5.032, TIMED)
    assert early.decision.screen_command.command_type is CommandType.SHOOT
    assert early.state.swap_expected is None
    for board, memory, now in [
        (after, state, 5.01),
        (w, state, 5.062),
        (after, replace(state, last_fire_time=4.96), 5.032),
        (after, replace(state, next_fire_ready_time=5.2), 5.032),
    ]:
        result = decide_stateful_static_frame_from_world(ROI, board, level, memory, now, TIMED)
        assert not result.can_fire


def test_limit_shots_to_known_visible_boards_and_unlocked_runs():
    level = _level()
    for w in (
        _world(level, []),
        _world(level, ["red", "red"], "unknown", "red"),
        _world(level, ["unknown", "unknown"]),
    ):
        assert decide_static_frame_from_world(ROI, w, level, SPEED).selected_target is None
    w = _world(level, ["red", "red"])
    fired = decide_stateful_static_frame_from_world(
        ROI, w, level, CommandOutcomeState(), 1.0, TIMED
    )
    locked = decide_stateful_static_frame_from_world(ROI, w, level, fired.state, 1.24, TIMED)
    assert locked.can_fire
    assert locked.decision.selected_target is None


def test_accuracy_beam_shortens_prediction_and_lock_on_the_same_shot():
    level = _level()
    board = _world(level, ["red", "red"], x=304)
    params = replace(TIMED, outcome=replace(TIMED.outcome, bullet_speed=600))
    for beam, speed in [(False, 600), (True, 1500)]:
        world = replace(board, launcher=replace(board.launcher, accuracy_beam=beam))
        fired = decide_stateful_static_frame_from_world(
            ROI, world, level, CommandOutcomeState(), 1.0, params
        )
        shot = fired.state.flights[-1]
        assert shot.speed == speed
        delay = contact_delay(np.hypot(shot.aim.x - 320, shot.aim.y - 320), speed)
        assert fired.state.pending_shot.contact == pytest.approx(1.0 + delay)
        assert fired.state.action_tracker.cluster_locks[0].expires_at == pytest.approx(1.1 + delay)
    assert contact_delay(317, 600) == pytest.approx(0.5)
    assert contact_delay(317, 1500) == pytest.approx(0.224)


def test_particle_rejection_requires_texture_time_color_and_original_run():
    level = _level()
    world = _world(level, ["red", "red"], x=304)
    fired = decide_stateful_static_frame_from_world(
        ROI, world, level, CommandOutcomeState(), 1.0, TIMED
    )
    shot = fired.state.flights[-1]
    assert shot.clearing == fired.decision.selected_target
    frame = np.zeros_like(ROI.frame)
    first, second = world.entities
    other = (
        replace(first, color="blue"),
        replace(first, visibility_region=1),
        replace(first, track_id=1),
        replace(first, track_idx=100),
        replace(first, x=0),
    )
    observed = (first, second, *other)
    frame[80, 336] = 255
    assert exclude_bursts(frame, observed, (shot,), level, 1.6) is observed
    frame[74:87:5, 298:311:5] = 255
    assert exclude_bursts(frame, observed, (shot,), level, 1.6) == (second, *other)
    assert exclude_bursts(frame, observed, (shot,), level, 1.3) is observed
    assert exclude_bursts(frame, observed, (shot,), level, 1.9) is observed
    pair = replace(shot, clearing=None)
    assert exclude_bursts(frame, observed, (pair,), level, 1.6) is observed


def test_debris_lock_allows_new_color_to_roll_into_previous_position():
    level = _level()
    world = _world(level, ["red", "red"], x=304)
    fired = decide_stateful_static_frame_from_world(
        ROI, world, level, CommandOutcomeState(), 1.0, TIMED
    )
    for color, now, can_target in [("red", 1.6, False), ("blue", 1.6, True), ("red", 1.9, True)]:
        board = _world(level, [color, color], color, x=304)
        action = decide_stateful_static_frame_from_world(ROI, board, level, fired.state, now, TIMED)
        assert (action.decision.selected_target is not None) == can_target


def test_firing_cooldown_blocks_swap_and_unconfirmed_swap_blocks_discard():
    level = _level()
    w = _world(level, ["blue", "blue"], "red", "blue")
    state = CommandOutcomeState(next_fire_ready_time=5.5, last_fire_time=5.27)
    blocked = decide_stateful_static_frame_from_world(ROI, w, level, state, 5.35, TIMED)
    assert blocked.decision.screen_command.command_type is CommandType.NO_OP
    assert blocked.state.last_swap_time == 0
    pending = replace(state, last_swap_time=6.0)
    w = replace(w, launcher=LauncherState("red", "unknown", None))
    result = decide_stateful_static_frame_from_world(ROI, w, level, pending, 6.08, TIMED)
    assert result.decision.screen_command.command_type is CommandType.NO_OP


def test_six_frame_reload_requires_a_visible_back_gem_for_clears_and_coins():
    level = _level()
    loaded = _world(level, ["blue", "blue"], "blue", "blue")
    hidden = replace(loaded, launcher=LauncherState("blue", "unknown", None))
    state = CommandOutcomeState(last_fire_time=3, next_fire_ready_time=3.19)
    params = replace(TIMED, outcome=replace(TIMED.outcome, fire_cooldown=0.19))
    for coins in ((), (Point(90, 300),)):
        config = replace(params, frame_decision=replace(SPEED, active_coins=coins))

        def result(board, time, config=config):
            return decide_stateful_static_frame_from_world(ROI, board, level, state, time, config)

        assert result(loaded, 3.2).decision.screen_command.command_type is CommandType.SHOOT
        assert result(hidden, 3.2).decision.screen_command.command_type is CommandType.NO_OP
        assert result(hidden, 3.235).decision.screen_command.command_type is CommandType.SHOOT


def test_rescue_uses_reverse_power_on_a_clear_and_ignores_coin_near_endpoint():
    level = _level()
    w = _world(level, ["red", "red", "yellow", "red", "red"], x=384)
    balls = (replace(w.entities[0], powerup="reverse"),) + w.entities[1:]
    w = replace(w, entities=balls, clusters=build_topological_clusters(balls))
    config = replace(SPEED, rescue=True, active_coins=(Point(120, 220),))
    result = decide_static_frame_from_world(ROI, w, level, config)
    assert result.selected_target.cluster_start_idx == 384
    assert all(candidate.target_type != "direct_coin" for candidate in result.current_candidates)


def test_combo_locks_only_affected_visible_region_and_keeps_normal_cadence():
    level = _level(0.25)
    world = _world(level, ["green", "green", "red", "red", "green", "yellow", "red", "red"])
    fired = decide_stateful_static_frame_from_world(
        ROI, world, level, CommandOutcomeState(), 2.0, TIMED
    )
    assert fired.decision.selected_target.target_type == "COMBO"
    assert fired.state.next_fire_ready_time == pytest.approx(2.23)
    lock = fired.state.action_tracker.cluster_locks[0]
    assert lock.start_idx <= world.clusters[0].start_idx
    assert world.clusters[2].end_idx <= lock.end_idx < world.clusters[-1].start_idx
    alternate = decide_stateful_static_frame_from_world(ROI, world, level, fired.state, 2.24, TIMED)
    assert alternate.decision.selected_target.cluster_start_idx == world.clusters[-1].start_idx


def test_visible_second_shot_can_turn_a_rollback_into_a_cascade():
    level = _level()
    w = _world(level, ["red", "blue", "blue", "red"], "red", "blue")
    assert cascade(w.clusters, 1, level.geometry.tracks[0]).pair_color == "red"
    assert cascade(w.clusters, 1, level.geometry.tracks[0], added_at=0).depth == 1
    now = decide_static_frame_from_world(ROI, w, level, SPEED)
    hidden = decide_static_frame_from_world(
        ROI, replace(w, launcher=LauncherState("red", "unknown", None)), level, SPEED
    )
    assert now.current_candidates[0].score > hidden.current_candidates[0].score


def test_no_coin_after_meter_full_and_no_blind_second_shot_for_breakthrough():
    level = _level()
    w = _world(level, ["red", "red"], x=304)
    coin = Point(550, 220)
    settings = replace(SPEED, active_coins=(coin,))
    direct = decide_static_frame_from_world(ROI, w, level, settings)
    assert direct.selected_target.target_type == "direct_coin"
    endgame = decide_static_frame_from_world(ROI, w, level, replace(settings, endgame=True))
    assert endgame.selected_target.target_type == "ELIM"
    behind = replace(SPEED, active_coins=(Point(320, 34),))
    first = decide_static_frame_from_world(ROI, w, level, behind)
    assert first.selected_target.target_type == "ELIM"
    assert first.roi_command.command_type is CommandType.SHOOT
    assert first.roi_command.secondary_target is None


def test_first_contact_blocks_nearby_same_track_and_unknown_color():
    level = _level()
    w = _world(level, ["unknown", "red", "red"])
    positions = [(320, 145), (320, 100), (320, 68)]
    hits = trace_shots(
        frog=level.topology.frog_pivot,
        entities=w.entities,
        tracks={0: level.geometry.tracks[0]},
        positions=positions,
        owners=[0, 1, 1],
        eligible={1},
        active_coins=(),
        reward_gaps=True,
        bounds=(640, 480),
    )
    assert not hits.groups


def test_motion_rejects_outliers_and_resets_after_a_gap():
    level = _level()
    track = level.geometry.tracks[0]
    w = _world(level, ["blue", "red", "green", "yellow", "red"])
    shifted = tuple(
        replace(e, x=e.x + 5, track_idx=e.track_idx + (5 if i != 2 else -8))
        for i, e in enumerate(w.entities)
    )
    first = observe_motion(None, level, w.entities, 0.0)
    later = observe_motion(first, level, shifted, 0.10)
    assert later.speeds[1] == pytest.approx(50)
    ball = shifted[1]
    assert project_ball(ball, track, later, 0.3, 0) == (ball.x + 15, ball.y)
    assert observe_motion(later, level, shifted, 0.12) is later
    assert observe_motion(later, level, shifted, 0.5).speeds[1] is None


def test_discard_verifies_the_whole_exit_arc():
    frog = Point(320, 320)
    assert unobstructed_exit(frog, [(320, 80)], (640, 480), 35).y > 320
    surround = [
        (320 + 60 * np.cos(angle), 320 + 60 * np.sin(angle))
        for angle in np.linspace(0, 2 * np.pi, 12)
    ]
    assert unobstructed_exit(frog, surround, (640, 480), 35) is None


@pytest.mark.parametrize(("shift", "leads"), [(9, [25, 31, 31]), (-9, [-17, -17, -27])])
def test_long_lead_needs_sustained_motion_of_the_same_marble(shift, leads):
    level = _level()
    track = level.geometry.tracks[0]
    colors = ["blue", "red", "yellow"]
    start = _world(level, colors, x=200)
    motion = observe_motion(None, level, start.entities, 1.0)
    for i, lead in enumerate(leads, 1):
        board = _world(level, colors, x=200 + i * shift)
        motion = observe_motion(motion, level, board.entities, 1.0 + i / 10)
        ball = board.entities[1]
        assert project_ball(ball, track, motion, 0.55, 0) == (ball.x + lead, ball.y)
    stale = observe_motion(motion, level, board.entities, 2.0)
    assert project_ball(ball, track, stale, 0.55, 0) == (ball.x, ball.y)


def test_predicted_push_moves_only_the_connected_forward_segment_after_a_setup():
    from autozuma.strategy.opening import forecast_push

    level = _level()
    board = _world(level, ["green", "red", "blue", "blue", "green"], "red", x=288)
    action = decide_stateful_static_frame_from_world(
        ROI, board, level, CommandOutcomeState(), 2.0, TIMED
    )
    pending = action.state.pending_shot
    assert pending is not None and pending.target.target_type == "PAIR"
    assert forecast_push(pending, 1, board, level, 2.21) == {}
    pending = replace(pending, acknowledged=True)
    assert forecast_push(pending, 1, board, level, 2.21) == {2: 15.0, 3: 15.0}
    assert forecast_push(pending, 1, board, level, 2.50) == {}
    broken = replace(
        board, clusters=(*board.clusters[:3], replace(board.clusters[3], visibility_region=1))
    )
    assert forecast_push(pending, 1, broken, level, 2.21) == {2: 15.0}
    rollback = replace(pending, target=replace(pending.target, target_type="COMBO"))
    assert forecast_push(rollback, 1, board, level, 2.21) == {}
    entity = board.entities[2]
    assert project_ball(entity, level.geometry.tracks[0], None, 0.4, 0.0, 15.0) == (
        entity.x + 15.0,
        entity.y,
    )
