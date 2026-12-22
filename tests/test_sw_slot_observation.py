from types import SimpleNamespace as Obj

import pytest

from cadmcp.adapters.solidworks.slot_observation import measure


def assembly(tmp_path):
    paths = [tmp_path / f"{name}.SLDPRT" for name in ("Rod", "Slide")]
    parts = []
    for path in paths:
        filename = lambda p=path: str(p)
        parts.append(Obj(Name2=path.stem, ReferencedConfiguration="A", GetPathName=filename,
                         GetModelDoc2=lambda fn=filename: Obj(GetPathName=fn), IsSuppressed=lambda: False,
                         Transform2=Obj(ArrayData=[0, 1, 0, -1, 0, 0, 0, 0, 1, .011, -.02, .05, 1, 0, 0, 0])))
    model = Obj(GetComponents=lambda top: parts, ConfigurationManager=Obj(ActiveConfiguration=Obj(Name="Test")))
    def detect(*, locate):
        assert locate
        hit = dict(components=["Slide", "Rod"], volume_mm3=4, location=dict(centroid_mm=[1, 2, 3]))
        return dict(interferences=[hit], unconfirmed_interferences=[])
    return Obj(_qi=lambda x, _: x, model=model, measure_interferences=detect), parts, paths


def test_sw_capture_in_one_document(tmp_path):
    ex, parts, refs = assembly(tmp_path)
    result = measure(ex, tmp_path / "Phase.SLDASM", refs)
    obs = result["slot_observation"]
    assert obs["count"] == 1 and obs["name"] == "Phase"
    assert obs["hits"][0]["centroid_mm"] == [1, 2, 3]
    assert obs["transforms_mm"]["Slide"] == [[0, -1, 0, 11], [1, 0, 0, -20], [0, 0, 1, 50], [0, 0, 0, 1]]
    assert result["occurrences"]["Rod"]["configuration"] == "A"


@pytest.mark.parametrize("fault", ["moving", "scale", "configuration", "duplicate", "suppressed",
                                   "missing", "unmapped", "wrong_loaded_file"])
def test_sw_rejects_stale_or_ambiguous_components(tmp_path, fault):
    ex, parts, refs = assembly(tmp_path)
    first = parts[0]
    detect = ex.measure_interferences
    def changed(*, locate):
        result = detect(locate=locate)
        if fault == "moving":
            first.Transform2.ArrayData[9] += .001
        elif fault == "scale":
            first.Transform2.ArrayData[12] = 2
        elif fault == "configuration":
            first.ReferencedConfiguration = "B"
        elif fault == "duplicate":
            first.Name2 = "Slide"
        elif fault == "suppressed":
            first.IsSuppressed = lambda: True
        elif fault == "missing":
            first.GetModelDoc2 = lambda: None
        elif fault == "unmapped":
            result["interferences"][0]["components"][0] = "Other"
        else:
            first.GetModelDoc2 = parts[1].GetModelDoc2
        return result
    ex.measure_interferences = changed
    with pytest.raises(ValueError):
        measure(ex, tmp_path / "Phase.SLDASM", refs)
