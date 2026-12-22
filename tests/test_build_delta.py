import json
from pathlib import Path

import pytest

from cadmcp.errors import CadError
from cadmcp.gateway.checked_build import CheckedBuild, build_checked
from test_checked_build import begin, steps


def test_trial_records_estimates_separately_from_native_and_snapshot(svc):
    request = CheckedBuild(change_id=begin(svc), steps=steps())
    assert "report" not in build_checked(svc, request)
    request.dry_run = False
    request.rehearse = True
    result = build_checked(svc, request)
    report = result["report"]
    assert report == svc._session().history()[-1]["result"]["report"]
    assert report["outcome"] == "restored" and report["checkpoint"] == result["restored_checkpoint"]
    part, assembly, drawing, _ = report["steps"]
    assert part["estimate"]["volume_mm3"] > 0 and "cad" not in part and "delta_from_estimate" not in part
    assert assembly["depends_on"] == ["Base"] and "mass_kg" in assembly["unverified"]
    assert drawing["unverified"] == ["pdf_pages"]
    assert all(r["sha256"] == result["trial_sha256"][r["name"]] for r in report["steps"])


def test_native_metrics_and_signed_differences(svc, monkeypatch):
    seq = steps()[:2]
    seq[0]["expect"] = dict(bbox_mm=[299, 200, 15], bbox_tol_mm=1)
    request = CheckedBuild(change_id=begin(svc), steps=seq, dry_run=False)
    build = svc._build

    def measured(spec, **kwargs):
        result = build(spec, **kwargs)
        if spec.kind == "part":
            result["measured"] = dict(source="cad", bbox_mm=[298, 200, 15], mass_kg=1, override_mass=True)
        else:
            result["measured"] = dict(source="cad", bbox_bounds_mm=[-10, 290, 0, 200, -5, 10])
        return result

    monkeypatch.setattr(svc, "_build", measured)
    result = build_checked(svc, request)
    part, assembly = result["report"]["steps"]
    assert part["cad"] == dict(bbox_mm=[298, 200, 15])
    assert part["delta_from_estimate"] == dict(bbox_mm=[-2, 0, 0])
    assert part["delta_from_expected"] == dict(bbox_mm=[-1, 0, 0])
    assert part["unverified"] == ["volume_mm3", "mass_kg"]
    assert assembly["cad"]["bbox_bounds_mm"] == [-10, 290, 0, 200, -5, 10]
    assert result["report"] == svc._session().history()[-1]["result"]["report"]


def test_failed_measurement_blocks_transitive_dependents_only(svc, monkeypatch):
    seq = steps()
    seq[0]["expect"] = dict(volume_mm3=15)
    seq.append(dict(spec=dict(seq[0]["spec"], name="Independent")))
    request = CheckedBuild(change_id=begin(svc), steps=seq, dry_run=False)
    build = svc._build

    def invalid(spec, **kwargs):
        result = build(spec, **kwargs)
        result["measured"] = dict(source="cad", volume_mm3=float("nan"), bbox_mm=[True, 3, 1])
        return result

    monkeypatch.setattr(svc, "_build", invalid)
    with pytest.raises(CadError) as exc:
        build_checked(svc, request)
    json.dumps(exc.value.to_dict(), allow_nan=False)
    report = exc.value.details["report"]
    assert report == svc._session().history()[-1]["result"]["report"]
    assert report["failed_step"] == 1 and report["outcome"] == "rolled_back"
    rows = report["steps"]
    assert [row["status"] for row in rows] == ["failed", "blocked", "blocked", "blocked", "not_run"]
    assert rows[0]["mismatch"] == ["volume_mm3"] and "cad" not in rows[0]
    assert rows[3]["affected_by"] == 1 and "affected_by" not in rows[-1]


def test_late_file_change_does_not_mark_completed_dependent_as_skipped(svc, monkeypatch):
    request = CheckedBuild(change_id=begin(svc), steps=steps()[:2], dry_run=False)
    build = svc._build

    def changed(spec, **kwargs):
        result = build(spec, **kwargs)
        if spec.kind == "assembly":
            Path(svc._models()["Base"].file).write_bytes(b"changed")
        return result

    monkeypatch.setattr(svc, "_build", changed)
    with pytest.raises(CadError, match="document changed") as exc:
        build_checked(svc, request)
    first, second = exc.value.details["report"]["steps"]
    assert first["status"] == "failed"
    assert second["status"] == "completed" and second["affected_by"] == 1


def test_restore_and_log_errors_keep_the_failure(svc, monkeypatch):
    request = CheckedBuild(change_id=begin(svc), steps=steps()[:1], dry_run=False, rehearse=True)
    log = svc._session().log

    def broken_log(op, *args):
        if op == "checked_build_failed":
            raise OSError("log unavailable")
        log(op, *args)

    def broken_restore(*args):
        raise OSError("locked")

    monkeypatch.setattr(type(svc._session()), "log", staticmethod(broken_log))
    monkeypatch.setattr(svc, "_restore_checkpoint", broken_restore)
    with pytest.raises(CadError, match="could not confirm") as exc:
        build_checked(svc, request)
    detail = exc.value.details
    assert detail["log_error"] == "log unavailable" and "locked" in detail["rollback_error"]
    assert detail["report"]["outcome"] == "restore_unconfirmed"
    assert detail["report"]["failed_step"] is None
