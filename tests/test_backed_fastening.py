import base64
from copy import deepcopy
import hashlib

import pytest

from cadmcp.gateway import server
from cadmcp.ir.assembly_resolve import identity
from cadmcp.learn.bench_export import _roundtrip
from cadmcp.learn.socket_head import socket_head
from test_adjuster_relief import invoke
from test_backed_joint import _block, _parts, AXES


def _pin(tmp, name, solid):
    data = _roundtrip({name: solid})[1]
    path = tmp/(name+".step")
    path.write_bytes(data)
    return dict(file=str(path), sha256=hashlib.sha256(data).hexdigest())


def _screw(tmp, length):
    code = f"Sample{length}"
    body = socket_head(6., length, 10., 3.5, head_chamfer=.2, tip_chamfer=.3, key_width=3.,
                       key_depth=1.9, key_point=.8, bottom="relieved")
    return dict(source=_pin(tmp, code, body), basis="test",
                external=dict(part_no=code, diameter_mm=6., pitch_mm=1., starts=1, hand="right",
                              basis="test", full_form_mm=[.5, length-1]),
                length_mm=length, length_error_mm=.15)


@pytest.fixture
def request_data(svc, monkeypatch, tmp_path):
    monkeypatch.setattr(server, "_svc", svc)
    svc.policy.read_allow.append(tmp_path)
    parts = {k: dict(part=_pin(tmp_path, k, s), pose=identity()) for k, s in
             zip(("clamped", "tapped", "backing"), _parts(), strict=True)}
    return dict(**parts, axes_mm=AXES, neighbors={}, basis="fixture", currency="CNY",
                internal=dict(part_no="Tap", basis="test", diameter_mm=6., pitch_mm=1., starts=1,
                              hand="right", full_form_mm=[.5, 7.5]),
                required_overlap_mm=4., pilot_mm=5., grip_error_mm=.1, thickness_loss_mm=.1,
                face_error_mm=.05, face_reserve_mm=.1, radial_loss_mm=.05, bearing_min_mm=1.,
                stop_reserve_mm=.5, options=[_screw(tmp_path, 14)], export_code="Sample14", unresolved=[],
                tools=dict(basis="gauges", socket_flats_min_mm=2.99, straight_start_mm=.2, straight_end_mm=1.8,
                           insertion_mm=1.5, depth_error_mm=.05, engagement_min_mm=1., bottom_gap_mm=.1,
                           centering_mm=.01, phase_error_deg=.1, passage_gap_mm=.1, follow_mm=30., withdrawal_mm=6.,
                           drivers=[dict(code="A", flats_max_mm=2.9, straight_mm=25., cost=0, tail=[]),
                                    dict(code="B", flats_max_mm=3., straight_mm=25., cost=0, tail=[])]))
