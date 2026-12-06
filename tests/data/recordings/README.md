Recordings `print-warden record` made, which the simulator replays in `tests/test_record.py`.

- `sim-fault.jsonl` and `sim-shutdown.jsonl` were recorded from `print-warden demo`, so they hold the simulator's own
  behaviour and prove only the record → replay path. They are not evidence of what Klipper does.
- Recordings from the real printers go next to them as `<printer>-<what>.jsonl` (for example `garagex4-fault.jsonl`),
  made with `print-warden record --printer garagex4 --out tests/data/recordings/garagex4-fault.jsonl` during the
  runbook's rows 39 (fault test), 13 (cancel) and 25 (M112). `test_record.py` replays every file here.

From garagex4 (an Artillery Sidewinder X4 Plus, Klipper), recorded 2026-12-05 during the live sign-off:
- `garagex4-fault.jsonl` (row 39): the fault test's `G1 X9999` ends the print in `error` with "Move out of range".
  The recording stops there. On the live run, about 40 s later something (most likely the X4's built-in touchscreen)
  ran the vendor CANCEL_PRINT, which resets the file and switches the heaters off: `error` → `standby`, filename
  cleared, heaters 0/0, inside the warden's 2-minute cooling grace. The warden logs no second event for that.
- `garagex4-cancel.jsonl` (row 13): a cancel goes `printing` → `standby` with the filename cleared and never reports
  `cancelled`: the vendor CANCEL_PRINT macro is `PRINT_END / SET_IDLE_TIMEOUT / SDCARD_RESET_FILE / G92 E0 / G1 E-10
  / G4 P2000 / G28 X / TURN_OFF_HEATERS / M107 / M84`, and `SDCARD_RESET_FILE` is what clears the state. The recorder saw no end, so it has no history record.
  The warden treats that drop to standby as a cancel.
- `garagex4-shutdown.jsonl` (row 25): Mainsail's emergency stop shuts Klipper down with "Shutdown due to webhooks
  request"; print_stats still reads `printing`. The warden classifies it as `emergency_stop` and settles the job at
  once.
`test_garagex4_replays_under_the_warden` replays the cancel and the shutdown under the real warden.

