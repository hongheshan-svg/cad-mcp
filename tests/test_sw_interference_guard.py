"""A temporary-body check is meaningful only for the same two saved occurrences."""
import hashlib
from types import SimpleNamespace as NS

import pytest

from cadmcp.adapters.solidworks.interference_check import recheck_possible_interference


def _pair(tmp_path, *, overlap=True):
    calls = []

    def part(name, offset):
        file = tmp_path / (name + ".SLDPRT")
        file.write_bytes(name.encode())
        doc = NS(GetPathName=lambda: str(file), GetSaveFlag=lambda: False,
                 ConfigurationManager=NS(ActiveConfiguration=NS(Name="Short")))
        body = NS(Copy=lambda: NS(ApplyTransform=lambda transform: calls.append(transform) or True))
        return NS(Name2=name+"-1", GetPathName=doc.GetPathName, GetModelDoc2=lambda: doc,
                  ReferencedConfiguration="Short", GetSuppression2=lambda: 2,
                  GetBodies3=lambda *args: ((body,), (0,)),
                  Transform2=NS(ArrayData=[0., 1., 0., -1., 0., 0., 0., 0., 1., offset, -.002, .003, 1.]))

    first, second = part("Guide", .002), part("Slide", .012)
    state = NS(parts=[first, second], calls=calls, change=lambda: None)

    def measure(left, right, coincident, *outputs):
        assert left is not right and not coincident
        calls.append("kernel")
        state.change()
        body = NS(GetMassProperties=lambda density: (0., 0., 0., 1.25e-9),
                  GetBodyBox=lambda: (-.001, -.001, -.001, .001, .001, .001))
        return True, (), (), (body,) if overlap else ()

    state.ex = NS(_qi=lambda obj, interface: obj, _k=lambda key, default: default,
                  pythoncom=NS(com_error=OSError),
                  sw=NS(GetModeler=lambda: NS(CheckInterferenceBetweenTwoBodies=measure)))
    return state


@pytest.mark.parametrize("overlap", [False, True])
def test_independent_recheck_reports_exact_file_and_pose_for_each_instance(tmp_path, overlap):
    s = _pair(tmp_path, overlap=overlap)
    # Two occurrences can legitimately use one definition.
    a, b = s.parts
    b.GetModelDoc2, b.GetPathName = a.GetModelDoc2, a.GetPathName
    b.Name2 = "Joint-1/Guide-1"
    result = recheck_possible_interference(s.ex, s.parts)
    assert result["status"] == ("positive_volume" if overlap else "no_positive_volume")
    assert result["volume_mm3"] == pytest.approx(1.25 if overlap else 0.)
    assert s.calls == [a.Transform2, b.Transform2, "kernel"]
    for row, component, x in zip(result["occurrences"], s.parts, (2, 12), strict=True):
        assert row["instance"] == component.Name2 and row["configuration"] == "Short"
        assert row["file"] == str(tmp_path/"Guide.SLDPRT")
        assert row["sha256"] == hashlib.sha256(b"Guide").hexdigest()
        assert row["matrix_mm"] == [[0, -1, 0, x], [1, 0, 0, -2], [0, 0, 1, 3], [0, 0, 0, 1]]


@pytest.mark.parametrize("fault", [
    "duplicate", "missing", "redirect", "relative", "dirty", "unknown_save", "blank", "active",
    "no_doc", "suppressed", "lightweight", "wrong_state", "scale", "mirror", "nan", "skew",
])
def test_untrusted_pair_does_not_reach_modeler(tmp_path, fault):
    s = _pair(tmp_path)
    first, second = s.parts
    doc = second.GetModelDoc2()
    data = second.Transform2.ArrayData
    if fault == "duplicate":
        second.Name2 = first.Name2.upper()
    elif fault == "missing":
        second.GetPathName = doc.GetPathName = lambda: str(tmp_path/"Missing.SLDPRT")
    elif fault == "redirect":
        doc.GetPathName = first.GetPathName
    elif fault == "relative":
        doc.GetPathName = lambda: "Slide.SLDPRT"
    elif fault in ("dirty", "unknown_save"):
        doc.GetSaveFlag = lambda: True if fault == "dirty" else None
    elif fault == "blank":
        second.ReferencedConfiguration = doc.ConfigurationManager.ActiveConfiguration.Name = ""
    elif fault == "active":
        doc.ConfigurationManager.ActiveConfiguration.Name = "Long"
    elif fault == "no_doc":
        second.GetModelDoc2 = lambda: None
    elif fault in ("suppressed", "lightweight", "wrong_state"):
        second.GetSuppression2 = lambda: {"suppressed": 0, "lightweight": 1, "wrong_state": 5}[fault]
    elif fault == "scale":
        data[12] = .99
    elif fault == "mirror":
        data[8] = -1
    elif fault == "nan":
        data[10] = float("nan")
    elif fault == "skew":
        data[3] = .03
    result = recheck_possible_interference(s.ex, s.parts)
    assert result["status"] == "unmeasured" and result["reason"] and not s.calls
    assert "volume_mm3" not in result and "regions" not in result
    if fault == "active":
        assert "Short" in result["reason"] and "Long" in result["reason"]


@pytest.mark.parametrize("fault", ["bytes", "file", "name", "configuration", "dirty", "moved", "rotated", "state"])
@pytest.mark.parametrize("overlap", [True, False])
def test_change_during_modeler_disqualifies_even_a_clear_result(tmp_path, fault, overlap):
    s = _pair(tmp_path, overlap=overlap)
    first, second = s.parts
    doc = first.GetModelDoc2()

    def mutate():
        if fault == "bytes":
            (tmp_path/"Guide.SLDPRT").write_bytes(b"other")
        elif fault == "file":
            first.GetPathName = doc.GetPathName = second.GetPathName
        elif fault == "name":
            first.Name2 = "Guide-2"
        elif fault == "configuration":
            first.ReferencedConfiguration = doc.ConfigurationManager.ActiveConfiguration.Name = "Long"
        elif fault == "dirty":
            doc.GetSaveFlag = lambda: True
        elif fault == "moved":
            first.Transform2.ArrayData[9] += .00001
        elif fault == "rotated":
            first.Transform2.ArrayData[:6] = [1., 0., 0., 0., 1., 0.]
        elif fault == "state":
            first.GetSuppression2 = lambda: 3

    s.change = mutate
    result = recheck_possible_interference(s.ex, s.parts)
    assert s.calls[-1] == "kernel"
    assert result["status"] == "unmeasured" and result["reason"]
    assert not {"volume_mm3", "regions", "face_counts"}.intersection(result)


def test_wrong_transform_used_only_while_placing_temporary_body(tmp_path):
    s = _pair(tmp_path)
    first = s.parts[0]
    old = first.GetBodies3

    def changed(*args):
        first.Transform2.ArrayData[9] += .01
        return old(*args)

    first.GetBodies3 = changed
    result = recheck_possible_interference(s.ex, s.parts)
    assert result["status"] == "unmeasured" and "copying" in result["reason"]
    assert not s.calls
