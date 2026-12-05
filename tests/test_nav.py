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
    assert '<a href="/healthz">Health (JSON)</a>' in bar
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
