from print_warden import nav, spoolpage, stage, status


def test_tabs_mark_the_page_and_keep_the_token(monkeypatch):
    monkeypatch.setattr(
        nav, "_SETTINGS", {"inbox": True, "spoolman": "http://spoolman.local:7912"}
    )
    bar = nav.bar("spools", "tok en", inbox_count=2)
    assert '<a href="/status?token=tok%20en">Status</a>' in bar
    assert (
        '<a href="/inbox" class="warn">Inbox (2)</a>' in bar
    )  # the inbox takes only the sign-in
    assert '<a href="/spools?token=tok%20en" class="on">Spools</a>' in bar
    assert '<a href="/health?token=tok%20en">Health</a>' in bar
    assert 'href="http://spoolman.local:7912" target="_blank"' in bar
    monkeypatch.setattr(nav, "_SETTINGS", {"inbox": False, "spoolman": None})
    bar = nav.bar("status")
    assert (
        "Inbox" not in bar
        and "Spoolman" not in bar
        and '<a href="/status" class="on">' in bar
    )


def test_every_page_carries_the_tabs():
    data = {"printers": {}, "version": "x"}
    assert '<nav class="tabs">' in status.render(data, token="t")
    assert '<nav class="tabs">' in stage.form(
        {"where": [], "materials": [], "qualities": []}, "c", "t"
    )
    page = spoolpage.render(
        {"loaded": {}, "stock": [], "materials": ["PLA"], "printers": []}, "c", "t"
    )
    assert '<a href="/spools?token=t" class="on">Spools</a>' in page


def test_the_health_page_reads_like_a_person_would(monkeypatch):
    from datetime import datetime

    from print_warden import healthpage

    data = {
        "ok": False,
        "printers": {
            "a": {"connected": True, "klippy": "ready", "last_update_s_ago": 2, "activity": "idle",
                  "maintenance_due": ["nozzle"], "findings": [{"kind": "config_changed", "detail": "max_velocity 300 -> 250"}],
                  "last_print": {"name": "cube", "state": "failed", "finished_at": 1000.0}, "outcomes_7d": {"failed": 1, "prints": 4}},
            "b": {"connected": False, "klippy": "shutdown", "last_update_s_ago": 400,
                  "last_shutdown": {"cause": "emergency_stop", "hint": "M112 was sent", "s_ago": 120, "expected": False}},
        },
    }  # fmt: skip
    services = {"checks": {"Home Assistant": (True, "reachable"), "Spoolman": (None, "not configured")},
                "free_gb": 1.5, "version": "9.9"}  # fmt: skip
    page = healthpage.render(
        data, services, "t", now=datetime.fromtimestamp(4600).astimezone()
    )
    assert (
        '<a href="/health?token=t" class="on">Health</a>' in page
        and 'href="/healthz">raw JSON' in page
    )
    assert "connected, updated 2 s ago" in page and "not connected" in page
    assert "emergency stop, 2 min ago" in page and "M112 was sent" in page
    assert "config changed" in page and "max_velocity 300 -&gt; 250" in page
    assert (
        "cube · failed · 60 min ago" in page
        and "nozzle" in page
        and "4 print(s), 1 failed" in page
    )
    assert (
        '<td class="r warn">1.5 GB free' in page
        and "A printer is not connected." in page
    )


def test_the_health_route_takes_the_token_or_the_sign_in():
    from starlette.testclient import TestClient

    from print_warden import server

    c = TestClient(server.asgi)
    assert c.get("/health").status_code == 401
    page = c.get("/health?token=test-token")
    assert (
        page.status_code == 200
        and "<h2>testp</h2>" in page.text
        and "Home Assistant" in page.text
    )
    assert c.get("/healthz").json()["api"] == 1  # the monitor contract is unchanged


def test_history_filters_and_summarises():
    from print_warden import historypage

    rows = [
        {"id": "1", "name": "cube", "printer": "a", "state": "done", "outcome": "good", "created": 0, "finished_at": 10,
         "print_duration_s": 3600, "grams_used": 12, "material": "PLA", "quality": "draft", "timelapse_url": "/t.mp4"},
        {"id": "2", "name": "vase", "printer": "b", "state": "failed", "created": 0, "finished_at": 20,
         "failure_cause": "move_out_of_range", "failure_detail": "G1 X9999", "material": "PETG"},
        {"id": "3", "name": "clip", "printer": "a", "state": "done", "created": 0, "finished_at": 30},
    ]  # fmt: skip
    page = historypage.render(
        rows, ["a", "b"], None, "all", 30, csrf="c", token="t", operator=True
    )
    assert (
        "3 print(s) in 30 days, 0 failed" in page
    )  # unlabelled failures count once labelled
    assert "move out of range (1)" in page and "Good per printer: a 2/2, b 1/1" in page
    assert (
        '<a href="/t.mp4">timelapse</a>' in page
        and "move out of range: G1 X9999" in page
    )
    assert (
        page.count('value="reprint"') == 3 and page.count('value="good"') == 2
    )  # only unlabelled get labels
    assert "printer=a" in page and "token=t" in page  # filter links keep the token
    only_a = historypage.render(rows, ["a", "b"], "a", "unlabelled", 30)
    assert (
        "clip" in only_a
        and "cube" not in only_a
        and "vase" not in only_a
        and 'value="reprint"' not in only_a
    )


def test_status_filters_by_location():
    data = {
        "printers": {"a": {}, "b": {}},
        "version": "x",
        "locations": ["garage", "cabin"],
        "location": "cabin",
    }
    page = status.render(data, token="t")
    assert '<a href="/status?location=cabin&token=t" class="on">cabin</a>' in page
    assert '<a href="/status?token=t">all places</a>' in page
    single = status.render({"printers": {}, "version": "x", "locations": ["garage"]})
    assert "all places" not in single
