"""Reconcile a printed SW file-name BOM, native table snapshot and STEP usage paths."""
from collections import Counter, defaultdict
import hashlib
from pathlib import Path, PureWindowsPath
import re

from ..drawing_scope import spec_digest
from .bom_tree import _label, trace_components
from .part_dependencies import read_related
from .records import drawing_path_key
from .step_structure import MAX_STEP_BYTES, step_occurrences


def _native(ledger, drawing):
    key = drawing_path_key(drawing)
    records, _ = read_related(ledger, set(), {key})
    row = records.get(key, {})
    if (row.get("source") != "solidworks" or row.get("kind") != "drawing"
            or row.get("status") != "ok" or row.get("errors") or row.get("read_level") == "saved_index"):
        raise ValueError("expected a successful SolidWorks drawing readback")
    refs = [p for p in row.get("references", []) if isinstance(p, str) and p.lower().endswith(".sldasm")]
    tables = (row.get("drawing", {}).get("native_bom") or {}).get("tables", [])
    if (len(refs) != 1 or not (Path(refs[0]).is_absolute() or PureWindowsPath(refs[0]).is_absolute())
            or len(tables) != 1):
        raise ValueError("expected one assembly reference and one native BOM")
    cells = tables[0].get("cells", [])
    if not 2 <= len(cells) <= 257 or cells[-1] != ["序号", "SW-文件名称(File Name)", "材料", "数量", "备注"]:
        raise ValueError("expected a five-column SW file-name BOM")
    items = {}
    for line in cells[:-1]:
        if not isinstance(line, list) or len(line) != 5 or not all(isinstance(s, str) for s in line):
            raise ValueError("invalid native BOM cells")
        item, name, material, qty, note = map(str.strip, line)
        if not re.fullmatch("[1-9][0-9]{0,5}", item) or int(item) in items or not name:
            raise ValueError("invalid or duplicate native item")
        items[int(item)] = dict(item=int(item), name=name, material=material, quantity_text=qty,
                                quantity=int(qty) if re.fullmatch("[1-9][0-9]{0,6}", qty) else None,
                                note=note)
    return refs[0], items, spec_digest(cells)


def _printed(native, row):
    if row is None:
        return ["not_in_extracted_pdf"]
    issues = []
    if row["uncertain_columns"]:
        issues.append("review_pdf_cells")
    if 1 not in row["uncertain_columns"] and _label([native["name"]]) not in {
            _label(row["filename_runs"]), _label(row["filename_runs"], True)}:
        issues.append("pdf_name_difference")
    for col, field in ((2, "material"), (4, "note")):
        if col not in row["uncertain_columns"] and _label(row[field+"_runs"]) != _label([native[field]]):
            issues.append("pdf_"+field+"_difference")
    if row["quantity"] is None or native["quantity"] is None:
        issues.append("unresolved_quantity")
    elif row["quantity"] != native["quantity"]:
        issues.append("pdf_quantity_difference")
    return issues


def reconcile(report, ledger: Path, drawing: str, step: Path, digest: str, configuration: str | None):
    if (not drawing.lower().endswith(".slddrw")
            or not (Path(drawing).is_absolute() or PureWindowsPath(drawing).is_absolute())):
        raise ValueError("expected absolute recorded drawing path")
    if configuration is not None and (not configuration.strip() or len(configuration) > 255):
        raise ValueError("invalid STEP configuration suffix")
    assembly, native, table_hash = _native(ledger, drawing)
    with step.open("rb") as stream:
        data = stream.read(MAX_STEP_BYTES+1)
    if len(data) > MAX_STEP_BYTES or hashlib.sha256(data).hexdigest() != digest.lower():
        raise ValueError("STEP exceeds 128 MiB or SHA-256 differs")
    tree = step_occurrences(data)
    root = tree[0]["name"]
    if _label([root]) != _label([PureWindowsPath(assembly).stem]):
        raise ValueError("STEP root differs from recorded assembly")
    names = {tuple(r["path"]): r["name"] for r in tree}
    products = defaultdict(list)
    for r in tree[1:]:
        products[_label([r["name"]])].append(r)
    printed = {row["item"]: row for row in report["rows"]}
    if len(printed) != len(report["rows"]):
        raise ValueError("duplicate PDF item numbers")
    labels = Counter(_label([v["name"]]) for v in native.values())
    aliases = labels.copy()
    if configuration:
        aliases.update(_label([v["name"] + "_" + configuration]) for v in native.values())
    result = []
    parents = set()
    for item, model in sorted(native.items()):
        key = _label([model["name"]])
        flags = _printed(model, printed.get(item))
        if labels[key] > 1:
            flags.append("repeated_native_name")
        hits = products.get(key, [])
        if configuration:
            hits = hits + products.get(_label([model["name"] + "_" + configuration]), [])
        ids = {h["definition"] for h in hits}
        owners = Counter(names[tuple(h["path"][:-1])] for h in hits)
        parents.update(k for k in owners if k != root)
        ambiguous = any(aliases[_label([h["name"]])] > 1 for h in hits)
        count = len(hits) if len(ids) == 1 and not ambiguous else None
        if ambiguous:
            flags.append("shared_step_name")
        if not hits:
            flags.append("no_step_match")
        elif len(ids) > 1:
            flags.append("ambiguous_step_definitions")
        elif count is not None and model["quantity"] is not None and count != model["quantity"]:
            flags.append("step_quantity_difference")
        result.append(dict(**model, issues=flags, step_candidates=count, step_definitions=len(ids),
                           step_names=sorted({h["name"] for h in hits})[:8],
                           step_paths=[h["path"] for h in hits[:4]], parent_breakdown=owners.most_common(8)))
    # Trace native labels as well as STEP parent products, including items omitted from the print.
    if len(parents) > 256:
        raise ValueError("too many STEP parent products")
    probes = [dict(filename_runs=[m["name"]], quantity=m["quantity"], issues=[]) for m in result]
    parent_names = sorted(parents)
    probes.extend(dict(filename_runs=[n], quantity=None, issues=[]) for n in parent_names)
    review = dict(rows=probes, issues=[])
    trace_components(review, ledger, assembly)
    for model, probe in zip(result, probes[:len(result)], strict=True):
        model["assembly_review"] = probe["tree_review"]
        status = probe["tree_review"]["status"]
        if status in {"no_match", "ambiguous_source"}:
            model["issues"].append("assembly_" + status)
        elif status == "candidate_difference":
            model["issues"].append("assembly_quantity_difference")
    parent_rows = []
    for name, probe in zip(parent_names, probes[len(result):], strict=True):
        hits = products[_label([name])]
        defs = {h["definition"] for h in hits}
        review_row = probe["tree_review"]
        delta = None
        if len(defs) == 1 and review_row["groups"] == 1:
            delta = review_row["candidates"][0]["instances"] - len(hits)
        parent_rows.append(dict(name=name, step_instances=len(hits), definitions=len(defs),
                                assembly_minus_step=delta, assembly_review=review_row))
    return dict(drawing=drawing, assembly=assembly, table_sha256=table_hash, step_sha256=digest.lower(),
                step_root=root, configuration_suffix=configuration, rows=result, parents=parent_rows,
                extra_pdf_items=sorted(printed.keys()-native.keys()), tree_review=review["tree_review"],
                revision_verified=False, quantity_verified=False, production_release=False)
