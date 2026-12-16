<p align="right"><a href="README.md">English</a> | <a href="README.zh-CN.md">简体中文</a></p>

# Buckshot Roulette Tracker

[![Python](https://img.shields.io/badge/python-3.10%2B-blue)](https://www.python.org/)
![Platform](https://img.shields.io/badge/platform-Windows%2010%2F11-lightgrey)
[![License](https://img.shields.io/badge/license-MIT-green)](LICENSE)
![Tests](https://img.shields.io/badge/tests-260%20passing-brightgreen)
[![Release](https://img.shields.io/github/v/release/lorlike/buckshot-tracker)](https://github.com/lorlike/buckshot-tracker/releases)

A read-only overlay for the single-player mode of **Buckshot Roulette**. It reads the shell
sequence from the running game process and shows the remaining shells, the odds for the next
shot, the current phase and an event log — without injecting into the game and without touching
any game file.

## Overview

Buckshot Roulette Tracker is a small Tkinter window that stays on top of the game. A background
thread opens the game process with `PROCESS_VM_READ` only, locates the `ShellSpawner` node inside
Godot's memory, and publishes a fresh state snapshot to the UI. Nothing is written to the game
process, no DLL is injected, no intermediate files are created and no second process is spawned:
closing the tracker leaves nothing behind.

The tracker is equally usable as a **manual notepad**. When the game is not running, or when a
game update changes the memory layout, the overlay falls back to manual mode and you mark shots
yourself with the mouse or the hotkeys.

## Features

- **Automatic mode** — shells, counts, next-shot probability, round id and phase are read from
  the game in real time (default sample rate 50 Hz, UI refresh 10 Hz).
- **Manual mode** — the same overlay works without the game: mark shots, beer, inverter,
  magnifier and phone results by hand. The two modes share one state machine, so switching
  between them keeps your marks.
- **Shell strip** — one box per shell in the chamber. Left click marks *live*, right click marks
  *blank*, clicking the same button again clears the mark. Live is red, blank is blue, unknown is
  grey, and the next shell has a gold border. Marks only change what you *know*; they never
  change the remaining counts.
- **Automatic marking** — magnifier and phone results are marked for you, even in automatic
  mode. Known marks shift forward as shells leave the chamber, and the mark in the chamber is
  flipped when an inverter is played.
- **Event log** — connection changes, round starts, shots, beer, inverter, magnifier, phone,
  items and reloads, one line each. An inverter is logged as “the shell in the chamber was
  flipped” and never reveals the shell type, even with ESP on.
- **Automatic mode guards** — while a round is sampled, the manual fire/item buttons and undo are
  disabled; when the data goes stale (`stale_seconds` + 1.5 s) the overlay returns to manual mode
  and re-enables them, keeping every mark.
- **Global hotkeys** — every action is bound to a key, with automatic fallback when a key is
  already taken by another application.
- **Overlay ergonomics** — always on top, adjustable opacity, collapsible log, advanced panel and
  a click-through mode so the window never blocks the game.
- **ESP toggle** — off by default. When enabled, the whole chamber order (not just the next
  shell) is displayed.
- **Diagnostics** — `--diagnose` prints the connection stage, PID, located addresses, a raw
  sample and the derived state, with meaningful exit codes.
- **No third-party dependencies** — standard library only, including `tkinter`.

## How it works

1. A background thread looks up the PID of `Buckshot Roulette` by exact process name, opens it
   read-only, verifies it is a native 64-bit process (WOW64 is rejected), and scans for the
   `ShellSpawner` GDScript object and its member slots. A PID change triggers a reconnect.
2. Each sample reads `sequenceArray` (remaining shells), `tempSequence` (the full sequence of the
   round), `RoundManager.currentRound` and the item array, the `DealerIntelligence` flags, and the
   `dialogueUI` label text used to decode burner-phone results.
3. Two consecutive identical samples are required (debouncing) before `ShellTracker` derives the
   round, the events and the phase. Attaching at any moment — at round start, mid-round, during a
   reload animation or after a reconnect — yields a complete snapshot from memory: `initial` comes
   from `tempSequence`, `remaining` from `sequenceArray`, and `round_id` from `currentRound`.
4. The connection stage is tracked explicitly: *disconnected (manual)*, *connected, waiting for a
   round* and *connected*. Already-read fields are re-validated on every sample, and repeated
   failures mark the located addresses stale and trigger a rescan with exponential backoff
   (1.5 s up to 6 s). When the process exits, the handle is closed and the overlay drops to manual
   mode immediately.
5. The UI thread polls the latest snapshot, merges it with your manual marks and redraws. Data
   older than `stale_seconds` (3 s by default, with a 1.5 s grace period) is treated as stale: the
   overlay falls back to manual mode and keeps every mark.

The process handle is opened with `PROCESS_VM_READ | PROCESS_QUERY_INFORMATION` only — no write
access and no remote thread creation, so the tracker cannot modify the game by construction.
Offsets and validation details are documented at the top of `app/memory.py`.

### State model

- `ShellState`: `ts / seq / in_game / round_id / initial / remaining / chamber / current / phase / event`.
- `event.type`: `round_start`, `shot` / `beer` (`sequenceArray` shrank by one), `inverter`
  (length unchanged, only `chamber[0]` flipped), `magnifier`, `phone`, `item`, `reload`.
- `phase`: `player`, `dealer`, `item`, `idle`, `unknown`.
- With ESP off, `chamber` is empty, `current` is `None` and an `inverter` event carries no value:
  the shell order is never leaked. Counts, phase and events are unaffected.

**Mark lifecycle.** A genuinely new round (a new `round_id`, a new `round_start` event and
`in_game`) clears all manual marks from the previous round. Gaps inside a round (temporary
`in_game = false`, empty chamber), reconnects, re-attaches and shells leaving the chamber keep the
marks, shifted to their new position.

## Requirements

- Windows 10 or 11, 64-bit.
- Python 3.10+ with `tkinter` (standard library only, no `pip install` needed) — or the prebuilt
  `BuckshotTracker.exe` from the [releases page](https://github.com/lorlike/buckshot-tracker/releases).
- Buckshot Roulette **v2.2.0.6** (Godot 4.1.1, 64-bit) for automatic mode.
- The tracker must run as the same Windows user as the game, with equal or higher privileges. If
  the game runs as administrator, the tracker must too, otherwise `OpenProcess` fails.
- Windowed or borderless mode; an exclusive fullscreen game may cover the overlay.

## Usage

Run from source:

```powershell
pythonw -m app                         # start the overlay without a console window
python -m app                          # start the overlay with a console (useful for tracebacks)
python -m app --diagnose               # diagnostics only: process, locating, sampling, state
python -m app --diagnose --pid 12345   # target a specific PID
python -m app --config path\to\config.json
```

Run the packaged build:

```powershell
BuckshotTracker.exe                    # same as `pythonw -m app`
BuckshotTracker.exe --diagnose         # writes diagnose.txt next to the exe (windowed build)
```

The game may be started before or after the tracker. The status bar always shows one of three
connection stages:

| Stage | Meaning |
| --- | --- |
| Disconnected (manual) | No game process found; every action is manual. |
| Connected, waiting for a round | The process is open but `ShellSpawner` does not exist yet (menu, shop, results screen). Rescans with backoff. |
| Connected | A round is being sampled and the overlay is in automatic mode. |

`--diagnose` prints the connection stage, the PID, whether locating succeeded, the executable
path and version, a raw sample and the derived state. Exit codes: `0` connected and sampling,
`1` process not found / not openable / unsupported, `2` locating failed or no sample yet.

`config.json` is written when the overlay exits (window geometry, click-through, hotkeys). Delete
it to restore the defaults. When running the packaged build, both `config.json` and
`diagnose.txt` are written next to the executable, never into the temporary extraction directory.

## Hotkeys

All hotkeys are global and can be changed in the `hotkeys` section of `config.json`
(an empty string disables the binding).

| Hotkey | Config key | Action |
| --- | --- | --- |
| F1 / F2 | `live` / `blank` | Current shell was fired and was live / blank |
| F3 | `beer` | Beer: eject the current shell |
| F4 | `inverter` | Inverter: flip the shell in the chamber |
| F5 / F6 | `magnifier_live` / `magnifier_blank` | Magnifier: the current shell is live / blank |
| F7 | `phone` | Phone: open the position dialog |
| F8 | `undo` | Undo the last action |
| F9 | `click_through` | Toggle click-through |
| F10 | `toggle_visible` | Show / hide the window |
| F11 | `esp` | Toggle ESP (always off at startup) |
| F12 | `quit` | Quit and save `config.json` |
| — | `new_round` | New round (unbound by default) |

If a hotkey is already registered by another application, a fallback is used (F11 → `Ctrl+Alt+E`;
F9, F10 and F12 → `Ctrl+Alt+*`; quit additionally falls back to `Ctrl+Q`). The effective binding is
shown on the button, in the footer and in the log. While click-through is enabled the window
ignores the mouse, so F9, F10, F11 and F12 are the only way to control it.

## Configuration

`config.json` is plain JSON. Missing or invalid entries fall back to the defaults:

```jsonc
{
  "hotkeys": { "live": "F1", "blank": "F2", "...": "see the table above" },
  "window": {
    "x": 60, "y": 60, "width": 360, "height": 570,
    "log_expanded": true, "advanced_expanded": false,
    "click_through": false, "alpha": 0.94
  },
  "poll_hz": 10,          // UI refresh rate
  "stale_seconds": 3.0    // data older than this is considered stale
}
```

## Building

The release executable is a single-file, console-less PyInstaller build. On a development
machine with Python 3.12–3.14 and a working `tkinter`:

```powershell
python -m pip install pyinstaller
python -m PyInstaller --onefile --windowed --name BuckshotTracker `
    --icon assets\BuckshotTracker.ico buckshot_tracker.py
```

The result is `dist\BuckshotTracker.exe` (about 10–12 MB, verified with Python 3.14 and
PyInstaller 6.22). `dist/`, `build/`, `*.spec`, `.build-venv/` and `diagnose.txt` are ignored by
git. Pushing a `v*` tag makes the release workflow build the exe on `windows-latest` and attach it
to the matching GitHub release.

Known PyInstaller caveats: single-file executables are sometimes flagged by antivirus software
(add an exclusion if needed), the first start extracts to `%TEMP%` and is 1–2 seconds slower than
running from source, and the executable inherits the privilege requirements described above.

## Development

```
app/
  __main__.py       # entry point: python -m app [--diagnose] [--config PATH] [--pid N]
  memory.py         # Win32 read-only memory access, Godot layout, locating, sampling thread
  tracker.py        # pure logic: marking state machine, probability, event descriptions
  overlay.py        # Tkinter overlay, config.json, global hotkeys, click-through, DPI
tests/
  test_logic.py     # state machine and session behaviour
  test_memory.py    # layout/locating/sampling against synthetic memory images
  test_ui.py        # overlay behaviour without a desktop session
  fakes.py          # fake game memory used by the tests
buckshot_tracker.py # PyInstaller entry point (equivalent to python -m app)
assets/             # application icon
```

Run the test suite (standard library `unittest`, no dependencies):

```powershell
python -m unittest discover -s tests   # 260 tests; GUI tests skip without a desktop session
python -m compileall -q app tests
```

## Limitations

- **Version sensitive.** Offsets and slots were measured on Buckshot Roulette v2.2.0.6
  (Godot 4.1.1 stable, 64-bit). A game update can invalidate them; `--diagnose` then reports a
  locating failure and the overlay stays in manual mode. 64-bit only.
- **Single player only.** Multiplayer is not supported.
- `ShellSpawner` only exists during a round, so it cannot be located in the menu or on the
  results screen. This is normal — the overlay shows *connected, waiting for a round* and rescans
  with backoff. Entering a round attaches to the current progress; the tracker does not need to be
  running from the start of the round.
- **Events are inferred from sample differences.** `magnifier` takes the shell type from
  `chamber[0]`, `phone` parses the dialogue label text, and `shot` / `beer` are derived from the
  dealer AI flags and item phases, so extreme timings can produce slight deviations.
- **Phone results** rely on the dialogue text. If the text does not change, appears too late,
  does not match the built-in localisation table (17 languages of v2.2.0.6), or only one shell is
  left, the tracker asks you to mark the shell manually instead of guessing.
- **Repeated items.** The game de-duplicates same-named items in `playerCurrentTurnItemArray`, so
  using the same item twice in one round is only detected the first time.
- **Overlay visibility.** An exclusive fullscreen game may cover the window; use windowed or
  borderless mode.
- **Read-only.** The tracker never modifies the game or its files. Nothing is left behind after
  exiting; files created by older versions (`shell_state.json`, `esp_flag.txt`) may be deleted.

## License

Released under the [MIT License](LICENSE). Copyright (c) 2025 lorlike.

This project is an unofficial fan tool and is not affiliated with or endorsed by the developers
of Buckshot Roulette.
