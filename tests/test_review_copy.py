import json
from contextlib import nullcontext
from pathlib import Path
from shutil import copyfile
from types import SimpleNamespace as Obj

import pytest

from cadmcp.changeset import _sha256
from cadmcp.errors import CadError
from cadmcp.gateway.review_copy import check_copy, prepare_copy
from cadmcp.ir.assembly_resolve import identity


def evidence(folder):
    root = str(folder / "Unit.SLDASM")
    native = [dict(path=[], definition=root+"|C")]
    locations = []
    hashes = {root: _sha256(Path(root))}
    for member in ("A", "B"):
        file = folder / (member+".SLDPRT")
        hashes[str(file)] = _sha256(file)
        row = dict(path=[member], definition=str(file)+"|C")
        native.append(row)
        locations.append(dict(row, matrix_mm=identity()))
    structure = dict(ok=True, configuration="C", suppressed=[], native=native, locations=locations, native_sha256=hashes)
    hit = dict(components=["A", "B"], volume_mm3=1, location=dict(centroid_mm=[1]*3, body_box_mm=[0]*3+[2]*3))
    check = dict(ok=True, file=root, method="exact", count=1, interferences=[hit], unconfirmed_interferences=[],
                 references=list(hashes)[1:], native_sha256=hashes)
    return structure, check


def write(path, item):
    path.write_text(json.dumps(item), encoding="utf-8")
    return Obj(file=str(path), sha256=_sha256(path))


def test_portable_hold(tmp_path):
    old, local, work = (tmp_path / name for name in ("old", "new", "work"))
    for folder in (old, local, work):
        folder.mkdir()
    for file in ("Unit.SLDASM", "A.SLDPRT", "B.SLDPRT"):
        (old / file).write_text(file, encoding="utf-8")
    structure, check = evidence(old)
    pose = write(old / "pose.json", structure)
    hits = write(old / "hits.json", check)
    policy = Obj(check_read=lambda path: None)
    plan = prepare_copy(policy, pose, hits, None)
    for name in plan["files"]:
        copyfile(old/name, local/name)
        copyfile(old/name, work/name)
    old.rename(tmp_path / "offline")
    manifest = write(local/"review.json", plan["manifest"])
    reads = []
    svc = Obj(policy=Obj(check_read=reads.append))
    result = check_copy(svc, manifest, False, None)
    assert not result["cold_checked"] and not result["production_release"]
    args = result["change_begin"]
    assert {str(old/f): str(local/f) for f in ("A.SLDPRT", "B.SLDPRT")} == args["reference_map"]
    session = Obj(target_id="sw", work=work, src=local, reference_map=args["reference_map"], initial_rebindings={},
                  source_paths={Path(f).name: f for f in args["sources"]})
    history = []
    adapter = Obj(cad="solidworks", single_project=lambda: nullcontext(5), project_memory=lambda pid: nullcontext(),
                  require_idle_readback=lambda: None, release_project_references=history.append)
    cold, current = evidence(work)
    inputs = Obj(native_sha256=plan["files"], references={work/"Unit.SLDASM": set(work.glob("*.SLDPRT"))},
                 external=Obj(digests={}))
    svc._session = lambda: session
    svc._target = lambda tid: Obj(adapter=adapter, lock=nullcontext())
    svc._work_file = lambda name, **kw: work/name
    svc._prepare_native_readback = lambda *a: inputs
    svc.drawing_pool = Obj(require_document_headroom=lambda *a, **kw: None)
    svc.read_assembly_structure = lambda name: cold
    svc.interference = lambda **kw: current
    verified = check_copy(svc, manifest, True, None)
    assert verified["cold_checked"] and verified["interference_count"] == 1
    assert verified["status"] == "hold" and not verified["motion_authorized"]
    assert all(path.parent == local for path in reads)
    current["interferences"][0]["location"]["centroid_mm"][0] += .1
    with pytest.raises(CadError, match="changed interference"):
        check_copy(svc, manifest, True, None)
    inputs.external.digests[old/"A.SLDPRT"] = "a"*64
    with pytest.raises(CadError, match="external"):
        check_copy(svc, manifest, True, None)
    assert history == [5, 5, 5]
    (local/"B.SLDPRT").write_text("altered", encoding="utf-8")
    with pytest.raises(CadError, match="changed"):
        check_copy(svc, manifest, False, None)
    manifest.sha256 = "0"*64
    with pytest.raises(CadError, match="digest"):
        check_copy(svc, manifest, False, None)
