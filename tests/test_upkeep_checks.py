import httpx

from print_warden import healthpage, upkeep_checks


async def test_clock_skew_reads_moonrakers_date_header():
    def handler(req):
        return httpx.Response(
            200, json={}, headers={"date": "Sat, 05 Dec 2026 21:15:00 GMT"}
        )

    c = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    skew = await upkeep_checks.clock_skew("http://printer:7125", c)
    assert (
        skew is not None and abs(skew) > 0
    )  # this host's clock is not 2026-12-05 21:15:00

    async def boom(*a, **kw):
        raise httpx.ConnectError("down")

    c.get = boom
    assert await upkeep_checks.clock_skew("http://printer:7125", c) is None


async def test_the_release_check_caches_and_compares(monkeypatch):
    calls = []

    def handler(req):
        calls.append(str(req.url))
        return httpx.Response(
            200,
            json=[
                {"name": "v0.9.0"},
                {"name": "v0.18.0"},
                {"name": "v0.17.2"},
                {"name": "nightly"},
            ],
        )

    monkeypatch.setattr(upkeep_checks, "_RELEASE", {"at": 0.0, "tag": None})
    c = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    assert await upkeep_checks.latest_release(c, now=1000) == "v0.18.0"
    assert (
        await upkeep_checks.latest_release(c, now=2000) == "v0.18.0" and len(calls) == 1
    )
    assert calls[0] == upkeep_checks.TAGS_URL
    assert upkeep_checks.newer("v0.18.0", "0.17.0") and not upkeep_checks.newer(
        "v0.17.0", "0.17.0"
    )
    assert not upkeep_checks.newer(None, "0.17.0") and upkeep_checks.newer(
        "v1.0.0", "0.17.0"
    )


def test_the_update_command_follows_the_deployment(monkeypatch):
    monkeypatch.setenv("PRINT_WARDEN_BUILD", "image")
    assert (
        upkeep_checks.update_command("v0.18.0")
        == "docker compose pull && docker compose up -d"
    )
    monkeypatch.setenv("PRINT_WARDEN_BUILD", "source")
    assert "git checkout v0.18.0" in upkeep_checks.update_command("v0.18.0")
    assert upkeep_checks.update_command("v0.18.0").startswith("./update.sh v0.18.0")


def test_health_shows_skew_and_an_update():
    data = {"ok": True, "printers": {"x4": {"connected": True, "klippy": "ready", "clock_skew_s": -112.0},
                                     "b": {"connected": True, "klippy": "ready", "clock_skew_s": 2.0}}}  # fmt: skip
    services = {
        "checks": {},
        "version": "0.17.0",
        "latest": "v0.18.0",
        "update": "docker compose pull && docker compose up -d",
    }
    page = healthpage.render(data, services)
    assert (
        "112 s behind the warden: keep the printer host on NTP" in page
        and "in step with the warden" in page
    )
    assert (
        "v0.18.0 is out" in page
        and "docker compose pull &amp;&amp; docker compose up -d" in page
    )


def test_health_shows_who_cooled_last():
    from datetime import datetime

    data = {"ok": True, "printers": {"x4": {"connected": True, "klippy": "ready", "cool_after": (120.0, 120.0),
            "cooled_by": {"by": "the printer", "kind": "print_error", "at": 1000.0}}}}  # fmt: skip
    page = healthpage.render(
        data,
        {"checks": {}, "version": "x"},
        now=datetime.fromtimestamp(1060).astimezone(),
    )
    assert (
        "by the printer after an error, 60 s ago" in page
        and "120 s (error) · 120 s (cancel)" in page
    )


def test_health_shows_the_last_timelapse():
    from datetime import datetime

    tl = {
        "at": 1000.0,
        "frames": 3,
        "layers": 21,
        "problems": ["3 frame(s) for 21 layers"],
    }
    data = {
        "ok": True,
        "printers": {"x4": {"connected": True, "klippy": "ready", "timelapse": tl}},
    }
    page = healthpage.render(
        data,
        {"checks": {}, "version": "x"},
        now=datetime.fromtimestamp(1060).astimezone(),
    )
    assert "Last timelapse" in page and "3 frame(s) for 21 layers, 60 s ago" in page


def test_health_names_spools_without_a_price():
    data = {"ok": True, "printers": {}}
    page = healthpage.render(
        data, {"checks": {}, "version": "x", "unpriced": ["S2", "S6"]}
    )
    assert "S2, S6: no price, so prints on them have no cost" in page
    assert "Spool prices" not in healthpage.render(data, {"checks": {}, "version": "x"})


def test_health_says_when_no_maintenance_is_set_up():
    data = {
        "ok": True,
        "printers": {
            "x4": {"connected": True, "klippy": "ready", "maintenance_items": 0}
        },
    }
    page = healthpage.render(data, {"checks": {}, "version": "x"})
    assert "none set up, so no reminders" in page
    data["printers"]["x4"]["maintenance_items"] = 2
    assert "nothing due" in healthpage.render(data, {"checks": {}, "version": "x"})


def test_how_far_behind():
    assert upkeep_checks.minors_behind("v0.23.0", "0.21.0") == 2
    assert upkeep_checks.minors_behind("v0.23.1", "0.23.0") == 0
    assert upkeep_checks.minors_behind("v0.22.0", "0.23.0") == 0
    assert upkeep_checks.minors_behind("v1.0.0", "0.23.0") == 100
    assert upkeep_checks.minors_behind(None, "0.23.0") == 0
    assert (
        upkeep_checks.newest_tag(["v0.9.0", "v0.10.0", "v1.0.0rc1", "x"]) == "v0.10.0"
    )


def test_health_lists_what_is_not_set_up():
    gap = {"item": "x4 power", "why": "prints have no kWh", "fix": "print_w: 150"}
    page = healthpage.render(
        {"ok": True, "printers": {}, "setup": [gap]}, {"checks": {}, "version": "x"}
    )
    assert "<h2>Setup</h2>" in page and "print_w: 150" in page
    empty = healthpage.render(
        {"ok": True, "printers": {}}, {"checks": {}, "version": "x"}
    )
    assert "<h2>Setup</h2>" not in empty


CHANGELOG = """# Changelog

## Unreleased

Not out yet.

## 0.25.0

Since 0.24.0: things. **Upgrade notes:** `room_sensor` is a new optional
printer key.

- bullet

## 0.24.0

Since 0.23.0: more things. **Upgrade notes:** no config changes are needed.

## 0.22.0

A release with no marker.

## 0.21.0

Old.
"""


def test_upgrade_notes_between_versions():
    notes = upkeep_checks.notes_between(CHANGELOG, "0.21.0", "v0.25.0")
    assert [n["version"] for n in notes] == ["0.25.0", "0.24.0", "0.22.0"]
    assert notes[0]["notes"] == "`room_sensor` is a new optional printer key."
    assert notes[2]["notes"] == "A release with no marker."
    assert upkeep_checks.notes_between(CHANGELOG, "0.24.0", "v0.24.0") == []


async def test_upgrade_notes_are_read_once_per_tag():
    calls = []

    def handler(r):
        calls.append(str(r.url))
        return httpx.Response(200, text=CHANGELOG)

    c = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    upkeep_checks._NOTES.clear()
    got = await upkeep_checks.upgrade_notes(c, "v0.25.0", "0.23.0")
    assert [n["version"] for n in got] == ["0.25.0", "0.24.0"]
    assert calls == [
        "https://raw.githubusercontent.com/moellere/print-warden/v0.25.0/CHANGELOG.md"
    ]
    again = await upkeep_checks.upgrade_notes(c, "v0.25.0", "0.24.0")
    assert [n["version"] for n in again] == ["0.25.0"] and len(calls) == 1
    gone = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(404))
    )
    assert await upkeep_checks.upgrade_notes(gone, "v9.0.0", "0.1.0") == []


def test_health_shows_the_upgrade_notes():
    page = healthpage.render(
        {"ok": True, "printers": {}},
        {
            "checks": {},
            "version": "0.21.0",
            "latest": "v0.25.0",
            "update": "./update.sh v0.25.0",
            "upgrade_notes": [{"version": "0.25.0", "notes": "add room_sensor"}],
        },
    )
    assert "<b>0.25.0:</b> add room_sensor" in page


def test_health_text_wraps_inside_its_card():
    page = healthpage.render(
        {"ok": True, "printers": {}}, {"checks": {}, "version": "x"}
    )
    assert "td.r{white-space:normal;overflow-wrap:anywhere" in page
