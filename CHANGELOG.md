# Changelog

## 0.32.2

Since 0.32.1: past prints are found in the printer's history even when its clock is off. **Upgrade notes:** none. Past cancels that 0.32 missed are corrected at the next connection to the printer.

- **A printer clock that is off no longer hides a print** (Phase 85): past cancels are matched to the printer's history
  by file and by how long they ran, and a print that ended while the warden was off is matched with the clock's
  difference taken into account.
- A print stopped before it extruded anything is recorded as 0 g, not as a tiny negative amount.

## 0.32.1

Since 0.32.0: the warden's bare address opens the status page. **Upgrade notes:** none.

- **The bare address opens the status page** (Phase 84): `http://<warden>:8710/` used to answer "not found".

## 0.32.0

Since 0.31.0: heaters are confirmed off after a cancel, cancelled prints record their real time and filament, and filament
comes off the right spool when it is changed during a print. **Upgrade notes:** no config changes are needed. Prints started from Mainsail now come off the loaded spool; if something else
already deducts them, set `track_spool_usage: false` on that printer. At the first connection, failed jobs of the last
30 days that recorded no filament are corrected from the printer's history and charged to their spool, unless it was
weighed or retired since.

- **Heaters confirmed off after a cancel** (Phase 81): the warden checks that the heater targets read 0 and keeps trying
  until they do. A failed try alerts with its reason, and an all-clear follows.
- **Cancelled prints that record what happened** (Phase 82): a printer that clears its counters on cancel (the X4) no
  longer leaves 0 g and no print time, prints ended by a shutdown record theirs, and a stop button is named as the cause.
- **Filament off the right spool** (Phase 83): changing spools during a print splits it between them at the last pause, a
  weigh-in during a print is not charged twice, and prints started from Mainsail are counted. `move_spool_use` (and
  **Move filament use** on the Spools tab) moves grams counted on the wrong spool.

## 0.31.0

Since 0.30.1: a new spool's weight is checked when it is loaded, and a print that has nearly emptied its spool sends an
alert with a Pause button. **Upgrade notes:** no config changes are needed. Small prints now need 10 g to spare on the spool to start. Low-spool
alerts are on at 30 g; `upkeep: {low_spool_g: 0}` turns them off.

- **Spool weights that are checked** (Phase 79): loading a new spool that was never weighed asks for a scale reading.
  A new spool can be weighed without knowing its empty weight, and a short one is caught. Retiring a spool that still
  had 50 g or more counted says so.
- **Low-spool alert** (Phase 80): when a print has the loaded spool nearly empty by count, the phone gets one alert
  with a Pause button. Filament tied to the spool never trips a runout switch.

## 0.30.1

Since 0.30.0: a printer powered off at idle is no longer reported as down. **Upgrade notes:** none.

- **A printer powered off at idle is not down** (Phase 78): while its `power_device` reads off, the Status page says so
  and there are no "still down" reminders, digest line or Restart button. A plug Moonraker cannot read is raised
  once, as its own problem, instead of the daily reminders.

## 0.30.0

Since 0.29.1: a failed Klipper restart is reported and can be retried, finish times include prep, and the config history
skips files that macros rewrite. **Upgrade notes:** no config changes are needed. Finish times get longer by each printer's usual prep, so a job near
the edge of a `finish_window` may now wait. `saved_variables.cfg` leaves the config history; `config_ignore: []` on a
printer keeps it.

- **A restart that did not work** (Phase 75): after a Restart firmware tap the warden says whether Klipper came back,
  or why not. The button now also works when a restart left the board shut down (Klipper's `error` state), which
  used to be refused.
- **Finish times include prep** (Phase 76): the time a printer usually spends heating, homing and probing is learnt
  from its last 20 prints and added to finish times and plans. Estimates show it separately, and `printer_stats`
  returns `prep_s`.
- **Config history without the noise** (Phase 77): files that macros rewrite during prints are left out, by default
  `saved_variables.cfg`; set `config_ignore` per printer.

## 0.29.1

Since 0.29.0: links on the warden's pages are readable in dark mode. **Upgrade notes:** none.

- **Links are readable in dark mode**: "timelapse" and "model page" on History, and the plain links on the Health,
  Sign-off and Add a print pages, used the browser's dark blue on a dark background.

## 0.29.0

Since 0.28.0: one-time links to upload a model file. **Upgrade notes:** no config changes are needed. Reconnect MCP clients that cache the tool list. Upload links use
`server.public_url`, so it must be an address the client can reach.

- **One-time upload links** (Phase 74): `request_upload` gives an MCP client with a shell a link and `curl` command
  for one model file, so a large STL or 3MF does not pass through the model and the client needs no API token. A
  link works once, for one file name, for 10 minutes, on the local network only.
- `send_model` checks a large STL without holding every vertex in memory.

## 0.28.0

Since 0.27.1: an MCP client can send a model file straight to the warden. **Upgrade notes:** no config changes are needed. Reconnect MCP clients that cache the tool list. With `server.oauth`,
the queue role can now send model files (`send_model`); it could already submit them by URL.

- **Send a model over MCP** (Phase 73): `send_model` takes a file inside the call, so Claude or another MCP client can
  hand over a part it designed without `curl`. OpenSCAD source and ASCII STL go as text, binary STL and 3MF as
  base64, optionally gzipped. Incomplete files are refused, and the reply gives an STL's size and triangle count.

## 0.27.1

Since 0.27.0: G2/G3 arcs in the gcode are followed. **Upgrade notes:** none.

- **Arcs in the gcode are followed**: with arc fitting on in a printer's profile, the slicer writes curves as G2/G3
  moves, which the preview, the first-layer footprint (the bed check) and the bed-fit check skipped. A curve was
  missing from the preview, the first-layer footprint could read the part as missing, and an arc that bulged past the
  bed edge passed the fit check. All three now follow the curve. The arc code is adapted from
  [agripnt](https://github.com/agripnt)'s 3d-model-optimizer, and the README credits him.

## 0.27.0

Since 0.26.3: Klipper config history, and a call for multi-material testers. **Upgrade notes:** no config changes are needed. The warden now reads each printer's `*.cfg` files through Moonraker
after Klipper restarts and hourly, and stores them in a new `config.db`, which backups include.

- **Klipper config history** (Phase 72): every version of each printer's `*.cfg` files, with a `config_changed`
  event and a line on the status page when one changes. A print that ends in an error names the files changed since
  the last good print. `config_history` and `config_diff` list the versions and show a diff.
- **Testers wanted for multi-material**: the README points owners of AFC, Happy Hare, toolchanger and multi-extruder
  printers to the `multi-material` branch and its testing guide.

## 0.26.3

Since 0.26.2: a Klipper disconnect reads as down, and one failed message no longer ends a watch. **Upgrade notes:** none.

- **A Klipper disconnect reads as down**: Klipper sends no status update when it leaves Moonraker, so the warden kept
  the last "ready" it heard. A disconnected printer showed Klipper ready on the Health and status pages, was never
  raised by the 12-hour down reminder, and passed the start gate's Klipper check. It now reads "disconnected" until
  Klipper is ready again. After Moonraker reconnects, the Klipper state reads unknown until the subscription answers.
  An idle disconnect that Moonraker's reconnect shows as already ready no longer sends a "not back after 60 s" alert.
- **One failure no longer ends a watch**: an unexpected error while handling one printer event, one phone tap, or one
  round of Home Assistant entities ended that loop for good. A printer went unwatched, or taps stopped landing, until
  the warden restarted, and nothing alerted. The error is now logged, and the loop goes on with the next message.
  Background tasks such as prompts and timelapses also log their failures now.

## 0.26.2

Since 0.26.1: a Moonraker outage that does not recover alerts a minute in. **Upgrade notes:** none.

- **A Moonraker outage that does not recover alerts**: the connection loop reported a lost connection only at the
  moment a live one dropped, so a printer that stayed unreachable never reached the one-minute critical alert; it
  fired only if the link came back and dropped again (wyolax1, 12/17–12/19: 34 hours late). Every failed reconnect
  now reports, so the alert goes out a minute into the outage. Outage lengths read "34 h", not "123294s".

## 0.26.1

Since 0.26.0: a Health page that fits its window. **Upgrade notes:** none.

- **The Health page wraps its text**: long values (shutdown hints, "none set up", the update command, upgrade notes,
  Setup lines) stayed on one line and ran out of their cards, so the page scrolled sideways at any width. They now
  wrap inside the card, and the Setup card spans the page.

## 0.26.0

Since 0.25.0: the upgrade notes of every skipped release, and a bed nobody has marked asked about once. **Upgrade notes:** no config changes are needed. The Health page and `warden_version` now fetch `CHANGELOG.md`
from raw.githubusercontent.com once per new release while the warden is behind (off with `server.update_check: false`).

- **What changed since your version** (Phase 70): a warden behind the newest release lists each release in between
  with its upgrade notes, on the Health page and from `warden_version`.
- **A bed nobody has marked is asked about** (Phase 71): an idle printer whose bed reads unknown is asked once
  whether it is clear, with the Bed cleared button.

## 0.25.0

Since 0.24.0: a printer left down is raised daily, a restart offered when the room warms, and one Setup checklist. **Upgrade notes:** no config changes are needed. `room_sensor` is a new optional printer key (a Home Assistant
temperature sensor); the Health page's new Setup card lists what else is worth adding. The weekly digest gains a
"Klipper down" line.

- **A printer that stays down is not forgotten** (Phase 67): Klipper down 12 hours is raised again daily (never in
  quiet hours) with the cause and, for an idle shutdown, the Restart firmware button; the Status page says how long
  a printer has been down and the digest lists it.
- **Restart when the room is warm** (Phase 68): with a `room_sensor`, a cold-room shutdown quotes the room's
  temperature, and once the room is 3 °C above `min_temp` one prompt offers the restart.
- **One Setup checklist** (Phase 69): the Health page, `upkeep_status` and `print-warden check` list what is not
  configured (power, energy price, prices, maintenance, weigh-ins, room sensors), each with the line to add.

## 0.24.0

Since 0.23.0: a nudge for a forgotten bed, stats that tell the truth, and the deployed version from chat. **Upgrade notes:** no config changes are needed. Failure stats now leave out sign-off cubes and read unlabelled
failures by cause, so `printer_stats` and the digest's reasons will shift (garagex4's draft rate drops sharply). The
Health page's "newer release" line now works: it had read GitHub Releases, which this repository does not publish.

- **A waiting job does not sit behind a forgotten bed** (Phase 64): a bed occupied 12 hours with no print and a job
  queued gets the Bed cleared prompt again, at most daily and never in quiet hours; a job queued a week is asked about
  once with Skip; the Status page shows how long the bed has been occupied and how many jobs wait.
- **Stats that tell the truth** (Phase 65): sign-off cubes join fault tests outside failure rates, reasons and Klipper
  error counts; an unlabelled failure counts by its cause (`cancelled`, `klippy_shutdown`, `print_error`) rather than
  the note that recorded it; the "failed before" warning is one line, newest first, by cause.
- **Know which version is deployed** (Phase 66): `warden_version()` from chat; the release check reads tags, so the
  Health page's update line finally appears; a warden more than one minor release behind sends one info alert a week.

## 0.23.0

Since 0.22.0: one alert per failure, upkeep that says when it is not set up, and a second ask for unlabelled
prints. **Upgrade notes:** no config changes are needed. `print-warden check` now warns about a printer with no `maintenance`
block (and prints one to paste) and about `upkeep.weigh_every_days` being unset while Spoolman is configured; both
are warnings, not failures.

- **One alert per failure** (Phase 61): Obico's PrintCancelled and PrintPaused notices wait 5 s and are logged, not
  sent, when the warden has already alerted on the same print; Obico's failure detection still always alerts. Jobs
  settled from Moonraker history after a warden restart are one alert per printer ("While the warden was away: …")
  instead of one each.
- **Upkeep that is switched on** (Phase 62): `print-warden check`, the Health page and the weekly digest say when a
  printer has no maintenance items or weigh-ins are off, and check prints a starter `maintenance:` block (nozzle 300 h,
  lubrication 200 h, belts 90 d) to paste. Nothing is written to printers.yaml.
- **Unlabelled prints get a second ask** (Phase 63): a print still unlabelled 12 hours after it ended gets one
  follow-up with the Good / Failed buttons, outside quiet hours, and the weekly digest counts the prints not labelled
  yet.

## 0.22.0

Since 0.21.0: quieter Klipper restarts, cold-room shutdowns with a Restart firmware button, and print costs that
fill in. **Upgrade notes:** no config changes are needed. To get print costs, give each spool a price (Spools tab, **Set a
spool's price**); to get kWh without a plug sensor, set `print_w` (and optionally `idle_w`) on the printer.

- **A Klipper restart is not an alert** (Phase 58): Klipper disconnecting from Moonraker on an idle printer is logged
  at info and alerts (critical) only if Klipper is not ready again within 60 s. During a print it alerts at once, as
  before. An e-stop followed by FIRMWARE_RESTART now sends one alert, the shutdown, instead of three.
- **Cold rooms and a Restart firmware button** (Phase 59): a thermistor reading just under a heater's `min_temp` on
  an idle printer (within 10 °C) is classified `cold_room`, a warning with the fix (lower `min_temp` or warm the
  room), not a critical wiring fault. A shutdown with nothing printing carries a **Restart firmware** button, which
  sends FIRMWARE_RESTART only while Klipper is still shut down and no job is printing; the notification is withdrawn
  once Klipper is ready. No MCP tool can restart the firmware.
- **Costs that fill in** (Phase 60): spools with no price are named on the Health page and in the weekly digest and
  marked **no price** on the Spools tab, which gains a **Set a spool's price** form (`price_spool` from chat). A
  printer's `print_w` / `idle_w` give an estimated kWh and energy cost per print when there is no `power_entity`,
  labelled as an estimate in History (`energy_estimated` on the job); a real sensor always wins.

## 0.21.0

Since 0.20.0: sign-off from the browser, a check on every timelapse, and a one-step update for a copied deploy
folder. **Upgrade notes:** no config changes are needed. `update.sh` ships with this release, so a folder that is a
copy of the release files is brought to 0.21.0 the old way once (copy in the files, `docker compose up -d --build`);
from then on `./update.sh v<version>` does it. The new **Sign-off** tab needs `PRINT_WARDEN_OPERATOR_PASSWORD` to
act; without it the page only reads.

- **Sign-off from the browser** (Phase 55): a **Sign-off** tab (`/signoff`) shows the live-validation rows per
  printer, the open ones with what they ask and their last result. Signed in as the operator you can run a row's
  checks (with its setup first, if it has one; your initials sign it when they pass), sign a manual row or one whose
  checks passed, mark a row n/a with a reason, and stage a test cube with or without its Start offer, without a
  shell on the warden host. `/signoff/report` downloads the rows left and the sign-off table as Markdown. The token
  reads the page but presses nothing.
- **A broken timelapse is noticed** (Phase 56): after a print the frames are checked against the slicer's layer
  count. Fewer than half (garagex4's 3 frames for 21 layers), every frame the same picture (a frozen camera), or
  snapshots that failed during the print are named in the completion alert, noted on the job, logged as a
  `timelapse_problem` warning, and shown on the Health page with the last timelapse's frame count. A print with
  layers and a camera but no frames at all is reported too.
- **Update a copied deploy folder in one step** (Phase 57): `./update.sh v<version>`, next to `compose.yml`,
  downloads the release, replaces the source, keeps `printers.yaml`, `.env`, `data/`, `compose.override.yml` and any
  `compose.yml` or `slicer/house-rules.json` you edited (the release's copy goes beside it as `.new`), then rebuilds.
  It refuses a git clone. The Health page's update hint names it.

## 0.20.0

Since 0.19.0: sign-off fixes from the garagex4 session. **Upgrade notes:** no config changes are needed.
Rows that a setup run unsigned before this release stay unsigned; sign them again (garagex4's row 4 needs a fresh
tap-started print).

- `validate <row> --setup` run to stage a print for another row no longer unsigns a row already signed, marked n/a
  or tied to an issue: a run without `--by` over a settled row is shown but not recorded.
- `validate stage --printer P [--offer]` slices and stages a test cube, and with `--offer` sends its Start offer,
  without recording anything against any row.
- The Health page's update hint for a source build names both ways a deploy folder is kept: a git clone
  (`git checkout <tag>`) or a copy of the release files.

## 0.19.0

Since 0.18.0: timelapses that work on garagex4, and short ones long enough to watch. **Upgrade notes:** no config
changes are needed. Timelapses already rendered keep their frames; the next print shows the difference.

- Timelapses on garagex4 had 3 frames. Its G-code never sets `print_stats.info`, so layers are counted from Z, and
  the X4's start macro reports Z ~400 while probing; counting new Z maxima stopped there for the rest of the print.
  It also hops ~0.64 mm at each layer change. A layer is now a Z held for 1.5 s (a hop or a travel is not), a drop
  of more than 2 mm restarts the count (the start macro ending), and the first-layer prompt waits for the real
  layer 2 (below 1.5 mm) instead of firing during the start macro. Checked against garagex4's three recordings.
- Timelapses of short prints were over almost at once (one frame per layer at a fixed 30 fps: a 21-layer print made
  0.7 s). The frames now play at whatever rate gives about 10 s of video (2–30 frames a second), the video is encoded
  at 30 fps, and the last frame is held for 2 s.

## 0.18.0

Since 0.17.0: printer clocks and new releases on the Health page, cooling after a failure per printer, and moving a
queued job to another printer.
**Upgrade notes:** no config changes are needed. The Health page asks GitHub once a day for the newest release;
`server.update_check: false` turns that off. `cool_after_error_s` / `cool_after_cancel_s` default to the old 120 s.

- **Move to <printer>** on a queued job on `/status` (signed in): sliced again for the other printer with the same
  material, quality, copies, orientation and overrides, queued there, and the old job skipped (Undo under Recent).
  Offered only where the material is configured and loaded.
- Per-printer cooling grace: `cool_after_error_s` and `cool_after_cancel_s` (120 s each, as before) set how long the
  warden waits before switching off heaters still on after a failed or cancelled print. The Health page says who
  cooled the printer last time, the printer's own macro or the warden.
- The Health page warns when a printer host's clock is more than 30 s off the warden's (read from Moonraker's HTTP
  `Date` header), and says when a newer release is out, with the update command for a pulled image or a source
  build. `server.update_check: false` turns off the once-a-day request to GitHub's releases API. Images built by
  the release workflow carry `PRINT_WARDEN_BUILD=image`; a local build is `source`.

## 0.17.0

Since 0.16.0: what garagex4's real recordings showed (Phase 37). **Upgrade notes:** no config changes are needed.
On a host that builds the image from source, update with `docker compose up -d --build` after syncing the release.

From garagex4's real recordings (Phase 37):
- A cancel on a printer whose CANCEL_PRINT resets the file (`printing` → `standby`, filename cleared, never
  `cancelled`) now settles the job as cancelled, cools the heaters and asks for the outcome. Before, the job stayed
  "printing" until a restart.
- An emergency stop from Mainsail or Fluidd ("Shutdown due to webhooks request") is classified `emergency_stop`, and a
  Klipper shutdown settles the running job at once (failed, with the cause) instead of when Klipper restarts.
- A phone tap the warden cannot apply (a Skip on an offer already skipped, say) now says why in an alert.
- The three garagex4 recordings are replayed in CI, the cancel and the shutdown under the real warden. On garagex4 the
  vendor CANCEL_PRINT (run by a cancel, and by the touchscreen after an error) resets the file and switches the
  heaters off; the clean-up after an error is not counted as a second event.

## 0.16.0

Since 0.15.1: the Health and History pages, queue controls on `/status`, chat answers in Recent, ntfy as a second
push channel, and the pages from away.
**Upgrade notes:** no config changes are needed; everything new is optional.
- Queue controls and History's label and Reprint buttons need the browser sign-in (`PRINT_WARDEN_OPERATOR_PASSWORD`).
- ntfy needs an `ntfy:` section; the pages from away need `server.oauth.pages: true` and a browser `client_id`
  (`docs/operations.md`).

- The pages from away: with `server.oauth.pages: true` (and a browser `client_id`), the public hostname serves the
  pages to operator-group accounts that sign in with the identity provider (authorization code + PKCE, 8-hour
  session), then the operator password. `/ntfy/tap` works there too. `/status?location=` shows one place.
- ntfy as a second push channel (`ntfy:` with `url`, `topic`, `token_env`, `only`): every prompt goes to the topic
  with up to three buttons, each a signed one-time link that runs the same handler as a phone tap.
- Answers given in chat (`mark_bed_clear`, `label_print`, `skip_job`, `start_print`) are listed under Recent in the
  inbox as "chat" with the quoted words, with Undo where a tap's answer would have one.
- A **History** page (`/history`, the History tab): the last 30 days of prints, filtered by printer and outcome, with
  a summary, failure causes, previews and timelapses. Signed in, label an unlabelled print (with Undo) or Reprint
  one; a reprint is queued and starts only on a tap.
- Queue controls on `/status` for a signed-in operator: Top, ↑, ↓, Offer now and Skip on each queued job. Skip is
  kept under Recent in the inbox with Undo; none of them starts a print.
- A **Health** page (`/health`, the Health tab): per printer, the connection and its freshness, Klipper's state, the
  last shutdown with cause and hint, printer-health findings, maintenance due, the last print and the week's
  outcomes; then Home Assistant, Spoolman, Obico, sign-in, free storage and the version. `/healthz` is unchanged.

## 0.15.1

Since 0.15.0: tabs between the pages. **Upgrade notes:** no config changes are needed.

- Tabs on every page: Status, Inbox (with its count), Add a print, Spools, Health (JSON), and Spoolman's own UI
  when `spoolman.url` is set. A page opened with `?token=` keeps it on the tabs that take the token.

## 0.15.0

Since 0.14.0: the sign-off finish line (`validate sign … --na`, `validate ready`).
**Upgrade notes:** no config changes are needed. To leave a printer out of 1.0:
`print-warden validate sign all --printer <name> --na "<why>"`, then `print-warden validate ready`.

- `validate sign <row> --printer P --na "<why>"` records a row that does not apply to a printer, and
  `validate sign all --printer P --na "<why>"` marks every row not already settled on a printer left out. n/a counts
  as settled in the listing, the report and `validate session`.
- `validate ready` prints the 1.0 checklist: per printer, each open row with the command that settles it, which
  rows CI already covers and which one run covers for every printer. It exits 0 only when every row is settled.
  A session ends with the same count on the phone and in its sign-off file.

## 0.14.0

Since 0.13.0: undo for a mistaken tap, and the status page says what each printer is doing.
**Upgrade notes:** no config changes are needed. Recent and Undo appear in the inbox, which needs
`PRINT_WARDEN_OPERATOR_PASSWORD` (0.13.0).

- The inbox lists the last day's answers under **Recent** (button, prompt, phone or inbox, when), with **Undo** for
  a mistaken Skip, outcome label or Bed cleared while nothing has moved on since. Undoing Bed cleared withdraws the
  offer it led to. Start, Cancel and Resume are listed but cannot be undone. A skipped job can now go back to
  `staged` (only through Undo).
- `/status` says what each printer is doing (heating with temperatures, start sequence, printing layer N of M,
  cooling) and why a Bed cleared button is missing. `print_status` has the same words as `activity`. A refused
  Bed cleared now reads "still printing (heating: bed 62/80 °C); clear the bed after the print ends".

## 0.13.0

Since 0.12.0: the web inbox and browser sign-in.
**Upgrade notes:** nothing changes until you set `PRINT_WARDEN_OPERATOR_PASSWORD` in the `.env` next to
`compose.yml` (on the Docker host) and restart. Then sign in once at `/inbox`. With it set, a browser without the
token or a sign-in is sent to `/signin` rather than shown a 401, and a notification's body opens the inbox.

- `/inbox`: every prompt still waiting for you, with the phone's buttons, in a browser. A notification swiped away
  by accident stays answerable there; answering on either side removes it from both. An expired Start offer, or a
  job left waiting with no offer, gets **Offer again**. Tapping a notification's body opens the inbox.
- Sign in from a browser: with `PRINT_WARDEN_OPERATOR_PASSWORD` set, `/status`, `/stage`, `/spools` and `/inbox`
  ask for that password once per browser (30-day cookie) instead of needing the token in the URL. The inbox's
  buttons need the sign-in; the API token, which MCP clients hold, never presses them.
- New notification verb `REOFFER` (Offer again).
- A first-layer or pause prompt is withdrawn from the phone once its print has ended, instead of lingering with a
  Cancel button that would be refused.

## 0.12.0

Since 0.11.0: power-price planning, guided printer setup, and a Bed cleared button on `/status`.
**Upgrade notes:** no config changes are needed. `energy.plan_by_price` is off by default, so the plan is unchanged
until you turn it on.

- `print-warden add-printer NAME --moonraker URL [--write [PATH]]` sets up a new Klipper printer. From Moonraker it
  writes the machine preset and builds the printer's entry: cameras from Moonraker's webcams, the power device and
  the `slicer:` block. It inserts the entry into printers.yaml with comments kept, checks the printer, and names the
  sign-off rows for it. It only reads from the printer.

- The week's plan can wait for cheaper power: with `energy.plan_by_price: true`, a job moves to the cheapest slot
  within `energy.plan_max_delay_hours` (12) when the forecast covers the print and saves at least 10 %. The forecast
  is read from a Home Assistant price sensor's attributes, such as Nord Pool's `raw_today`/`raw_tomorrow` or
  `{start, end, value}` lists. Windows still apply, and `policy.plan_offers` holds the offer for that slot.
- `/status` has a **Bed cleared** button on each printer whose bed is occupied and that is not printing. It does
  what the phone's tap does: marks the bed clear and offers the next job. It posts with the page's CSRF token and
  needs the API token like the page; remote access over OAuth still reaches only `/mcp`.

## 0.11.0

Remote access over OAuth, the guided sign-off session, record and replay, and the week's plan since 0.10.0.
**Upgrade notes:** no config changes are needed.
- Remote access is off until `server.oauth` is configured, and local requests are unchanged.
- `policy.plan_offers` is off by default, so offers behave as before until you turn it on. `plan_week` and the
  `/status` Plan card only inform.
- The new `ask_operator` / `operator_answer` tools only record a tap.

- Remote access over OAuth (`server.oauth`): a request for the public hostname reaches only `/mcp`, needs a bearer
  token from your identity provider, and gets a role from the token's groups. Operators have every tool; the queue
  role can look and queue but not start. Local requests are unchanged. See `docs/operations.md`, "Remote access".
- The week's plan: `plan_week` and a Plan card on `/status` say when each queued job would start and finish, after
  the current print and a bed-clearing gap. Each job gets the first slot whose finish falls in the printer's
  `finish_window` and whose start is outside quiet hours. `policy.plan_offers: true` (off by default) holds each
  offer until its slot. Runbook row 46 checks it.
- `print-warden record --printer P` keeps one print as the printer reported it: status updates, Klipper signals,
  the gcode store and the history entry, with file names replaced. `print-warden demo --replay demo-a=FILE` plays
  a recording back, and CI replays every recording in `tests/data/recordings/`.
- `print-warden validate session --printer P --by EM` runs the whole runbook from the phone:
  - each row's setup runs on a Go tap, and each checkable row is checked until it passes;
  - a failing row offers Retry, Fail with a typed note, or Skip;
  - a row judged by eye is a Pass / Fail / Skip tap.
  It resumes where it stopped and writes `<storage>/signoff-<printer>-<date>.md`. Two new MCP tools,
  `ask_operator` and `operator_answer`, carry the questions; a tap on them only records the answer.

## 0.10.0

Rehearsal mode, the 1.0 contract and a weekly digest since 0.9.0. **Upgrade notes:** no config changes are needed.
- `print-warden check` and the start-up log now name config keys the warden ignores. A typo that silently did
  nothing before now shows up as a warning.
- A printer whose last print stopped with a Klipper error is idle again once Klipper is ready, so queued jobs are
  offered there as they would be after any other print.
- `digest:` is optional; without it, no weekly digest is sent.
- `docs/stability.md` says what is promised from 1.0.

- `print-warden demo` runs the warden against two simulated printers, a simulated Home Assistant with a phone page
  (`/sim/phone` on `--sim-port`), simulated cameras and a simulated slicer (`slicer.orca: sim`, no OrcaSlicer
  needed). Prints run `--speed` times faster than real time. `validate` works against it unchanged, and CI runs 15
  runbook rows end to end against it.
- Fix: after a print stops with a Klipper error, the printer is idle again once Klipper is ready. Before, nothing
  was offered or started on it until another print had run there; this included the Reprint offer.
- A Klipper shutdown from `M112` is classified as `emergency_stop`.
- `docs/stability.md` names every public surface, what is promised about each, and the deprecation policy that
  holds from 1.0. A test keeps its tables in step with the code.
- `print-warden check` warns on config keys the warden does not read ("did you mean …"); the server logs them at
  start.
- Weekly digest (`digest: {day, at}`): one phone summary a week. It covers prints done and failed with the
  commonest reasons, hours, grams, kWh and cost, plus what is due (maintenance, drying, weigh-ins, reorders,
  materials running out). It is held while away. The same numbers appear on `/status` and from the new
  `weekly_digest` tool.
- `print-warden backup` / `print-warden restore` keep the warden's state in one archive: the databases, profiles,
  bed references and validation sign-offs.

## 0.9.0

The live sign-off sprint's tooling since 0.8.0. **Upgrade notes:** no config changes are needed. `print-warden validate`
needs the warden running and reaches it on this config's port with `PRINT_WARDEN_TOKEN`; it keeps its results in
`<storage>/validation.json`. The new `fault_test` MCP tool stages a deliberately failing print, but only queues it:
a tap still starts it.

- `print-warden validate` runs the live-validation runbook against the running warden, over `/mcp` as any client
  does, so it starts nothing.
  - `validate` lists the rows with their sign-off per printer.
  - `validate <row> --printer P --setup --by <initials>` sets up what a row needs after a y/N: a test cube, its
    Start offer, a split, a batch, a `PAUSE` to a running warden print, the fault test, or the printer-health
    snapshot. It then checks the outcome against the warden's state and signs the row when the checks pass.
  - `validate sign` records a row judged by eye, or an issue link for one that failed.
  - `validate report` prints the sign-off table.
  - Results live in `<storage>/validation.json`.
- `fault_test(printer, requested_by)` queues a 20 mm cube that stops itself at layer 2: a move Klipper refuses
  ("Move out of range") before anything moves. It exercises error diagnosis, the Reprint prompt and the cool-down
  live, starts only on a tap, and stays out of failure stats, "failed before", repeat-cause warnings and `/healthz`'s
  `outcomes_7d`.
- The `mcp` dependency floor is now 1.30 (`validate` uses its `streamable_http_client`).

## 0.8.0

Failure diagnosis, away mode, printer health, spool inventory and filament logistics since 0.7.0. **Upgrade notes:**
no config changes are required; the new job columns are added on start-up and every new setting is optional
(`presence`, `upkeep.weigh_every_days`, `upkeep.todo_entity`, `upkeep.dry_boxes`, a printer's `spool_scale_entity`).
`/healthz` gains a `health` field, and printer health takes its known-good snapshot at the first hourly check. The
prompt after a print stops with a known error now offers **Reprint**.

- Filament logistics: `upkeep.todo_entity` puts each material to reorder on a Home Assistant to-do list and takes it
  off when stock recovers; `upkeep.dry_boxes` alerts on humidity over a box's limit; a run-out forecast per material
  (30 days of use) in `upkeep_status` and on `/status`; a printer's `spool_scale_entity` weighs its spool while idle.
- Spool inventory, with Spoolman as the record: `register_spool` (vendor and filament matched or created; the spool's
  code `S<id>` for a label), `weigh_spool` (remaining from a scale reading and the empty-spool weight; counted against
  weighed use, with a flag over 5 % drift), `swap_spool` (outgoing weighed, new one active, checked against the queue
  and drying), `retire_spool`. The `/spools` page does all four. `upkeep.weigh_every_days` sends a weigh-in prompt
  that takes the grams as a typed reply.
- Printer health, read-only: `printer_health(printer, accept)` and an hourly check compare each printer with a
  known-good snapshot: changed Klipper settings (includes resolved), a pending `SAVE_CONFIG`, MCU firmware from a
  different Klipper release, waiting updates, and saved meshes whose range grew. One warning alert per new set of
  findings; `/healthz` adds `health` (the finding kinds).
- Away mode (`presence.entity`, optional): while nobody is home, no unattended start (also while presence is
  unknown), quiet hours stop muting alerts, and `away_offer_max_hours` holds longer jobs. Coming home sends a "while
  you were out" summary and offers what waited. Presence is kept in memory only. `/status` shows "away".
- A print that stops with a Klipper error is diagnosed: the cause (not homed, move out of range, cold extrusion,
  extrusion limits, unknown command, probe, file, or a shutdown cause) and what Klipper said, with the last command,
  are kept on the job (`failure_cause`, `failure_detail`). The phone prompt leads with them and offers **Reprint**;
  a failure labelled by hand is followed by the same offer. `reprint(job_id, requested_by)` queues the job's own gcode
  again (starts on its own tap). A cause seen twice on one printer in 14 days warns on `submit_job`;
  `printer_stats` reports `klipper_errors` per printer. New job columns are added on start-up.

## 0.7.0

Safety and notification fixes since 0.6.0. **Upgrade notes:** a print left paused 30 minutes with no Resume is now
cancelled with the heaters off (`policy.paused_cancel_minutes: 0` keeps the old behaviour), and the default port is
8710 again (a config that sets `server.port` is unaffected; one relying on the 0.3–0.6 default of 8720 moves).

- **A failed print no longer leaves the printer hot.** Every cancel the warden sends is followed by
  `TURN_OFF_HEATERS` (Klipper's own `CANCEL_PRINT` keeps them on unless the printer's macro switches them off). A print
  paused for `policy.paused_cancel_minutes` (default 30; `0` turns it off) with no Resume is cancelled, heaters off;
  the pause alert and the Obico prompt say when. Two minutes after a print is cancelled or stops with an error, an idle
  printer still heating gets `TURN_OFF_HEATERS`. Each comes with a warning alert. **Upgrade note:** paused prints now
  cancel themselves after 30 minutes unless the config sets `policy.paused_cancel_minutes: 0`.
- A Klipper shutdown while the printer's `power_device` reads off is no longer a critical alert: the X1's board
  runs on USB backfeed with mains off and its link stalls hours later, which the start path already recovers
  (power on, FIRMWARE_RESTART). The event is logged at info, `/healthz` marks that `last_shutdown` `expected`,
  and the status page stops showing the printer as faulted. A failed power read still alerts.
- **Default port is 8710 again.** The 0.3 move to 8720 avoided homelab-helper's status endpoint, which
  runs on its own host, not the warden's; every deployment kept `server.port: 8710` and a hand-edited
  compose file to match. `compose.yml`, the image's `EXPOSE`, the docs and the example config follow.
  A config that sets `server.port` is unaffected.
- The Start / Skip approval notification is sent sticky and persistent (Android companion), so tapping its body or
  swiping no longer loses the request; the warden still withdraws it on start, skip or expiry.
- Every other button prompt (first layers, Obico pause, bed cleared, outcome, calibration, upkeep) is sticky too: a
  tap on its body no longer dismisses it, and opens the attached picture (`clickAction`) instead of the companion
  app's start page. They can still be swiped away.

## 0.6.0

Phases 19–22. No config changes are required: new job columns are added on start-up, and every new setting
(`purge_zone`, `power_entity`, `energy`, `policy.cheap_power.min_kwh`) is optional. Two things may show on upgrade:

- `print-warden check` notes that there is no profile snapshot yet; `print-warden profiles diff` takes one.
- A slice whose start gcode purges outside the printable area is now reported as a start-gcode purge (with a suggested
  `purge_zone`), no longer as the part extruding off the bed.

- `purge_zone` per printer: the start gcode's purge may extrude there, outside the printable area; the part is still
  held to the printable area. The extents check now tells the start gcode's purge apart from the part (Orca's `;TYPE:`
  marks) and, without a zone, suggests one.
- `print-warden profiles diff [--accept]`: snapshot the presets printers.yaml uses and list what changed after an
  OrcaSlicer upgrade; `print-warden check` warns while they differ.
- Batches: `submit_batch(where, items)` queues several prints (a 3MF's plates with `plates: "all"`) across printers,
  longest first to whichever would finish soonest, each an ordinary tap-started job; the result checks Spoolman stock
  for the batch. `batch_status`, saved batches (`save_batch`, `queue_saved_batch`, `list_saved_batches`,
  `delete_saved_batch`), and open batches on `/status`. New job column `batch_id`.
- `/stage`: add a print from a browser (file or link, where, material, quality, copies, plate): slice, see the
  preview, then Add to queue (offered on the phone as usual) or Discard. It never starts, cancels or waives; forms
  carry a CSRF token and must come from the page's own origin.
- Energy per print: a printer's `power_entity` (an HA kWh counter or W sensor) gives each job `energy_kwh`,
  `heatup_kwh` (before the first layer) and `energy_cost` (`energy.price_per_kwh` or a price entity);
  `printer_stats` reports kWh and energy cost per month and mean draw and heat-up per printer; `check` validates the
  entity's unit. `policy.cheap_power.min_kwh` holds by expected energy (measured draw) instead of hours.
- `print-warden check` validates `THINGIVERSE_TOKEN` when set; `--sites` also checks that Printables still answers the
  warden's query.

## 0.5.0

Phases 13–18. No config changes are required: new job columns are added on start-up, and every new setting is
optional. Some slices are re-run once rather than served from `slice-cache/`, because the settings passed to Orca
now carry the printer's compatibility.

- 3MF projects are sliced whole (modifiers, negative parts, per-object settings) with the printer's settings over
  them. Every gcode setting of the project is replaced and embedded gcode dropped first; a replaced setting that still
  reaches the output where the printer profile defines it blocks the job. `copies` / `orient` keep geometry-only.
- Part-on-bed check: `calibrate_bed_camera` (four bed corners in the bed camera) lets the post-print check compare
  where the first layer was drawn with what changed; a missing part or a cluttered bed re-sends the outcome prompt
  with a hint (also `outcome_hint` on the job, and `footprint_check(job_id)`). Advisory only.
- Calibration towers: `calibrate(printer, temp|flow|pa)` for the loaded spool; the best section, chosen on the phone
  or with `record_calibration`, is saved to the spool in Spoolman and applied to its later jobs (flow ratio and
  pressure advance as filament overrides, temperature in place of Spoolman's). Towers restore flow and pressure
  advance at the end. The extruder's `pressure_advance` is now read from Moonraker.
- `/status`: a read-only page (same token as `/mcp`) with every printer's state, progress, bed, queue, latest
  snapshot and maintenance due, plus filament to reorder or dry; refreshes every 30 s.
- Model pages: `submit_job` (and `submit_split`) take a Thingiverse (`THINGIVERSE_TOKEN`), Printables or any web
  page linking model files, with `file` to pick one; `model_page(url)` lists them. Source page, author and license
  are kept on the job and shown in `print_history`.
- Printer profiles for any OrcaSlicer printer: presets resolve by name across every bundled vendor (and Orca's
  filament library), not only `slicer.vendor_dir`, with parents found in their own vendor first. New
  `print-warden profiles` command: `vendors`, `printers <vendor>`, `block <printer>` (the printers.yaml slicer block),
  `import <files>` (Orca / Bambu Studio presets and bundles; `post_process` dropped) and `klipper <name> <moonraker>`
  (a printer profile from Klipper's config). New optional `slicer.user_dir` (default `<storage>/profiles`) and
  `slicer.profiles_root`.
- `print-warden check` honours `home_assistant.verify_tls: false`, as the warden already did; it used to fail an
  HA reached by IP with a certificate for its name.

## 0.4.0

Phases 8–12. **Upgrade note:** the default port is now 8720; a config that sets `server.port` is unaffected.
Everything else new is optional.

- **Default port is now 8720** (was 8710, which homelab-helper's status endpoint also uses). A config with
  `server.port: 8710` (as the example had) is unaffected; one relying on the default must set it or move its HA
  webhook, Obico webhook and MCP URLs to 8720. `compose.yml` and the image's `EXPOSE` follow.
- `print-warden check [config]`: resolves the Orca profiles and asks Moonraker, cameras, Home Assistant, Spoolman and
  the broker whether they answer, read-only; exit 1 on any failure.
- `docs/live-validation.md`: the runbook and sign-off table for the real printers.
- Print outcomes: the end photo with Good / Failed (and a reason) after every print, or `label_print` from chat;
  labels win in `printer_stats`, appear in `print_history` / `model_history`, and `submit_job` warns when the same
  model failed before with the same settings. New job columns are added on start-up.
- Upkeep: hourly reorder (Spoolman stock minus the queue under `upkeep.reorder_below_g`), drying
  (`upkeep.dry_after_days`, **Dried** button) and per-printer `maintenance` items (hours or days, **Done** button,
  `maint_<item>` entities); at most one phone alert per finding a day, never in quiet hours. MCP: `upkeep_status`,
  `record_maintenance_done`, `record_spool_dried`.
- `submit_split`: copies spread over printers with the material loaded, timed per printer, each share an ordinary
  job. `policy.cheap_power` holds offers of long prints while a price entity reads above `max_price`.
- `/healthz` (still api 1, fields added): `last_shutdown` (classified cause, until Klipper is ready again),
  `outcomes_7d` and `maintenance_due`, for homelab-helper's findings.

## 0.3.0

The three items the roadmap left open. Every new setting is optional; a 0.2.0 config runs unchanged.

- MQTT discovery: with `home_assistant.mqtt` the printer entities are published through the broker with
  unique_ids and a device per printer (retained; `print_warden/status` for availability). New dependency: aiomqtt.
- 3MF projects: `.3mf` uploads and URLs are accepted; `submit_job(plate=N)` slices one plate as geometry only (the
  project's settings and gcode are ignored), dropping modifier volumes and refusing negative parts.
- Presence-based quiet hours: `alerts.quiet_entity` and `alerts.quiet_states` mute info/warning alerts and the
  first-layer prompt while a Home Assistant entity is in one of those states; an unreadable entity never mutes.

## 0.2.0

Everything since the first cut, phase by phase (see `docs/roadmap.md`):

- **Hardening:** `/files` serves only snapshots, timelapses and job artifacts; `PRINT_WARDEN_TOKEN` guards `/mcp`
  and `/upload`; webhooks fail closed; daily retention; job state machine; tests and CI.
- **Spool, approvals, recovery:** Spoolman deduction and remaining-weight blocker; approval TTL; serialised starts;
  restart reconciliation from Moonraker history; timelapse mp4.
- **Bed:** bed state with a "Bed cleared" button; deterministic bed check against an empty-bed reference;
  `auto_start` gated on a clean labelled record; bed-check pose parked into the end gcode.
- **Queue:** per-printer queue, routing by soonest-free printer, `finish_window`, slice checks with waivable
  blockers, copies and orient.
- **Slicing:** slice cache, per-model history, per-spool temperatures, ASA/TPU/PLA-CF; High Temp Plate house rule
  (Orca's default gave PLA a 35°C bed); temperature check judges the printing temperature, not the preheat.
- **Monitoring:** fan stall, runout, board/host temperature, classified Klipper shutdowns; first-layer and Obico
  pause prompts with job-bound Cancel / Resume taps; quiet hours.
- **Insight:** per-job print time, grams and cost; `printer_stats`, `print_history`; per-printer ETA correction;
  Home Assistant sensors.
- **Packaging:** previews drawn from the gcode (headless Orca renders none); slice checks now read values written
  without a leading zero (`E.62349`), which Orca uses for most moves; `/healthz` status contract (api 1) with the
  version; tagged images on GHCR.
