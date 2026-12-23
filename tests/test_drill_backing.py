import pytest

from cadmcp.changeset import _sha256
from cadmcp.gateway import server
from cadmcp.ir import DrawingSpec, PartSpec
from cadmcp.ir.resolve import resolve_part


def source(face="top", x=0):
    part = PartSpec(name="TestBlock", title="Test", part_no="P0", material="AL6061",
                    base=dict(type="extrude", thickness=13.5,
                              profile=dict(shape="rect", width=46, height=34, center=[x, 0])),
                    features=[dict(feature="hole", name="Points", face=face, type="simple", size=4.6,
                                   depth=12.75, drill_point_angle=118, drill_point_breakthrough=True,
                                   diameter_tolerance=dict(lower=0, upper=.024),
                                   pilot_depth_tolerance=dict(lower=-.06, upper=.06),
                                   positions=[[x-9.5, 0], [x+9.5, 0]])])
    drawing = DrawingSpec(model=part.name, overall_plus_minus_mm={"z": .05})
    return part, drawing


def choice(t=6.5, d=6.4, cost=10, risk=1, m=1, i=1):
    return dict(thickness_mm=t, relief_diameter_mm=d, total_cost_minor=cost, residual_risk=risk,
                manufacturing_difficulty=m, installation_difficulty=i)
