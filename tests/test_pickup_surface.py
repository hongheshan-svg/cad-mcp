import math

import pytest

from cadmcp.ir.assembly_resolve import matmul, rotate_xyz, translate
from test_guide_travel import box


def request(turn=180):
    def head(k, pose):
        cups = [dict(name=k+str(x), lip_local_mm=[0, 0, 0], product_local_mm=[x, 0, 0],
                     cup_world_mm=translate(x, 0, 0), normal_local=[0, 1, 0]) for x in (-6, 6)]
        ref = dict(name="cap", configuration="a", sha256="1"*64,
                   held_world_mm=translate(0, 0, 0), target_world_mm=pose)
        return dict(occurrence=k, station=k, plate="seat"+k, contact=ref, cups=cups, bore_mm=2)
    export = dict(native="cap.SLDPRT", native_sha256="1"*64, configuration="a", step="cap.step", sha256="2"*64)
    return dict(source=head("A", translate(0, 0, 0)),
                destination=head("B", matmul(translate(20, 0, 0), rotate_xyz(0, turn, 0))),
                basis="test", products=dict(cap=export), tolerance_mm=.01, travel_world_mm=[20, 0, 0],
                radius_mm=1, sampled_radius_mm=1, radial_reserve_mm=.1, pitch_trials_mm=[11, 10, 8],
                min_web_mm=2)


def cap():
    pytest.importorskip("OCP")
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut

    return BRepAlgoAPI_Cut(box(-10, -3, -4, 20, 3, 8), box(6.8, -.15, -.3, .5, 1, .6)).Shape()
