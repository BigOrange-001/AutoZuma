"""First contact of finite-radius shots against a predicted, visible ball chain."""

from __future__ import annotations

import math
from dataclasses import dataclass
from itertools import pairwise

import numpy as np

from autozuma.core.models import BallEntity, Point, TrackGeometry
from autozuma.strategy.line_of_sight import BALL_RADIUS

CONTACT_RADIUS = 2.0 * BALL_RADIUS


@dataclass(frozen=True, slots=True)
class Hit:
    """Best valid firing angle into one cluster, or into one coin."""

    point: Point
    index: int
    quality: float
    gap_bonus: float = 0.0


@dataclass(frozen=True, slots=True)
class ImpactTable:
    groups: dict[int, Hit]
    coins: dict[Point, Hit]
    opens_coin: frozenset[int]
    opens_group: frozenset[tuple[int, int]] = frozenset()


def _openings(
    along: np.ndarray,
    lateral: np.ndarray,
    length: np.ndarray,
    contact: np.ndarray,
    owners: np.ndarray,
    first: np.ndarray,
    intended: np.ndarray,
    visible: dict[int, Hit],
) -> frozenset[tuple[int, int]]:
    """Find a hidden second shot obstructed by just one removable group."""
    rows = np.flatnonzero(
        (intended >= 0) & (first >= 0) & (first != intended) & (contact + 65 < length)
    )
    if not len(rows):
        return frozenset()
    # Leave some clearance on both sides of the new gap. Include unknown
    # balls and other tracks, stopping one diameter before the goal.
    forward = along[rows]
    beyond = np.maximum(0, forward - (length[rows, None] - CONTACT_RADIUS))
    other = (owners != first[rows, None]) & (owners != intended[rows, None])
    blocked = other & (forward > 24) & (lateral[rows] ** 2 + beyond**2 < (CONTACT_RADIUS + 5) ** 2)
    return frozenset(
        (int(first[row]), int(intended[row]))
        for row in rows[~blocked.any(axis=1)]
        if first[row] in visible and intended[row] not in visible
    )


def _intersections(
    ux: np.ndarray, uy: np.ndarray, dx: np.ndarray, dy: np.ndarray
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    along = ux * dx + uy * dy
    lateral = ux * dy - uy * dx
    square = CONTACT_RADIUS**2 - lateral**2
    entry = along - np.sqrt(np.maximum(0, square))
    entry[(square < 0) | (along < 24.0)] = np.inf
    hit = np.argmin(entry, axis=1)
    return along, lateral, hit, entry[np.arange(len(hit)), hit]


def _margin(
    along: np.ndarray,
    lateral: np.ndarray,
    contact: np.ndarray,
    owner_ids: np.ndarray,
    wanted: np.ndarray,
) -> np.ndarray:
    # Clip each ray at first contact. A different track behind that point
    # matters only when its contact disk overlaps the endpoint.
    later = np.maximum(0.0, along - contact[:, None])
    clearance = lateral**2 + later**2
    clearance[(owner_ids == wanted[:, None]) | (along < 24)] = np.inf
    return np.sqrt(np.min(clearance, axis=1)) - CONTACT_RADIUS


def _gap_bonus(
    entities: tuple[BallEntity, ...],
    tracks: dict[int, TrackGeometry],
    along: np.ndarray,
    lateral: np.ndarray,
    contact: np.ndarray,
) -> np.ndarray:
    """Value only a full crossing between two ends of a visible gap.

    This is a conservative utility estimate, not an assertion that the game
    awarded points. The manual gives a range of 10–500 per gap.
    """
    bonus = np.zeros(len(contact))
    for i, (a, b) in enumerate(pairwise(entities)):
        if a.track_id != b.track_id or a.visibility_region != b.visibility_region:
            continue
        track = tracks.get(a.track_id)
        if track is None or not 0 <= a.track_idx < b.track_idx < len(track.cumulative_distances):
            continue
        span = track.cumulative_distances[b.track_idx] - track.cumulative_distances[a.track_idx]
        if not 2 * CONTACT_RADIUS < span < 220.0:
            continue
        before = np.maximum(along[:, i], along[:, i + 1]) < contact
        opposite = lateral[:, i] * lateral[:, i + 1] < 0
        beyond_frog = np.minimum(along[:, i], along[:, i + 1]) > 24.0
        bonus[before & opposite & beyond_frog] += 340 * (CONTACT_RADIUS / (span - 32)) ** 2
    return bonus


def trace_shots(
    *,
    frog: Point,
    entities: tuple[BallEntity, ...],
    tracks: dict[int, TrackGeometry],
    positions: list[tuple[float, float]],
    owners: list[int],
    eligible: set[int],
    active_coins: tuple[Point, ...],
    reward_gaps: bool,
    bounds: tuple[int, int],
) -> ImpactTable:
    """Trace candidate rays together and compare *entry* distances into balls.

    The nearest projected center may be a grazing hit, or even lie behind a
    different ball's contact surface. Local neighbors and unknown balls remain
    blockers. Only first contact with the intended run qualifies for a shot.
    """
    aims: list[tuple[float, float]] = []
    intended: list[int] = []

    def add(x: float, y: float, owner: int, offsets: tuple[int, ...]) -> None:
        dx, dy = x - frog.x, y - frog.y
        length = math.hypot(dx, dy)
        if length <= 25:
            return
        nx, ny = -dy / length, dx / length
        for offset in offsets:
            ax, ay = round(x + nx * offset), round(y + ny * offset)
            if 2 <= ax < bounds[0] - 2 and 28 <= ay < bounds[1] - 2:
                aims.append((ax, ay))
                intended.append(owner)

    for i, (x, y) in enumerate(positions):
        owner = owners[i]
        if owner not in eligible:
            continue
        add(x, y, owner, (0, -11, 11))
        ball = entities[i]
        if math.hypot(ball.x - x, ball.y - y) > 7:
            add((x + ball.x) / 2, (y + ball.y) / 2, owner, (0,))
        if i and owners[i - 1] == owner:
            px, py = positions[i - 1]
            add((x + px) / 2, (y + py) / 2, owner, (0,))
    first_coin = len(aims)
    for i, coin in enumerate(active_coins):
        add(coin.x, coin.y, -2 - i, (0, -5, 5, -10, 10, -14, 14))
    if not aims:
        return ImpactTable({}, {}, frozenset())
    if not positions:
        return ImpactTable(
            {},
            {
                p: Hit(p, -1, 1.0)
                for p in active_coins
                if 2 <= p.x < bounds[0] - 2 and 28 <= p.y < bounds[1] - 2
            },
            frozenset(),
        )

    origin = np.array([frog.x, frog.y])
    predicted = np.asarray(positions) - origin
    dx, dy = predicted.T
    ax, ay = (np.asarray(aims) - origin).T
    length = np.hypot(ax, ay)
    ux, uy = (ax / length)[:, None], (ay / length)[:, None]
    along, lateral, hit, contact = _intersections(ux, uy, dx, dy)
    rows = np.arange(len(aims))
    owner_ids = np.asarray(owners)
    wanted = np.asarray(intended)
    valid = np.isfinite(contact) & (owner_ids[hit] == wanted) & (wanted >= 0)
    margin = _margin(along, lateral, contact, owner_ids, wanted)
    alignment = np.abs(lateral[rows, hit])
    valid &= (margin > 0.75) & (alignment < 25.0)
    # Tolerate small camera/velocity errors by preferring wide, centered rays.
    quality = 0.48 + 0.31 * np.minimum(margin / 12, 1) + 0.21 * (1 - alignment / 25)
    # A cascade can stop the train before impact. Prefer a ray that still hits
    # the intended color in that case. Keep risky shots available for rescues.
    observed = np.asarray([(e.x, e.y) for e in entities]) - origin
    if np.any(np.abs(observed - predicted) > 3):
        a, b, index, stop = _intersections(ux, uy, *observed.T)
        still_clear = np.isfinite(stop) & (owner_ids[index] == wanted)
        spare = _margin(a, b, stop, owner_ids, wanted)
        center = np.abs(b[rows, index])
        reliability = (
            0.48 + 0.31 * np.clip(spare / 12, 0, 1) + 0.21 * np.maximum(0, 1 - center / 25)
        )
        quality = quality * 0.70 + np.where(still_clear, reliability * 0.30, 0.0)
    if reward_gaps:
        bonuses = _gap_bonus(entities, tracks, along, lateral, contact)
    else:
        bonuses = np.zeros(len(aims))
    groups: dict[int, Hit] = {}
    for row in np.flatnonzero(valid).tolist():
        index = int(hit[row])
        owner = owners[index]
        bonus = float(bonuses[row]) if quality[row] >= 0.72 else 0.0
        prev = groups.get(owner)
        if prev and prev.quality + 0.001 * prev.gap_bonus >= quality[row] + 0.001 * bonus:
            continue
        groups[owner] = Hit(Point(*aims[row]), index, float(quality[row]), bonus)

    coins: dict[Point, Hit] = {}
    openings: dict[Point, set[int]] = {}
    for row in range(first_coin, len(aims)):
        coin = active_coins[-2 - intended[row]]
        cx, cy = coin.x - frog.x, coin.y - frog.y
        edge = abs(cx * ay[row] - cy * ax[row]) / length[row]
        if edge > BALL_RADIUS:
            continue
        distance = math.hypot(cx, cy)
        # A near miss at the coin is a wasted turn. Reserve a small margin,
        # including for a ball whose center is just beyond the coin.
        blocking = (along[row] > 24) & (
            lateral[row] ** 2 + np.maximum(0, along[row] - distance) ** 2
            < (CONTACT_RADIUS + 2.0) ** 2
        )
        if blocking.any():
            blockers = set(owner_ids[blocking].tolist())
            if len(blockers) == 1:
                openings.setdefault(coin, set()).update(blockers & eligible)
            continue
        if coin not in coins:
            coins[coin] = Hit(Point(*aims[row]), -1, float(1.0 - edge / 65))
    opens_coin = frozenset(i for coin, ids in openings.items() if coin not in coins for i in ids)
    opens_group = (
        _openings(along, lateral, length, contact, owner_ids, owner_ids[hit], wanted, groups)
        if reward_gaps and groups
        else frozenset()
    )
    return ImpactTable(groups, coins, opens_coin, opens_group)


def unobstructed_exit(
    frog: Point, positions: list[tuple[float, float]], bounds: tuple[int, int], min_gap: float
) -> Point | None:
    """Find the widest open angular interval for a necessary discard."""
    arcs: list[tuple[float, float]] = []
    radius = max(CONTACT_RADIUS + 5.0, min_gap)
    for x, y in positions:
        dx, dy = x - frog.x, y - frog.y
        distance = math.hypot(dx, dy)
        if distance <= radius:
            return None
        theta = math.atan2(dy, dx)
        half_width = math.asin(radius / distance)
        arcs.append((theta - half_width, theta + half_width))
    if not arcs:
        return None
    arcs.sort()
    end = max(b for _, b in arcs) - math.tau
    gap = direction = 0.0
    for start, stop in arcs:
        if start - end > gap:
            gap = start - end
            direction = (start + end) * 0.5
        end = max(end, stop)
    if gap < 0.04:
        return None
    dx, dy = math.cos(direction), math.sin(direction)
    tx = ((bounds[0] - 12 if dx > 0 else 12) - frog.x) / dx if dx else math.inf
    ty = ((bounds[1] - 12 if dy > 0 else 40) - frog.y) / dy if dy else math.inf
    distance = min(tx, ty)
    if distance <= 30:
        return None
    return Point(round(frog.x + dx * distance), round(frog.y + dy * distance))
