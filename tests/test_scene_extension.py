"""An additive assembly change cannot replace or silently move the original solids."""
import hashlib
import json

import pytest

from cadmcp.learn.port_body import _cut
from cadmcp.learn.scene_extension import verify_scene_extension
from cadmcp.learn.slot_bridge import _box
from cadmcp.learn.step_pair import _bounds, _volume, _write_step

pytest.importorskip("OCP")
from OCP.BRep import BRep_Builder
from OCP.TopoDS import TopoDS_Compound
from cadmcp.learn.step_access import _cylinder


def snapshot(parts):
    builder, group = BRep_Builder(), TopoDS_Compound()
    builder.MakeCompound(group)
    for shape in parts.values():
        builder.Add(group, shape)
    return _write_step(group), {name: _bounds(shape) for name, shape in parts.items()}


def drilled(x=2.):
    return _cut(_box(-5, 5, -5, 5, 0, 2), _cylinder((x, 0, 0), (0, 0, 1), 1., -1, 3))


@pytest.fixture
def scenes():
    old = {"base": drilled(), "slide": _box(9, 12, 0, 4, 0, 1)}
    new = {"bar": _box(13, 18, -2, 1, 0, 1), "slide": old["slide"], "base": old["base"]}
    return old, new


def test_reordered_solids_and_register_with_json_roundtrip(scenes):
    old, new = scenes
    before, first = snapshot(old)
    after, second = snapshot(new)
    second = dict(reversed(second.items()))
    result = verify_scene_extension(before, after, first, json.loads(json.dumps(second)), {"bar"})
    json.dumps(result, allow_nan=False)
    assert result["passed"] and result["preserved"] == ["base", "slide"] and result["added"] == ["bar"]
    assert result["before_sha256"] == hashlib.sha256(before).hexdigest()
    assert result["after_sha256"] == hashlib.sha256(after).hexdigest()


def test_equal_mass_equal_box_different_void_is_rejected(scenes):
    old, new = scenes
    new["base"] = drilled(-2.)
    assert _volume(old["base"]) == pytest.approx(_volume(new["base"]))
    assert _bounds(old["base"]) == _bounds(new["base"])
    before, first = snapshot(old)
    after, second = snapshot(new)
    with pytest.raises(ValueError, match="base"):
        verify_scene_extension(before, after, first, second, {"bar"})


@pytest.mark.parametrize("error", ["extra", "missing", "renamed", "undeclared", "false_claim", "swapped",
                                   "moved", "changed_register", "coincident", "case_collision", "invalid_bounds"])
def test_no_addition_can_conceal_a_mismatch(scenes, error):
    old, new = scenes
    before, first = snapshot(old)
    _, second = snapshot(new)
    expected = {"bar"}
    if error == "extra":
        new["other"] = _box(40, 41, 0, 1, 0, 1)
    elif error == "missing":
        del new["bar"]
    elif error == "renamed":
        second["original"] = second.pop("base")
        expected.add("original")
    elif error == "undeclared":
        expected.clear()
    elif error == "false_claim":
        expected.add("base")
    elif error == "swapped":
        second["slide"], second["bar"] = second["bar"], second["slide"]
    elif error == "moved":
        new["slide"] = _box(10, 13, 0, 4, 0, 1)
        second["slide"] = _bounds(new["slide"])
    elif error == "changed_register":
        # Still close enough for the coarse bounds candidate filter.
        second["bar"] = ((13.0001, -2, 0), (18.0001, 1, 1))
    elif error == "coincident":
        new["bar"] = drilled(-2.)
        second["bar"] = second["base"]
    elif error == "case_collision":
        second["BASE"] = second.pop("bar")
        expected = {"BASE"}
    elif error == "invalid_bounds":
        first["base"] = ((0, 0, 0), (1, 2, float("nan")))
    after, _ = snapshot(new)
    with pytest.raises(ValueError):
        verify_scene_extension(before, after, first, second, expected)
