from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest

from cadmcp.catalogs.fastener import CatalogRequest
from cadmcp.hex_trial import compare_import, compare_trial, hex_trial
from cadmcp.ir.assembly_resolve import matmul, rotate_xyz, translate
from cadmcp.learn.step_pair import _read
from cadmcp.through_fastening import plate_solids
from test_fastener_step import evaluate, source
from test_flange_redesign import redesign


def setup(tmp_path):
    q = redesign(tmp_path)
    q["step_models"] = dict(b2=source(tmp_path, "bolt", bolt=True, reverse=True),
                            n2=source(tmp_path, "nut", land=13))
    return CatalogRequest(**q), evaluate(q)


def test_maps_every_pose_and_requires_two_measured_steps(tmp_path):
    request, result = setup(tmp_path)
    plan = hex_trial(request, result)
    assert "AI" == plan["assembly_drawing"]["title_block"]["designer"]
    assert len(plan["jobs"]) == 2 and len(plan["assembly"]["components"]) == 10
    assert plan["assembly"]["components"][2]["source"] == "file:TrialHexBolt.SLDPRT"
    assert "禁止投产" in str(plan["assembly_drawing"]["notes"])
    result["sample_fit"]["missing"] = ["bolt"]
    with pytest.raises(ValueError, match="both measured"):
        hex_trial(request, result)


def test_readback_keeps_thread_overlaps_pending_and_catches_swaps(tmp_path):
    request, result = setup(tmp_path)
    plan = hex_trial(request, result)
    shapes = plate_solids(request, dict(result["pair"], trial=result["trial"]))
    for role, item in plan["sources"].items():
        shapes[role] = _read(Path(request.step_models[item["key"]].file).read_bytes())
    refs = SimpleNamespace(**{k: SimpleNamespace(native=k+".SLDPRT", configuration="Default") for k in shapes})
    parts = {}
    for item in plan["assembly"]["components"]:
        key, place = item["id"], item["place"]
        role = {"Mate": "plate", "Source": "ring"}.get(key, key.lower()[:-1])
        matrix = matmul(translate(*place["offset"]), rotate_xyz(*place["rotate"]))
        parts[key] = (getattr(refs, role).native, "Default", matrix)
    hits = [dict(components=[a["second"], a["first"]], volume_mm3=a["volume_mm3"])
            for a in plan["sample_fit"]["unresolved_thread_overlaps"]]
    clash = dict(ok=True, method="exact", count=4, interferences=hits, unconfirmed_interferences=[],
                 references=[k+".SLDPRT" for k in shapes])

    def verify():
        return compare_trial(plan, refs, (parts, shapes), clash, shapes)

    report = verify()
    assert report["matched"] and not report["thread_verified"] and report["status"] == "hold"
    hits[1]["volume_mm3"] += .1
    assert "Bolt2_Nut2_volume" in verify()["issues"]
    hits[0]["components"][0] = "Source"
    assert "unexpected_interference" in verify()["issues"]
    parts["Bolt3"] = parts["Nut3"]
    assert "Bolt3_pose" in verify()["issues"]
    clash["unconfirmed_interferences"] = [deepcopy(hits[0])]
    with pytest.raises(ValueError, match="exact interference"):
        verify()


def test_reverse_volume_conflict_is_not_a_match(monkeypatch):
    from cadmcp.learn import step_pair

    monkeypatch.setattr(step_pair, "_volume", lambda shape: 100.)
    monkeypatch.setattr(step_pair, "_common", lambda a, b: 100. if a == "source" else 100.003)
    check = compare_import("source", "back")
    assert not check["matched"]
    assert check["reverse_common_mm3"] == 100.003 and check["common_mm3"] == 100.


def test_import_restores_preferences_even_when_import_fails(tmp_path):
    from cadmcp.adapters.solidworks.step_part import _direct_import

    template = tmp_path/"template.prtdot"
    template.touch()
    prefs = {1: True, 2: "original", 3: True}

    def set_template(key, value):
        prefs[key] = value
        return True

    app = SimpleNamespace(GetUserPreferenceToggle=prefs.get, SetUserPreferenceToggle=prefs.__setitem__,
                          GetUserPreferenceStringValue=prefs.get, SetUserPreferenceStringValue=set_template,
                          _app=SimpleNamespace(CommandInProgress=True), GetDocumentCount=lambda: 0)
    constants = SimpleNamespace(swMultiCAD_Enable3DInterconnect=1, swDefaultTemplatePart=2,
                                swAlwaysUseDefaultTemplates=3)
    adapter = SimpleNamespace(sw=app, constants=constants, templates={"part": str(template)})
    with pytest.raises(ValueError, match="import error"):
        with _direct_import(adapter):
            assert not prefs[1] and prefs[2] == str(template)
            raise ValueError("import error")
    assert prefs[1] and prefs[2] == "original" and app._app.CommandInProgress


def test_prepare_publishes_only_verified_pair(tmp_path):
    from threading import Lock
    from cadmcp.errors import CadError
    from cadmcp.gateway.hex_trial import prepare
    from cadmcp.policy import Policy

    request, _ = setup(tmp_path)
    work = tmp_path/"work"
    work.mkdir()
    names = {}
    fail_nut = True

    def create(src, dest, props):
        dest.write_bytes(src.read_bytes())
        names[dest] = SimpleNamespace(native_configuration="Default", kind="standard",
                                      title=props["Description"], material=props["Material"], part_no=props["PartNo"])

    def export(dest, config, back):
        assert config == "Default"
        if fail_nut and dest.stem.endswith("Nut"):
            dest = dest.with_name("TrialHexBolt.SLDPRT")
        back.write_bytes(dest.read_bytes())

    adapter = SimpleNamespace(import_step_part=create, read_component_source=lambda dest, _: names[dest],
                              export_contact_step=export)
    session = SimpleNamespace(target_id="sw", work=work, root=tmp_path, log=lambda *args: None)
    target = SimpleNamespace(adapter=adapter, lock=Lock())
    service = SimpleNamespace(_session=lambda: session, _target=lambda tid: target,
                              policy=Policy(tmp_path/"ws", tmp_path/"released", read_allow=[tmp_path]),
                              drawing_pool=SimpleNamespace(require_document_headroom=lambda *a, **kw: None))
    with pytest.raises(CadError, match="equivalence"):
        prepare(service, request)
    assert not list(work.iterdir())
    fail_nut = False
    out = prepare(service, request)
    assert out["ok"] and {p.name for p in work.iterdir()} == {"TrialHexBolt.SLDPRT", "TrialHexNut.SLDPRT"}
    with pytest.raises(CadError, match="trial file exists"):
        prepare(service, request)
