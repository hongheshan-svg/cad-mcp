import asyncio
import base64
import gzip
import hashlib

import pytest

from cadmcp.ir.assembly_resolve import identity, rotate_xyz
from cadmcp.learn.contact_sweep import contact_sweep
from test_guide_travel import box


def _request(tmp_path):
    pytest.importorskip("OCP")
    from cadmcp.learn.bench_export import _roundtrip

    def source(name, solid):
        native = tmp_path/(name+".SLDPRT")
        native.write_bytes(name.encode())
        step = tmp_path/(name+".step")
        step.write_bytes(_roundtrip({name: solid})[1])
        return dict(native=str(native), native_sha256=hashlib.sha256(native.read_bytes()).hexdigest(),
                    step=str(step), sha256=hashlib.sha256(step.read_bytes()).hexdigest(), configuration="test")

    route = dict(project="test", revision="1", configuration="active", basis="trial", start_options=["+X", "-X"],
                 steps=[dict(station="A", index_deg=0, saved="+X", checks=["lift"], basis="a",
                             feeds=[dict(component="Bottle", marker="+X", incoming="+X", basis="test")]),
                        dict(station="B", index_deg=0, saved="-X", checks=["load"], basis="b")])
    seat = dict(source=source("seat", box(-12, -8, 3, 24, 16, 4)), pose_mm=identity())
    end = dict(source=source("end", box(-7, -4, -1, 2, 8, 4)), pose_mm=identity())
    spec = dict(basis="test", lift_mm=8, down="+Z", supported="Bottle", export_step=True,
                products=dict(Bottle=source("body", box(-3, -2, 0, 6, 4, 3))),
                start=dict(station="A", origin_world_mm=[0, 0, 0], saved_mm=dict(Bottle=identity()),
                           fixed=dict(plate=seat), support="plate"),
                finish=dict(station="B", origin_world_mm=[60, 0, 0], saved_mm=dict(Bottle=rotate_xyz(0, 0, 180)),
                            fixed=dict(plate=seat, stop=end), support="plate"),
                slide=dict(component="Bottle", fixture="stop", toward="-X", limit_mm=4))
    return route, spec


def test_curved_box_can_be_disproved_only_with_interval_coverage():
    pytest.importorskip("OCP")
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeSphere

    ball = BRepPrimAPI_MakeSphere(5).Shape()
    corner = box(4, 4, 9, 1, 1, 1)
    path = (0., 0., 20.)
    assert contact_sweep(ball, corner, path)["status"] == "unresolved"
    assert contact_sweep(ball, corner, path, curve_budget=1)["status"] == "unresolved"
    clear = contact_sweep(ball, corner, path, curve_budget=128)
    assert clear["status"] == "no_nominal_overlap" and clear["separated_curves"]
    assert not clear["clearance_verified"]
    conflict = contact_sweep(ball, box(2, 2, 9, 1, 1, 1), path, curve_budget=128)
    assert conflict["status"] != "no_nominal_overlap"
