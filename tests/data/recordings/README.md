Recordings `print-warden record` made, which the simulator replays in `tests/test_record.py`.

- `sim-fault.jsonl` and `sim-shutdown.jsonl` were recorded from `print-warden demo`, so they hold the simulator's own
  behaviour and prove only the record → replay path. They are not evidence of what Klipper does.
- Recordings from the real printers go next to them as `<printer>-<what>.jsonl` (for example `garagex4-fault.jsonl`),
  made with `print-warden record --printer garagex4 --out tests/data/recordings/garagex4-fault.jsonl` during the
  runbook's rows 39 (fault test), 13 (cancel) and 25 (M112). `test_record.py` replays every file here.

From garagex4 (an Artillery Sidewinder X4 Plus, Klipper), recorded 2026-12-05 during the live sign-off:
- `garagex4-fault.jsonl` (row 39): the fault test's `G1 X9999` ends the print in `error` with "Move out of range";
  the heaters stay at their targets (240/80) afterwards, so the warden's cooling step is what switches them off.
- `garagex4-cancel.jsonl` (row 13): a cancel goes `printing` → `standby` with the filename cleared and never reports
  `cancelled` (the printer's CANCEL_PRINT resets the file). The recorder saw no end, so it has no history record.
  The warden treats that drop to standby as a cancel.
- `garagex4-shutdown.jsonl` (row 25): Mainsail's emergency stop shuts Klipper down with "Shutdown due to webhooks
  request"; print_stats still reads `printing`. The warden classifies it as `emergency_stop` and settles the job at
  once.
`test_garagex4_replays_under_the_warden` replays the cancel and the shutdown under the real warden.

