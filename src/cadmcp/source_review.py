"""Trace review-only source parts through registered assembly and drawing references."""
from collections import Counter, defaultdict
from graphlib import TopologicalSorter
import re


def alternate_pdfs(props):
    return sorted(value for key, value in props.items()
                  if key == "CADMCP_OTHER_PDF" or key.startswith("CADMCP_ALT_PDF_"))


def source_status(props):
    if alternate_pdfs(props) or any(key.upper().startswith('CADMCP_RADIAL_') for key in props):
        return "hold"
    if not any(k in props for k in ("CADMCP_REVIEW", "CADMCP_STEP_SHA256", "CADMCP_PDF_SHA256")):
        return None
    if (props.get("CADMCP_REVIEW") != "review_only"
            or not re.fullmatch("[0-9a-f]{64}", props.get("CADMCP_STEP_SHA256", ""))
            or ("CADMCP_PDF_SHA256" in props and not re.fullmatch("[0-9a-f]{64}", props["CADMCP_PDF_SHA256"]))):
        return "hold"
    return "review_only"


def source_summary(models):
    """Count expanded placements per assembly without materializing occurrence paths."""
    parts = {}
    for name, model in sorted(models.items()):
        if model.kind != "part":
            continue
        props = model.spec.properties
        status = source_status(props)
        if status:
            parts[name] = dict(name=name, part_no=model.spec.part_no, status=status,
                               step_sha256=props.get("CADMCP_STEP_SHA256"), pdf_sha256=props.get("CADMCP_PDF_SHA256"),
                               alternate_pdf_sha256=alternate_pdfs(props),
                               notes=[props[k] for i in range(8) if (k := f"CADMCP_NOTE_{i}") in props],
                               assemblies={}, drawings=[])
    if not parts:
        return None
    quantities = {name: Counter({name: 1}) for name in parts}
    edges = {}
    sheets = defaultdict(list)
    for name, model in sorted(models.items()):
        if model.kind == "drawing":
            sheets[model.spec.model].append(name)
        elif model.kind == "assembly":
            counts = Counter()
            for instance in model.resolved.instances:
                kind, _, ref = instance.source.source.partition(":")
                if kind in ("part", "asm"):
                    counts[ref] += 1
            edges[name] = counts
    for name in TopologicalSorter(edges).static_order():
        if name not in edges:
            continue
        counts = Counter()
        for ref, copies in edges[name].items():
            for part, number in quantities.get(ref, {}).items():
                counts[part] += copies * number
        quantities[name] = counts
        for part, number in counts.items():
            parts[part]["assemblies"][name] = number
    for owner, drawings in sheets.items():
        for part in quantities.get(owner, {}):
            parts[part]["drawings"].extend(drawings)
    return dict(scope="registered_models", production_release=False, parts=list(parts.values()),
                status="hold" if any(p["status"] == "hold" for p in parts.values()) else "review_only")
