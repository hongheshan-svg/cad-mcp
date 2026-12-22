"""Select distinct reviewed part sheets before submitting a strict drawing set."""
from collections import Counter, defaultdict
from pathlib import Path

from pydantic import Field, model_validator

from .drawing_set import DrawingSet, ReviewedSheet, ReviewFile
from .drawing_tree import DrawingTree
from .ir.common import Strict


class DrawingReuse(Strict):
    scope: DrawingSet | DrawingTree
    reviews: list[ReviewFile] = Field(default_factory=list, max_length=256)

    @model_validator(mode="after")
    def before_reprint(self):
        if isinstance(self.scope, DrawingTree) and self.scope.reprint is not None:
            raise ValueError("select original drawings before checking reprints")
        if not self.reviews and not self.scope.parts:
            raise ValueError("provide source reviews or candidate sheets")
        return self


def discover_parts(request, coverage, load, inspect):
    """Read each review once. Unrelated sheets need no native file or PDF reads."""
    targets = [r for r in coverage if r["role"] == "make"]
    numbers = {r["part_no"] for r in targets}
    models = {r["model_sha256"] for r in targets}
    sources = defaultdict(list)
    for ref in request.scope.parts:
        sources[ref.file, ref.sha256].append(ref.drawing)
    scans = {(r.file, r.sha256) for r in request.reviews}
    for r in request.reviews:
        sources.setdefault((r.file, r.sha256), [])
    unique = {}
    skipped = 0
    for (file, digest), names in sources.items():
        path, evidence = load(ReviewFile(file=file, sha256=digest))
        indexed = {}
        for sheet in evidence["drawings"]:
            if sheet["name"] in indexed:
                raise ValueError("duplicate drawing name in review")
            indexed[sheet["name"]] = sheet
            if (file, digest) in scans:
                native = sheet["native"]
                hashes = native.get("native_sha256", {})
                cells = native.get("title_metadata_cells", [])
                if (any(Path(p).suffix.lower() == ".sldasm" for p in hashes)
                        or not (models.intersection(hashes.values()) or any(
                            c["property"] == "PartNo" and c["native_value"] in numbers for c in cells))):
                    skipped += 1
                    continue
                names.append(sheet["name"])
        for name in dict.fromkeys(names):
            ref = ReviewedSheet(file=file, sha256=digest, drawing=name)
            _, info = inspect(ref, "part", {"drawings": [indexed[name]]}, path.parent)
            key = (info["model_sha256"], info["drawing_sha256"], info["pdf_sha256"])
            if key not in unique:
                unique[key] = dict(info, sources=[])
            prior = unique[key]
            # A single byte identity cannot justify conflicting engineering claims.
            ignored = {"model", "review_sha256", "sources", "drawing"}
            if any(prior[k] != info[k] for k in (prior.keys() | info.keys()) - ignored):
                raise ValueError("conflicting metadata for identical part, drawing and PDF")
            prior["sources"].append(dict(ref.model_dump(), model=info["model"]))
    return list(unique.values()), dict(review_files=len(sources), skipped_sheets=skipped,
                                       repeated_reviews=len(request.reviews)-len(scans),
                                       distinct_sheets=len(unique),
                                       additional_sources=sum(len(r["sources"])-1 for r in unique.values()))


def reuse_plan(request, report, stats):
    selected = {}
    blockers = []
    complete = not report["absent"]
    for row in report["coverage"]:
        if row["status"] == "linked":
            sheet, = row["matches"]
            source = next((s for s in sheet["sources"] if Path(s["model"]).name == Path(row["model"]).name), None)
            if source is None:
                blockers.append(dict(part_no=row["part_no"], reason="model_filename_differs"))
                continue
            ref = ReviewedSheet(file=source["file"], sha256=source["sha256"], drawing=source["drawing"])
            selected[ref.file, ref.sha256, ref.drawing] = ref
        elif row["status"] != "scope_review":
            complete = False
    handoff = None
    assemblies = report["assemblies"] if "assemblies" in report else [report["assembly"]]
    names = [a["drawing"].casefold() for a in assemblies] + [r.drawing.casefold() for r in selected.values()]
    for name, count in Counter(names).items():
        if count > 1:
            blockers.append(dict(drawing=name, reason="drawing_filename_collision"))
    if complete and selected and not blockers:
        payload = dict(request.scope.model_dump(), parts=list(selected.values()))
        handoff = type(request.scope).model_validate(payload).model_dump(mode="json")
    return dict(**report, search=stats, selected_parts=len(selected), check_request=handoff, blockers=blockers,
                registered=False, requires_native_view_check=True)
