"""Cross-check native assembly sheets at each level of a rigid assembly tree."""
from collections import Counter, defaultdict
from pathlib import Path

from pydantic import Field

from .drawing_delivery import Label
from .drawing_set import ReviewFile, ReviewedSheet, SheetRequirement, assembly_rows, match_sheets
from .ir.assembly_resolve import invert_rigid, matmul, same_frame
from .ir.common import Strict
from .stepped_joint import _rigid_matrix


class AssemblySheet(Strict):
    assembly: ReviewedSheet
    structure: ReviewFile
    revision: Label


class TreeReprint(Strict):
    review: ReviewFile
    structures: dict[Label, ReviewFile] = Field(min_length=2, max_length=257)


class DrawingTree(Strict):
    reprint: TreeReprint | None = None
    basis: Label
    root: AssemblySheet
    modules: list[AssemblySheet] = Field(min_length=1, max_length=256)
    parts: list[ReviewedSheet] = Field(max_length=2048)
    requirements: dict[Label, SheetRequirement] = Field(min_length=1, max_length=2048)


def _path(row):
    path = row["path"]
    if not isinstance(path, list) or any(
            not isinstance(k, str) or not k.strip() or "/" in k or "\\" in k for k in path):
        raise ValueError("ambiguous native path")
    return tuple(path)


def _index(structure):
    hashes = structure["native_sha256"]
    definitions, poses, identities = {}, {}, {}
    used = set()
    parents = set()
    for row in structure["native"]:
        key = _path(row)
        file, cfg = row["definition"].rsplit("|", 1)
        if (key in definitions or not cfg.strip() or file not in hashes
                or Path(file).suffix.lower() not in (".sldprt", ".sldasm")):
            raise ValueError("invalid or duplicate assembly occurrence")
        used.add(file)
        definitions[key] = row["definition"]
        identities[key] = (Path(file).name, hashes[file], cfg)
        if key:
            parents.add(key[:-1])
    if used != hashes.keys() or not parents <= definitions.keys() or () not in parents:
        raise ValueError("incomplete native references or hierarchy")
    for key, identity in identities.items():
        if (key in parents) != identity[0].lower().endswith(".sldasm"):
            raise ValueError("expected fully expanded assembly and leaf part paths")
    for row in structure["locations"]:
        key = _path(row)
        if not key or key in poses or definitions[key] != row["definition"]:
            raise ValueError("duplicate or inconsistent pose")
        poses[key] = _rigid_matrix(row["matrix_mm"])
    if poses.keys() != definitions.keys() - {()}:
        raise ValueError("incomplete placement evidence")
    return identities, poses


def read_level(record, evidence, sheet, info, structure):
    nodes, poses = _index(structure)
    rows = assembly_rows(evidence, sheet, info, structure, tree=nodes)
    if info["title"].get("Revision") != record.revision:
        raise ValueError("assembly revision differs from requested revision")
    direct = {(Path(r["model"]).name, r["model_sha256"], r["configuration"]): r for r in rows}
    if len(direct) != len(rows):
        raise ValueError("ambiguous direct file identities")
    return nodes, poses, info, direct


def compare_positions(original, structure):
    """Only assembly hashes may change when relocating native references."""
    old, before, info, direct = original
    nodes, poses = _index(structure)
    if (structure["ok"] is not True or structure["suppressed"] or nodes.keys() != old.keys()
            or structure["configuration"] != nodes[()][2]):
        raise ValueError("reprint structure or configuration changed")
    for path, (name, digest, config) in nodes.items():
        saved = old[path]
        if (saved[0] != name or saved[2] != config or (name.lower().endswith(".sldprt") and saved[1] != digest)
                or (path and not same_frame(before[path], poses[path], tol=1e-5))):
            raise ValueError(f"reprint model, configuration or placement changed: {path}")
    return nodes, poses


def _compare_subtrees(levels, nodes, poses):
    # Compare against each independently read subassembly in its own frame.
    # Every descendant must exist in both trees, including unballooned copies.
    nested = defaultdict(dict)
    for path, identity in nodes.items():
        if len(path) > 1:
            nested[path[:1]][path[1:]] = identity
    for prefix, children in nested.items():
        identity = nodes[prefix]
        if identity not in levels:
            raise ValueError(f"missing assembly sheet or wrong file/configuration: {identity[0]}")
        local, positions, _, _ = levels[identity]
        if len(children)+1 != len(local):
            raise ValueError(f"subassembly occurrence count differs at {prefix}")
        inverse = invert_rigid(poses[prefix])
        for key, child in children.items():
            if (local.get(key) != child or not same_frame(
                    matmul(inverse, poses[prefix+key]), positions[key], tol=1e-5)):
                raise ValueError(f"subassembly member or relative placement differs at {prefix+key}")


def match_tree(request, sheets, candidates):
    levels = {nodes[()]: (nodes, poses, info, direct) for nodes, poses, info, direct in sheets}
    root = sheets[0][0]
    expected = {v for v in root.values() if v[0].lower().endswith(".sldasm")}
    if len(levels) != len(sheets) or expected != levels.keys():
        raise ValueError("expected one sheet per installed assembly file and configuration")
    counts = Counter(root.values())
    identities, codes = {}, {}
    for identity, (nodes, poses, info, rows) in levels.items():
        _compare_subtrees(levels, nodes, poses)
        for key, row in rows.items():
            number = row["part_no"]
            fields = (number, row["title"], row["material"])
            if (identities.setdefault(key, fields) != fields
                    or codes.setdefault(number.casefold(), key) != key):
                raise ValueError("inconsistent part number, title, material or model across sheets")
            if key in levels:
                child = levels[key][2]
                title = child["title"]
                if (title["PartNo"] != number or title["Description"] != row["title"]
                        or title.get("Material", "") != row["material"]
                        or child.get("single_assembly_quantity", row["qty"]) != row["qty"]):
                    raise ValueError("assembly title or quantity differs from parent BOM")
    root_code = sheets[0][2]["title"]["PartNo"].casefold()
    if root_code in codes:
        raise ValueError("root drawing number reused below root")
    assemblies, coverage = [], []
    for key, (_, _, info, rows) in levels.items():
        links = []
        for child, row in rows.items():
            if child in levels:
                links.append(dict(**row, drawing=levels[child][2]["drawing"]))
                continue
            match, = match_sheets(request, info, [row], candidates)["coverage"]
            coverage.append(dict(**match, owner=info["drawing"], owner_quantity=counts[key],
                                 installed=int(row["qty"])*counts[key]))
        assemblies.append(dict(**info, configuration=key[2], installed=counts[key], modules=links))
    totals = [dict(part_no=fields[0], title=fields[1], model=key[0], model_sha256=key[1],
                   configuration=key[2], installed=counts[key])
              for key, fields in identities.items() if key not in levels]
    if Counter({r["part_no"]: r["installed"] for r in totals}) != _rollup(coverage):
        raise ValueError("installed quantities disagree with expanded BOM")
    absent = sorted(request.requirements.keys() - {r["part_no"] for r in totals})
    return dict(status="hold", basis=request.basis, production_release=False, purchase_authorized=False,
                configuration_on_part_sheet_verified=False, assemblies=assemblies, coverage=coverage,
                counts=dict(Counter(r["status"] for r in coverage)), absent=absent,
                totals=totals, leaf_count=sum(r["installed"] for r in totals))


def _rollup(coverage):
    result = Counter()
    for row in coverage:
        result[row["part_no"]] += row["installed"]
    return result


def tree_view_plan(report, work):
    if report["absent"] or any(r["status"] not in ("linked", "scope_review") for r in report["coverage"]):
        raise ValueError("resolve drawing tree scope before checking views")
    plan = {}

    def add(sheet, config):
        name = sheet["native_drawing"]
        page, = sheet["sheet_names"]
        views = sheet["layout_views"]
        model = Path(sheet["model"])
        if (model.parent != work or not page or not views or len(set(views)) != len(views)
                or not all(isinstance(view, str) and view for view in views)
                or sheet["printed_count"] != len(views) or name != Path(name).name):
            raise ValueError("unexpected drawing location or incomplete view list")
        item = dict(drawing=name, model=model.name, configuration=config, sheet=page,
                    views=views, model_sha256=sheet["model_sha256"], drawing_sha256=sheet["drawing_sha256"])
        if plan.setdefault(name, item) != item:
            raise ValueError("shared drawing has conflicting configuration or identity")

    for assembly in report["assemblies"]:
        add(assembly, assembly["configuration"])
    for row in report["coverage"]:
        if row["status"] == "linked":
            part, = row["matches"]
            if part["model"] != row["model"]:
                raise ValueError("part sheet does not reference installed file")
            add(part, row["configuration"])
    if plan.keys() != report["reprint"].keys():
        raise ValueError("unused drawing in consolidated reprint")
    return list(plan.values())


def check_loaded_tree(structure, loaded):
    if (loaded["suppressed"] or loaded["configuration"] != structure["configuration"]
            or {_path(r): r["definition"] for r in loaded["native"]}
            != {_path(r): r["definition"] for r in structure["native"]}):
        raise ValueError("drawing loaded a different assembly tree")
    nodes, positions = _index(structure)
    actual, poses = _index(dict(loaded, native_sha256=structure["native_sha256"]))
    if nodes != actual or any(not same_frame(frame, poses[path], tol=1e-5) for path, frame in positions.items()):
        raise ValueError("drawing loaded different placements")
