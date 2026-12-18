import pytest


def test_purge_zone_is_validated():
    from print_warden.config import _purge_zone

    assert _purge_zone("p", None) is None
    assert _purge_zone("p", [0, 222, 220, 230]) == (0.0, 222.0, 220.0, 230.0)
    for bad in ([1, 2, 3], [10, 0, 5, 1], "0,0,1,1"):
        with pytest.raises(ValueError, match="purge_zone"):
            _purge_zone("p", bad)


def test_unknown_keys_are_named_with_the_closest_known_one():
    from print_warden import config

    raw = {
        "printers": {"x": {"moonraker": "h", "auto_strat": True, "cameras": {"anything": "u"},
                           "maintenance": {"belts": {"every_dayz": 9}}}},
        "polcy": {},
        "upkeep": {"dry_boxes": [{"name": "a", "entity": "s", "max_pc": 20}]},
    }  # fmt: skip
    assert config.unknown_keys(raw) == [
        "printers.x.auto_strat (did you mean auto_start?)",
        "printers.x.maintenance.belts.every_dayz (did you mean every_days?)",
        "polcy (did you mean policy?)",
        "upkeep.dry_boxes[0].max_pc (did you mean max_pct?)",
    ]


def test_digest_config(tmp_path):
    from print_warden import config

    p = tmp_path / "c.yaml"
    p.write_text("printers: {}\ndigest: {day: friday, at: '07:15'}\n")
    assert config.load(p).digest == config.Digest(4, "07:15")
    p.write_text("printers: {}\ndigest: {day: friday, at: '7pm'}\n")
    with pytest.raises(ValueError, match="HH:MM"):
        config.load(p)
    p.write_text("printers: {}\n")
    assert config.load(p).digest is None


def test_rated_watts(tmp_path):
    from print_warden import config

    p = tmp_path / "c.yaml"
    p.write_text(
        "printers: {x: {moonraker: 'http://h', cameras: {}, print_w: 120, idle_w: 60}}\n"
    )
    x = config.load(p).printers["x"]
    assert (x.print_w, x.idle_w) == (120.0, 60.0)
    assert config.unknown_keys({"printers": {"x": {"print_w": 1, "idle_w": 1}}}) == []
    p.write_text("printers: {x: {moonraker: 'http://h', cameras: {}, print_w: -5}}\n")
    with pytest.raises(ValueError, match="print_w"):
        config.load(p)
