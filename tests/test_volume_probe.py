from types import SimpleNamespace as Obj

import pytest

from cadmcp.adapters.solidworks import interference_check as check
from cadmcp.errors import CadError


class Body:
    def __init__(self):
        self.scale = 1

    def GetMassProperties(self, density):
        s = self.scale
        return (s, 2*s, 0, s**3)

    def ApplyTransform(self, transform):
        self.scale = transform[12]
        return True


def sample(monkeypatch, *, fail=False):
    def part(name):
        path = name + ".SLDPRT"
        doc = Obj(GetPathName=lambda: path, ConfigurationManager=Obj(ActiveConfiguration=Obj(Name="A")))
        return Obj(Name2=name, IsSuppressed=lambda: False, ReferencedConfiguration="A",
                   GetModelDoc2=lambda: doc, GetPathName=lambda: path)

    ex = Obj(model=Obj(GetComponents=lambda top: [part("a"), part("b")]),
             _qi=lambda value, kind: value, pythoncom=Obj(), math=Obj(CreateTransform=lambda data: data),
             sw=Obj(GetModeler=lambda: object()))

    def kernel(ex, modeler, left, right, coincident):
        assert left.scale == right.scale
        s = left.scale
        if fail and s == 5:
            raise ValueError("no body")
        return dict(regions=[dict(volume_mm3=.003 if s == 1 else .0002*s**3)])

    monkeypatch.setattr(check, "_single_solid", lambda ex, c: Body())
    monkeypatch.setattr(check, "_kernel_result", kernel)
    return ex, dict(interferences=[dict(components=["b", "a"], volume_mm3=.0035)],
                    unconfirmed_interferences=[])


def test_normalizes_cubic_scale_and_keeps_original_hit(monkeypatch):
    ex, measurement = sample(monkeypatch)
    probe = check.probe_volume(ex, ("a", "b"), measurement)
    assert [r["scale"] for r in probe["trials"]] == [1, 2, 5, 10]
    assert probe["native_to_scaled_ratio"] == pytest.approx(15)
    assert probe["scaled_relative_spread"] < 1e-12
    assert probe["assembly_volume_mm3"] == measurement["interferences"][0]["volume_mm3"] == .0035
    assert not probe["production_release"]


def test_incomplete_scale_does_not_erase_other_results(monkeypatch):
    ex, measurement = sample(monkeypatch, fail=True)
    probe = check.probe_volume(ex, ("a", "b"), measurement)
    assert probe["status"] == "incomplete" and "native_to_scaled_ratio" not in probe
    assert probe["trials"][2]["error"] == "no body"
    assert probe["trials"][3]["normalized_mm3"] == pytest.approx(.0002)
    measurement["unconfirmed_interferences"] = measurement["interferences"]
    with pytest.raises(ValueError, match="confirmed"):
        check.probe_volume(ex, ("a", "b"), measurement)


def test_transform_must_scale_mass_and_center():
    body = Body()
    body.ApplyTransform = lambda data: True
    with pytest.raises(ValueError, match="centroid"):
        check._scale_copy(Obj(math=Obj(CreateTransform=lambda data: data)), body, 5)


def test_requires_distinct_pair_in_workspace(svc):
    with pytest.raises(CadError, match="two distinct"):
        svc.interference(name="Assembly", volume_probe=("a", "b"))
    with pytest.raises(CadError, match="two distinct"):
        svc.interference(file="Assembly.SLDASM", volume_probe=("a", "a"))
    with pytest.raises(CadError, match="slot capture"):
        svc.interference(file="Assembly.SLDASM", volume_probe=("a", "b"), capture_slot_pose=True)


@pytest.mark.parametrize("case", ["ok", "wrong_config", "redirect", "scale", "hidden", "duplicate"])
def test_read_pair_occurrence_pose(tmp_path, monkeypatch, case):
    from cadmcp.adapters.solidworks import workspace_subassembly

    monkeypatch.setattr(workspace_subassembly, "solid_bounds", lambda ex, parts: [(0, 1)]*3)

    def component(name):
        path = tmp_path / f"{name}.SLDPRT"
        cfg = Obj(ActiveConfiguration=Obj(Name="B" if case == "wrong_config" else "A"))
        doc = Obj(GetPathName=lambda: str(path), ConfigurationManager=cfg)
        data = [0., 1., 0., -1., 0., 0., 0., 0., 1., .01, 0., -.005, 2 if case == "scale" else 1]
        return Obj(Name2=name, IsSuppressed=lambda: False, GetSuppression2=lambda: 2, ReferencedConfiguration="A",
                   GetModelDoc2=lambda: doc, IsHidden=lambda _: case == "hidden", Transform2=Obj(ArrayData=data),
                   GetPathName=lambda: str(tmp_path/"other.SLDPRT" if case == "redirect" else path))

    names = ("body", "cap")
    components = [component(k) for k in names]
    if case == "duplicate":
        components.append(components[0])
    ex = Obj(model=Obj(GetComponents=lambda _: components), _qi=lambda x, _: x)
    refs = {tmp_path/f"{k}.SLDPRT" for k in names}
    if case == "ok":
        result = check.read_pair(ex, names, refs)
        assert result["body"]["pose"][:3] == [[0, -1, 0, 10], [1, 0, 0, 0], [0, 0, 1, -5]]
        assert result["cap"]["extrema_mm"] == [0, 1]*3
    else:
        with pytest.raises(ValueError):
            check.read_pair(ex, names, refs)
