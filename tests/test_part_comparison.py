from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from cadmcp.adapters.solidworks.part_properties import _rigid_matrix, coincidence, measure
from cadmcp.changeset import _sha256
from cadmcp.errors import CadError
from cadmcp.gateway.service import CadService, Target
from cadmcp.part_comparison import PartReading, compare_parts


def reading(key="a", **changes):
    return dict(dict(configuration="cut", configurations=["cut"], sha256=key * 64, mass_kg=.027,
                     volume_mm3=10000, material="AL6061", database="shop", override_mass=False,
                     bodies=[dict(volume_mm3=10000, area_mm2=600)]), **changes)


def compare(**changes):
    return compare_parts(PartReading(**reading()), PartReading(**reading("b", **changes)))


def test_equal_volume_does_not_clear_material_area_or_mass():
    assert not compare(database="reference")["issues"]
    assert compare(database="reference")["database_changed"]
    report = compare(mass_kg=.071, bodies=[dict(volume_mm3=10000, area_mm2=555)])
    assert report["checks"]["volume"] and not report["release"]
    assert set(report["issues"]) == {"surface_area", "mass", "effective_density"}
    assert report["density_kg_m3"] == pytest.approx([2700, 7100])
    assert "volume" not in compare(volume_mm3=10000.0001)["issues"]
    assert "volume" in compare(volume_mm3=10000.00011)["issues"]


@pytest.mark.parametrize("changes,issue", [
    ({"mass_kg": .00001}, "replica.unit_density"), ({"material": ""}, "replica.material_unknown"),
    ({"material": "6061"}, "material_label"), ({"override_mass": True}, "replica.mass_override"),
    ({"bodies": [{"volume_mm3": 10001, "area_mm2": 600}]}, "replica.solid_volume"),
    ({"bodies": [{"volume_mm3": 5000, "area_mm2": 300}] * 2}, "replica.multiple_bodies"),
    ({"sha256": "a" * 64}, "same_file_content"),
])
def test_distinct_review_reasons(changes, issue):
    assert issue in compare(**changes)["issues"]


@pytest.mark.parametrize("changes", [
    dict(mass_kg=True), dict(volume_mm3=0), dict(volume_mm3=float("inf")), dict(mass_kg=float("nan")),
    dict(bodies=[]), dict(override_mass=0), dict(configurations=["cut", "cut"]), dict(configuration="wrong"),
])
def test_invalid_property_records_are_not_comparable(changes):
    with pytest.raises(ValueError):
        compare(**changes)


def test_measure_from_closed_part_mass_before_geometry(tmp_path):
    events = []
    path = tmp_path / "plate.SLDPRT"
    path.write_bytes(b"plate")

    class Properties:
        OverrideMass = False

        @property
        def Mass(self):
            events.append("mass")
            return .027

        @property
        def Volume(self):
            events.append("volume")
            return .00001

    body = SimpleNamespace(GetMassProperties=lambda density: (0, 0, 0, .00001, .0006))
    model = SimpleNamespace(Extension=SimpleNamespace(CreateMassProperty=Properties),
                            ConfigurationManager=SimpleNamespace(ActiveConfiguration=SimpleNamespace(Name="cut")),
                            GetConfigurationNames=lambda: ["cut"], GetMaterialPropertyName2=lambda *_: ("AL6061", "shop"),
                            GetBodies2=lambda *_: events.append("geometry") or [body])
    ex = SimpleNamespace(_qi=lambda p, _: p, _k=lambda _, k: k, model=model)

    def opened(p, **kwargs):
        assert p == path.resolve() and kwargs == dict(readonly=True, close_after=True, configuration="cut")
        return nullcontext(ex)

    adapter = SimpleNamespace(sw=SimpleNamespace(GetOpenDocumentByName=lambda _: None),
                              _native_document=opened, _close_opened_documents=nullcontext)
    assert measure(adapter, path, "cut") == reading(sha256=_sha256(path))
    assert events == ["mass", "volume", "geometry"]
    adapter.sw.GetOpenDocumentByName = lambda _: model
    with pytest.raises(CadError, match="closed"):
        measure(adapter, path, "cut")


def test_gateway_checks_session_config_and_file_during_second_read(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    a, b = work / "A.SLDPRT", work / "B.SLDPRT"
    a.write_bytes(b"a")
    b.write_bytes(b"b")
    mutate = False

    def native(path, config):
        if path == b and mutate:
            a.write_bytes(b"changed")
        return reading(sha256=_sha256(path), configurations=["cut", "weld"] if path == a else ["cut"])

    target = Target("sw", SimpleNamespace(measure_part_properties=native))
    svc = CadService.__new__(CadService)
    svc._session = lambda: SimpleNamespace(target_id="sw", work=work)
    svc.targets = {"sw": target}
    compare_saved = svc.compare_part_properties
    assert not compare_saved(a.name, b.name, "cut")["issues"]
    target.adapter.compare_part_solids = lambda paths, configs: {"status": "no_match"}
    assert compare_saved(a.name, b.name, "cut")["issues"] == ["solid_coincidence"]
    target.adapter.compare_part_solids = lambda paths, configs: {"status": "matched"}
    guards = []
    target.adapter.guard_native_builds = True
    svc.drawing_pool = SimpleNamespace(require_document_headroom=guards.append)
    assert not compare_saved(a.name, b.name, "cut")["release"]
    assert guards == [target.adapter] * 3  # two mass readings, then the shape comparison
    for wrong in (None, "weld"):
        with pytest.raises(CadError, match="configuration"):
            compare_saved(a.name, b.name, wrong)
    with pytest.raises(CadError, match="workspace"):
        compare_saved("../outside", b.name)
    with pytest.raises(CadError, match="distinct"):
        compare_saved(a.name, a.name)
    mutate = True
    with pytest.raises(CadError, match="identity"):
        compare_saved(a.name, b.name, "cut")


def test_rigid_matrix_direction_units_and_rejection():
    data = [1, 0, 0, 0, 0, -1, 0, 1, 0, 0, -.0125, 0, 1]
    assert _rigid_matrix(data) == [[1, 0, 0, 0], [0, 0, 1, -12.5], [0, -1, 0, 0], [0, 0, 0, 1]]
    for i, value in [(0, -1), (1, .00001), (9, float("inf")), (12, 2)]:
        assert _rigid_matrix([*data[:i], value, *data[i+1:]]) is None


@pytest.mark.parametrize("answer,status", [
    ((False, None), "no_match"), ((True, None), "unavailable"), (None, "unavailable"),
    ((True, SimpleNamespace(ArrayData=[1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1])), "matched"),
])
def test_compare_closed_body_copies(answer, status):
    calls = []
    body = SimpleNamespace(GetCoincidenceTransform2=lambda other, _: answer)
    model = SimpleNamespace(ConfigurationManager=SimpleNamespace(ActiveConfiguration=SimpleNamespace(Name="cut")),
                            GetBodies2=lambda *_: [SimpleNamespace(Copy=lambda: calls.append("copy") or body)])
    ex = SimpleNamespace(_qi=lambda p, _: p, _k=lambda _, k: k, model=model, pythoncom=SimpleNamespace(com_error=OSError))
    adapter = SimpleNamespace(sw=SimpleNamespace(GetOpenDocumentByName=lambda _: None),
                              _native_document=lambda *_a, **_k: nullcontext(ex), _close_opened_documents=nullcontext)
    assert coincidence(adapter, ["a", "b"], ["cut", "cut"])["status"] == status
    assert calls == ["copy", "copy"]
    with pytest.raises(CadError, match="configuration"):
        coincidence(adapter, ["a", "b"], ["cut", "weld"])


def test_batch_density_separates_databases_and_flags_same_display_name():
    from cadmcp.gateway.server import cad_review_material_batch
    from cadmcp.part_comparison import MaterialBatch

    samples = [
        dict(code="x", reading=reading()),
        dict(code="alias", reading=reading()),
        dict(code="y", reading=reading("b", mass_kg=.028)),
        dict(code="z", reading=reading("c", database="other", mass_kg=.026)),
        dict(code="different", reading=reading("d", material="6061")),
    ]
    report = cad_review_material_batch(MaterialBatch(samples=samples))
    assert report["unique"] == 4 and report["samples"] == 5
    assert report["conflicting_labels"] == ["AL6061"] and not report["production_release"]
    group = report["materials"][1]
    assert group["count"] == 3 and group["range_kg_m3"] == pytest.approx([2600, 2800])
    other, shop = group["databases"]
    assert not other["conflict"] and shop["conflict"]
    assert shop["readings"][0]["codes"] == ["alias", "x"]


def test_batch_rejects_conflicting_identity_and_excludes_unusable_properties():
    from cadmcp.part_comparison import MaterialBatch, review_material_batch

    values = [reading(), reading(mass_kg=.026), reading("b", override_mass=True),
              reading("c", material=" "), reading("d", volume_mm3=9990),
              reading("e", mass_kg=.00001), reading("f", bodies=reading()["bodies"]*2),
              reading(configuration="other", configurations=["other"])]
    report = review_material_batch(MaterialBatch(samples=[dict(code="x", reading=v) for v in values]))
    assert report["materials"][0]["count"] == 1
    assert not report["conflicting_labels"]
    assert {i for row in report["excluded"] for i in row["issues"]} == {
        "inconsistent_readback", "mass_override", "material_unknown", "solid_volume",
        "unit_density", "multiple_bodies"}
    with pytest.raises(ValueError):
        MaterialBatch(samples=[])


def test_identical_archived_densities_can_all_differ_from_project_library():
    from cadmcp.part_comparison import MaterialBatch, review_material_batch

    samples = [dict(code=k, reading=reading(k, material="45#", mass_kg=.071)) for k in "ab"]
    samples.extend([dict(code="c", reading=reading("c", material="45", mass_kg=.071)),
                    dict(code="d", reading=reading("d")),
                    dict(code="e", reading=reading("e", material="S45C", override_mass=True))])
    report = review_material_batch(MaterialBatch(samples=samples))
    assert report["conflicting_labels"] == []
    assert report["library_differences"] == ["45#"]
    assert report["missing_library_grades"] == ["45"]
    groups = {group["material"]: group for group in report["materials"]}
    assert groups["AL6061"]["library_status"] == "match"
    comparison = groups["45#"]["databases"][0]["readings"][0]["density_review"]
    assert comparison["model_minus_library_kg"] == pytest.approx(-.0075)
    assert "S45C" not in groups and not report["production_release"]
