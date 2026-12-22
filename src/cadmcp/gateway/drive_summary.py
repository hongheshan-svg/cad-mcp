"""Small review responses. Perform all geometry and policy checks before projecting."""
def _base(r):
    report = {k: r[k] for k in ("status", "basis", "issues", "pending", "selection_review",
                              "motion_authorized", "production_release", "assembly_release",
                              "purchase_authorized", "tool_authorized", "rework_authorized",
                              "scope", "source_sha256", "thread_verified", "checks") if k in r}
    if "job" in r:
        report["checks"] = r["job"]["checks"]
    return dict(report, summary=True, full_result="detail=true")


def _blocked(sweep):
    return {name: sweep["checks"][name] for name in sweep["blocked"]}


def face_summary(r):
    report = _base(r)
    report.update(slot={k: v for k, v in r["slot"].items() if k != "arms"},
                  shaft_end_mm=r["shaft_end_mm"], phase=r["phase"],
                  flat_blockers=_blocked(r["flat"]["sweep"]),
                  tip_blockers=_blocked(r["tip_envelope"]), holder_blockers=_blocked(r["holder"]),
                  surrounding_count=len(r["surrounding"]),
                  options=[dict(opening_mm=row["opening_mm"], land_mm=row["land_mm"],
                                issues=row["issues"], blockers=_blocked(row["sweep"])) for row in r["options"]])
    side = r["side"]
    if side:
        report["side"] = dict(issues=side["issues"], turn_verified=False,
                              paths=[dict(angle_deg=p["angle_deg"], blockers=_blocked(p["sweep"]),
                                          probes=[dict(turn_deg=s["turn_deg"], blockers=_blocked(s["check"]))
                                                  for s in p["probes"]]) for p in side["paths"]])
    if "installed" in r:
        report["installed"] = {k: r["installed"][k] for k in ("readback", "solid_count")}
    return report


def register_summary(r):
    report = _base(r)
    reg = r["register"]
    report["register"] = {k: reg[k] for k in ("trial_key", "issues", "pending", "scope") if k in reg}
    if "budget" in r:
        budget = r["budget"]
        report["budget"] = {k: v for k, v in budget.items() if k not in ("inventory", "revisions")}
        report["budget"]["revisions"] = {
            k: dict(selective_coverage=v["selective_coverage"], uncovered_count=len(v["uncovered_readings_mm"]),
                    single_shim_count=len(v["single_shims_mm"])) for k, v in budget["revisions"].items()}
        report["support_radial_mm"] = r["measurements"]["support_radial_mm"]
        report["baseline_overlap"] = {k: v["within_zone"] for k, v in r["baseline_overlap"].items()}
    if "coverage" in r:
        report["coverage"] = r["coverage"]
    if "states" in r:
        report["states"] = {k: dict(readback=s["readback"], solid_count=s["solid_count"])
                            for k, s in r["states"].items()}
    return report
