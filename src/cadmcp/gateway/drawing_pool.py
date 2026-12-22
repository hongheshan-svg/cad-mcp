"""One change session and one CAD writer. Only CAD-neutral preparation fans out."""
from __future__ import annotations

import json
import multiprocessing
import os
import time
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from contextlib import ExitStack, nullcontext
from pathlib import Path
from threading import Lock, local

from pydantic import Field, model_validator

from ..detailing import check_drawing, plan_part_drawing
from ..errors import CadError, TARGET_BUSY, SPEC_INVALID, CHECKS_NOT_PASSED
from ..ir import AssemblySpec, DrawingSpec, PartSpec
from ..ir.assembly import MountingSite
from ..memory_trend import record_phase_resources, record_unload
from ..ir.assembly_resolve import check_bom_numbers
from ..ir.common import Strict
from ..ir.resolve import resolve_part
from ..rules import check_part, summarize
from .jobs import JobCancelled
from .project_calculations import check_inputs, check_planned_inputs, verify_project_review
from .project_progress import PendingBuild, ProjectProgress
from .project_mounting import (baseline_digest, project_baseline, schedule_report, verify_baseline_review,
                               verify_configurations, verify_geometry)
from .project_review import ProjectReview, read_project_evidence, verify_assembly_check, verify_project_files


class _ProjectPaused(CadError):
    def __init__(self, message, details, progress, *, disconnected_host=None):
        super().__init__(TARGET_BUSY, message, details=dict(details))
        self.progress = progress
        self.disconnected_host = disconnected_host


def _cancel_details(progress, boundary, *, saved):
    """Bounded summary of verified receipts. The journal owns the full list."""
    records = progress.records
    details = dict(change_id=progress.data["change_id"], boundary=boundary, rolled_back=False,
                   completed=len(records), remaining=len(progress.order) - len(records), resume=saved)
    if saved:
        details.update(progress=str(progress.path), checkpoint=progress.data.get("checkpoint"))
    if records:
        details["last_verified"] = {key: records[-1][key] for key in ("name", "kind", "sha256")}
    return details


class StationDrawingJob(Strict):
    """One top-level station in a shared-part project preflight."""

    assembly: AssemblySpec
    drawing: DrawingSpec
    required_mounting_sites: list[MountingSite] | None = None


class DrawingJob(Strict):
    part: PartSpec
    drawing: DrawingSpec

    @model_validator(mode="after")
    def same_model(self):
        if self.drawing.model != self.part.name:
            raise ValueError("each drawing must reference its own part")
        return self

    def quantity_entry(self):
        return {k: v for k, v in self.drawing.title_block.items() if k.strip().casefold() in {"quantity", "数量"}}

    def prints_single_assembly_quantity(self):
        return self.drawing.title_block.get("QuantityLayout") == "GBAboveDescription"


def verify_print_quantities(jobs, resolved):
    """Protect direct queue callers even if the optional offline preflight was skipped."""
    quantities = {row["source"]: row["qty"] for row in resolved.bom()}
    for job in jobs:
        if job.prints_single_assembly_quantity():
            expected = quantities.get("part:" + job.part.name)
            if not expected or job.quantity_entry() != {"Quantity": str(expected)}:
                raise CadError(SPEC_INVALID, f"{job.part.name}: Quantity must match assembly BOM ({expected})")


class DrawingCalibration(Strict):
    """Local operator input from a repeat run of the same drawing set on one host."""
    fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    target: str = Field(min_length=1)
    pid: int = Field(strict=True, gt=0)
    drawing_peak_mb: int = Field(strict=True, gt=0)
    review_peak_mb: int = Field(strict=True, gt=0)

    @classmethod
    def from_journal(cls, journal):
        error = "expected a monitored part-only queue with all drawings built and review samples"
        try:
            phases = journal["memory"]["phases"]
            completed = journal["completed"]
            drawing = phases["drawing"]
            review = phases["review_document"]
            if (not isinstance(completed, list) or journal["remaining"] != [] or journal.get("receipt_pages")
                    or any(row["kind"] not in {"part", "drawing"} or row["pid"] != journal["pid"]
                           for row in completed)
                    or type(drawing["steps"]) is not int or type(review["steps"]) is not int
                    or review["steps"] < 1 or not 1 <= drawing["steps"] < len(completed)
                    or drawing["steps"] != sum(row["kind"] == "drawing" for row in completed)):
                raise ValueError(error)
            return cls(fingerprint=journal["fingerprint"], target=journal["target"], pid=journal["pid"],
                       drawing_peak_mb=drawing["max_increment_mb"], review_peak_mb=review["max_increment_mb"])
        except (KeyError, TypeError) as exc:
            raise ValueError(error) from exc


_ASSEMBLY_PHASES = ("assembly", "interference", "assembly_drawing", "review_assembly_drawing", "review_assembly")


class AssemblyCalibration(Strict):
    """An opt-in repeat of a fully generated project in the same desktop session."""
    fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    target: str = Field(min_length=1)
    pid: int = Field(strict=True, gt=0)
    started: str = Field(min_length=1)
    revision: str = Field(min_length=1)
    change_id: str = Field(min_length=1)
    peak_mb: int = Field(strict=True, gt=0)

    @classmethod
    def from_journal(cls, journal):
        error = "expected a complete, monitored assembly run without external or reused documents"
        try:
            host, memory = journal["host"], journal["memory"]
            done = journal["completed"]
            parts = sum(row["kind"] == "part" for row in done)
            drawings = sum(row["kind"] == "drawing" for row in done)
            phases = memory["phases"]
            peak = memory["max_growth_mb"]["assembly"]
            if (journal["stage"] != "complete" or journal["remaining"] != [] or journal["reused"] != []
                    or journal["workspace_inputs"] != {} or journal.get("receipt_pages")
                    or host["pid"] != journal["pid"] or any(row["pid"] != host["pid"] for row in done)
                    or not parts or drawings != parts+1 or len(done) != parts+drawings+1
                    or sum(row["kind"] == "assembly" for row in done) != 1
                    or any(type(phases[k]["steps"]) is not int or phases[k]["steps"] != 1
                           or type(phases[k]["max_increment_mb"]) is not int
                           or not 0 <= phases[k]["max_increment_mb"] <= peak for k in _ASSEMBLY_PHASES)
                    or peak != max(phases[k]["max_increment_mb"] for k in _ASSEMBLY_PHASES)):
                raise ValueError(error)
            return cls(fingerprint=journal["fingerprint"], target=journal["target"], pid=host["pid"],
                       started=host["started"], revision=host["revision"], change_id=journal["change_id"],
                       peak_mb=peak)
        except (KeyError, TypeError) as exc:
            raise ValueError(error) from exc

    def matches(self, journal):
        return (journal.get("fingerprint") == self.fingerprint and journal.get("target") == self.target
                and journal.get("change_id") and journal["change_id"] != self.change_id
                and journal.get("pid") == self.pid and journal.get("workspace_inputs") == {}
                and journal.get("host") == dict(pid=self.pid, started=self.started, revision=self.revision))


class ProjectConfig(Strict):
    reserve_mb: int = Field(default=5120, strict=True, gt=0)
    planning_mb: int = Field(default=256, strict=True, gt=0)
    native_step_mb: int = Field(default=2048, strict=True, gt=0)
    assembly_step_mb: int = Field(default=4096, strict=True, gt=0)
    memory_wait_s: int = Field(default=30, strict=True, ge=0)
    process_planning: bool = Field(default=False, strict=True)
    drawing_calibration: DrawingCalibration | None = None
    assembly_calibration: AssemblyCalibration | None = None


def _step_budget(config, history, category, phase=None, journal=None):
    if not category:
        return config.planning_mb
    sample = config.drawing_calibration
    if (sample and journal and category == "document" and phase in ("drawing", "review_document")
            and journal.get("pid") == sample.pid and journal.get("target") == sample.target
            and journal.get("fingerprint") == sample.fingerprint):
        # Calibrated part drawings and their PDF checks can load the same geometry.
        # Pool their peaks, including any higher reading from this run.
        phases = history.get("phases", {})
        peak = max(sample.drawing_peak_mb, sample.review_peak_mb,
                   *(phases.get(k, {}).get("max_increment_mb", 0) for k in ("drawing", "review_document")))
        return max(512, config.planning_mb, (peak * 3 + 1) // 2)
    growth = history.get("max_growth_mb", {})
    # Keep a 25% margin above the largest observed increment. Assemblies
    # can also load the geometry of all referenced parts.
    observed = growth.get("document", 0)
    estimate = config.native_step_mb
    if category == "assembly":
        estimate = max(estimate, config.assembly_step_mb)
        observed = max(observed, growth.get("assembly", 0))
        # Keep the full reserve. Only calibrate a monitored repeat with a matching
        # host and input fingerprint. A larger live increment supersedes the sample.
        repeat = config.assembly_calibration
        if repeat and journal and phase in _ASSEMBLY_PHASES and repeat.matches(journal):
            # A saved document review does not rebuild the assembly. Keep a
            # cross-phase floor, but pool new review peaks separately.
            if phase in ("review_assembly", "review_assembly_drawing"):
                reviews = history.get("phases", {})
                review_peak = max(repeat.peak_mb, *(reviews.get(k, {}).get("max_increment_mb", 0)
                                  for k in ("review_assembly", "review_assembly_drawing")))
                return max(2560, config.native_step_mb, (review_peak*5 + 1)//2, (observed*5 + 3)//4)
            return max(2560, config.native_step_mb, (max(repeat.peak_mb, observed)*5 + 1)//2)
    return max(estimate, (observed * 5 + 3) // 4)


def _system_budget(available, reserve, estimate):
    required = reserve + estimate
    deficits = {key: max(0, required - value) for key, value in available.items()}
    return dict(reserve_mb=reserve, step_mb=estimate, required_available_mb=required,
                shortfall_mb=deficits, system_memory_sufficient=not any(deficits.values()) if deficits else None)


class _ProjectHeadroom:
    """Reserve the next operation's incremental demand, separate from idle SW memory."""

    def __init__(self, config, adapter, monitor, progress):
        self.config = config
        self.monitor = monitor
        self.reserve = max(config.reserve_mb, getattr(adapter, "memory_reserve_mb", 0))
        self.limit = getattr(adapter, "memory_hard_limit_mb", 0)
        self.previous = None
        self.start_mb = None
        self.cleanup_baseline = None
        self.cleanup_interval = 1
        self.next_cleanup = 1
        self.journal = progress.data
        self.history = progress.data.setdefault("memory", {})
        self.client_sample = getattr(adapter, "project_client_memory", None)
        self.client_baseline = None
        self.next_client_cleanup = self.client_interval = 1
        self.last_sample = None

    def _track_commit(self, current):
        if not self.client_sample:
            return
        sample = self.client_sample()
        if not sample:
            return
        sample = dict(sample, solidworks_mb=current)
        sample["other_commit_mb"] = sample["system_commit_mb"] - current - sample["client_mb"]
        if self.last_sample is None:
            # Resumes may have a different MCP process. Never compare across runs.
            self.history["commit_samples"] = dict(initial=sample, peaks={})
        # Resuming the same host replaces the client series. Keep separate,
        # bounded SW counters so a later client cannot erase the host baseline.
        host = {k: v for k, v in sample.items() if k.startswith("solidworks_")}
        series = self.history.setdefault("host_samples", dict(initial=host, peaks={}, runs=0))
        if self.last_sample is None:
            series["runs"] += 1
        series["latest"] = host
        for key, value in host.items():
            series["peaks"][key] = max(series["peaks"].get(key, value), value)
        stats = self.history["commit_samples"]
        stats["latest"] = self.last_sample = sample
        for key, value in sample.items():
            if key != "client_pid":
                stats["peaks"][key] = max(stats["peaks"].get(key, value), value)
        if self.client_baseline is None:
            self.client_baseline = sample["client_mb"]

    def release(self, release, pid):
        before = self.last_sample
        release(pid)
        current = self.measure()
        if before is not None:
            stats = self.history["commit_samples"]
            stats["releases"] = stats.get("releases", 0) + 1
            stats["last_release"] = dict(before=before, after=self.last_sample)
        return current

    def measure(self):
        if self.monitor is None:
            return None
        previous_sample = self.last_sample
        current, peak = self.monitor.boundary()
        self._track_commit(current)
        if self.start_mb is None:
            self.start_mb = current
            self.cleanup_baseline = current
        baseline = self.history.setdefault("initial_mb", current)
        self.history.update(last_boundary_mb=current, net_change_mb=current - baseline)
        if self.previous is not None:
            category, phase, start = self.previous
            self.previous = None
            self.history["peak_mb"] = max(peak, self.history.get("peak_mb", 0))
            growth = self.history.setdefault("max_growth_mb", {})
            growth[category] = max(growth.get(category, 0), peak - start)
            # Bound the journal by operation types, even for thousands of parts.
            stats = self.history.setdefault("phases", {}).setdefault(
                phase, dict(steps=0, net_change_mb=0, max_increment_mb=0))
            stats["steps"] += 1
            stats["net_change_mb"] += current - start
            if previous_sample is not None and self.last_sample is not previous_sample:
                record_phase_resources(stats, previous_sample, self.last_sample)
            stats["max_increment_mb"] = max(stats["max_increment_mb"], peak - start)
        return current

    def estimate(self, category, phase=None):
        return _step_budget(self.config, self.history, category if self.monitor is not None else None,
                            phase, self.journal)

    def check(self, category, phase=None):
        current = self.measure()
        available = _available()
        estimate = self.estimate(category, phase)
        details = dict(**available, **_system_budget(available, self.reserve, estimate))
        blocked = details["system_memory_sufficient"] is False
        if current is not None:
            details.update(committed_mb=current, category=category, phase=phase)
            if self.limit:
                details["hard_limit_mb"] = self.limit
                # The process limit is exclusive, unlike the system reserve.
                details["process_shortfall_mb"] = max(0, current + estimate + 1 - self.limit)
                blocked |= details["process_shortfall_mb"] > 0
            if not blocked and category:
                self.previous = category, phase or category, current
        return blocked, details

    def record_saved(self, pid, count):
        if pid and self.last_sample is not None:
            record_unload(self.history["commit_samples"], dict(self.last_sample, boundary=count, pid=pid))

    def cleanup_saved(self, adapter, pid, count):
        """Release client cycles between verified saves, before admitting more work."""
        release = getattr(adapter, "release_project_references", None)
        if not (pid and callable(release) and self.cleanup_baseline is not None):
            return False
        current = self.history["last_boundary_mb"]
        threshold = max(1, (self.config.native_step_mb + 7) // 8)
        self.cleanup_baseline = min(self.cleanup_baseline, current)
        sw_due = count >= self.next_cleanup and current - self.cleanup_baseline >= threshold
        client_due = False
        if self.last_sample is not None:
            client = self.last_sample["client_mb"]
            self.client_baseline = min(self.client_baseline, client)
            client_due = count >= self.next_client_cleanup and client - self.client_baseline >= threshold
        if not (sw_due or client_due):
            return False
        # check() staged a prospective step. No CAD operation has actually begun.
        self.previous = None
        after = self.release(release, pid)
        if client_due:
            self.client_baseline = self.last_sample["client_mb"]
            self.client_interval = (1 if (client - self.client_baseline) * 2 >= threshold
                                    else min(64, 2 * self.client_interval))
            self.next_client_cleanup = count + self.client_interval
        # Independent backoff keeps a sticky SW cache from delaying client cleanup.
        # Neither backoff applies to the low-memory admission check.
        if self.last_sample is not None:
            self.history["commit_samples"]["last_release"]["trigger"] = [
                name for name, due in (("solidworks", sw_due), ("client", client_due)) if due]
        if sw_due:
            # Only this run's SW-triggered cleanups count toward desktop retention.
            # A successful client-only collection says nothing about SW caches.
            if self.last_sample is not None:
                observations = self.history["commit_samples"].setdefault(
                    "sw_cleanup", dict(attempts=0, net_change_mb=0))
                observations["attempts"] += 1
                observations["net_change_mb"] += after - current
            self.cleanup_baseline = after
            self.cleanup_interval = (1 if (current - after) * 2 >= threshold
                                     else min(64, 2 * self.cleanup_interval))
            self.next_cleanup = count + self.cleanup_interval
        stats = self.history.setdefault("saved_cleanup", dict(attempts=0, net_change_mb=0))
        stats["attempts"] += 1
        stats["net_change_mb"] += after - current
        stats["last"] = dict(completed=count, before_mb=current, after_mb=after,
                             threshold_mb=threshold, interval=self.cleanup_interval)
        return True

    def settle(self, adapter, pid, ensure_active):
        """Allow delayed SW releases after the last export, without reserving a fictitious next job."""
        release = getattr(adapter, "release_project_references", None)
        wait = getattr(adapter, "wait_project_memory", None)
        if not (pid and callable(release) and callable(wait) and self.start_mb is not None):
            return
        before = self.history["last_boundary_mb"]
        current = self.release(release, pid)
        # Wait only when a substantial increase remains and another native step
        # is close to the reserve. Never lower the next job's admission threshold.
        seconds = 0
        estimate = self.estimate("document")
        while (seconds < min(5, self.config.memory_wait_s)
               and (current - self.start_mb) * 8 >= self.config.native_step_mb):
            available = _available()
            if not available or min(available.values()) >= self.reserve + estimate:
                break
            ensure_active()
            wait(pid, 1.)
            seconds += 1
            current = self.measure()
        self.history["final_cleanup"] = dict(before_mb=before, after_mb=current, waited_s=seconds,
                                             net_change_mb=current - before)


def _prepare(job, frame, checks=()):
    part = resolve_part(job.part)
    findings = check_part(part)
    plan = plan_part_drawing(job.drawing, part, frame_left_mm=frame)
    findings.extend(check_drawing(plan))
    if checks:
        check_planned_inputs(part, plan, job.drawing.name or f"{part.name}_DRW", checks)
    errors = [row for row in findings if row["severity"] == "error"]
    if errors:
        raise CadError(CHECKS_NOT_PASSED, f"cannot plan {job.part.name}", details={"errors": errors})
    return dict(name=job.part.name, dimensions=len(plan.dims), findings=findings)


def _prepare_isolated(job, frame, checks=()):
    # CadError's formatted Exception.args cannot reconstruct its constructor
    # across a process boundary. Send just the error data, preserving details.
    try:
        return _prepare(job, frame, checks), None
    except CadError as exc:
        return None, dict(code=exc.code, message=exc.message, hint=exc.hint,
                          native_code=exc.native_code, details=exc.details)


def _available():
    if os.name != "nt":
        return {}
    from ..adapters.solidworks.memory import available_memory_mb
    return available_memory_mb()


class ProjectDrawings:
    def __init__(self, config=None):
        self.config = ProjectConfig.model_validate(config or {})
        self.snapshot = None
        self.gate = Lock()
        self._writer = local()
        self._pending = {}
        self._review = None
        self._paused = None

    def remember_pause(self, journal):
        """Retain only a memory estimate, never a resume ticket or document paths."""
        self._paused = None
        if journal.get("stage") != "low_memory":
            return
        history = journal.get("memory", {})
        before = history.get("paused_before", {})
        if not before.get("stage") or not before.get("pid"):
            return
        category = before.get("category")
        phase = before.get("phase")
        self._paused = dict(change_id=journal["change_id"], stage=before["stage"], pid=before["pid"],
                            category=category, phase=phase,
                            step_mb=_step_budget(self.config, history, category, phase, journal),
                            process_shortfall_at_pause_mb=before.get("process_shortfall_mb"))

    def require_build_headroom(self, adapter, session, name, *, assembly):
        # Only this exact queue step already passed the history-aware budget.
        # A dependent rebuild or a second thread must obtain its own admission.
        if (getattr(adapter, "guard_native_builds", False) is not True
                or getattr(self._writer, "admitted", None) == (session.id, name)):
            return
        self.require_document_headroom(adapter, assembly=assembly, operation="build")

    def require_document_headroom(self, adapter, *, assembly=False, operation="readback"):
        """Check standalone native work without borrowing another project's calibration."""
        reserve = max(self.config.reserve_mb, getattr(adapter, "memory_reserve_mb", 0))
        category = "assembly" if assembly else "document"
        step = _step_budget(self.config, {}, category)
        pid = getattr(adapter, "_project_pid", None)
        release = getattr(adapter, "release_project_references", None)
        wait = getattr(adapter, "wait_project_memory", None)
        standalone = getattr(adapter, "standalone_memory", None) if pid is None else None
        cleanup = None
        deadline = None
        sample = getattr(adapter, "project_pressure_sample", None)
        pressure = None

        def finish_pressure():
            if pressure is None:
                return
            last = sample(pid)
            if last and last["client_pid"] == pressure["before"]["client_pid"]:
                pressure["after_wait"] = last
                pressure["change_mb"] = {key: last[key] - pressure["before"][key] for key in
                                         ("solidworks_mb", "client_mb", "other_commit_mb", "system_commit_mb")}
            details["pinned_cleanup"] = pressure
            tracker = getattr(adapter, "standalone_memory", None)
            if tracker is not None:
                tracker.summary = {**tracker.summary, "last_pinned_cleanup": pressure}

        while True:
            available = _available()
            budget = _system_budget(available, reserve, step)
            details = dict(resource="memory", category=category, operation=operation, **available, **budget)
            if cleanup:
                details["client_cleanup"] = cleanup
            if getattr(adapter, "memory_hard_limit_mb", 0):
                status = adapter.memory_status()
                current, limit = status["committed_mb"], status["hard_limit_mb"]
                if current + step >= limit:
                    details.update(committed_mb=current, hard_limit_mb=limit,
                                   process_shortfall_mb=current + step + 1 - limit)
                    raise CadError(TARGET_BUSY, f"native {operation} would reach the worker limit", details=details)
            if budget["system_memory_sufficient"] is not False:
                finish_pressure()
                return
            if standalone is not None:
                # Only reclaim client cycles once. Never attach to CAD to make room.
                cleanup = standalone.reclaim()
                standalone = None
                continue
            # Pump COM only on the owning thread of an already pinned project.
            # Never attach, close documents or restart a desktop to gain headroom.
            if not (type(pid) is int and pid > 0 and callable(release) and callable(wait) and self.config.memory_wait_s):
                break
            if deadline is None:
                deadline = time.monotonic() + self.config.memory_wait_s
                if callable(sample) and (before := sample(pid)):
                    pressure = dict(pid=pid, operation=operation, category=category, before=before)
                release(pid)
                if pressure is not None:
                    pressure["after_release"] = sample(pid)
                continue
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                finish_pressure()
                break
            wait(pid, min(1., remaining))
        raise CadError(TARGET_BUSY, f"insufficient memory for native {operation}", details=details)

    def status(self, adapter=None, *, change_id=None):
        available = _available()
        reserve = max(self.config.reserve_mb, getattr(adapter, "memory_reserve_mb", 0))
        capacity = os.cpu_count() or 1
        if self.config.process_planning and os.name == "nt":
            capacity = min(capacity, 61)  # ProcessPoolExecutor's Windows limit
        if available:
            room = min(available.values()) - reserve
            capacity = min(capacity, max(0, room // self.config.planning_mb))
        paused = self._paused
        forecast = None
        if paused and paused["change_id"] == change_id and self.snapshot is None:
            forecast = {**paused, **_system_budget(available, reserve, paused["step_mb"])}
        standalone = {kind: _system_budget(available, reserve, _step_budget(self.config, {}, kind))
                      for kind in ("document", "assembly")}
        tracker = getattr(adapter, "standalone_memory", None)
        return dict(ok=True, cad_writers=1, planning_capacity=capacity, paused_step=forecast,
                    **({"standalone_client_memory": tracker.summary} if tracker is not None else {}),
                    standalone_steps=standalone, planning_step=_system_budget(available, reserve, self.config.planning_mb),
                    **self.config.model_dump(), effective_reserve_mb=reserve, running=self.snapshot, **available)

    def plan(self, service, jobs, frame, change_id, cancelled=None, *, bindings=None, metrics=None):
        """Bound outstanding futures and temporary geometry even for thousands of drawings."""
        adapter = service._target().adapter
        plans = []
        initial = self.status(adapter)
        limit = min(len(jobs), initial["planning_capacity"])
        ceiling = limit
        stable = restored = 0
        isolated = self.config.process_planning and limit > 1
        peak = 0
        recycled = 0
        batches = 0
        lowest = limit
        last_reclaim = None

        def check_cancelled():
            if cancelled and cancelled():
                raise JobCancelled(TARGET_BUSY, "stopped before creating CAD documents",
                                   details=dict(planned=len(plans), total=len(jobs)))

        # An idle spawned process still holds its interpreter and CAD-neutral caches.
        # Retire an oversized pool only between completed batches. No CAD calls here.
        with ExitStack() as workers:
            pool = None
            while len(plans) < len(jobs):
                check_cancelled()
                status = self.status(adapter) if plans else initial
                capacity = status["planning_capacity"]
                # A fresh executor starts children lazily. Increase submissions only
                # after repeated samples with the smaller pool still resident.
                if pool is not None and limit < ceiling and capacity > limit and len(jobs)-len(plans) > limit:
                    stable += 1
                    if stable >= 8 * 2**min(restored, 6):
                        limit = min(ceiling, capacity, 2*limit)
                        stable = 0
                        restored += 1
                else:
                    stable = 0
                if pool is not None and (not capacity or (isolated and capacity < limit)):
                    self.snapshot = dict(stage="reclaiming_planners", workers=0, change_id=change_id,
                                         planned=len(plans), total=len(jobs))
                    before = status
                    workers.close()
                    pool = None
                    recycled += 1
                    check_cancelled()
                    # Do not fan out to the pre-pressure size just because workers exited.
                    limit = min(limit, capacity or max(1, limit // 2))
                    status = self.status(adapter)
                    capacity = status["planning_capacity"]
                    last_reclaim = dict(planned=len(plans), before_capacity=before["planning_capacity"],
                                        after_capacity=capacity,
                                        available_delta_mb={k: status[k]-before[k] for k in
                                                            ("available_commit_mb", "available_ram_mb")
                                                            if k in before and k in status})
                size = min(limit, capacity, len(jobs) - len(plans))
                if not size:
                    raise CadError(TARGET_BUSY, "insufficient planning memory",
                                   details=dict(resource="memory", planned=len(plans), total=len(jobs),
                                                recycled_pools=recycled, last_reclaim=last_reclaim, **status["planning_step"]))
                if pool is None:
                    limit = size
                    # Never fork the live CAD host. All children exit before the writer is pinned.
                    executor = (ProcessPoolExecutor(max_workers=ceiling, mp_context=multiprocessing.get_context("spawn"))
                                if isolated else ThreadPoolExecutor(max_workers=ceiling, thread_name_prefix="drawing-plan"))
                    pool = workers.enter_context(executor)
                peak = max(peak, size)
                lowest = min(lowest, limit)
                batches += 1
                self.snapshot = dict(stage="planning", workers=size, change_id=change_id,
                                     planned=len(plans), total=len(jobs), recycled_pools=recycled, restored_batches=restored)
                batch = jobs[len(plans):len(plans) + size]
                effective = [job.model_copy(update={"drawing": service._learned_drawing_defaults(job.drawing)[0]})
                             for job in batch]
                checks = [[item for name in (job.part.name, service._name_of(job.drawing))
                           for item in (bindings or {}).get(name, ())] for job in effective]
                if isolated:
                    for plan, error in pool.map(_prepare_isolated, effective, [frame] * size, checks):
                        if error:
                            raise CadError(**error)
                        plans.append(plan)
                else:
                    plans.extend(pool.map(_prepare, effective, [frame] * size, checks))
        check_cancelled()  # The last planning batch may finish after a request. Do not pin CAD.
        if metrics is not None:
            metrics.update(isolated=isolated, batches=batches, peak_batch=peak, smallest_pool=lowest,
                           recycled_pools=recycled, restored_batches=restored, last_reclaim=last_reclaim)
        return peak, plans

    def run(self, service, jobs, assembly=None, assembly_drawing=None, cancelled=None, *, resume=False,
            required_mounting_sites=None):
        if not self.gate.acquire(blocking=False):
            raise CadError(TARGET_BUSY, "a project is already running")
        try:
            schedule = schedule_report(assembly, required_mounting_sites)
            if schedule and schedule["issues"]:
                raise CadError(CHECKS_NOT_PASSED, "assembly differs from independent mounting schedule",
                               details={"mounting_schedule": schedule})
            session = service._session()
            baseline = project_baseline(session, assembly)
            target = service._target(session.target_id)
            with target.lock:
                if service._session() is not session:
                    raise CadError(TARGET_BUSY, "project session changed")
                try:
                    return self._draw(service, session, target, jobs, assembly, assembly_drawing, cancelled, resume, schedule, baseline)
                except _ProjectPaused as pause:
                    from .project_recovery import save_recovery

                    self.remember_pause(pause.progress.data)
                    # Review staging and the pinned sampler must finish unwinding before we hash the workspace.
                    if pause.progress.data["stage"] in ("cancelled", "receipt_interrupted"):
                        try:
                            pause.progress.verify_completed()
                        except (CadError, OSError):
                            pause.progress.save("verification_failed")
                            raise
                    try:
                        ticket = save_recovery(session, target, pause.progress, disconnected_host=pause.disconnected_host)
                        if ticket:
                            pause.details["project_recovery"] = ticket
                    except Exception as exc:
                        # Preserve the original pause even if a cross-service snapshot is unavailable.
                        pause.details["recovery_error"] = str(exc)
                    if pause.progress.data["stage"] == "cancelled":
                        raise JobCancelled(pause.code, pause.message, details=pause.details,
                                           hint="保留当前会话和 CAD 进程，使用原参数及 resume=true 核验后续画。") from pause
                    raise
        finally:
            self.snapshot = None
            self.gate.release()

    def _draw(self, service, session, target, jobs, assembly, drawing, cancelled, resume, schedule, baseline):
        if not jobs or (assembly is None) != (drawing is None):
            raise CadError(SPEC_INVALID, "supply part jobs and optionally both assembly and assembly_drawing")
        if assembly and assembly.name != drawing.model:
            raise CadError(SPEC_INVALID, "assembly drawing references the wrong model")
        specs = [job.part for job in jobs]
        reused = set()
        if assembly:
            submitted = {job.part.name for job in jobs}
            referenced = {c.source[5:] for c in assembly.components if c.source.startswith("part:")}
            if not submitted <= referenced:
                raise CadError(SPEC_INVALID, "assembly does not reference every submitted part")
            if not referenced <= (submitted | set(service._models())):
                raise CadError(SPEC_INVALID, "assembly references an unknown part")
            reused = service._spec_dependencies(assembly) - submitted
            specs += [assembly, drawing]
        numbers = [("part:" + job.part.name, job.part.part_no) for job in jobs]
        sources = []
        if assembly:
            numbers.append(("asm:" + assembly.name, assembly.part_no))
            refs = {c.source for c in assembly.components} | {e.source for e in assembly.bom_extras}
            for ref in sorted(refs):
                if ref.startswith("lib:") or (ref.startswith(("part:", "asm:")) and ref.split(":", 1)[1] in reused):
                    sources.append(service._source_info(ref))
        check_bom_numbers(numbers, sources)
        specs.extend(job.drawing for job in jobs)
        progress = ProjectProgress(session, specs, [service._name_of(item) for item in specs],
                                   resume, service._models(), self._pending, reused=reused,
                                   schedule_sha256=schedule["sha256"] if schedule else None,
                                   baseline_sha256=baseline_digest(baseline) if baseline else None)
        records = progress.records
        completed = {record["name"] for record in records}
        pending = self._pending.get(progress.path) if resume else None
        names = [service._name_of(item).casefold() for item in specs]
        used = {name.casefold() for name in service._models()} | {p.stem.casefold() for p in session.work.iterdir()}
        first_new = len(records) + int(pending is not None)
        if len(set(names)) != len(names) or set(names[first_new:]) & used:
            raise CadError(SPEC_INVALID, "use one job per unique part and new, distinct model and drawing names")
        if schedule:
            schedule.update(verify_geometry(service, jobs, assembly))
        elif (assembly and assembly.mounting_sites
              and (all(c.source.startswith("part:") for c in assembly.components)
                   or any(site.notch_fit for site in assembly.mounting_sites))):
            verify_geometry(service, jobs, assembly, notches_only=True)
        if not resume:
            # A rollback may have removed both the former model and its output.
            self._pending.pop(progress.path, None)
        reports, bindings = progress.reports, progress.bindings
        submitted = set(progress.order)
        for name, checks in bindings.items():
            if name not in submitted:
                check_inputs(service._models(), checks)
        try:
            count, plans = self.plan(service, jobs, target.part_drawing_frame_left_mm, session.id, cancelled,
                                     bindings=bindings, metrics=progress.data.setdefault("planning", {}))
        except JobCancelled as stop:
            # No new journal exists yet. On resume leave the old receipts and recovery manifest intact.
            if resume:
                progress.verify_completed()
            stop.details.update(_cancel_details(progress, "planning", saved=resume))
            stop.hint = "保留当前会话和 CAD 进程，使用原参数及 resume=true 续画。" if resume else "可用原参数重新提交。"
            raise
        adapter = target.adapter
        pin = getattr(adapter, "single_project", None)
        check = None
        monitor = getattr(adapter, "project_memory", None)
        with (pin() if pin else nullcontext(None)) as pid, (monitor(pid) if monitor else nullcontext()) as sampler:
            if resume and progress.data.get("pid") != pid:
                raise CadError(TARGET_BUSY, "the original project host is required to resume")
            identify = getattr(adapter, "project_connection_identity", None)
            host = identify() if identify else None
            if ((host and host["pid"] != pid) or (resume and progress.data.get("host") != host)):
                raise CadError(TARGET_BUSY, "project process identity changed or unavailable")
            if host:
                progress.data["host"] = host
            self._paused = None
            progress.data["pid"] = pid
            if self._review and (not resume or self._review.key != (progress.path, pid, adapter)):
                self._review.close()
                self._review = None
            headroom = _ProjectHeadroom(self.config, adapter, sampler, progress)

            def pause(stage, message, details):
                progress.save(stage)
                raise _ProjectPaused(message, details, progress)

            def ensure_active(boundary="final_review"):
                if cancelled and cancelled():
                    headroom.measure()
                    pause("cancelled", "stopped at project boundary", _cancel_details(progress, boundary, saved=True))
                if service._session() is not session:
                    raise CadError(TARGET_BUSY, "project session changed")

            saved_boundary = False

            def step(stage, category=None, phase=None):
                nonlocal saved_boundary
                just_saved, saved_boundary = saved_boundary, False
                if just_saved and host:
                    try:
                        code = adapter.reconnect_after_save(host)
                    except CadError as exc:
                        stage_failed = (exc.details or {}).get("stage")
                        if stage_failed not in {"rot_lookup", "saved_probe", "recovery_identity"}:
                            raise
                        progress.save("connection_lost")
                        message = ("original desktop registration unavailable after save" if stage_failed == "rot_lookup"
                                   else "original desktop busy or disconnected after save")
                        raise _ProjectPaused(message,
                                             dict(progress=str(progress.path), connection=exc.to_dict()["error"]),
                                             progress, disconnected_host=host) from exc
                    if code is not None:
                        progress.verify_completed()
                        progress.data["reconnections"] = progress.data.get("reconnections", 0) + 1
                        progress.data["last_reconnection"] = dict(completed=len(records), hresult=code)
                        progress.save("reconnected")
                record_saved = just_saved
                wait = getattr(adapter, "wait_project_memory", None) if pid else None
                deadline = None
                while True:
                    ensure_active(stage)
                    blocked, memory = headroom.check(category, phase)
                    if record_saved:
                        headroom.record_saved(pid, len(records))
                    self.snapshot = dict(stage=stage, pid=pid, completed=len(records), change_id=session.id,
                                         progress=str(progress.path), **memory)
                    if not blocked:
                        cleaned = (just_saved and deadline is None
                                   and headroom.cleanup_saved(adapter, pid, len(records)))
                        if deadline is not None or cleaned:
                            try:
                                progress.verify_completed()
                            except (CadError, OSError):
                                progress.save("verification_failed")
                                raise
                            ensure_active(stage)
                            if cleaned:
                                progress.save("saved")
                                just_saved = False
                                continue  # Sample both system and pinned process again.
                            headroom.history["recoveries"] = headroom.history.get("recoveries", 0) + 1
                            progress.save("resumed")
                        ensure_active(stage)  # Admission checks may themselves have waited on CAD.
                        return
                    if not callable(wait) or not self.config.memory_wait_s:
                        break
                    release = getattr(adapter, "release_project_references", None)
                    if memory.get("process_shortfall_mb"):
                        # A projected overrun after unload may be stale COM references.
                        # Try once on the pinned writer, never at the actual limit.
                        if (not just_saved or deadline is not None or not callable(release)
                                or memory["committed_mb"] >= memory["hard_limit_mb"]):
                            break
                    if deadline is None:
                        deadline = time.monotonic() + self.config.memory_wait_s
                        headroom.history["waiting_before"] = self.snapshot
                        progress.save("waiting_memory")
                        if callable(release):
                            headroom.release(release, pid)
                            continue
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    self.snapshot["memory_wait_remaining_s"] = round(remaining, 2)
                    wait(pid, min(1., remaining))
                headroom.history["paused_before"] = self.snapshot
                pause("low_memory", "project paused at memory reserve", self.snapshot)

            def record_verified(receipt):
                try:
                    progress.record(receipt)
                except (OSError, MemoryError):
                    # A successful close and readback preceded the attempted
                    # page/index write. Recover only that exact in-memory receipt.
                    if not progress.records or progress.records[-1] is not receipt.info:
                        raise
                    receipt.verify(service._models())
                    progress.verify_completed()
                    try:
                        # A standalone journal avoids depending on a partially
                        # published page index. Pause before any more CAD work.
                        progress.save("receipt_interrupted")
                    except (OSError, MemoryError) as exc:
                        raise CadError(CHECKS_NOT_PASSED, "cannot persist the verified project receipt",
                                       hint="保留当前工作区，核对已保存文件和检查点后再决定是否回退。",
                                       details=dict(change_id=session.id, checkpoint=checkpoint,
                                                    rolled_back=False, resume=False)) from exc
                    self._pending.pop(progress.path, None)
                    pause_error = _ProjectPaused("project paused after interrupted receipt write",
                                                 _cancel_details(progress, "receipt", saved=True), progress)
                    pause_error.hint = "保留当前会话和 CAD 进程，使用原参数及 resume=true 核验后续画。"
                    raise pause_error

            def build(item):
                nonlocal saved_boundary
                name = service._name_of(item)
                if name in completed:
                    return
                step(name, "assembly" if item is assembly or item is drawing else "document",
                     "assembly_drawing" if item is drawing else item.kind)
                started = time.monotonic()
                self._writer.admitted = (session.id, name) if sampler is not None else None
                try:
                    result = service.build(item)
                finally:
                    self._writer.admitted = None
                path = Path(result["file"])
                receipt = PendingBuild.capture(service._models().get(name), result,
                                               dict(name=name, kind=item.kind, file=str(path), pid=pid))
                try:
                    adapter.unload_generated([path])
                    service._check_rebuild(result)
                    receipt.verify(service._models())
                except Exception:
                    # Assembly drawings may already have written BOM properties to
                    # earlier parts. Preserve only the edits with matching digests.
                    progress.apply_bom_edits(result)
                    receipt.info["elapsed_s"] = round(time.monotonic() - started, 2)
                    self._pending[progress.path] = receipt
                    progress.data["pending"] = receipt.info
                    progress.save("pending_verification")
                    raise
                progress.apply_bom_edits(result)
                receipt.info["elapsed_s"] = round(time.monotonic() - started, 2)
                record_verified(receipt)
                saved_boundary = True

            step("checkpoint")
            # Planning and reconnecting to the original CAD process may both
            # take time. Check saved inputs again before admitting the next write.
            if resume:
                progress.verify_completed()
            checkpoint = progress.ensure_checkpoint(service)
            progress.save("pending_verification" if pending else "started")
            if pending:
                # Retry the interrupted close on the original registered object only.
                # A journal path alone must never select a document in the live CAD session.
                model = pending.verify(service._models())
                adapter.unload_generated([model.file])
                pending.verify(service._models())
                service._check_rebuild(dict(name=model.name, regen=model.regen, rules=summarize(model.findings)))
                progress.verify_completed()
                record_verified(pending)
                saved_boundary = True
                del self._pending[progress.path]
                completed.add(pending.info["name"])
            for job in jobs:
                build(job.part)
            if assembly:
                if reused or progress.sources:
                    progress.verify_completed()
                build(assembly)
                if any(job.prints_single_assembly_quantity() for job in jobs):
                    verify_print_quantities(jobs, service._models()[assembly.name].resolved)
                step("interference", "assembly", "interference")
                check = service.interference(assembly.name)
                verify_assembly_check(service._models()[assembly.name], check)
                if baseline:
                    verify_configurations(baseline, check["mounting"])
                # BOM properties must be fixed before creating dependent part drawings.
                build(drawing)
            for job in jobs:
                build(job.drawing)
            step("review")
            models = service._models()
            def before_review(name):
                model = models.get(name)
                owner = models.get(model.spec.model) if model and model.kind == "drawing" else None
                # Unregistered native files can also reference an assembly.
                category = "document" if owner and owner.kind == "part" else "assembly"
                phase = "review_assembly_drawing" if owner and owner.kind == "assembly" else "review_" + category
                step("review/" + name, category, phase)

            if pid and self._review is None:
                self._review = ProjectReview(progress, pid, adapter)
            if self._review:
                self._review.reused = 0
            review = service.prepare_review(
                _before_document=before_review, _project_review=self._review,
                _before_cached_document=lambda name: step("review-cache/" + name))
            headroom.measure()
            if pin or reports or baseline:
                evidence = (read_project_evidence(review, checkpoint) if pin
                            else json.loads(Path(review["evidence"]).read_text(encoding="utf-8-sig")))
                if baseline:
                    review["project_mounting"] = verify_baseline_review(baseline, evidence)
                native_inputs = verify_project_review(reports, evidence, bindings, solidworks=adapter.cad == "solidworks")
                if native_inputs:
                    review["native_calculation_inputs"] = native_inputs
            if pin:
                if assembly:
                    model = models[assembly.name]
                    matches = [row for row in evidence.get("assemblies", ())
                               if row["name"] == model.name and row["file"] == str(model.file)]
                    if len(matches) != 1:
                        raise CadError(CHECKS_NOT_PASSED, "missing or ambiguous project assembly review")
                    verify_assembly_check(model, matches[0], review=True)
            headroom.settle(adapter, pid, ensure_active)
            ensure_active()
            progress.verify_completed()
            if pin:
                verify_project_files(review, evidence, records, models, checkpoint)
            if self._review:
                review["reused_part_reviews"] = self._review.reused
                self._review.close()
                self._review = None
            progress.save("complete")
            return dict(ok=True, project=session.project, change_id=session.id, target=target.id, pid=pid,
                        progress=str(progress.path), resumed=len(completed),
                        planning_workers=count, planning=progress.data["planning"], plans=plans, created=records, interference=check,
                        checkpoint=checkpoint, review=review, review_only=True, memory=headroom.history,
                        **({"mounting_schedule": schedule} if schedule else {}))
