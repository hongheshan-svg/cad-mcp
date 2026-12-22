"""Compare two fully expanded, enabled machine occurrence registers without CAD."""
import re
from graphlib import CycleError, TopologicalSorter


def _label(value):
    if not isinstance(value, str) or not value or value.strip() != value or "\0" in value:
        raise ValueError("expected nonempty occurrence, model or configuration")
    return value


def _file(path, digest, files):
    path = _label(path).replace("\\", "/")
    if ":" in path or any(p in ("", ".", "..") for p in path.split("/")):
        raise ValueError("expected a relative project file path")
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", digest):
        raise ValueError("expected a file SHA-256")
    digest = digest.lower()
    if files.setdefault(path, digest) != digest:
        raise ValueError("conflicting digests for one project file")
    return path, digest


def _register(rows):
    if not isinstance(rows, list) or not rows:
        raise ValueError("expected a nonempty expanded machine register")
    tree, models, files, kinds = {}, {}, {}, {}
    seen = set()
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("path"), list):
            raise ValueError("expected an occurrence with a path")
        path = tuple(_label(s) for s in row["path"])
        folded = tuple(s.casefold() for s in path)
        if folded in seen:
            raise ValueError("duplicate occurrence path")
        seen.add(folded)
        model, digest = _file(row.get("model"), row.get("sha256"), files)
        key = model, _label(row.get("configuration"))
        kind = row.get("kind")
        if kind not in ("assembly", "part") or kinds.setdefault(model, kind) != kind:
            raise ValueError("invalid or conflicting model kind")
        if not isinstance(row.get("number"), str) or not isinstance(row.get("drawings"), list):
            raise ValueError("expected a number string and drawing register")
        drawings = {}
        for drawing in row["drawings"]:
            if not isinstance(drawing, dict):
                raise ValueError("invalid drawing record")
            file, sha = _file(drawing.get("file"), drawing.get("sha256"), files)
            if file in drawings:
                raise ValueError("duplicate drawing")
            drawings[file] = sha
        facts = dict(sha256=digest, number=row["number"],
                     drawings=[dict(file=f, sha256=v) for f, v in sorted(drawings.items())])
        record = models.setdefault(key, dict(kind=kind, facts=facts, paths=[]))
        if record["facts"] != facts:
            raise ValueError("inconsistent registration of a reused model and configuration")
        record["paths"].append(path)
        tree[path] = key

    if () not in tree or models[tree[()]]["kind"] != "assembly":
        raise ValueError("expected one machine assembly root")
    graph = TopologicalSorter()
    for path, key in tree.items():
        if path:
            parent = tree.get(path[:-1])
            if parent is None or models[parent]["kind"] != "assembly":
                raise ValueError("missing parent or child under a part")
            graph.add(parent, key)
    try:
        graph.prepare()
    except CycleError as exc:
        raise ValueError("recursive machine assembly") from exc
    return tree, models


def _snapshot(record):
    if record is None:
        return None
    paths = record["paths"]
    return dict(**record["facts"], count=len(paths), paths=[list(p) for p in sorted(paths)],
                stations=sorted({p[0] for p in paths if p}))


def _identity(key):
    return dict(model=key[0], configuration=key[1])


def _affected(tree, models, changed):
    # A reused subassembly can put an affected BOM in more than one station.
    pending = list(changed.intersection(models))
    visited, assemblies, stations = set(), [], set()
    while pending:
        key = pending.pop()
        if key in visited:
            continue
        visited.add(key)
        for path in models[key]["paths"]:
            if path:
                stations.add(path[0])
                pending.append(tree[path[:-1]])
            if models[key]["kind"] == "assembly":
                assemblies.append(dict(path=list(path), **_identity(key)))
    return sorted(assemblies, key=lambda r: r["path"]), sorted(stations)


def impact(before: list[dict], after: list[dict]) -> dict:
    """Exact project path and configuration identify a model. Number is only metadata."""
    old, previous = _register(before)
    new, current = _register(after)
    changes, changed = [], set()
    for key in sorted(previous.keys() | current.keys()):
        a, b = previous.get(key), current.get(key)
        if a and b and a["kind"] != b["kind"]:
            raise ValueError("one model changed kind")
        left, right = _snapshot(a), _snapshot(b)
        if a and b:
            reasons = [field for field in ("sha256", "number", "drawings", "count", "paths")
                       if left[field] != right[field]]
        else:
            reasons = ["added" if b else "removed"]
        if reasons:
            changes.append(dict(**_identity(key), kind=(a or b)["kind"],
                                reasons=reasons, before=left, after=right))
            changed.add(key)

    replacements = [dict(path=list(p), before=_identity(old[p]), after=_identity(new[p]))
                    for p in sorted(old.keys() & new.keys()) if old[p] != new[p]]
    assemblies, stations = {}, {}
    for side, tree, models in (("before", old, previous), ("after", new, current)):
        assemblies[side], stations[side] = _affected(tree, models, changed)
    return dict(changed=bool(changes), changes=changes, replacements=replacements,
                affected_assemblies=assemblies, affected_stations=stations,
                bom_review_required=bool(changes), pose_verified=False, production_release=False)
