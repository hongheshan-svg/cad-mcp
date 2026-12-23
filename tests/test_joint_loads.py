from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from cadmcp.changeset import _sha256
from cadmcp.errors import CadError
from cadmcp.gateway.service import CadService, Target
from cadmcp.part_comparison import MassFrame


def frame(**changes):
    return dict(dict(sha256="a"*64, configuration="A", configurations=["A"], material="Test", database="test",
                     mass_kg=2., volume_mm3=1000000., bodies=[dict(volume_mm3=1000000., area_mm2=60000.)],
                     override_mass=False, center_mm=[0., 0., 0.], solid_center_mm=[0., 0., 0.],
                     inertia_diagonal_kg_m2=[.008, .006, .004]), **changes)


def member():
    return dict(instance="Plate", frame=frame(), referenced_sha256="a"*64, configuration="A",
                assembly_from_part_mm=[[1,0,0,100],[0,1,0,0],[0,0,1,0],[0,0,0,1]])


@pytest.mark.parametrize("changes", [dict(solid_center_mm=[0,0,.01]), dict(override_mass=True),
                                      dict(inertia_diagonal_kg_m2=[1.,1.,3.]), dict(material=""),
                                      dict(center_mm=[0,float("nan"),0])])
def test_invalid_mass_inputs(changes):
    with pytest.raises(ValidationError):
        MassFrame.model_validate(frame(**changes))


def test_workspace_boundary_and_identity(tmp_path):
    path = tmp_path / "part.SLDPRT"
    path.write_bytes(b"test")
    service = CadService.__new__(CadService)
    service._session = lambda: SimpleNamespace(target_id="sw", work=tmp_path)
    report = frame(sha256=_sha256(path), configurations=["A","B"])
    service.targets = {"sw": Target("sw", SimpleNamespace(measure_mass_frame=lambda *_: report))}
    assert service.measure_mass_frame(path.name,"A")["mass_frame"]["mass_kg"] == 2
    for config in (None, "B"):
        with pytest.raises(CadError):
            service.measure_mass_frame(path.name,config)
    path.write_bytes(b"different")
    with pytest.raises(CadError):
        service.measure_mass_frame(path.name,"A")
    with pytest.raises(CadError):
        service.measure_mass_frame("../outside.SLDPRT","A")
