# ruff: noqa: F811  (pytest fixtures imported from test_server are parameters here)
import time

import httpx
from starlette.testclient import TestClient

from print_warden import inbox, ntfy, server
from print_warden.config import Ntfy as NtfyConfig
from tests.test_server import _staged, clean_queues, ready  # noqa: F401 (fixtures)

CFG = NtfyConfig(url="https://ntfy.example", topic="prints", token="tok")


def test_tokens_are_signed_and_expire():
    key = b"k" * 32
    t = ntfy.sign(key, "PRINT_WARDEN_START_1", now=1000, ttl=60)
    assert ntfy.check(key, t, now=1030) == "PRINT_WARDEN_START_1"
    assert ntfy.check(key, t, now=1061) is None
    assert ntfy.check(b"x" * 32, t, now=1030) is None
    payload, sig = t.split(".")
    assert ntfy.check(key, payload + "x." + sig, now=1030) is None
    assert ntfy.check(key, "garbage", now=1030) is None


def test_the_message_has_at_most_three_signed_buttons():
    acts = [("PRINT_WARDEN_A_1", "A"), ("PRINT_WARDEN_B_1", "B"), ("PRINT_WARDEN_C_1", "C"),
            ("PRINT_WARDEN_D_1", "D"), ("PRINT_WARDEN_W_1", "Weigh", "textInput")]  # fmt: skip
    m = ntfy.message(
        CFG,
        b"k" * 32,
        "http://warden",
        "T",
        "body.",
        acts,
        image="http://img",
        click="http://warden/inbox",
    )
    assert [a["label"] for a in m["actions"]] == ["A", "B", "C"]
    assert (
        m["actions"][0]["url"] == "http://warden/ntfy/tap"
        and m["actions"][0]["method"] == "POST"
    )
    assert ntfy.check(b"k" * 32, m["actions"][1]["body"]) == "PRINT_WARDEN_B_1"
    assert (
        m["message"].endswith("More choices in the inbox.") and m["topic"] == "prints"
    )
    assert (m["attach"], m["click"]) == ("http://img", "http://warden/inbox")


async def test_send_publishes_with_the_token():
    seen = []

    def handler(req):
        seen.append((req.url, req.headers.get("authorization"), req.read()))
        return httpx.Response(200)

    n = ntfy.Ntfy(
        CFG,
        b"k" * 32,
        "http://warden",
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    assert await n.send("tag", "T", "m", [("PRINT_WARDEN_A_1", "A")])
    assert (
        str(seen[0][0]) == "https://ntfy.example"
        and seen[0][1] == "Bearer tok"
        and b'"topic":"prints"' in seen[0][2]
    )


async def test_push_only_skips_the_companion_app(monkeypatch):
    pushed = []

    async def push(*a):
        pushed.append(a)
        return True

    async def post(*a, **kw):
        raise AssertionError("the companion app must not be called")

    monkeypatch.setattr(server.HA, "push", push)
    monkeypatch.setattr(server.HA, "push_only", True)
    monkeypatch.setattr(server.HA._c, "post", post)
    assert await server.HA.notify_actionable(
        "T", "m", [("PRINT_WARDEN_X_1", "X")], tag="t1"
    )
    assert pushed and pushed[0][0] == "t1"
    server.JOBS.kv_delete(inbox.KEY + "t1")


def test_a_tap_from_ntfy_starts_once(clean_queues, ready):
    c = TestClient(server.asgi)
    j = server.JOBS.transition(
        _staged()["id"], "awaiting_approval", approval_requested_at=time.time()
    )
    start = f"PRINT_WARDEN_START_{j['id']}"
    inbox.record(
        server.JOBS, f"print_warden_{j['id']}", "Start print?", "m", [(start, "Start")]
    )
    key = ntfy.secret(server.JOBS)
    assert c.post("/ntfy/tap", content="nope").status_code == 403
    assert (
        c.post("/ntfy/tap", content=ntfy.sign(b"x" * 32, start)).status_code == 403
    )  # not the warden's key
    token = ntfy.sign(key, start)
    r = c.post("/ntfy/tap", content=token)
    assert r.status_code == 200 and r.json()["ok"]
    assert server.JOBS.get(j["id"])["authorized_by"] == "ntfy tap" and len(ready) == 1
    assert c.post("/ntfy/tap", content=token).status_code == 409  # used
    other = ntfy.sign(key, f"PRINT_WARDEN_SKIP_{j['id']}")
    assert c.post("/ntfy/tap", content=other).status_code == 409  # its prompt is gone
