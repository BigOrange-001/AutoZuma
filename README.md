# AutoZuma Next

AutoZuma Next is a visual player for the 640×480 Windows version of Zuma Deluxe.

The default ACE strategy runs at a target of 30 frames per second. It estimates
movement from consecutive frames, predicts the first collision on each aiming
ray, and compares immediate clears with swaps, cascades, power-ups and coins.
Switch off **ACE strategy** to use the earlier greedy scorer with the current
vision pipeline. The original source snapshot is tagged
[`archive-original-deea442`](https://github.com/BigOrange-001/AutoZuma/tree/archive-original-deea442).

See [ACE runs and offline replay](docs/ace.md) for measurement commands and limitations.

## Initial Repository Layout

```text
AutoZumaNext/
  assets/        # Migrated level assets and topology data.
  docs/          # Refactor notes and design records.
  src/autozuma/  # New implementation package.
  tests/         # Unit and replay regression tests.
```

See `docs/assets.md` for the migrated visual/topology asset inventory.
See `docs/session_handoff.md` for the current refactor status and next-step guidance.
See `docs/development_overview.md` for the current code-level runtime and capability baseline.
See `AGENTS.md` for repository test policy and targeted test commands.

## Launch

On Windows, double-click `launcher.bat` from the repository root to start the GUI.

Equivalent command:

```powershell
.\.venv\Scripts\python -m autozuma.gui.app
```

Default runtime controls:

- `F1`: Arm/Safe toggle.
- `F2`: save a debug snapshot.
- `F3`: force Safe.

The GUI also has matching buttons. F1/F2/F3 are polled as global Win32 hotkeys,
so they work while the game window has focus.

## Completed-level grade collection

When the existing UI automation detects the green `OK` button on a completed-level
`STATS` screen, AutoZuma now reads and archives the result before clicking the button.
The parser anchors every STATS field to the detected OK-button position, so dragging
the result panel does not change the field locations.

With virtual mouse enabled (the default), gameplay, menus and result dialogs use
only the verified game window. The game must be windowed, unminimized and render
its 640×480 client. Explicitly disabling virtual mouse selects the legacy physical
input driver.

Results are created lazily under `grade/`:

- One append-only CSV per campaign level, for example `grade/1-1.csv`.
- One source screenshot per recorded row under `grade/screenshots/<level>/`.
- One GAME OVER CSV per failed campaign level under `grade/gameover/`, with
  matching screenshots under `grade/gameover/screenshots/<level>/`.
- Failed OCR evidence under `grade/failed/` after the configured retry limit.

CSV rows contain only values read from the result screen. The level is encoded by
the CSV filename, so timestamps, internal map IDs, screenshot paths, OCR diagnostics,
and runtime parameter snapshots are not written into the table. Campaign IDs are
accepted only for levels 1-1 through 3-5, 4-1 through 6-6, 7-1 through 12-7, and
13-1.

While the session is detecting rather than actively playing, AutoZuma also checks
for the Adventure stage menu. A screen is accepted only when both `ADVENTURE` and
`PLAY` are recognized; AutoZuma then clicks the stage doorway at the configured
640×480 client coordinate `(251, 335)`. Repeated clicks are throttled.

## Migration Rule

Do not bulk-copy prototype modules directly into this repository. Move behavior in small slices, with replay checks or review notes for each important migration.
