import asyncio
import time
import uuid

import httpx
import pytest
from starlette.testclient import TestClient

from print_warden import server, upkeep
from print_warden.events import Event

AUTH = {"Authorization": "Bearer test-token"}


@pytest.fixture
def client():
    return TestClient(server.asgi)


def test_healthz_is_open(client):
    assert client.get("/healthz").status_code == 200


def test_mcp_and_upload_need_the_token(client):
    assert client.post("/mcp", json={}).status_code == 401
    assert client.post("/upload", files={"file": ("a.stl", b"x")}).status_code == 401
    assert (
        client.post(
            "/mcp", json={}, headers={"Authorization": "Bearer nope"}
        ).status_code
        == 401
    )


def test_upload_with_token(client):
    r = client.post("/upload", files={"file": ("a.stl", b"solid")}, headers=AUTH)
    assert r.json() == {"ok": True, "model": "a.stl"}
    r = client.post("/upload?token=test-token", files={"file": ("a.obj", b"x")})
    assert r.status_code == 400


def test_databases_and_models_are_not_served(client):
    (server.CFG.storage_dir / "snapshots" / "s.jpg").write_bytes(b"jpg")
    assert client.get("/files/snapshots/s.jpg").content == b"jpg"
    for path in ("/files/events.db", "/files/jobs.db", "/files/models/a.stl"):
        assert client.get(path).status_code in (401, 404), path
    assert client.get("/files/snapshots/../events.db").status_code == 404


def test_webhook_secrets_fail_closed(client):
    assert client.post("/obico/webhook", json={}).status_code == 403
    assert client.post("/obico/webhook?secret=wrong", json={}).status_code == 403
    assert client.post("/ha/action?secret=obico-secret", json={}).status_code == 403
    assert (
        client.post("/ha/action?secret=ha-secret", json={"action": ""}).status_code
        == 200
    )


def test_unset_secret_disables_route():
    from starlette.requests import Request

    req = Request({"type": "http", "query_string": b"secret=", "headers": []})
    assert not server._secret_ok(req, None)
    assert not server._secret_ok(req, "")


@pytest.fixture
def ready(monkeypatch):
    w = server.WATCHERS["testp"]
    w.mr.connected = True
    w.mr.state = {"webhooks": {"state": "ready"}, "print_stats": {"state": "standby"}}
    server.JOBS.kv_set("loaded_material:testp", "PLA")
    server.JOBS.kv_set("active_spool:testp", "")
    started = []

    async def fake_start(base, remote):
        await asyncio.sleep(0.01)
        started.append(remote)
        return {}

    monkeypatch.setattr(server.moonraker, "start_print", fake_start)
    return started


def _staged(**kw):
    j = server.JOBS.create(
        printer="testp", name="part", material="PLA", remote_name="warden/p.gcode", **kw
    )
    return server.JOBS.transition(j["id"], "staged")


async def test_tap_needs_a_fresh_request(ready):
    j = _staged()
    res = await server._start(j["id"], "phone tap", via_tap=True)
    assert not res["started"] and "not awaiting" in res["blockers"][0]

    server.JOBS.transition(
        j["id"], "awaiting_approval", approval_requested_at=time.time() - 3600
    )
    res = await server._start(j["id"], "phone tap", via_tap=True)
    assert not res["started"] and "expired" in res["blockers"][0]
    assert server.JOBS.get(j["id"])["state"] == "staged"
    assert ready == []

    server.JOBS.transition(
        j["id"], "awaiting_approval", approval_requested_at=time.time()
    )
    res = await server._start(j["id"], "phone tap", via_tap=True)
    assert res["started"] and ready == ["warden/p.gcode"]


async def test_concurrent_starts_send_one_print(ready):
    j = _staged()
    a, b = await asyncio.gather(
        server._start(j["id"], "chat: go"), server._start(j["id"], "chat: go again")
    )
    assert sorted([a["started"], b["started"]]) == [False, True]
    assert ready == ["warden/p.gcode"]
    assert server.JOBS.get(j["id"])["state"] == "printing"


async def test_start_failure_returns_job_to_staged(ready, monkeypatch):
    import httpx

    async def boom(base, remote):
        raise httpx.ConnectError("down")

    monkeypatch.setattr(server.moonraker, "start_print", boom)
    j = _staged()
    with pytest.raises(httpx.ConnectError):
        await server._start(j["id"], "chat: go")
    assert server.JOBS.get(j["id"])["state"] == "staged"


async def test_expire_approvals():
    j = _staged()
    server.JOBS.transition(
        j["id"], "awaiting_approval", approval_requested_at=time.time() - 3600
    )
    fresh = _staged()
    server.JOBS.transition(
        fresh["id"], "awaiting_approval", approval_requested_at=time.time()
    )
    expired = await server.expire_approvals()
    assert j["id"] in expired and fresh["id"] not in expired
    assert server.JOBS.get(j["id"])["state"] == "staged"


def test_model_names():
    assert server._model_name("/x/y/part.STL?dl=1") == "part.STL"
    with pytest.raises(ValueError):
        server._model_name("evil.obj")
    with pytest.raises(ValueError):
        server._model_name("../../events.db")


@pytest.fixture
def auto_printer(ready, monkeypatch, tmp_path):
    import dataclasses
    import io

    from PIL import Image

    from print_warden import config

    w = server.WATCHERS["testp"]
    orig = w.p
    w.p = dataclasses.replace(
        orig,
        cameras={"bed": "http://cam"},
        auto_start=True,
        auto_start_hours="00:00-23:59",
        bed_check=config.BedCheck(min_agreements=2),
    )
    buf = io.BytesIO()
    Image.new("RGB", (64, 48), (120, 120, 120)).save(buf, "JPEG")

    async def fetch(url, rotate=0, timeout=8.0, flip_v=False):
        return buf.getvalue()

    monkeypatch.setattr(server.cameras, "fetch", fetch)
    yield w
    w.p = orig
    if w.reference_path:
        w.reference_path.unlink(missing_ok=True)
    server.BED.set_state("testp", "clear", "test teardown")


async def test_auto_start_needs_a_record_then_starts(auto_printer, ready):
    w = auto_printer
    await w.mark_clear("tap")  # captures the reference
    j = _staged()
    res = await server._start(j["id"], "auto", via_auto=True)
    assert not res["started"] and any("labelled checks" in b for b in res["blockers"])
    assert ready == []

    await w.mark_clear("tap")
    await w.mark_clear("tap")
    res = await server._start(j["id"], "auto", via_auto=True)
    assert res["started"], res["blockers"]
    assert "auto: bed check clear" in server.JOBS.get(j["id"])["authorized_by"]


async def test_occupied_bed_blocks_every_start(ready):
    server.BED.set_state("testp", "occupied", "print_complete")
    try:
        res = await server._start(_staged()["id"], "chat: go")
        assert not res["started"] and "bed not cleared" in res["blockers"][0]
    finally:
        server.BED.set_state("testp", "clear", "test")


async def test_auto_start_off_by_default(ready):
    res = await server._start(_staged()["id"], "auto", via_auto=True)
    assert res["blockers"] == ["auto_start is off for testp"]


def _ready_printer(name, state="standby", material="PLA"):
    w = server.WATCHERS[name]
    w.mr.connected = True
    w.mr.state = {"webhooks": {"state": "ready"}, "print_stats": {"state": state}}
    server.JOBS.kv_set(f"loaded_material:{name}", material)
    return w


@pytest.fixture
def phone(monkeypatch):
    sent = []

    async def notify(title, message, actions, image=None, tag=None, **kw):
        sent.append(tag)
        return True

    monkeypatch.setattr(server.HA, "notify_actionable", notify)
    return sent


@pytest.fixture
def clean_queues():
    def wipe():
        for j in server.JOBS.list(None, 500):
            if j["state"] in ("staged", "awaiting_approval", "approved", "sliced"):
                server.JOBS.transition(j["id"], "skipped", "test cleanup")
            elif j["state"] == "printing":
                server.JOBS.transition(j["id"], "failed", "test cleanup")
        for n in ("testp", "testq"):
            server.BED.set_state(n, "clear", "test")

    wipe()
    yield
    wipe()


def _queued(printer="testp", name="q", **kw):
    j = server.JOBS.create(
        printer=printer,
        name=name,
        material="PLA",
        remote_name="warden/q.gcode",
        offer=True,
        **kw,
    )
    return server.JOBS.transition(j["id"], "staged")


async def test_queue_offers_the_head_once(clean_queues, ready, phone):
    first, second = _queued(est_seconds=600), _queued(est_seconds=600)
    res = await server.advance_queue("testp")
    assert res["action"] == "offered" and res["job_id"] == first["id"]
    assert server.JOBS.get(first["id"])["state"] == "awaiting_approval"
    res = await server.advance_queue("testp")
    assert res["action"] == "none" and "already waiting" in res["why"]
    assert server.JOBS.get(second["id"])["state"] == "staged"


async def test_queue_waits_for_a_cleared_bed(clean_queues, ready):
    _queued()
    server.BED.set_state("testp", "occupied", "print_complete")
    assert (await server.advance_queue("testp"))["why"] == "bed not cleared"


async def test_blocked_jobs_are_passed_over_and_can_be_waived(
    clean_queues, ready, phone
):
    blocked = _queued(slice_blockers=["nozzle 300°C"])
    ok = _queued()
    res = await server.advance_queue("testp")
    assert res["job_id"] == ok["id"]
    with pytest.raises(ValueError):
        server.waive_blockers(blocked["id"], "no")
    out = server.waive_blockers(blocked["id"], "the operator said: print it anyway")
    assert out["slice_blockers"] == []
    assert "waived" in server.JOBS.get(blocked["id"])["log"][-1]["note"]


def test_move_job_reorders(clean_queues):
    a, b, c = _queued(), _queued(), _queued()
    order = server.move_job(c["id"], 0)
    assert [r["job_id"] for r in order] == [c["id"], a["id"], b["id"]]
    with pytest.raises(ValueError):
        server.move_job(server.JOBS.transition(a["id"], "skipped")["id"], 0)


async def test_location_routes_to_the_printer_free_soonest(clean_queues):
    _ready_printer("testp")
    _ready_printer("testq")
    _queued("testp", est_seconds=7200)
    printer, why = await server._resolve_printer("lab", "PLA")
    assert printer == "testq" and "free in 0 min" in why and "testp 120 min" in why


async def test_location_prefers_loaded_material_over_speed(clean_queues):
    _ready_printer("testp", material="PETG")
    _ready_printer("testq")
    _queued("testq", est_seconds=7200)
    assert (await server._resolve_printer("lab", "PLA"))[0] == "testq"
    with pytest.raises(ValueError, match="has PLA"):
        await server._resolve_printer("lab", "ASA")


async def test_unreachable_printer_is_not_chosen(clean_queues):
    _ready_printer("testp")
    w = _ready_printer("testq")
    w.mr.connected = False
    assert (await server._resolve_printer("lab", "PLA"))[0] == "testp"


async def test_queue_auto_starts_or_falls_back_to_a_tap(
    clean_queues, auto_printer, ready, phone
):
    import dataclasses

    w = auto_printer
    for _ in range(3):
        await w.mark_clear("tap")
    w.p = dataclasses.replace(w.p, finish_window="00:00-00:01")
    late = _queued(est_seconds=3600)
    res = await server.advance_queue("testp")
    assert res["action"] == "offered" and res["job_id"] == late["id"]
    assert any("finish_window" in b for b in res["auto_start_refused"])
    server.JOBS.transition(late["id"], "skipped", "test")

    w.p = dataclasses.replace(w.p, finish_window=None)
    job = _queued(est_seconds=3600)
    res = await server.advance_queue("testp")
    assert res == {"action": "auto_started", "job_id": job["id"]}
    assert ready == ["warden/q.gcode"]


async def test_undelivered_offer_does_not_wedge_the_queue(clean_queues, ready):
    job = _queued()
    res = await server.advance_queue("testp")
    assert res["why"] == "phone notification failed"
    assert server.JOBS.get(job["id"])["state"] == "staged"


@pytest.fixture
def spoolman(monkeypatch):
    spools = {}

    class FakeSpoolman:
        async def spool(self, sid):
            return spools[sid]

    monkeypatch.setattr(server, "SPOOLMAN", FakeSpoolman())
    return spools


async def test_spool_temperatures_become_filament_overrides(spoolman):
    spoolman[7] = {
        "material": "PLA",
        "extruder_temp": 215,
        "bed_temp": 65,
        "remaining_g": 500,
    }
    server.JOBS.kv_set("active_spool:testp", "7")
    try:
        over, note = await server._spool_temps("testp", "PLA")
        assert over["nozzle_temperature"] == ["215"] and over[
            "hot_plate_temp_initial_layer"
        ] == ["65"]
        assert "spool 7" in note
        assert await server._spool_temps("testp", "PETG") == ({}, None)
        spoolman[7] = {"material": "PLA", "extruder_temp": None, "bed_temp": None}
        assert await server._spool_temps("testp", "PLA") == ({}, None)
    finally:
        server.JOBS.kv_set("active_spool:testp", "")


def test_model_history_by_geometry_and_job(clean_queues):
    data = b"solid x\nvertex 0 0 0\nvertex 1 0 0\nvertex 0 1 1\nendsolid x\n"
    (server.UPLOADS).mkdir(parents=True, exist_ok=True)
    (server.UPLOADS / "bracket.stl").write_bytes(data)
    import hashlib

    h = hashlib.sha256(data).hexdigest()[:16]
    ok = server.JOBS.create(
        printer="testp",
        name="bracket",
        material="PETG",
        quality="strength",
        overrides={"wall_loops": 4},
        model_hash=h,
    )
    for st in ("staged", "printing", "done"):
        server.JOBS.transition(ok["id"], st)
    bad = server.JOBS.create(
        printer="testq", name="renamed", material="PLA", model_hash=h
    )
    for st in ("staged", "printing", "failed"):
        server.JOBS.transition(bad["id"], st)

    hist = server.model_history("bracket.stl")
    assert hist["prints"] == 2 and hist["done"] == 1 and hist["failed"] == 1
    assert hist["last_success"]["overrides"] == {"wall_loops": 4}
    assert hist["last_success"]["quality"] == "strength"
    assert server.model_history(bad["id"])["model_hash"] == h
    with pytest.raises(ValueError):
        server.model_history("nope.stl")


@pytest.fixture
def control(monkeypatch):
    sent = []

    async def cancel(base):
        sent.append("cancel")

    async def resume(base):
        sent.append("resume")

    monkeypatch.setattr(server.moonraker, "cancel_print", cancel)
    monkeypatch.setattr(server.moonraker, "resume_print", resume)
    return sent


def _printing_on(name, file, state="printing"):
    w = _ready_printer(name)
    w.mr.state["print_stats"] = {"state": state, "filename": file}
    j = server.JOBS.create(
        printer=name, name="p", material="PLA", remote_name="warden/p.gcode"
    )
    for st in ("staged", "printing"):
        j = server.JOBS.transition(j["id"], st)
    return j


async def test_cancel_tap_needs_the_same_job_still_printing(clean_queues, control):
    job = _printing_on("testp", "warden/other.gcode")
    res = await server.print_control(job["id"], "cancel", "phone tap")
    assert not res["done"] and "not p" in res["why"] and control == []
    server.WATCHERS["testp"].mr.state["print_stats"]["filename"] = "warden/p.gcode"
    assert (await server.print_control(job["id"], "cancel", "phone tap"))["done"]
    assert control == ["cancel"]


async def test_stale_job_button_cannot_cancel(clean_queues, control):
    old = _printing_on("testp", "warden/p.gcode")
    server.JOBS.transition(old["id"], "done")
    res = await server.print_control(old["id"], "cancel", "phone tap")
    assert not res["done"] and "is done" in res["why"] and control == []


async def test_resume_only_when_paused(clean_queues, control):
    job = _printing_on("testp", "warden/p.gcode", state="printing")
    assert not (await server.print_control(job["id"], "resume", "phone tap"))["done"]
    server.WATCHERS["testp"].mr.state["print_stats"]["state"] = "paused"
    await server._on_ha_action(f"PRINT_WARDEN_RESUME_{job['id']}", {})
    assert control == ["resume"]


async def test_no_mcp_tool_can_cancel_or_resume():
    names = [t.name for t in await server.mcp.list_tools()]
    assert not [n for n in names if "cancel" in n or "resume" in n or "control" in n]


def _finished(printer, est, actual, **kw):
    j = server.JOBS.create(
        printer=printer,
        name="h",
        material="PLA",
        quality="standard",
        est_seconds=est,
        **kw,
    )
    for st in ("staged", "printing", "done"):
        j = server.JOBS.transition(j["id"], st)
    return server.JOBS.note(j["id"], "test", print_duration_s=actual)


def test_corrected_estimates_once_a_printer_has_history(clean_queues):
    server._CORRECTIONS.clear()
    for _ in range(3):
        _finished("testq", 3600, 4320)
    job = server.JOBS.create(printer="testq", name="next", est_seconds=3600)
    pub = server._job_public(job)
    assert (
        pub["est_corrected_seconds"] == 4320
        and pub["est_human"] == "1h 12m (Orca 1h 0m)"
    )
    stats_ = server.printer_stats()
    assert stats_["eta_correction"]["testq"] == 1.2
    assert any(r["printer"] == "testq" for r in stats_["estimate_accuracy"])
    assert server.print_history("testq")[0]["print_duration_s"] == 4320
    assert all(
        r["state"] == "failed" for r in server.print_history("testq", state="failed")
    )
    server._CORRECTIONS.clear()


async def test_entities_publish_changes_only(clean_queues, monkeypatch):
    sent = []

    async def set_state(entity, state, attrs):
        sent.append((entity, state))
        return True

    monkeypatch.setattr(server.HA, "set_state", set_state)
    import dataclasses

    monkeypatch.setattr(
        server,
        "CFG",
        dataclasses.replace(
            server.CFG, ha=dataclasses.replace(server.CFG.ha, token="t")
        ),
    )
    server._PUBLISHED.clear()
    _ready_printer("testp")
    _ready_printer("testq")
    first = await server.publish_entities(force=True)
    assert first == 12 and ("sensor.print_warden_testp_state", "standby") in sent
    assert await server.publish_entities() == 0
    server.WATCHERS["testp"].mr.connected = False
    sent.clear()
    assert await server.publish_entities() == 1
    assert sent == [("sensor.print_warden_testp_state", "offline")]


def test_healthz_contract(client):
    body = client.get("/healthz").json()
    assert body["api"] == server.HEALTH_API == 1 and body["version"]
    p = body["printers"]["testp"]
    assert set(p) == {
        "connected",
        "klippy",
        "state",
        "progress_pct",
        "finishes_in_s",
        "bed",
        "queue",
        "last_update_s_ago",
        "last_shutdown",
        "outcomes_7d",
        "maintenance_due",
        "health",
    }
    assert "filename" not in str(body)


def test_healthz_reports_an_unrecovered_shutdown_by_cause_only():
    server.STORE.add(
        Event("testq", "klippy_ready", "info", "Klipper ready", alert=False)
    )
    assert server.health_report()["printers"]["testq"]["last_shutdown"] is None
    server.STORE.add(
        Event(
            "testq",
            "klippy_shutdown",
            "critical",
            "Klipper shutdown (thermal runaway): check the heater. secret.gcode",
            {
                "cause": "thermal_runaway",
                "state_message": "Heater extruder not heating at expected rate",
            },
        )
    )
    p = server.health_report()["printers"]["testq"]
    assert p["last_shutdown"]["cause"] == "thermal_runaway"
    assert "thermistor" in p["last_shutdown"]["hint"]
    assert "secret" not in str(p)
    assert "Heater" not in str(p)
    server.STORE.add(
        Event("testq", "klippy_ready", "info", "Klipper ready", alert=False)
    )
    assert server.health_report()["printers"]["testq"]["last_shutdown"] is None


def _labelled_job(state="done", **kw):
    j = server.JOBS.create(
        printer="testp", name="part", material="PLA", quality="draft", **kw
    )
    for s in ("staged", "printing", state):
        j = server.JOBS.transition(j["id"], s)
    return j


async def test_outcome_taps_label_the_job(monkeypatch):
    prompts, cleared = [], []

    async def notify(title, message, actions, image=None, tag=None, **kw):
        prompts.append([a for a, _ in actions])
        return True

    async def clear(tag):
        cleared.append(tag)
        return True

    monkeypatch.setattr(server.HA, "notify_actionable", notify)
    monkeypatch.setattr(server.HA, "clear_notification", clear)
    j = _labelled_job()
    await server._on_ha_action(f"PRINT_WARDEN_OUTCOME_{j['id']}:failed", {})
    assert server.JOBS.get(j["id"])["outcome"] == "failed"
    assert prompts[-1][0].endswith(":adhesion")
    await server._on_ha_action(f"PRINT_WARDEN_OUTCOME_{j['id']}:more", {})
    assert prompts[-1][0].endswith(":layer_shift")
    assert server.JOBS.get(j["id"])["outcome_reason"] is None
    await server._on_ha_action(f"PRINT_WARDEN_OUTCOME_{j['id']}:layer_shift", {})
    got = server.JOBS.get(j["id"])
    assert (got["outcome"], got["outcome_reason"], got["outcome_by"]) == (
        "failed",
        "layer_shift",
        "phone tap",
    )
    # the reasons prompt gives way to the Reprint offer under the same tag
    assert prompts[-1] == [f"PRINT_WARDEN_REPRINT_{j['id']}"]
    assert cleared == []
    await server._on_ha_action(f"PRINT_WARDEN_OUTCOME_{j['id']}:good", {})
    assert cleared == [f"print_warden_outcome_{j['id']}"]


def test_label_print_tool_and_its_limits():
    j = _labelled_job("failed", error="print_cancelled")
    out = server.label_print(j["id"], "good", "Enoch in chat")
    assert out["outcome"] == "good"
    with pytest.raises(ValueError):
        server.label_print(j["id"], "failed", "x", reason="gremlins")
    running = server.JOBS.create(printer="testp", name="r")
    server.JOBS.transition(running["id"], "staged")
    with pytest.raises(ValueError, match="only finished"):
        server.label_print(running["id"], "good", "x")
    server.JOBS.transition(running["id"], "skipped")


def test_failed_before_warns_only_for_the_same_settings():
    h = "feedc0de" + uuid.uuid4().hex[:8]
    bad = _labelled_job(model_hash=h, overrides={})
    server.label_job(bad["id"], "failed", "adhesion", "test")
    _labelled_job(model_hash=h, overrides={"brim_width": "5"})
    warn = server._failed_before(h, "PLA", "draft", {})
    assert len(warn) == 1
    assert "adhesion" in warn[0]
    assert bad["id"] in warn[0]
    worse = _labelled_job(model_hash=h, overrides={})
    server.label_job(worse["id"], "failed", "layer_shift", "test")
    (one,) = server._failed_before(h, "PLA", "draft", {})  # still one line, both causes
    assert "layer shift" in one and "adhesion" in one
    assert server._failed_before(h, "PLA", "draft", {"brim_width": "5"}) == []
    assert server._failed_before(h, "PETG", "draft", {}) == []
    hist = server._history(h)
    assert (hist["done"], hist["failed"]) == (1, 2)


async def test_upkeep_alerts_once_a_day_and_a_tap_resets(monkeypatch):
    import dataclasses

    w = server.WATCHERS["testp"]
    monkeypatch.setattr(
        w,
        "p",
        dataclasses.replace(
            w.p, maintenance=upkeep.parse_maintenance({"belts": {"every_days": 1}})
        ),
    )
    sent, cleared = [], []

    async def notify(title, message, actions, image=None, tag=None, **kw):
        sent.append((tag, [a for a, _ in actions]))
        return True

    async def clear(tag):
        cleared.append(tag)
        return True

    monkeypatch.setattr(server.HA, "notify_actionable", notify)
    monkeypatch.setattr(server.HA, "clear_notification", clear)
    monkeypatch.setattr(server, "SPOOLMAN", None)
    now = time.time()
    server.JOBS.kv_set("maint_reset:testp:belts", str(now - 2 * 86400))
    server.JOBS.kv_set("upkeep_alerted:maint:testp:belts", "0")
    assert await server.upkeep_alerts(now) == 1
    tag, actions = sent[-1]
    assert actions == ["PRINT_WARDEN_MAINT_testp:belts"]
    assert await server.upkeep_alerts(now + 3600) == 0
    await server._on_ha_action("PRINT_WARDEN_MAINT_testp:belts", {})
    assert cleared == [tag]
    (belts,) = [m for m in server._maintenance("testp") if m["item"] == "belts"]
    assert not belts["due"]
    rows = {
        e: st
        for _, printer_rows in server._entity_rows().values()
        for e, st, _ in printer_rows
    }
    assert rows["sensor.print_warden_testp_maint_belts"] == "0"
    with pytest.raises(ValueError):
        server.record_maintenance("testp", "flux capacitor", "x")


async def test_submit_split_shares_copies_and_submits_ordinary_jobs(
    monkeypatch, tmp_path
):
    from types import SimpleNamespace

    stl = tmp_path / "cube.stl"
    stl.write_text(
        "solid c\nfacet normal 0 0 1\nouter loop\nvertex 0 0 0\nvertex 40 0 0\nvertex 0 40 20\n"
        "endloop\nendfacet\nendsolid c\n"
    )

    from print_warden import intake

    page = intake.Page("https://example.com/m/1", [], "Cube", "maker", "CC-BY")

    async def resolve(model, file=None):
        return stl, page

    async def no_spool(printer, mat):
        return {}, None

    sliced = []

    async def slice_stl(cfg, path, out, machine, process, filament, *a, **kw):
        sliced.append(out.name)
        return SimpleNamespace(est_seconds=3600)

    submitted = []

    async def submit(printer, model, material, quality, **kw):
        assert kw["source"] is page
        submitted.append((printer, kw["copies"]))
        return {"printer": printer, "copies": kw["copies"]}

    machine = {
        "printable_area": ["0x0", "200x0", "200x200", "0x200"],
        "printable_height": 200,
    }
    monkeypatch.setattr(server, "_resolve_model", resolve)
    monkeypatch.setattr(server, "_spool_temps", no_spool)
    monkeypatch.setattr(server.slicer, "slice_stl", slice_stl)
    monkeypatch.setattr(server.slicer, "flatten", lambda *a, **k: machine)
    monkeypatch.setattr(server, "_submit_job", submit)
    server._CORRECTIONS.clear()
    _ready_printer("testp")
    _ready_printer("testq", material="PETG")
    with pytest.raises(ValueError, match="no printer can take this"):
        await server.submit_split("lab", "cube.stl", "TPU", 4)
    _ready_printer("testq")
    out = await server.submit_split("lab", "cube.stl", "pla", 4)
    assert sorted(submitted) == [("testp", 2), ("testq", 2)]
    plan = out["plan"]
    assert plan["all_done_in_s"] < plan["one_printer_would_take_s"]
    assert sorted(sliced) == ["testp", "testq"]
    with pytest.raises(ValueError, match="do not fit"):
        await server.submit_split("testp,testq", "cube.stl", "PLA", 60)


async def test_cheap_power_holds_long_offers(clean_queues, monkeypatch):
    import dataclasses

    from print_warden import config

    monkeypatch.setattr(
        server,
        "CFG",
        dataclasses.replace(
            server.CFG,
            cheap_power=config.CheapPower("sensor.price", max_price=0.2, min_hours=1),
        ),
    )
    price = {"v": "0.35"}

    async def state(entity):
        return price["v"] if entity == "sensor.price" else None

    offered = []

    async def request(job_id):
        offered.append(job_id)
        server.JOBS.transition(job_id, "awaiting_approval", "test")
        return {"notification_sent": True}

    monkeypatch.setattr(server.HA, "state", state)
    monkeypatch.setattr(server, "request_start", request)
    _ready_printer("testp")
    j = _queued(est_seconds=4 * 3600)
    res = await server.advance_queue("testp")
    assert res["why"].startswith("waiting for cheaper power")
    assert server.JOBS.kv_get("power_hold:testp") == "1"
    price["v"] = "0.1"
    res = await server.advance_queue("testp")
    assert res["action"] == "offered"
    assert offered == [j["id"]]
    assert server.JOBS.kv_get("power_hold:testp") == "0"


def test_calibrate_bed_camera(monkeypatch):
    import json

    machine = {"printable_area": ["0x0", "250x0", "250x210", "0x210"]}
    monkeypatch.setattr(server.slicer, "flatten", lambda *a, **k: machine)
    corners = [[0.2, 0.9], [0.8, 0.9], [0.7, 0.3], [0.3, 0.3]]
    out = server.calibrate_bed_camera("testp", corners, "Enoch in chat")
    assert out["bed_mm"] == (0.0, 0.0, 250.0, 210.0)
    saved = json.loads(server.JOBS.kv_get("bed_calibration:testp"))
    assert saved["corners"] == corners
    with pytest.raises(ValueError):
        server.calibrate_bed_camera(
            "testp", [[0.2, 0.9], [1.5, 0.9], [0.7, 0.3], [0.3, 0.3]], "x"
        )


class FakeSpoolman:
    def __init__(self, spool):
        self.spool_ = spool
        self.writes = []

    async def spool(self, spool_id):
        return dict(self.spool_, id=spool_id)

    async def set_tuning(self, spool_id, field, value):
        self.writes.append((spool_id, field, value))
        name = {
            "pw_flow_ratio": "flow_ratio",
            "pw_nozzle_temp": "nozzle_temp",
            "pw_pressure_advance": "pressure_advance",
        }
        self.spool_["tuning"] = {**self.spool_.get("tuning", {}), name[field]: value}
        return dict(self.spool_, id=spool_id)


async def test_calibration_tower_flow(monkeypatch, clean_queues):
    from print_warden import calibration

    sm = FakeSpoolman(
        {"material": "PLA", "extruder_temp": 205, "tuning": {"flow_ratio": 0.95}}
    )
    monkeypatch.setattr(server, "SPOOLMAN", sm)
    server.JOBS.kv_set("active_spool:testp", "7")
    w = _ready_printer("testp")
    w.mr.state["extruder"] = {"pressure_advance": 0.045}
    submitted = {}

    async def submit(printer, model, material, quality, **kw):
        submitted.update(kw, printer=printer, model=model, material=material)
        return {"id": "x", "warnings": []}

    monkeypatch.setattr(server, "_submit_job", submit)
    res = await server.calibrate("testp", "pa")
    cal = submitted["calibration"]
    assert (cal["kind"], cal["spool_id"], cal["reset"]) == (
        "pa",
        7,
        "SET_PRESSURE_ADVANCE ADVANCE=0.045",
    )
    assert res["sections"][0] == "PA 0.010"
    assert (server.UPLOADS / submitted["model"]).exists()
    with pytest.raises(ValueError):
        await server.calibrate("testq", "temp")

    job = server.JOBS.create(
        printer="testp",
        name="flow_tower",
        material="PLA",
        calibration=calibration.spec("flow", calibration.values("flow"), 7),
    )
    for s in ("staged", "printing", "done"):
        server.JOBS.transition(job["id"], s)
    prompts, cleared = [], []

    async def notify(title, message, actions, image=None, tag=None, **kw):
        prompts.append([a for a, _ in actions])
        return True

    async def clear(tag):
        cleared.append(tag)
        return True

    monkeypatch.setattr(server.HA, "notify_actionable", notify)
    monkeypatch.setattr(server.HA, "clear_notification", clear)
    await server._on_ha_action(f"PRINT_WARDEN_CALIB_{job['id']}:more", {})
    assert prompts[-1][0].endswith(":3")
    await server._on_ha_action(f"PRINT_WARDEN_CALIB_{job['id']}:4", {})
    assert sm.writes == [(7, "pw_flow_ratio", 0.931)]
    assert server.JOBS.get(job["id"])["outcome"] == "good"
    assert cleared
    over, note = await server._spool_temps("testp", "PLA")
    assert over["filament_flow_ratio"] == ["0.931"]
    assert "flow 0.931" in note


def test_the_bare_address_leads_to_the_status_page(client):
    r = client.get("/", follow_redirects=False)
    assert (r.status_code, r.headers["location"]) == (303, "/status")
    assert client.get("/").status_code == 401  # /status still checks
    page = client.get("/?token=test-token")
    assert page.status_code == 200 and page.url.path == "/status"
    assert client.post("/").status_code != 200


def test_status_page_is_token_guarded_and_escaped(client, clean_queues):
    assert client.get("/status").status_code == 401
    _ready_printer("testp")
    _queued(name="<script>alert(1)</script>", est_seconds=5400)
    shots = server.CFG.storage_dir / "snapshots" / "testp"
    shots.mkdir(parents=True, exist_ok=True)
    (shots / "20991231-000000_bed.jpg").write_bytes(b"jpg")
    r = client.get("/status?token=test-token")
    assert r.status_code == 200
    assert "<script>alert" not in r.text
    assert "&lt;script&gt;" in r.text
    assert "1h 30m" in r.text
    shot = "/files/snapshots/testp/20991231-000000_bed.jpg"
    assert f'src="{shot}"' in r.text
    assert client.get(shot).content == b"jpg"


async def test_submit_job_from_a_model_page_keeps_where_it_came_from(
    clean_queues, monkeypatch, tmp_path
):
    from types import SimpleNamespace

    from print_warden import intake

    page = intake.Page(
        "https://www.thingiverse.com/thing:42",
        [
            intake.ModelFile("base.stl", "https://dl/1", {"Authorization": "Bearer t"}),
            intake.ModelFile("lid.stl", "https://dl/2"),
        ],
        "Box",
        "maker",
        "Creative Commons - Attribution",
    )
    got = []

    async def model_page(url):
        return page

    async def download(url, name, headers=None):
        got.append((url, name, headers))
        dst = tmp_path / name
        dst.write_text("solid c\nendsolid c\n")
        return dst

    async def no_spool(printer, mat):
        return {}, None

    async def slice_stl(cfg, path, out, *a, **kw):
        g = out / "x.gcode"
        g.write_text(";x\n")
        return SimpleNamespace(
            gcode=g, preview=None, est_seconds=60, filament_g=1, filament_m=0.3,
            layers=1, max_z=1, warnings=[], blockers=[], cached=False,
        )  # fmt: skip

    async def upload(*a):
        return None

    monkeypatch.setattr(server, "_model_page", model_page)
    monkeypatch.setattr(server, "_download", download)
    monkeypatch.setattr(server, "_spool_temps", no_spool)
    monkeypatch.setattr(server.slicer, "slice_stl", slice_stl)
    monkeypatch.setattr(server.moonraker, "upload_gcode", upload)
    _ready_printer("testp")
    with pytest.raises(ValueError, match="name one with `file`"):
        await server.submit_job("testp", page.source_url, "PLA", offer=False)
    job = await server.submit_job(
        "testp", page.source_url, "PLA", offer=False, file="base"
    )
    assert got == [("https://dl/1", "base.stl", {"Authorization": "Bearer t"})]
    assert job["source_url"] == page.source_url
    assert (job["author"], job["license"]) == ("maker", page.license)
    hist = server.print_history("testp", state="staged")
    assert hist[0]["license"] == page.license


async def test_submit_batch_spreads_plates_and_checks_stock(
    clean_queues, monkeypatch, tmp_path
):
    from types import SimpleNamespace

    proj = server.UPLOADS / "box.3mf"
    proj.parent.mkdir(parents=True, exist_ok=True)
    proj.write_bytes(b"zip")
    monkeypatch.setattr(server.threemf, "plate_numbers", lambda p: [1, 2, 3, 4])

    async def model_stl(src, stl, defines, plate, project_ok=False):
        stl.parent.mkdir(parents=True, exist_ok=True)
        stl.write_text(
            "solid c\nfacet normal 0 0 1\nouter loop\nvertex 0 0 0\nvertex 40 0 0\n"
            "vertex 0 40 20\nendloop\nendfacet\nendsolid c\n"
        )
        return [], None

    async def no_spool(printer, mat):
        return {}, None

    timed = []

    async def slice_stl(cfg, stl, out, *a, plate=1, **kw):
        timed.append((out.name, plate))
        # testp is twice as fast; plate 1 is the long one
        base = 4000 if plate == 1 else 1000
        return SimpleNamespace(est_seconds=base if out.name == "testp" else 2 * base)

    submitted = []

    async def submit(printer, model, material, quality, **kw):
        submitted.append((printer, kw["plate"], kw["batch_id"]))
        return server.JOBS.create(
            printer=printer, name=kw["name"], material=material, est_seconds=100,
            filament_g=150, batch_id=kw["batch_id"],
        )  # fmt: skip

    class Stock:
        async def spools(self):
            return [{"material": "PLA", "remaining_g": 500}]

    machine = {
        "printable_area": ["0x0", "200x0", "200x200", "0x200"],
        "printable_height": 200,
    }
    monkeypatch.setattr(server, "_model_stl", model_stl)
    monkeypatch.setattr(server, "_spool_temps", no_spool)
    monkeypatch.setattr(server.slicer, "slice_stl", slice_stl)
    monkeypatch.setattr(server.slicer, "flatten", lambda *a, **k: machine)
    monkeypatch.setattr(server, "_submit_job", submit)
    monkeypatch.setattr(server, "SPOOLMAN", Stock())
    server._CORRECTIONS.clear()
    for n in ("testp", "testq"):
        server.JOBS.kv_delete(
            f"active_spool:{n}"
        )  # an earlier test's spool would be asked of this fake
    _ready_printer("testp")
    _ready_printer("testq")
    items = [{"model": "box.3mf", "material": "pla", "plates": "all"}]
    out = await server.submit_batch("testp,testq", items, name="box", save_as="usual")
    assert len(timed) == 8
    by_plate = {plate: printer for printer, plate, _ in submitted}
    # LPT: the long plate 1 on the fast printer, the rest wherever finishes soonest
    assert by_plate[1] == "testp"
    assert sorted(by_plate.values()).count("testq") >= 1
    assert out["printers_done_in_s"]["testp"] <= 6000
    assert out["stock"] == [
        "PLA: the batch needs 600 g; Spoolman has 500 g, 500 g after the rest of the queue"
    ]
    st = server.batch_status(out["batch_id"])
    assert (st["name"], st["total"], st["done"]) == ("box", 4, 0)
    server.JOBS.note(st["jobs"][0]["id"], "test", state="done")
    assert server.batch_status(out["batch_id"])["done"] == 1
    assert [b["name"] for b in server._open_batches()] == ["box"]
    assert "usual" in server.list_saved_batches()
    again = await server.queue_saved_batch("usual")
    assert again["name"] == "usual" and len(submitted) == 8
    assert server.delete_saved_batch("usual") == {"deleted": "usual"}
    with pytest.raises(KeyError):
        await server.queue_saved_batch("usual")
    with pytest.raises(ValueError, match="needs model and material"):
        await server.submit_batch("any", [{"model": "box.3mf"}])


def test_status_page_shows_open_batches():
    from print_warden import status

    html = status.render(
        {
            "printers": {},
            "batches": [
                {
                    "name": "<box>",
                    "done": 1,
                    "failed": 1,
                    "total": 4,
                    "remaining_s": 7200,
                }
            ],
        }
    )
    assert (
        "&lt;box&gt;: 1 of 4 done" in html
        and "1 failed" in html
        and "2h 00m to go" in html
    )


def test_stage_slices_queues_and_discards_but_never_starts(
    client, clean_queues, monkeypatch
):
    import re

    from print_warden import stage

    assert client.get("/stage").status_code == 401
    page = client.get("/stage?token=test-token")
    assert page.status_code == 200 and "testp" in page.text and "PLA" in page.text
    csrf = re.search(r'name="csrf" value="([0-9a-f]+)"', page.text)[1]
    assert stage.csrf_ok(csrf, server.CFG.api_token)
    calls = []

    async def submit(where, model, material, quality, **kw):
        calls.append((where, model, material, kw["offer"], kw["copies"]))
        j = server.JOBS.create(printer="testp", name="part", material="PLA", quality="standard",
                               remote_name="warden/p.gcode", offer=False, est_seconds=3720,
                               filament_g=12.4, slice_blockers=[], warnings=["<b>careful</b>"])  # fmt: skip
        return server._job_public(server.JOBS.transition(j["id"], "staged", "test"))

    offered = []

    async def advance(printer):
        offered.append(printer)
        return {"action": "offered", "job_id": server.JOBS.queue(printer)[0]["id"]}

    monkeypatch.setattr(server, "_submit_job", submit)
    monkeypatch.setattr(server, "advance_queue", advance)
    form = {
        "where": "testp",
        "material": "PLA",
        "quality": "standard",
        "copies": "2",
        "plate": "1",
    }
    bad = client.post("/stage?token=test-token", data={**form, "csrf": "0" * 64},
                      files={"file": ("part.stl", b"solid x")})  # fmt: skip
    assert bad.status_code == 403 and calls == []
    other = client.post("/stage?token=test-token", data={**form, "csrf": csrf},
                        files={"file": ("part.stl", b"solid x")},
                        headers={"origin": "http://evil.example"})  # fmt: skip
    assert other.status_code == 403 and calls == []
    ok = client.post("/stage?token=test-token", data={**form, "csrf": csrf},
                     files={"file": ("part.stl", b"solid x")})  # fmt: skip
    assert ok.status_code == 200, ok.text
    assert calls == [("testp", "part.stl", "PLA", False, 2)]
    assert (
        "1h 02m" in ok.text
        and "&lt;b&gt;careful" in ok.text
        and "Add to queue" in ok.text
    )
    job_id = re.search(r'name="job_id" value="(\w+)"', ok.text)[1]
    assert not server.JOBS.get(job_id).get("offer")
    q = client.post(
        "/stage/queue?token=test-token", data={"csrf": csrf, "job_id": job_id}
    )
    assert q.status_code == 200 and "tap Start on the phone" in q.text
    assert server.JOBS.get(job_id)["offer"] and offered == ["testp"]
    again = client.post(
        "/stage/queue?token=test-token", data={"csrf": csrf, "job_id": job_id}
    )
    assert again.status_code == 400 and "already queued" in again.text
    # a job staged elsewhere is not this page's to touch
    elsewhere = server.JOBS.transition(
        server.JOBS.create(printer="testp", name="chat", material="PLA", offer=False)[
            "id"
        ],
        "staged",
        "x",
    )
    nope = client.post(
        "/stage/discard?token=test-token",
        data={"csrf": csrf, "job_id": elsewhere["id"]},
    )
    assert (
        nope.status_code == 400
        and server.JOBS.get(elsewhere["id"])["state"] == "staged"
    )
    ok2 = client.post(
        "/stage?token=test-token", data={**form, "csrf": csrf, "url": "https://x/y.stl"}
    )
    job2 = re.search(r'name="job_id" value="(\w+)"', ok2.text)[1]
    gone = client.post(
        "/stage/discard?token=test-token", data={"csrf": csrf, "job_id": job2}
    )
    assert gone.status_code == 200 and server.JOBS.get(job2)["state"] == "skipped"
    empty = client.post("/stage?token=test-token", data={**form, "csrf": csrf})
    assert empty.status_code == 400 and "choose a file or give a link" in empty.text


def test_csrf_tokens_expire_after_the_next_hour():
    from print_warden import stage

    t = stage.csrf_token("k", now=10_000)
    assert stage.csrf_ok(t, "k", now=10_000 + 3600)
    assert not stage.csrf_ok(t, "k", now=10_000 + 2 * 3600)
    assert not stage.csrf_ok(t, "other", now=10_000)


def test_healthz_marks_a_mains_off_shutdown_expected():
    from print_warden import rules, status

    server.STORE.add(
        Event(
            "testq",
            "klippy_shutdown",
            "info",
            "Klipper shutdown with mains off (mcu comm lost)",
            {"cause": "mcu_comm_lost", "mains": "off"},
            alert=False,
        )
    )
    p = server.health_report()["printers"]["testq"]
    assert p["last_shutdown"]["expected"] is True
    assert p["last_shutdown"]["hint"] == rules.MAINS_OFF_HINT
    assert (
        status._state_class(
            {
                "connected": True,
                "klippy": "shutdown",
                "last_shutdown": p["last_shutdown"],
            }
        )
        == ""
    )
    assert "with mains off" in status.render(
        {
            "printers": {
                "testq": {
                    "connected": True,
                    "klippy": "shutdown",
                    "last_shutdown": p["last_shutdown"],
                }
            }
        }
    )
    server.STORE.add(
        Event("testq", "klippy_ready", "info", "Klipper ready", alert=False)
    )
    assert server.health_report()["printers"]["testq"]["last_shutdown"] is None


async def test_reprint_queues_the_same_gcode_and_starts_nothing(
    clean_queues, monkeypatch, tmp_path
):
    gcode = server.JOBDIR / "testp" / "reprint" / "part.gcode"
    gcode.parent.mkdir(parents=True, exist_ok=True)
    gcode.write_text(";gcode\n")
    uploads, queued = [], []

    async def upload(base, path, remote):
        uploads.append((path, remote))

    async def advance(printer):
        queued.append(printer)
        return {"action": "offered"}

    monkeypatch.setattr(server.moonraker, "upload_gcode", upload)
    monkeypatch.setattr(server, "advance_queue", advance)
    old = server.JOBS.create(printer="testp", name="part", material="PLA", quality="standard",
                             gcode=str(gcode), est_seconds=600, offer=True, remote_name="warden/x.gcode")  # fmt: skip
    for s in ("staged", "printing", "failed"):
        server.JOBS.transition(old["id"], s, "test")
    server.JOBS.note(old["id"], "x", failure_cause="not_homed")
    out = await server.reprint(old["id"], "Enoch in chat")
    new = server.JOBS.get(out["id"])
    assert new["state"] == "staged" and new["reprint_of"] == old["id"]
    assert (new["gcode"], new["material"], new["printer"]) == (
        str(gcode),
        "PLA",
        "testp",
    )
    assert uploads == [(gcode, new["remote_name"])] and new["remote_name"].startswith(
        f"warden/{new['id']}_part"
    )
    assert queued == ["testp"] and out["queue"] == {"action": "offered"}
    with pytest.raises(ValueError, match="only a finished job"):
        await server.reprint(new["id"], "x")
    gcode.unlink()
    with pytest.raises(ValueError, match="gcode of part is gone"):
        await server.reprint(old["id"], "x")


def test_a_repeated_klipper_error_warns_on_submit():
    for _ in range(2):
        j = server.JOBS.create(printer="testq", name="p", material="PLA")
        server.JOBS.note(j["id"], "x", failure_cause="move_out_of_range")
    one = server.JOBS.create(printer="testq", name="p", material="PLA")
    server.JOBS.note(one["id"], "x", failure_cause="cold_extrusion")
    warn = server._repeat_causes("testq")
    assert len(warn) == 1 and warn[0].startswith(
        "testq stopped with 'move out of range' 2 times in 14 days"
    )


async def test_fault_test_is_staged_and_kept_out_of_the_stats(
    monkeypatch, clean_queues
):
    from print_warden import calibration

    _ready_printer("testp")
    submitted = {}

    async def submit(printer, model, material, quality, **kw):
        submitted.update(kw, printer=printer, model=model, material=material)
        return server.JOBS.create(printer=printer, name=kw["name"], material=material)

    monkeypatch.setattr(server, "_submit_job", submit)
    with pytest.raises(ValueError, match="requested_by"):
        await server.fault_test("testp", " ")
    res = await server.fault_test("testp", "validate row 39")
    assert submitted["calibration"] == calibration.fault_spec()
    assert (server.UPLOADS / submitted["model"]).exists()
    assert "validate row 39" in server.JOBS.get(res["id"])["log"][-1]["note"]

    before = server._outcomes_7d("testp", time.time())
    errors = server.printer_stats()["klipper_errors"]
    repeats = server._repeat_causes("testp")
    for i in range(2):
        j = server.JOBS.create(
            printer="testp",
            name=f"f{i}",
            material="PLA",
            calibration=calibration.fault_spec(),
        )
        server.JOBS.transition(
            j["id"],
            "failed",
            "x",
            failure_cause="move_out_of_range",
            error="Move out of range",
        )
    assert server._repeat_causes("testp") == repeats
    assert server.printer_stats()["klipper_errors"] == errors
    assert server._outcomes_7d("testp", time.time()) == before


async def test_weekly_digest_is_sent_once_a_week_and_held_while_away(monkeypatch):
    import dataclasses
    from datetime import datetime

    from print_warden import config, digest, presence

    sent = []

    async def alert(printer, severity, title, message, snapshot_url=None):
        sent.append((title, message))
        return True

    async def report(now=None):
        return {
            "maintenance": [],
            "drying": [],
            "weigh": [],
            "reorder": [],
            "forecast": [],
        }

    monkeypatch.setattr(server.HA, "alert", alert)
    monkeypatch.setattr(server, "upkeep_report", report)
    monkeypatch.setattr(
        server, "CFG", dataclasses.replace(server.CFG, digest=config.Digest(6, "18:00"))
    )
    server.JOBS.kv_delete("digest_sent")
    server.JOBS.kv_delete("digest_pending")
    sunday = datetime(2026, 11, 15, 19, 0).astimezone().timestamp()
    assert (
        await server.digest_tick(sunday) is None
    )  # the first pass only starts the clock
    assert await server.digest_tick(sunday + 3600) is None
    next_sunday = sunday + 7 * 86400
    assert await server.digest_tick(next_sunday) == "sent"
    assert sent[-1][0] == "Week in prints"
    assert await server.digest_tick(next_sunday + 3600) is None
    presence.STATE.update(home=False, away_since=next_sunday)
    try:
        assert await server.digest_tick(next_sunday + 7 * 86400) == "held"
        assert server.JOBS.kv_get("digest_pending") == "1"
    finally:
        presence.reset()
    assert await server.digest_tick(next_sunday + 7 * 86400, force=True) == "sent"
    assert server.JOBS.kv_get("digest_pending") is None
    assert len(sent) == 2
    d = await server.weekly_digest()
    assert d["message"] == digest.message(d)[1]


async def test_ask_operator_records_the_tap(monkeypatch):
    sent = []

    async def notify(title, message, actions, image=None, tag=None, **kw):
        sent.append(actions)
        return True

    async def clear(tag):
        return True

    monkeypatch.setattr(server.HA, "notify_actionable", notify)
    monkeypatch.setattr(server.HA, "clear_notification", clear)
    with pytest.raises(ValueError):
        await server.ask_operator("t", "m", [])
    res = await server.ask_operator(
        "Row 9", "Pass?", ["Pass", "Fail", "Skip"], note_choice="Fail"
    )
    pid = res["prompt_id"]
    assert res["sent"] and sent[0][1] == (
        f"PRINT_WARDEN_VALIDATE_{pid}:1",
        "Fail",
        "textInput",
    )
    assert server.operator_answer(pid)["answered"] is False
    await server._on_ha_action(f"PRINT_WARDEN_VALIDATE_{pid}:9", {})
    assert server.operator_answer(pid)["answered"] is False  # no such button
    await server._on_ha_action(
        f"PRINT_WARDEN_VALIDATE_{pid}:1", {"reply_text": " blew a fuse "}
    )
    got = server.operator_answer(pid)
    assert (got["choice"], got["note"]) == ("Fail", "blew a fuse")


async def test_plan_offers_hold_the_offer_until_its_slot(
    monkeypatch, clean_queues, ready, phone
):
    import dataclasses
    from datetime import datetime, timedelta

    now = datetime.now().astimezone()
    quiet = f"{now - timedelta(hours=1):%H:%M}-{now + timedelta(hours=2):%H:%M}"

    monkeypatch.setattr(
        server,
        "CFG",
        dataclasses.replace(server.CFG, plan_offers=True, quiet_hours=quiet),
    )
    job = _queued(est_seconds=600)
    res = await server.advance_queue("testp")
    assert res["action"] == "none" and res["why"].startswith("planned for ")
    assert "quiet hours" in res["why"]
    assert server.JOBS.get(job["id"])["state"] == "staged"
    hold = float(server.JOBS.kv_get("plan_hold:testp"))
    assert await server.release_planned(hold - 1) == []
    monkeypatch.setattr(
        server, "CFG", dataclasses.replace(server.CFG, plan_offers=False)
    )
    assert await server.release_planned(hold + 1) == ["testp"]
    assert server.JOBS.get(job["id"])["state"] == "awaiting_approval"
    week = await server.plan_week()
    assert week["printers"]["testp"][0]["waits"] == "offered: waiting for the tap"


def test_bed_cleared_from_the_status_page(client, clean_queues):
    import re

    w = _ready_printer("testp")
    server.BED.set_state("testp", "occupied", "test")
    page = client.get("/status?token=test-token").text
    assert 'action="/status/bed/testp?token=test-token"' in page
    csrf = re.search(r'name="csrf" value="([0-9a-f]+)"', page)[1]

    refused = client.post("/status/bed/testp?token=test-token", data={"csrf": "nope"})
    assert refused.status_code == 403
    assert server.BED.state("testp")["state"] == "occupied"
    assert client.post("/status/bed/testp", data={"csrf": csrf}).status_code == 401

    ok = client.post("/status/bed/testp?token=test-token", data={"csrf": csrf})
    assert ok.status_code == 200 and "testp: bed cleared." in ok.text
    assert server.BED.state("testp")["state"] == "clear"
    assert "Bed cleared</button>" not in ok.text

    server.BED.set_state("testp", "occupied", "test")
    w.mr.state["print_stats"] = {"state": "printing"}
    w.mr.state["heater_bed"] = {"temperature": 47.5, "target": 80}
    page = client.get("/status?token=test-token").text
    assert "Bed cleared</button>" not in page
    assert (
        "Bed cleared appears when this print ends." in page
        and "heating: bed 48/80" in page
    )
    busy = client.post("/status/bed/testp?token=test-token", data={"csrf": csrf})
    assert (
        busy.status_code == 409
        and "still printing (heating: bed 48/80 °C)" in busy.text
    )
    w.mr.state.pop("heater_bed")
    assert (
        client.post(
            "/status/bed/nope?token=test-token", data={"csrf": csrf}
        ).status_code
        == 404
    )


async def test_the_plan_reads_the_price_forecast(monkeypatch, clean_queues, ready):
    import dataclasses

    from print_warden import config

    now = time.time()
    hour = 3600 * int(now // 3600)
    attrs = {
        "forecast": [
            {"start": hour + i * 3600, "value": 0.40 if i < 2 else 0.05}
            for i in range(12)
        ]
    }
    reads = []

    async def state_full(entity):
        reads.append(entity)
        return {"state": "0.4", "attributes": attrs}

    monkeypatch.setattr(server.HA, "state_full", state_full)
    energy = config.Energy(
        price_entity="sensor.price", plan_by_price=True, plan_max_delay_hours=8
    )
    monkeypatch.setattr(
        server, "CFG", dataclasses.replace(server.CFG, energy=energy, quiet_hours=None)
    )
    server._PRICES.update(at=0.0, prices=())
    _queued(est_seconds=3600)
    week = await server.plan_week()
    row = week["printers"]["testp"][0]
    assert row["start"] >= hour + 2 * 3600 and row["waits"].startswith("cheaper power")
    await server.plan_week()
    assert reads == ["sensor.price"]  # cached


async def test_a_restart_tap_needs_klipper_shut_down_and_nothing_printing(
    clean_queues, monkeypatch
):
    from print_warden import moonraker

    state, restarts = {"s": "ready"}, []

    async def klippy_state(base):
        return state["s"]

    async def firmware_restart(base):
        restarts.append(base)

    async def klippy_info(base):
        return state["s"], state.get("msg", "")

    async def followup(printer):
        pass

    monkeypatch.setattr(server, "_restart_followup", followup)
    monkeypatch.setattr(moonraker, "klippy_state", klippy_state)
    monkeypatch.setattr(moonraker, "klippy_info", klippy_info)
    monkeypatch.setattr(moonraker, "firmware_restart", firmware_restart)
    why = await server._handle_action("PRINT_WARDEN_RESTART_testp", {}, "phone tap")
    assert "not shut down" in why and restarts == []
    # a config error wants an edit, not a restart
    state.update(s="error", msg='Unknown option. Then use the "RESTART" command')
    why = await server._handle_action("PRINT_WARDEN_RESTART_testp", {}, "phone tap")
    assert "not shut down" in why and restarts == []
    state["s"] = "shutdown"
    assert (
        await server._handle_action("PRINT_WARDEN_RESTART_testp", {}, "phone tap")
        is None
    )
    assert len(restarts) == 1
    _printing_on("testp", "warden/p.gcode")
    why = await server._handle_action("PRINT_WARDEN_RESTART_testp", {}, "phone tap")
    assert "is printing" in why and len(restarts) == 1


MCU_STILL_DOWN = (
    "Can not update MCU 'mcu' config as it is shutdown\nOnce the underlying issue is corrected, use the\n"
    '"FIRMWARE_RESTART" command to reset the firmware, reload the\nconfig, and restart the host software.'
)


async def test_a_restart_that_fails_says_why_and_offers_one_more(
    clean_queues, monkeypatch
):
    from print_warden import moonraker

    replies, restarts, prompts, alerts = [], [], [], []

    async def klippy_info(base):
        return replies.pop(0) if len(replies) > 1 else replies[0]

    async def firmware_restart(base):
        restarts.append(base)

    async def notify(title, message, actions, image=None, tag=None, **kw):
        prompts.append((title, message, [a for a, _ in actions], tag))
        return True

    async def alert(printer, severity, title, message, url=None):
        alerts.append((severity, title))
        return True

    monkeypatch.setattr(moonraker, "klippy_info", klippy_info)
    monkeypatch.setattr(moonraker, "firmware_restart", firmware_restart)
    monkeypatch.setattr(server.HA, "notify_actionable", notify)
    monkeypatch.setattr(server.HA, "alert", alert)
    monkeypatch.setattr(server, "RESTART_POLL_S", 0.001)
    monkeypatch.setattr(server, "RESTART_WAIT_S", 0.2)

    async def tap():
        assert (
            await server._handle_action("PRINT_WARDEN_RESTART_testp", {}, "phone tap")
            is None
        )
        await asyncio.gather(*server._RESTARTS)

    # the board is still shut down: one restart per tap, then the button again
    replies[:] = [("shutdown", "x"), ("startup", ""), ("error", MCU_STILL_DOWN)]
    await tap()
    assert len(restarts) == 1 and alerts == []
    title, message, actions, tag = prompts[0]
    assert "did not bring Klipper back" in title and "second one resets it" in message
    assert actions == ["PRINT_WARDEN_RESTART_testp"]
    assert tag == "print_warden_restart_testp"
    ev = server.STORE.query("testp", limit=1)[0]
    assert ev["kind"] == "firmware_restart_failed" and ev["data"]["klippy"] == "error"
    # the second tap is accepted in the error state and brings it back
    replies[:] = [("error", MCU_STILL_DOWN), ("error", MCU_STILL_DOWN), ("ready", "")]
    await tap()
    assert len(restarts) == 2 and len(prompts) == 1
    assert alerts == [("info", "testp: Klipper is ready")]
    # nothing another restart would fix: no button
    replies[:] = [("shutdown", "x"), ("disconnected", "")]
    await tap()
    assert len(prompts) == 1 and alerts[-1][0] == "warning"


def test_a_failed_restart_keeps_the_restart_button_and_the_min_temp(clean_queues):
    from print_warden.events import Event

    w = _ready_printer("testp")
    try:
        w.mr.state["webhooks"] = {"state": "error", "state_message": MCU_STILL_DOWN}
        now = time.time()
        msg = "Sensor 'extruder' temperature 4.174 not in range 5.000:250.000"
        server.STORE.add(Event("testp", "klippy_shutdown", "warning", msg, {}, ts=now))
        assert server._restartable("testp")
        assert server._shutdown_min_temp("testp", now + 1) == 5.0
        w.mr.state["webhooks"]["state_message"] = "Unknown option in printer.cfg"
        assert not server._restartable("testp")
    finally:
        _ready_printer("testp")
        server.STORE.add(Event("testp", "klippy_ready", "info", "Klipper ready"))


async def test_finish_times_include_the_printers_prep(clean_queues, monkeypatch):
    monkeypatch.setattr(server, "_prep_s", lambda n: 600.0)
    monkeypatch.setattr(server, "_correction", lambda n: 1.0)
    _ready_printer("testp")
    job = _queued(est_seconds=660)
    pub = server._job_public(job)
    assert pub["est_human"] == "0h 11m + 0h 10m prep"
    assert pub["est_corrected_seconds"] == 660 and pub["est_prep_seconds"] == 600
    assert server._eta_free_s("testp") == 1260
    row = (await server._week_plan(time.time()))["testp"][0]
    assert row["finish"] - row["start"] == 1260
    assert server._total_est({"printer": "testp", "est_seconds": None}) == 0
    # heating: what is left of the prep still counts; printing: it is over
    server.JOBS.transition(job["id"], "printing", started_at=time.time() - 240)
    w = _ready_printer("testp", state="printing")
    assert server._print_left_s("testp") == pytest.approx(660 + 360, abs=2)
    w.mr.state["print_stats"]["print_duration"] = 60
    assert server._print_left_s("testp") == pytest.approx(600, abs=2)
    _ready_printer("testp")


async def test_a_printer_powered_off_at_idle_is_not_down(clean_queues, monkeypatch):
    import dataclasses

    from print_warden import moonraker, status
    from print_warden.events import Event
    from print_warden.watcher import PrinterWatcher

    plug, prompts, alerts, cleared = {"s": "off"}, [], [], []

    async def power(base, device, action=None):
        if isinstance(plug["s"], Exception):
            raise plug["s"]
        return plug["s"]

    async def calm(self):
        return False

    async def notify(title, message, actions, image=None, tag=None, **kw):
        prompts.append(title)
        return True

    async def alert(printer, severity, title, message, url=None):
        alerts.append(title)
        return True

    async def clear(tag):
        cleared.append(tag)

    w = _ready_printer("testp")
    _ready_printer("testq")
    monkeypatch.setattr(w, "p", dataclasses.replace(w.p, power_device="printer"))
    monkeypatch.setattr(moonraker, "power", power)
    monkeypatch.setattr(PrinterWatcher, "quiet", calm)
    monkeypatch.setattr(server.HA, "notify_actionable", notify)
    monkeypatch.setattr(server.HA, "alert", alert)
    monkeypatch.setattr(server.HA, "clear_notification", clear)
    keys = ("down_nudge", "down_seen", "off_seen", "plug_bad", "plug_told")
    for k in keys:
        server.JOBS.kv_delete(f"{k}:testp")
    t0, h = time.time(), 3600
    server.STORE.add(Event("testp", "klippy_shutdown", "critical", "x", {}, ts=t0))
    w.mr.state["webhooks"] = {"state": "error", "state_message": MCU_STILL_DOWN}
    try:
        # off: no reminder, not down, no button, said plainly on the page
        assert await server.down_nudges(t0 + 48 * h) == 0
        assert cleared == ["print_warden_restart_testp"]
        assert server._down_since("testp", t0 + 48 * h) is None
        page = status.render(await server.status_data())
        assert "Powered off (normal when idle)" in page and "Down for" not in page
        assert "Klipper error" not in page
        # power is back and Klipper is not: down, counted from when it last had no power
        plug["s"] = "on"
        assert await server.down_nudges(t0 + 49 * h) == 0
        assert await server.down_nudges(t0 + 61 * h) == 1
        assert prompts == ["testp: Klipper down for 13 h"]
        # a plug with no reading is its own problem, raised once, instead of the reminder
        plug["s"] = "init"
        assert await server.down_nudges(t0 + 90 * h) == 0
        assert await server.down_nudges(t0 + 91 * h) == 1
        assert alerts == ["testp: can't read its power plug"]
        assert await server.down_nudges(t0 + 140 * h) == 0 and len(prompts) == 1
        w.mains_at = 0
        assert "read its power plug" in status.render(await server.status_data())
        # Moonraker not answering says nothing about the plug
        plug["s"] = httpx.ConnectError("gone")
        await server._read_mains()
        assert w.mains is None and server.JOBS.kv_get("plug_told:testp")
        plug["s"] = "off"
        await server.down_nudges(t0 + 141 * h)
        assert server.JOBS.kv_get("plug_told:testp") is None
        # a print that lost its power is not idle
        _printing_on("testp", "warden/p.gcode")
        w.mr.state["webhooks"] = {"state": "shutdown"}
        assert not server._powered_off("testp")
    finally:
        w.mains = None
        for k in keys:
            server.JOBS.kv_delete(f"{k}:testp")
        _ready_printer("testp")
        server.STORE.add(Event("testp", "klippy_ready", "info", "Klipper ready"))


async def test_a_restart_with_the_power_off_explains_itself(monkeypatch):
    from print_warden import moonraker

    prompts, alerts = [], []

    async def klippy_info(base):
        return "error", MCU_STILL_DOWN

    async def read_mains(max_age_s=0):
        return "off"

    async def notify(*a, **kw):
        prompts.append(a)

    async def alert(printer, severity, title, message, url=None):
        alerts.append(title)

    monkeypatch.setattr(moonraker, "klippy_info", klippy_info)
    monkeypatch.setattr(server.WATCHERS["testp"], "read_mains", read_mains)
    monkeypatch.setattr(server.HA, "notify_actionable", notify)
    monkeypatch.setattr(server.HA, "alert", alert)
    monkeypatch.setattr(server, "RESTART_POLL_S", 0.001)
    await server._restart_followup("testp")
    assert prompts == [] and alerts == ["testp is powered off"]


async def test_no_mcp_tool_can_restart_firmware():
    names = [t.name for t in await server.mcp.list_tools()]
    assert not [n for n in names if "restart" in n or "firmware" in n]


async def test_an_unlabelled_print_gets_one_follow_up(monkeypatch):
    from print_warden import outcome
    from print_warden.watcher import PrinterWatcher

    prompts = []

    async def notify(title, message, actions, image=None, tag=None, **kw):
        prompts.append((title, [a for a, _ in actions], tag))
        return True

    async def calm(self):
        return False

    monkeypatch.setattr(server.HA, "notify_actionable", notify)
    monkeypatch.setattr(PrinterWatcher, "quiet", calm)
    now = time.time() + 30 * 86400  # clear of other tests' jobs
    j = server.JOBS.create(printer="testp", name="followme")
    server.JOBS.transition(j["id"], "staged")
    server.JOBS.transition(j["id"], "printing")
    server.JOBS.transition(j["id"], "done", finished_at=now - 13 * 3600)
    monkeypatch.setattr(
        server.JOBS, "since", lambda ts, printer=None: [server.JOBS.get(j["id"])]
    )
    assert await server.outcome_followups(now) == 1
    title, actions, tag = prompts[-1]
    assert title == "Still unlabelled: followme" and tag == outcome.tag(j["id"])
    assert actions[0] == f"PRINT_WARDEN_OUTCOME_{j['id']}:good"
    assert await server.outcome_followups(now + 3600) == 0  # asked once only


def test_due_followups_window():
    from print_warden import outcome

    now = 1_000_000.0
    base = {"state": "done", "outcome": None, "calibration": None}
    jobs = [
        {**base, "id": "fresh", "finished_at": now - 3600},
        {**base, "id": "due", "finished_at": now - 13 * 3600},
        {**base, "id": "old", "finished_at": now - 72 * 3600},
        {**base, "id": "labelled", "finished_at": now - 13 * 3600, "outcome": "good"},
        {
            **base,
            "id": "tower",
            "finished_at": now - 13 * 3600,
            "calibration": {"kind": "temp"},
        },
        {**base, "id": "asked", "finished_at": now - 13 * 3600},
    ]
    assert [j["id"] for j in outcome.due_followups(jobs, {"asked"}, now)] == ["due"]


async def test_a_forgotten_bed_and_an_old_job_are_asked_about(
    phone, clean_queues, monkeypatch
):
    from print_warden.watcher import PrinterWatcher

    async def calm(self):
        return False

    monkeypatch.setattr(PrinterWatcher, "quiet", calm)
    _ready_printer("testp")
    j = server.JOBS.create(
        printer="testp", name="waiting", material="PLA", remote_name="warden/w.gcode"
    )
    server.JOBS.transition(j["id"], "staged")
    server.BED.set_state("testp", "occupied", "print_complete")
    for k in ("bed_nudge:testp", f"stale_asked:{j['id']}"):
        server.JOBS.kv_delete(k)
    now = time.time() + 8 * 86400
    assert await server.queue_nudges(now) == 2
    assert phone[-2:] == ["print_warden_bed_testp", f"print_warden_stale_{j['id']}"]
    assert (
        await server.queue_nudges(now + 3600) == 0
    )  # once a day, and the job once only
    assert await server.queue_nudges(now + 25 * 3600) == 1


async def test_a_bed_nobody_marked_is_asked_about_once(
    phone, clean_queues, monkeypatch
):
    from print_warden.watcher import PrinterWatcher

    async def calm(self):
        return False

    monkeypatch.setattr(PrinterWatcher, "quiet", calm)
    _ready_printer("testp")
    _ready_printer("testq")
    real = server.BED.state
    monkeypatch.setattr(
        server.BED,
        "state",
        lambda n: (
            {"state": "unknown", "since": None, "note": None}
            if n == "testq"
            else real(n)
        ),
    )
    server.JOBS.kv_delete("bed_unknown_asked:testq")
    assert await server.queue_nudges() == 1
    assert phone[-1] == "print_warden_bed_testq"
    assert await server.queue_nudges() == 0


async def test_a_printer_left_down_is_raised_daily_and_a_warm_room_offers_the_restart(
    clean_queues, monkeypatch
):
    from print_warden.events import Event
    from print_warden.watcher import PrinterWatcher

    async def calm(self):
        return False

    prompts, alerts = [], []

    async def notify(title, message, actions, image=None, tag=None, **kw):
        prompts.append((title, tag))
        return True

    async def alert(printer, severity, title, message, url=None):
        alerts.append((printer, title))
        return True

    monkeypatch.setattr(PrinterWatcher, "quiet", calm)
    monkeypatch.setattr(server.HA, "notify_actionable", notify)
    monkeypatch.setattr(server.HA, "alert", alert)
    msg = "MCU 'mcu' shutdown: ADC out of range\nSensor 'extruder' temperature 4.174 not in range 5.000:250.000"
    t0 = time.time()
    w, q = server.WATCHERS["testp"], server.WATCHERS["testq"]
    for n in ("testp", "testq"):
        server.STORE.add(Event(n, "klippy_ready", "info", "Klipper ready", ts=t0 - 1))
        for k in ("down_nudge", "warm_asked", "down_seen"):
            server.JOBS.kv_delete(f"{k}:{n}")
    server.STORE.add(
        Event("testp", "klippy_shutdown", "warning", msg, {"cause": "cold_room"}, ts=t0)
    )
    server.STORE.add(Event("testq", "moonraker_unreachable", "warning", "gone", ts=t0))
    w.mr.connected, q.mr.connected = True, False
    w.mr.state = {"webhooks": {"state": "shutdown", "state_message": msg}}
    room = {"c": 2.0}

    async def room_c():
        return room["c"]

    monkeypatch.setattr(w, "room_c", room_c)
    try:
        h = 3600
        assert server._down_since("testp", t0 + h) == t0
        assert await server.down_nudges(t0 + h) == 0  # not 12 h yet
        assert await server.down_nudges(t0 + 13 * h) == 2
        assert prompts[-1] == (
            "testp: Klipper down for 13 h",
            "print_warden_restart_testp",
        )
        assert alerts[-1] == (
            "testq",
            "testq: Klipper down for 13 h",
        )  # unreachable: no button
        assert await server.down_nudges(t0 + 14 * h) == 0  # once a day
        room["c"] = 9.0
        assert await server.down_nudges(t0 + 15 * h) == 1
        assert prompts[-1] == (
            "testp: the room is warm now",
            "print_warden_restart_testp",
        )
        assert await server.down_nudges(t0 + 16 * h) == 0  # asked once per shutdown
        assert await server.down_nudges(t0 + 40 * h) == 2
        assert prompts[-1][0] == "testp: Klipper down for 40 h"
    finally:
        _ready_printer("testp")
        _ready_printer("testq")
        for n in ("testp", "testq"):
            server.STORE.add(Event(n, "klippy_ready", "info", "Klipper ready"))
    assert server._down_since("testp", time.time()) is None


def test_sign_off_cubes_stay_out_of_the_failure_stats(clean_queues):
    before = {r["quality"]: r for r in server.printer_stats(days=1)["by_quality"]}
    j = server.JOBS.create(
        printer="testp", name="validate_cube_testp", material="PLA", quality="signoffq"
    )
    server.JOBS.transition(j["id"], "staged")
    server.JOBS.transition(j["id"], "printing")
    server.JOBS.transition(
        j["id"], "failed", error="cancelled while the warden was away (history)"
    )
    after = {r["quality"]: r for r in server.printer_stats(days=1)["by_quality"]}
    assert "signoffq" not in after and before.keys() == after.keys()


async def test_the_version_from_chat_and_a_weekly_nudge(monkeypatch):
    from print_warden import __version__, upkeep_checks

    alerts = []

    async def alert(printer, severity, title, message, url=None):
        alerts.append(title)
        return True

    async def latest(c, now=None):
        return "v99.0.0"

    import dataclasses

    monkeypatch.setattr(
        server, "CFG", dataclasses.replace(server.CFG, update_check=True)
    )
    monkeypatch.setattr(server.HA, "alert", alert)
    monkeypatch.setattr(upkeep_checks, "latest_release", latest)

    async def notes(c, tag, running):
        return [{"version": "99.0.0", "notes": "read this"}]

    monkeypatch.setattr(upkeep_checks, "upgrade_notes", notes)
    v = await server.warden_version()
    assert v["upgrade_notes"] == [{"version": "99.0.0", "notes": "read this"}]
    assert (
        v["version"] == __version__
        and v["latest"] == "v99.0.0"
        and v["update_available"]
    )
    server.JOBS.kv_delete("version_nag")
    assert await server.version_tick(1000.0) and alerts == [
        "print-warden v99.0.0 is out"
    ]
    assert not await server.version_tick(1000.0 + 3600)  # once a week
    assert await server.version_tick(1000.0 + 8 * 86400)

    async def current(c, now=None):
        return f"v{__version__}"

    monkeypatch.setattr(upkeep_checks, "latest_release", current)
    server.JOBS.kv_delete("version_nag")
    assert not await server.version_tick(1000.0)
    assert not (await server.warden_version())["update_available"]


async def test_config_history_and_diff_tools(tmp_path, monkeypatch):
    from print_warden.config_history import ConfigStore

    store = ConfigStore(tmp_path / "config.db")
    monkeypatch.setattr(server, "CONFIGS", store)
    out = await server.config_history("testp")
    assert out["versions"] == [] and out["note"]
    store.add("testp", "printer.cfg", 100.0, 1.0, "[fan]\npin: PA1\n")
    v2 = store.add("testp", "printer.cfg", 200.0, 2.0, "[fan]\npin: PA2\n")
    out = await server.config_history("testp")
    assert out["files"] == ["printer.cfg"] and out["note"] is None
    assert [(v["version"], v["change"]) for v in out["versions"]] == [
        (v2, "changed"),
        (v2 - 1, "first seen"),
    ]
    d = await server.config_diff("testp", v2)
    assert "-pin: PA1" in d["diff"] and "+pin: PA2" in d["diff"]
    assert d["previous"] == v2 - 1
    with pytest.raises(ValueError):
        await server.config_diff("testp", 999)
