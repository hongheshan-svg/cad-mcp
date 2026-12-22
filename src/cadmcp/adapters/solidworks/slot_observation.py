"""Capture a flat, resolved assembly and exact interference in the same open document."""
import math
from pathlib import Path

from ...slot_readback import SlotObservation
from ...stepped_joint import _rigid_matrix


def _snapshot(ex, references):
    assembly = ex._qi(ex.model, "AssemblyDoc")
    config = ex.model.ConfigurationManager.ActiveConfiguration.Name
    if not config:
        raise ValueError("missing active assembly configuration")
    occurrences, frames = {}, {}
    for raw in assembly.GetComponents(True) or ():
        comp = ex._qi(raw, "Component2")
        name = comp.Name2
        if not name or name in frames or comp.IsSuppressed() or not comp.ReferencedConfiguration:
            raise ValueError("expected unique active component instances with configurations")
        doc = ex._qi(comp.GetModelDoc2(), "ModelDoc2")
        if doc is None or not doc.GetPathName() or not comp.GetPathName():
            raise ValueError(f"{name} is unresolved or virtual")
        path = Path(doc.GetPathName()).resolve()
        if (path.suffix.lower() != ".sldprt" or path != Path(comp.GetPathName()).resolve()
                or path not in references):
            raise ValueError(f"{name} must resolve to the referenced top-level part")
        data = ex._qi(comp.Transform2, "MathTransform").ArrayData
        if len(data) < 13 or not math.isclose(data[12], 1, rel_tol=0, abs_tol=1e-10):
            raise ValueError(f"{name} has a scaled or incomplete transform")
        matrix = [[data[3*j+i] for j in range(3)] + [1000*data[9+i]] for i in range(3)]
        frames[name] = _rigid_matrix(matrix + [[0., 0., 0., 1.]])
        occurrences[name] = dict(file=str(path), configuration=comp.ReferencedConfiguration)
    if {Path(row["file"]) for row in occurrences.values()} != references:
        raise ValueError("slot observation requires a flat assembly of resolved parts")
    return config, occurrences, frames


def measure(ex, path, references):
    references = {Path(p).resolve() for p in references}
    before = _snapshot(ex, references)
    result = ex.measure_interferences(locate=True)
    if before != _snapshot(ex, references):
        raise ValueError("component identity or pose changed during interference measurement")
    config, occurrences, frames = before
    hits = result["interferences"]
    pending = result["unconfirmed_interferences"]
    for row in (*hits, *pending):
        pair = row["components"]
        if len(pair) != 2 or len(set(pair)) != 2 or not set(pair) <= frames.keys():
            raise ValueError("unmapped interference pair")
    observation = SlotObservation(
        name=path.stem, transforms_mm=frames, method="exact", count=len(hits),
        hits=[dict(components=h["components"], volume_mm3=h["volume_mm3"],
                   centroid_mm=h.get("location", {}).get("centroid_mm")) for h in hits],
        unconfirmed_count=len(pending))
    return dict(**result, file=str(path.resolve()), references=sorted(map(str, references)),
                assembly_configuration=config, occurrences=occurrences,
                slot_observation=observation.model_dump(mode="json"))
