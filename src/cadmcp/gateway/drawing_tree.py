"""Compare a consolidated SW reprint with the individually reviewed source sheets."""
from pathlib import Path

from ..changeset import _sha256
from ..drawing_review import pending_native_drawings
from ..drawing_tree import compare_positions, match_tree
from ..pdf_delivery import compare_drawing_pdf


def _graph(structure):
    paths = {tuple(r["path"]): r["definition"].rsplit("|", 1)[0] for r in structure["native"]}
    graph = {}
    for key, file in paths.items():
        if key:
            graph.setdefault(paths[key[:-1]], set()).add(file)
    return paths[()], {file: sorted(children) for file, children in graph.items()}


def _rows(evidence, sheet, original, model, hashes):
    nodes, _, _, direct = original
    owner, = [a for a in evidence["assemblies"] if a["file"] == model]
    bom, = [b for b in owner["boms"] if b["drawing"] == sheet["file"]]
    link = bom["drawing_bom_verification"]
    if (bom["status"] != "verified" or bom["source"] != "cad" or bom["native_sha256"] != hashes
            or bom["configuration"] != nodes[()][2] or link["file"] != sheet["file"]
            or link["sha256"] != sheet["native"]["native_sha256"][sheet["file"]]
            or len(link["rows"]) != len(direct)):
        raise ValueError("unverified reprinted BOM")
    saved = {r["item"]: r for r in direct.values()}
    rows = {}
    for actual in link["rows"]:
        row = saved.pop(str(actual["item"]))
        file = actual["file"]
        if (Path(file).name != Path(row["model"]).name or file not in hashes
                or any(str(actual[k]) != row[k] for k in ("qty", "title", "part_no", "material"))):
            raise ValueError("reprinted BOM differs from source")
        key = (Path(file).name, hashes[file], row["configuration"])
        rows[key] = dict(row, model=file, model_sha256=hashes[file])
    if saved or len(rows) != len(direct):
        raise ValueError("incomplete reprinted BOM")
    return rows


def compare_reprint(request, levels, parts, originals, load, verify):
    manifest, evidence = load(request.reprint.review)
    structures = request.reprint.structures
    assemblies = {level[0][()][0]: level for level in levels}
    if len(assemblies) != len(levels) or assemblies.keys() != structures.keys():
        raise ValueError("expected one reprint structure per distinct assembly filename")
    workspace = None
    updated, models, graphs = {}, {}, {}
    for name, original in assemblies.items():
        _, structure = load(structures[name])
        nodes, poses = compare_positions(original, structure)
        model, graph = _graph(structure)
        if workspace is None:
            workspace = Path(model).parent
        hashes = structure["native_sha256"]
        for path, digest in hashes.items():
            if Path(path).parent != workspace or models.setdefault(path, digest) != digest:
                raise ValueError("expected a single workspace with consistent hashes")
        graphs[name] = model, graph, hashes
        updated[name] = nodes, poses

    reports, revised = {}, {}
    pending = set(pending_native_drawings(evidence["drawings"])) | set(evidence["pending_native_drawings"])
    for record in evidence["drawings"]:
        drawing = Path(record["file"])
        if drawing.parent != workspace or drawing.name in reports:
            raise ValueError("ambiguous reprint drawing file")
        source_pdf, source, info = originals[drawing.name]
        model_name = Path(info["model"]).name
        if model_name in assemblies:
            model, graph, hashes = graphs[model_name]
            if record["native"]["native_bom"] != source["native"]["native_bom"]:
                raise ValueError("reprinted table or leader paths changed")
            rows = _rows(evidence, record, assemblies[model_name], model, hashes)
            if set(row["model"] for row in rows.values()) != set(graph[model]):
                raise ValueError("reprint rows differ from direct components")
        else:
            model = str(workspace / model_name)
            hashes = {model: models[model]}
            graph = {}
            if hashes[model] != info["model_sha256"]:
                raise ValueError("part sheet loaded a different part")
        native, pdf = record["native"], record["pdf"]
        digest = native["native_sha256"][str(drawing)]
        expected = {**hashes, str(drawing): digest}
        if (native["status"] != "verified" or pdf["status"] != "verified"
                or native["dangling"] != 0 or native["dangling_annotations"]
                or native["external_native_sha256"] or pdf["external_native_sha256"]
                or native["native_sha256"] != expected or pdf["native_sha256"] != expected
                or pdf["drawing_file"] != str(drawing) or pdf["page_count"] != 1
                or pdf["native_sheet_layout_verified"] is not True or pdf["native_page_count_verified"] is not True
                or pdf["loaded_native_references"] != {**graph, str(drawing): [model]}):
            raise ValueError(f"unverified reprint or different loaded references: {drawing.name}")
        for path, sha in expected.items():
            verify(path, sha, (".slddrw", ".sldasm", ".sldprt"))
        name = pdf["file"]
        if Path(name).name != name or any(ch in name for ch in "/\\:"):
            raise ValueError("expected a sibling reprint PDF")
        current = verify(str(manifest.parent / name), pdf["sha256"], (".pdf",))
        replay = compare_drawing_pdf(source_pdf, current, solidworks_replay=True)
        if _sha256(source_pdf) != info["pdf_sha256"] or _sha256(current) != pdf["sha256"]:
            raise ValueError("PDF changed while comparing reprint")
        evidence_row = dict(source_model_sha256=info["model_sha256"], source_pdf_sha256=info["pdf_sha256"],
                            source_drawing_sha256=info["drawing_sha256"], model=model, model_sha256=hashes[model],
                            drawing_sha256=digest, pdf_sha256=pdf["sha256"], pending=record["file"] in pending,
                            **replay)
        reports[drawing.name] = evidence_row
        revised_info = dict(info, model=model, model_sha256=hashes[model], drawing_sha256=digest,
                            pdf_sha256=pdf["sha256"], review_sha256=request.reprint.review.sha256)
        if "reviewed_pdf" in info:
            revised_info["reviewed_pdf"] = str(current)
        if model_name in assemblies:
            updated[model_name] = (*updated[model_name], revised_info, rows)
        else:
            revised[info["drawing"]] = revised_info
    if reports.keys() != originals.keys():
        raise ValueError("incomplete reprint sheet set")
    result = match_tree(request, list(updated.values()), [revised[info["drawing"]] for info in parts])
    result.update(reprint=reports, pending_native_drawings=sorted(pending), assembly_binary_equivalence_verified=False)
    return result
