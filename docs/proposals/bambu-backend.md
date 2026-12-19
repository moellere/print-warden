# Proposal: a Bambu Lab backend

**Status:** proposed, not scheduled. print-warden is Klipper/Moonraker-only today. This is the shape a Bambu backend
would take if a Bambu owner commits to recording prints and validating it on hardware. Until then, Bambu users are
pointed to Bambuddy and Spoolman, and are welcome to borrow print-warden's ideas (its start rules, the weigh-in check
and the bed check) and to send general fixes to its 3MF reader and Spoolman code.

The protocol details below come from the community's reverse-engineered documentation of Bambu's LAN protocol, not
from hardware we have; verify each one on a printer before building on it.

## Options considered

| Option | Effort | Verdict |
|---|---|---|
| A. A Bambu backend in print-warden | Large | This proposal: the only integration worth building |
| B. print-warden on top of Bambuddy's API | Medium | Avoid: the start rules and alerts would depend on another app's API and its view of the printer |
| C. Borrow the design, contribute small fixes | Small | Recommended now; no change to print-warden needed |

## Where Moonraker is wired in today

- `MoonrakerClient` feeds `PrinterWatcher._on_update(state, signal)`. `state` is Klipper's object model
  (`print_stats`, `webhooks`, `extruder`, `heater_bed`, `virtual_sdcard`, `toolhead`, `gcode_move`). The signals are
  Klipper's notifications (`notify_klippy_shutdown`/`ready`/`disconnected`) and `transport_lost`.
- `RuleEngine.evaluate()` reads that dict directly: state changes, layers from Z, temperatures, fans, runout sensors.
- About 20 direct `moonraker.*` calls across 9 modules: `upload_gcode`, `start_print`, `cancel_print`, `resume_print`,
  `heaters_off`, `gcode_script`, `firmware_restart`, `power`, `history`, `gcode_store`, `klippy_state`,
  `health_inputs`, `config_files`/`config_file`, `bring_up`.
- Klipper-only features: firmware restart, `printer_health`, config history, `add-printer`, the bed-pose park
  (G-code), `record`, and the simulator.

## Design

```
                ┌──────────────── PrinterWatcher / server (unchanged logic) ────────────────┐
                │  policy.can_start · RuleEngine · bed check · upkeep · spools · alerts      │
                └───────────────▲──────────────────────────────────┬────────────────────────┘
                     state + signals (Klipper-shaped)        commands (by capability)
                ┌───────────────┴──────────────────────────────────▼────────────────────────┐
                │ PrinterLink: run(listener) · connected · state · capabilities              │
                │   upload(file, name) · start(name, opts) · pause/resume/cancel · history() │
                ├──────────────────────────────┬─────────────────────────────────────────────┤
                │ MoonrakerLink (today's code) │ BambuLink                                   │
                │  websocket + /server, /printer│  MQTT/TLS :8883 report/request topics      │
                │                               │  FTPS :990 upload · translate() · HMS map  │
                └──────────────────────────────┴─────────────────────────────────────────────┘
```

### 1. A `PrinterLink` interface

The existing client goes behind a small interface, picked per printer by `printers.<n>.backend: moonraker | bambu`
(default `moonraker`, so no config changes for anyone). The direct calls go through `w.link`; nothing else changes.

### 2. The Bambu link translates into Klipper's state shape

Rules aren't rewritten. Bambu's MQTT report works much like Moonraker's: a full state on request (`pushall`), then
partial updates. `translate()` maps it:

| Bambu | Becomes |
|---|---|
| `gcode_state` IDLE / PREPARE / RUNNING / PAUSE / FINISH / FAILED | `print_stats.state` (standby / printing / paused / complete / error) |
| `mc_percent`, `layer_num` / `total_layer_num` | `virtual_sdcard.progress`, `print_stats.info` (layer snapshots and timelapses keep working) |
| `nozzle_temper`, `bed_temper` and their targets | `extruder`, `heater_bed` |
| `print_error` and HMS codes | an error state with a cause, through the same path as Klipper's shutdown message (a Bambu counterpart to `classify_shutdown`) |
| the MQTT connection dropping | `transport_lost`, so the outage alerts work unchanged |

Translating is much cheaper than a neutral state model, and every rule, replay test and alert keeps working. A
neutral model is worth it only if a third backend arrives.

### 3. Capabilities gate the Klipper-only features

The link declares what it can do: `firmware_restart`, `gcode`, `config_files`, `health`, `power_device`, `history`,
`filament_counter`. A feature the link lacks shows as not applicable on the Health page, and its tools refuse with a
reason; nothing breaks.

### 4. What carries over to Bambu

- **Starts, cancels and resumes:** the same consent rules. A start uploads the sliced `.gcode.3mf` over FTPS and sends
  `project_file`; the AMS mapping and the leveling and timelapse flags come from the job, never from a model. Cancel
  and resume stay human taps and become MQTT `stop` and `resume`.
- **Bed check:** works through its camera URL. The X1 streams RTSP and the P1/A1 a proprietary JPEG stream, so the
  practical path is go2rtc or Frigate serving a snapshot URL. The bed-pose park is off.
- **Spools:** Bambu reports no filament-length counter, so usage comes from the slice estimate scaled by progress;
  weigh-ins and the 5% disagreement check matter more. AMS trays become per-lane spools, the same model Phase 23 needs.
- **After a warden restart:** there is no local history API, so settling a job uses the state seen on connect
  (FINISH or FAILED plus the job name), with the warden's own records as the fallback.
- **Secrets:** the LAN access code comes from the environment like every other secret. The trust model is unchanged:
  no LLM in any gate, starts only on a tap, quoted consent or `auto_start`, and cancel and resume only by a human.

### 5. Testing without hardware

A `record` mode for Bambu MQTT and a simulated Bambu link that replays it, as for multi-material. An owner's
recordings come before any live support.

## Phases

| Phase | What | Effort | Needs |
|---|---|---|---|
| 1 | Seam: `PrinterLink`, `MoonrakerLink` wrapping today's code, no behaviour change | Medium | nothing; testable now |
| 2 | Capabilities: gate the Klipper-only features and their Health rows | Small | nothing |
| 3 | Bambu translation and simulator, built from recordings | Medium | a Bambu owner's recordings |
| 4 | Live Bambu link: MQTT, FTPS, start flags | Medium | an owner to validate |
| 5 | AMS trays as per-tray spools | shared with Phase 23 | Phase 23 |

Done when: a Bambu printer's print is started by a tap, watched to completion with the same alerts as a Klipper
printer, and its spool is settled.

## Risks

- **Firmware access:** Bambu's newer firmware restricts LAN control by third-party apps unless the printer is in
  Developer Mode, and Bambu could tighten that further. This is the largest risk, and Bambu controls it.
- **No hardware here:** everything after phase 2 depends on an owner's recordings and time.
- **Churn:** phase 1 is refactoring that pays off only if this goes ahead; it doesn't improve a Klipper-only warden.
