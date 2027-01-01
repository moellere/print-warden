# print-warden

[![Listed on HardwareMCP](https://hardwaremcp.khanex.ai/badge.svg)](https://hardwaremcp.khanex.ai/servers/moellere-print-warden/)

Print manager for the homelab's 3D printers so a Claude session can hand off everything after design.
Slices with a headless OrcaSlicer (Artillery vendor presets + house rules), stages gcode on the printer,
starts jobs only with the operator's permission, then watches: deterministic rules over Moonraker telemetry,
Obico's spaghetti verdicts via webhook, snapshots from any HTTP camera, timelapse frames per layer, and
alerts fanned out through one Home Assistant webhook. Exposes an MCP server (Streamable HTTP at `/mcp`).

> **Testers wanted: multi-material.** Do you run a Box Turtle (AFC), an ERCF or another Happy Hare unit, a
> toolchanger, or a multi-extruder toolhead on Klipper? Multi-material support (one Spoolman spool per lane, per-tool
> material checks, usage off every spool) is being built on the
> [`multi-material`](https://github.com/moellere/print-warden/tree/multi-material) branch, and it needs recordings
> from real machines. Recording is read-only and doesn't need a warden install. See
> [the testing guide](https://github.com/moellere/print-warden/blob/multi-material/docs/multi-material-testing.md).

## Trust gradient

| Action | Who decides |
|---|---|
| Slice, stage gcode, snapshots, alerts, work light | the warden, automatically |
| Mark the bed clear | the operator: the "Bed cleared" phone button (or `/inbox`, `/status`), or quoted chat permission (`mark_bed_clear`) |
| Start a print | the operator: a phone tap (`request_start`) or quoted chat permission (`start_print`), and `policy.can_start` must pass |
| Start without a tap | the warden, only on an `auto_start` printer whose bed a human cleared, whose bed check agrees now and has a clean record, inside `auto_start_hours`, and (with `presence`) while someone is home |
| Pause on detected failure | Obico |
| Cancel or resume a running print | a human: at the printer, or the Cancel / Resume button on a warden notification for that job (no MCP tool can) |
| Cancel a print left paused | the warden, once it has been paused `policy.paused_cancel_minutes` (default 30; `0` never) with no Resume |
| Heaters off after a failed print | the warden: with every cancel it sends, and when a cancelled or errored print still heats an idle printer 2 minutes later |
| Restart Klipper after a shutdown | a human: the **Restart firmware** button on an idle printer's shutdown alert (no MCP tool can) |
| Power off | a human |

Printers with a `power_device` (the X1's Sonoff) are powered on at start and Klipper is coaxed to ready with
up to three FIRMWARE_RESTARTs before the print command goes out; the tap still gates the whole sequence.

`policy.can_start` is plain Python: Moonraker connected, Klipper ready, printer idle, gcode staged,
loaded material matches the job, and the active spool has the job's grams plus 10%. No model is consulted in the gate.
A phone tap answers one `request_start` and is honoured only within `policy.approval_ttl_minutes` (default 15);
unanswered requests go back to `staged` and the notification is withdrawn. Every button prompt the warden sends is
sticky on Android: a tap on its body does not dismiss it, and opens the attached picture (the preview or camera frame)
instead of the companion app's start page. The Start / Skip one is also persistent, so a swipe does not lose it either;
only its buttons or the warden's own withdrawal (start, skip, expiry) remove it. Starts on one printer are serialised,
so a double tap sends one print.

## Monitoring

Rules run on every Moonraker update; besides heaters, stalls and connection loss they watch whatever the printer has,
discovered from Moonraker's object list on each (re)subscribe:

- **Fans** (`fan`, `heater_fan …`, `controller_fan …`, `fan_generic …`): commanded ≥30% while the tachometer reads
  under `fan_min_rpm` for `fan_stall_s` → critical. Fans without a tachometer (`rpm` is null) are not judged.
- **Runout sensors** (`filament_switch_sensor …`, `filament_motion_sensor …`): filament lost mid-print → warning.
- **Temperature sensors**: any whose name looks like a board or host (mcu, host, rpi, cpu) over 75°C, or any sensor
  over its `rules.temp_limits` entry → warning, once until it cools 5°C.
- **Klipper shutdowns** are classified (thermal runaway, heater not heating, thermistor out of range, MCU comms lost,
  timer too close, TMC driver error, move out of range) with what to check. A shutdown while the printer's
  `power_device` reads off is expected (a USB-backfed board stalls without mains) and is logged at info without an
  alert; the next start powers the printer on and restarts Klipper. A reading just under a heater's `min_temp` on an
  idle printer is a **cold room** (an unheated house in winter), not a wiring fault: a warning that says to lower
  `min_temp` in printer.cfg or warm the room. A shutdown with no print running carries a **Restart firmware** button
  (FIRMWARE_RESTART through Moonraker, only while Klipper is still shut down and nothing prints); the prompt is
  withdrawn once Klipper is ready. Up to a minute after a tap the warden says whether Klipper came back or why not,
  with the button again when another restart may help: a board that lost power often needs two. One tap is one
  restart. With a `room_sensor` (a Home Assistant temperature sensor in the printer's room,
  °C or °F) a cold-room warning says how cold the room is, and once it reads 3 °C above the heater's `min_temp` the
  phone gets one "the room is warm now" prompt with the same Restart button.
- **A printer that stays down** (Klipper shut down or disconnected, or Moonraker unreachable) for 12 hours is raised
  again once a day, never in quiet hours, with the cause and, for a shutdown with nothing printing, the Restart
  button. The Status page shows "Down for …, since …" and the weekly digest lists it under "Klipper down".
- **A printer powered off at idle is not down.** While its `power_device` reads off and nothing prints, the Status
  page says "Powered off (normal when idle)" and there are no reminders, digest line or Restart button. When
  Moonraker has no reading from the plug (`init` or `error`), the phone gets one "can't read its power plug" notice
  in place of the daily reminders: a print may not be able to power the printer on. A new Klipper shutdown still
  alerts then.
- **Klipper disconnecting from Moonraker** on an idle printer alerts only if it is not back within 60 s: a
  FIRMWARE_RESTART (after an e-stop, or the Restart button) disconnects it for seconds and is no longer an alert.
  During a print it alerts at once.

At layer `first_layer_check` (default 2; 0 disables) the phone gets the nozzle camera frame with **Looks good** /
**Cancel print**. When Obico pauses a print the phone gets **Resume** / **Cancel print**. Both are bound to the job:
the tap only acts if that job is still the one printing (same file on the printer), so a stale button cannot touch a
later print.

A failed print must not leave the printer hot. Klipper's own `CANCEL_PRINT` keeps the heaters on unless the printer's
cancel macro switches them off, and a print that stops with an error leaves them as they were. So:
- every cancel the warden sends is followed by `TURN_OFF_HEATERS`;
- a print paused (Obico, a runout sensor, `PAUSE`) for `policy.paused_cancel_minutes` (default 30; `0` turns it
  off) with nobody tapping Resume is cancelled, heaters off, with a warning alert. The pause alert and the Obico
  prompt say when. The pause start is kept across a warden restart;
- 2 minutes after a print is cancelled or errors, a printer that is idle with Klipper ready but still has a heater
  target gets `TURN_OFF_HEATERS` and a warning alert. A preheat started by hand inside those 2 minutes is switched off
  once, too.
- it then checks that the heater targets read 0. If they do not, or the command gets no answer, it tries again every
  30 s, sends a critical alert with the reason (repeated every 10 minutes), and says when they are off. A new print
  ends the retries; a warden restart does not.

A print that stops with a Klipper error says why. The warden reads `print_stats.message`, the shutdown message and
the `!! ` errors and last command in Moonraker's gcode store, and classifies them: not homed, move out of range, cold
extrusion, extrude-only move too long, extrusion too wide or fast, unknown command (a macro missing from
`printer.cfg`), probe fault, file error, and every shutdown cause. The cause and what Klipper said land on the job
(`failure_cause`, `failure_detail`, in `print_history`), and the phone prompt leads with them: **Reprint** or
**Another cause…**. A failure labelled by hand is followed by the same Reprint offer. Reprint (`reprint(job_id,
requested_by)` from chat) uploads the job's own gcode again as a new job and queues it; it starts on its own tap like
any other. A cause seen twice on one printer in 14 days warns on `submit_job`, and `printer_stats` counts them per
printer (`klipper_errors`).

`fault_test(printer, requested_by)` is the live check of all that: a 20 mm cube whose gcode holds, at the start of
layer 2, a move far past the X limit. Klipper refuses it ("Move out of range") before anything moves and stops the
print with an error. It is queued and offered like any job, so it starts only on a tap. The move goes in after the
slice checks, which would otherwise block it. The job is kept out of failure stats, "failed before", repeat-cause
warnings and `/healthz`'s `outcomes_7d`.

**The week's plan.** `plan_week` (and the Plan card on `/status`) says when each queued job would start and
finish on its printer, and what it waits for. The plan follows the queue order and starts after the current print,
with a gap for clearing the bed. Each job gets the first slot whose finish falls in the printer's `finish_window`
and whose start is outside quiet hours (an `auto_start` printer uses its `auto_start_hours` instead). With
`policy.plan_offers: true`, the queue holds each offer until its slot: a four-hour job queued at 21:00 is offered at
07:00. Without it the plan only informs. With `energy.plan_by_price: true`, a job may also wait for cheaper power.
The plan reads the price forecast that a Home Assistant price sensor (Nord Pool, Tibber, Octopus and the like)
keeps in its attributes. It moves a job to the cheapest slot within `energy.plan_max_delay_hours` (12 by default),
but only when that saves at least 10 % over the print and the forecast covers it. Either way, nothing starts without a tap or `auto_start`.

**Weekly digest.** With `digest: {day: sunday, at: "18:00"}`, the phone gets one summary a week. It counts
prints done and failed (with the commonest reasons), hours, grams, kWh and cost, per printer and in all. It also
lists what is due: maintenance, drying, weigh-ins, reorders, and materials the run-out forecast gives under three
weeks. While nobody is home it waits and arrives on return. `/status` shows the same week, and `weekly_digest`
answers in chat. Every number comes from rows the warden already keeps; fault tests and sign-off cubes are left out.

**Spool inventory.** Spoolman stays the system of record; the warden runs the physical side, from chat or the
`/spools` page (same token as `/status`):
- `register_spool(vendor, material, color, registered_by, net_weight_g=1000, spool_weight_g, price, location)`: the
  vendor and filament are matched (case-insensitive, by material and colour) or created, with the material's usual
  density and 1.75 mm; the spool's code (`S12`) goes on a label. `color` is `#RRGGBB` or a common name.
- `weigh_spool(spool, gross_g, weighed_by)`: remaining = the scale reading − the empty spool's weight (the spool's,
  else the filament's, else the vendor's; `empty_g` sets it), written to Spoolman. The warden's counted use since the
  last weigh-in (or the full spool) is compared with the scale's; over 5 % apart, with at least 50 g used, it flags a
  wrong density or diameter, or loads and purges done by hand. A new spool needs no empty weight: it is worked out
  from the net weight, and a reading too light for that is refused as a short spool.
- `swap_spool(printer, spool, swapped_by, outgoing_gross_g)`: weighs the outgoing spool when given, makes the new one
  active (and its Spoolman location the printer), says whether it suits the queue (material, grams) and whether it
  is due for drying, and offers the queue again. A new spool that was never weighed also gets a phone prompt: reply
  with the scale reading, or tap **Full, as labelled**. During a print, what it used up to its last pause comes off
  the outgoing spool and the rest off the new one, so a swap can be recorded after the resume (not after the print
  has ended: then use `move_spool_use`).
- `price_spool(spool, price, priced_by)`: what the spool cost, so its prints get a filament cost.
- `retire_spool(spool, retired_by)`: archives an empty spool and unloads it, and flags one that still had 50 g or more
  counted.
- `move_spool_use(from_spool, to_spool, grams, moved_by)`: corrects a print counted on the wrong spool, retired ones
  included (also **Move filament use** on the page).
- Prints started from Mainsail or at the printer come off the loaded spool too, if the warden is running when they end
  (`outside_print_counted` in `get_events`). Filament loaded or purged by hand does not.
- `upkeep.low_spool_g` (default 30, 0 = off): once a print has the loaded spool down to that by count, one phone alert
  with **Pause print**, not in quiet hours. A runout switch cannot see the end of a spool whose filament is tied to it.
  A print also needs 10 % or 10 g to spare, whichever is more, to start.
- `upkeep.weigh_every_days`: a loaded spool not weighed (or opened) that long gets a phone prompt; type the scale
  reading into its reply.
- A printer's `spool_scale_entity` (a load cell under the spool holder, e.g. HX711 + ESPHome, reading grams with the
  spool on it): hourly, while the printer is idle, a reading that moved by 2 g or more is a weigh-in.

Filament logistics, hourly with upkeep: with `upkeep.todo_entity` (a Home Assistant to-do list) each material that
needs reordering is added once as "PLA filament" and removed when the stock recovers. `upkeep.dry_boxes` (name,
humidity `entity`, `max_pct`, default 20) alerts once a day for a box over its limit or a sensor that cannot be read.
`upkeep_status` and the `/status` page carry a run-out forecast per material: grams a day over the last 30 days and
the days the stock lasts at that rate.

**Printer health.** Hourly, and on demand with `printer_health(printer)`, the warden reads each printer through
Moonraker and compares it with a known-good snapshot (taken on the first check; `accept=True` takes a new one after
a change you meant): Klipper settings that changed, with every include resolved; a `SAVE_CONFIG` still pending; MCU
firmware from a different Klipper release than the host (rebuild and flash); Klipper or Moonraker updates waiting;
saved bed meshes whose range grew by more than 0.1 mm. A new set of findings is one warning alert; `/healthz` carries
their kinds for homelab-helper. Nothing on the printer is changed.

**Klipper config history.** After every Klipper restart, and hourly, the warden reads each printer's `*.cfg` files
through Moonraker and keeps every version that changed (50 per file, in `config.db`). `moonraker.conf`, hidden paths
and Klipper's own `SAVE_CONFIG` backups are not kept. Nor are the files in the printer's `config_ignore`, a list of
names or globs: by default `saved_variables.cfg`, which macros rewrite during prints (`config_ignore: []` keeps
everything). A change logs a `config_changed` event ("printer.cfg (+2 −1)"),
the status page shows the latest change for a week, and a print that ends in an error names the files changed since
the printer's last good print. `config_history(printer)` lists the versions, and `config_diff(printer, version)` shows
one as a diff. It is read-only: nothing on the printer is changed.

**Away mode.** With `presence.entity` (a `person.*`, a group, or `zone.home`, whose state is a head count), the
warden reads Home Assistant every `presence.poll_s` (60) and keeps only the current answer and when the house emptied,
in memory; presence is never written to disk. While nobody is home: no unattended start (unless
`presence.auto_start_when_away`; an unreadable entity also blocks auto-start), quiet hours stop muting alerts, and with
`presence.away_offer_max_hours` a longer job is not offered. Coming home sends one "while you were out" alert (what
finished or failed, each printer's bed and queue) and offers whatever waited.

`alerts.quiet_hours` mutes info and warning alerts and the first-layer prompt, as does `alerts.quiet_entity` while
that Home Assistant entity is in `alerts.quiet_states` (default `["on"]`; an unreadable entity never mutes); critical alerts and
Obico pauses always go out. `alerts.cooldown_s` (default 300) spaces repeats of the same alert. Obico's own
**PrintCancelled** and **PrintPaused** notices wait 5 s and are logged, not sent, when the warden has already alerted
on the same print (an error, a cancel, a shutdown, a pause); Obico's failure detection always alerts.

## History and Home Assistant

Every finished job, cancelled ones included, records Klipper's actual print time, the grams used (Klipper's filament length scaled by the
slicer's grams per metre) and, when Spoolman has a price for the spool (spool price / initial weight, else the
filament's), the cost. `printer_stats(days=90)` reports estimate accuracy per printer and quality, failure rates by
printer / material / quality with the commonest reasons, and prints, hours, grams and cost per month;
`print_history(printer, days, state)` lists the jobs behind it. Sign-off test cubes (`validate_cube…`) and fault tests
stay out of the failure rates, reasons and Klipper error counts (they fail on purpose); an unlabelled failure counts by
its cause (`cancelled`, `klippy_shutdown`, `print_error`, `unknown`), not by the note that recorded it.

**Energy.** With a printer's `power_entity` (a Home Assistant sensor on its plug), every print records its kWh, the
heat-up before the first layer, and an energy cost. An energy counter (kWh, Wh) gives the exact rise from start to
end; a power sensor (W, kW) is sampled every 30 s and integrated, and a gap over 5 minutes (the warden was down)
counts nothing. The price is `energy.price_per_kwh`, or the mean of `energy.price_entity` (default: the cheap-power
entity) at start and end. `printer_stats` adds kWh and energy cost per month and, per printer, mean draw while
printing and mean heat-up; `print-warden check` confirms each power entity reports a unit it can use.
Without a sensor, a printer's rated `print_w` (watts while printing) and optional `idle_w` (heating and waiting,
start to finish outside the print time) give an **estimated** kWh and energy cost per print, marked
`energy_estimated` and shown as `~0.42 kWh (estimate)` in History; a `power_entity` always wins, and estimates stay
out of the measured mean draw.

**Filament cost** is a print's grams times its spool's price over the spool's net weight (Spoolman's spool price,
else its filament's list price). A spool with neither leaves its prints without a cost: the Spools tab marks it
**no price** and has a **Set a spool's price** form (`price_spool(spool, price, priced_by)` from chat), and the
Health page and the weekly digest name the spools still unpriced. A price applies from the next print on.

Klipper knows a print completed, not whether it is any good. After every print the phone gets the end photo with
**Good** / **Failed** (a cancelled or errored print goes straight to the reasons): adhesion, spaghetti, layer shift,
under-extrusion, other. The label (or `label_print(job_id, result, labelled_by, reason)` from chat) wins over how the
job ended in the failure rates and reasons, and `submit_job` warns when the same geometry failed before with the same
material, quality and overrides (advisory; it never blocks). A print still unlabelled 12 hours later gets one
follow-up with the same buttons ("Still unlabelled: …", never in quiet hours; prints that ended over 48 hours ago and
calibration towers are not asked about), and the weekly digest says how many of the week's prints are not labelled.
The "failed before" warning is one line naming up to three earlier failures newest first, each by its cause.

**Calibration towers.** `calibrate(printer, kind)` slices a five-section tower for the spool loaded on the printer and
queues it like any job (it starts on a tap). `temp` steps the nozzle from 10 °C above the spool's temperature to 10
below, `flow` the extrusion multiplier from 104 % to 96 %, `pa` Klipper's pressure advance (`bowden=True` for a
Bowden range). The warden inserts each section's command after slicing, checks temperatures as usual, and puts flow and
pressure advance back at the end. Afterwards the phone asks which section looked best; the answer is saved on the
spool in Spoolman (`pw_nozzle_temp`, `pw_flow_ratio`, `pw_pressure_advance`; `record_calibration` from chat) and that
spool's later jobs are sliced with it.

Upkeep runs hourly and sends each finding to the phone at most once a day, outside quiet hours:

- **Reorder:** a material whose Spoolman stock, minus what the queue still needs, is under
  `upkeep.reorder_below_g`.
- **Drying:** a loaded spool of a material in `upkeep.dry_after_days` that has been open (or since it was last dried)
  longer than that. The **Dried** button records it.
- **Maintenance:** per printer, `maintenance: {nozzle: {every_hours: 300}, belts: {every_days: 90}}`. Hours are the
  print time since the item was last done. **Done** resets it, as does `record_maintenance_done` from chat. Each item
  is a `sensor.print_warden_<printer>_maint_<item>` showing the share of its interval used. A new item starts
  counting when it is first seen. A printer with no `maintenance` block gets no reminders: `print-warden check` warns
  and prints a starter block to paste (nozzle 300 h, lubrication 200 h, belts 90 d), and the Health page and the
  weekly digest say it is not set up. The same goes for weigh-ins: with Spoolman and no `upkeep.weigh_every_days`,
  check and the digest name it.
- **Setup:** the Health page's **Setup** card lists everything not configured yet, each with the line to add: a
  printer with no maintenance block, no `power_entity` or `print_w` (prints have no kWh), kWh with no energy price,
  no weigh-ins, spools with no price, and a printer that has shut down in a cold room with no `room_sensor`.
  `upkeep_status` returns the same list as `setup`; `print-warden check` prints the config-only lines. Nothing writes
  printers.yaml.

`upkeep_status` shows all three.

Each printer's ETA correction is the median actual/estimate ratio of its last 20 completed prints (once there are 3,
clamped to 0.5–2×). It is applied wherever an estimate is used: routing, `finish_window`, notifications and
`est_human` ("1h 12m + 0h 10m prep (Orca 1h 0m)").

The prep is what a print takes besides printing: heating, homing, probing and purging. It is the median of the same
20 prints' start-to-finish time less their print time (once there are 3; gaps over an hour are pauses and do not
count). It is added to finish times, `finish_window`, queue, batch and week plans, and the choice of printer.
`printer_stats` shows both per printer, as `eta_correction` and `prep_s`.

With `home_assistant.publish_entities` (default on) the warden keeps `sensor.print_warden_<printer>_{state, progress,
finish, queue, bed, material}` up to date through HA's REST states API, using the token it already has: changes every
30 s, everything every 5 min (HA forgets REST-set states on restart). These entities have no unique_id, so they cannot
be renamed or assigned to an area in the HA UI. With `home_assistant.mqtt` set (the broker HA's MQTT integration uses)
the same entities are published by MQTT discovery instead: same entity ids, but with unique_ids and one device per
printer, retained on the broker so they survive an HA restart, and unavailable while the warden is down.

## Bed-clear check and auto_start

The bed is a recorded fact: a print starting or ending marks it `occupied`, and every start is blocked until a human
marks it clear (the "Bed cleared" phone button sent after each print, or `mark_bed_clear` with the operator's words).
A printer whose bed nobody has marked yet (it reads unknown) is asked once, with the same button; ignoring it leaves
it unknown. A bed left occupied for 12 hours with no print running and a job queued gets the Bed cleared prompt again, at most once
a day and never in quiet hours; the Status page shows how long it has been occupied and how many jobs wait. A job still
queued a week after it was added is asked about once ("Still want …?", with Skip; ignore it to keep the job).

With `bed_check` configured, the first "Bed cleared" also captures the empty-bed reference from that camera (light on).
After that, the warden compares the camera to the reference whenever a human knows the answer: ~30 s after a print
ends (should read occupied) and on every "Bed cleared" (should read clear). The comparison is plain image arithmetic:
crop to `region`, match brightness per colour channel, count pixels that differ. `score` is the fraction that
differs; `threshold` (default 0.002) separates clear from occupied. Use `check_bed` to see live scores and tune it,
and `capture_bed_reference` after changing the build plate (the record starts over).

On a bed-slinger with a frame-mounted camera the bed's Y position changes the picture, so set `bed_check.pose`. The
warden then edits the end gcode of every job it slices: a park block (Z up to at least `pose.z` and clear of the part,
bed to `pose.y`) goes in before the stepper-off line, and the `M84`/`M18` lines are dropped so the steppers hold the
bed until Klipper's `idle_timeout` releases them (raise `idle_timeout` if you clear beds later than its default
10 min). Checks and reference captures run only while the toolhead is homed at the pose; otherwise the check reports
"not at the bed-check pose" and records nothing, and auto_start refuses. With `rehome_y: true` an idle printer whose
steppers were released is brought back with `G28 Y` and a Y move (X too if the pose sets it); Z never moves, the last
commanded Z must be at least `pose.z`, and every rehome alerts. Prints the warden did not slice have no park block.

`auto_start: true` starts the queue's next job without a tap only when the bed is marked clear, a live check reads clear,
the last `min_agreements` labelled checks all agreed with the operator, and the local time is inside
`auto_start_hours`. Each unattended start sends an alert with the check's snapshot. A missed small part (a false
"clear" after a print) breaks the record, so auto_start stops until the check earns it back.

**Did the part stay on the bed.** Klipper reports a print complete even when the part came off halfway. Once the bed
camera is calibrated (`calibrate_bed_camera`: the printable area's four corners in a snapshot at the bed-check pose,
as image fractions), the post-print check also projects where the job's first layer was drawn into the frame. If a
part is not seen there ("probably failed: 1 of 3 parts not seen..."), or much of the bed away from the parts changed
(debris, spaghetti), the outcome prompt is re-sent with that hint. The hint is kept on the job (`outcome_hint`); a
person still decides. `footprint_check(job_id)` runs it on demand. Deterministic image arithmetic, no model.

## Job flow

```
curl -F file=@part.stl http://nas.local:8710/upload           # or a .scad / .3mf
send_model("part.scad", "cube([20, 20, 10]);")                # the same from an MCP client, no curl
request_upload("part.stl")                                    # a one-time link, for a client with a shell
submit_job(printer="garagex4", model="part.stl", material="PETG", quality="standard", copies=1)
   -> checks the model fits, slices (tree supports, no brim), checks the gcode, uploads it to Moonraker as
      warden/<job>_<name>_<mat>.gcode and queues it; printer may be a location ("wyola")
job_status(job_id)          # estimates, warnings, slice blockers, can_start + blockers
queue("garagex4") / move_job(job_id, 0) / offer_next("garagex4")
request_start(job_id)       # phone notification with Start / Skip buttons (the queue does this for you)
waive_blockers(job_id, authorized_by="the operator said: print it anyway")
start_print(job_id, authorized_by="the operator said: go ahead and print it")   # chat path
list_spools() / set_active_spool("garagex4", 2)   # Spoolman owns spools; the warden records which one is loaded
register_spool / weigh_spool / swap_spool / price_spool / move_spool_use / retire_spool   # the spool inventory, also on /spools
```

When a print ends the warden deducts the filament Klipper reports from the job's spool in Spoolman (set
`track_spool_usage: false` on a printer whose Moonraker runs its own `[spoolman]` component), renders the per-layer
frames into `timelapse.mp4`, and sends the completion alert with actual vs. estimated time, grams and the timelapse link.
A frame is taken at each layer: from Klipper's `current_layer` when the G-code sets it (`SET_PRINT_STATS_INFO`), or
else from Z, where a layer is a height held for 1.5 s (Z-hops and travels are not) and the count restarts after the
start macro (probing high, purging, lifting). The video runs about 10 s whatever the layer count (a short print plays its frames slower, down to 2 a second; a long
one stays at 30 and runs longer), is encoded at 30 fps for any player, and holds the finished part for 2 s at the end. If the frames come out wrong (fewer than half the slicer's layers, every frame the same
picture, or snapshots failing during the print) the completion alert says so, the job log and the event log keep it,
and the Health page shows the last timelapse's frame count in amber.
On every Moonraker (re)connect, jobs whose outcome happened while the warden was away are settled from Moonraker's
print history, with one alert per printer naming them all ("While the warden was away: …").

**Queue.** Staged jobs line up per printer (`queue`, `move_job`). The warden offers the next one (phone tap, or
`auto_start`) when the printer is idle, its bed is not occupied and nothing is already waiting: right after
`submit_job`, and whenever the bed is marked clear. One offer at a time; a Skip or an expired request offers nothing
more until the next trigger or `offer_next`. `submit_job(..., offer=False)` stages a job without queueing it.

**Routing.** A location picks the printer with the job's material loaded that frees up soonest (what is left of the
current print plus its queue); printers that cannot print are skipped. `finish_window` ("07:00-23:00") keeps
auto_start from beginning a job that would finish outside it, and puts the expected finish in a tapped request.

**Splitting.** `submit_split(where, model, material, copies)` spreads copies over the printers at a location (or
`any`, or `"a,b"`) that have the material loaded. Each printer is timed with one copy (corrected, cached). Copies then
go to whichever printer would finish its share soonest, within what fits on its plate. Every share is an ordinary job,
offered and started by tap or `auto_start` like any other. The result shows the expected finish against one printer
doing it all.

**Batches.** `submit_batch(where, items)` queues several prints at once; each item is `{model, material, quality?,
plates?, copies?, file?, overrides?, name?}`, and `plates: "all"` makes one job per plate of a 3MF project. Every job
is timed on each printer that can take it (material loaded, profile, fits its plate); the longest go first, each to the
printer that would finish it soonest. Every job is ordinary: queued, offered and started by tap or `auto_start`. The
result says when each printer should be done and whether Spoolman's stock covers the batch after the rest of the
queue. `batch_status(batch_id)` shows progress (also on `/status`); `save_batch` / `submit_batch(..., save_as=...)`
keep a set ("the usual set") for `queue_saved_batch(name)`; `list_saved_batches`, `delete_saved_batch`.

**Cheap power.** With `policy.cheap_power` (`entity`, `max_price`, `min_hours`), the offer of a job expected to run at
least `min_hours` waits while the price entity reads above `max_price`, and is retried hourly. With `min_kwh` and a
metered printer, the job's expected energy (its corrected estimate times the printer's measured draw over 90 days)
decides instead of its hours. An unreadable price never holds a job, and an explicit `request_start` is never held.

**Slice checks.** Before slicing, the model's bounding box (rotated 90° if that fits) and `copies` are checked against
the machine's printable area and height; a model that cannot fit is refused. After slicing, the extrusion extents are
checked against the bed, the nozzle and bed temperatures against the material's range, and Orca's log against
`slicer.blocking_warnings`. Findings become slice blockers: `can_start` refuses and the queue passes the job over
until `waive_blockers` records the operator's consent. `copies` uses Orca's `--clone-objects` + `--arrange`;
`orient=True` uses `--orient` (the pre-slice fit check is skipped then; the gcode check still runs).

**Slicing quality.** An identical request (same model geometry, same final machine/process/filament settings,
copies, orient, park pose and Orca binary) reuses the earlier slice from `slice-cache/` (pruned after `keep_days`
unused). Each job records a hash of its geometry and the overrides used: `model_history("bracket.stl")` lists earlier
prints of that model with their settings and outcomes, and `submit_job` returns the same summary as `history`, so a
print that worked can be repeated and one that failed is not retried blindly. Nothing is applied automatically. With
`use_spool_temps` (default) the loaded spool's Spoolman temperatures (`settings_extruder_temp`, `settings_bed_temp`)
replace the profile's when its material matches the job. The house rules set `curr_bed_type: High Temp Plate`:
OrcaSlicer otherwise picks the Cool Plate temperatures, which in the Artillery profiles is a 35°C bed for PLA.

Qualities: draft (0.24), standard (0.20), strength (0.20), fine (0.12). Materials: PLA, PETG, ABS, ASA, TPU,
PLA-CF (Artillery Generic profiles; temperature checks cover all six).
Models are STL, SCAD or 3MF, up to 100 MB. A 3MF project (Orca, Bambu Studio, PrusaSlicer) is sliced whole, so
modifiers, negative parts and per-object settings apply, with this printer's machine, process and filament settings
loaded over it; `plate` picks one plate per job. Before slicing, every gcode setting in the project (`*_gcode`,
`post_process`) is replaced and embedded gcode dropped, so a downloaded project cannot run its own gcode; if one of
those settings still reaches the output where the printer profile defines it, the job is blocked. With `copies` or
`orient` a 3MF is sliced as geometry only.

**Sending a model over MCP.** `send_model(filename, content)` stores a file that travels inside the call, so Claude
or any other MCP client can hand over a part without reaching `/upload`. OpenSCAD source and ASCII STL go as text;
a binary STL or a 3MF goes as base64 (`encoding="base64"`), optionally gzipped first. OpenSCAD source is by far the
cheapest for a model to write. A file that arrives cut short is refused, `sha256` catches a changed character, and
the reply gives an STL's triangle count and size in mm to check against the part that was meant. One call holds
about 4 MB. It only stores the file: `submit_job` and the start rules are unchanged.

**Upload links.** `request_upload(filename)` returns a link and the `curl` command to run, for a client with a shell
on the warden's network (Claude Code, a script). The file goes straight to the warden and not through the model, so
a 100 MB STL costs a few tokens, and the client never needs the API token. A link takes one file under that one
name, works once and lasts 10 minutes; the checks are `send_model`'s, and a refused upload can be retried on the
same link. The link points at `server.public_url` and is not served on the public hostname of `server.oauth`: a
remote client uses `send_model`.

**Model pages.** `model` may also be a model page: `model_page(url)` shows its title, author, license and model
files, and `submit_job(..., model=<page>, file="lid")` prints one of them (`file` is needed when there are several).
The page, author and license stay on the job (`print_history`). Thingiverse goes through its API and needs an app
token in `THINGIVERSE_TOKEN` (`intake.thingiverse_token_env` to rename it); Printables goes through the GraphQL
endpoint its site uses, which is unofficial and may change; any other page is searched for links ending in
`.stl` / `.3mf` / `.scad`, with `og:title`, the `author` meta and a `rel="license"` link.
`overrides` on `submit_job` are OrcaSlicer process keys applied last (e.g. `{"enable_support": "0"}`).

## Adding a printer

`print-warden add-printer` does the whole setup for a Klipper printer from its Moonraker, read-only:

```
print-warden add-printer voron --moonraker http://voron.local:7125 --location garage --write
```

It writes the machine preset from Klipper's config (as `profiles klipper` does), and builds the printer's entry with
the location, Moonraker URL and `slicer:` block. It also takes the cameras from Moonraker's webcams (or `--camera
NAME=URL`) and the power device when Moonraker has exactly one. It prints the entry. With `--write`, it inserts the
entry under `printers:` (other lines and comments are kept), checks that the result loads, and writes it back. In the
container, printers.yaml is mounted read-only, so use `--write data/printers.yaml` and copy that file over. Last, it
runs `check` for the new printer and names the sign-off rows to run after a restart:
`print-warden validate session --printer voron --rows 0,1,3,4,11,12,39`. Add bed checks, light, windows and
maintenance by hand afterwards (see `printers.example.yaml`).

## Printer profiles

Any OrcaSlicer printer works, not only the Artillery set: presets are looked up by name in the warden's own profile
directory (`slicer.user_dir`, default `<storage>/profiles`), then `slicer.vendor_dir`, then Orca's filament library,
then every other vendor next to it (`slicer.profiles_root`, default the vendor directory's parent). A preset's parents
resolve in its own vendor first, as in Orca. `print-warden profiles` sets a printer up:

```
print-warden profiles vendors                                  # Orca's bundled vendors
print-warden profiles printers Creality                        # that vendor's printers
print-warden profiles block "Creality K1 (0.4 nozzle)"         # the printers.yaml slicer block to paste
print-warden profiles import my-k1.orca_printer "My PETG.json" # your own Orca / Bambu Studio presets or bundles
print-warden profiles klipper "Voron 350" http://voron.local:7125   # a printer profile from Klipper's config
```

`block` keys the processes Orca lists as compatible with the printer by quality (`standard`, `draft`, `fine`, ...;
a repeated name gets its layer height, `standard_0.28`), and picks per material the warden checks your own filament,
else the vendor's generic one, else Orca's universal one. `import` writes presets (`.json`, `.orca_printer`,
`.orca_filament`, `.bbscfg`, `.bbsflmt`) to `slicer.user_dir`; a preset whose parent is in neither the bundled
profiles nor the same import is refused, and a process's `post_process` (a command Orca would run on the warden's
host) is dropped. `klipper` reads the bed from the stepper limits, the height, nozzle, kinematics, speed and
acceleration limits and the `PRINT_START`/`START_PRINT` and `PRINT_END`/`END_PRINT` macros (with the parameter names
the macro reads, e.g. `BED_TEMP` / `EXTRUDER_TEMP`); it inherits Orca's generic Klipper printer for that nozzle, so its
processes and Orca's universal filaments apply. Without a start macro it heats, homes and draws a purge line; check that
start gcode before the first print. Then run `print-warden check`.

Some bundled start gcode purges outside the printable area (the Anycubic Kobra 2 Pro purges at Y226 on a 220 mm
bed). The part must always extrude on the printable area; the start gcode's purge may also use the printer's
`purge_zone` (`[x0, y0, x1, y1]` in bed mm, a strip the head reaches). Without one, the job is blocked and the
blocker suggests the zone to set: check that the printer really reaches it before setting it.

`print-warden profiles diff` takes a snapshot of every preset printers.yaml uses, flattened; run it again after an
OrcaSlicer upgrade to see each setting that changed per printer, then `--accept` the new snapshot.
`print-warden check` warns while the presets differ from the snapshot. `check` also validates `THINGIVERSE_TOKEN`
when it is set, and with `--sites` that Printables still answers the warden's query.

## Run

```
cp printers.example.yaml printers.yaml   # edit
printf 'HA_BEARER_TOKEN=...\nOBICO_WEBHOOK_SECRET=...\nPRINT_WARDEN_TOKEN=...\nHA_ACTION_SECRET=...\n' > .env
echo 'PRINT_WARDEN_OPERATOR_PASSWORD=...' >> .env   # optional: sign in to the pages and /inbox from a browser
docker compose run --rm --build print-warden print-warden check   # every profile, service and camera answers
docker compose up -d --build             # Ubuntu 24.04 + OrcaSlicer 2.4.2 AppImage + OpenSCAD + ffmpeg
curl localhost:8710/healthz
```

**Updating:** in a folder copied from a release, `./update.sh v<version>` downloads that release, keeps your
`printers.yaml`, `.env`, `data/` and edited files, and rebuilds; in a git clone, check out the tag and rebuild. The
Health page names the newest release and the command (`docs/operations.md`, Upgrade).

**Try it without a printer:** `print-warden demo` runs the whole warden against two simulated printers, a
simulated Home Assistant and a simulated slicer (no OrcaSlicer needed). The simulated printers come with cameras,
history and a console.
- The phone is `http://127.0.0.1:8711/sim/phone`. It shows the warden's notifications with their buttons, the
  alerts, each printer's camera, a console (`PAUSE`, `M112`, `FIRMWARE_RESTART` …) and a button that takes the part
  off the bed.
- The warden is on its usual port, with token `demo`.
- Prints run 12 times faster than real time (`--speed`).

`print-warden validate --config print-warden-demo/printers.yaml …` rehearses the runbook against it.
`print-warden record --printer P` saves one real print as the printer reported it. The demo replays such a
recording with `--replay demo-a=FILE`, and CI replays every recording in `tests/data/recordings/`. CI runs
15 rows of the runbook end to end against the demo on every change (`tests/test_demo_e2e.py`).

After a deploy that changes behaviour, run the live-validation runbook (`docs/live-validation.md`) with
`print-warden validate` in the container:
- `validate` lists the rows and their sign-off per printer;
- `validate <row> --printer P --setup` sets up what the row needs (after a y/N), then checks the outcome against
  the warden's own state (a run without `--by` leaves a signed row signed);
- `validate stage --printer P [--offer]` stages a test cube (and sends its Start offer) without recording a row;
- `--by <initials>` signs a passing run; `validate sign` records a row judged by eye, or `--issue <url>` for one
  that failed;
- `validate sign <row|all> --printer P --na "<why>"` marks rows that do not apply to a printer;
- `validate ready` prints what is left before 1.0, per printer, with the command for each row;
- `validate report` prints the sign-off table;
- the **Sign-off** tab (`/signoff`) does the same from a browser: run a row's checks, sign, mark n/a, stage a
  cube, download the table (operator sign-in);
- `validate session --printer P --by EM` walks every row in order from the phone (Go, Skip, Pass, Fail with a
  note) and writes the sign-off for the printer.

`print-warden backup` / `restore` keep the warden's state in one archive (`docs/operations.md`). What is
promised about each public surface (MCP tools, CLI verbs, config keys, `/healthz`, HA entities, notification
actions), and the deprecation policy, is in `docs/stability.md`. `print-warden check` warns on config keys it does
not know.

Released images: `ghcr.io/moellere/print-warden:<version>`. Operating, backups and troubleshooting:
`docs/operations.md`; releases: `docs/releasing.md`; changes: `CHANGELOG.md`.

Access:

| Route | Guard |
|---|---|
| `/mcp`, `/upload` | `PRINT_WARDEN_TOKEN` as `Authorization: Bearer …` or `?token=…` (open, with a startup warning, if unset) |
| `/upload/<link>` | the link itself: random, one file name, one use, 10 minutes; only an MCP client can ask for one |
| `/status`, `/history`, `/health`, `/signoff`, `/stage`, `/spools` | the token, or the operator's sign-in (below); their buttons take only the sign-in |
| `/inbox` | the operator's sign-in only; off without `PRINT_WARDEN_OPERATOR_PASSWORD` |
| `/obico/webhook` | `?secret=$OBICO_WEBHOOK_SECRET`; disabled if unset |
| `/ha/action` | `?secret=$HA_ACTION_SECRET`; disabled if unset |
| `/files/{snapshots,timelapse,jobs}/…` | open, so the phone can load notification images; databases and uploaded models are never served |
| `/healthz` | open |
| `/` | open; only redirects to `/status` |

**ntfy (optional).** With an `ntfy:` section, every prompt also goes to an ntfy topic, or only there with
`only: true`. Its buttons work like the phone's: each carries a one-time token signed with a secret only the warden
holds (never the API token, which MCP clients have), good once, for a day, and only while its prompt is open. The
phone must reach the warden (`server.public_url`) to tap, as it must for Home Assistant. Up to three buttons fit; a
prompt with more, or one that asks for typed text, says "More choices in the inbox". Use your own ntfy server, or
a topic name nobody can guess on ntfy.sh, since job names travel in the message.

**Signing in from a browser.** Set `PRINT_WARDEN_OPERATOR_PASSWORD` in `.env` and restart. Opening `/status`,
`/stage`, `/spools`, `/signoff` or `/inbox` without the token then asks for that password once per browser and keeps you signed
in for 30 days (an HttpOnly cookie; changing the password signs every browser out; five wrong tries lock sign-in for
10 minutes). Never give this password to an MCP client: it is what tells the warden a person pressed the button.

**The inbox.** `/inbox` lists every prompt the warden has sent that is still waiting: Start / Skip, Bed cleared,
first layer, outcome and reason, Reprint, calibration, maintenance Done, Dried, weigh-ins, Cancel / Resume and the
`validate session` steps. Its buttons do exactly what the phone's do, and the job log says "the web inbox". A
notification swiped away by accident stays here until it is answered, withdrawn or a week old; answering on either
side removes it from both. A prompt whose job has moved on (a Start for a job no longer waiting, a first-layer or
pause prompt after the print ended) is dropped and withdrawn from the phone. A Start offer that expired, or a job still waiting with no offer left, shows **Offer
again**. With the password set, tapping a notification's body opens the inbox, and `/status` links to it with the
count.

Below the prompts, **Recent** lists the last day's answers: the button, the prompt, where it came from (phone tap or
the web inbox) and when. A mistaken **Skip** (the job goes back to the queue), **outcome label** (cleared and asked
again) or **Bed cleared** (the bed is occupied again, and an offer it led to is withdrawn) has an **Undo** while
nothing has moved on since: the job is still skipped, the label is unchanged, no print has started. Start, Cancel
and Resume acted on the printer and are listed without one. Answers given in chat (bed clear, a label, a skip, a
start with your quoted consent) are listed too, as "chat" with your words, and undone the same way.

**The pages from away (optional).** With `server.oauth.pages: true` the public hostname also serves the pages, for
operators who sign in with your identity provider and then the operator password; `?location=` on `/status` shows
one place's printers. See `docs/operations.md`.

**Remote access (optional).** To let other people use the warden from a hosted Claude app, publish `/mcp` on a public
HTTPS hostname and set `server.oauth`. Remote requests then need a sign-in with your identity provider, and each
account's group decides whether it is an operator (every tool) or can only look and queue prints. Requests from the
local network work as before. See `docs/operations.md`, "Remote access".

`/status` (open it once with `?token=…` and bookmark it) is one read-only page for the house: per printer its state,
progress and finish time, bed, queue with estimates, latest snapshot and maintenance due, then filament to reorder or
dry. It refreshes every 30 s. Its one button is **Bed cleared**, on a printer whose bed is occupied and that is
not printing. It does what the phone's tap does: the bed is marked clear (a labelled check where a bed camera is
set up) and the next queued job is offered. Starts and cancels stay on the phone.

Every page a person uses carries the same tabs: **Status**, **History**, **Inbox** (with the count of waiting prompts, when
sign-in is on), **Add a print** (`/stage`), **Spools**, **Health** (`/health`), **Sign-off** (`/signoff`) and, with `spoolman.url`
set, **Spoolman ↗**, which opens Spoolman's own UI. A page opened with `?token=` keeps the token on the tabs that
take it.

Signed in (not with the token alone), each queued job on `/status` has **Top**, **↑**, **↓**, **Offer now** and
**Skip**. Reordering changes which job the queue offers next; Offer now sends that job's Start offer to the phone and
the inbox; Skip is listed under Recent in the inbox, with Undo. **Move to <printer>** appears for each other printer
with the job's material and quality configured (and loaded, when the warden knows what is loaded): it slices the
job's model again there with the same settings, queues it, and skips the old job (Undo under Recent brings it back).
A 3MF project moves as its plate's geometry. None of them starts a print.

**History** lists the last 30 days of prints (`?days=` for more), newest first, filtered by printer and by outcome
(good, failed, unlabelled). Each shows material and quality, time, grams, cost, kWh, how it ended, the Klipper
failure cause, the slicer preview, the timelapse and the model's page. A summary on top gives prints, failures,
hours, grams, good prints per printer and the commonest Klipper errors. Signed in, an unlabelled print has Good and
Failed-with-a-reason buttons (Undo under Recent in the inbox) and every finished print a **Reprint**, which queues
the same gcode; it starts only on a tap.

**Health** shows, per printer, the Moonraker connection and how fresh its last update is, Klipper's state, the last
shutdown with its cause and hint, printer-health findings, maintenance due, the last print and the week's outcomes;
then the warden's own connections (Home Assistant, Spoolman, Obico, sign-in), free storage and the version. It also
warns when a printer host's clock is more than 30 s off the warden's (Moonraker's history uses that clock; keep it
on NTP), and when a newer release is out, with the update command for an image or a source build
(`server.update_check: false` turns the daily check off; it reads the repository's newest `vX.Y.Z` tag). From chat,
`warden_version()` gives the running version, the newest release and the update command; while the warden runs more
than one minor release behind, it sends one info alert a week. When it is behind, both list each release in between
with its upgrade notes (config keys, steps), read once from `CHANGELOG.md` at the newest tag. Each card also says who cooled the printer after its last
failed or cancelled print: the printer's own macro, or the warden, which switches off heaters still on
`cool_after_error_s` / `cool_after_cancel_s` (per printer, 120 s each by default) after the print stopped. It links
the raw `/healthz` JSON, which stays the contract for monitors.

Each printer card says what the printer is doing, in words: *heating: bed 62/80 °C*, *start sequence: homing,
probing or a bed mesh*, *printing layer 12 of 84*, *complete; cooling*. Klipper reports "printing" from the moment the
file starts, so a print at 0 % for minutes is usually still heating or probing. Where there is no Bed cleared button,
the card says why ("Bed cleared appears when this print ends", "Bed is clear; cube is waiting for your Start").
`print_status` carries the same words as `activity`, and a refused Bed cleared says what the printer is doing.

`/stage` (also opened with `?token=…`) adds a print from a browser: a file or a link, where, material, quality,
copies and 3MF plate. Slice shows the preview, estimate, warnings and blockers; **Add to queue** puts it in the
printer's queue, where it is offered on the phone like any job, and **Discard** drops it. The page never starts,
cancels or waives anything, and its buttons only act on jobs staged from it. Forms carry a CSRF token (valid for up to
two hours) and must be posted from the page's own origin.

Snapshots and timelapse frames older than `storage.keep_days` are deleted daily along with old events; rendered
timelapses, job artifacts and uploads are kept.

Obico → Preferences → Notifications → Webhook URL: `http://<host>:8710/obico/webhook?secret=<OBICO_WEBHOOK_SECRET>`.
Phone buttons come back through HA's websocket event bus (`mobile_app_notification_action`), no HA config needed.

## Layout

```
src/print_warden/
  config.py     YAML -> dataclasses; secrets from env
  inline_model.py  a model file sent over MCP or an upload link: decode, check it arrived whole
  moonraker.py  websocket subscriber (read) + upload/start (write, policy-gated)
  rules.py      telemetry rules -> events
  watcher.py    per-printer orchestration, snapshots, light, timelapse, job tracking
  slicer.py     OrcaSlicer CLI wrapper, preset lookup and flattening, gcode header parsing, OpenSCAD render
  jobs.py       job ledger (SQLite): transition table, transition log
  policy.py     can_start(), approval_expired()
  reconcile.py  settle jobs from Moonraker history after a restart or outage
  failures.py   why a print stopped with a Klipper error, and what to check
  presence.py   away mode: what changes while nobody is home
  health.py     printer health: config drift, firmware and update versions, mesh drift
  spools.py     spool inventory rules: codes, colours, empty weights, weigh-in drift, swap checks
  spoolpage.py  the /spools page
  retention.py  snapshot / frame pruning
  timelapse.py  frames -> mp4 (ffmpeg)
  bedcheck.py   empty-bed comparison + bed ledger (state, labelled checks)
  stats.py      estimate accuracy, ETA correction, failure rates, monthly usage
  ha_entities.py  per-printer HA sensors (REST states API)
  checks.py     slice checks: model fit, gcode extents, temperatures, blocking Orca warnings
  preview.py    job preview drawn from the gcode (top-down extrusion on the bed outline)
  park.py       bed-check pose: end-gcode park at slice time, pose test, opt-in Y rehome
  ha.py         alert webhook, actionable notifications, light control
  ha_events.py  HA websocket: notification button taps
  spoolman.py   Spoolman client (materials, remaining weight)
  threemf.py    3MF plates to STL, project sanitizing (no project gcode reaches the printer)
  footprint.py  bed-camera homography, first-layer footprint, part-on-bed verdict
  calibration.py  temperature / flow / pressure-advance towers and their results; the fault test
  intake.py     model pages (Thingiverse, Printables, any page) -> files, title, author, license
  status.py     the read-only /status page
  stage.py      the /stage page: slice and queue from a browser, never start
  profiles.py   Orca vendor listing, slicer blocks, preset import, profiles from Klipper
  validate.py   the live-validation runbook against the running warden (an MCP client), with sign-offs
  sim.py        simulated Moonraker, Home Assistant, cameras and slicer for the demo and the end-to-end test
  demo.py       `print-warden demo`: the warden against two simulated printers
  backup.py     `print-warden backup` / `restore`
  record.py     `print-warden record`: one real print, recorded for the simulator to replay
  gcode_arcs.py G2/G3 arcs for the preview, the first-layer footprint and the bed-fit check
  digest.py     the weekly digest: the week's prints and what is due
  plan.py       the week's plan: each queued job's slot, from windows, quiet hours and the queue
  server.py     MCP tools + HTTP routes (/upload, /status, /stage, /obico/webhook, /ha/action, /files, /healthz)
```

## Develop

```
uv sync --group dev
uv run ruff check src tests && uv run ruff format --check src tests && uv run mypy src && uv run pytest -q
```

CI runs the same four on every push and pull request.

## Credits

- [agripnt](https://github.com/agripnt): the G2/G3 arc handling the warden uses to read sliced
  gcode is adapted from his 3d-model-optimizer.
