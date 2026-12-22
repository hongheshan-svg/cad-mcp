import json
import os

import pytest

from cadmcp.changeset import _sha256
from cadmcp.errors import CadError
from cadmcp.gateway import station_input
from cadmcp.learn.file_learning import FileLearning
from cadmcp.policy import Policy


def part(path, data=b"abc", **opts):
    path.write_bytes(data)
    return dict(file=str(path), method="mount/v1", configuration="A") | opts


def plan(root, *units, completed=()):
    request = FileLearning(candidates=[dict(source=str(i), items=u) for i, u in enumerate(units)],
                           completed=completed)
    return station_input.file_learning(Policy(root, root/"released"), request)


def record(path, items, finding="measured at rest"):
    rows = [dict(source=r["source"], item=r["item"], fingerprint=r["fingerprint"],
                 status="learned", finding=finding) for r in items]
    path.write_text(json.dumps(dict(format="cadmcp-file-learning-v1", records=rows)), encoding="utf8")
    return dict(file=str(path), sha256=_sha256(path))


def test_content_not_location_and_only_changed_dependencies(tmp_path):
    a = part(tmp_path/"a.sldprt")
    b = part(tmp_path/"renamed.SLDPRT")
    base = part(tmp_path/"base.sldprt", b"xyz")
    pair = part(tmp_path/"pair.sldasm", depends_on={"L": "jaw", "base": "base"})
    first = dict(jaw=a, base=base, pair=pair)
    second = dict(jaw=b, base=base, pair=pair)
    result = plan(tmp_path, first, second)
    assert result["files_checked"] == 4
    assert result["counts"] == dict(study=3, await_result=3, reuse=0, verify_input=0)
    assert result["design_checks_required"] and not any(result[k] for k in
        ("geometry_verified", "production_release", "motion_authorized", "purchase_authorized"))
    ref = record(tmp_path/"done.json", result["items"][:3])
    hits = plan(tmp_path, second, completed=[ref])
    assert hits["counts"]["reuse"] == 3 and not hits["study_batches"]
    assert hits["items"][0]["reuse_from"]["archive_sha256"] == ref["sha256"]
    stamp = os.stat(b["file"])
    part(tmp_path/"renamed.SLDPRT", b"abd")
    os.utime(b["file"], ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    changed = plan(tmp_path, second, completed=[ref])
    assert [[row["item"] for row in stage] for stage in changed["study_batches"]] == [["jaw"], ["pair"]]
    assert changed["items"][1]["action"] == "reuse"
    assert changed["study_batches"][1][0]["requires"] == [changed["items"][0]["fingerprint"]]


def test_kind_method_configuration_and_roles_are_not_interchangeable(tmp_path):
    pin = part(tmp_path/"pin.prt.3")
    other = part(tmp_path/"x.prt.9")
    different = part(tmp_path/"x.asm.9")
    stp = part(tmp_path/"pin.stp")
    step = part(tmp_path/"pin.step")
    items = dict(one=pin, two=other, three=different, four=dict(pin, method="mount/v2"),
                 five=dict(pin, configuration="B"), six=stp, seven=step,
                 left=dict(pin, depends_on={"L": "two"}), right=dict(pin, depends_on={"R": "two"}))
    result = plan(tmp_path, items)
    assert result["counts"] == dict(study=7, await_result=2, reuse=0, verify_input=0)
    assert result["files_checked"] == 5


def test_partial_and_disputed_findings_requeue_dependents(tmp_path):
    items = dict(base=part(tmp_path/"x.sldprt"), pair=part(tmp_path/"y.sldasm", depends_on={"L": "base"}))
    rows = plan(tmp_path, items)["items"]
    partial = record(tmp_path/"partial.json", rows[1:])
    assert plan(tmp_path, items, completed=[partial])["counts"]["study"] == 2
    a = record(tmp_path/"a.json", rows)
    b = record(tmp_path/"b.json", rows[:1], "conflicting reading")
    clash = plan(tmp_path, items, completed=[a, b])
    assert [i["conflicting_findings"] for i in clash["items"]] == [True, False]
    assert clash["counts"]["study"] == 2
    assert plan(tmp_path, items, completed=[a, a])["counts"]["reuse"] == 2


def test_reject_tampering_unreadable_or_malformed_records(tmp_path):
    item = part(tmp_path/"sample.pdf")
    source = tmp_path/"records.json"
    source.write_text(json.dumps(plan(tmp_path, {"x": item})), encoding="utf8")
    ref = dict(file=str(source), sha256=_sha256(source))
    with pytest.raises(CadError, match="SPEC_INVALID"):
        plan(tmp_path, dict(x=item), completed=[ref])
    source.write_text("{}", encoding="utf8")
    with pytest.raises(CadError, match="digest changed"):
        plan(tmp_path, dict(x=item), completed=[ref])
    stale = plan(tmp_path, dict(x=dict(item, sha256="a"*64)))
    assert stale["items"][0]["input_issue"] == "digest_mismatch" and not stale["study_batches"]
    with pytest.raises(CadError, match="POLICY_DENIED"):
        plan(tmp_path/"other", dict(x=item))
    with pytest.raises(CadError, match="POLICY_DENIED"):
        plan(tmp_path/"other", dict(x=item), completed=[ref])
    assert plan(tmp_path, dict(x=part(tmp_path/"empty.SLDPRT", b"")))["items"][0]["input_issue"] == "empty"
    with pytest.raises(CadError, match="supported"):
        plan(tmp_path, dict(x=part(tmp_path/"~$sample.SLDPRT")))
    with pytest.raises(CadError, match="supported"):
        plan(tmp_path, dict(x=part(tmp_path/"anything.txt")))
    with pytest.raises(CadError, match="SPEC_INVALID"):
        plan(tmp_path, dict(x=dict(item, depends_on={"a": "x"})))


def test_detect_change_during_read(tmp_path, monkeypatch):
    def altered(path):
        digest = _sha256(path)
        path.write_bytes(b"longer")
        return digest

    monkeypatch.setattr(station_input, "_sha256", altered)
    result = plan(tmp_path, dict(x=part(tmp_path/"x.sldprt")))
    assert result["items"][0]["input_issue"] == "changed_during_read"
    assert result["counts"]["verify_input"] == 1 and not result["study_batches"]


def test_unavailable_file_only_holds_its_dependents(tmp_path):
    pin = part(tmp_path/"pin.prt")
    missing = dict(pin, file=str(tmp_path/"missing.prt"))
    items = dict(pin=pin, missing=missing, pair=part(tmp_path/"x.asm", depends_on={"mate": "missing"}))
    result = plan(tmp_path, items)
    assert result["counts"] == dict(study=1, reuse=0, await_result=0, verify_input=2)
    assert [row["fingerprint"] for row in result["items"][1:]] == [None, None]
    assert result["items"][1]["input_issue"] == "missing"


@pytest.mark.parametrize("tamper", [False, True])
def test_creation_time_only_requires_second_matching_digest(tmp_path, monkeypatch, tamper):
    item = part(tmp_path/"test.sldprt")
    states = iter([1, 2, 2])
    monkeypatch.setattr(station_input, "_file_state", lambda path: (0, 1, 3, 42, next(states)))
    digests = iter(["a"*64, ("b" if tamper else "a")*64])
    monkeypatch.setattr(station_input, "_sha256", lambda path: next(digests))
    result = plan(tmp_path, dict(x=item, y=item))
    assert result["files_rehashed"] == 1
    assert result["counts"]["verify_input"] == (2 if tamper else 0)
    assert result["counts"]["study"] == (0 if tamper else 1)
