"""Reconcile one fixed snapshot drawing with its saved top-level occurrences."""
from collections import Counter
from pathlib import PureWindowsPath
import re

from .detailing import bom_display
from .native_bom import DrawingBomRow


def _index(rows, label):
    result = {}
    for row in rows:
        item = row.item if isinstance(row, DrawingBomRow) else row["item"]
        if type(item) is not int or item <= 0 or item in result:
            raise ValueError(f"invalid or duplicate {label} item")
        result[item] = row
    return result


def _names(values, label):
    names = set()
    for value in values:
        if (not isinstance(value, str) or not value or value.strip() != value or "/" in value or "\\" in value
                or value.casefold() in names):
            raise ValueError(f"missing or ambiguous {label}")
        names.add(value.casefold())


def _source(row, plan, versions, workspace):
    # Lexical comparison only. The adapter has already resolved these paths
    # and verified the native files. Expose no absolute path in the report.
    kind, _, reference = plan["source"].partition(":")
    relative, actual = PureWindowsPath(reference), PureWindowsPath(row.file)
    if (kind != "file" or relative.anchor or ".." in relative.parts or relative.suffix.casefold() != ".sldprt"
            or ".." in actual.parts or not row.configuration or not row.configuration.strip()):
        raise ValueError(f"invalid file or configuration for BOM item {row.item}")
    if workspace is not None:
        matches = actual == PureWindowsPath(workspace)/relative
    else:
        matches = PureWindowsPath(*actual.parts[-len(relative.parts):]) == relative
    if not matches:
        raise ValueError(f"wrong source file for BOM item {row.item}")
    if versions is not None:
        saved = [versions[name] for name in plan["instances"]]
        if (any(v["configuration"] != row.configuration for v in saved)
                or len({v["sha256"] for v in saved}) != 1
                or not re.fullmatch("[a-f0-9]{64}", saved[0]["sha256"])):
            raise ValueError(f"wrong configuration or mixed versions for BOM item {row.item}")
    return actual


def _leader(row, plan, owners, leaders):
    if len(row.balloon_targets) != 1:
        raise ValueError(f"expected one visible balloon for BOM item {row.item}")
    view, targets = row.balloon_targets[0]
    if (not isinstance(view, str) or not view.strip() or not isinstance(targets, (list, tuple))
            or len(targets) != 1 or targets[0] not in owners):
        raise ValueError(f"unbound or wrong balloon target for BOM item {row.item}")
    instance = owners[targets[0]]
    if leaders is not None:
        planned = leaders[row.item]
        if (planned["instance"] != instance or planned.get("part_no", plan["part_no"]) != plan["part_no"]
                or planned.get("child_path")):
            raise ValueError(f"wrong planned balloon instance for BOM item {row.item}")
    return dict(view=view, instance=instance, occurrences=list(targets))


def verify_drawing(rows, expected, occurrences, *, balloons=None, versions=None, workspace=None):
    """Verify a flat native drawing against the final drawing plan, independently of table order.

    Pass plan.balloons for exact leader identity, saved.verified_versions for
    configuration binding, and the workspace root to compare full source paths.
    Without the leader plan only membership of the leader's own row is knowable.
    """
    try:
        if not isinstance(occurrences, dict) or not occurrences:
            raise ValueError("missing saved occurrence mapping")
        _names(occurrences, "planned occurrence")
        _names(occurrences.values(), "saved occurrence")
        if versions is not None and versions.keys() != occurrences.keys():
            raise ValueError("saved versions differ from occurrence mapping")
        planned = _index(expected, "planned BOM")
        actual = _index(rows, "native BOM")
        leaders = _index(balloons, "balloon") if balloons is not None else None
        if (not planned or planned.keys() != actual.keys()
                or leaders is not None and leaders.keys() != planned.keys()):
            raise ValueError("missing or unexpected BOM item or balloon")
        if Counter(name for r in planned.values() for name in r["instances"]) != Counter(occurrences.keys()):
            raise ValueError("planned BOM differs from saved occurrence mapping")

        checked, sources, identifiers = [], set(), set()
        for item in sorted(planned):
            plan, row = planned[item], actual[item]
            if not isinstance(row, DrawingBomRow):
                raise ValueError("missing native BOM evidence")
            names = plan["instances"]
            if (not isinstance(names, (list, tuple)) or not names or type(row.qty) is not int
                    or type(plan["qty"]) is not int or row.qty != len(names) or row.qty != plan["qty"]):
                raise ValueError(f"wrong quantity for BOM item {item}")
            owners = {occurrences[name]: name for name in names}
            if (not isinstance(row.occurrences, (tuple, list))
                    or Counter(row.occurrences) != Counter(owners.keys())):
                raise ValueError(f"wrong occurrence membership for BOM item {item}")
            file = _source(row, plan, versions, workspace)
            identity = (file, row.configuration.casefold())
            number = plan["part_no"].strip().casefold()
            if not number or number in identifiers or identity in sources:
                raise ValueError(f"duplicate or ambiguous BOM source for item {item}")
            identifiers.add(number)
            sources.add(identity)
            _, code, title, _, material = bom_display(plan)
            if (not code or not title or row.part_no != code or row.title != title or row.material != material
                    or row.displayed_label is not None and row.displayed_label.split() not in
                    (file.stem.split(), f"{code} {title}".split())):
                raise ValueError(f"wrong displayed part number, title or material for BOM item {item}")
            leader = _leader(row, plan, owners, leaders)
            checked.append(dict(item=item, part_no=row.part_no, title=row.title, material=row.material,
                                qty=row.qty, file=file.name, configuration=row.configuration, instances=list(names),
                                occurrences=list(owners), balloon_targets=[leader]))
        return dict(passed=True, row_count=len(checked), instance_count=len(occurrences),
                    balloon_count=len(checked), rows=checked, planned_targets_checked=leaders is not None,
                    configurations_checked=versions is not None, workspace_checked=workspace is not None)
    except (KeyError, AttributeError, TypeError, IndexError) as exc:
        raise ValueError("incomplete snapshot drawing evidence") from exc
