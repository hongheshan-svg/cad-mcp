import asyncio
import math
from types import SimpleNamespace

import pytest

from cadmcp.adapters.solidworks import side_locator as sw
from cadmcp.changeset import _sha256
from cadmcp.gateway.drawing_pool import ProjectDrawings
from cadmcp.gateway.server import init
from cadmcp.gateway.service import CadService, Target
from cadmcp.ir.assembly_resolve import identity, rotate_xyz, translate
from cadmcp.locator_discovery import plan, summarize
from cadmcp.side_locator import LocatorPair


def pair(pose=None):
    return LocatorPair(base=dict(instance="Base", configuration="A", pose=identity(), sha256="0"*64),
                       mate=dict(instance="Mate", configuration="B", pose=pose or identity(), sha256="1"*64))


def wall(a, b, diameter=6, *, blind=False):
    length = math.dist(a, b)
    z = [(y-x)/length for x, y in zip(a, b)]
    return dict(area_mm2=math.pi*diameter*length, rims=[
        dict(center_mm=a, axis=z, normal=[-v for v in z], radius_mm=diameter/2, disk=False),
        dict(center_mm=b, axis=z, normal=[(-1 if blind else 1)*v for v in z], radius_mm=diameter/2, disk=blind)])


def holes():
    return [wall([0, y, 0], [0, y, -7], 8, blind=True) for y in (-20, 20)]


def test_automatic_common_tangents_reject_back_side_and_clip_both_patches(monkeypatch):
    fixture = pair(translate(5, 0, 0))
    walls = holes()
    study = plan(fixture, walls)
    assert study["flat_bottom_count"] == 2 and len(study["trials"]) == 2
    box = [(-1, -50, -15), (20, 50, 80)]

    def extreme(ex, body, direction):
        return min(sum(a*b for a, b in zip(pt, direction)) for pt in box)

    spans = [[[1.5, 23], [45, 67]], [[3, 25], [47, 80]]]
    monkeypatch.setattr(sw, "_extreme", extreme)
    monkeypatch.setattr(sw, "_spans", lambda *_: dict(body_count=1, extreme_mm=-1, spans_mm=spans))

    def run():
        measured = sw._scan(SimpleNamespace(), [object()], study)
        return summarize(fixture, walls, study, measured)

    report = run()
    assert report["excluded_side_directions"] == {"not_at_outer_plane": 1}
    candidate, = report["side_candidates"]
    assert candidate["shared_projected_spans_mm"] == [[3, 23], [47, 67]]
    data = candidate["measurement_request"]
    assert data["toward"] == [1, 0, 0] and data["projection_mm"] == 80
    assert not report["production_release"] and not report["purchase_authorized"]
    spans[1] = [[25, 39]]
    assert run()["excluded_side_directions"]["no_shared_axial_range"] == 1
    spans[1] = []
    assert run()["excluded_side_directions"]["missing_tangent_face"] == 1
    box[1] = (20, 50, -1)
    assert run()["excluded_side_directions"]["behind_mouth"] == 1


def test_only_complete_coplanar_equal_bores_make_a_trial():
    for other in [wall([0, 20, 0], [0, 20, -7], 6, blind=True),
                  wall([0, 20, 1], [0, 20, -7], 8, blind=True),
                  wall([0, 20, -7], [0, 20, 0], 8, blind=True),
                  wall([0, 20, 0], [0, 20, -7], 8)]:
        assert plan(pair(), [holes()[0], other])["trials"] == []
    one, two = holes()
    two["area_mm2"] *= .8
    assert not plan(pair(), [one, two])["trials"]
    with pytest.raises(ValueError, match="too many"):
        plan(pair(), [wall([0, i*10, 0], [0, i*10, -7], blind=True) for i in range(20)])


def test_three_axial_walls_require_both_ends_and_the_same_diameter():
    fork = [wall([-11, 0, 0], [-20, 0, 0]), wall([20, 0, 0], [11, 0, 0])]
    full = wall([0, 11, 0], [0, -11, 0])
    pose = rotate_xyz(0, 0, -90)

    def run(*segments):
        request = pair(pose)
        study = plan(request, fork)
        report = summarize(request, fork, study, dict(supports=[], mate_walls=segments, body_count=1))
        assert report["side_candidates"] == [] and report["base_flat_bottom_bores"] == 0
        return report["passage_candidates"]

    passage, = run(full)
    assert passage["wall_lengths_mm"] == [9, 22, 9] and passage["total_span_mm"] == 40
    assert not run(full, full)
    assert not run(wall([0, 11, 0], [0, -10, 0]))
    assert not run(wall([0, 11, 0], [0, -11, 0], 6.1))
    assert not run(wall([0, 11, 0], [0, -11, 0], blind=True))
    pose[2][3] = .1
    assert not run(full)
