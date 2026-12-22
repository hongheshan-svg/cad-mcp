from types import SimpleNamespace

import anyio
import pytest
from legacy import write_legacy
from pydantic import ValidationError

from cadmcp.adapters.solidworks.hole_wizard import definition
from cadmcp.hole_check import HoleCheck, check_hole_callouts

STANDARD = {"standard": "ISO", "size": "M5"}
TAP = {"name": "A", "type": "tapped", "thread_depth_mm": 10, **STANDARD}
SINK = {"name": "B", "type": "countersink", **STANDARD}
CONFIG = "默认<按加工>"


def native(code, depth=0, **fields):
    constants = SimpleNamespace(swCounterSinkThruWithoutHeadClearance=44, swTapThruCosmeticThreadCounterSinkTop=49,
                                swCounterBoreThru=14, swTapThruCosmeticThread=48,
                                swHoleThru=25, swCounterBoreSlotThru=61)
    ex = SimpleNamespace(c=constants, _qi=lambda value, interface: value)
    data = SimpleNamespace(Type=code, Standard="ISO", FastenerSize="M5", ThreadDepth=depth)
    vars(data).update(fields)
    return definition(ex, SimpleNamespace(GetDefinition=lambda: data))


def request(*holes):
    return HoleCheck(configuration=CONFIG, holes=list(holes))


SLOT = dict(name="长圆沉孔", type="counterbore_slot", standard="ISO", size="M6",
            slot_width_mm=6.6, slot_length_mm=20.3, counterbore_width_mm=11, counterbore_depth_mm=6.4)
SLOT_PROPERTIES = dict(FastenerSize="M6", ThruHoleDiameter=.0066, Length=.0203,
                       CounterBoreDiameter=.011, CounterBoreDepth=.0064)
ROUND = dict(name="普通孔", type="simple", standard="GB", size="Ø11.0", diameter_mm=11)


def compare_one(expected, evidence):
    data = {"kind": "part", "configuration": CONFIG,
            "features": [{"name": expected["name"], "hole_definition": evidence}]}
    return check_hole_callouts(data, request(expected))["holes"][0]


def test_slot_lengths_include_caps_and_share_centers():
    ev = native(61, **SLOT_PROPERTIES)
    row = compare_one(SLOT, ev)
    assert row["status"] == "matched"
    assert row["slot_center_distance_mm"] == 13.7 and row["counterbore_length_mm"] == 24.7
    assert row["dimension_text"] == "长圆孔 6.6×20.3，沉槽 11×24.7，深 6.4"
    for field, value in [("slot_length_mm", 13.7), ("slot_width_mm", 6.5),
                         ("counterbore_width_mm", 12), ("counterbore_depth_mm", 6)]:
        wrong = compare_one(SLOT | {field: value}, ev)
        assert wrong["different_fields"] == [field] and "dimension_text" not in wrong
    circular = compare_one(SINK | {"type": "counterbore", "size": "M6"}, ev)
    assert circular["status"] == "mismatch" and circular["different_fields"] == ["type"]


@pytest.mark.parametrize("diameter,label", [(11, "Ø11.0"), (8.5, "Ø8.5")])
def test_simple_hole_uses_thru_diameter_instead_of_name_or_zero_diameter(diameter, label):
    ev = native(25, FastenerSize=label, Standard="GB", ThruHoleDiameter=diameter / 1000, Diameter=0,
                HoleDiameter=0, Length=-1)
    row = compare_one(ROUND | dict(size=label, diameter_mm=diameter), ev)
    assert row["dimension_text"] == f"Φ{diameter:g}"


def test_wrong_catalog_label_never_generates_diameter_text():
    ev = native(25, FastenerSize="Ø1.0", Standard="GB", ThruHoleDiameter=.007)
    for requested in (1, 7):
        row = compare_one(ROUND | dict(size="Ø1.0", diameter_mm=requested), ev)
        assert row["actual"]["diameter_mm"] == 7 and row["catalog_diameter_mm"] == 1
        assert row["status"] == "catalog_conflict" and "dimension_text" not in row


@pytest.mark.parametrize("bad", [0, -1, True, None, float("nan"), float("inf")])
def test_bad_slot_data_cannot_produce_a_note(bad):
    row = compare_one(SLOT, native(61, **(SLOT_PROPERTIES | {"Length": bad})))
    assert row["status"] == "unverified" and "dimension_text" not in row


@pytest.mark.parametrize("bad", [SLOT | {"slot_length_mm": 6.6}, SLOT | {"counterbore_width_mm": 4},
                                 SLOT | {"counterbore_depth_mm": None}, ROUND | {"diameter_mm": None},
                                 ROUND | {"slot_width_mm": 8}, SINK | {"diameter_mm": 5}])
def test_invalid_shape_dimensions(bad):
    with pytest.raises(ValidationError):
        request(bad)


def part():
    return {"kind": "part", "configuration": CONFIG,
            "features": [{"name": "B", "hole_definition": native(44)},
                         {"name": "A", "hole_definition": native(49, .01)}]}


def test_same_size_cannot_substitute_for_feature_type():
    data = part()
    assert native(49, .01)["thread_depth_mm"] == 10
    assert "thread_depth_mm" not in native(44, .01)
    assert native(14)["type"] == "counterbore"
    assert check_hole_callouts(data, request(TAP, SINK))["ok"]
    wrong = request(TAP | {"name": "B"}, SINK | {"name": "A"})
    result = check_hole_callouts(data, wrong)
    assert not result["ok"]
    assert all(h["different_fields"] == ["type"] for h in result["holes"])
    assert result["holes"][0]["missing_fields"] == ["thread_depth_mm"]


@pytest.mark.parametrize("field,value", [("size", "M6"), ("standard", "DIN"), ("thread_depth_mm", 9.999)])
def test_identifies_changed_callout_field(field, value):
    report = check_hole_callouts(part(), request(TAP | {field: value}))
    assert not report["ok"]
    assert report["holes"][0]["different_fields"] == [field]


def test_old_pickup_seat_depth_cannot_be_reused_on_new_revision():
    old = {"name": "M4 螺纹孔1", "type": "tapped", "size": "M4", "standard": "ISO", "thread_depth_mm": 8}
    actual = native(48, .01, FastenerSize="M4")
    newer = {"kind": "part", "configuration": "默认",
             "features": [{"name": old["name"], "hole_definition": actual}]}
    previous = HoleCheck(configuration="默认", holes=[old])
    changed = HoleCheck(configuration="默认", holes=[old | {"thread_depth_mm": 10}])
    assert check_hole_callouts(newer, previous)["holes"][0]["different_fields"] == ["thread_depth_mm"]
    assert check_hole_callouts(newer, changed)["ok"]


@pytest.mark.parametrize("depth", [0, None, float("nan"), float("inf"), -1, True])
def test_unknown_depth_cannot_confirm_specified_value(depth):
    data = part()
    data["features"][1]["hole_definition"] = native(49, depth)
    report = check_hole_callouts(data, request(TAP))
    assert not report["ok"]
    assert report["holes"][0]["status"] == "unverified"


def test_unknown_unavailable_and_suppressed_features():
    data = part()
    for evidence in [native(78), native(49, FastenerSize=" "), native(None), native(49, Standard=None),
                     definition(None, None), None]:
        data["features"][1]["hole_definition"] = evidence
        assert not check_hole_callouts(data, request(TAP))["ok"]
    data = part()
    assert not check_hole_callouts(data | {"configuration": "Welded"}, request(TAP))["ok"]
    assert not check_hole_callouts(data | {"kind": "drawing"}, request(TAP))["ok"]
    assert not check_hole_callouts(data, request(TAP | {"name": "missing"}))["ok"]
    data["features"][1]["suppressed"] = True
    assert check_hole_callouts(data, request(TAP))["holes"][0]["status"] == "suppressed"
    data["features"] *= 2
    assert check_hole_callouts(data, request(TAP))["holes"][0]["status"] == "ambiguous"


@pytest.mark.parametrize("holes", [[], [TAP, TAP], [TAP | {"name": " "}], [SINK | {"thread_depth_mm": 2}],
                                  [TAP | {"thread_depth_mm": True}], [TAP | {"depth": 3}]])
def test_ambiguous_or_invalid_request(holes):
    with pytest.raises(ValidationError):
        request(*holes)


def test_inspect_existing_mcp_checks_only_explicit_callouts(svc, tmp_path, monkeypatch):
    from cadmcp.gateway.server import init

    src = write_legacy(tmp_path / "designs" / "OLD")
    svc.policy.read_allow.append((tmp_path / "designs").resolve())
    svc.change_begin("OLD", sources=[str(src)])
    adapter = svc.targets[svc._session().target_id].adapter
    inspect = adapter.inspect
    monkeypatch.setattr(adapter, "inspect", lambda path: inspect(path) | part())
    server = init(svc)

    async def run():
        async def read(**kwargs):
            result = await server.call_tool("cad_inspect_existing", {"file": "Bracket.mprt", **kwargs})
            return result.structured_content

        plain = await read()
        assert plain["ok"] and "hole_check" not in plain
        matched = await read(hole_check=request(SINK, TAP).model_dump())
        assert matched["hole_check"]["ok"]
        wrong = await read(hole_check=request(TAP | {"size": "M8"}).model_dump())
        assert wrong["ok"] and not wrong["hole_check"]["ok"]
        assert wrong["hole_check"]["holes"][0]["different_fields"] == ["size"]
        assert wrong["used_by"] == plain["used_by"]

    anyio.run(run)
