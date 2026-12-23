import pytest

from cadmcp.catalogs.driver import DriverCatalog, plan_drivers


def option(code, cost=1, **changes):
    values = dict(code=code, basis="trial", drive="A", torque_min_nm=1, torque_max_nm=2,
                  bit_diameter_mm=4, holder_diameter_mm=8, extra_radial_mm=0,
                  exposed_above_head_mm=ord(code[0]), cost_minor=cost)
    return values | changes


def catalog(*options):
    return DriverCatalog(basis="test", required_gap_mm=.5, head_height_min_mm=4, head_height_max_mm=5,
                         depth_error_mm=.1, cover_required_mm=1, drive="A",
                         required_min_nm=1, required_max_nm=2, currency="CNY", options=list(options))


def inspect(site, driver, gap):
    assert gap == .5
    assert driver.head_height_max_mm == 5
    passed = chr(int(driver.exposed_above_head_mm)) in site
    return dict(reasons=[] if passed else ["holder_path_review"])


def test_exact_cover_beats_greedy_and_counts_reuse_once():
    c = catalog(option("A", 3), option("B", 2), option("C", 2), option("D", 5))
    sites = ["ABD", "ACD", "ABD", "ACD", "BD", "CD"]
    r = plan_drivers(c, sites, inspect)
    assert r["selection"] == dict(codes=["B", "C"], cost_minor=4, tool_by_site=list("BCBCBC"))
    assert r["status"] == "conditional" and not r["production_release"]
    assert [q["site"] for q in r["trials"][0]["failures"]] == [4, 5]


def test_cost_then_fewer_tools_then_stable_code():
    tools = [option("B", 0), option("A", 0), option("D", 0), option("C", 0)]
    for order in (tools, tools[::-1]):
        assert plan_drivers(catalog(*order), ["ACD", "BCD"], inspect)["selection"]["codes"] == ["C"]


def test_no_coverage_or_unpriced():
    c = catalog(option("A", None), option("B", 0))
    r = plan_drivers(c, ["AB", "C"], inspect)
    assert r["uncovered_sites"] == [1] and r["selection"] is None
    r = plan_drivers(c, ["AB", "A"], inspect)
    assert r["status"] == "missing_cost" and r["selection"] is None
    assert plan_drivers(c, ["B"], inspect)["selection"]["codes"] == ["B"]


def test_disqualified_tools_skip_geometry():
    c = catalog(option("A", drive="B"), option("B", torque_min_nm=1.01), option("C", torque_max_nm=1.99))
    r = plan_drivers(c, ["ABC"], lambda *_: pytest.fail("unqualified tool"))
    assert r["status"] == "no_cover"
    assert [t["reasons"] for t in r["trials"]] == [["drive_mismatch"], ["torque_range"], ["torque_range"]]


@pytest.mark.parametrize("changes", [dict(cost_minor=True), dict(cost_minor=-1), dict(torque_max_nm=.9),
                                     dict(holder_diameter_mm=3), dict(drive=" ")])
def test_invalid_tool(changes):
    with pytest.raises(ValueError):
        catalog(option("A", **changes))


def test_duplicate_tool_or_missing_sites():
    with pytest.raises(ValueError, match="duplicate"):
        catalog(option("A"), option("a "))
    with pytest.raises(ValueError, match="sites"):
        plan_drivers(catalog(option("A")), [], inspect)
