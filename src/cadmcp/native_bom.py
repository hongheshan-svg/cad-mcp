"""Convert a native occurrence tree into the same BOM used by registered models."""
from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from pathlib import Path

from .bom_export import Coder, Node
from .errors import CHECKS_NOT_PASSED, SPEC_INVALID, CadError

BOM_PROPERTIES = {"partno", "description", "specification", "material",
                  "surfacetreatment", "vendor", "cadmcpbomkind"}


def property_key(name: str) -> str:
    key = name.casefold().replace("_", "").replace(" ", "")
    return {"partnumber": "partno", "title": "description", "图号": "partno", "名称": "description",
            "规格": "specification", "材料": "material", "表面处理": "surfacetreatment", "供应商": "vendor"}.get(key, key)


def part_bom_kind(category: str) -> str:
    if category in {"purchased", "standard"}:
        return category
    if category in {"machined", "casting", "weldment", "sheet_metal"}:
        return "part"
    raise CadError(SPEC_INVALID, f"Unsupported BOM category {category!r}")


def classified_properties(properties: dict[str, str], kind: str) -> dict[str, str]:
    """Bind a generated model to the spec classification without ambiguous aliases."""
    result = {}
    for key, value in properties.items():
        if property_key(key) != "cadmcpbomkind":
            result[key] = value
        elif value.strip().casefold() != kind:
            raise CadError(SPEC_INVALID, f"{key} conflicts with BOM classification {kind!r}")
    return {**result, "CADMCP_BOM_KIND": kind}


@dataclass(frozen=True)
class NativeBomOccurrence:
    file: Path
    kind: str
    instance: str
    configuration: str | None
    properties: dict[str, str]
    unit_mass_kg: float | None = None
    children: tuple[NativeBomOccurrence, ...] = field(default_factory=tuple)

    @property
    def identity(self) -> tuple[Path, str | None]:
        return self.file, self.configuration

    @property
    def label(self) -> str:
        return str(self.file) + (f" [{self.configuration}]" if self.configuration else "")


@dataclass(frozen=True)
class DrawingBomRow:
    item: int
    part_no: str
    qty: int
    file: Path
    configuration: str | None = None
    occurrences: tuple[str, ...] | None = None
    title: str | None = None
    material: str | None = None
    displayed_label: str | None = None
    balloon_targets: tuple[tuple[str, tuple[str, ...]], ...] = ()


def shared_balloon_children(variants: list[dict[str, tuple[str, str]]]) -> list[str]:
    """Intersect active relative leaf paths by (part SHA256, configuration), before visibility checks."""
    if len(variants) < 2:
        raise ValueError("expected at least two active occurrence inventories")
    for inventory in variants:
        seen = set()
        for path, (digest, config) in inventory.items():
            if (not re.fullmatch(r"[0-9a-f]{64}", digest) or not config.strip()
                    or not path.strip() or path.casefold() in seen):
                raise ValueError("invalid or ambiguous active child")
            seen.add(path.casefold())
    common = set(variants[0])
    for inventory in variants[1:]:
        common = {p for p in common if p in inventory and tuple(inventory[p]) == tuple(variants[0][p])}
    return sorted(common)


def bind_drawing_balloons(rows: list[DrawingBomRow], balloons: Iterable[dict]) -> list[DrawingBomRow]:
    """Preserve every visible leader, including repeated items in different views."""
    groups = {row.item: [] for row in rows}
    for balloon in balloons:
        try:
            item = drawing_number(balloon["item"])
        except ValueError as exc:
            raise CadError(CHECKS_NOT_PASSED, "invalid visible BOM balloon number") from exc
        targets = balloon["occurrences"]
        if item not in groups or not targets or not all(isinstance(t, str) and t.strip() for t in targets):
            raise CadError(CHECKS_NOT_PASSED, f"unbound BOM balloon {item} in {balloon['view']}")
        groups[item].append((balloon["view"], tuple(sorted(targets))))
    return [replace(row, balloon_targets=tuple(sorted(groups[row.item]))) for row in rows]


def _qualified_occurrences(nodes, parent=""):
    for node in nodes:
        name = node.instance
        prefix = parent + "/" if parent else ""
        path = name if "/" in name else prefix + name
        if (path.startswith("/") or path.rpartition("/")[0] != parent or not path.startswith(prefix)
                or not name.strip() or not path.rpartition("/")[2].strip()):
            raise CadError(CHECKS_NOT_PASSED, f"inconsistent BOM occurrence path {name} under {parent}")
        yield path, node
        yield from _qualified_occurrences(node.children, path)


def balloon_inventory(root: NativeBomOccurrence, digests: dict[Path, str], occurrence: str | None = None):
    """Extract one subassembly's BOM-included leaf parts, relative to its native occurrence."""
    if root.kind != "assembly":
        raise CadError(SPEC_INVALID, "balloon scope requires an assembly")
    scope = root
    if occurrence is not None:
        if not occurrence.strip() or "/" in occurrence or "\\" in occurrence:
            raise CadError(SPEC_INVALID, "expected a top-level instance name")
        matches = [node for node in root.children if node.instance.casefold() == occurrence.casefold()]
        if len(matches) != 1 or matches[0].instance != occurrence or matches[0].kind != "assembly":
            raise CadError(SPEC_INVALID, f"expected one active top-level subassembly: {occurrence}")
        scope = matches[0]
    for node in (root, scope):
        if (not node.configuration or not node.configuration.strip()
                or not re.fullmatch(r"[0-9a-f]{64}", digests.get(node.file, ""))):
            raise CadError(CHECKS_NOT_PASSED, "missing verified assembly configuration or digest")
    prefix = occurrence + "/" if occurrence else ""
    leaves, seen = {}, set()
    for path, node in _qualified_occurrences(scope.children, occurrence or ""):
        relative = path[len(prefix):]
        if (not node.configuration or not node.configuration.strip()
                or not re.fullmatch(r"[0-9a-f]{64}", digests.get(node.file, ""))
                or relative.casefold() in seen or "\\" in relative
                or any(p in (".", "..") or p.strip() != p for p in relative.split("/"))
                or node.kind not in {"assembly", "part"} or (node.kind == "part" and node.children)):
            raise CadError(CHECKS_NOT_PASSED, f"invalid or ambiguous balloon occurrence {path}")
        seen.add(relative.casefold())
        if node.kind == "part":
            leaves[relative] = [digests[node.file], node.configuration]
    if not leaves:
        raise CadError(CHECKS_NOT_PASSED, "no active BOM leaf parts in balloon scope")
    codes = {value.strip() for key, value in scope.properties.items()
             if property_key(key) == "partno" and value.strip()}
    if len(codes) > 1:
        raise CadError(CHECKS_NOT_PASSED, "ambiguous assembly part number")
    return dict(occurrence=occurrence, scope_file=str(scope.file), scope_part_no=next(iter(codes), None),
                scope_configuration=scope.configuration,
                scope_sha256=digests[scope.file], inventory=dict(sorted(leaves.items())))


def _active_targets(nodes):
    for path, _ in _qualified_occurrences(nodes):
        yield path.casefold()


def drawing_bom_rows(rows: list[DrawingBomRow], file_label: Callable[[Path], str] = str) -> list[dict]:
    return [{"item": row.item, "part_no": row.part_no, "qty": row.qty, "file": file_label(row.file),
             "title": row.title, "material": row.material,
             **({"balloon_targets": [{"view": view, "occurrences": list(paths)} for view, paths in row.balloon_targets]}
                if row.balloon_targets else {}),
             **({"displayed_label": row.displayed_label} if row.displayed_label is not None else {})}
            for row in sorted(rows, key=lambda row: row.item)]


def drawing_number(text: str) -> int:
    if not re.fullmatch(r"[0-9]+(?:\.0+)?", text.strip()):
        raise ValueError(f"invalid drawing BOM item or quantity {text!r}")
    number = int(text.strip().partition(".")[0])
    if number <= 0:
        raise ValueError(f"invalid drawing BOM item or quantity {text!r}")
    return number


def review_parts_only_drawing(rows: list[dict], balloons: list[dict]) -> dict:
    """Review a drawing against its active BOM members without rewriting item numbers."""
    findings, by_item, by_number = [], {}, {}
    reported = []
    ambiguous_items = set()
    for row in rows:
        item = drawing_number(row["item"])
        quantity = drawing_number(row["quantity"])
        active = [member for member in row["members"] if member["active"]]
        if item in by_item:
            findings.append({"kind": "duplicate_item_number", "item": item})
            ambiguous_items.add(item)
        by_item.setdefault(item, set()).update(member["instance"].casefold() for member in active)
        for member in active:
            if number := member["part_no"].strip():
                group = by_number.setdefault(number.casefold(), {"part_no": number, "sources": set(), "items": set()})
                group["sources"].add((member["file"], member["configuration"]))
                group["items"].add(item)
        if quantity != len(active):
            findings.append({"kind": "quantity_mismatch", "item": item, "label": row["label"],
                             "drawing_qty": quantity, "active_qty": len(active)})
        reported.append({"item": item, "label": row["label"], "drawing_qty": quantity, "active_qty": len(active),
                         "inactive_qty": len(row["members"]) - len(active), "members": row["members"]})
    for group in by_number.values():
        if len(group["sources"]) > 1:
            findings.append({"kind": "duplicate_part_number", "part_no": group["part_no"],
                             "items": sorted(group["items"]), "sources": sorted(group["sources"])})
    linked = set()
    for balloon in balloons:
        try:
            item = drawing_number(balloon["item"])
        except ValueError:
            continue
        targets = {name.casefold() for name in balloon["occurrences"]}
        if item in by_item and item not in ambiguous_items and targets and targets <= by_item[item]:
            linked.add(item)
    for row in reported:
        active = [member for member in row["members"] if member["active"]]
        if row["item"] not in linked and active and all(member.get("model_hidden") is True for member in active):
            findings.append({"kind": "hidden_members_without_balloon", "item": row["item"], "label": row["label"],
                             "occurrences": [member["instance"] for member in active]})
    return {"rows": sorted(reported, key=lambda row: row["item"]), "findings": findings,
            "linked_balloon_items": sorted(linked), "items_without_verified_balloon": sorted(by_item.keys() - linked)}


def native_leaf_occurrences(root: NativeBomOccurrence) -> Iterable[NativeBomOccurrence]:
    for child in root.children:
        if child.kind == "part":
            yield child
        else:
            yield from native_leaf_occurrences(child)


def reconcile_parts_only_drawing(table: dict, configuration: str | None,
                                 assembly_parts: Iterable[tuple[Path, str | None, str]]) -> dict:
    """Keep the drawing item numbers and compare active row members to saved assembly occurrences."""
    if table["configuration"] != configuration:
        raise CadError(CHECKS_NOT_PASSED, "parts-only BOM and saved assembly are in different configurations",
                       hint=f"Drawing uses {table['configuration']!r}. Assembly uses {configuration!r}.")

    def identities(counts):
        return [{"file": str(file), "configuration": cfg, "instance": instance, "count": count}
                for (file, cfg, instance), count in sorted(counts.items(), key=lambda item: str(item[0]).casefold())]

    available = Counter((path, cfg, name.casefold()) for path, cfg, name in assembly_parts)
    remaining = available.copy()
    rows, findings = [], list(table["findings"])
    linked = set(table["linked_balloon_items"])
    for row in table["rows"]:
        expected = Counter((Path(member["file"]), member["configuration"], member["instance"].casefold())
                           for member in row["members"] if member["active"])
        matched = expected & remaining
        remaining -= matched
        if extra := expected - matched:
            findings.append({"kind": "drawing_members_outside_assembly", "item": row["item"], "members": identities(extra)})
        rows.append({**row, "assembly_matched_qty": sum(matched.values()), "balloon_linked": row["item"] in linked and not extra})
    if remaining:
        findings.append({"kind": "assembly_members_missing_from_table", "members": identities(remaining)})
    verified = {row["item"] for row in rows if row["balloon_linked"]}
    return {**table, "rows": rows, "findings": findings, "assembly_leaf_count": sum(available.values()),
            "matched_occurrences": sum(available.values()) - sum(remaining.values()),
            "linked_balloon_items": sorted(verified), "items_without_verified_balloon": sorted({row["item"] for row in rows} - verified)}


def reconcile_drawing_bom(root: NativeBomOccurrence, bom: Node, rows: list[DrawingBomRow]) -> list[DrawingBomRow]:
    expected = {node.part_no: (node, qty) for node, qty in bom.children}
    if any(row.displayed_label is not None for row in rows):
        nodes_by_source = {node.source: node for node, _ in bom.children}
        resolved = []
        for row in rows:
            if row.displayed_label is not None:
                suffix = f" [{row.configuration}]" if row.configuration else ""
                node = nodes_by_source.get(str(row.file) + suffix)
                labels = [] if node is None else [row.file.stem.split(), f"{node.part_no} {node.title}".split()]
                if not row.displayed_label or row.displayed_label.split() not in labels:
                    raise CadError(CHECKS_NOT_PASSED, f"drawing BOM label for item {row.item} differs from its referenced model",
                                   hint=f"Drawing shows {row.displayed_label!r}. Model is {row.file.name!r}.")
                if not row.part_no:
                    row = replace(row, part_no=node.part_no)
            resolved.append(row)
        rows = resolved
    by_part = {row.part_no: row for row in rows}
    if any(row.item <= 0 or row.qty <= 0 or not row.part_no for row in rows):
        raise CadError(CHECKS_NOT_PASSED, "drawing BOM contains an invalid item, part number or quantity")
    if len(by_part) != len(rows) or len({row.item for row in rows}) != len(rows):
        raise CadError(CHECKS_NOT_PASSED, "drawing BOM contains duplicate part or item numbers")
    missing, extra = expected.keys() - by_part.keys(), by_part.keys() - expected.keys()
    if missing or extra:
        raise CadError(CHECKS_NOT_PASSED, "drawing BOM and assembly have different top-level part numbers",
                       hint=f"Missing on drawing {sorted(missing)}. Extra on drawing {sorted(extra)}.")
    by_source: dict[str, list[NativeBomOccurrence]] = {}
    for occurrence in root.children:
        by_source.setdefault(occurrence.label, []).append(occurrence)
    for number, (node, qty) in expected.items():
        row = by_part[number]
        occurrences = by_source[node.source]
        if row.qty != qty:
            raise CadError(CHECKS_NOT_PASSED, f"drawing BOM quantity for {number} is {row.qty}. The assembly has {qty}.")
        if row.file != occurrences[0].file or row.configuration != occurrences[0].configuration:
            raise CadError(CHECKS_NOT_PASSED, f"drawing BOM item {row.item} refers to a different file or configuration for {number}")
        if row.occurrences is not None and Counter(name.casefold() for name in row.occurrences) != Counter(
                occurrence.instance.casefold() for occurrence in occurrences):
            raise CadError(CHECKS_NOT_PASSED, f"drawing BOM item {row.item} refers to different assembly occurrences for {number}")
        if row.balloon_targets:
            active = Counter(_active_targets(occurrences))
            for view, targets in row.balloon_targets:
                for target in targets:
                    if active[target.casefold()] != 1:
                        raise CadError(CHECKS_NOT_PASSED,
                                       f"BOM balloon {row.item} in {view} points outside its active row: {target}")
        metadata = {property_key(key): value.strip() for key, value in occurrences[0].properties.items()}
        for field, value in (("description", row.title), ("material", row.material)):
            expected_value = metadata.get(field)
            if expected_value and value is not None and value.split() != expected_value.split():
                raise CadError(CHECKS_NOT_PASSED, f"drawing BOM {field} for {number} differs from the assembly model",
                               hint=f"Drawing shows {value!r}. Model records {expected_value!r}.")
    for number, (node, _) in expected.items():
        node.item = by_part[number].item
    return rows


def check_reference(owner: Path, child: Path, references: dict[Path, set[Path]]) -> None:
    if child not in references.get(owner, set()):
        raise CadError(CHECKS_NOT_PASSED, f"{owner.name} BOM loaded an unexpected component: {child}")


def build_bom(root: NativeBomOccurrence, coder: Coder) -> tuple[Node, set[Path], list[dict]]:
    used, findings, numbered, coded, structures = set(), [], {}, {}, {}

    def visit(item: NativeBomOccurrence, parents: frozenset) -> Node:
        key = item.identity
        if key in parents or len(parents) > 20:
            raise CadError(CHECKS_NOT_PASSED, f"invalid native BOM nesting at {item.instance}")
        props = {property_key(name): value.strip() for name, value in item.properties.items()}
        part_no = props.get("partno")
        logical = item.file.with_suffix("") if item.file.suffix[1:].isdigit() else item.file
        title = props.get("description") or logical.stem
        suffix = f" [{item.configuration}]" if item.configuration else ""
        label = item.label
        if key not in structures and not part_no:
            findings.append({"rule": "B006", "severity": "warning", "target": label,
                             "message": "原生模型未填写图号，BOM 使用文件名作为临时图号"})
        part_no = part_no or logical.stem + suffix
        classified = props.get("cadmcpbomkind", "").casefold()
        allowed = {"part", "standard", "purchased"} if item.kind == "part" else {"assembly"}
        kind = classified if classified in allowed else f"native_{item.kind}"
        if key not in structures and kind.startswith("native_"):
            findings.append({"rule": "B007", "severity": "warning", "target": part_no,
                             "message": "物料待分类，原生模型未填写适用的 CADMCP_BOM_KIND"})
        node = Node(label, kind, part_no, title, props.get("specification", ""), props.get("material", ""),
                    item.unit_mass_kg, surface_treatment=props.get("surfacetreatment", ""), vendor=props.get("vendor", ""))
        code, _ = coder(node)
        for index, field, value in ((numbered, "part number", part_no), (coded, "ERP code", code or part_no)):
            previous = index.setdefault(value.casefold(), key)
            if previous != key:
                raise CadError(CHECKS_NOT_PASSED, f"native BOM {field} {value!r} identifies different files or configurations",
                               hint=f"{previous[0]} [{previous[1]}]; {label}")

        counts = Counter(child.identity for child in item.children)
        if (item.kind != "assembly" and counts) or len({child.instance.casefold() for child in item.children}) != len(item.children):
            raise CadError(CHECKS_NOT_PASSED, f"invalid native BOM occurrences under {label}")
        structure = (counts, part_no, title)
        if structures.setdefault(key, structure) != structure:
            raise CadError(CHECKS_NOT_PASSED, f"{label} has different native BOM contents at different occurrences")
        used.add(item.file)
        children: dict[tuple[Path, str | None], Node] = {}
        for child in sorted(item.children, key=lambda row: row.instance.casefold()):
            sub = visit(child, parents | {key})
            children.setdefault(child.identity, sub)
        node.children.extend((child, counts[identity]) for identity, child in children.items())
        return node

    return visit(root, frozenset()), used, findings


def read_native_bom(adapter, assembly, references, drawing, coder):
    root = adapter.read_assembly_bom(assembly, references)
    if root.file != assembly or root.kind != "assembly":
        raise CadError(CHECKS_NOT_PASSED, f"native BOM readback does not match {assembly.name}")
    bom, files, findings = build_bom(root, coder)
    rows = None
    if drawing is not None:
        rows = reconcile_drawing_bom(root, bom, adapter.read_drawing_bom(drawing, assembly, root.configuration))
    return root, bom, files, findings, rows
