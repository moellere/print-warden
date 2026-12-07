# ruff: noqa: F811  (pytest fixtures imported from test_server are parameters here)
import dataclasses
import json
import re
import time

import pytest
from starlette.testclient import TestClient

from print_warden import inbox, server, signin
from tests.test_server import _staged, clean_queues, ready  # noqa: F401 (fixtures)

PASSWORD = "op-pass"


class Kv:
    def __init__(self):
        self.d = {}

    def kv_get(self, k, default=None):
        return self.d.get(k, default)

    def kv_set(self, k, v):
        self.d[k] = v

    def kv_delete(self, k):
        return self.d.pop(k, None) is not None

    def kv_prefix(self, prefix):
        return {k: v for k, v in sorted(self.d.items()) if k.startswith(prefix)}


def test_the_cookie_is_bound_to_the_password_and_expires():
    v = signin.cookie_value(PASSWORD, now=1000, days=1)
    assert signin.cookie_ok(v, PASSWORD, now=1000 + 3600)
    assert not signin.cookie_ok(v, PASSWORD, now=1000 + 2 * 86400)
    assert not signin.cookie_ok(v, "another", now=1000)
    assert not signin.cookie_ok(v[:-1] + "0", PASSWORD, now=1000)
    assert not signin.cookie_ok(v, None) and not signin.cookie_ok(None, PASSWORD)
    assert signin.password_ok(PASSWORD, PASSWORD)
    assert not signin.password_ok("", None) and not signin.password_ok("x", PASSWORD)


def test_the_limiter_and_the_next_page():
    lim = signin.Limiter()
    for i in range(signin.MAX_FAILS):
        assert lim.locked(now=100 + i) == 0
        lim.failed(now=100 + i)
    assert lim.locked(now=110) > 0
    assert lim.locked(now=100 + signin.LOCK_S + 1) == 0
    assert signin.safe_next("/status") == "/status"
    for bad in ("https://evil.example", "//evil.example", "/\\evil", None, ""):
        assert signin.safe_next(bad) == "/inbox"


def test_prompts_are_kept_by_tag_until_answered_or_old():
    kv = Kv()
    inbox.record(
        kv,
        "a",
        "Start?",
        "m",
        [("PRINT_WARDEN_START_1", "Start"), ("PRINT_WARDEN_SKIP_1", "Skip")],
        now=10,
    )
    inbox.record(
        kv, "a", "Start?", "newer", [("PRINT_WARDEN_START_1", "Start")], now=20
    )
    inbox.record(kv, "b", "Bed?", "m", [("PRINT_WARDEN_BEDCLEAR_p", "Cleared")], now=30)
    inbox.record(kv, "old", "x", "m", [("PRINT_WARDEN_X_1", "X")], now=0)
    got = inbox.open_prompts(kv, now=inbox.MAX_AGE_S + 5)
    assert [p["tag"] for p in got] == ["b", "a"] and got[1]["message"] == "newer"
    assert "prompt:old" not in kv.d
    assert [p["tag"] for p in inbox.answered(kv, "PRINT_WARDEN_START_1")] == ["a"]
    assert inbox.answered(kv, "PRINT_WARDEN_START_1") == []
    inbox.clear(kv, "b")
    assert inbox.open_prompts(kv) == []


def test_the_page_escapes_and_asks_for_typed_replies():
    page = inbox.render(
        "",
        [{"tag": "t", "title": "<b>", "message": "m", "at": time.time(),
          "actions": [["PRINT_WARDEN_VALIDATE_x:0", "Pass"], ["PRINT_WARDEN_VALIDATE_x:1", "Fail", "textInput"]]}],
        "c",
    )  # fmt: skip
    assert "&lt;b&gt;" in page and "<b>" not in page
    assert 'value="PRINT_WARDEN_VALIDATE_x:0">Pass</button>' in page
    assert '<input name="reply" required' in page


@pytest.fixture
def op(monkeypatch):
    monkeypatch.setattr(
        server, "CFG", dataclasses.replace(server.CFG, operator_password=PASSWORD)
    )
    monkeypatch.setattr(server.asgi, "password", PASSWORD)
    monkeypatch.setitem(server.nav._SETTINGS, "inbox", True)
    for k in server.JOBS.kv_prefix(inbox.KEY):
        server.JOBS.kv_delete(k)
    server.SIGNIN_LIMIT.reset()
    yield TestClient(server.asgi, follow_redirects=False)
    server.SIGNIN_LIMIT.reset()


def _csrf(page):
    return re.search(r'name="csrf" value="([0-9a-f]+)"', page)[1]


def _sign_in(c):
    form = c.get("/signin?next=/inbox").text
    r = c.post(
        "/signin", data={"csrf": _csrf(form), "next": "/inbox", "password": PASSWORD}
    )
    assert r.status_code == 303 and r.headers["location"] == "/inbox"
    return _csrf(c.get("/inbox").text)


def test_the_token_alone_answers_nothing(op, clean_queues, ready):
    j = server.JOBS.transition(
        _staged()["id"], "awaiting_approval", approval_requested_at=time.time()
    )
    inbox.record(server.JOBS, f"print_warden_{j['id']}", "Start print?", "m",
                 [(f"PRINT_WARDEN_START_{j['id']}", "Start")])  # fmt: skip
    r = op.get("/inbox?token=test-token")
    assert r.status_code == 303 and r.headers["location"] == "/signin?next=/inbox"
    csrf = server.stage.csrf_token(server.CFG.api_token)
    r = op.post("/inbox?token=test-token", data={"csrf": csrf, "action": f"PRINT_WARDEN_START_{j['id']}"},
                headers={"authorization": "Bearer test-token"})  # fmt: skip
    assert r.status_code == 403
    assert server.JOBS.get(j["id"])["state"] == "awaiting_approval" and ready == []


def test_a_start_from_the_inbox_is_a_tap(op, clean_queues, ready):
    j = server.JOBS.transition(
        _staged()["id"], "awaiting_approval", approval_requested_at=time.time()
    )
    start = f"PRINT_WARDEN_START_{j['id']}"
    inbox.record(server.JOBS, f"print_warden_{j['id']}", "Start print?", "part on testp",
                 [(start, "Start"), (f"PRINT_WARDEN_SKIP_{j['id']}", "Skip")])  # fmt: skip
    csrf = _sign_in(op)
    page = op.get("/inbox").text
    assert f'value="{start}">Start</button>' in page
    assert ">Inbox (1)</a>" in op.get("/status").text
    r = op.post("/inbox", data={"csrf": csrf, "action": start})
    assert r.status_code == 200 and "Done." in r.text
    job = server.JOBS.get(j["id"])
    assert job["authorized_by"] == "the web inbox" and ready == ["warden/p.gcode"]
    assert "Nothing is waiting" in op.get("/inbox").text
    again = op.post("/inbox", data={"csrf": csrf, "action": start})
    assert again.status_code == 409 and "already answered" in again.text
    assert len(ready) == 1


def test_an_expired_or_lost_offer_can_be_sent_again(
    op, clean_queues, ready, monkeypatch
):
    old = server.JOBS.transition(
        _staged()["id"], "awaiting_approval", approval_requested_at=time.time() - 7200
    )
    inbox.record(server.JOBS, f"print_warden_{old['id']}", "Start print?", "m",
                 [(f"PRINT_WARDEN_START_{old['id']}", "Start")])  # fmt: skip
    lost = server.JOBS.transition(
        _staged()["id"], "awaiting_approval", approval_requested_at=time.time()
    )
    csrf = _sign_in(op)
    page = op.get("/inbox").text
    assert (
        f"PRINT_WARDEN_START_{old['id']}" not in page and "This offer expired" in page
    )
    assert f'value="PRINT_WARDEN_REOFFER_{lost["id"]}">Offer again' in page
    assert (
        op.post(
            "/inbox", data={"csrf": csrf, "action": f"PRINT_WARDEN_START_{old['id']}"}
        ).status_code
        == 409
    )
    offered = []

    async def request_start(job_id):
        offered.append(job_id)
        return {}

    monkeypatch.setattr(server, "request_start", request_start)
    r = op.post(
        "/inbox", data={"csrf": csrf, "action": f"PRINT_WARDEN_REOFFER_{old['id']}"}
    )
    assert r.status_code == 200 and offered == [old["id"]] and ready == []


def test_a_typed_reply_and_the_prompt_hooks(op):
    async def go():
        await server.HA.notify_actionable(
            "Row 4?", "Start by tap",
            [("PRINT_WARDEN_VALIDATE_s1:0", "Pass"), ("PRINT_WARDEN_VALIDATE_s1:1", "Fail", "textInput")],
            tag="print_warden_validate_s1",
        )  # fmt: skip

    import asyncio

    asyncio.run(go())
    server.JOBS.kv_set("operator_prompt:s1", json.dumps({"choices": ["Pass", "Fail"]}))
    csrf = _sign_in(op)
    assert "Row 4?" in op.get("/inbox").text
    r = op.post(
        "/inbox",
        data={
            "csrf": csrf,
            "action": "PRINT_WARDEN_VALIDATE_s1:1",
            "reply": "no tap arrived",
        },
    )
    assert r.status_code == 200
    got = json.loads(server.JOBS.kv_get("operator_answer:s1"))
    assert (got["choice"], got["note"]) == ("Fail", "no tap arrived")
    assert server.JOBS.kv_prefix(inbox.KEY) == {}
    asyncio.run(go())
    asyncio.run(server.HA.clear_notification("print_warden_validate_s1"))
    assert server.JOBS.kv_prefix(inbox.KEY) == {}


def test_pages_take_the_sign_in_and_send_strangers_to_it(op):
    r = op.get("/status")
    assert r.status_code == 303 and r.headers["location"] == "/signin?next=/status"
    assert op.post("/mcp", json={}).status_code == 401
    form = _csrf(op.get("/signin").text)
    for _ in range(signin.MAX_FAILS):
        assert (
            op.post("/signin", data={"csrf": form, "password": "wrong"}).status_code
            == 401
        )
    assert (
        op.post("/signin", data={"csrf": form, "password": PASSWORD}).status_code == 429
    )
    server.SIGNIN_LIMIT.reset()
    csrf = _sign_in(op)
    assert op.get("/status").status_code == 200 and op.get("/stage").status_code == 200
    assert op.post("/mcp", json={}).status_code == 401
    assert op.post("/signout", data={"csrf": csrf}).status_code == 303
    assert op.get("/status").status_code == 303


def test_sign_in_is_off_without_a_password(client):
    page = client.get("/signin").text
    assert "PRINT_WARDEN_OPERATOR_PASSWORD" in page and 'type="password"' not in page
    assert client.get("/inbox", follow_redirects=False).status_code == 303
    assert client.get("/status").status_code == 401


@pytest.fixture
def client():
    return TestClient(server.asgi)


def test_a_prompt_whose_job_moved_on_is_withdrawn(op, clean_queues, monkeypatch):
    j = server.JOBS.transition(_staged()["id"], "printing")
    tag = f"print_warden_fl_{j['id']}"
    inbox.record(server.JOBS, tag, "First layers", "m",
                 [(f"PRINT_WARDEN_FIRSTLAYER_{j['id']}", "Looks good"), (f"PRINT_WARDEN_CANCEL_{j['id']}", "Cancel")])  # fmt: skip
    withdrawn = []

    async def clear(t):
        withdrawn.append(t)
        return True

    monkeypatch.setattr(server.HA, "clear_notification", clear)
    _sign_in(op)
    assert "First layers" in op.get("/inbox").text
    server.JOBS.transition(j["id"], "done")
    assert "Nothing is waiting" in op.get("/inbox").text
    assert withdrawn == [tag] and server.JOBS.kv_prefix(inbox.KEY) == {}


async def test_a_notification_body_opens_the_inbox(monkeypatch):
    from print_warden.config import HomeAssistant
    from print_warden.ha import HAClient

    ha = HAClient(
        HomeAssistant(
            url="http://ha", token=None, webhook_id="w", notify_service="notify.phone"
        )
    )
    posted = []

    async def post(url, json):
        posted.append(json)
        return type("R", (), {"status_code": 200})()

    monkeypatch.setattr(ha._c, "post", post)
    await ha.notify_actionable("t", "m", [("A", "a")], image="http://img")
    assert posted[-1]["data"]["clickAction"] == "http://img"
    ha.inbox_url = "http://warden/inbox"
    await ha.notify_actionable("t", "m", [("A", "a")], image="http://img")
    assert posted[-1]["data"]["clickAction"] == "http://warden/inbox"
    await ha.notify_actionable("t", "m", [("A", "a")], click_url="http://x")
    assert posted[-1]["data"]["clickAction"] == "http://x"


def _tap(action, via="phone tap"):
    import asyncio

    return asyncio.run(server._on_ha_action(action, {}, via))


def _undo_id(page, choice):
    m = re.search(
        rf"<b>{choice}</b>.*?name=\"undo\" value=\"([0-9.]+)\"", page, re.DOTALL
    )
    return m[1] if m else None


def test_a_mistaken_skip_is_undone(op, clean_queues, ready):
    j = server.JOBS.transition(
        _staged()["id"], "awaiting_approval", approval_requested_at=time.time()
    )
    inbox.record(server.JOBS, f"print_warden_{j['id']}", "Start print?", "m",
                 [(f"PRINT_WARDEN_START_{j['id']}", "Start"), (f"PRINT_WARDEN_SKIP_{j['id']}", "Skip")])  # fmt: skip
    _tap(f"PRINT_WARDEN_SKIP_{j['id']}")
    assert server.JOBS.get(j["id"])["state"] == "skipped"
    csrf = _sign_in(op)
    page = op.get("/inbox").text
    assert "Recent" in page and "phone tap" in page
    uid = _undo_id(page, "Skip")
    r = op.post("/inbox", data={"csrf": csrf, "undo": uid})
    assert r.status_code == 200 and "Undone: Skip." in r.text
    job = server.JOBS.get(j["id"])
    assert job["state"] == "awaiting_approval"  # offered by hand, so offered again
    assert any("undo: Skip reversed (the web inbox)" in e["note"] for e in job["log"])
    assert op.post("/inbox", data={"csrf": csrf, "undo": uid}).status_code == 409
    assert "undone" in op.get("/inbox").text


def test_a_label_is_undone_and_asked_again(op, clean_queues):
    j = server.JOBS.transition(
        server.JOBS.transition(_staged()["id"], "printing")["id"], "done"
    )
    _tap(f"PRINT_WARDEN_OUTCOME_{j['id']}:good")
    assert server.JOBS.get(j["id"])["outcome"] == "good"
    csrf = _sign_in(op)
    uid = _undo_id(op.get("/inbox").text, "Good")
    assert op.post("/inbox", data={"csrf": csrf, "undo": uid}).status_code == 200
    job = server.JOBS.get(j["id"])
    assert job["outcome"] is None and job["outcome_by"] is None
    assert f'value="PRINT_WARDEN_OUTCOME_{j["id"]}:good">Good' in op.get("/inbox").text


def test_bed_cleared_is_undone_and_its_offer_withdrawn(
    op, clean_queues, ready, monkeypatch
):
    from tests.test_server import _queued

    async def post(url, json):
        return type("R", (), {"status_code": 200})()

    monkeypatch.setattr(
        server.HA,
        "cfg",
        dataclasses.replace(server.HA.cfg, notify_service="notify.phone"),
    )
    monkeypatch.setattr(server.HA._c, "post", post)
    server.BED.set_state("testp", "occupied", "test")
    q = _queued(est_seconds=600)
    _tap("PRINT_WARDEN_BEDCLEAR_testp")
    assert server.BED.state("testp")["state"] == "clear"
    assert server.JOBS.get(q["id"])["state"] == "awaiting_approval"
    csrf = _sign_in(op)
    uid = _undo_id(op.get("/inbox").text, "Bed cleared")
    assert op.post("/inbox", data={"csrf": csrf, "undo": uid}).status_code == 200
    assert server.BED.state("testp")["state"] == "occupied"
    assert server.JOBS.get(q["id"])["state"] == "staged"
    page = op.get("/inbox").text
    assert (
        "Clear the bed on testp" in page and f"PRINT_WARDEN_START_{q['id']}" not in page
    )


def test_a_start_cannot_be_undone(op, clean_queues, ready):
    j = server.JOBS.transition(
        _staged()["id"], "awaiting_approval", approval_requested_at=time.time()
    )
    _tap(f"PRINT_WARDEN_START_{j['id']}")
    _sign_in(op)
    page = op.get("/inbox").text
    assert "can&#x27;t be undone" in page and 'name="undo"' not in page


def test_the_queue_is_managed_from_status_by_the_operator_only(op, clean_queues):
    from tests.test_server import _queued

    a, b, c = (_queued(name=n) for n in ("qa", "qb", "qc"))
    token_page = op.get("/status?token=test-token").text
    assert 'action="/queue"' not in token_page  # the token alone gets no queue buttons
    csrf = server.stage.csrf_token(server.CFG.api_token)
    assert (
        op.post(
            "/queue", data={"csrf": csrf, "action": "top", "job_id": c["id"]}
        ).status_code
        == 403
    )
    _sign_in(op)
    page = op.get("/status").text
    assert page.count('action="/queue"') == 3 and ">Offer now</button>" in page

    def order():
        return [j["name"] for j in server.JOBS.queue("testp")]

    assert order() == ["qa", "qb", "qc"]
    r = op.post("/queue", data={"csrf": csrf, "action": "top", "job_id": c["id"]})
    assert (
        r.status_code == 200
        and "moved to position 1" in r.text
        and order() == ["qc", "qa", "qb"]
    )
    op.post("/queue", data={"csrf": csrf, "action": "down", "job_id": c["id"]})
    assert order() == ["qa", "qc", "qb"]
    op.post("/queue", data={"csrf": csrf, "action": "up", "job_id": b["id"]})
    assert order() == ["qa", "qb", "qc"]
    r = op.post("/queue", data={"csrf": csrf, "action": "skip", "job_id": b["id"]})
    assert "Undo is under Recent" in r.text and order() == ["qa", "qc"]
    uid = _undo_id(op.get("/inbox").text, "Skip")
    assert op.post("/inbox", data={"csrf": csrf, "undo": uid}).status_code == 200
    assert "qb" in order() or server.JOBS.get(b["id"])["state"] == "awaiting_approval"
    r = op.post("/queue", data={"csrf": csrf, "action": "offer", "job_id": a["id"]})
    assert (
        r.status_code == 200
        and server.JOBS.get(a["id"])["state"] == "awaiting_approval"
    )
    stale = op.post("/queue", data={"csrf": csrf, "action": "up", "job_id": a["id"]})
    assert stale.status_code == 409 and "no longer queued" in stale.text


def test_history_labels_with_undo_and_reprints(
    op, clean_queues, ready, monkeypatch, tmp_path
):
    gcode = server.CFG.storage_dir / "jobs" / "testp" / "history-test" / "p.gcode"
    gcode.parent.mkdir(parents=True, exist_ok=True)
    gcode.write_text("G1 X1\n")
    j = server.JOBS.transition(
        server.JOBS.transition(_staged(gcode=str(gcode))["id"], "printing")["id"],
        "done",
    )
    assert "<h2>part" in op.get("/history?token=test-token").text
    csrf = server.stage.csrf_token(server.CFG.api_token)
    assert (
        op.post(
            "/history?token=test-token",
            data={"csrf": csrf, "action": "good", "job_id": j["id"]},
        ).status_code
        == 403
    )
    _sign_in(op)
    r = op.post(
        "/history", data={"csrf": csrf, "action": "adhesion", "job_id": j["id"]}
    )
    assert r.status_code == 200 and "labelled adhesion" in r.text
    job = server.JOBS.get(j["id"])
    assert (job["outcome"], job["outcome_reason"], job["outcome_by"]) == (
        "failed",
        "adhesion",
        "the history page",
    )
    uid = _undo_id(op.get("/inbox").text, "Failed: adhesion")
    assert op.post("/inbox", data={"csrf": csrf, "undo": uid}).status_code == 200
    assert server.JOBS.get(j["id"])["outcome"] is None
    uploaded = []

    async def upload(base, path, remote):
        uploaded.append(remote)

    monkeypatch.setattr(server.moonraker, "upload_gcode", upload)
    r = op.post("/history", data={"csrf": csrf, "action": "reprint", "job_id": j["id"]})
    assert (
        r.status_code == 200
        and "queued again on testp" in r.text
        and len(uploaded) == 1
    )
    assert ready == []  # a reprint never starts by itself


def test_chat_answers_are_in_recent_with_undo(op, clean_queues, ready):
    import asyncio

    j = server.JOBS.transition(
        server.JOBS.transition(_staged()["id"], "printing")["id"], "done"
    )
    server.label_print(
        j["id"], "failed", "operator in chat: 'that one failed, adhesion'", "adhesion"
    )
    server.BED.set_state("testp", "occupied", "test")
    asyncio.run(server.mark_bed_clear("testp", "operator in chat: 'bed is clear'"))
    s = server.JOBS.transition(
        _staged()["id"], "awaiting_approval", approval_requested_at=time.time()
    )
    asyncio.run(server.start_print(s["id"], "operator in chat: 'yes, start it'"))
    csrf = _sign_in(op)
    page = op.get("/inbox").text
    assert page.count("chat, just now") >= 3 and "that one failed, adhesion" in page
    assert "can&#x27;t be undone" in page  # the chat Start
    uid = _undo_id(page, "Failed: adhesion")
    assert op.post("/inbox", data={"csrf": csrf, "undo": uid}).status_code == 200
    assert server.JOBS.get(j["id"])["outcome"] is None
    uid = _undo_id(op.get("/inbox").text, "Bed cleared")
    assert (
        uid is None
    )  # a print has started since, so Bed cleared can no longer be undone


def test_a_refused_phone_tap_says_why(clean_queues, monkeypatch):
    import asyncio

    alerts = []

    async def alert(printer, severity, title, message, snapshot_url=None):
        alerts.append((title, message))
        return True

    monkeypatch.setattr(server.HA, "alert", alert)
    j = server.JOBS.transition(_staged()["id"], "skipped")
    why = asyncio.run(server._on_ha_action(f"PRINT_WARDEN_SKIP_{j['id']}", {}))
    assert "cannot move to skipped" in why and alerts == [("tap not applied", why)]


def test_a_queued_job_moves_to_the_other_printer(op, clean_queues, monkeypatch):
    from types import SimpleNamespace

    async def no_spool(printer, mat):
        return {}, None

    async def slice_stl(cfg, path, out, *a, **kw):
        g = out / "x.gcode"
        g.write_text(";x\n")
        return SimpleNamespace(gcode=g, preview=None, est_seconds=60, filament_g=1, filament_m=0.3,
                               layers=1, max_z=1, warnings=[], blockers=[], cached=False)  # fmt: skip

    uploaded = []

    async def upload(base, path, remote):
        uploaded.append(remote)

    monkeypatch.setattr(server, "_spool_temps", no_spool)
    monkeypatch.setattr(server.slicer, "slice_stl", slice_stl)
    monkeypatch.setattr(server.moonraker, "upload_gcode", upload)
    stl = server.CFG.storage_dir / "jobs" / "testp" / "move-test" / "part.stl"
    stl.parent.mkdir(parents=True, exist_ok=True)
    stl.write_text(
        "solid c\nfacet normal 0 0 1\nouter loop\nvertex 0 0 0\nvertex 20 0 0\n"
        "vertex 0 20 10\nendloop\nendfacet\nendsolid c\n"
    )
    for n in ("testp", "testq"):
        server.JOBS.kv_set(f"loaded_material:{n}", "PLA")
    old = server.JOBS.transition(
        server.JOBS.create(printer="testp", name="part", material="PLA", quality="standard",
                           remote_name="warden/p.gcode", stl=str(stl), offer=False)["id"],
        "staged",
    )  # fmt: skip
    assert server._move_targets(old) == ["testq"]
    server.JOBS.kv_set("loaded_material:testq", "PETG")
    assert server._move_targets(old) == []  # the wrong material is loaded there
    server.JOBS.kv_set("loaded_material:testq", "PLA")
    csrf = _sign_in(op)
    assert ">Move to testq</button>" in op.get("/status").text
    r = op.post(
        "/queue",
        data={"csrf": csrf, "action": "move", "to": "testq", "job_id": old["id"]},
    )
    assert r.status_code == 200 and "sliced for testq and queued there" in r.text, (
        r.text
    )
    assert server.JOBS.get(old["id"])["state"] == "skipped"
    new = server.JOBS.queue("testq")[-1]
    assert (new["name"], new["material"], new["printer"]) == (
        "part",
        "PLA",
        "testq",
    ) and len(uploaded) == 1
    assert any("moved from testp" in e["note"] for e in new["log"])
    assert "Moved to testq" in op.get("/inbox").text  # Undo brings the old job back
    bad = op.post(
        "/queue",
        data={"csrf": csrf, "action": "move", "to": "nope", "job_id": new["id"]},
    )
    assert bad.status_code == 409


@pytest.fixture
def signoff_file():
    path = server.CFG.storage_dir / "validation.json"
    path.unlink(missing_ok=True)
    server.SIGNOFF["run"] = None
    yield path
    path.unlink(missing_ok=True)
    server.SIGNOFF["run"] = None


def test_the_sign_off_page_reads_with_the_token_and_acts_signed_in(
    op, signoff_file, monkeypatch
):
    page = op.get("/signoff?token=test-token").text
    assert (
        "Sign-off" in page and "row(s) left" in page and 'action="/signoff"' not in page
    )
    csrf = server.stage.csrf_token(server.CFG.api_token)
    na = {
        "csrf": csrf,
        "action": "na",
        "row": "28",
        "printer": "testp",
        "why": "LAN-only",
    }
    assert op.post("/signoff?token=test-token", data=na).status_code == 403
    _sign_in(op)
    r = op.post("/signoff", data=na)
    assert r.status_code == 200 and "Row 28 on testp: n/a (LAN-only)" in r.text
    sign = {"csrf": csrf, "action": "sign", "row": "14", "printer": "testp", "by": "EM"}
    assert op.post("/signoff", data=sign).status_code == 200
    r = op.post("/signoff", data=sign | {"row": "4"})
    assert r.status_code == 409 and "run them to sign it" in r.text
    results = server.validate.Results.load(signoff_file)
    assert results.get(28, "testp")["why"] == "LAN-only"
    assert results.get(14, "testp") | {"at": 0} == {
        "at": 0,
        "result": "signed",
        "by": "EM",
    }
    assert results.get(4, "testp") is None
    assert 'value="EM"' in op.get("/signoff").text  # the last initials are filled in
    md = op.get("/signoff/report").text
    assert "| 14 |" in md and "n/a (LAN-only)" in md

    started = []
    monkeypatch.setattr(server, "_signoff_start", lambda *a: started.append(a))
    run = {
        "csrf": csrf,
        "action": "run",
        "row": "4",
        "printer": "testp",
        "by": "EM",
        "setup": "1",
    }
    assert op.post("/signoff", data=run).status_code == 200
    assert (
        op.post(
            "/signoff",
            data={"csrf": csrf, "action": "stage", "printer": "testp", "offer": "1"},
        ).status_code
        == 200
    )
    assert [a[1:] for a in started] == [
        (4, "testp", True, "EM", False),
        (None, "testp", False, None, True),
    ]
    server.SIGNOFF["run"] = {"what": "Row 4 on testp", "lines": [], "done": False}
    r = op.post("/signoff", data=na | {"row": "29"})
    assert r.status_code == 409 and "still running" in r.text


class _Warden:
    def __init__(self, **tools):
        self.tools, self.calls, self.uploads = tools, [], {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None

    async def call(self, tool, **args):
        self.calls.append((tool, args))
        res = self.tools[tool]
        return res(**args) if callable(res) else res

    async def upload(self, name, data):
        self.uploads[name] = data


async def test_a_sign_off_run_signs_a_passing_row_and_stages_a_cube(
    signoff_file, monkeypatch
):
    job = {"id": "j9", "name": "validate_cube", "state": "printing",
           "log": [{"note": "started by phone tap"}]}  # fmt: skip
    w = _Warden(job_status=job, loaded_material={"material": "PLA"}, submit_job=job,
                request_start={"notification_sent": True})  # fmt: skip
    monkeypatch.setattr(server, "_signoff_warden", lambda: w)
    results = server.validate.Results.load(signoff_file)
    results.scratch(4, "testp")["job_id"] = "j9"
    results.save()
    assert (
        await server._signoff_run("Row 4 on testp", 4, "testp", False, "EM", False) == 0
    )
    run = server.SIGNOFF["run"]
    assert (
        run["done"] and run["rc"] == 0 and any("signed EM" in ln for ln in run["lines"])
    )
    assert server.validate.Results.load(signoff_file).get(4, "testp")["by"] == "EM"
    assert await server._signoff_run("cube", None, "testp", False, None, True) == 0
    assert [c[0] for c in w.calls][-3:] == [
        "loaded_material",
        "submit_job",
        "request_start",
    ]
    assert "Start offer sent" in server.SIGNOFF["run"]["lines"][-1]
    assert (
        server.validate.Results.load(signoff_file).get(4, "testp")["result"] == "signed"
    )
