"""Klipper config history: captured through the real Moonraker reads (httpx mocked), diffed, and reported."""

import httpx
import pytest

from print_warden import config_history, moonraker
from print_warden.config_history import ConfigStore


class FakeMoonraker:
    """Moonraker's file manager: `files` maps path -> (modified, text)."""

    def __init__(self):
        self.files: dict[str, tuple[float, str]] = {}
        self.downloads: list[str] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/server/files/list":
            assert request.url.params["root"] == "config"
            return httpx.Response(
                200,
                json={
                    "result": [
                        {"path": p, "modified": m, "size": len(t)}
                        for p, (m, t) in self.files.items()
                    ]
                },
            )
        path = request.url.path.removeprefix("/server/files/config/")
        self.downloads.append(path)
        return httpx.Response(200, text=self.files[path][1])


@pytest.fixture
def mr(monkeypatch):
    fake = FakeMoonraker()
    real = httpx.AsyncClient

    def client(*a, **kw):
        kw.pop("timeout", None)
        return real(transport=httpx.MockTransport(fake.handler))

    monkeypatch.setattr(moonraker.httpx, "AsyncClient", client)
    return fake


PRINTER = "[stepper_x]\nrotation_distance: 40\n\n[extruder]\npressure_advance: 0.04\n"


async def test_the_first_capture_is_a_baseline_then_changes_are_reported(tmp_path, mr):
    store = ConfigStore(tmp_path / "c.db")
    mr.files = {
        "printer.cfg": (1.0, PRINTER),
        "macros/start.cfg": (1.0, "[gcode_macro START]\n"),
        "printer-20261201_101010.cfg": (1.0, "old backup"),
        "moonraker.conf": (1.0, "[authorization]\n"),
        ".git/x.cfg": (1.0, "x"),
    }
    baseline, changes = await config_history.capture(store, "p", "http://m", now=100)
    assert baseline and changes == []
    assert sorted(store.latest("p")) == ["macros/start.cfg", "printer.cfg"]
    # nothing moved: nothing downloaded again
    mr.downloads.clear()
    assert await config_history.capture(store, "p", "http://m", now=200) == (False, [])
    assert mr.downloads == []
    # saved with no edit: downloaded once, not a version
    mr.files["printer.cfg"] = (2.0, PRINTER)
    assert await config_history.capture(store, "p", "http://m", now=300) == (False, [])
    assert len(store.history("p", "printer.cfg")) == 1
    mr.downloads.clear()
    await config_history.capture(store, "p", "http://m", now=310)
    assert mr.downloads == []
    # a real edit, a new include, a removed one
    mr.files["printer.cfg"] = (
        3.0,
        PRINTER.replace("0.04", "0.055") + "[include extra.cfg]\n",
    )
    mr.files["extra.cfg"] = (3.0, "[fan]\n")
    del mr.files["macros/start.cfg"]
    _, changes = await config_history.capture(store, "p", "http://m", now=400)
    assert changes == [
        {"path": "extra.cfg", "change": "added", "plus": 1, "minus": 0},
        {"path": "printer.cfg", "change": "changed", "plus": 2, "minus": 1},
        {"path": "macros/start.cfg", "change": "removed", "plus": 0, "minus": 0},
    ]
    assert config_history.summary(changes) == (
        "extra.cfg (new), printer.cfg (+2 −1), macros/start.cfg (removed)"
    )
    assert store.changes_since("p", 350) == [
        "macros/start.cfg",
        "printer.cfg",
        "extra.cfg",
    ]
    assert store.changes_since("p", 400) == []
    v = store.history("p", "printer.cfg")[0]
    assert (v["change"], v["plus"], v["minus"]) == ("changed", 2, 1)
    prev = store.previous("p", "printer.cfg", v["version"])
    d = config_history.diff(prev["content"], store.content(v["version"]), "printer.cfg")
    assert "-pressure_advance: 0.04" in d and "+pressure_advance: 0.055" in d


async def test_old_versions_are_pruned(tmp_path):
    store = ConfigStore(tmp_path / "c.db")
    for i in range(config_history.KEEP + 5):
        store.add("p", "printer.cfg", float(i), float(i), f"v{i}")
    h = store.history("p", "printer.cfg", limit=500)
    assert len(h) == config_history.KEEP and h[0]["at"] == config_history.KEEP + 4


async def test_ignored_files_are_left_out_of_the_history(tmp_path, mr):
    store = ConfigStore(tmp_path / "c.db")
    skip = ("saved_variables.cfg",)
    mr.files = {
        "printer.cfg": (1.0, PRINTER),
        "saved_variables.cfg": (1.0, "[Variables]\nhtemp = 228.38\n"),
    }
    # recorded before it was ignored
    await config_history.capture(store, "p", "http://m", now=100)
    mr.files["saved_variables.cfg"] = (2.0, "[Variables]\nhtemp = 229.26\n")
    await config_history.capture(store, "p", "http://m", now=200)
    assert store.changes_since("p", 150) == ["saved_variables.cfg"]
    # ignored from now on: not read, not reported as removed, not a suspect
    mr.files["saved_variables.cfg"] = (3.0, "[Variables]\nhtemp = 230\n")
    mr.downloads.clear()
    assert await config_history.capture(
        store, "p", "http://m", now=300, ignore=skip
    ) == (False, [])
    assert mr.downloads == []
    assert store.changes_since("p", 150, skip) == []
    assert store.last_change("p", skip) is None
    assert [v["path"] for v in store.history("p", ignore=skip)] == ["printer.cfg"]
    # what was recorded is still there when asked for by name
    assert len(store.history("p", "saved_variables.cfg", ignore=skip)) == 2


def test_ignore_matches_the_file_name_or_the_path():
    assert config_history.ignored("macros/saved_variables.cfg", ("saved_*.cfg",))
    assert config_history.ignored("plr/state.cfg", ("plr/*",))
    assert not config_history.ignored("printer.cfg", ("saved_*.cfg", "plr/*"))


def test_config_ignore_setting():
    from print_warden import config

    assert config._config_ignore("p", None) == ("saved_variables.cfg",)
    assert config._config_ignore("p", []) == ()
    with pytest.raises(ValueError, match="list of file names"):
        config._config_ignore("p", "plr.cfg")
