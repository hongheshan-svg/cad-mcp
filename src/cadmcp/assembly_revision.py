"""Plan a new assembly specification with independently checked direct occurrences."""
import math
from pathlib import PureWindowsPath

from pydantic import Field

from .expr import evaluate, resolve_parameters
from .ir.assembly import AssemblySpec
from .ir.common import Strict
from .joint_preload import Source


class AssemblyRevision(Strict):
    assembly: AssemblySpec
    basis: Source
    name: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_]{0,47}$")
    part_no: Source
    title: Source
    original: Source
    replacement: Source
    expected_instances: list[Source] = Field(min_length=1, max_length=2000)


def _key(source):
    kind, _, ref = source.partition(":")
    if not ref.strip() or ref != ref.strip():
        raise ValueError("empty or ambiguous component reference")
    if kind == "file":
        path = PureWindowsPath(ref)
        if path.anchor or ".." in path.parts or ":" in ref or not path.name or any(
                item.endswith((" ", ".")) for item in path.parts):
            raise ValueError("expected relative workspace file")
        ref = str(path)
    return kind, ref.casefold() if kind == "file" else ref


def plan_assembly_revision(req: AssemblyRevision) -> dict:
    base = req.assembly
    old, new = _key(req.original), _key(req.replacement)
    if (old[0] not in {"part", "file"} or new[0] not in {"part", "file"}
            or req.original.casefold() == req.replacement.casefold() or old == new):
        raise ValueError("expected two distinct part references")
    if any(kind == "file" and not ref.endswith((".sldprt", ".prt")) for kind, ref in (old, new)):
        raise ValueError("external source must be a native part file")
    if req.name.casefold() == base.name.casefold() or req.part_no.strip().casefold() == base.part_no.strip().casefold():
        raise ValueError("revision needs a new assembly name and part number")
    data = base.model_dump(mode="json")
    params = resolve_parameters(base.parameters)
    registered = {c.source.partition(":")[2].casefold() for c in base.components
                  if c.source.startswith(("part:", "asm:"))}
    if req.name.casefold() in registered or (new[0] == "part" and new[1].casefold() in
                                            registered | {req.name.casefold(), base.name.casefold()}):
        raise ValueError("assembly name conflicts with a registered component")
    found = []
    seen = set()
    for component, row in zip(base.components, data["components"], strict=True):
        key = _key(component.source)
        if key == new:
            raise ValueError("replacement already present in baseline")
        n = evaluate(component.array.count, params) if component.array else 1
        if not math.isfinite(n) or not 1 <= n <= 2000 or n != int(n) or len(seen) + n > 2000:
            raise ValueError("invalid or excessive occurrence count")
        names = [component.id if n == 1 else f"{component.id}#{i+1}" for i in range(int(n))]
        for name in names:
            if name.casefold() in seen:
                raise ValueError("ambiguous occurrence id")
            seen.add(name.casefold())
        if key == old:
            row["source"] = req.replacement
            found.extend(names)
    if sorted(found) != sorted(req.expected_instances):
        raise ValueError("direct occurrences differ from the independent replacement list")
    for link in data["parameter_links"]:
        for ref in (link["target"], *link["inputs"].values()):
            if ref["model"] == base.name:
                ref["model"] = req.name
            elif old == ("part", ref["model"]):
                if new[0] != "part":
                    raise ValueError("linked parameters require a registered replacement")
                ref["model"] = req.replacement.partition(":")[2]
    data.update(name=req.name, part_no=req.part_no, title=req.title)
    # Do not carry the previous release's signatures or revision identifiers into a trial.
    data["properties"] = dict(Designer="AI", ReviewStatus="换件试装，禁止投产")
    revised = AssemblySpec.model_validate(data)
    return dict(status="review_only", production_release=False, basis=req.basis,
                original=req.original, replacement=req.replacement, instances=found, quantity=len(found),
                assembly=revised.model_dump(mode="json", exclude_none=True),
                properties_to_review=list(base.properties),
                pending=["properties", "parameter_links", "nested_references", "native_files_and_configurations", "poses", "mounting",
                         "interference", "motion_clearance", "loads", "drawing_bom"])
