"""Read stable HUD cues of the 640x480 game, including dynamic maps."""

import re
from dataclasses import dataclass

import cv2
import numpy as np

# Number of yellow pixels per column in the native 10-pixel LVL font.
# A = 10. Require the whole prefix and separator to distinguish adjacent
# strokes such as 1-1, 11-1 and partially obscured numerals.
_LEVEL_PROFILES = {
    "594": 1,
    "257A75": 2,
    "246AA6": 3,
    "24549992": 4,
    "276885": 5,
    "46975664": 6,
    "1356631": 7,
    "1366631": 7,
    "1356632": 7,
    "1366632": 7,
    "68A4A73": 8,
    "35747963": 9,
    "5940488646874": 10,
    "5940594": 11,
    "5940257A75": 12,
    "5940246AA6": 13,
}


def read_level_label(frame: np.ndarray) -> str | None:
    """Return a native HUD label only for a complete, known glyph profile."""
    if frame.shape[0] < 16 or frame.shape[1] < 232:
        return None
    patch = frame[4:16, 168:232]
    peak = int(np.max(patch[:, 9:55, 1]))
    if peak < 90:
        return None
    limit = int(peak * 0.57) + 1
    yellow = cv2.inRange(patch, (0, limit, limit), (int(peak * 0.30), 255, 255))
    columns = np.count_nonzero(yellow, axis=0)
    profile = "".join("0123456789ABCDEF"[value] for value in columns).strip("0")
    prefix = "299A2358755541299A220000"
    if not profile.startswith(prefix):
        return None
    numbers = profile[len(prefix) :].lstrip("0")
    for glyph, chapter in _LEVEL_PROFILES.items():
        if not numbers.startswith(glyph):
            continue
        match = re.fullmatch(r"1{2,3}[12]0{1,2}([1-9A]+)", numbers[len(glyph) :])
        if match and (stage := _LEVEL_PROFILES.get(match[1])) and stage <= 7:
            return f"{chapter}-{stage}"
    return None


# Width, height, area and ink in the first four rows of each digit. A score
# popup covering the bottom of a 6 can produce exactly the total area of a 9.
_LIFE_DIGITS = {
    (14, 15, 124, 33): 0,
    (5, 13, 45, 14): 1,
    (10, 15, 85, 30): 2,
    (10, 15, 86, 22): 3,
    (13, 14, 98, 20): 4,
    (9, 15, 83, 24): 5,
    (11, 15, 96, 14): 6,
    (10, 15, 64, 35): 7,
    (11, 15, 105, 26): 8,
    (11, 15, 88, 26): 9,
}


def read_lives(frame: np.ndarray) -> int | None:
    """Read extra-life icons or the numeric multiplier from a native HUD strip."""
    if frame.shape[0] < 24 or frame.shape[1] < 105:
        return None
    b, g, r = cv2.split(frame[4:23, 53:104])
    ink = np.uint8((r > 170) & (g > 150) & (b < 66))
    if not ink.any():
        icons = []
        for x in (28, 54, 80):
            _, g, r = cv2.split(frame[3:24, x : x + 22])
            icons.append(int(np.count_nonzero((g > 160) & (r < 120))))
        count = sum(100 <= area <= 116 for area in icons)
        if count and all(area >= 100 for area in icons[:count]) and not any(icons[count:]):
            return count
        return None
    stats = cv2.connectedComponentsWithStats(ink)[2][1:]
    glyphs = sorted(row.tolist() for row in stats if row[-1] >= 12)
    if len(glyphs) not in {2, 3} or glyphs[0] != [6, 5, 9, 10, 65]:
        return None
    result = 0
    for x, y, w, h, area in glyphs[1:]:
        top = cv2.countNonZero(ink[y : y + 4, x : x + w])
        digit = _LIFE_DIGITS.get((w, h, area, top))
        if digit is None:
            return None
        result = result * 10 + digit
    return result if result >= 4 else None


@dataclass
class LifeTracker:
    """Debounce two matching readings, preserving the last trusted counter."""

    confirmed: int | None = None
    pending: int | None = None
    losses: int = 0

    def observe(self, value: int | None) -> bool:
        if value is None or self.pending != value:
            self.pending = value
            return False
        if self.confirmed == value:
            return False
        if self.confirmed is not None and value < self.confirmed:
            self.losses += self.confirmed - value
        self.confirmed = value
        return True


@dataclass(frozen=True)
class PlayfieldEvidence:
    """Short-lived evidence for blinking meter and intermittent rescue warnings."""

    green_until: float = 0.0
    danger_at: float | None = None

    def update(
        self, *, now: float, full: bool | None, danger: bool
    ) -> tuple["PlayfieldEvidence", bool | None, bool]:
        # A full meter flashes green and orange for about two seconds.
        # One complete flash cycle is enough. A subsequent reset must clear it.
        green_until = now + 0.42 if full else self.green_until
        # A flying shot can be projected onto the exit track for a single
        # frame. Require a second observation, bounded in real time.
        confirmed = danger and self.danger_at is not None and 0 < now - self.danger_at < 0.16
        state = PlayfieldEvidence(green_until, now if danger else None)
        return state, True if now < green_until else full, confirmed


def playfield_visible(frame: np.ndarray) -> bool:
    """Require the lit MENU sign. Dialogs and pause darken it by half."""
    if frame.shape[:2] != (480, 640):
        return False
    sign = frame[5:18, 545:615]
    yellow = (sign[:, :, 2] > 180) & (sign[:, :, 1] > 135) & (sign[:, :, 0] < 110)
    # The loading screen has bright sky across the entire sign rectangle.
    if not 100 <= np.count_nonzero(yellow) <= 680:
        return False
    # The "Get Ready" dialog after resuming a save leaves the whole board
    # and its HUD lit. Do not fire at the still-visible marbles behind it.
    button = frame[174:194:4, 212:431:5]
    b, g, r = (button[:, :, i] for i in range(3))
    if np.count_nonzero((g > 121) & (g > r) & (g > b)) >= button.shape[0] * button.shape[1] * 0.95:
        return False
    # Temple intermissions keep the lit sign above a navy dialogue screen.
    # Leave their CONTINUE button to the UI matcher.
    panel = frame[270:360:10, 242:598:12]
    blue, green, red = (panel[:, :, i] for i in range(3))
    return bool(
        np.count_nonzero((blue >= 34) & (blue <= 62) & (green < 9) & (red < 9))
        < panel.shape[0] * panel.shape[1] * 0.80
    )


def meter_full(frame: np.ndarray) -> bool | None:
    """Green means spawning has finished. Do not infer that from a tunnel."""
    if frame.shape[:2] != (480, 640):
        return None
    band = frame[6:14, 414:466]
    b, g, r = (band[:, :, i] for i in range(3))
    if np.count_nonzero((g > 150) & (r < 105) & (b > 60)) > band.shape[1] * 4:
        return True
    if np.count_nonzero((r > 65) & (b < 95)) > band.shape[1] * 4:
        return False
    return None
