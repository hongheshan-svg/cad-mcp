"""Link reviewed part sheets to the exact native files in a flat assembly BOM."""
from collections import Counter
from pathlib import Path
from typing import Literal

from pydantic import Field

from .bom_scope import verified_sheet_rows
from .bom_sheet_review import _title_matches
from .drawing_delivery import Digest, Label
from .ir.common import Strict


class ReviewFile(Strict):
    file: Label
    sha256: Digest


class ReviewedSheet(ReviewFile):
    drawing: Label


class SheetRequirement(Strict):
    role: Literal["make", "buy", "reference", "trial"]
    basis: Label
    revision: Label | None = None


class DrawingSet(Strict):
    basis: Label
    assembly: ReviewedSheet
    structure: ReviewFile
    parts: list[ReviewedSheet] = Field(max_length=256)
    requirements: dict[Label, SheetRequirement] = Field(min_length=1, max_length=256)


def reviewed_sheet(evidence, name, kind):
    sheet, = [d for d in evidence["drawings"] if d["name"] == name]
    native, pdf = sheet["native"], sheet["pdf"]
    drawing = sheet["file"]
    digests = native["native_sha256"]
    imported = sheet.get("basis") == "native_file"
    if imported:
        if (name != Path(drawing).name or pdf.get("native_sheet_layout_verified") is not True
                or len(native.get("sheet_sizes_mm", ())) != 1):
            raise ValueError("expected an imported sheet with a verified native layout")
        # Review identifies imports by filename, while the BOM check expects
        # a drawing stem. Keep the original lookup name in the result.
        sheet = dict(sheet, name=Path(drawing).stem)
    if (native["file"] != drawing or native["name"] != sheet["name"] or pdf["drawing_file"] != drawing
            or Path(drawing).stem != sheet["name"] or Path(drawing).suffix.lower() != ".slddrw"
            or native["status"] != "verified" or native["ok"] is not True or native["dangling"] != 0
            or native["dangling_annotations"] or pdf["status"] != "verified" or pdf["page_count"] != 1
            or digests != pdf["native_sha256"] or native["external_native_sha256"] or pdf["external_native_sha256"]):
        raise ValueError("expected a verified self-contained single sheet")
    references = pdf["loaded_native_references"][drawing]
    if not isinstance(references, list):
        raise ValueError("expected a list of native references")
    model, = references
    suffix = ".sldasm" if kind == "assembly" else ".sldprt"
    if (Path(model).suffix.lower() != suffix or not {drawing, model} <= digests.keys()
            or (kind == "part" and len(digests) != 2)):
        raise ValueError("unexpected sheet reference graph")
    fields = {}
    single_quantity = None
    checks = pdf["title_metadata_print_checks"]
    cells = native["title_metadata_cells"]
    if len(cells) != len(checks):
        raise ValueError("title cell count differs")
    seen = set()
    for check in checks:
        key = check["property"]
        value = check["native_value"]
        identity = (check["sheet"], check["name"])
        printed = check["printed"]
        formatted = ((key == "Revision" and printed == f"版本 {value}")
                     or (key == "Quantity" and isinstance(value, str) and isinstance(printed, str)
                         and printed.split() == ["单台用量", value, "pcs"]))
        if key == "Quantity" and formatted:
            if single_quantity is not None or not _title_matches(sheet, key, value):
                raise ValueError("unverified or duplicate single-assembly quantity")
            single_quantity = value
        if (identity in seen or check["status"] != "verified" or printed != check["text"]
                or not isinstance(value, str) or not value.strip() or fields.setdefault(key, value) != value
                or (printed != value and not formatted)
                or not any(all(check[k] == c[k] for k in ("name", "sheet", "page", "property", "link",
                                                           "native_value", "text", "bounds_mm")) for c in cells)):
            raise ValueError("inconsistent native and printed title cells")
        seen.add(identity)
    if not {"PartNo", "Description"} <= fields.keys():
        raise ValueError("title lacks part number or description")
    pending = []
    if imported:
        pending.append("original_drawing_plan_not_verified")
    for key in ("Revision", "DesignedBy", "DrawnBy"):
        if not fields.get(key):
            pending.append("missing_"+key)
        elif key != "Revision" and fields[key] != "AI":
            pending.append("review_"+key)
    for key in ("dimension_stroke_warnings", "binding_margin_warnings"):
        if pdf.get(key):
            pending.append(key)
    return sheet, dict(drawing=name, model=model, model_sha256=digests[model], drawing_sha256=digests[drawing],
                       pdf_sha256=pdf["sha256"], title=fields, pending=pending,
                       **({"single_assembly_quantity": single_quantity} if single_quantity else {}))


def check_design_signature(path, sheet, info):
    """Resolve the legacy GB DrawnBy link only when the actual design box is witnessed."""
    from .pdf_delivery import printed_design_label

    if "missing_DesignedBy" not in info["pending"] or info["title"].get("DrawnBy") != "AI":
        return
    cells = [c for c in sheet["native"]["title_metadata_cells"] if c["property"] == "DrawnBy"]
    if len(cells) != 1 or cells[0]["link"] != '$PRP:"DrawnBy"':
        return
    cell = cells[0]
    notes = [note for note in sheet["native"].get("note_details", [])
             if note.get("sheet") == cell["page"] and note.get("id") == cell["name"]]
    if (len(notes) != 1 or notes[0].get("sheet_name") != cell["sheet"]
            or notes[0].get("symbolic_text") != cell["link"] or notes[0].get("text") != "AI"):
        return
    label = printed_design_label(path, cell)
    if label:
        info["design_signature"] = dict(**label, property=cell["property"], name=cell["name"],
                                        value="AI", separate_drafting_verified=False)
        info["pending"].remove("missing_DesignedBy")


def assembly_rows(evidence, sheet, info, structure, *, tree=None):
    model = info["model"]
    assembly, = [a for a in evidence["assemblies"] if a["file"] == model]
    bom, = [b for b in assembly["boms"] if b["drawing"] == sheet["file"]]
    link = bom["drawing_bom_verification"]
    hashes = dict(sheet["native"]["native_sha256"])
    if (hashes.pop(sheet["file"]) != link["sha256"] or link["file"] != sheet["file"]
            or bom["status"] != "verified" or bom["source"] != "cad" or bom["native_sha256"] != hashes
            or structure["ok"] is not True or structure["native_sha256"] != hashes or structure["suppressed"]
            or structure["configuration"] != bom["configuration"]):
        raise ValueError("assembly structure and drawing BOM disagree")
    observed, configs = {}, {}
    root, = [r for r in structure["native"] if r["path"] == []]
    if root["definition"] != model+"|"+bom["configuration"]:
        raise ValueError("assembly root differs")
    for item in structure["native"]:
        if item is root:
            continue
        if not isinstance(item["path"], list):
            raise ValueError("expected a native occurrence path")
        if tree is not None and len(item["path"]) > 1:
            continue
        instance, = item["path"]
        file, config = item["definition"].rsplit("|", 1)
        if (not instance or instance in observed or not config.strip()
                or (tree is None and Path(file).suffix.lower() != ".sldprt")
                or configs.setdefault(file, config) != config):
            raise ValueError("expected unique direct occurrences and a single configuration per model")
        observed[instance] = file
    counts = Counter(observed.values())
    if tree is None and (set(counts) | {model}) != set(hashes):
        raise ValueError("uncovered model references")
    if tree is not None:
        # A top-level BOM leader can land on a face deep inside its subassembly.
        # Resolve the entire native path before attributing it to the direct owner.
        observed = {"/".join(path): observed[path[0]] for path in tree if path}
    rows = verified_sheet_rows(sheet, sheet["name"], info["pdf_sha256"], observed)
    frame, = sheet["pdf"]["balloon_frame_print_checks"]
    printed = Counter()
    for mark in frame["balloons"]:
        number = mark["printed_item"]
        if mark["status"] != "clear" or number["status"] != "verified" or number["text"] != mark["item"]:
            raise ValueError("unverified printed balloon")
        printed[mark["view"], mark["item"]] += 1
    if printed != Counter((b["view"], b["item"]) for b in sheet["native"]["native_bom"]["balloons"]):
        raise ValueError("printed and native balloons differ")
    verified = {str(r["item"]): r for r in link["rows"]}
    # The workbook counts distinct installed models across levels, whereas the
    # printed BOM here is top-level only.
    lines = len(rows) if tree is None else len({value for path, value in tree.items() if path})
    if (len(verified) != len(link["rows"]) or len(verified) != len(rows) or lines != bom["lines"]
            or len(rows) != len(counts) or {f for f, _ in rows} != set(counts)
            or len({r["part_no"].casefold() for _, r in rows}) != len(rows)):
        raise ValueError("ambiguous or incomplete assembly rows")
    result = []
    for file, row in rows:
        actual = verified[row["item"]]
        if (actual["file"] != file or actual["qty"] != counts[file]
                or any(str(actual[k]) != row[k] for k in ("part_no", "title", "qty", "material"))):
            raise ValueError("assembly occurrence, quantity or title mismatch")
        result.append(dict(**row, model=file, model_sha256=hashes[file], configuration=configs[file]))
    return result


def match_sheets(request, assembly, rows, candidates):
    coverage = []
    for row in rows:
        number = row["part_no"]
        need = request.requirements.get(number)
        found, rejected, quantity_only = [], [], []
        for candidate in candidates:
            title = candidate["title"]
            if title["PartNo"] != number and candidate["model_sha256"] != row["model_sha256"]:
                continue
            reasons = [key for key, field in (("PartNo", "part_no"), ("Description", "title"), ("Material", "material"))
                       if title.get(key) != row[field]]
            if candidate["model_sha256"] != row["model_sha256"]:
                reasons.append("different_model")
            if "single_assembly_quantity" in candidate and candidate["single_assembly_quantity"] != row["qty"]:
                reasons.append("single_assembly_quantity")
            if need and need.revision and title.get("Revision") != need.revision:
                reasons.append("revision")
            if reasons == ["single_assembly_quantity"]:
                quantity_only.append(candidate)
            if reasons:
                rejected.append(dict(drawing=candidate["drawing"], pdf_sha256=candidate["pdf_sha256"], reasons=reasons))
            else:
                found.append(candidate)
        if not need:
            state = "unclassified"
        elif need.role != "make":
            state = "scope_review"
        elif len(found) == 1:
            state = "linked"
        elif found:
            state = "ambiguous"
        else:
            state = "mismatch" if rejected else "missing"
        coverage.append(dict(**row, status=state, role=need.role if need else None, basis=need.basis if need else None,
                             matches=found, rejected=rejected))
        if state == "mismatch" and len(rejected) == len(quantity_only) == 1:
            # The old scope may still be correct. Propose a separate issue
            # against this assembly, never edit the historical part or print.
            old = quantity_only[0]
            coverage[-1]["quantity_revision"] = dict(
                assembly_sha256=assembly["model_sha256"], part_sha256=row["model_sha256"],
                drawing=old["drawing"], drawing_sha256=old["drawing_sha256"], pending=old["pending"],
                previous=old["single_assembly_quantity"], title_block=dict(
                    Quantity=row["qty"], QuantityLayout="GBAboveDescription", designer="AI"),
                requires_new_review=True, applied=False)
    return dict(status="hold", production_release=False, purchase_authorized=False, basis=request.basis,
                configuration_on_part_sheet_verified=False, assembly=assembly, coverage=coverage,
                counts=dict(Counter(item["status"] for item in coverage)),
                absent=sorted(set(request.requirements)-{r["part_no"] for r in rows}))
