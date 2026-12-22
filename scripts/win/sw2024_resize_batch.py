"""Serial, copy-only variants of one standalone SLDPRT on one existing SW 2024 desktop."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re

from cadmcp.changeset import _sha256
from cadmcp.errors import CadError
from cadmcp.gateway.station_input import _check

if __package__:
    from . import sw2024_resize as single
else:
    import sw2024_resize as single


def _write(path, record):
    _check(path.parent.resolve(strict=True) == path.parent, "redirected batch directory")
    with path.open("x", encoding="utf-8") as stream:
        json.dump(record, stream, ensure_ascii=False, indent=2)
        stream.flush()
        os.fsync(stream.fileno())


def _read(path):
    return json.loads(single._local_file(path).read_text(encoding="utf-8"))


def _verify(root, index, req, source, host, *, summary=None):
    start = _read(root / f"{index}.started.json")
    change = start["change_id"]
    _check(start["save_as"] == req.save_as and re.fullmatch(r"c-\d{8}-\d{6}-[a-f0-9]{4}", change),
           "unexpected batch session")
    session = single.WORKSPACE / change
    receipt = session / "resize-result.json"
    _check(receipt.is_file(), f"{req.save_as}: unresolved write in {session}, inspect before any retry")
    digest = _sha256(single._local_file(receipt))
    report = single.review_delivery(req, source, session, host=host)
    _check(digest == _sha256(receipt), "trial receipt changed during review")
    verified = dict(save_as=req.save_as, workspace=str(session), receipt_sha256=digest,
                    files=report["files"], geometry_verified=report["geometry_verified"])
    marker = root / f"{index}.verified.json"
    if marker.exists() or marker.is_symlink():
        _check(_read(marker) == verified, "verified batch item changed")
    if summary is not None:
        summary["drives"] = report["drives"]
        if "removed_mm3" in report:
            summary["removed_mm3"] = report["removed_mm3"]
    return verified


def _batch_host(root, plan):
    _check(root.resolve(strict=True) == root, "redirected batch directory")
    header = _read(root / "batch.json")
    header["plan"]["requests"] = [single.recorded_request(row) for row in header["plan"]["requests"]]
    _check(header["plan"] == plan, "batch inputs or order changed")
    host = header["host"]
    single.check_recorded_host(host)
    return host


def _markers(root, index):
    return tuple(path.exists() or path.is_symlink() for path in (
        root / f"{index}.started.json", root / f"{index}.verified.json"))


def _resume(root, plan, jobs, source, report):
    host = _batch_host(root, plan)
    completed = report["completed"]
    for index, req in enumerate(jobs):
        started, verified = _markers(root, index)
        if not started:
            _check(not verified, "missing batch start record")
            continue
        _check(index == len(completed), "nonconsecutive batch records")
        report["current"] = req.save_as
        completed.append(_verify(root, index, req, source, host))
        report.pop("current")
    return host


def _summary(root, plan, jobs, source, plans):
    """Check local receipts and both STEP exports without entering a CAD connection."""
    exists = root.exists() or root.is_symlink()
    host = _batch_host(root, plan) if exists else None
    items, pending = [], ["native_readback", "assembly_validation", "production_review"]
    if any(req.panel_k_factor is not None for req in jobs):
        pending.append("native_flat_pattern")
    completed = verified = interrupted = 0
    next_unstarted = None
    for index, (req, planned) in enumerate(zip(jobs, plans, strict=True)):
        row = dict(planned, configuration=req.configuration, status="not_started")
        items.append(row)
        started, marker = _markers(root, index)
        if not started and not marker:
            if next_unstarted is None:
                next_unstarted = req.save_as
            continue
        try:
            _check(started and host is not None and next_unstarted is None, "inconsistent batch sequence")
            checked = _verify(root, index, req, source, host, summary=row)
        except (CadError, OSError, TypeError, ValueError, KeyError, AttributeError) as exc:
            # An interrupted native write must never be counted as an unstarted job.
            row.update(status="interrupted", error_code=exc.code if isinstance(exc, CadError) else type(exc).__name__)
            interrupted += 1
            continue
        completed += 1
        after = checked["files"]["after"]
        row.update(native_sha256=after["native_sha256"], step_sha256=after["step_sha256"],
                   receipt_sha256=checked["receipt_sha256"], geometry_verified=True,
                   change_id=Path(checked["workspace"]).name)
        if marker:
            verified += 1
            row["status"] = "verified"
        else:
            interrupted += 1
            row["status"] = "missing_verification_marker"
    if interrupted:
        pending.append("inspect_interruption")
    if next_unstarted:
        pending.append("remaining_variants")
    return dict(ok=not interrupted, offline=True, applied=False, native_verified=False,
                complete=False, records_complete=verified == len(jobs), assembly_verified=False,
                production_release=False, total=len(jobs), completed_count=completed, verified_count=verified,
                interrupted_count=interrupted, next_unstarted=next_unstarted, pending=pending, items=items)


def run(args, report):
    source = args.source.resolve(strict=True)
    jobs = [single.read_request(path) for path in args.request]
    names = [req.save_as.casefold() for req in jobs]
    _check(len(names) == len(set(names)), "duplicate variant names")
    plan = dict(source=str(source), requests=[
        req.model_dump(mode="json", exclude={"change_id", "dry_run"}) for req in jobs])
    # Reordering the same outputs must not create a second writable batch.
    key = json.dumps([str(source).casefold(), sorted(names)]).encode()
    root = single.WORKSPACE / ("batch-" + hashlib.sha256(key).hexdigest())
    report.update(batch=str(root), total=len(jobs), offline=args.offline, plans=[], completed=[], preflight=[])
    for req in jobs:
        report["current"] = req.save_as
        planned = single.offline_plan(req, source)
        report["plans"].append(dict(save_as=req.save_as, drives=planned["drives"],
                                    material_edits=[edit.name for edit in req.material_edits]))
    report.pop("current")
    if args.summary:
        return _summary(root, plan, jobs, source, report["plans"])
    previous = None
    if args.resume:
        previous = _resume(root, plan, jobs, source, report)
    elif args.apply:
        _check(not root.exists() and not root.is_symlink(), "batch already exists, inspect with --offline --resume")
    first = len(report["completed"])
    missing = [i for i in range(first) if not (root / f"{i}.verified.json").exists()]
    report["records_complete"] = first == len(jobs) and not missing
    if args.resume and args.apply:
        _check(previous["pid"] == args.pid, "original desktop required to resume")
    if args.offline:
        return
    if report["records_complete"]:
        # No work left. Detect PID reuse without connecting to a new desktop.
        single._guard(args.pid, previous["started"])
        return

    with single.connected(args.pid) as desktop:
        _check(not args.resume or desktop.host == previous, "original desktop required to resume")
        report["host"] = desktop.host
        # Recover an interrupted review only after checking the receipt, all files and host.
        for index in missing:
            _write(root / f"{index}.verified.json", report["completed"][index])
        for req in jobs[first:]:
            report["current"] = req.save_as
            trial = single.native_trial(req, source, desktop, apply=False)
            _check(trial["ok"] and not trial["applied"] and trial["before"]["status"] == "matched",
                   "variant preflight failed")
            report["preflight"].append(dict(save_as=req.save_as, workspace=trial["workspace"],
                                             findings=trial["findings"]))
        report.pop("current", None)  # The only remaining work may be the last verification marker.
        if not args.apply:
            return
        if not args.resume:
            root.mkdir()
            _write(root / "batch.json", dict(plan=plan, host=desktop.host))
        for index, req in enumerate(jobs[first:], first):
            if args.max_items and index - first >= args.max_items:
                break
            report["current"] = req.save_as

            def record_start(change_id, index=index, name=req.save_as):
                # Persist intent before the gateway can create or modify the new copy.
                _write(root / f"{index}.started.json", dict(change_id=change_id, save_as=name))

            single.native_trial(req, source, desktop, apply=True, on_start=record_start)
            verified = _verify(root, index, req, source, desktop.host)
            _write(root / f"{index}.verified.json", verified)
            report["completed"].append(verified)
            report.pop("current")
        desktop.require_idle_readback()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--request", type=Path, action="append", required=True, help="repeat for each variant")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--pid", type=int)
    mode.add_argument("--offline", action="store_true")
    mode.add_argument("--summary", action="store_true", help="review batch receipts offline without resuming")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--max-items", type=int, help="stop after this many new verified variants")
    args = parser.parse_args(argv)
    if args.apply and args.pid is None:
        parser.error("--apply requires --pid")
    if args.resume and not (args.offline or args.apply):
        parser.error("--resume requires --offline or --apply")
    if args.max_items is not None and (not args.apply or args.max_items <= 0):
        parser.error("--max-items requires --apply and a positive count")
    report = dict(ok=False, complete=False, records_complete=False, production_release=False, assembly_verified=False)
    try:
        summary = run(args, report)
        if args.summary:
            report = summary
        else:
            if args.apply:
                report["records_complete"] = len(report["completed"]) == report["total"]
            report.update(ok=True, complete=args.apply and report["records_complete"])
    except CadError as exc:
        report.update(exc.to_dict())
    except Exception as exc:
        report.update(error=dict(code=type(exc).__name__, message=str(exc)))
    if args.summary and "error" in report:
        report = dict(ok=False, offline=True, applied=False, complete=False, records_complete=False,
                      production_release=False, native_verified=False, assembly_verified=False,
                      error=dict(code=report["error"]["code"], message="cannot verify batch inputs or header"))
    print(json.dumps(report, default=str))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
