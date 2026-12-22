"""request_upload: a one-time link that takes one model file without the API token."""

import asyncio
import hashlib
import shlex

import httpx
import pytest

from print_warden import calibration, server

CUBE = calibration.tower_stl(1, 20.0)


@pytest.fixture(autouse=True)
def uploads(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "UPLOADS", tmp_path / "models")
    monkeypatch.setattr(server, "UPLOAD_LINKS", {})
    return tmp_path / "models"


@pytest.fixture
async def client():
    transport = httpx.ASGITransport(app=server.asgi)
    async with httpx.AsyncClient(transport=transport, base_url="http://warden") as c:
        yield c


async def link(name="cube.stl", sha256=None):
    r = await server.request_upload(name, sha256)
    return httpx.URL(r["url"]).path


async def test_one_file_once_without_the_token(client, uploads):
    r = await server.request_upload("my cube.stl")
    assert r["url"].startswith(f"{server.CFG.public_url}/upload/")
    assert shlex.split(r["curl"]) == ["curl", "-sS", "-T", "my cube.stl", r["url"]]
    path = httpx.URL(r["url"]).path
    r = await client.put(path, content=CUBE)
    assert r.status_code == 200, r.text
    assert (r.json()["model"], r.json()["size_mm"][:2]) == ("my cube.stl", [20, 20])
    assert (uploads / "my cube.stl").read_bytes() == CUBE
    assert (await client.put(path, content=CUBE)).status_code == 404


async def test_a_link_opens_nothing_else(client):
    path = await link()
    key = path.rsplit("/", 1)[-1]
    assert (await client.post("/upload", files={"file": ("a.stl", CUBE)})).status_code == 401  # fmt: skip
    bearer = {"Authorization": f"Bearer {key}"}
    assert (await client.post("/mcp", json={}, headers=bearer)).status_code == 401
    assert (await client.get(path)).status_code == 404
    assert (await client.put("/upload/guess", content=CUBE)).status_code == 404
    assert (await client.post("/ntfy/tap", content=key)).status_code == 403


async def test_an_expired_link_is_refused_and_forgotten(client, monkeypatch):
    path = await link()
    now = server.time.time()
    monkeypatch.setattr(server.time, "time", lambda: now + server.UPLOAD_LINK_S + 1)
    await server.request_upload("b.stl")
    assert [v.name for v in server.UPLOAD_LINKS.values()] == ["b.stl"]
    assert (await client.put(path, content=CUBE)).status_code == 404
    monkeypatch.setattr(server.time, "time", lambda: now + 3 * server.UPLOAD_LINK_S)
    path = f"/upload/{next(iter(server.UPLOAD_LINKS))}"
    assert (await client.put(path, content=CUBE)).status_code == 404
    assert not server.UPLOAD_LINKS


async def test_a_refused_upload_can_be_retried(client, uploads, monkeypatch):
    path = await link(sha256=hashlib.sha256(CUBE).hexdigest())
    changed = bytearray(CUBE)
    changed[100] ^= 1
    for body, why in (
        (CUBE[:-7], "sha256"),
        (bytes(changed), "sha256"),
        (b"", "empty"),
    ):
        r = await client.put(path, content=body)
        assert r.status_code == 400 and why in r.json()["error"]
    assert (await client.put(path, files={"file": ("a.stl", CUBE)})).status_code == 415
    with monkeypatch.context() as m:
        m.setattr(server, "MAX_MODEL_BYTES", 100)
        assert (await client.put(path, content=CUBE)).status_code == 413

        async def chunks():  # no content-length: the limit holds on what arrives
            yield CUBE

        assert (await client.put(path, content=chunks())).status_code == 413
    assert not uploads.exists()
    assert (await client.put(path, content=CUBE)).status_code == 200


async def test_two_uploads_cannot_share_a_link(client):
    path = await link()

    async def slow():
        yield CUBE[:300]
        await asyncio.sleep(0.05)
        yield CUBE[300:]

    first = asyncio.create_task(client.put(path, content=slow()))
    await asyncio.sleep(0.01)
    assert (await client.put(path, content=CUBE)).status_code == 404
    assert (await first).status_code == 200


async def test_only_model_names():
    with pytest.raises(ValueError, match="models must be"):
        await server.request_upload("x.gcode")
    assert (await server.request_upload("../../x.scad"))["model"] == "x.scad"
