"""Trial-only screw length notes linked to verified assembly BOM items."""
from collections import Counter, defaultdict
import math
import re


def _length(value):
    # A note is not a place to round a significant fraction of a millimetre.
    if not math.isfinite(value) or round(value, 3) <= 0 or not math.isclose(
            value, round(value, 3), rel_tol=0, abs_tol=1.e-6):
        raise ValueError("cannot express measured head-to-tip length on the sheet")
    return f"{value:.3f}".rstrip("0").rstrip(".")


def plan_screw_notes(parts, rows, result):
    """Use quantities only for completely covered items. Keep substitutes out of the target list."""
    by_file = {row["model"]: row for row in rows}
    if len(by_file) != len(rows) or len({row["item"] for row in rows}) != len(rows):
        raise ValueError("duplicate BOM source or item")

    def item(name):
        path, configuration, _ = parts[name]
        row = by_file[path]
        if row["configuration"] != configuration or not re.fullmatch("[1-9][0-9]*", row["item"]):
            raise ValueError("expected one configuration and a numeric printed item")
        return int(row["item"])

    groups, measures, substitutes = defaultdict(list), {}, defaultdict(set)

    def measure(number, dimensions):
        length = _length(dimensions["length_mm"])
        if measures.setdefault(number, length) != length:
            raise ValueError("one item has multiple screw lengths")

    targets, receivers = {}, defaultdict(Counter)
    for site in result["sites"]:
        screw = site["screw"]
        number, receiver = item(screw), item(site["receiver"])
        if site["issues"] or number == receiver or screw in targets:
            raise ValueError("check original installation sites before producing notes")
        measure(number, site["dimensions"])
        targets[screw] = number
        groups[number, receiver].append(screw)
        receivers[receiver][site["receiver"]] += 1
    counts = Counter(item(k) for k in parts)
    if (len(groups) != len(receivers) or any(len(uses) != counts[n] or len(set(uses.values())) != 1
                                            for n, uses in receivers.items())):
        raise ValueError("receiver needs location-specific screw instructions")
    if (not targets or any(counts[n] != count for n, count in Counter(targets.values()).items())
            or result["unassigned_holes"] or result["other_hits"]):
        raise ValueError("incomplete screw coverage or additional baseline interferences")

    for trial in result["mixups"]["trials"]:
        candidate = trial["candidate"]
        numbers = {item(k) for k in candidate["candidate_occurrences"]}
        number, = numbers
        measure(number, candidate["dimensions"])
        substitutes[number].add(targets[trial["screw"]])
    if not substitutes:
        raise ValueError("no comparable screws for a mix-up note")
    notes = ["防错试验，按件号分料，禁止混用或投产。"]
    assignments = []
    for (number, receiver), names in sorted(groups.items()):
        assignments.append(dict(item=number, receiver=receiver, length_mm=float(measures[number]),
                                occurrences=sorted(names)))
        notes.append(f"防错 件{number}头下长{measures[number]} mm，装入件{receiver}，共{len(names)}处。")
    for number in sorted(substitutes.keys() - set(targets.values())):
        others = "、".join(f"件{n}" for n in sorted(substitutes[number]))
        notes.append(f"防错 件{number}头下长{measures[number]} mm，不得替代{others}。")
    return dict(notes=notes, assignments=assignments, production_release=False, purchase_authorized=False)


def check_screw_notes(plan, native_notes, block):
    """Compare entire numbered lines, including the item boundaries and multiplicities."""
    note, = [n for n in native_notes if n["id"] == block["name"] and n["sheet"] == block["page"]]
    native = note["text"].splitlines()
    if (block["status"] != "verified" or native != block["text"].splitlines()
            or native != block["printed_lines"]):
        raise ValueError("technical note lines not confirmed on the print")
    found = []
    for line in native:
        if "防错" in line:
            found.append(re.sub(r"^\s*\d+\.\s*", "", line))
    if found and found != plan["notes"]:
        raise ValueError("existing mix-up notes are incomplete or differ from the assembly")
    return dict(plan, status="printed_lines_verified" if found else "proposal_only")
