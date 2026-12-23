import math
from contextlib import nullcontext
from types import SimpleNamespace

import anyio
import pytest
from pydantic import ValidationError

from cadmcp.adapters.solidworks.socket_measurement import measure
from cadmcp.changeset import _sha256
from cadmcp.errors import CadError
from cadmcp.gateway.drawing_pool import ProjectDrawings
from cadmcp.gateway.server import init
from cadmcp.gateway.service import CadService, Target
from cadmcp.socket_access import SocketAccess
from cadmcp.socket_measurement import SocketProbe, check_socket
import retired_entries as retired


def probe(**changes):
    return SocketProbe(**(dict(mouth_mm=[7., 11., -5.], inward=[0, -1, 0], radius_mm=4.2,
                               depths_mm=[.4, 2.2, 3.6]) | changes))


def walls(width=5.98273164):
    rows = []
    for i in range(6):
        a = i*math.pi/3 + .4
        normal = [math.cos(a), 0., math.sin(a)]
        hits = [[v-width/2*n for v, n in zip(c, normal)] for c in probe().centers()]
        rows.append(dict(normal=normal, hits_mm=hits))
    return rows


def access(**changes):
    args = dict(basis="trial", socket_flats_min_mm=6., straight_start_mm=0., straight_end_mm=3.8,
                insertion_mm=3.1, depth_error_mm=.15, engagement_min_mm=2.4, bottom_gap_mm=.25,
                centering_mm=.022, phase_error_deg=.25, passage_gap_mm=.15, withdrawal_mm=6.,
                drivers=[dict(code="test", cost=1, straight_mm=10., flats_max_mm=5.93, tail=[])],
                layers=[], preassembly_excludes=[])
    return SocketAccess(**(args | changes))


def test_probe_only_narrows_and_preserves_unverified_status():
    data = check_socket(probe(), walls(), access())
    assert data["sampled_flats_mm"] == 5.9827316
    assert data["status"] == "hold" and not data["continuous_wall_verified"]
    assert data["access"]["installed"] is None
    assert data["access"]["candidates"][0]["socket_insertion_window"] == dict(min_mm=2.95, max_mm=3.2)
    assert data["input_access"]["socket_flats_min_mm"] == 6.
    assert not data["production_release"]
    tighter = access(straight_start_mm=.5, straight_end_mm=3.4, socket_flats_min_mm=5.97)
    assert check_socket(probe(), walls(), tighter)["access"]["request"] == tighter.model_dump(mode="json")
    assert check_socket(probe(), walls(), access(straight_start_mm=3.6))["reason"] == "no_common_depth"
    assert check_socket(probe(), walls(), access(centering_mm=.015))["access"]["installed"] == 0


@pytest.mark.parametrize("changes", [dict(inward=[0, 2, 0]), dict(depths_mm=[1, 1]),
                                     dict(depths_mm=[1, .1]), dict(depths_mm=[0, .1])])
def test_invalid_sampling(changes):
    with pytest.raises(ValidationError):
        probe(**changes)


@pytest.mark.parametrize("fault", ["missing", "duplicate", "clipped", "extra", "offset", "outside", "reversed"])
def test_bad_measurement(fault):
    rows = walls()
    if fault == "missing":
        rows[0]["hits_mm"].pop()
    if fault == "duplicate":
        rows[-1] = rows[0]
    if fault == "clipped":
        rows[1]["hits_mm"][0][1] += .05
    if fault == "extra":
        rows.append(rows[0])
    if fault == "offset":
        rows[0] = walls(6.02)[0]
    if fault == "reversed":
        rows[1]["normal"] = [-q for q in rows[1]["normal"]]
    with pytest.raises(ValueError):
        check_socket(probe(radius_mm=2.9 if fault == "outside" else 4.2), rows)


def test_partial_inner_wall_cannot_be_masked_by_wider_hex():
    inner = walls(5.1)[0]
    inner["hits_mm"][0][1] -= .2
    with pytest.raises(ValueError, match="closer partial"):
        check_socket(probe(), [*walls(), inner])


def _point(depth, radius, degrees=0.):
    angle = .4 + math.radians(degrees)
    return (7. + radius*math.cos(angle), 11. - depth, -5. + radius*math.sin(angle))


@pytest.mark.parametrize("depth", [0., .1, 2.1, 3.25])
def test_boundary_blocks_before_cost_ranking(depth):
    big, = access().drivers
    small = big.model_copy(update=dict(code="small", flats_max_mm=5.5, cost=2.))
    req = access(drivers=[big, small], centering_mm=0., phase_error_deg=0.)
    pt = _point(depth, 3.3, 30)
    measured = check_socket(probe(), walls(), req, boundary_points=[pt])
    result = measured["access"]
    assert result["preassembly"] == result["installed"] == 1
    large, narrow = result["candidates"]
    assert large["boundary_witness"]["point_mm"] == pt
    assert "boundary_witness" not in narrow
    for stage in ("preassembly", "installed"):
        assert large[stage]["failures"] == ["socket_boundary"]
        assert not large[stage]["feasible"] and narrow[stage]["feasible"]


def test_boundary_rotation_eccentricity_and_axial_clipping():
    def screen(depth=1., radius=2.977, angle=0., phase=0., offset=0.):
        req = access(socket_flats_min_mm=6.2, centering_mm=offset, phase_error_deg=phase)
        return check_socket(probe(), walls(6.25), req, boundary_points=[_point(depth, radius, angle)])

    assert screen()["status"] == "review_only"
    assert screen(offset=.012)["status"] == "hold"  # tangent to the flat
    assert screen(depth=-.001, radius=0.)["status"] == "review_only"
    assert screen(depth=3.251, radius=0.)["status"] == "review_only"
    assert screen(radius=3.32, angle=25.)["status"] == "review_only"
    assert screen(radius=3.32, angle=25., phase=1.5)["status"] == "review_only"
    assert screen(radius=3.32, angle=25., phase=2.)["status"] == "hold"
    assert screen(radius=5.93/math.sqrt(3)+.025, angle=30., offset=.025)["status"] == "hold"
    assert screen(radius=5.93/math.sqrt(3)+.026, angle=30., offset=.025)["status"] == "review_only"
    assert screen(radius=0.)["status"] == "hold"


def test_solidworks_measurement_units_and_configuration(tmp_path):
    path = tmp_path/"M8.SLDPRT"
    path.write_bytes(b"part")
    def plane(row):
        def closest(*xyz):
            if xyz == tuple(v/1000 for v in probe().mouth_mm):
                return [0., 0., 0., 0., 0.]
            i = [tuple(v/1000 for v in p) for p in probe().centers()].index(xyz)
            return [v/1000 for v in row["hits_mm"][i]] + [0., 0.]
        return SimpleNamespace(GetSurface=lambda: SimpleNamespace(IsPlane=lambda: True),
                               Normal=row["normal"], GetClosestPointOn=closest, GetEdges=lambda: [])
    vertex = SimpleNamespace(GetPoint=lambda: [.007, .010, -.005])
    edge = SimpleNamespace(GetStartVertex=lambda: vertex, GetEndVertex=lambda: None)
    cone = SimpleNamespace(GetSurface=lambda: SimpleNamespace(IsPlane=lambda: False),
                           GetEdges=lambda: [edge], GetClosestPointOn=lambda *args: [.007, .011, -.005, 0., 0.])
    body = SimpleNamespace(GetFaces=lambda: [plane(row) for row in walls()] + [cone])
    model = SimpleNamespace(ConfigurationManager=SimpleNamespace(ActiveConfiguration=SimpleNamespace(Name="A")),
                            GetConfigurationNames=lambda: ["A", "B"], GetBodies2=lambda *args: [body])
    ex = SimpleNamespace(model=model, _qi=lambda item, kind: item, _k=lambda *args: 0)
    def opened(file, **kwargs):
        assert file == path and kwargs["readonly"] and kwargs["close_after"]
        return nullcontext(ex)
    adapter = SimpleNamespace(_close_opened_documents=nullcontext, _native_document=opened,
                              sw=SimpleNamespace(GetOpenDocumentByName=lambda _: None))
    result = measure(adapter, path, "A", probe())
    assert check_socket(probe(), result["walls"])["sampled_flats_mm"] == 5.9827316
    assert (7., 10., -5.) in result["boundary_points"] and (7., 11., -5.) in result["boundary_points"]
    for config in (None, "B"):
        with pytest.raises(CadError):
            measure(adapter, path, config, probe())
    adapter.sw.GetOpenDocumentByName = lambda _: object()
    with pytest.raises(CadError):
        measure(adapter, path, "A", probe())


def test_readback_reserve_and_exclusive_worker_limit(monkeypatch):
    pool = ProjectDrawings(dict(native_step_mb=512))
    adapter = SimpleNamespace(memory_reserve_mb=5200, memory_hard_limit_mb=2048,
                              memory_status=lambda: dict(hard_limit_mb=2048, committed_mb=1536))
    available = dict(available_ram_mb=9000, available_commit_mb=5711)
    monkeypatch.setattr("cadmcp.gateway.drawing_pool._available", lambda: available)
    with pytest.raises(CadError) as error:
        pool.require_document_headroom(adapter)
    assert error.value.details["required_available_mb"] == 5712
    available["available_commit_mb"] += 1
    with pytest.raises(CadError) as error:
        pool.require_document_headroom(adapter)
    assert error.value.details["hard_limit_mb"] == 2048
    adapter.memory_hard_limit_mb = 0
    pool.require_document_headroom(adapter)


def test_mcp_read_only_workspace_and_identity(tmp_path, monkeypatch):
    monkeypatch.setattr("cadmcp.gateway.drawing_pool._available", lambda: dict(available_commit_mb=10000))
    path = tmp_path/"M8.SLDPRT"
    path.write_bytes(b"part")
    svc = CadService.__new__(CadService)
    svc.drawing_pool = ProjectDrawings()
    svc._session = lambda: SimpleNamespace(target_id="sw", work=tmp_path)
    report = dict(sha256=_sha256(path), configuration="A", configurations=["A", "B"], walls=walls(),
                  boundary_points=[(7., 10., -5.)])
    svc.targets = {"sw": Target("sw", SimpleNamespace(measure_socket=lambda *_: report))}
    server = retired.init(svc)

    async def invoke():
        tools = {tool.name: tool for tool in await server.list_tools()}
        assert tools["cad_measure_socket"].annotations.read_only_hint
        result = await server.call_tool("cad_measure_socket", dict(file=path.name, configuration="A",
                                        probe=probe().model_dump(mode="json"), access=access().model_dump(mode="json")))
        assert result.structured_content["status"] == "hold"
        assert result.structured_content["boundary_points_checked"] == 1
        assert result.structured_content["sha256"] == _sha256(path)
    anyio.run(invoke)
    for config in (None, "B"):
        with pytest.raises(CadError):
            svc.measure_socket(path.name, probe(), config)
    with pytest.raises(CadError):
        svc.measure_socket("../other.SLDPRT", probe(), "A")
    path.write_bytes(b"changed")
    with pytest.raises(CadError):
        svc.measure_socket(path.name, probe(), "A")
