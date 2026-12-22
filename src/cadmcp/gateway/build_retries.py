"""Read-only review of checked-build attempts in one active change log."""
import re

from ..errors import CadError, CHECKS_NOT_PASSED, SPEC_INVALID
from .build_delta import METRICS, metric
from .build_history import iter_build_reports
from .checked_build import BuildExpectation, evaluate


_DIGEST = re.compile("[0-9a-f]{64}")


def _values(row):
    if row["kind"] == "drawing":
        pages = row.get("build_snapshot", {}).get("pdf_pages")
        return {"pdf_pages": pages if type(pages) is int and pages > 0 else None}
    return {key: metric(row.get("cad", {}), key) for key, _ in METRICS}


def _mismatch(row):
    expect = BuildExpectation.model_validate(row["expect"])
    values = _values(row)
    if row["kind"] == "drawing":
        if not expect.pdf_pages or any(getattr(expect, key) is not None for key, _ in METRICS):
            raise ValueError("invalid drawing expectation")
        return [] if values["pdf_pages"] == expect.pdf_pages else ["pdf_pages"]
    if expect.pdf_pages:
        raise ValueError("invalid model expectation")
    return evaluate(expect, {"measured": dict(values, source="cad")})["mismatch"]


def _checked(row):
    if (row["status"] != "completed" or row.get("regen") not in ("ok", "warnings")
            or not _DIGEST.fullmatch(row.get("sha256", "")) or row.get("expectation_pending")):
        return False
    if "expect" in row and (row.get("mismatch") != [] or _mismatch(row)):
        return False
    if "step_change_sha256" in row or "step_change" in row:
        change = row.get("step_change", {})
        if (not _DIGEST.fullmatch(row.get("step_change_sha256", "")) or change.get("status") != "matched"
                or change.get("issues") != [] or change.get("native_sha256") != row["sha256"]):
            return False
    return True


def _compare(first, failed, later):
    previous, current = first["steps"], later["steps"]
    if not all(_DIGEST.fullmatch(r.get("design_sha256", "")) for r in (first, later)):
        return "unverified"
    if (first["design_sha256"] != later["design_sha256"] or len(previous) != len(current)
            or any(a[key] != b[key] for a, b in zip(previous, current, strict=True)
                   for key in ("name", "kind", "depends_on"))):
        return "design_changed"
    if any(a.get(key) != b.get(key) for a, b in zip(previous, current, strict=True)
           for key in ("expect", "step_change_sha256")):
        return "checks_changed"
    if later["outcome"] == "rolled_back":
        return "retry_failed"
    if (first.get("error_code") != CHECKS_NOT_PASSED or first.get("phase") != "execution"
            or later["failed_step"] is not None or not all(map(_checked, current))):
        return "unverified"
    mismatch = failed.get("mismatch", [])
    if mismatch and "expect" in failed and _mismatch(failed) == mismatch:
        return "checks_verified"
    if failed.get("step_change_sha256") and failed.get("step_change", {}).get("status") == "mismatch":
        return "checks_verified"
    return "unverified"


def _failure(number, first):
    if first["failed_step"] is not None and type(first["failed_step"]) is not int:
        raise ValueError("invalid failed step")
    result = dict(failure_record=number, checkpoint=first["checkpoint"], failed_step=first["failed_step"], retries=[])
    if first["outcome"] == "restore_unconfirmed":
        return dict(result, status="restore_unconfirmed"), None
    if first["failed_step"] is None:
        return dict(result, status="unverified"), None
    failed, = [r for r in first["steps"] if r["status"] == "failed" and r["step"] == first["failed_step"]]
    before = {k: v for k, v in _values(failed).items() if k in failed.get("mismatch", [])}
    result.update(status="no_retry", before=before)
    if "expect" in failed:
        result["expect"] = BuildExpectation.model_validate(failed["expect"]).model_dump(mode="json", exclude_unset=True)
    if failed.get("step_change", {}).get("status") == "mismatch":
        result["step_change"] = "mismatch"
    return result, failed


def _review(session, failure_record):
    if failure_record is not None and (type(failure_record) is not int or failure_record < 1):
        raise CadError(SPEC_INVALID, "expected a checked-build failure record in this change")
    failures = []
    result, first, failed = None, None, None
    for number, later, _ in iter_build_reports(session):
        if later["outcome"] in ("rolled_back", "restore_unconfirmed"):
            failures.append(number)
            # Without an explicit selection only the newest failure's
            # comparisons survive. Keep the line numbers of all failures.
            if failure_record is None or number == failure_record:
                first = later
                result, failed = _failure(number, first)
                continue
        if failed is None:
            continue
        if later["outcome"] == "restore_unconfirmed":
            result.update(status="restore_unconfirmed", stopped_at_record=number)
            failed = None
            continue
        match = next((r for r in later["steps"] if r["name"] == failed["name"]), None)
        if match is None:
            continue
        status = _compare(first, failed, later)
        retry = dict(record=number, checkpoint=later["checkpoint"], outcome=later["outcome"], status=status)
        if status == "checks_verified":
            retry["after"] = {k: v for k, v in _values(match).items() if k in result["before"]}
            if "step_change" in result:
                retry["step_change"] = "matched"
        result["retries"].append(retry)
        result["status"] = status
    if result is None:
        if failure_record is not None:
            raise CadError(SPEC_INVALID, "expected a checked-build failure record in this change")
        result = dict(status="no_failure", retries=[])
    return dict(ok=True, change_id=session.id, production_release=False, failure_records=failures, **result)


def review_build_retries(svc, change_id: str, failure_record: int | None = None):
    session = svc._session()
    with svc._target(session.target_id).lock:
        if svc._session() is not session or session.id != change_id:
            raise CadError(SPEC_INVALID, "expected the current change ID")
        try:
            return _review(session, failure_record)
        except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError) as exc:
            raise CadError(CHECKS_NOT_PASSED, "cannot verify checked-build log") from exc
