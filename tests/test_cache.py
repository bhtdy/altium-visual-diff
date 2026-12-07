from altium_visual_diff.altium import Change
from altium_visual_diff.cache import ReportCache, content_id, make_key
from altium_visual_diff.report import FileReport
from altium_visual_diff.svgdiff import SvgDiffStats


def test_cache_round_trips_a_report_and_keys_depend_on_every_input(tmp_path):
    cache = ReportCache(tmp_path / "cache")
    report = FileReport("CPU.SchDoc", "modified", changes=[Change("components", "changed", "U1", "U1", ["value: 1 -> 2"])], stats=SvgDiffStats(same=3, added=1, removed=2),
                        kind="schematic", designators=["U1", "R1"])
    key = make_key("CPU.SchDoc", "M", "CPU.SchDoc", "a" * 40, "b" * 40)
    assert cache.load(key) is None

    cache.store(key, report, "<html>page</html>")
    loaded, page = cache.load(key)
    assert page == "<html>page</html>"
    assert loaded.label == "CPU.SchDoc" and loaded.stats.removed == 2
    assert loaded.changes[0].details == ["value: 1 -> 2"]
    assert loaded.kind == "schematic" and loaded.designators == ["U1", "R1"]   # what the cross-reference needs survives the cache

    assert make_key("CPU.SchDoc", "M", "CPU.SchDoc", "a" * 40, "c" * 40) != key
    assert make_key("CPU.SchDoc", "A", "CPU.SchDoc", "a" * 40, "b" * 40) != key
    assert content_id(b"x") == content_id(b"x") != content_id(b"y")
    assert content_id(None) == "-"


def test_cache_keeps_only_the_most_recent_entries(tmp_path, monkeypatch):
    import altium_visual_diff.cache as cache_module

    monkeypatch.setattr(cache_module, "MAX_ENTRIES", 3)
    cache = ReportCache(tmp_path)
    report = FileReport("x", "modified")
    for i in range(6):
        cache.store(f"key{i}", report, "page")
    assert len(list(tmp_path.glob("*.json"))) == 3
