"""send_model: a model file inside an MCP call."""

import base64
import gzip
import hashlib
import io
import zipfile

import pytest

from print_warden import calibration, inline_model, server

CUBE = calibration.tower_stl(1, 20.0)
ASCII = """solid t
facet normal 0 0 1
 outer loop
  vertex 0 0 0
  vertex 10 0 0
  vertex 0 5.5 2
 endloop
endfacet
endsolid t
"""


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


@pytest.fixture(autouse=True)
def uploads(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "UPLOADS", tmp_path / "models")
    return tmp_path / "models"


@pytest.mark.parametrize("pack", [bytes, gzip.compress])
async def test_binary_stl_round_trips(uploads, pack):
    sha = hashlib.sha256(CUBE).hexdigest()
    r = await server.send_model("cube.stl", b64(pack(CUBE)), "base64", sha)
    assert (uploads / "cube.stl").read_bytes() == CUBE
    assert (r["model"], r["bytes"], r["sha256"]) == ("cube.stl", len(CUBE), sha)
    assert r["triangles"] == (len(CUBE) - 84) // 50
    assert r["size_mm"] == [
        round(v, 2) for v in server.checks.stl_bounds(uploads / "cube.stl")
    ]
    assert (await server._resolve_model("cube.stl"))[0] == uploads / "cube.stl"


async def test_text_scad_and_ascii_stl(uploads):
    r = await server.send_model("p.scad", "cube([1, 2, 3]);")
    assert not r["replaced"] and "size_mm" not in r
    assert (await server.send_model("p.scad", "cube(4);"))["replaced"]
    assert not (await server.send_model("p.scad", "cube(4);"))["replaced"]
    r = await server.send_model("t.stl", ASCII)
    assert (r["triangles"], r["size_mm"]) == (1, [10.0, 5.5, 2.0])


async def test_3mf_is_base64_only():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("3D/3dmodel.model", "<model/>")
    r = await server.send_model("p.3mf", b64(buf.getvalue()), "base64")
    assert r["model"] == "p.3mf"
    with pytest.raises(ValueError, match="complete 3mf"):
        await server.send_model("p.3mf", b64(buf.getvalue()[:-10]), "base64")
    with pytest.raises(ValueError, match="base64"):
        await server.send_model("p.3mf", "PK stuff")


@pytest.mark.parametrize(
    ("content", "encoding", "why"),
    [
        (b64(CUBE[:-50]), "base64", "incomplete"),
        (b64(CUBE)[:-3], "base64", "not valid base64"),
        (b64(gzip.compress(CUBE)[:-12]), "base64", "gzip data"),
        (b64(CUBE), "text", "encoding='base64'"),
        (ASCII.replace("endsolid t", ""), "text", "incomplete"),
        (ASCII.replace("  vertex 10 0 0\n", ""), "text", "2 vertices"),
        (ASCII.replace("5.5", "5.x"), "text", "bad vertex"),
        (ASCII.replace("5.5", "nan"), "text", "finite"),
        (" ", "text", "empty"),
        (ASCII, "hex", "use 'text' or 'base64'"),
    ],
)
async def test_a_damaged_file_is_refused_and_replaces_nothing(
    uploads, content, encoding, why
):
    await server.send_model("a.stl", ASCII)
    with pytest.raises(ValueError, match=why):
        await server.send_model("a.stl", content, encoding)
    assert [p.name for p in uploads.iterdir()] == ["a.stl"]
    assert (uploads / "a.stl").read_text() == ASCII


async def test_sha256_name_and_path(uploads):
    changed = bytearray(CUBE)
    changed[100] ^= 1
    with pytest.raises(ValueError, match="sha256 mismatch"):
        await server.send_model(
            "a.stl", b64(bytes(changed)), "base64", hashlib.sha256(CUBE).hexdigest()
        )
    with pytest.raises(ValueError, match="models must be"):
        await server.send_model("a.gcode", "G28")
    r = await server.send_model("../../x.scad", "cube(1);")
    assert r["model"] == "x.scad" and (uploads / "x.scad").exists()


def test_a_gzip_bomb_stops_at_the_limit():
    with pytest.raises(ValueError, match="exceeds 1 MB"):
        inline_model.decode(b64(gzip.compress(bytes(3 << 20))), "base64", 1 << 20)
