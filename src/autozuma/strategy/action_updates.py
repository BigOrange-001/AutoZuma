"""Pure command-result updates for action memory and cooldown planning."""

from __future__ import annotations

import math
from bisect import bisect_left, bisect_right
from dataclasses import dataclass, field, replace

from autozuma.core.models import (
    Command,
    CommandType,
    LevelRuntimeAssets,
    Point,
    TargetCandidate,
    WorldState,
)
from autozuma.strategy.actions import (
    ActionTrackerState,
    add_cluster_lock,
    add_deadzone,
    add_virtual_ball,
    prune_action_tracker_state,
)
from autozuma.strategy.chain import cascade
from autozuma.strategy.coins import BREAKTHROUGH_COIN_TARGET, DIRECT_COIN_TARGET
from autozuma.strategy.discard import DISCARD_TARGET
from autozuma.strategy.motion import Flight, TrackMotion, contact_delay
from autozuma.strategy.opening import PendingShot
from autozuma.strategy.targets import COMBO_TARGET, ELIM_TARGET, PAIR_TARGET, ROLLBACK_ELIM_TARGET
from autozuma.vision.coins import CoinTrackerState, lock_coin
from autozuma.vision.colors import UNKNOWN_COLOR


@dataclass(frozen=True)
class CommandOutcomeState:
    """Runtime state advanced after a selected command is emitted."""

    action_tracker: ActionTrackerState = field(default_factory=ActionTrackerState)
    coin_tracker: CoinTrackerState = field(default_factory=CoinTrackerState)
    last_swap_time: float = 0.0
    next_fire_ready_time: float = 0.0
    last_fire_time: float = 0.0
    motion: TrackMotion | None = None
    pending_shot: PendingShot | None = None
    swap_expected: str | None = None
    flights: tuple[Flight, ...] = ()


@dataclass(frozen=True)
class CommandOutcomeParams:
    """Tunable timing parameters used by pure command-result updates."""

    bullet_speed: float = 800.0
    fire_cooldown: float = 0.3
    swap_fire_extra_delay: float = 0.05
    soft_lock_ttl: float = 0.1
    target_cluster_lock_padding: int = 30
    combo_hang_base: float = 0.5
    combo_hang_mult: float = 0.2
    adjacent_combo_lock_padding: int = 80
    adjacent_combo_lock_extra: float = 0.0
    rollback_tail_lock_duration: float = 0.4
    tail_lock_start_padding: int = 20
    direct_coin_lock_duration: float = 1.0
    breakthrough_coin_lock_duration: float = 2.0
    breakthrough_delay: float = 0.25
    speedrun: bool = False


def apply_command_outcome(
    *,
    state: CommandOutcomeState,
    command: Command,
    selected_target: TargetCandidate | None,
    world_state: WorldState,
    level: LevelRuntimeAssets,
    current_time: float,
    params: CommandOutcomeParams = CommandOutcomeParams(),
) -> CommandOutcomeState:
    """Return updated pure runtime state after a command has been selected."""
    if command.command_type is CommandType.SWAP:
        return replace(
            state,
            last_swap_time=current_time,
            swap_expected=world_state.launcher.next_ball if params.speedrun else None,
            next_fire_ready_time=max(state.next_fire_ready_time, current_time + 0.055),
        )
    action_tracker = prune_action_tracker_state(state.action_tracker, current_time)
    coin_tracker = _prune_coin_locks(state.coin_tracker, current_time)

    if command.command_type in {CommandType.NO_OP, CommandType.UI_CLICK}:
        return replace(
            state,
            action_tracker=action_tracker,
            coin_tracker=coin_tracker,
        )

    is_swapping = command.command_type in {
        CommandType.SWAP_SHOOT,
        CommandType.SWAP_DOUBLE_SHOOT,
    }
    if state.pending_shot is not None or state.swap_expected is not None:
        state = replace(state, pending_shot=None, swap_expected=None)
    swap_extra = params.swap_fire_extra_delay if is_swapping else 0.0
    last_swap_time = current_time if is_swapping else state.last_swap_time

    if selected_target is None:
        return replace(
            state,
            action_tracker=action_tracker,
            coin_tracker=coin_tracker,
            last_swap_time=last_swap_time,
            next_fire_ready_time=current_time + params.fire_cooldown + swap_extra,
            last_fire_time=current_time,
        )

    travel_time = _travel_time(
        frog_pivot=level.topology.frog_pivot,
        target=Point(x=selected_target.x, y=selected_target.y),
        bullet_speed=params.bullet_speed,
    )
    if params.speedrun:
        travel_time = contact_delay(travel_time * params.bullet_speed, params.bullet_speed)
    fired_color = _fired_color(world_state, is_swapping)
    if params.speedrun and not is_swapping and fired_color != UNKNOWN_COLOR:
        flight = Flight(
            current_time,
            fired_color,
            Point(selected_target.x, selected_target.y),
            params.bullet_speed,
            selected_target
            if selected_target.target_type in {COMBO_TARGET, ROLLBACK_ELIM_TARGET, ELIM_TARGET}
            else None,
        )
        state = replace(state, flights=(*state.flights[-4:], flight))

    if params.speedrun and selected_target.target_type in {
        COMBO_TARGET,
        ROLLBACK_ELIM_TARGET,
        ELIM_TARGET,
        PAIR_TARGET,
    }:
        # A cascade blocks its own footprint, not the whole board. Pair shots
        # are confirmed by the next observations rather than counting an
        # unconfirmed projectile as an extra ball.
        lock_time = travel_time + swap_extra + min(params.soft_lock_ttl, 0.12)
        if selected_target.target_type == PAIR_TARGET:
            lock_time = max(0.05, travel_time + swap_extra - 0.025)
        if selected_target.target_type in {COMBO_TARGET, ROLLBACK_ELIM_TARGET}:
            lock_time += min(0.65, 0.18 + selected_target.combo_depth * params.combo_hang_mult)
        action_tracker = _lock_observed_run(
            action_tracker,
            selected_target,
            world_state,
            level,
            current_time,
            lock_time,
            travel_time + swap_extra,
        )
        pending = None
        if (
            not selected_target.depends_on_previous
            and selected_target.hit_quality >= 0.88
            and fired_color != UNKNOWN_COLOR
            and not is_swapping
        ):
            pending = PendingShot(
                selected_target, fired_color, current_time, current_time + travel_time
            )
        return replace(
            state,
            pending_shot=pending,
            action_tracker=action_tracker,
            coin_tracker=coin_tracker,
            last_swap_time=last_swap_time,
            next_fire_ready_time=current_time + params.fire_cooldown + swap_extra,
            last_fire_time=current_time,
        )

    match selected_target.target_type:
        case target_type if target_type == BREAKTHROUGH_COIN_TARGET:
            action_tracker = add_deadzone(
                action_tracker,
                point=Point(x=selected_target.x, y=selected_target.y),
                current_time=current_time,
                duration=travel_time,
            )
            if selected_target.secondary_x is not None and selected_target.secondary_y is not None:
                coin_tracker = lock_coin(
                    coin_tracker,
                    point=_coin_effect_point(selected_target),
                    current_time=current_time,
                    duration=params.breakthrough_coin_lock_duration,
                )
            delay = _command_delay_seconds(command, selected_target, params)
            next_fire_ready_time = current_time + delay + params.fire_cooldown + swap_extra

        case target_type if target_type == DIRECT_COIN_TARGET:
            action_tracker = add_deadzone(
                action_tracker,
                point=Point(x=selected_target.x, y=selected_target.y),
                current_time=current_time,
                duration=travel_time,
            )
            coin_tracker = lock_coin(
                coin_tracker,
                point=_coin_effect_point(selected_target),
                current_time=current_time,
                duration=params.direct_coin_lock_duration,
            )
            next_fire_ready_time = current_time + params.fire_cooldown + swap_extra

        case target_type if target_type == COMBO_TARGET:
            lock_duration = (
                travel_time
                + params.combo_hang_base
                + selected_target.combo_depth * params.combo_hang_mult
            )
            action_tracker = _add_combo_locks(
                state=action_tracker,
                target=selected_target,
                world_state=world_state,
                level=level,
                current_time=current_time,
                duration=lock_duration,
                params=params,
            )
            action_tracker = _add_tail_lock(
                state=action_tracker,
                target=selected_target,
                level=level,
                current_time=current_time,
                duration=lock_duration,
                start_padding=0,
            )
            action_tracker = add_deadzone(
                action_tracker,
                point=Point(x=selected_target.x, y=selected_target.y),
                current_time=current_time,
                duration=lock_duration,
            )
            next_fire_ready_time = current_time + lock_duration + swap_extra

        case target_type if target_type in {ELIM_TARGET, ROLLBACK_ELIM_TARGET}:
            lock_duration = travel_time + params.soft_lock_ttl
            action_tracker = add_deadzone(
                action_tracker,
                point=Point(x=selected_target.x, y=selected_target.y),
                current_time=current_time,
                duration=lock_duration,
            )
            action_tracker = _add_target_cluster_lock(
                state=action_tracker,
                target=selected_target,
                level=level,
                current_time=current_time,
                duration=lock_duration,
                params=params,
            )
            if selected_target.target_type == ROLLBACK_ELIM_TARGET:
                action_tracker = _add_tail_lock(
                    state=action_tracker,
                    target=selected_target,
                    level=level,
                    current_time=current_time,
                    duration=params.rollback_tail_lock_duration,
                    start_padding=params.tail_lock_start_padding,
                )
            next_fire_ready_time = current_time + params.fire_cooldown + swap_extra

        case target_type if target_type == PAIR_TARGET:
            action_tracker = add_deadzone(
                action_tracker,
                point=Point(x=selected_target.x, y=selected_target.y),
                current_time=current_time,
                duration=travel_time,
            )
            if (
                selected_target.track_id is not None
                and selected_target.track_idx is not None
                and fired_color != UNKNOWN_COLOR
            ):
                action_tracker = add_virtual_ball(
                    action_tracker,
                    track_id=selected_target.track_id,
                    track_idx=selected_target.track_idx,
                    color=fired_color,
                    current_time=current_time,
                    duration=travel_time,
                    visibility_region=(
                        selected_target.visibility_region
                        if selected_target.visibility_region is not None
                        else 0
                    ),
                )
            next_fire_ready_time = current_time + params.fire_cooldown + swap_extra

        case target_type if target_type == DISCARD_TARGET:
            next_fire_ready_time = current_time + params.fire_cooldown + swap_extra

        case _:
            action_tracker = add_deadzone(
                action_tracker,
                point=Point(x=selected_target.x, y=selected_target.y),
                current_time=current_time,
                duration=travel_time,
            )
            next_fire_ready_time = current_time + params.fire_cooldown + swap_extra

    return replace(
        state,
        action_tracker=action_tracker,
        coin_tracker=coin_tracker,
        last_swap_time=last_swap_time,
        next_fire_ready_time=next_fire_ready_time,
        last_fire_time=current_time,
    )


def _add_combo_locks(
    *,
    state: ActionTrackerState,
    target: TargetCandidate,
    world_state: WorldState,
    level: LevelRuntimeAssets,
    current_time: float,
    duration: float,
    params: CommandOutcomeParams,
) -> ActionTrackerState:
    if target.track_id is None or target.track_idx is None:
        return state

    state = _add_target_cluster_lock(
        state=state,
        target=target,
        level=level,
        current_time=current_time,
        duration=duration,
        params=params,
    )

    target_cluster_idx = _target_cluster_index(target, world_state)
    if target_cluster_idx is None:
        return state

    for adjacent_idx in _combo_chain_cluster_indices(world_state, target_cluster_idx):
        cluster = world_state.clusters[adjacent_idx]
        lock_range = _bounded_cluster_lock_range(
            level,
            cluster.track_id,
            cluster.start_idx,
            cluster.start_idx - params.adjacent_combo_lock_padding,
            cluster.end_idx + params.adjacent_combo_lock_padding,
        )
        if lock_range is None:
            continue
        lock_start_idx, lock_end_idx = lock_range
        state = add_cluster_lock(
            state,
            track_id=cluster.track_id,
            start_idx=lock_start_idx,
            end_idx=lock_end_idx,
            current_time=current_time,
            duration=duration + params.adjacent_combo_lock_extra,
        )

    return state


def _add_target_cluster_lock(
    *,
    state: ActionTrackerState,
    target: TargetCandidate,
    level: LevelRuntimeAssets,
    current_time: float,
    duration: float,
    params: CommandOutcomeParams,
) -> ActionTrackerState:
    if target.track_id is None or target.track_idx is None:
        return state

    start_idx = (
        target.cluster_start_idx if target.cluster_start_idx is not None else target.track_idx
    )
    end_idx = target.cluster_end_idx if target.cluster_end_idx is not None else target.track_idx
    lock_range = _bounded_cluster_lock_range(
        level,
        target.track_id,
        target.track_idx,
        start_idx - params.target_cluster_lock_padding,
        end_idx + params.target_cluster_lock_padding,
    )
    if lock_range is None:
        return state
    lock_start_idx, lock_end_idx = lock_range
    return add_cluster_lock(
        state,
        track_id=target.track_id,
        start_idx=lock_start_idx,
        end_idx=lock_end_idx,
        current_time=current_time,
        duration=duration,
    )


def _add_tail_lock(
    *,
    state: ActionTrackerState,
    target: TargetCandidate,
    level: LevelRuntimeAssets,
    current_time: float,
    duration: float,
    start_padding: int,
) -> ActionTrackerState:
    if target.track_id is None or target.track_idx is None or duration <= 0.0:
        return state

    region_bounds = _track_visibility_region_bounds(level, target.track_id, target.track_idx)
    if region_bounds is None:
        return state
    region_start_idx, region_end_idx = region_bounds
    if target.track_idx >= region_end_idx:
        return state

    return add_cluster_lock(
        state,
        track_id=target.track_id,
        start_idx=max(region_start_idx, target.track_idx - start_padding),
        end_idx=region_end_idx,
        current_time=current_time,
        duration=duration,
    )


def _track_visibility_region_bounds(
    level: LevelRuntimeAssets,
    track_id: int,
    track_idx: int,
) -> tuple[int, int] | None:
    for track in level.geometry.tracks:
        if track.track_id != track_id or not track.points:
            continue
        clamped_idx = max(0, min(len(track.points) - 1, track_idx))
        if len(track.visibility_region_ids) != len(track.points):
            return 0, len(track.points) - 1
        region = track.visibility_region_ids[clamped_idx]
        if region < 0:
            return None
        start_idx = clamped_idx
        while start_idx > 0 and track.visibility_region_ids[start_idx - 1] == region:
            start_idx -= 1
        end_idx = clamped_idx
        while (
            end_idx + 1 < len(track.points) and track.visibility_region_ids[end_idx + 1] == region
        ):
            end_idx += 1
        return start_idx, end_idx
    return None


def _coin_effect_point(target: TargetCandidate) -> Point:
    if target.coin_x is not None and target.coin_y is not None:
        return Point(x=target.coin_x, y=target.coin_y)
    if target.secondary_x is not None and target.secondary_y is not None:
        return Point(x=target.secondary_x, y=target.secondary_y)
    return Point(x=target.x, y=target.y)


def _bounded_cluster_lock_range(
    level: LevelRuntimeAssets,
    track_id: int,
    track_idx: int,
    requested_start_idx: int,
    requested_end_idx: int,
) -> tuple[int, int] | None:
    """Clamp a lock to its visible region when real track geometry is available."""
    bounds = _track_visibility_region_bounds(level, track_id, track_idx)
    if bounds is None:
        has_track_geometry = any(
            track.track_id == track_id and bool(track.points) for track in level.geometry.tracks
        )
        return None if has_track_geometry else (requested_start_idx, requested_end_idx)
    region_start_idx, region_end_idx = bounds
    return (
        max(region_start_idx, requested_start_idx),
        min(region_end_idx, requested_end_idx),
    )


def _lock_observed_run(
    state: ActionTrackerState,
    target: TargetCandidate,
    world: WorldState,
    level: LevelRuntimeAssets,
    now: float,
    duration: float,
    contact: float,
) -> ActionTrackerState:
    center = _target_cluster_index(target, world)
    track = next((t for t in level.geometry.tracks if t.track_id == target.track_id), None)
    if center is None or track is None or target.track_idx is None:
        return state
    groups = world.clusters
    distances = track.cumulative_distances
    depth = cascade(groups, center, track).depth
    left, right = groups[center - depth], groups[center + depth]
    if not 0 <= left.start_idx <= right.end_idx < len(distances):
        return state
    behind, ahead = (21.0, 25.0) if not depth else (35.0, 54.0)
    start = bisect_left(distances, distances[left.start_idx] - behind)
    end = bisect_right(distances, distances[right.end_idx] + ahead) - 1
    regions = track.visibility_region_ids
    if len(regions) == len(distances):
        while start < left.start_idx and regions[start] != left.visibility_region:
            start += 1
        while end > right.end_idx and regions[end] != right.visibility_region:
            end -= 1
    state = add_cluster_lock(state, track.track_id, start, end, now, duration)
    # Debris stays the original color for several tenths of a second. Other
    # colors rolling back through the cleared space are legitimate targets.
    if target.target_type != PAIR_TARGET and duration < contact + 0.48:
        group = groups[center]
        state = add_cluster_lock(
            state,
            track.track_id,
            max(start, bisect_left(distances, distances[group.start_idx] - 24)),
            min(end, bisect_right(distances, distances[group.end_idx] + 42) - 1),
            now,
            contact + 0.48,
            color=group.color,
        )
    return add_deadzone(state, Point(target.x, target.y), now, duration)


def _combo_chain_cluster_indices(
    world_state: WorldState,
    target_cluster_idx: int,
) -> tuple[int, ...]:
    depth = cascade(world_state.clusters, target_cluster_idx).depth
    return tuple(range(target_cluster_idx + 1, target_cluster_idx + 1 + depth))


def _target_cluster_index(target: TargetCandidate, world_state: WorldState) -> int | None:
    if (
        target.track_id is None
        or target.cluster_start_idx is None
        or target.cluster_end_idx is None
    ):
        return None
    for idx, cluster in enumerate(world_state.clusters):
        if (
            cluster.track_id == target.track_id
            and (
                target.visibility_region is None
                or cluster.visibility_region == target.visibility_region
            )
            and cluster.start_idx == target.cluster_start_idx
            and cluster.end_idx == target.cluster_end_idx
        ):
            return idx
    return None


def _travel_time(frog_pivot: Point, target: Point, bullet_speed: float) -> float:
    if bullet_speed <= 0.0:
        raise ValueError("bullet_speed must be positive")
    return math.hypot(target.x - frog_pivot.x, target.y - frog_pivot.y) / bullet_speed


def _fired_color(world_state: WorldState, is_swapping: bool) -> str:
    return world_state.launcher.next_ball if is_swapping else world_state.launcher.current_ball


def _command_delay_seconds(
    command: Command,
    target: TargetCandidate,
    params: CommandOutcomeParams,
) -> float:
    if command.delay_ms > 0:
        return command.delay_ms / 1000.0
    if target.delay_ms > 0:
        return target.delay_ms / 1000.0
    return params.breakthrough_delay


def _prune_coin_locks(state: CoinTrackerState, current_time: float) -> CoinTrackerState:
    return CoinTrackerState(
        tracks=state.tracks,
        locks=tuple(lock for lock in state.locks if lock.expires_at > current_time),
    )
