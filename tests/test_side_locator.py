from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from cadmcp.changeset import _sha256
from cadmcp.errors import CadError
from cadmcp.gateway.drawing_pool import ProjectDrawings
from cadmcp.gateway.service import CadService, Target
from cadmcp.ir.assembly_resolve import identity, rotate_xyz, translate
from cadmcp.side_locator import InstalledSideLocator, SideLocator, review, trimmed_spans


def sample(**changes):
    args = dict(basis="geometry trial",
                base=dict(instance="A", pose=identity(), configuration="machined", sha256="a"*64),
                mate=dict(instance="B", pose=translate(9, 0, 0), configuration="machined", sha256="b"*64),
                mouths_mm=[[0, 0, 0]], outward=[0, 0, 1], toward=[1, 0, 0],
                trial_diameter_mm=12, projection_mm=40)
    return SideLocator(**{**args, **changes})


def cylinder():
    def rim(z):
        return dict(radius_mm=6, center_mm=[0, 0, z], axis=[0, 0, -1], normal=[0, 0, 1], disk=z != 0)
    return dict(area_mm2=527.787566, rims=[rim(-14), rim(0)])


def support(x=-3, spans=None):
    return dict(body_count=3, extreme_mm=x, spans_mm=[[[2.5, 31]] if spans is None else spans])


def test_trim_recess_hole_and_finite_probe():
    x = 6
    lines = [[(x, -11, z), (x, 11, z)] for z in (2.5, 31)]
    circles = [((x, 0, 17), 3)]

    def closest(p):
        z = p[2]
        if 2.5 <= z <= 31 and abs(z-17) >= 3:
            return p
        return x, 0, 2.5

    def intervals(length):
        return trimmed_spans((x, 0, 0), (0, 0, 1), (1, 0, 0), length, lines, circles, closest)

    assert intervals(40) == [[2.5, 14], [20, 31]]
    assert intervals(2.5) == []
    assert intervals(6) == [[2.5, 6]]
    lines.append([(x, 0, 21), (x, 0, 31)])
    assert intervals(40) == [[2.5, 14], [20, 21]]


@pytest.mark.parametrize("x, result", [(-3, "nominal_tangency"), (-3.2, "crosses_support_plane"), (-2.7, "gap")])
def test_plane_status_does_not_authorize_selection(x, result):
    r = review(sample(), [cylinder()], support(x))
    assert r["sites"][0]["status"] == result
    assert r["sites"][0]["plane_gap_limits_mm"] is None
    assert r["sites"][0]["projected_length_mm"] == 28.5
    assert not any(r[k] for k in ("purpose_confirmed", "purchase_authorized", "fit_verified",
                                  "production_release", "assembly_pose_verified"))


def test_limits_and_disconnected_intervals():
    req = sample(distance_error_mm=.04, diameter_limits_mm=(11.98, 12.03))
    report = review(req, [cylinder()], support(spans=[[3, 7], [5, 9], [14, 15]]))
    site, = report["sites"]
    assert site["projected_length_mm"] == 7 and site["projected_spans_mm"] == [[3, 9], [14, 15]]
    assert site["plane_gap_limits_mm"] == pytest.approx([-.055, .05])
    assert review(req, [cylinder()], support(spans=[]))["sites"][0]["status"] == "no_projected_face"


def test_coordinate_frame_and_rejected_evidence():
    req = sample()
    req.mate.pose = rotate_xyz(0, 90, 0)
    assert req.in_mate() == ([(0, 0, 0)], (-1, 0, 0), (0, 0, 1))
    for change in (dict(toward=[0, 0, -1]), dict(mouths_mm=[[0, 0, 0], [1, 0, 0]]),
                   dict(projection_mm=-1), dict(diameter_limits_mm=[10, 11])):
        with pytest.raises(ValidationError):
            sample(**change)
    for change in (dict(disk=False), dict(center_mm=[1, 0, -14]), dict(normal=[0, 0, -1])):
        wall = cylinder()
        wall["rims"][0].update(change)
        with pytest.raises(ValueError, match="flat-bottom"):
            review(sample(), [wall], support())
    with pytest.raises(ValueError, match="flat-bottom"):
        review(sample(), [cylinder(), cylinder()], support())


def test_identity_and_recheck_after_second_read(tmp_path, monkeypatch):
    monkeypatch.setattr("cadmcp.gateway.drawing_pool._available", lambda: dict(available_commit_mb=10000))
    req = sample()
    paths = [tmp_path / f"{x.instance}.SLDPRT" for x in (req.base, req.mate)]
    for member, path in zip((req.base, req.mate), paths):
        path.write_bytes(member.instance.encode())
        member.sha256 = _sha256(path)
    svc = CadService.__new__(CadService)
    svc.drawing_pool = ProjectDrawings()
    svc._session = lambda: SimpleNamespace(target_id="sw", work=tmp_path)
    change = False

    def measure(path, member, request, *, base):
        if change and not base:
            paths[0].write_bytes(b"changed")
        return dict(sha256=_sha256(path), configuration="machined", data=[cylinder()] if base else support())

    svc.targets = {"sw": Target("sw", SimpleNamespace(measure_side_locator=measure))}
    args = (*[path.name for path in paths], req)
    assert svc.measure_side_locators(*args)["sites"][0]["status"] == "nominal_tangency"
    assembly = tmp_path / "pair.SLDASM"
    assembly.write_bytes(b"assy")
    bound = InstalledSideLocator(assembly_file=assembly.name, assembly_configuration="Assembled",
                                 base_instance="Sub/A", mate_instance="B",
                                 **req.model_dump(exclude={"base", "mate"}))
    tree = dict(ok=True, configuration="Assembled", suppressed=[],
                native_sha256={str(p): _sha256(p) for p in [assembly, *paths]},
                locations=[dict(path=name.split("/"), definition=f"{p}|machined", matrix_mm=m.pose)
                           for name, p, m in zip(["Sub/A", "B"], paths, (req.base, req.mate))])
    svc.read_assembly_structure = lambda file: tree
    installed = (*args[:2], bound)
    report = svc.measure_side_locators(*installed)
    assert report["assembly_pose_verified"] and report["assembly"]["sha256"] == _sha256(assembly)
    assert report["request"]["base"]["instance"] == "Sub/A"
    assert report["sites"][0]["status"] == "nominal_tangency"
    with pytest.raises(CadError, match="reference"):
        svc.measure_side_locators(args[1], args[0], bound)
    for override in (dict(suppressed=[["Sub"]]), dict(configuration="other"),
                     dict(locations=tree["locations"]*2), dict(locations=tree["locations"][1:])):
        with pytest.raises(ValueError):
            bound.bind({**tree, **override}, paths)
    assembly.write_bytes(b"changed")
    with pytest.raises(CadError, match="assembly changed"):
        svc.measure_side_locators(*installed)
    req.mate.configuration = "wrong"
    with pytest.raises(CadError, match="configuration"):
        svc.measure_side_locators(*args)
    req.mate.configuration = "machined"
    change = True
    with pytest.raises(CadError, match="changed during"):
        svc.measure_side_locators(*args)
    with pytest.raises(CadError, match="digest"):
        svc.measure_side_locators(*args)
