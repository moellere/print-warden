# Roadmap

Each phase lists what it delivers and when it is done. Phases 0–7 are complete, including the homelab-helper source; their open items shipped in 0.3.0. Phases 8–12 shipped
in 0.4.0; their live sign-off is `docs/live-validation.md`. Phases 13–18 are the next round.

## Phase 0 — Hardening ✅

- Tests (policy, rules, job ledger, slicer header/presets, reconcile, retention, server routes) and CI: ruff, format, mypy, pytest.
- `/files` serves only `snapshots/`, `timelapse/`, `jobs/`; databases and uploaded models are never served.
- `PRINT_WARDEN_TOKEN` guards `/mcp` and `/upload`; `/ha/action` has its own `HA_ACTION_SECRET`; both webhooks fail closed.
- Daily retention: events, snapshots and timelapse frames older than `keep_days`.
- Job ledger enforces a transition table; log-only entries use `note()`.
- `.3mf` uploads were refused (they were sliced as STL; see Phase 4 for how 3MF is read now); model fetches by URL are
  capped at 100 MB.

Done when: CI green; `/files/events.db` 404; `/mcp` without the token 401; webhooks 403 without their secret.

## Phase 1 — Finish what was half-built ✅

- Spoolman: the job records its spool at approval; on completion or failure Klipper's `filament_used` is deducted
  (`use_length`); `can_start` blocks when the spool has less than the job's grams + 10%.
- Approval TTL: a Start tap answers one request and only within `policy.approval_ttl_minutes`; expired requests return
  to `staged` and the phone notification is withdrawn.
- Starts are serialised per printer, so concurrent taps or chat consents send one print.
- Restart recovery: on every Moonraker (re)connect, printing jobs are settled from Moonraker's history and an `approved`
  job orphaned by a crash returns to `staged`.
- Timelapse frames are rendered to mp4; the completion alert carries actual vs. estimated time, grams and the link.

## Phase 2 — Bed-clear check and `auto_start` ✅

- The bed is a recorded fact: a print starting or ending marks it `occupied`; a human clears it ("Bed cleared" phone
  button or quoted `mark_bed_clear`). Every start is blocked while it is occupied.
- Deterministic check: empty-bed reference per printer, cropped region, per-channel brightness matching, changed-pixel
  fraction vs. `threshold`. No model.
- Every moment a human knows the answer (after a print; on "Bed cleared") produces a labelled check; a new reference
  restarts the record.
- `auto_start` (per printer, opt-in): bed marked clear + live check clear + last `min_agreements` labelled checks agree
  + inside `auto_start_hours`. Unattended starts alert with the check's snapshot.
- Bed pose (bed-slingers with a frame camera): warden-sliced jobs park at `bed_check.pose` with steppers held;
  checks and references only at that pose; opt-in `rehome_y` (Y only, Z never moves).

## Phase 3 — Queue and scheduling ✅

- Per-printer queue (`queue`, `move_job`, `offer_next`); the next unblocked job is offered (tap or auto_start) after
  `submit_job` and whenever the bed is marked clear, one offer at a time.
- Location routing picks the printer with the material loaded that frees up soonest; `finish_window` keeps unattended
  starts from finishing at night and flags it on tapped requests.
- Slice checks: model fit (and `copies`) before slicing; extrusion extents, temperatures vs. material and
  `blocking_warnings` after. Findings block until `waive_blockers` with the operator's consent.
- `copies=N` (`--clone-objects` + `--arrange`) and `orient` (`--orient`).
- Presence-based quiet hours (0.3.0): `alerts.quiet_entity` / `quiet_states` mute like the time window.

## Phase 4 — Slicing quality ✅

- Slice cache keyed by geometry + final machine/process/filament settings + copies/orient/park + Orca binary.
- Per-model memory: geometry hash and overrides on every job; `model_history` and `submit_job`'s `history` show
  earlier settings and outcomes (advisory only).
- Per-spool temperatures from Spoolman (`settings_extruder_temp`, `settings_bed_temp`) as filament overrides.
- ASA, TPU, PLA-CF alongside PLA/PETG/ABS.
- Found by running OrcaSlicer 2.4.2 for real: the temperature check now judges the highest temperature set (the
  Artillery start gcode preheats to 140°C), extrusion counts only from a known position, and the house rules pick the
  High Temp Plate (Orca's default Cool Plate gave PLA a 35°C bed).
- 3MF projects (0.3.0): geometry only, one plate per job (`plate=N`); the project's settings and gcode are
  ignored, modifier volumes dropped, negative parts refused.

## Phase 5 — Monitoring depth ✅

- Rules over discovered objects: fan stall (tachometer fans), filament runout, board/host and configured temperature
  limits; Klipper shutdowns classified with a hint.
- First-layer check-in at a configurable layer (Looks good / Cancel print) and Resume / Cancel on Obico pauses, both
  bound to the job and refused if another file is printing. Cancel and resume are tap-only; no MCP tool.
- Alert routing: quiet hours for info/warning (critical always), configurable cooldown.

## Phase 6 — History and insight ✅

- Jobs record actual print time, grams and cost (Spoolman price); prints settled after a restart take them from
  Moonraker's history.
- `printer_stats`: estimate accuracy per printer/quality, failure rates and reasons by printer/material/quality,
  monthly prints/hours/grams/cost. `print_history` lists the jobs.
- ETA correction per printer (median of recent actual/estimate, ≥3 prints, clamped) used in routing, finish_window
  and notifications.
- HA entities per printer via the REST states API (state, progress, finish, queue, bed, material).
- MQTT discovery (0.3.0): with `home_assistant.mqtt` the same entities are published with unique_ids, one
  device per printer, retained, with availability; without it the REST approach needs no broker.

## Phase 7 — Packaging and ecosystem ✅ (warden side)

- Versioned releases: `v*` tags build and push `ghcr.io/moellere/print-warden` (tag checked against
  `pyproject.toml`); `CHANGELOG.md`, `docs/releasing.md`, `docs/operations.md`.
- `/healthz` status contract (api 1) with the version, for monitors.
- Previews drawn from the gcode, because headless OrcaSlicer 2.4.2 cannot render thumbnails (its CLI requests an
  OpenGL 3.4 context, which does not exist).
- homelab-helper reads `/healthz` as its read-only `printwarden` source (`helper discover printwarden`): warden
  unreachable, printer offline, Klipper not ready and stale telemetry become findings there.

## Phase 8 — Live validation and operations ✅ (0.4.0)

- `print-warden check`: profiles resolve; Moonraker (and its power device), cameras (must return an image), Home
  Assistant (token, notify service, lights, quiet entity), Spoolman and the broker answer. Read-only; exit 1 on failure.
- `docs/live-validation.md`: a runbook and sign-off table per printer.
- Default port 8710 again (0.7): the 0.3 move to 8720 assumed homelab-helper's status endpoint shared the host; it does not.

Done when: every sign-off row is signed on both printers, or has an issue.

## Phase 9 — Learn from how prints ended ✅ (0.4.0)

- After each print, the end photo on the phone with Good / Failed and a reason (adhesion, spaghetti, layer shift,
  under-extrusion, other); the stats report labelled failure reasons, not only Klipper's.
- A model that failed with given settings is flagged on `submit_job` (advisory, never a block).

Done when: failure rates by material and quality come from labelled outcomes.

## Phase 10 — Filament and maintenance ✅ (0.4.0)

- Reorder alert: remaining grams per material across Spoolman against what the queue needs.
- Drying reminders for hygroscopic materials by how long a spool has been open.
- Maintenance counters (print hours since nozzle change, lubrication, belt check) as entities, reset by a tap.

Done when: a low spool or an overdue service raises one alert, and a tap clears it.

## Phase 11 — Smarter scheduling ✅ (0.4.0)

- `copies=N` split across printers with the same material loaded.
- Optional cheap-power window from an HA price sensor for long prints, inside `finish_window`.

Done when: a 10-copy job on two idle printers finishes in about half the time, every start still tap- or
auto_start-gated.

## Phase 12 — Deeper homelab-helper integration ✅ (0.4.0)

- Warden events (Klipper shutdowns, repeated failures, overdue maintenance) in the status contract as an added field
  (api 1 only gains fields); homelab-helper turns them into findings.

Done when: a thermal-runaway shutdown appears in `helper findings list` with its classified cause.

## Phase 13 — Live sign-off

- `docs/live-validation.md` walked on both printers; each failed row becomes an issue and a 0.4.x fix.
- homelab-helper: a printer removed from the warden resolves its findings (the status lists every printer); a
  homelab-helper release with the printwarden source when the operator names the version.

Done when: every sign-off row is signed or has an issue.

## Phase 14 — Full 3MF projects ✅ (build)

- A 3MF is sliced as the project (modifiers, negative parts, per-object settings) with the printer's settings loaded
  over it. Every gcode-bearing setting of the project (`*_gcode`, `post_process`) is replaced by a sentinel and
  embedded gcode is dropped; a sentinel in the output for a setting the printer profile defines blocks the job.
- Found by slicing for real: OrcaSlicer 2.4.2 keeps the project's value for gcode settings the printer profile does
  not define (`file_start_gcode`, the extrusion-role change scripts), so without the sanitizer a project could run
  its own gcode at file start. Orca crashes on a project with no `project_settings.config`, so it is kept, cleaned.
- `copies` / `orient` re-arrange the plate and fall back to geometry only.

Done when: a plate with a negative part slices with its hole, and no project gcode reaches the printer.

## Phase 15 — Did the part stay on the bed ✅ (build)

- A one-time bed-camera calibration (four bed corners tapped in a reference image) maps bed coordinates to the image;
  after a "complete" print, at the parked pose, the footprint the gcode drew is compared with what changed. Nothing
  there pre-fills the outcome as "probably failed"; a person still confirms. Deterministic, no model.
- The footprint is Orca's part extrusion on the first layers (`;TYPE:` marks drop the purge line, skirt and prime
  tower), split into parts by connected region, so one detached part of three is named.

Done when: a removed part is flagged before anyone looks.

## Phase 16 — Per-spool tuning and calibration prints ✅ (build)

- Flow ratio and pressure advance per spool in Spoolman extra fields, applied as filament overrides.
- `calibrate(printer, spool, kind)` generates a temperature / flow / pressure-advance print; the outcome prompt asks
  which section was best and records it on the spool.
- Found by slicing for real: a tower whose sections alternated in width overhung every other section and brought
  tree supports (97 extra support layers); the tower now only steps inward. Klipper keeps `M221` and pressure
  advance after a print, so each tower ends by restoring them (the live pressure advance comes from Moonraker).

Done when: a new spool goes from calibration print to tuned settings on the next job without editing a profile.

## Phase 17 — Read-only status page and model intake ✅ (build)

- `/status` (token-guarded): printers, queues, ETAs, bed state, last snapshots, upkeep due. Actions stay on the phone.
  Snapshots load from the open `/files` route, so the token is not copied into image URLs.
- A Printables / Thingiverse page URL resolves to its model files, with license and author kept on the job; any
  other page yields the model files it links. Thingiverse is its v1 API (app token); Printables has no public API, so
  the warden uses the GraphQL endpoint its site calls. Neither site is reachable from the build container, so both
  are covered by mocked tests and wait on a live row.

Done when: the page shows both printers live and `submit_job` takes a model page URL.

## Phase 18 — Printer profiles for any printer ✅ (build)

- Use any OrcaSlicer vendor's profiles, not only Artillery: list vendors/printers in Orca's bundled profiles and
  write the `printers.yaml` slicer block for one.
- Import a user's own Orca/Bambu printer, process and filament presets (exported `.json` or `.orca_printer` /
  `.bbscfg` bundles) into a warden profile directory, resolving `inherits` against the bundled vendors.
- Generate a printer profile from Klipper itself (bed size from `printer.cfg` limits via Moonraker, nozzle, kinematics,
  start/end macros) on top of a generic base when no vendor profile fits.

Done when: a printer not in the Artillery set is configured from scratch with one command and slices correctly.

Found by slicing for real (OrcaSlicer 2.4.2):

- 465 bundled presets have a file name that is not their `name`, and `fdm_machine_common` and friends exist in many
  vendors with different contents, so presets are indexed by `name` and a parent resolves in its child's vendor
  first, then Orca's filament library. All 9,834 instantiated bundled presets resolve.
- Orca's CLI refuses (rc -17) a machine whose name or `from: User` it cannot match to a bundled printer. A user's
  preset is therefore passed with `inherits` naming its nearest bundled ancestor, and a process whose compatibility
  list does not name that printer gets it added (printers.yaml already pairs them).
- A bundled printer may inherit a sibling (another nozzle); counting the whole chain as the same printer gave a 0.2 mm
  nozzle the 0.4 mm processes, so only a user's copy matches its bundled parent.
- Cubicon's bundled filaments set `default_filament_colour` to a string, which aborts Orca's CLI; it is passed as a
  list.
- 34 printers sampled across 27 vendors, plus the Creality K1, a profile from a Klipper config and an imported Orca
  bundle, sliced a cube with the generated block. All but one had no blocker: the Anycubic Kobra 2 Pro's start gcode
  purges at Y226 on a 220 mm printable area, which the extents check blocks.


## Phase 19 — Profile and check polish ✅ (build)

- A per-printer `purge_zone`: the start gcode's purge may extrude there, outside the printable area, while the part
  stays strictly on it (bundled start gcode such as the Anycubic Kobra 2 Pro's purges at Y226 on a 220 mm area).
- `print-warden profiles diff`: a snapshot of every preset printers.yaml uses, flattened; after an Orca upgrade, the
  settings that changed per printer, so a profile change does not alter prints silently.
- `print-warden check` validates the Thingiverse token, and with `--sites` that Printables still takes the warden's
  query.

Done when: the Kobra 2 Pro slices without a waiver, and an Orca upgrade lists what changed per printer.

Found by slicing for real: after `G28` the Kobra's X is unknown to the gcode, so only the purge line's end is known;
the suggested zone is therefore the strip along the bed edge the purge crossed, not the purge's own (partial) box.
With `purge_zone: [0, 222, 220, 230]` the Kobra 2 Pro's bundled profile slices with no blocker.

## Phase 20 — Multi-plate projects and batches ✅ (build)

- A 3MF with several plates becomes one batch of jobs, routed across printers like `submit_split`; each job still
  starts on its own tap.
- Saved batches ("the usual set") re-queued with one call; a batch's combined estimate and filament checked against
  Spoolman stock.

Done when: a 4-plate project is queued in one call, prints across both printers, and its batch shows progress.

Each plate is timed on every printer as the job itself will be sliced (the project, its printer's settings), so the
real job usually comes from the slice cache. Assignment is the longest-processing-time rule: longest first, each to
the printer that would finish it soonest.

## Phase 21 — A staging page ✅ (build)

- `/status` gains upload, material and quality, a slice preview and "add to queue". Nothing on it starts, cancels or
  waives: those stay on the phone tap. Same token, plus a CSRF token on its forms.

Done when: someone on the household network uploads an STL and it appears as an offer on the phone.

Slicing stages the job without queueing it, so a look at the preview comes before the queue; Add to queue and Discard
only touch jobs the page staged. The CSRF token is an HMAC of the hour (a per-process secret when the warden runs
without a token, which is when it matters most).

## Phase 22 — Real energy and cost per print ✅ (build)

- Optional `power_entity` per printer (a Home Assistant energy or power sensor): the kWh of each print, times a
  configured or live price, is a cost on the job; `printer_stats` splits filament from energy and shows idle heat-up.
  The cheap-power hold uses the measured draw.

Done when: a print's cost includes measured kWh within a few percent of the sensor's own total.

An energy counter is read at start, first layer and end; a power sensor is sampled every 30 s and integrated, with the
running total in the job store so a restart mid-print keeps it. The hold uses a printer's mean draw over the last
90 days of metered prints. A measured price per print uses the mean of the price at start and end, not an hourly
integral: close enough for a price that changes hourly and a print of a few hours, and said so here.

## Phase 23 — Multi-material (MMU and toolchangers)

- Klipper MMUs (Happy Hare / ERCF) and toolchangers: a filament per gate or tool, each its own Spoolman spool;
  per-tool material checks; Orca's multi-filament slicing with flush volumes from its profiles; spool usage per tool.
- Only if a multi-material printer is (or will be) in use: the MMU behaviour needs real hardware to validate.

Done when: a two-colour print is sliced, checked, started by tap and deducts both spools.

## Phase 24 — Why a print failed, and Reprint ✅ (build)

- A print that stops with a Klipper error records why: `print_stats.message`, the shutdown message, and the `!! `
  errors and last command from Moonraker's gcode store, classified (not homed, move out of range, cold extrusion,
  extrusion limits, unknown command, probe, file, and every shutdown cause) with what to check.
- The failure prompt leads with the cause and offers **Reprint**: the job's own gcode queued again, started by tap
  like any job. A failure labelled by hand is followed by the same offer.
- A cause seen twice on one printer in 14 days warns on `submit_job`; `printer_stats` counts causes per printer.

Done when: an error print, replayed, shows its cause on the phone and Reprint queues it.

## Phase 25 — Away mode ✅ (build)

- From Home Assistant presence (state only, never recorded): away, no auto-start and long prints are not offered
  unless allowed; alerts and the pause/cancel prompts ignore quiet hours. Back home: a "while you were out" summary.

Done when: away, a queued job is neither offered nor auto-started, and coming home brings the summary.

Offers are not held while away by default: a tap can come from anywhere, so only `away_offer_max_hours` holds them.
Unattended starts are, and an unreadable presence entity counts as away for them (the safe side) but not for alerts.

## Phase 26 — Printer health and config drift ✅ (build)

- Read-only through Moonraker: `printer.cfg` (and includes) diffed against a snapshot, Klipper / Moonraker / MCU
  firmware versions and mismatches, probe and mesh drift from the saved `bed_mesh` profiles. Findings feed
  homelab-helper's printwarden source.

Done when: a changed `printer.cfg` or a version mismatch shows as a finding before the next print.

The diff is of Klipper's parsed settings rather than the files, so includes need no fetching and comments or
reordering are not changes. `/healthz` carries only the finding kinds (details can name files); homelab-helper's
printwarden source still needs to turn them into findings.

## Phase 27 — Spool inventory ✅ (build)

Spoolman stays the system of record; the warden runs the physical workflows around it, from chat, the phone and a
`/spools` page (same token as `/status`, forms like `/stage`).

- **Register:** a new spool in one step (vendor, material, colour, net weight, empty-spool weight, price, where it is
  stored). The filament is matched or created in Spoolman, and a short spool code is shown for a label. Optional:
  an NFC sticker on the spool, bound with one Home Assistant tag scan.
- **Weigh-ins:** record a gross weight (scale reading); remaining = gross − empty-spool weight, written to Spoolman.
  The difference from the warden's counted use is kept per spool; a drift over ~5 % flags a wrong density or diameter.
  Periodic validation: a spool not weighed for `upkeep.weigh_every_days`, or after a set amount used, gets a phone
  prompt that takes the number as a reply.
- **Swap:** a guided switch-out per printer: weigh the outgoing spool (optional), pick or scan the incoming one, and
  the warden sets it active, checks it against the printer's queue (material, enough grams), and says if it is due
  for drying. A spool can be retired (empty) or moved to storage.

Done when: a new spool goes from the box to registered, loaded and weighed again with no Spoolman UI, and a
mis-set density shows as drift.

Built without the NFC sticker: the spool code on a label does the same job with no tag setup, and a Home Assistant
tag scan can follow when the codes prove too slow. The Spoolman writes (vendor, filament, spool, PATCH) are tested
against a mocked Spoolman; row 42 is the first real one.

## Phase 28 — Filament logistics ✅ (build)

- Reorder findings land on a Home Assistant to-do list. Optional humidity sensor per dry box replaces the days-open
  drying guess. Run-out forecast per material from recent use.
- Optional `spool_scale_entity` per printer (a load cell under the spool holder, e.g. HX711 + ESPHome): read while
  the printer is idle, less the spool's empty weight from Spoolman, it corrects the spool's remaining weight through
  the same weigh-in path as Phase 27.

Done when: a low material appears on the HA list by itself, and a scale reading corrects Spoolman.

## Phase 29 — Live sign-off sprint ✅ (build)

- ✅ `print-warden validate <row>` sets up what a live-validation row needs where it can (a pause left alone, an
  error gcode, a test batch), checks the result against the warden's own state, and records it: 21 rows check
  themselves or what follows from the operator's step, the rest are signed by hand; `validate report` fills in the
  sign-off table.
- ✅ `fault_test`: the error gcode, as a job that stops itself at layer 2 with a move Klipper refuses, kept out of
  the failure stats.

Done when: every row of `docs/live-validation.md` is signed or has an issue.

## Phase 30 — Rehearsal mode ✅ (build)

- ✅ `print-warden demo`: the warden, unchanged, against two simulated printers (Moonraker's HTTP routes and
  websocket, a print played layer by layer, pause/cancel/error/shutdown as on Klipper, history, a gcode store,
  printer.cfg settings and meshes), a simulated Home Assistant (alerts, notifications with buttons, entity states, the
  tap websocket) with a phone page, simulated cameras (the part on the bed until it is taken off) and a simulated
  slicer (`orca: sim`). Grace periods and the paused-print deadline run at the demo's speed.
- ✅ `tests/test_demo_e2e.py`: 15 rows of the runbook through `validate` against the demo on every CI run.

Done when: the checkable rows pass in CI against the simulator.

It found one bug on its first run: after a print stops with an error, Klipper leaves `print_stats` at `error` until
the next print, and the warden did not count that as idle, so nothing more was offered or started there (Reprint
included). `error` with Klipper ready is idle now.

## Phase 31 — The 1.0 contract ✅ (build)

- ✅ `docs/stability.md`: every public surface (CLI verbs, MCP tools and their arguments, HTTP routes, `/healthz`
  api 1, config sections, HA entities and MQTT topics, notification actions, the backup format) with what is
  promised about it, the safety invariants, and a deprecation policy. `tests/test_stability_doc.py` holds its
  tables to the code.
- ✅ `config.SCHEMA` lists every key the warden reads; `print-warden check` and the server's start-up warn on any
  other, with the closest known key.
- ✅ `print-warden backup` / `restore`: consistent database copies, profiles, bed references and sign-offs in one
  archive; restore refuses while a warden answers and keeps what it replaces. A database from the first release
  is upgraded in place (tested).

Done when: the contract is written and tested; 1.0 is cut once Phase 29's sign-off is complete on garagex4
(wyolax1, at another location, is not applicable for 1.0).

## Phase 32 — Weekly digest ✅ (build)

- ✅ `digest: {day, at}`: one phone summary a week. It covers prints done and failed (with the commonest reasons),
  hours, grams, kWh and cost, per printer and in all, then what is due: maintenance, drying, weigh-ins, reorders and
  materials running out within three weeks.
- ✅ It is computed from the rows the warden keeps, with no model, and fault tests are excluded. It is held while
  away and sent on return. The same numbers appear on `/status` ("This week") and from the `weekly_digest` tool.

Done when: a configured digest arrives once a week with the week's numbers, and waits while nobody is home.

## Phase 34 — Guided sign-off ✅ (build)

- ✅ `print-warden validate session --printer P --by EM` walks the runbook in order and asks each step on the
  phone (`ask_operator` / `operator_answer`, buttons that only record a tap).
  - A setup runs on Go.
  - A checkable row is polled until it passes (Skip meanwhile), and a failing one gets Retry / Fail with a note /
    Skip.
  - A row judged by eye is a Pass / Fail / Skip tap.
- ✅ It resumes, passing over signed rows. `--rows` limits it and `--terminal` asks at the terminal.
- ✅ It writes `<storage>/signoff-<printer>-<date>.md` with the table and each failure's note and checks. The PR
  that carries it is made from chat, since the warden has no GitHub access.

Done when: one printer's whole runbook can be signed in one session with the phone alone.

## Phase 35 — Record and replay ✅ (build)

- ✅ `print-warden record --printer P` subscribes to the printer's Moonraker as the warden does (read-only) and
  writes one print as JSON lines:
  - the snapshot, every status update and Klipper signal with its time;
  - then the gcode store and the history entry;
  - file names replaced with `recorded-<n>.gcode`.
- ✅ The simulator replays a recording whenever a print starts (`sim.SimPrinter(replay=...)`,
  `print-warden demo --replay demo-a=FILE`).
- ✅ `tests/test_record.py` replays every file in `tests/data/recordings/` to its recorded end. Under the real warden,
  the fault recording's diagnosis comes from the recorded gcode store, and the shutdown recording's from its
  message.
- The two recordings there now come from the simulator, so they prove the path, not Klipper. A replayed shutdown
  leaves the job printing, because the recording stops at Klipper's signal. What the printer reports after a shutdown,
  and whether the warden then settles the job, is the first thing a real recording will show.

Done when: CI replays at least one real error print and one real shutdown from each printer.

## Phase 36 — The week's plan ✅ (build)

- ✅ `plan.py`: each printer is a lane that is free after its current print plus a bed-clearing gap. Its queued
  jobs take, in order, the first 15-minute slot whose finish falls in its `finish_window` and whose start is outside
  quiet hours (`auto_start_hours` for an `auto_start` printer). The plan is pure and deterministic.
- ✅ `plan_week` and the Plan card on `/status` show "what prints when" and what each job waits for.
- ✅ `policy.plan_offers: true` holds the head of a queue until its slot and offers it then (checked every minute).
  It is off by default, so the plan only informs until it is turned on. A job with no slot in a week is offered as
  before, and nothing starts without a tap or `auto_start`.
- Cheap power is still the hourly price check before an offer; planning around a price forecast waits for a
  forecast source.

Done when: a mixed queue across both printers gets a plan that respects every window and is offered on time
(runbook row 46).

## Phase 38 — Plan around power prices ✅ (build)

- ✅ `energy.plan_by_price` makes the planner read a price forecast from a Home Assistant sensor's attributes.
  `energy.price_forecast_entity` names the sensor, defaulting to `price_entity`. It understands Nord Pool's
  `raw_today`/`raw_tomorrow`, any list of `{start, end, value}`-like intervals, and hourly `today`/`tomorrow` lists.
- ✅ A job moves to the cheapest slot within `energy.plan_max_delay_hours` only when the forecast covers the whole
  print and the mean price is at least 10 % lower. Finish windows, quiet hours and auto-start hours still apply.
- ✅ `plan_week` says why ("cheaper power (~0.1 vs 0.3 a kWh)"). With `policy.plan_offers` the offer waits for that
  slot. The forecast is read at most every 15 minutes.
- Cheap power's offer-time hold (`policy.cheap_power`) is unchanged.

Done when: a long job queued in the dear hours is planned, and offered, in the cheap ones within its windows.

## Phase 39 — Adding a printer, guided ✅ (build)

- ✅ `print-warden add-printer NAME --moonraker URL` reads Moonraker read-only. It gets Klipper's config (for the
  machine preset, as `profiles klipper`), the webcams (as `cameras:`, unless `--camera` names them) and the power
  devices (one becomes `power_device`).
- ✅ It builds the entry (location, Moonraker, cameras, power device, the `slicer:` block that `profiles block` would
  print) and prints it. `--write [PATH]` inserts it under `printers:` with every other line kept. It refuses a name
  already there, or any unknown key the old config did not have.
- ✅ It runs `check`'s profile and Moonraker rows for the new printer, then names the sign-off subset:
  `validate session --printer NAME --rows 0,1,3,4,11,12,39`.
- Bed checks, lights, windows and maintenance stay hand-written: they need the operator's measurements.

Done when: a new Klipper printer goes from its Moonraker URL to a passing `check` and a short sign-off with one
command and a restart.

## Phase 40 — The web inbox and browser sign-in ✅ (build)

- ✅ Every button prompt is recorded as it is sent (even when the phone did not get it), keyed by its notification
  tag. It leaves when the warden withdraws it, when it is answered on either side, or after a week.
- ✅ `/inbox` shows the waiting prompts with their buttons, text replies included. A button runs the phone tap's
  handler (`via` "the web inbox"), and answering in the inbox withdraws the phone's notification. An expired Start,
  or a job awaiting approval with no prompt left, offers `REOFFER` (Offer again).
- ✅ `PRINT_WARDEN_OPERATOR_PASSWORD` signs a browser in for 30 days (HMAC cookie bound to the password, HttpOnly,
  SameSite=Strict; five wrong tries lock it for 10 minutes). `/status`, `/stage` and `/spools` take the cookie or
  the token; `/inbox` takes only the cookie. The token is what MCP clients hold, so it never answers a prompt.
- ✅ With the password set, a tap on a notification's body opens the inbox; `/status` links to it with the count.
- ✅ A prompt whose job has moved on (Start after the job left awaiting approval; first layer, Cancel or Resume
  after the print ended) is dropped from the inbox and withdrawn from the phone, which never happened before.
- Another push channel (ntfy) is left for later: its taps would reach the same handler.

Done when: a Start swiped away on the phone is started from the inbox, and the token alone cannot do it.

## Phase 41 — Undo a mistaken tap ✅ (build)

- ✅ Every answer, from the phone or the inbox, is kept for a day: action, button, prompt, `via`, time, and why a
  start, cancel or resume was refused.
- ✅ The inbox's **Recent** section lists them. **Undo** is offered only while it is safe: Skip while the job is still
  skipped (it returns to `staged` and the queue offers it again); an outcome label while it is unchanged (cleared,
  and the outcome prompt is sent again); Bed cleared while the bed is still marked clear and no print has started
  (occupied again, and any offer made since is withdrawn).
- ✅ Start, Cancel and Resume act on the printer, so they are listed without an Undo.
- Answers given in chat (`mark_bed_clear`, `label_print`, `skip_job`) are in the job log, not in Recent.

Done when: a Skip tapped by mistake on the phone is undone from the inbox and the job is offered again.

## Phase 42 — Say what the printer is doing ✅ (build)

- ✅ `phase.describe` turns a printer's live status into a stage: heating (which heater, how far), start sequence
  (heaters at target with the nozzle held below printing temperature: homing, probing, a mesh), printing (layer N of
  M, or progress for files without layer info), paused, cooling, idle, offline, or Klipper's own state.
- ✅ `/status` shows it on every printer card, and says why the Bed cleared button is missing (a print running, the
  bed already clear, a job waiting for its Start, or the bed state unknown). `print_status` returns it as
  `activity`.
- ✅ A refused Bed cleared names the stage: "still printing (heating: bed 62/80 °C); clear the bed after the print
  ends", where it used to say "is printing; the bed cannot be clear" during heat-up.

Done when: a print heating up reads as heating, not as a stuck "printing 0 %".

## Phase 45 — The sign-off finish line ✅ (build)

- ✅ `validate sign … --na "<why>"` records a row that does not apply to a printer; `sign all --na` covers a printer
  left out (wyolax1 for 1.0). n/a is settled everywhere a signature is: the listing, the report, the session.
- ✅ `validate ready` lists, per printer, each row still open with its kind, the command that settles it, whether
  CI already proves the warden's side (`CI_ROWS`, shared with the demo's end-to-end test), and whether one run
  covers every printer. It exits 0 only when every row is settled.
- ✅ A session ends with "N row(s) left before 1.0" on the phone, at the terminal and in its sign-off file, which
  now has a "Left for 1.0" section.

Done when: `validate ready` reads "Ready for 1.0" on the operator's warden.

## Phase 48 — Tabs between the pages ✅ (build)

- ✅ `nav.bar` puts one tab bar on `/status`, `/inbox`, `/stage` and `/spools`: Status, Inbox (shown when sign-in is
  on, with the waiting count for a signed-in reader), Add a print, Spools, Health (JSON), and Spoolman's own UI in a
  new tab when `spoolman.url` is set. The current page is marked.
- ✅ A page opened with `?token=` carries the token on the tabs that accept it (Status, Add a print, Spools); the
  inbox takes only the sign-in and `/healthz` is open, so their links never carry it.

Done when: every page reaches every other in one tap.

## Phase 49 — A readable Health page ✅ (build)

- ✅ `/health` (the Health tab) renders the `/healthz` facts for a person, plus what only a signed-in reader sees:
  per printer, Moonraker's connection and update age (amber after 30 s), Klipper's state, the activity, the last
  shutdown with its cause and hint, the hourly printer-health findings in full, maintenance due, the power device,
  the last print and the week's outcomes.
- ✅ A warden card: Home Assistant and Spoolman reachability (checked at most every minute), the Obico webhook and
  browser sign-in (on or off), free storage (amber under 2 GB) and the version. The raw JSON is linked.
- `/healthz` itself is unchanged: it is the api-1 contract homelab-helper reads.

Done when: the Health tab says why a printer is unavailable without reading JSON.

## Phase 50 — Manage the queue from the browser ✅ (build)

- ✅ For a browser signed in as the operator (the token alone is not enough), each queued job on `/status` has
  Top / ↑ / ↓ (the same reordering as `move_job`), Offer now (`request_start`: the Start offer goes to the phone
  and the inbox) and Skip (`skip_job`, recorded under Recent with Undo). They post to `/queue` with the page's CSRF
  token; a job that is no longer queued is refused with the reason.
- ✅ A job with slice blockers is marked "blocked" in the queue.
- Moving a job to another printer is left out: it needs a slice for that printer, so it is a new submission.

Done when: queued jobs are reordered and skipped without opening chat.

## Phase 51 — Print history ✅ (build)

- ✅ `/history` (the History tab): prints of the last `days` (30 by default), newest first, filtered by printer and
  by outcome (good, failed, unlabelled); fault tests are left out as they are from the stats. Each print shows
  material and quality, finish time, duration, grams, cost and kWh, the label or state, the Klipper failure cause
  and detail, the slicer preview, the timelapse and the model's page.
- ✅ A summary: prints, failures, hours and grams, good prints per printer, the three commonest Klipper errors.
- ✅ Signed in: Good / Failed-with-a-reason on an unlabelled print (`label_job`, recorded under Recent with Undo) and
  Reprint on any finished one (`reprint`: queued, offered like any job, started only on a tap).
- The end-of-print photo is not kept on the job, so the card shows the slicer preview and the timelapse.

Done when: last week's failed print is found, its cause read and it is requeued from the browser.

## Phase 47 — Chat answers in Recent ✅ (build)

- ✅ `mark_bed_clear`, `label_print`, `skip_job` and `start_print` record their answer like a tap: `via` "chat", with
  the quoted words (or the reason) beside the job, and a refused start's reason.
- ✅ Undo follows the same rules as for taps: a chat label is cleared and asked again while unchanged (verb `LABEL`),
  a chat Bed cleared while no print has started, a chat skip while the job is still skipped; a chat start has none.
- The queue page's Skip uses the internal `_skip_job`, so it is recorded once, as "the queue on /status".

Done when: a label given in chat is undone from the inbox.

## Phase 43 — ntfy as a second push channel ✅ (build)

- ✅ `ntfy: {url, topic, token_env, only}`: every prompt that goes through `notify_actionable` is also published to
  the topic (JSON publish, `Authorization: Bearer` from `token_env`), or only there with `only: true`. A tap on the
  message opens the inbox; the slicer preview or snapshot is attached.
- ✅ Each button (up to three; typed replies stay in the inbox) is an ntfy `http` action posting a tap token to
  `/ntfy/tap`. The token is the action and an expiry (a day), HMAC-signed with a random secret kept in the warden's
  database, never the API token. The warden refuses a bad signature, an expired or reused token, and one whose
  prompt is no longer open; otherwise it is the phone's tap (`via` "ntfy tap").

Done when: a Start tapped in the ntfy app starts the print, and the same button does nothing a second time.

## Phase 44 — The other location ✅ (build)

- ✅ `server.oauth.pages` (with `client_id`, optional `client_secret_env`, `authorize_url`, `token_url`): the public
  hostname serves `/status`, `/history`, `/health`, `/inbox`, `/stage`, `/spools`, `/queue`, sign-in and `/files` to a
  browser session. `BrowserLogin` sends the browser to the provider (authorization code, PKCE S256, a state bound to
  a 10-minute signed cookie), exchanges the code at `/oauth/callback`, checks the access token with the same
  `TokenChecker` as `/mcp`, and gives an operator-group account an 8-hour session cookie signed with a key kept in
  the warden's database. A queue-group account is refused. The pages then ask for the operator password as on the
  LAN.
- ✅ `/ntfy/tap` is served on the public hostname, so ntfy buttons work away from home (each token is signed and
  single-use).
- ✅ `/status?location=…` shows one place's printers, with chips when there is more than one location; History
  already filters by printer.
- A "prints away" section in the weekly digest is left for when both places print regularly.

Done when: wyolax1's bed is cleared and its next print offered from another network.

## Phase 37 — Act on the real recordings ✅ (build)

- ✅ garagex4's recordings of rows 39, 13 and 25 are in `tests/data/recordings/` and replay in CI.
- ✅ The cancel recording showed a gap: this printer's cancel never reports `cancelled`; it drops to `standby` and
  clears the filename. `RuleEngine` now reads `printing`/`paused` → `standby` as a cancel, with the file it last saw.
- ✅ The shutdown recording showed Mainsail's emergency stop as "Shutdown due to webhooks request", which the
  classifier did not know; it is `emergency_stop` now. A Klipper shutdown also settles the running job at once.
- ✅ The fault recording replays to `move_out_of_range`, and its heaters are switched off by the cooling step under
  the warden. On the live run the X4's own CANCEL_PRINT (most likely sent by its touchscreen after the error) switched
  them off 40 s later, inside the warden's 2-minute grace, so the cooling step had nothing to do; the vendor clean-up
  (`error` → `standby`, file reset) is not a second event.
- ✅ A refused phone tap says why.

Done when: CI replays real Klipper behaviour for the fault, the cancel and the emergency stop.

## Phase 52 — Health knows about clocks and releases ✅ (build)

- ✅ Each printer card on `/health` compares the printer host's clock with the warden's, from the HTTP `Date` header
  of Moonraker's `/server/info` against the middle of the request, and warns past 30 s (garagex4 was 112 s behind;
  Moonraker's history, and so a print settled after a restart, carries that clock).
- ✅ The warden card names the newest release, from GitHub's public releases API once a day at most
  (`server.update_check: false` turns it off), and when one is newer, the update command: `docker compose pull`
  for a released image (`PRINT_WARDEN_BUILD=image`, set by the release workflow) or a checkout of the tag and
  `docker compose up -d --build` for a source build.

Done when: a skewed printer clock and an outdated warden both show on the Health tab.

## Phase 53 — Cooling after a failure, per printer ✅ (build)

- ✅ `cool_after_error_s` and `cool_after_cancel_s` on each printer (120 s by default, the old fixed grace) set how long
  the warden waits after a print errors or is cancelled before switching off heaters still on.
- ✅ Each cool-down is recorded: by the warden (it sent TURN_OFF_HEATERS) or by the printer (the heaters were already
  off, as garagex4's CANCEL_PRINT does). The Health page shows the last one and the printer's two graces.

Done when: a printer set to 30 s is cooled 30 s after an error.

## Phase 54 — Move a queued job to another printer ✅ (build)

- ✅ `_move_targets` lists the printers a queued job may move to: sliceable, with its material and quality configured,
  and its material loaded when the warden knows what is loaded.
- ✅ "Move to <printer>" on `/status` (operator sign-in) copies the job's STL to the uploads, slices it with
  `_submit_job` for that printer with the same material, quality, copies, orientation, overrides and offer flag, keeps
  the model page's attribution, and skips the old job, recorded under Recent so Undo restores it. The bed and slice
  checks apply as for any job; the new job starts only on a tap.
- A 3MF project moves as its plate's geometry (its per-object settings are not carried over).

Done when: a job queued on one printer is printed on the other without resubmitting it.

## Phase 55 — Sign-off from the browser ✅ (build)

- ✅ A **Sign-off** tab (`/signoff`): per printer, the rows not yet signed, n/a or tied to an issue, each with what
  it asks, its kind and last result; the settled rows folded away.
- ✅ For a signed-in operator: run a row's checks in the warden (its setup first when ticked; the initials sign it
  when they pass), sign a manual row or one whose checks passed, mark a row n/a with a reason, stage a test cube
  with or without its Start offer. One run at a time; the page refreshes and shows its output.
- ✅ `/signoff/report` downloads the rows left and the sign-off table as Markdown. Same `validation.json` as
  `print-warden validate`; the API token reads the page and presses nothing.

Done when: garagex4's open rows can be settled from a phone without a shell on the warden host.

## Phase 56 — Notice a broken timelapse ✅ (build)

- ✅ `timelapse.problems`: fewer frames than half the slicer's layers (from 10 layers up), every frame the same
  picture, or layer snapshots that failed during the print.
- ✅ Named in the completion alert ("timelapse: 3 frame(s) for 21 layers"), noted on the job, logged as a
  `timelapse_problem` warning; a print with layers and a camera but no frames is checked too.
- ✅ The Health page shows the last timelapse's frames per printer, amber with the reason when something is wrong.

Done when: a print whose layer counting stops early (garagex4's 3 frames for 21 layers) says so in its completion
alert.

## Phase 57 — Update a copied deploy folder in one step ✅ (build)

- ✅ `./update.sh v<version>` in a deploy folder that is a copy of the release files: downloads and unpacks the
  release first (nothing changes if that fails), replaces `src/`, copies every other release file over its old copy,
  and runs `docker compose up -d --build` (`--no-build` skips it). It refuses a git clone.
- ✅ `printers.yaml`, `.env`, `data/` and `compose.override.yml` are never touched; an edited `compose.yml` or
  `slicer/house-rules.json` is kept, with the release's copy as `<file>.new` (`.release-files` remembers what was
  installed, so an unedited one follows the release).
- ✅ The Health page's update hint for a source build names it.

Done when: covomv moves to the next release with one command.

## Phase 59 — Cold rooms and a Restart button ✅ (build)

- ✅ An ADC-out-of-range shutdown on an idle printer whose reading sits within 10 °C under `min_temp` is `cold_room`
  (warning): lower `min_temp` or warm the room. A hot extruder that drops, or a reading far out of range, stays
  `thermistor_out_of_range`. wyolax1 shut down this way on 12/07 and 12/16 (4.2 °C against 5).
- ✅ A shutdown with no print running sends its alert as a prompt with **Restart firmware**: a tap sends
  FIRMWARE_RESTART, refused unless Klipper is still shut down and nothing prints. Withdrawn when Klipper is ready.
  No MCP tool restarts firmware.

Done when: wyolax1's next cold shutdown reads as a cold room and one tap brings Klipper back.

## Phase 58 — Klipper restarts are not alerts ✅ (build)

- ✅ `klippy_disconnected` on an idle printer is logged at info; the watcher alerts (critical) only if Klipper is not
  ready again within `DISCONNECT_GRACE_S` (60 s). During a print it alerts at once, as before. garagex4 sent five
  of these alerts on 12/05–12/06, each a FIRMWARE_RESTART after a shutdown.

Done when: an e-stop followed by FIRMWARE_RESTART sends one alert (the shutdown), not three.

## Phase 60 — Costs that fill in ✅ (build)

Every print on record had `cost` and `energy_kwh` null: none of the five spools in Spoolman has a price, and no
printer has a `power_entity`.

- ✅ Spools with no price (`spools.unpriced`) are named on the Health page (Warden card), in `upkeep_report` and in
  the weekly digest; the Spools tab marks each **no price** and has a **Set a spool's price** form, also
  `price_spool(spool, price, priced_by)`. A spool without a net weight takes its filament's.
- ✅ Per-printer `print_w` and optional `idle_w`: with no `power_entity`, each print gets an estimated kWh (watts ×
  print time, idle watts × the rest of start to finish) and energy cost, marked `energy_estimated`, shown as an
  estimate in History and left out of the measured mean draw. A sensor always wins.

Done when: the next garagex4 print shows a cost and an estimated kWh (needs S6's price and garagex4's `print_w` set).

## Phase 61 — One alert per failure ✅ (build)

- ✅ Obico's `PrintCancelled` and `PrintPaused` notices wait `ECHO_WAIT_S` (5 s) for the warden's own event about the
  same print (error, cancel, shutdown, cancel tap, pause, within 2 minutes) and are then logged, not sent, marked
  "already reported as …". Obico's failure detection still always alerts. garagex4's fault test on 12/05 sent two
  critical alerts a second apart, one from each.
- ✅ Jobs settled from Moonraker history after a warden restart are logged one by one and alerted once per printer
  (`jobs_reconciled`, a warning if any failed).

Done when: a fault test sends one alert, not two.

## Phase 62 — Upkeep that is switched on ✅ (build)

Neither printer had a `maintenance` block and `upkeep.weigh_every_days` was unset, so `upkeep_status` was empty and
no reminder could fire.

- ✅ `print-warden check` warns per printer with no maintenance items and prints `upkeep.starter_block()` (nozzle
  300 h, lubrication 200 h, belts 90 d) to paste; it never writes printers.yaml. It warns when Spoolman is set and
  `upkeep.weigh_every_days` is not.
- ✅ The Health page's Maintenance row says "none set up"; `upkeep_report` gains `not_set_up` and the weekly digest
  lists it under "Not set up (no reminders)". `/healthz` is unchanged.

Done when: garagex4 has a maintenance block and its first item shows hours since it was last done.

## Phase 63 — Unlabelled prints get a second ask ✅ (build)

4 of garagex4's last 9 prints had no outcome label, so the failure stats and the "failed before" warning worked from
half the data.

- ✅ A finished print unlabelled `outcome.FOLLOWUP_AFTER_S` (12 h) later gets one follow-up with the same Good /
  Failed buttons under the same tag, from the hourly upkeep pass, never in quiet hours. Prints that ended over 48 h
  ago, calibration towers and fault tests are not asked about; a print is followed up once.
- ✅ The weekly digest counts the week's prints not labelled yet. The History page's **unlabelled** filter (Phase 51)
  is where to catch up, and the follow-up links it.

Done when: a print ignored at its first prompt gets labelled from the follow-up.

## Phase 64 — A waiting job does not sit behind a forgotten bed ✅ (build)

garagex4's bed was marked occupied from 12/07 06:31, after the last validate cube, and a staged job waited behind it
for 11 days with nothing said.

- ✅ `nudges.bed_reminder_due`: a bed occupied `BED_AFTER_S` (12 h) with no print running and a job queued gets the
  Bed cleared prompt again, at most every `BED_EVERY_S` (24 h), from the hourly pass, never in quiet hours. No job
  waiting, no reminder.
- ✅ `nudges.stale_jobs`: a job still queued 7 days after it was created is asked about once, with Skip (undoable
  from the inbox); ignoring the prompt keeps it.
- ✅ The Status page shows "Bed occupied for 11 d · 1 job(s) waiting".

Done when: garagex4's waiting job brings a bed reminder, and a tap on Bed cleared leads to its Start offer.

## Phase 65 — Stats that tell the truth ✅ (build)

garagex4's 90-day stats read draft at a 50 % failure rate and "cancelled while the warden was away (history)" as the top
reason, almost all from sign-off cubes; each new cube carried three stacked "failed before" warnings quoting notes.

- ✅ `calibration.is_signoff` / `is_test`: sign-off cubes join fault tests outside failure rates and reasons
  (`printer_stats` by printer, material and quality, Klipper error counts), the digest's reasons, the Health page's
  week and the repeated-cause warning. Estimate accuracy and monthly totals keep them: they were real prints.
- ✅ `outcome.error_reason`: an unlabelled failure counts by its cause (`cancelled`, `klippy_shutdown`, `print_error`,
  `unknown`) instead of the note's text.
- ✅ "Failed before" is one line, newest failures first, each by cause. Sign-off cubes still count there: row 8 checks
  that warning on a re-submitted cube.

Done when: `printer_stats` for garagex4 shows real reasons and draft no longer reads 50 %.

## Phase 66 — Know which version is deployed ✅ (build)

wyolax1 sent a critical "Klipper disconnected" on 12/17 while shut down, which 0.22.0 no longer does, and nothing
in chat could say which version runs. The Health page's release check (Phase 52) had never fired: it read GitHub's
`releases/latest`, and this repository publishes tags, not Release objects, so it always got a 404.

- ✅ `upkeep_checks.latest_release` reads the tags API and takes the newest `vX.Y.Z` (`newest_tag`).
- ✅ `warden_version()` (MCP, read-only): running version, newest release, whether to update and how.
- ✅ `version_tick`: one info alert a week while the warden runs more than one minor release behind
  (`minors_behind`).

Done when: asking from chat which version the warden runs answers 0.23.0 (or later) after the update.

## Phase 67 — A printer that stays down is not forgotten ✅ (build)

wyolax1 shut down on 12/16 (4.2 °C against a min_temp of 5) and was still down two days later after one alert.

- ✅ `nudges.down_since` reads when Klipper stopped being ready from the event log (the oldest shutdown, disconnect
  or unreachable since the last `klippy_ready` or print start); the hourly pass records when it first saw a printer
  down if the log has nothing.
- ✅ `down_nudges`: down `DOWN_AFTER_S` (12 h) is raised again at most every `DOWN_EVERY_S` (24 h), never in quiet
  hours, with the cause and hint; a shutdown with nothing printing carries Restart firmware under the restart tag
  (withdrawn when Klipper is ready), anything else is a warning alert.
- ✅ The Status page shows "Down for …, since …"; the weekly digest lists "Klipper down: wyolax1 (2 d)".
  `/healthz` is unchanged.

Done when: wyolax1's shutdown is raised again the next day instead of going quiet.

## Phase 68 — Restart when the room is warm ✅ (build)

- ✅ Per-printer `room_sensor` (Home Assistant temperature, °C or °F): a `cold_room` shutdown's message and event
  carry the room's reading (`room_c`). `print-warden check` confirms the entity exists.
- ✅ A printer shut down as `cold_room`, still shut down and not printing, whose room reads `WARM_MARGIN_C` (3 °C)
  above the heater's `min_temp` gets one "the room is warm now" prompt per shutdown with Restart firmware; the tap
  is the same FIRMWARE_RESTART with the same refusals. The warden never restarts on its own.

Done when: wyolax1 comes back with one tap after the Wyola room warms up.

## Phase 69 — One Setup checklist ✅ (build)

Every month in `printer_stats` showed $0 and 0 kWh: no spool has a price and no printer has `print_w`.

- ✅ `setup_gaps.gaps`: no maintenance block, no `power_entity`/`print_w`, kWh with no energy price, no weigh-ins,
  unpriced spools, a cold-room printer with no `room_sensor`; each with why it matters and the line to add.
- ✅ The Health page's **Setup** card (absent when nothing is missing), `upkeep_status`'s `setup`, and
  `print-warden check`'s `setup` warnings (power and energy price; it already named maintenance and weigh-ins).
  Never writes config.

Done when: after setup, a garagex4 print shows a real cost and an estimated kWh.

## Phase 70 — What changed since your version ✅ (build)

The deployed warden was four minor releases behind on 12/19, and each release in between had its own upgrade notes.

- ✅ `upkeep_checks.upgrade_notes` reads `CHANGELOG.md` at the newest tag (once per tag) and `notes_between` keeps
  each release newer than the running one with the text after its **Upgrade notes:** marker.
- ✅ `warden_version()` returns `upgrade_notes`; the Health page's Version row lists them under the update command.
  Nothing is fetched while `server.update_check` is off or the warden is current. `/healthz` is unchanged.

Done when: a warden on 0.21 lists the 0.22–0.25 notes before it is updated.

## Phase 71 — A bed nobody has marked is asked about ✅ (build)

wyolax1's bed had never been marked, so it read unknown: it could not auto-start and the forgotten-bed reminder
(Phase 64) never applied.

- ✅ An idle printer whose bed reads unknown gets one "is the bed clear?" with **Bed cleared** from the hourly pass,
  never in quiet hours. Ignoring it leaves the bed unknown; the warden never marks it itself.

Done when: wyolax1's bed reads clear or occupied after one tap.

## Phase 72 — Klipper config history ✅ (build)

`printer_health` compares Klipper's parsed settings with one known-good snapshot. It cannot say what a file looked
like last week, or what changed just before a print started failing.

- ✅ Every `*.cfg` under Moonraker's config root is recorded after each Klipper restart and hourly. A version is
  kept only when the content changed, up to 50 per file. SAVE_CONFIG backups, hidden paths and `moonraker.conf`
  are skipped.
- ✅ A change after the first capture logs `config_changed` with lines added and removed per file. The status page
  shows it for a week.
- ✅ A `print_error` names the config files changed since the printer's last completed print.
- ✅ `config_history` and `config_diff` (read-only MCP tools). `config.db` is in the backup.

Done when: an edit to a printer's `printer.cfg` shows as a diff after its next restart.

## Phase 73 — Send a model over MCP ✅ (build)

Claude could design a part but not hand it over: a file reached the warden only by `curl` to `/upload` or by URL, and
a remote caller had only the URL.

- ✅ `send_model(filename, content, encoding?, sha256?)`: SCAD or ASCII STL as text, binary STL or 3MF as base64,
  gzip accepted. An incomplete file is refused and never replaces a stored one. It stores the file and nothing else.
- ✅ The reply carries the sha256 and an STL's triangle count and size in mm.
- ✅ The remote queue role has it: that role could already submit any model by URL.

Done when: a part designed in a chat is staged on a printer without leaving the chat.

## Phase 74 — One-time upload links ✅ (build)

`send_model` carries the file through the model, so every character of an STL costs tokens and a call holds 4 MB.
`/upload` avoids that but needs the API token in the client's shell.

- ✅ `request_upload(filename, sha256?)` returns a random link and its `curl` command. PUT to `/upload/<link>` takes
  one file under that name, once, within 10 minutes, with `send_model`'s checks and up to 100 MB.
- ✅ A refused or broken upload keeps the link; two uploads cannot share one. A restart closes open links.
- ✅ Local network only: not served on the public hostname and not in the remote queue role.

Done when: Claude Code on the LAN uploads a binary STL and stages it without the API token.

## Phase 75 — A restart that did not work ✅ (build)

wyolax1's Restart firmware was tapped on 12/20. Klipper came back in `error` ("Can not update MCU 'mcu' config as it is
shutdown"), a state the button refused, and nothing said so.

- ✅ `rules.restart_helps`: a restart is allowed while Klipper is shut down, or in an `error` whose message asks for
  FIRMWARE_RESTART. A config error is still refused. Still a person's tap, still never during a print.
- ✅ After a tap the warden watches Klipper for up to a minute: "Klipper is ready", or why not
  (`firmware_restart_failed`), with the button again when another restart may help. One tap is one restart.
- ✅ The daily "still down" reminder and the warm-room offer carry the button in that state too.

Done when: wyolax1 comes back from the phone after a restart that failed.

## Phase 76 — Finish times that include prep ✅ (build)

garagex4's last 19 completed prints each took 8 to 11 minutes longer than their print time, and no finish time said so.

- ✅ `stats.prep_s`: the median start-to-finish time less print time of a printer's last 20 completed prints.
- ✅ Added to finish times, `finish_window`, the queue, batch, split and week plans, and the choice of printer. The
  cheap-power rule still uses the print time alone.
- ✅ Shown apart from the print time ("0h 11m + 0h 10m prep"); `printer_stats` returns `prep_s`.

Done when: a short print's announced finish is within a few minutes of the real one.

## Phase 77 — Config history without the noise ✅ (build)

The recent config changes on garagex4 were all `saved_variables.cfg`, which macros rewrite during prints.

- ✅ Per-printer `config_ignore` (names or globs; default `saved_variables.cfg`): not read, not reported, and not
  named as a suspect when a print fails. Versions already recorded stay readable by path.

Done when: a week of prints with no config edit logs no `config_changed`.

## Phase 78 — A printer powered off at idle is not down ✅ (build)

wyolax1's PSU is switched off at idle while its board stays on USB power, so its Klipper is always "down". The
reminders never read the plug, and the plug itself read `init`, which counted as on.

- ✅ `PrinterWatcher.read_mains`: `on`, `off`, `unreadable` (Moonraker has no reading) or none.
- ✅ Off with nothing printing: "Powered off (normal when idle)" on the Status page; no reminder, digest line, disconnect
  alert or Restart button, and a tap on an old button is answered with "powered off".
- ✅ Unreadable for half an hour or more: one notice about the plug instead of the daily reminders. New shutdowns
  still alert, since a real fault cannot be told apart. `/healthz` is unchanged.

Done when: wyolax1 idles for a week with no Klipper reminder, and its plug problem was raised once.

## Phase 79 — Spool weights that are checked ✅ (build)

garagex4's white PETG ran out with 325 g still counted. It was entered as 1,000 g, as labelled, and never weighed.

- ✅ `swap_spool` with a new, never weighed spool asks for a scale reading on the phone, or "Full, as labelled".
- ✅ `weigh_spool` on a new spool works out the empty spool's weight from the net weight; a reading too light for that is
  refused as short, and one with a known empty weight says how much the spool really holds.
- ✅ `retire_spool` flags a spool that still had 50 g or more counted.

Prints started outside the warden, and the rest of a print after a mid-print swap, followed in Phase 83.

Done when: a new spool is weighed on loading and retires with under 50 g counted.

## Phase 80 — Low-spool alert ✅ (build)

The same spool's end was tied on, so the runout switch kept seeing filament and the print carried on with none.

- ✅ One alert per print once the loaded spool is down to `upkeep.low_spool_g` (30 g) by count, with **Pause print**. The
  tap is bound to that print; Resume and Cancel follow. No MCP tool pauses.
- ✅ A print needs 10 % or 10 g to spare, whichever is more, for the tied end and the filament path.

It is only as good as the count. A tangle, or a wrong count, needs a filament motion sensor.

Done when: a spool runs low during a real print and the alert comes before the filament stops.

## Phase 81 — Heaters confirmed off after a cancel ✅ (build)

On 24 December garagex4's bed still heated 2 minutes after a cancel. The switch-off got no answer in 30 s, was tried
once, and the alert gave no reason.

- ✅ `TURN_OFF_HEATERS` is repeated every 30 s until the targets read 0, through a lost connection and a warden restart.
- ✅ The critical alert has the reason and repeats every 10 minutes; an all-clear follows, in quiet hours too.
- ✅ A new print or a Klipper shutdown ends it; a start being tried only holds it.

Done when: a cancel on garagex4 ends with its targets at 0, and a failed first try is followed by an all-clear.

## Phase 82 — Cancelled prints that record what happened ✅ (build)

The X4 zeroes its counters when it cancels, so cancelled prints were recorded as 0 g after 0.0 h.

- ✅ The last reading before the reset is used; checked against the real garagex4 cancel recording.
- ✅ A print ended by a Klipper shutdown records its time and filament.
- ✅ A shutdown within 5 s of a cancel (a stop button) is that job's `failure_cause`.
- ✅ Failed jobs of the last 30 days with no filament are corrected from Moonraker's history, at the next connection.
  Their spool is charged unless it was weighed or retired since.

Done when: the December cancels show their real time and grams, and the next one does without help.

## Phase 83 — Filament off the right spool ✅ (build)

44 g of blue PETG was charged to the white spool that had run out.

- ✅ A spool change during a print splits it at the last pause, in Spoolman, the job's cost and the low-spool alert.
- ✅ A weigh-in during a print is not charged again when it ends.
- ✅ Prints started from Mainsail come off the loaded spool.
- ✅ `move_spool_use`, and a form on `/spools`, correct a print counted on the wrong spool.

Open: a print started outside the warden that ends while the warden is off is not counted.

Done when: a spool is changed during a real print and both counts match the scale.

## Phase 84 — The bare address opens the status page ✅ (build)

- ✅ `/` redirects to `/status`, which still asks for the token or sign-in; a `?token=` is kept.

Done when: opening the warden's address with no path shows the status page.

## Phase 85 — A printer clock that is off no longer hides a print ✅ (build)

After the update to 0.32.1 the December cancels still read 0 g: their history was matched by start time within two
minutes, and garagex4's clock had been 112 s behind and drifting.

- ✅ A past cancel is matched to the printer's history by file and by how long it ran, whatever the clock said.
- ✅ A print settled after a restart is matched with the clock's measured difference taken into account.
- ✅ A print stopped before it extruded anything is 0 g, not negative; the one record that said so is corrected.

Done when: the December cancels show their real time and grams.

## Phase 86 — Merging a release publishes it ✅ (build)

- ✅ The Release workflow runs on `main`: a version with no tag yet is tested, published and then tagged. No tag is
  pushed by hand.

Done when: a release goes out with no hand-pushed tag.

## Proposed, not scheduled

- **A Bambu Lab backend**: a printer-link seam so a Bambu printer runs under the same start rules, bed check and
  alerts. Waits on a Bambu owner to record prints and validate. See `docs/proposals/bambu-backend.md`.
