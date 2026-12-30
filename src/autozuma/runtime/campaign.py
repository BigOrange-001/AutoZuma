"""Summarize a single visual attempt without merging retries or personal bests."""

from __future__ import annotations

import csv
import json
from pathlib import Path

from autozuma.runtime.grade import is_valid_grade
from autozuma.runtime.totals import verify_clock

ADVENTURE = tuple(
    grade
    for stage in range(1, 14)
    for number in range(1, 8)
    if is_valid_grade(grade := f"{stage}-{number}")
)


def summarize_attempt(root: Path) -> dict[str, object]:
    """Build a fresh audit from complete events, even during an active run."""
    log = (root / "events.jsonl").read_text(encoding="utf-8")
    events = [json.loads(line) for line in log.splitlines() if line.strip().endswith("}")]
    results = [row for row in events if row["event"] == "stats"]
    readings = [row for row in events if row["event"] == "lives"]
    finished = next((row for row in events if row["event"] == "finish"), None)
    resumed = any(row.get("resume", False) for row in events if row["event"] == "start")
    recorded = [row["grade"] for row in results]
    times = []
    for row in results:
        elapsed = row["your_time_seconds"]
        ace = row["ace_time_seconds"]
        times.append(
            {
                "grade": row["grade"],
                "map": row["level"],
                "elapsed": elapsed,
                "ace": ace,
                "spare_seconds": ace - elapsed,
                "spare_percent": round(100 * (ace - elapsed) / ace, 1) if ace > 0 else None,
                "under_ace": elapsed < ace,
                "half_spare": 0 < elapsed * 2 <= ace,
            }
        )
    if times:
        with (root / "times.csv").open("w", newline="", encoding="utf-8") as stream:
            writer = csv.DictWriter(stream, fieldnames=list(times[0]))
            writer.writeheader()
            writer.writerows(times)
    complete = tuple(recorded) == ADVENTURE
    summary = {
        "closed": finished is not None,
        "resume_allowed": resumed,
        "recorded": len(recorded),
        "ordered_from_1_1": recorded == list(ADVENTURE[: len(recorded)]),
        "complete_sequence": complete,
        "missing": [grade for grade in ADVENTURE if grade not in recorded],
        "under_ace": sum(t["under_ace"] for t in times),
        "misses": [t["grade"] for t in times if not t["under_ace"]],
        "half_spare": sum(t["half_spare"] for t in times),
        "total_seconds": sum(t["elapsed"] for t in times),
        "winning_time_seconds": verify_clock(root, results) if complete and not resumed else None,
        "ace_seconds": sum(t["ace"] for t in times),
        "observed_life_losses": max((row["losses"] for row in readings), default=None),
        "game_overs": sum(e["event"] == "game_over" for e in events),
        "ocr_retries": sum(e["event"] == "ocr_error" for e in events),
        "finish": finished,
    }
    (root / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    return summary
