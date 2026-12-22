"""Cross-substitution of two seated tools with the same drive opening."""
import pytest
from pydantic import ValidationError

from cadmcp.ir.assembly_resolve import matmul, rotate_xyz, translate
from cadmcp.jaw_changeover import Changeover, LengthReading, _pairs, _readings, _touch, check_changeover
from cadmcp.jaw_fit import _expected_finger, design_jaws
from cadmcp.jaw_pickup import _q
from test_jaw_fit import drive
from test_jaw_land import ribbed, setup
from test_jaw_pickup import box, study


def inputs():
    trials = []
    for name, spec, digest in [("flat", study(), "2"), ("narrow", setup(), "3")]:
        ref = dict(spec.drive.model_dump(), native="StepJaw.SLDPRT", native_sha256=digest*64)
        record = dict(finger=ref, structure="s.json", structure_sha256="b"*64,
                      interference="i.json", interference_sha256="c"*64,
                      configuration="Main", assembly_sha256="a"*64)
        trials.append(dict(spec.model_dump(), part_no=name, readback=record))
    return dict(basis="two tools", trials=trials, position_error_mm=.01, length_error_mm=.1)


def loaded(req, drive, work):
    report = design_jaws(req, drive, products={"case": work})
    root = dict(path=[], definition="trial.SLDASM|Main")
    digests = {"trial.SLDASM": "a"*64, "driver.SLDPRT": "0"*64,
               "StepJaw.SLDPRT": req.readback.finger.native_sha256}
    rows, locations = [root], []
    for item in report["trial"]["assembly"]["components"]:
        place = item["place"]
        pose = matmul(translate(*place["offset"]), rotate_xyz(*place["rotate"]))
        file = "driver.SLDPRT" if item["id"] == "Drive" else "StepJaw.SLDPRT"
        row = dict(path=[item["id"]], definition=file+"|Default")
        rows.append(row)
        locations.append(dict(row, matrix_mm=pose))
    snapshot = dict(ok=True, suppressed=[], configuration="Main", native=rows,
                    locations=locations, native_sha256=digests)
    check = dict(ok=True, file="trial.SLDASM", native_sha256=digests, method="exact",
                 references=["StepJaw.SLDPRT", "driver.SLDPRT"], count=0, interferences=[],
                 unconfirmed_interferences=[])
    finger = _expected_finger(report["parameters"])
    return drive, finger, work, dict(structure=snapshot, interference=check)


def test_same_overall_width_and_stop_can_mask_a_small_patch(drive):
    req = Changeover(**inputs())
    refs = [loaded(req.trials[0], drive, box(y=-12.5, width=25, x=-41, length=6)),
            loaded(req.trials[1], drive, ribbed()["case"])]
    result = check_changeover(req, lambda t: refs[int(t.part_no == "narrow")])
    case = result["cases"]["narrow"]
    assert len(case["substitutions"]) == 3
    assert sum(r["mixed"] for r in case["substitutions"]) == 2
    flat, = [r for r in case["substitutions"] if not r["mixed"]]
    assert flat["windows_overlap"] and not flat["both_nominal_areas_met"]
    assert case["separate_sides"]["flat"][0]["nominal_plane_mm2"] == pytest.approx(8)
    assert case["separate_sides"]["narrow"][0]["nominal_plane_mm2"] == pytest.approx(15.2)
    assert result["length_conflicts"] == []
    assert not result["motion_authorized"] and not result["production_release"]
    assert not result["identity_verified"] and not result["purchase_authorized"]


def test_first_stop_is_the_outer_contact_not_the_mean():
    def pair(at):
        return [dict(at_mm=at, side=s, nominal_plane_mm2=20) for s in (-1, 1)]
    rows = _pairs("right", dict(right=pair(.5), wrong=pair(.9)), .5, 2, _q(.2), 10)
    mixed = [row for row in rows if row["mixed"]]
    assert {tuple(row["first_sides"]) for row in mixed} == {(1,), (-1,)}
    assert all(row["stop_mm"] == .9 and row["windows_overlap"] for row in mixed)
    assert not any(row["both_nominal_areas_met"] for row in mixed)


def test_unknown_or_unreachable_contact_never_counts_as_identified():
    probes = {"r": [dict(at_mm=.1), dict(at_mm=.1)], "x": [{}, dict(at_mm=4)]}
    rows = _pairs("r", probes, .1, 2, _q(.1), 1)
    assert [r["status"] for r in rows] == ["outside_declared_travel", "unresolved", "unresolved"]
    assert all("windows_overlap" not in r for r in rows)


@pytest.mark.parametrize("value,status", [(10, "expected_length"), (11, "ambiguous"),
                                           (12, "unexpected_length"), (13, "no_match")])
def test_both_fingers_need_independent_measurement(value, status):
    reading = LengthReading(expected_part_no="a", minus_mm=10, plus_mm=value)
    result = _readings({"a": [10, 11], "b": [11, 12]}, reading)
    assert result["checks"][1]["status"] == status
    assert result["both_lengths_consistent"] == (value == 10) and not result["identity_verified"]


@pytest.mark.parametrize("fault", ["configuration", "travel", "duplicate", "unknown"])
def test_invalid_reference_sets(fault):
    data = inputs()
    a, b = data["trials"]
    if fault == "configuration":
        b["drive"]["configuration"] = "alternate"
    elif fault == "travel":
        b["pickup"]["travel_mm"] = 3
    elif fault == "duplicate":
        b["readback"]["finger"] = a["readback"]["finger"]
    else:
        data["reading"] = dict(expected_part_no="other", minus_mm=12, plus_mm=12)
    with pytest.raises(ValidationError):
        Changeover(**data)


def test_heel_contact_must_be_investigated(drive):
    with pytest.raises(ValueError, match="heel"):
        _touch(box(), box(y=10, width=4), 1, {"Toe": 3}, 10, .1)


def test_missed_and_tangent_footprints_are_not_silent_passes(drive):
    for z in (3, 5):
        with pytest.raises(ValueError, match="misses|tangency"):
            _touch(box(), box(y=10, width=4, z=z), 1, {"Toe": 6}, 10, .1)


def test_common_interface_does_not_prove_the_drives_match(drive):
    req = Changeover(**inputs())
    other = list(drive)
    other[1] = box(x=-8, y=-16, z=-8, length=41, width=32, height=16)
    refs = [loaded(req.trials[0], drive, box()),
            loaded(req.trials[1], other, ribbed()["case"])]
    with pytest.raises(ValueError, match="body|drive solids|driver"):
        check_changeover(req, lambda t: refs[int(t.part_no == "narrow")])
