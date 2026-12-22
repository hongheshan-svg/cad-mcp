"""Build one dependency-ordered work item per source and configuration."""
from collections import Counter, defaultdict
from graphlib import TopologicalSorter
import hashlib
import json

from .machine_impact import _register


def identity(key):
    return hashlib.sha256(json.dumps(key, ensure_ascii=False).encode()).hexdigest()[:20]


def plan(rows, catalog, *, flags=None, history=None):
    tree, models = _register(rows)
    by_file = defaultdict(set)
    numbers = defaultdict(set)
    sheets = defaultdict(set)
    kids = defaultdict(Counter)
    for path, key in tree.items():
        if path:
            kids[path[:-1]][key] += 1
    for model, config in models:
        by_file[model].add(config)
    if by_file.keys() != catalog.keys() or len({identity(k) for k in models}) != len(models):
        raise ValueError("incomplete or ambiguous model register")
    for file, configs in by_file.items():
        item = catalog[file]
        occurrences = [p for config in configs for p in models[file, config]["paths"] if p]
        if (item["count"] != len(occurrences) or sorted(item["configurations"]) != sorted(configs)
                or sorted(item["branches"]) != sorted({p[0] for p in occurrences})):
            raise ValueError("catalog quantity, configuration or station mismatch")
        if item["number"]:
            numbers[item["number"].casefold()].add(file)
        for drawing in item["drawings"]:
            sheets[drawing["file"]].add(file)
    graph = TopologicalSorter()
    for key in sorted(models):
        graph.add(key)
        for p in models[key]["paths"]:
            graph.add(key, *sorted(kids[p]))
    jobs = {}
    waves = []
    graph.prepare()
    while graph.is_active():
        ready = sorted(graph.get_ready())
        wave = []
        for key in ready:
            model, config = key
            rec = models[key]
            data = catalog[model]
            code = data["number"]
            ids = sorted(rec["paths"])
            counts = Counter(p[0] for p in ids if p)
            flags_here = []
            checks = []
            warnings = []
            if not code:
                checks.append("number_unassigned")
            if data["reused_number"] or code and len(numbers[code.casefold()]) != 1:
                checks.append("number_conflict")
            if len(by_file[model]) > 1:
                checks.append("split_configurations")
            if not data["drawings"]:
                checks.append("determine_make_buy_and_sheet_scope")
            if len(data["drawings"]) > 1:
                checks.append("multiple_sheets")
            for d in data["drawings"]:
                if len(sheets[d["file"]]) > 1:
                    checks.append("shared_sheet")
                if d["reported_dangling"] is None:
                    checks.append("attachment_unknown")
                elif d["reported_dangling"]:
                    checks.append("reported_dangling")
                    detail = (flags or {}).get(d["file"])
                    if detail:
                        flags_here.append(detail)
                        if detail["visible_anchors_on_page"]:
                            checks.append("visible_dangling")
            if data["ecn_rows"]:
                checks.append("revision_review")
            if data["purchase_rows"]:
                purchase = data["purchase_rows"]
                if len(purchase) != 1 or len(by_file[model]) != 1 or not code:
                    checks.append("purchase_scope_uncertain")
                elif type(purchase[0]["quantity"]) not in (float, int) or purchase[0]["quantity"] != len(ids):
                    checks.append("quantity_reconciliation")
            elif data["drawings"]:
                warnings.append("not_in_purchase_register")
            # Do not multiply the rolled-up whole-machine total again.
            bills = {}
            for path in ids:
                direct = tuple(sorted((identity(k), count) for k, count in kids[path].items()))
                bills.setdefault(direct, []).append(list(path))
            if len(bills) > 1:
                checks.append("instance_specific_bom")
            if rec["kind"] == "assembly" and () in bills:
                checks.append("unexpanded_assembly")
            previous = (history or {}).get(key)
            if previous:
                checks.extend(previous["issues"])
            if any(c in checks for c in ("visible_dangling", "number_conflict", "volume_conflict")):
                priority = 0
            elif any(c in checks for c in ("reported_dangling", "revision_review", "quantity_reconciliation",
                                            "instance_specific_bom", "mass_mismatch", "mounting_hold")):
                priority = 1
            else:
                priority = 2 if data["drawings"] else 3
            task = identity(key)
            jobs[task] = dict(id=task, model=model, configuration=config, number=code, kind=rec["kind"],
                              sha256=rec["facts"]["sha256"], drawings=rec["facts"]["drawings"],
                              is_root=ids == [()], instances=sum(counts.values()), stations=dict(counts),
                              paths=[list(p) for p in ids], priority=priority, wave=len(waves),
                              child_bills=[dict(children=dict(bill), parents=paths) for bill, paths in bills.items()
                                           if rec["kind"] == "assembly"],
                              issues=sorted(set(checks)), notes=warnings, purchase=data["purchase_rows"],
                              changes=data["ecn_rows"], flags=flags_here, history=previous,
                              drawing_scope_verified=False, production_release=False)
            wave.append(task)
        waves.append(sorted(wave, key=lambda item: (jobs[item]["priority"], item)))
        graph.done(*ready)
    tasks = list(jobs.values())
    issues = Counter(code for task in tasks for code in task["issues"])
    summary = dict(active_instances=len(rows)-1, sources=len(by_file), work_items=len(tasks),
                   parts=sum(t["kind"] == "part" for t in tasks), assemblies=sum(t["kind"] == "assembly" for t in tasks),
                   top_level=sum(len(p) == 1 for p in tree), shared_across_branches=sum(len(t["stations"]) > 1 for t in tasks),
                   direct_drawing_models=sum(bool(d["drawings"]) for d in catalog.values()), drawing_files=len(sheets),
                   purchase_models=sum(bool(d["purchase_rows"]) for d in catalog.values()),
                   issue_counts=dict(issues), wave_sizes=list(map(len, waves)),
                   prior_replicas=sum(bool((t["history"] or {}).get("versions")) for t in tasks),
                   urgent_jobs=sum(t["priority"] == 0 for t in tasks))
    return dict(jobs=jobs, waves=waves, summary=summary, release_verified=False, production_release=False)


def review_queue(data, previous=None):
    """Rank open exceptions separately from new evidence. Neither queue approves a build."""
    jobs = data["jobs"]
    prior = previous["jobs"] if previous is not None else {}
    changes = data.get("impact", {}).get("changes", [])
    source = {identity((r["model"], r["configuration"])): r["reasons"] for r in changes}
    delta = []
    urgent = {}
    affected = set()
    suppression_changed = previous is not None and previous["suppressed"] != data["suppressed"]
    # A source report may change outside the projected fields, e.g. a different
    # dangling count still maps to the same "reported_dangling" issue.
    inputs_changed = previous is not None and any(
        previous["inputs"].get(k) != data["inputs"].get(k)
        for k in ("native_root", "snapshot", "catalog", "flags", "history", "standard_bom"))
    fields = ("number", "sha256", "drawings", "paths", "child_bills", "purchase", "changes", "flags",
              "history", "issues", "notes", "kind")
    for wave in data["waves"]:
        for key in wave:
            job = jobs[key]
            old = prior.get(key)
            reasons = set(source.get(key, ()))
            if old is None:
                reasons.add("added" if previous is not None else "baseline")
            else:
                reasons.update(f for f in fields if job[f] != old[f])
                if job.get("standard_evidence") != old.get("standard_evidence"):
                    reasons.add("standard_evidence")
            if job["is_root"] and suppression_changed:
                reasons.add("suppression")
            if any(child in affected for bill in job["child_bills"] for child in bill["children"]):
                reasons.add("dependency")
            if job["is_root"] and inputs_changed and not reasons:
                reasons.add("source_report")
            if reasons:
                affected.add(key)
                delta.append(dict(id=key, wave=job["wave"], number=job["number"], reasons=sorted(reasons),
                                  priority=job["priority"], issues=job["issues"]))
            if job["priority"] == 0:
                for issue in ("number_conflict", "visible_dangling", "volume_conflict"):
                    if issue not in job["issues"]:
                        continue
                    # One decision per conflicting number, never merge the underlying native jobs.
                    handle = job["number"].casefold() if issue == "number_conflict" and job["number"] else key
                    group = urgent.setdefault((issue, handle), dict(issue=issue, number=job["number"], jobs=[]))
                    group["jobs"].append(key)
    removed = sorted(prior.keys() - jobs.keys())
    for key in removed:
        delta.append(dict(id=key, number=prior[key]["number"], reasons=["removed"], issues=[]))
    stable = len(jobs) - len(affected)
    return dict(delta=delta, urgent=list(urgent.values()),
                summary=dict(unchanged_jobs=stable, recheck_jobs=len(affected), removed_jobs=len(removed),
                             urgent_groups=len(urgent), evidence_unchanged=previous is not None and
                             not delta and not changes and not suppression_changed))
