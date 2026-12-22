"""Read a saved assembly's bores and flat insert ends without starting SolidWorks."""
import math
from contextlib import nullcontext
from types import SimpleNamespace as Obj

import pytest

from cadmcp.adapters.solidworks.adapter import SolidWorksAdapter
from cadmcp.adapters.solidworks.executor import SwExecutor, _assembly_transform_data
from cadmcp.errors import CadError


POSE = [[0, 0, -1, 42], [0, 1, 0, 5.5], [1, 0, 0, 0], [0, 0, 0, 1]]


def _edge(z, radius=.004, *, start=None, end=None, axis=(0, 0, 1), xy=(0, .00925)):
    curve = Obj(IsCircle=lambda: True, CircleParams=(*xy, z, *axis, radius))
    return Obj(GetCurve=lambda: curve, GetStartVertex=lambda: start, GetEndVertex=lambda: end)


def _plane(edges, area=math.pi * .004**2, normal=(0, 0, -1)):
    surface = Obj(IsCylinder=lambda: False, IsPlane=lambda: True)
    return Obj(GetSurface=lambda: surface, Normal=normal, GetArea=lambda: area, GetEdges=lambda: edges)


def _cylinder(internal, radius=.004):
    surface = Obj(IsCylinder=lambda: True, CylinderParams=(0, .00925, 0, 0, 0, 1, radius))
    return Obj(GetSurface=lambda: surface, FaceInSurfaceSense=lambda: internal,
               GetEdges=lambda: [_edge(.003, radius), _edge(.015, radius)],
               GetArea=lambda: 2 * math.pi * radius * .012)


def _assembly(tmp_path, faces):
    # Avoid the adapter constructor: on Windows it connects to the application.
    adapter = object.__new__(SolidWorksAdapter)
    adapter.holes_via = "cut"
    file = tmp_path.resolve() / "Seat.SLDPRT"
    cfg = Obj(Name="Default")
    doc = Obj(ConfigurationManager=Obj(ActiveConfiguration=cfg), GetPathName=lambda: str(file),
              GetBodies2=lambda kind, visible: [Obj(GetFaces=lambda: faces)])
    component = Obj(Name2="Seat-1", ReferencedConfiguration="Default", GetModelDoc2=lambda: doc,
                    IsSuppressed=lambda: False, GetPathName=lambda: str(file),
                    Transform2=Obj(ArrayData=_assembly_transform_data(POSE)))
    components = [component]
    ex = Obj(model=Obj(GetComponents=lambda top_level: components), _qi=lambda obj, _: obj,
             _k=lambda _, default: default, _matches_assembly_transform=SwExecutor._matches_assembly_transform)
    adapter._open_documents = lambda: ()
    adapter._close_opened_documents = nullcontext
    adapter._native_document = lambda path, close_after: nullcontext(ex)
    return adapter, tmp_path / "Fixture.SLDASM", {"Seat": (file, POSE, "Default")}, components


def test_insert_reader_preserves_pose_and_distinguishes_bores_and_outer_walls(tmp_path):
    faces = [_cylinder(True, .00415), _cylinder(False), _plane([_edge(.003)]),
             _plane([_edge(.015)], normal=(0, 0, 1))]
    adapter, path, expected, _ = _assembly(tmp_path, faces)
    assert adapter.capabilities()["build_assembly.insert_sites"] == "partial"
    legacy = adapter.read_mounting_bores(path, expected)["Seat"]
    row = adapter.read_insert_faces(path, expected)["Seat"]
    assert set(legacy) == {"instance", "file", "configuration", "transform_mm", "cylinders"}
    assert row.keys() - legacy.keys() == {"disks", "outer_cylinders"}
    assert {k: row[k] for k in legacy} == legacy
    assert row["transform_mm"] == POSE
    inner, = row["cylinders"]
    outer, = row["outer_cylinders"]
    assert inner.keys() == outer.keys() and inner["radius_mm"] == 4.15
    assert outer["radius_mm"] == 4 and outer["area_mm2"] == pytest.approx(96 * math.pi)
    assert [r["center_mm"] for r in outer["circular_rims"]] == [[0, 9.25, 3], [0, 9.25, 15]]
    lower, upper = row["disks"]
    assert lower == dict(center_mm=[0, 9.25, 3], normal=[0, 0, -1], diameter_mm=8,
                         area_mm2=pytest.approx(16 * math.pi))
    assert upper["normal"] == [0, 0, 1]


def test_bore_only_path_never_reads_exterior_geometry_or_plane_edges(tmp_path):
    plane = Obj(GetSurface=lambda: Obj(IsCylinder=lambda: False))
    outer = Obj(GetSurface=lambda: Obj(IsCylinder=lambda: True), FaceInSurfaceSense=lambda: False)
    adapter, path, expected, _ = _assembly(tmp_path, [plane, outer, _cylinder(True)])
    assert len(adapter.read_mounting_bores(path, expected)["Seat"]["cylinders"]) == 1


def test_only_a_single_closed_circular_edge_of_full_disk_area_can_define_a_flat_end(tmp_path):
    faces = [_plane([]), _plane([_edge(0), _edge(0, .001)]), _plane([_edge(0, start=object())]),
             _plane([_edge(0, end=object())]), _plane([_edge(0)], area=math.pi * .004**2 * .98),
             _plane([Obj(GetCurve=lambda: Obj(IsCircle=lambda: False))]),
             Obj(GetSurface=lambda: Obj(IsCylinder=lambda: False, IsPlane=lambda: False))]
    adapter, path, expected, _ = _assembly(tmp_path, faces)
    assert not adapter.read_insert_faces(path, expected)["Seat"]["disks"]


@pytest.mark.parametrize("normal", [(0, 0, 0), (1, 0, 0), (0, 0, math.nan)])
def test_invalid_disk_orientation_is_not_replaced_by_curve_axis(tmp_path, normal):
    adapter, path, expected, _ = _assembly(tmp_path, [_plane([_edge(0)], normal=normal)])
    with pytest.raises(ValueError, match="normal"):
        adapter.read_insert_faces(path, expected)


@pytest.mark.parametrize("fault", ["duplicate", "suppressed", "loaded_file", "configuration", "pose"])
def test_insert_faces_require_the_same_unique_resolved_occurrence_as_mounting_bores(tmp_path, fault):
    adapter, path, expected, components = _assembly(tmp_path, [])
    component, = components
    if fault == "duplicate":
        components.append(component)
    elif fault == "suppressed":
        component.IsSuppressed = lambda: True
    elif fault == "loaded_file":
        component.GetModelDoc2().GetPathName = lambda: str(tmp_path / "Other.SLDPRT")
    elif fault == "configuration":
        component.GetModelDoc2().ConfigurationManager.ActiveConfiguration.Name = "Other"
    else:
        component.Transform2.ArrayData[9] += .002
    with pytest.raises(ValueError):
        adapter.read_insert_faces(path, expected)


def test_insert_reader_refuses_already_open_parts_before_reading_geometry(tmp_path):
    adapter, path, expected, _ = _assembly(tmp_path, [])
    adapter._open_documents = lambda: [expected["Seat"][0]]
    with pytest.raises(CadError, match="already loaded"):
        adapter.read_insert_faces(path, expected)


def test_read_shoulder_separates_a_full_floor_from_a_stepped_opening(tmp_path):
    # Seat at local X=17. The guide groove leaves an extra arc at the mouth.
    def rim(z, radius=.0066, **kw):
        return _edge(z, radius, xy=(.017, -.023), **kw)

    counterbore = _cylinder(True, .0066)
    counterbore.GetArea = lambda: 335.9e-6
    counterbore.GetEdges = lambda: [rim(.0011), rim(.0074, start=object()), rim(.0092, end=object())]
    shoulder = _plane([rim(.0011), rim(.0011, .0037, axis=(0, 0, -1))],
                      area=math.pi * (.0066**2 - .0037**2), normal=(0, 0, 1))
    adapter, path, expected, _ = _assembly(tmp_path, [counterbore, shoulder, _cylinder(False), _plane([_edge(0)])])
    row = adapter.read_shoulder_faces(path, expected)["Seat"]
    assert row.pop("annuli") == [dict(center_mm=[17, -23, 1.1], normal=[0, 0, 1], inner_diameter_mm=7.4,
                                      outer_diameter_mm=13.2, area_mm2=pytest.approx(math.pi * (6.6**2 - 3.7**2)))]
    assert row.pop("disks") == adapter.read_insert_faces(path, expected)["Seat"]["disks"]
    assert row == adapter.read_mounting_bores(path, expected)["Seat"]
    assert row["transform_mm"] == POSE
    assert len(row["cylinders"][0]["circular_rims"]) == 3
    assert "annuli" not in adapter.read_insert_faces(path, expected)["Seat"]


def test_combined_and_shoulder_readers_collect_the_same_single_flat_bore_end(tmp_path):
    from cadmcp.adapters.solidworks.hole_faces import _read_occurrence

    r = .00061875
    ring = _edge(-.0073, r, axis=(0, 0, -1))
    faces = [_plane([ring], math.pi*r*r, (0, 0, 1)), _plane([ring, ring]), _cylinder(False)]
    adapter, path, expected, components = _assembly(tmp_path, faces)
    with adapter._native_document(path, close_after=True) as ex:
        combined = _read_occurrence(ex, components[0], inserts=True, shoulders=True)
    shoulder = adapter.read_shoulder_faces(path, expected)["Seat"]
    assert "outer_cylinders" not in shoulder and len(combined["outer_cylinders"]) == 1
    assert combined["disks"] == shoulder["disks"]
    disk, = shoulder["disks"]
    assert disk == dict(center_mm=[0, 9.25, -7.3], normal=[0, 0, 1], diameter_mm=1.2375,
                        area_mm2=pytest.approx(math.pi * .61875**2))


def test_shoulder_never_combines_edges_across_faces_or_accepts_incomplete_rings(tmp_path):
    area = math.pi * (.0047**2 - .0026**2)
    inner, outer = _edge(0, .0026), _edge(0, .0047)
    faces = [
        _plane([inner], area), _plane([outer], area),
        _plane([inner, outer, _edge(0, .0002, xy=(.003, .00925))], area),
        _plane([inner, Obj(GetCurve=lambda: Obj(IsCircle=lambda: False))], area),
        _plane([inner, _edge(0, .0047, start=object())], area),
        _plane([_edge(0, .0026, end=object()), outer], area),
        _plane([inner, _edge(0, .0047, xy=(.0001, .00925))], area),
        _plane([inner, _edge(.0001, .0047)], area),
        _plane([inner, _edge(0, .0047, axis=(1, 0, 0))], area),
        _plane([inner, outer], area, normal=(0, 1, 0)),
        _plane([inner, outer], area, normal=(0, 0, math.nan)),
        _plane([inner, outer], area * .98), _plane([inner, outer], math.nan),
        _plane([inner, inner], area), _plane([inner, _edge(0, math.nan)], area),
        _plane([inner, _edge(0, -.0047)], area),
    ]
    adapter, path, expected, _ = _assembly(tmp_path, faces)
    assert adapter.read_shoulder_faces(path, expected)["Seat"]["annuli"] == []


def test_shoulder_reader_keeps_only_complete_internal_conical_bands(tmp_path):
    def band(edges, internal=True):
        surface = Obj(IsCylinder=lambda: False, IsPlane=lambda: False, IsCone=lambda: True)
        return Obj(GetSurface=lambda: surface, GetArea=lambda: 5.791714430e-6,
                   GetEdges=lambda: edges, FaceInSurfaceSense=lambda: internal)

    rims = [_edge(0, .0021), _edge(.0003375, .0017625)]
    faces = [band(rims), band(rims, False), band(rims[:1]), band([rims[0], _edge(0, start=object())])]
    adapter, path, expected, _ = _assembly(tmp_path, faces)
    cone, = adapter.read_shoulder_faces(path, expected)["Seat"]["cones"]
    assert cone["area_mm2"] == pytest.approx(5.791714430)
    assert [rim["radius_mm"] for rim in cone["circular_rims"]] == [2.1, 1.7625]
    assert "cones" not in adapter.read_mounting_bores(path, expected)["Seat"]


def test_shoulder_reader_checks_saved_configuration(tmp_path):
    adapter, path, expected, components = _assembly(tmp_path, [])
    components[0].GetModelDoc2().ConfigurationManager.ActiveConfiguration.Name = "Other"
    with pytest.raises(ValueError, match="configuration"):
        adapter.read_shoulder_faces(path, expected)
