"""Bounded observations after CAD unloads. A trend is not proof of a leak."""


CLIENT_COUNTERS = ("client_working_set_mb", "system_ram_used_mb", "client_com_interfaces", "client_handles", "client_gdi", "client_user",
                   "kernel_paged_mb", "kernel_nonpaged_mb", "system_handles")
HOST_COUNTERS = ("solidworks_working_set_mb", "solidworks_handles", "solidworks_gdi", "solidworks_user")


def record_phase_resources(stats, before, after):
    """Bounded per-phase deltas. A missing counter is not a zero measurement."""
    if before.get("client_pid") != after.get("client_pid"):
        return
    delta = after["client_mb"] - before["client_mb"]
    stats["client_net_change_mb"] = stats.get("client_net_change_mb", 0) + delta
    for key in (*HOST_COUNTERS, "client_handles", "client_com_interfaces", "client_gdi", "client_user"):
        if type(before.get(key)) is not int or type(after.get(key)) is not int:
            continue
        change = after[key] - before[key]
        counters = stats.setdefault("resources", {})
        row = counters.setdefault(key, dict(samples=0, net_change=0, max_increase=0))
        row["samples"] += 1
        row["net_change"] += change
        row["max_increase"] = max(row["max_increase"], change)


def record_unload(summary, row):
    recent = summary.get("recent_unloads", [])
    if recent and recent[-1]["pid"] != row["pid"]:
        recent = []
    if recent and recent[-1]["boundary"] == row["boundary"]:
        recent = recent[:-1]  # Same save after a collection or memory wait.
    recent = [*recent[-15:], row]
    summary["recent_unloads"] = recent
    # A missing sample or a change in open document count breaks comparability.
    start = len(recent) - 1
    while start:
        prev = recent[start - 1]
        if (prev.get("documents") != row.get("documents")
                or prev["boundary"] + 1 != recent[start]["boundary"]):
            break
        start -= 1
    samples = recent[start:]
    metrics = {}
    growing = []
    for key in ("solidworks_mb", "client_mb", *CLIENT_COUNTERS, *HOST_COUNTERS,
                "system_commit_mb", "other_commit_mb"):
        if key == "other_commit_mb":
            values = [s["system_commit_mb"] - s["solidworks_mb"] - s["client_mb"] for s in samples]
        else:
            values = [s.get(key) for s in samples]
        if None in values:
            continue
        rises = 0
        for a, b in zip(values, values[1:]):
            rises = rises + 1 if b > a else 0
        metrics[key] = dict(delta=values[-1] - values[0], consecutive_rises=rises)
        if rises >= 4:
            growing.append(key)
    summary["unload_trend"] = dict(samples=len(samples), first_boundary=samples[0]["boundary"],
                                   last_boundary=row["boundary"], metrics=metrics, rising=growing)
