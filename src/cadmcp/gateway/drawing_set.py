"""Read hash-pinned SW review records within the configured source policy."""
import json
from pathlib import Path

from ..changeset import _sha256
from ..drawing_reuse import DrawingReuse, discover_parts, reuse_plan
from ..drawing_set import assembly_rows, check_design_signature, match_sheets, reviewed_sheet
from ..drawing_tree import DrawingTree, match_tree, read_level
from ..errors import CadError, DOC_NOT_FOUND, SPEC_INVALID
from .station_input import _bytes, _check
from .thread_review import _source_path


def check_drawing_set(policy, request, *, interference=None, for_views=False):
    files = {}
    originals = {}
    reuse = request if isinstance(request, DrawingReuse) else None
    if reuse is not None:
        request = reuse.scope
    replay = isinstance(request, DrawingTree) and request.reprint is not None

    def load(record):
        path = _source_path(policy, record.file, (".json",))
        return path, json.loads(_bytes(path, 32 << 20, record.sha256))

    def verify(file, digest, suffixes):
        path = _source_path(policy, file, suffixes)
        if path not in files:
            files[path] = _sha256(path)
        _check(files[path] == digest, f"sheet or referenced model changed: {path.name}")
        return path

    def inspect(record, kind, evidence, folder):
        sheet, info = reviewed_sheet(evidence, record.drawing, kind)
        for file, digest in sheet["native"]["native_sha256"].items():
            verify(file, digest, (".slddrw", ".sldasm", ".sldprt"))
        name = sheet["pdf"]["file"]
        _check(Path(name).name == name and not any(c in name for c in "/\\:"), "expected a sibling review PDF")
        pdf = verify(str(folder / name), info["pdf_sha256"], (".pdf",))
        if replay:
            key = Path(sheet["file"]).name
            _check(key not in originals, "duplicate original drawing")
            originals[key] = (pdf, sheet, info)
        check_design_signature(pdf, sheet, info)
        if "design_signature" in info:
            _check(_sha256(pdf) == info["pdf_sha256"], "signature PDF changed during review")
        if for_views:
            info["reviewed_pdf"] = str(folder / name)
        info["review_sha256"] = record.sha256
        if for_views:
            info["native_drawing"] = Path(sheet["file"]).name
            info["sheet_names"] = sorted({cell["sheet"] for cell in sheet["native"]["title_metadata_cells"]})
            info["layout_views"] = [v["name"] for v in sheet["native"].get("layout", {}).get("views", [])]
            info["printed_count"] = len(sheet["pdf"].get("printed_views", []))
        return sheet, info

    try:
        levels = []
        tree = isinstance(request, DrawingTree)
        for record in ([request.root, *request.modules] if tree else [request]):
            path, evidence = load(record.assembly)
            sheet, assembly = inspect(record.assembly, "assembly", evidence, path.parent)
            _, structure = load(record.structure)
            if tree:
                levels.append(read_level(record, evidence, sheet, assembly, structure))
            else:
                rows = assembly_rows(evidence, sheet, assembly, structure)
        if reuse is not None:
            def match(candidates):
                return (match_tree(request, levels, candidates) if tree
                        else match_sheets(request, assembly, rows, candidates))

            parts, stats = discover_parts(reuse, match([])["coverage"], load, inspect)
            return reuse_plan(reuse, match(parts), stats)
        parts = []
        groups = {}
        for ref in request.parts:
            groups.setdefault((ref.file, ref.sha256), []).append(ref)
        for group in groups.values():
            path, evidence = load(group[0])
            for ref in group:
                _, part = inspect(ref, "part", evidence, path.parent)
                parts.append(part)
        if tree:
            if replay:
                from .drawing_tree import compare_reprint
                return compare_reprint(request, levels, parts, originals, load, verify)
            return match_tree(request, levels, parts)
        report = match_sheets(request, assembly, rows, parts)
        if interference is not None:
            return report, structure, parts, load(interference)[1]
        if for_views:
            return report, structure
        return report
    except OSError as exc:
        raise CadError(DOC_NOT_FOUND, "cannot read drawing set") from exc
    except (KeyError, IndexError, AttributeError, ValueError, TypeError, OverflowError) as exc:
        raise CadError(SPEC_INVALID, f"inconsistent drawing set evidence: {exc}") from exc


def check_revision(policy, request):
    from ..revision_readback import compare_revision

    def read(capture):
        return check_drawing_set(policy, capture.drawings, interference=capture.interference)

    try:
        return compare_revision(request, read(request.before), read(request.after))
    except (KeyError, IndexError, AttributeError, ValueError, TypeError, OverflowError) as exc:
        raise CadError(SPEC_INVALID, f"inconsistent assembly revision: {exc}") from exc
