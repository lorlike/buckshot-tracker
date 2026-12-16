# Buckshot Roulette Tracker

[English](README.md) | [简体中文](README.zh-CN.md)

[![Python](https://img.shields.io/badge/python-3.10%2B-blue)](https://www.python.org/)
![Platform](https://img.shields.io/badge/platform-Windows%2010%2F11-lightgrey)
[![License](https://img.shields.io/badge/license-MIT-green)](LICENSE)
![Tests](https://img.shields.io/badge/tests-203%20passing-brightgreen)
[![Release](https://img.shields.io/github/v/release/lorlike/buckshot-tracker)](https://github.com/lorlike/buckshot-tracker/releases)

A read-only overlay for the single-player mode of **Buckshot Roulette**: it reads the shell sequence from
the running game and shows remaining shells, next-shot odds, phase and an event log — without touching the game.

## How it works

```mermaid
flowchart LR
    A["Buckshot Roulette<br/>read-only process memory"] --> B["Sampling thread<br/>locate ShellSpawner · 50 Hz · debounce"]
    B --> C["State machine<br/>round · events · phase"]
    C --> D["Overlay<br/>counts · next-shot odds · shell strip · log"]
```

- The process is opened with `PROCESS_VM_READ | PROCESS_QUERY_INFORMATION` only: the tracker cannot
  write to the game, inject a DLL or spawn another process; two identical samples are required before
  a state is accepted, and attaching at any time (round start, mid-round, reload, reconnect) yields a
  full snapshot.

## Features

- **Counts & odds** — remaining live/blank shells, round id and phase, plus next-shot probability
  (`live / total`, or 100% / 0% when the shell in the chamber is known).
- **Shell strip** — one box per shell. Left click marks *live*, right click marks *blank*, click
  again to clear. Red = live, blue = blank, grey = unknown, gold border = next shell; marks only
  record what you know and never change the counts.
- **Automatic marking** — magnifier and phone results are marked for you; marks shift forward as
  shells leave the chamber, flip on an inverter, and clear when a new round starts.
- **Event log** — connection changes, round starts, shots, beer, inverter, magnifier, phone and
  items. An inverter is logged as “the shell in the chamber was flipped” and never reveals the type.
- **Overlay** — always on top, adjustable opacity, collapsible log, click-through, global hotkeys
  with automatic fallbacks, and an **ESP toggle** (off at every start) for the whole chamber order.

## Requirements

- Windows 10 or 11, 64-bit.
- Python 3.10+ with `tkinter` (standard library only) — or the prebuilt `BuckshotTracker.exe` from
  [Releases](https://github.com/lorlike/buckshot-tracker/releases).
- Buckshot Roulette **v2.2.0.6** (Godot 4.1.1, 64-bit).
- Run the tracker as the same Windows user as the game, with equal or higher privileges; use
  windowed or borderless mode, as an exclusive fullscreen game may cover the overlay.

## Usage

```powershell
pythonw -m app                        # start the overlay without a console
python -m app                         # same, with a console for tracebacks
python -m app --diagnose              # diagnostics: process, locating, sampling, state
python -m app --diagnose --pid 12345  # target a specific PID
BuckshotTracker.exe                   # prebuilt build, same as `pythonw -m app`
BuckshotTracker.exe --diagnose        # writes diagnose.txt next to the exe
```

The game may be started before or after the tracker. The status bar shows one of three stages:
*Disconnected*, *Connected, waiting for a round* (`ShellSpawner` does not exist yet; rescans with
backoff) and *Connected*. `--diagnose` exit codes: `0` connected and sampling, `1` process not
found / not openable / unsupported, `2` locating failed or no sample yet.

`config.json` is written on exit (window geometry, click-through, hotkeys); delete it to restore the
defaults. The prebuilt exe reads and writes `config.json` and `diagnose.txt` next to the executable.

## Hotkeys

All hotkeys are global and configurable in `config.json` (an empty string disables the binding).

| Hotkey | Config key | Action |
| --- | --- | --- |
| F9 | `click_through` | Toggle click-through |
| F10 | `toggle_visible` | Show / hide the window |
| F11 | `esp` | Toggle ESP (off at startup) |
| F12 | `quit` | Quit and save `config.json` |

If a hotkey is already taken by another application, a fallback is used: F11 → `Ctrl+Alt+E`,
F9/F10/F12 → `Ctrl+Alt+*`, quit also `Ctrl+Q`; the effective binding is shown in the footer and log.
While click-through is enabled the window ignores the mouse, so the hotkeys are the only way to control it.

## Configuration

`config.json` is plain JSON; missing or invalid entries fall back to the defaults:

```jsonc
{
  "hotkeys": { "click_through": "F9", "toggle_visible": "F10", "esp": "F11", "quit": "F12" },
  "window": { "x": 60, "y": 60, "width": 360, "height": 570, "log_expanded": true, "click_through": false, "alpha": 0.94 },
  "poll_hz": 10, "stale_seconds": 3.0   // UI refresh rate / stale threshold
}
```

## Limitations

- **Single player only.** Events are inferred from sample differences — `shot`/`beer` from the
  dealer AI flags and item phases, `phone` from the dialogue text; extreme timings can deviate.
- **Phone results** rely on the dialogue text. If it does not change, arrives too late, is not in the
  built-in localisation table, or only one shell is left, the log asks you to mark it yourself.
- **Repeated items** — the game de-duplicates same-named items in `playerCurrentTurnItemArray`, so
  reuse in one round is only detected the first time.

## License

Released under the [MIT License](LICENSE). Copyright (c) 2025 lorlike.

This project is an unofficial fan tool, not affiliated with or endorsed by the developers of Buckshot Roulette.
