# Testing multi-material: a call for testers

print-warden plans to support multi-material printers (roadmap Phase 23): each lane or tool gets its own Spoolman
spool, material is checked per tool before a start, the slice uses each filament, and usage comes off every spool.
We don't have the hardware, so this branch (`multi-material`) is where that work happens. What we need first is
recordings from real machines.

## Who can help

You run Klipper and Moonraker with one of these:

- **Box Turtle** or another unit driven by Armored Turtle's **AFC-Klipper add-on**
- **ERCF**, Tradrack or another unit driven by **Happy Hare**
- a **toolchanger** (StealthChanger, TapChanger, or similar `toolchanger` / `tool` objects)
- a toolhead swap with several extruders (for example the Co Print KCM / ChromaHead set on an Artillery Sidewinder X4)

You don't have to run print-warden itself. Recording is read-only: it never sends G-code, never touches a file, and
never starts or stops anything.

## Recording a print

You need [uv](https://docs.astral.sh/uv/) and a machine that can reach the printer's Moonraker.

```bash
git clone -b multi-material https://github.com/moellere/print-warden
cd print-warden
cat > rec.yaml <<'YAML'
printers:
  mine:
    moonraker: http://<printer-host>:7125
YAML
uv run print-warden record --config rec.yaml --printer mine --minutes 240
```

Start the recorder first, then start the print. It waits for a print to begin, writes every status update until
the print ends, and saves a `mine-<time>.jsonl` file. The most useful recordings, in this order:

1. **A two-colour print that finishes**, with at least a few tool or lane changes.
2. **A load or unload that fails**, or a runout in the middle of a print, if your unit hits one naturally.
3. **A cancel** in the middle of a multi-colour print.

## What a recording contains, and what to check before you share it

File names are replaced with `recorded-<n>.gcode`, so no job or model names leave your machine. The recording does
contain:
- the printer's parsed Klipper settings (`configfile`), including pin names;
- the console lines Moonraker kept (`gcode_store`);
- the state of your MMU or toolchanger objects (`AFC*`, `mmu*`, `toolchanger`, `tool *`, `extruder1`, …).

Klipper configs don't normally hold secrets, but read the file before you share it if your macros embed anything
private.

## Sending it

Open an issue at https://github.com/moellere/print-warden/issues titled **"Multi-material recording: <your
setup>"**, attach the `.jsonl` (zip it if it's large), and say:
- which unit and software you run (AFC, Happy Hare or a toolchanger) and its version;
- how many lanes or tools you have, and which were loaded;
- what happened in the print (finished, failed load, runout, cancel).

Each recording becomes a replay test. The warden's multi-material support is built against those replays first,
and a tester validates it live once it works there.
