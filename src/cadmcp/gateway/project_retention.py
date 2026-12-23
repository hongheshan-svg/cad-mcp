"""Local desktop controller only. Never invoked implicitly by an MCP request."""
import gc
import json
import time
from pathlib import Path

from .. import output_areas
from ..changeset import _sha256
from ..errors import CadError, TARGET_BUSY
from . import cad_owner


def _require(condition):
    if not condition:
        raise CadError(TARGET_BUSY, "cannot confirm completed batches, native files and failed memory cleanup")


def _verified_batch(result, host, minimum_mb):
    _require(result["ok"] is True and result["review"]["ok"] is True)
    journal = Path(result["progress"]).resolve(strict=True)
    data = json.loads(journal.read_text("utf-8-sig"))
    _require(data["stage"] == "complete" and data["remaining"] == [] and data["host"] == host
             and data["pid"] == host["pid"] and data["completed"] and data["completed"] == result["created"]
             and all(data[key] == result[key] for key in ("change_id", "pid", "project", "target", "checkpoint")))
    review = result["review"]
    evidence = Path(review["evidence"]).resolve(strict=True)
    work, out = output_areas.work_and_out(journal.parent)
    _require(evidence.is_relative_to(out) and _sha256(evidence) == review["evidence_sha256"])
    report = json.loads(evidence.read_text("utf-8-sig"))
    _require(report["change_id"] == data["change_id"] and report["gates"].get("drawing_delivery") is True
             and all(value is True for value in report["gates"].values()))
    for record in data["completed"]:
        path = Path(record["file"]).resolve(strict=True)
        _require(path.parent == work and record["pid"] == host["pid"]
                 and _sha256(path) == record["sha256"])
    memory = data["memory"]
    cleanup = memory["commit_samples"].get("sw_cleanup")
    _require(bool(cleanup))
    first = memory["commit_samples"]["initial"]
    last = memory["commit_samples"]["latest"]
    _require(cleanup["attempts"] >= 2 and cleanup["net_change_mb"] >= 0
             and last["solidworks_handles"] > first["solidworks_handles"]
             and last["solidworks_mb"] - first["solidworks_mb"] >= minimum_mb)
    return first, last


def exit_after_completed_batches(adapter, host, previous, latest, *, authorized, minimum_mb):
    """After final delivery, under exclusive CAD ownership, confirm sustained retention before graceful exit."""
    _require(authorized is True and cad_owner.held_here() and type(minimum_mb) is int and minimum_mb > 0)
    _require(previous["project"] == latest["project"] and previous["target"] == latest["target"]
             and previous["change_id"] != latest["change_id"])
    prior_first, prior = _verified_batch(previous, host, minimum_mb)
    first, last = _verified_batch(latest, host, minimum_mb)
    _require(last["solidworks_handles"] > prior["solidworks_handles"]
             and last["solidworks_mb"] > prior["solidworks_mb"])
    samples = []

    def retained(available, process):
        samples.append(process.sample())
        gc.collect()
        time.sleep(10)
        _require(cad_owner.held_here() and adapter.project_host_identity() == host)
        _require(_verified_batch(previous, host, minimum_mb) == (prior_first, prior))
        _require(_verified_batch(latest, host, minimum_mb) == (first, last))
        samples.append(process.sample())
        return min(samples) >= first["solidworks_mb"] + minimum_mb

    result = adapter._exit_idle_desktop(host, retained, required_mb=adapter.memory_reserve_mb,
                                        retained_mb=first["solidworks_mb"] + minimum_mb)
    return dict(result, idle_samples_mb=samples, baseline_mb=first["solidworks_mb"], minimum_mb=minimum_mb)
