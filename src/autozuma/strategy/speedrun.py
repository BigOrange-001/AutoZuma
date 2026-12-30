"""Time-oriented shot selection on a single visible, ordered board."""

from __future__ import annotations

import math
from dataclasses import dataclass, replace

from autozuma.core.models import Cluster, LevelRuntimeAssets, Point, TargetCandidate, WorldState
from autozuma.strategy.actions import is_cluster_locked, is_deadzone_locked
from autozuma.strategy.chain import Cascade, adjacent, cascade
from autozuma.strategy.coins import DIRECT_COIN_TARGET, CoinScoringParams
from autozuma.strategy.discard import DISCARD_TARGET, DiscardParams
from autozuma.strategy.impact import Hit, trace_shots, unobstructed_exit
from autozuma.strategy.motion import TrackMotion, contact_delay, project_ball
from autozuma.strategy.opening import PendingShot, forecast_push
from autozuma.strategy.targets import (
    COMBO_TARGET,
    ELIM_TARGET,
    PAIR_TARGET,
    ROLLBACK_ELIM_TARGET,
    TargetScoringParams,
)
from autozuma.vision.colors import UNKNOWN_COLOR


@dataclass(frozen=True, slots=True)
class Opportunities:
    current: tuple[TargetCandidate, ...] = ()
    following: tuple[TargetCandidate, ...] = ()
    discard: TargetCandidate | None = None


def _preference(weight: float) -> float:
    # INI ranks differ by decades. Bound their influence so a tiny rank
    # difference cannot outrank an entire cascade or an imminent loss.
    return 1.0 + 0.05 * min(3, max(-3, math.log10(max(weight, 1.0)) - 3))


def _utility(outcome: Cascade, endgame: bool) -> float:
    if not outcome.removed:
        return 0.0
    if endgame:
        return 37 * outcome.removed + 24 * outcome.depth
    # 10 points per popped ball, then +100, +200, ... per successive pop.
    # Also account for space gained and preserving a chain of successful shots.
    return 28 + 24 * outcome.removed + 50 * outcome.depth * (outcome.depth + 1)


def _powerup_value(
    groups: tuple[Cluster, ...], center: int, depth: int, rescue: bool, endgame: bool
) -> float:
    powers = {
        e.powerup
        for i in range(center - depth, center + depth + 1)
        for e in groups[i].entities
        if e.powerup is not None
    }
    # Only rank powers predicted to be released by this shot. A bomb can
    # interrupt a cascade, so do not count a full second payout on a combo.
    value = (110 if depth else 185) if "bomb" in powers else 0
    if "reverse" in powers:
        value += 250 if rescue else (0 if endgame else 45)
    if "slow" in powers:
        value += 115 if rescue else (0 if endgame else 16)
    if "accuracy" in powers:
        value += 25
    return value


def _blocked(group: Cluster, params: TargetScoringParams) -> bool:
    state = params.action_state
    if state is None:
        return False
    return any(
        is_cluster_locked(
            state, group.track_id, e.track_idx, params.current_time, padding=0, color=group.color
        )
        or is_deadzone_locked(state, Point(e.x, e.y), params.soft_lock_radius, params.current_time)
        for e in group.entities
    )


def _setup_value(
    groups: tuple[Cluster, ...],
    index: int,
    outcomes: dict[int, Cascade],
    next_color: str,
    endgame: bool,
    level: LevelRuntimeAssets,
    quality: float,
) -> float:
    """Simulate the marginal value of the known second shot after a setup."""
    group = groups[index]
    track = next(t for t in level.geometry.tracks if t.track_id == group.track_id)
    best = 0.0
    for second in (index, index - 1, index + 1):
        if second not in outcomes or groups[second].color != next_color:
            continue
        if second != index:
            lo = min(index, second)
            if not adjacent(groups[lo], groups[lo + 1], track):
                continue
        after = cascade(groups, second, track, added_at=index)
        before = outcomes[second]
        # The inserted ball did not belong to the previous board. Discount
        # delayed reward and subtract what the other shot can already do.
        gain = _utility(after, endgame) - _utility(before, endgame)
        if after.removed and (not before.removed or after.depth > before.depth):
            best = max(best, gain - (37 if endgame else 24))
    if best > 0:
        return best * 0.60
    if quality < 0.86:
        return 0.0
    # Without an immediate follow-up, prefer a singleton between two runs
    # that can join later. This tiebreak cannot outweigh a solid direct clear.
    potential = cascade(groups, index, track, added_at=index)
    if potential.depth:
        return min(26.0, 14 + 6 * potential.depth)
    return 8.0 if potential.pair_color else 0.0


def _kind(outcome: Cascade, scoring: TargetScoringParams) -> tuple[str, float]:
    if not outcome.removed:
        return PAIR_TARGET, scoring.pair_priority
    if outcome.depth:
        return COMBO_TARGET, scoring.combo_priority
    if outcome.pair_color:
        return ROLLBACK_ELIM_TARGET, scoring.rollback_elim_priority
    return ELIM_TARGET, scoring.elim_priority


def _forced_insert(
    groups: tuple[Cluster, ...], hits: dict[int, Hit], start_distances: dict[int, float]
) -> TargetCandidate | None:
    if not hits:
        return None
    # Surrounded. Avoid splitting a large run and avoid the leading edge.
    index = min(hits, key=lambda i: (groups[i].size, start_distances[i], -hits[i].quality))
    hit = hits[index]
    return TargetCandidate(
        x=hit.point.x,
        y=hit.point.y,
        score=0.0,
        target_type=DISCARD_TARGET,
        reason="surrounded; verified first contact on an early short run",
    )


def evaluate_shots(
    *,
    world: WorldState,
    level: LevelRuntimeAssets,
    bounds: tuple[int, int],
    scoring: TargetScoringParams,
    coins: tuple[Point, ...],
    coin_params: CoinScoringParams,
    discard_params: DiscardParams,
    motion: TrackMotion | None,
    bullet_speed: float,
    rescue: bool,
    endgame: bool,
    pending_shot: PendingShot | None = None,
) -> Opportunities:
    """Jointly evaluate current and next colors after first-contact validation."""
    current = world.launcher.current_ball
    following = world.launcher.next_ball
    if not world.entities or current == UNKNOWN_COLOR:
        return Opportunities()
    tracks = {track.track_id: track for track in level.geometry.tracks}
    frog = level.topology.frog_pivot
    groups = world.clusters
    colors = {current, following} - {UNKNOWN_COLOR}
    membership = {}
    available: set[int] = set()
    starts: dict[int, float] = {}
    remaining: dict[int, float] = {}
    temporarily_locked = False
    for i, group in enumerate(groups):
        for entity in group.entities:
            membership[entity] = i
        track = tracks.get(group.track_id)
        if (
            not group.entities
            or group.color == UNKNOWN_COLOR
            or group.visibility_region < 0
            or not track
            or not 0 <= group.start_idx <= group.end_idx < len(track.cumulative_distances)
        ):
            continue
        distances = track.cumulative_distances
        starts[i] = distances[group.start_idx]
        remaining[i] = distances[-1] - distances[group.end_idx]
        if _blocked(group, scoring):
            temporarily_locked |= group.color in colors
        else:
            available.add(i)
    if not remaining:
        return Opportunities()
    eligible = {i for i in available if groups[i].color in colors}
    matched = (
        pending_shot.matching_group(world, level, scoring.current_time) if pending_shot else None
    )
    pushes = forecast_push(pending_shot, matched, world, level, scoring.current_time)
    setup = None
    if (
        pending_shot
        and pending_shot.target.target_type == PAIR_TARGET
        and current == pending_shot.color
    ):
        setup = matched
        if setup is not None and setup in remaining:
            # Only this matching group is eligible to bypass the previous
            # shot's lock. Its location and first contact are checked again.
            eligible.add(setup)
    danger = min(remaining.values())
    scoring_coins = () if endgame or (rescue and danger < 235) else coins
    owners = [membership.get(e, -1) for e in world.entities]
    positions = []
    for entity, owner in zip(world.entities, owners, strict=True):
        track = tracks.get(entity.track_id)
        if track is None:
            positions.append((entity.x, entity.y))
            continue
        distance = math.hypot(entity.x - frog.x, entity.y - frog.y)
        flight = contact_delay(distance, bullet_speed)
        push = 0.0
        if pending_shot and owner in pushes:
            after = scoring.current_time + flight - pending_shot.contact
            push = pushes[owner] * min(1.0, max(0.0, after / 0.15))
        positions.append(
            project_ball(entity, track, motion, flight, 0.0 if endgame else 21.0, push)
        )

    hits = trace_shots(
        frog=frog,
        entities=world.entities,
        tracks=tracks,
        positions=positions,
        owners=owners,
        eligible=eligible,
        active_coins=scoring_coins,
        reward_gaps=not endgame,
        bounds=bounds,
    )
    # The previous shot may still be in flight. Recheck all other blockers
    # and keep already playable shots on the ordinary, observed board.
    through: set[int] = set()
    pending_coins: set[Point] = set()
    if (
        pending_shot
        and pending_shot.target.target_type != PAIR_TARGET
        and not rescue
        and not endgame
    ):
        clears = matched
        if clears is not None:
            behind = {
                i
                for i in eligible
                if i != clears
                and i not in hits.groups
                and groups[i].color == current
                and groups[i].size >= 2
            }
            hidden = tuple(p for p in scoring_coins if p not in hits.coins)
            keep = [i for i, owner in enumerate(owners) if owner != clears]
            if behind or hidden:
                after = trace_shots(
                    frog=frog,
                    entities=tuple(world.entities[i] for i in keep),
                    tracks=tracks,
                    positions=[positions[i] for i in keep],
                    owners=[owners[i] for i in keep],
                    eligible=behind,
                    active_coins=hidden,
                    reward_gaps=True,
                    bounds=bounds,
                )
                for i, hit in after.groups.items():
                    if hit.quality >= 0.8:
                        through.add(i)
                        hits.groups[i] = replace(hit, index=keep[hit.index])
                for coin, hit in after.coins.items():
                    if hit.quality >= 0.85:
                        pending_coins.add(coin)
                        hits.coins[coin] = hit
    if setup in hits.groups and hits.groups[setup].quality < 0.77:
        if setup not in available:
            del hits.groups[setup]
        setup = None
    outcomes = {
        i: cascade(groups, i, tracks[groups[i].track_id], added_at=setup if i == setup else None)
        for i in hits.groups
    }
    # The second color must already be visible in the launcher. Treat a
    # possible gap as a bonus only, then re-check on the next decision.
    opens_next: set[int] = set()
    if not rescue and not endgame and following != UNKNOWN_COLOR:
        for front, back in hits.opens_group:
            if front not in outcomes or back in hits.groups or groups[back].size < 2:
                continue
            first = groups[front].color
            second = following if first == current else current
            result = outcomes[front]
            if (
                result.removed
                and not result.depth
                and not result.pair_color
                and groups[back].color == second
                and hits.groups[front].quality >= 0.88
            ):
                opens_next.add(front)
    now: list[TargetCandidate] = []
    later: list[TargetCandidate] = []
    for i, hit in hits.groups.items():
        group = groups[i]
        outcome = outcomes[i]
        kind, preference = _kind(outcome, scoring)
        secondary = following if group.color == current else current
        pressure = max(0.0, 1.0 - remaining[i] / 480)
        if not outcome.removed:
            value = 25 + _setup_value(groups, i, outcomes, secondary, endgame, level, hit.quality)
            if pressure:
                value *= max(0.15, 1 - pressure)
        else:
            value = _utility(outcome, endgame)
            value += _powerup_value(groups, i, outcome.depth, rescue, endgame)
            if outcome.pair_color:
                value += 48 if outcome.pair_color == secondary else 20
            if i in hits.opens_coin:
                # Re-evaluate the coin next frame. A pending cascade can
                # close this opening before a scripted second shot arrives.
                value += 170 if not rescue else 45
            if not endgame:
                value += hit.gap_bonus
                if i in opens_next:
                    value += 58
            if pressure:
                value += pressure * (335 + (135 if outcome.pair_color or outcome.depth else 0))
        distance = math.hypot(hit.point.x - frog.x, hit.point.y - frog.y)
        if i in through or i == setup:
            value *= 0.82
        value *= hit.quality**2 * _preference(preference) / (1 + distance / 1400)
        target = TargetCandidate(
            x=hit.point.x,
            y=hit.point.y,
            score=value,
            target_type=kind,
            track_id=group.track_id,
            visibility_region=group.visibility_region,
            track_idx=world.entities[hit.index].track_idx,
            cluster_start_idx=group.start_idx,
            cluster_end_idx=group.end_idx,
            combo_depth=outcome.depth,
            hit_quality=hit.quality,
            depends_on_previous=i in through or i == setup,
            reason=(
                f"first contact {group.color} removed={outcome.removed} depth={outcome.depth} "
                f"quality={hit.quality:.2f} gap={hit.gap_bonus:.0f} end={remaining[i]:.0f}"
                + (" through opening" if i in through else "")
                + (" completing pair" if i == setup else "")
                + (" opens second shot" if i in opens_next else "")
            ),
        )
        (now if group.color == current else later).append(target)
    for coin, hit in hits.coins.items():
        now.append(
            TargetCandidate(
                x=hit.point.x,
                y=hit.point.y,
                score=(125 if rescue else 460)
                * _preference(coin_params.coin_priority)
                * hit.quality
                * (0.82 if coin in pending_coins else 1.0),
                target_type=DIRECT_COIN_TARGET,
                coin_x=coin.x,
                coin_y=coin.y,
                hit_quality=hit.quality,
                depends_on_previous=coin in pending_coins,
                reason="coin through opening"
                if coin in pending_coins
                else "coin visible on predicted flight path",
            )
        )

    now.sort(key=lambda item: item.score, reverse=True)
    later.sort(key=lambda item: item.score, reverse=True)
    if now or later or temporarily_locked or not discard_params.enabled:
        return Opportunities(tuple(now), tuple(later))

    exit_point = unobstructed_exit(frog, positions, bounds, discard_params.min_gap)
    if exit_point is not None:
        return Opportunities(
            discard=TargetCandidate(
                x=exit_point.x,
                y=exit_point.y,
                score=0.0,
                target_type=DISCARD_TARGET,
                reason="no reachable match; widest open exit",
            )
        )
    exposed = trace_shots(
        frog=frog,
        entities=world.entities,
        tracks=tracks,
        positions=positions,
        owners=owners,
        eligible=available,
        active_coins=(),
        reward_gaps=False,
        bounds=bounds,
    )
    return Opportunities(discard=_forced_insert(groups, exposed.groups, starts))
