"""Consolidate independent trial parts without merging incompatible drawing numbers."""
import re
from collections import defaultdict

from pydantic import Field

from .drawing_delivery import Label
from .ir import DrawingSpec, PartSpec
from .ir.common import Strict


class TrialUse(Strict):
    source: Label
    quantity: int = Field(default=1, strict=True, ge=1)
    part: PartSpec
    drawing: DrawingSpec
    issues: list[str] = Field(default_factory=list)


def plan_trials(project: str, uses: list[TrialUse]):
    if not project.strip() or project != project.strip() or not project.isprintable() or not uses:
        raise ValueError("expected project and nonempty trial uses")
    by_number, sources, files = {}, set(), set()
    counts = defaultdict(dict)
    for use in sorted(uses, key=lambda x: x.source):
        part, drawing = use.part, use.drawing
        if use.issues:
            raise ValueError(f"unresolved issues for {use.source}: {use.issues}")
        if use.source.casefold() in sources:
            raise ValueError(f"repeated trial source: {use.source}")
        sources.add(use.source.casefold())
        if not part.name.strip() or drawing.model != part.name:
            raise ValueError(f"wrong drawing model for {use.source}")
        if any(k.strip().casefold() in {"quantity", "quantitylayout", "数量"} for k in drawing.title_block):
            raise ValueError("trial quantities belong in uses, not on the drawing")
        if not re.fullmatch(r"[^\W_][\w.-]{0,79}", part.part_no) or part.part_no.endswith("."):
            raise ValueError(f"unsafe trial part number: {part.part_no}")
        number = part.part_no.casefold()
        counts[number][use.source] = use.quantity
        # Compare the original title block, revision and all design data before
        # removing old signatures. Only local filenames may vary between uses.
        name = "Trial_" + part.part_no
        pair = (part.model_copy(update={"name": name}),
                drawing.model_copy(update={"name": name + "_DRW", "model": name}))
        if number in by_number:
            previous = by_number[number]
            if previous != pair or previous[1].implicit_layout_fields() != drawing.implicit_layout_fields():
                raise ValueError(f"conflicting specifications for {part.part_no}")
            continue
        for doc in pair:
            if doc.name.casefold() in files:
                raise ValueError(f"trial document name collision: {doc.name}")
            files.add(doc.name.casefold())
        by_number[number] = pair

    jobs, register = [], []
    for number, (part, drawing) in sorted(by_number.items()):
        trial = drawing.for_trial(part.name, "仅供评审，禁止投产。")
        if any(note.rstrip("。").endswith("禁止投产") for note in drawing.notes):
            trial.notes.pop()
        trial.title_block["Project"] = project
        trial.name = drawing.name
        jobs.append(dict(part=part.model_dump(mode="json"), drawing=trial.planning_payload()))
        register.append(dict(part_no=part.part_no, model=part.name, drawing=trial.name,
                             sources=counts[number], quantity=sum(counts[number].values())))
    return dict(project=project, register=register, jobs=jobs, production_release=False,
                purchase_authorized=False, native_executed=False)
