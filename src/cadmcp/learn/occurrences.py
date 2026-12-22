"""Validate the active occurrence tree shared by layout studies and installed tooling."""
from pathlib import Path

from ..stepped_joint import _rigid_matrix


def installed_occurrences(q, snapshot, *, minimum=2, maximum=4096):
    if (snapshot.get("ok") is not True or snapshot.get("configuration") != q.configuration
            or snapshot.get("suppressed") != [] or snapshot.get("subassembly_save_flags")):
        raise ValueError("require a clean fully resolved assembly capture")
    files = snapshot["native_sha256"]
    nodes, occurrences = {}, {}
    if not minimum <= len(snapshot["native"]) <= maximum:
        raise ValueError("unexpected assembly size")

    def occurrence_path(row):
        path = row["path"]
        if not isinstance(path, list) or any(not s.strip() or "/" in s for s in path):
            raise ValueError("invalid occurrence path")
        return "/".join(path)

    for row in snapshot["native"]:
        key = occurrence_path(row)
        if key in nodes:
            raise ValueError("duplicate occurrence")
        nodes[key] = row["definition"]
    if "" not in nodes:
        raise ValueError("missing assembly root")
    root, config = nodes.pop("").rsplit("|", 1)
    if (config != q.configuration or files[root] != q.assembly_sha256 or Path(root).suffix.lower() != ".sldasm"):
        raise ValueError("assembly identity mismatch")
    if len(nodes) != len(snapshot["locations"]):
        raise ValueError("missing occurrence")
    parents = {name.rpartition("/")[0] for name in nodes}
    seen = set()
    for row in snapshot["locations"]:
        key = occurrence_path(row)
        if key not in nodes or key in seen or nodes[key] != row["definition"]:
            raise ValueError("inconsistent occurrence")
        seen.add(key)
        parent = key.rpartition("/")[0]
        if parent and (parent not in nodes or Path(nodes[parent].rsplit("|", 1)[0]).suffix.lower() != ".sldasm"):
            raise ValueError("missing parent assembly")
        file, cfg = nodes[key].rsplit("|", 1)
        transform = _rigid_matrix(row["matrix_mm"])
        if file not in files or not cfg:
            raise ValueError("missing file digest or configuration")
        if Path(file).suffix.lower() == ".sldasm":
            if key not in parents:
                raise ValueError("unresolved subassembly")
        elif Path(file).suffix.lower() != ".sldprt":
            raise ValueError("unrecognized component type")
        occurrences[key] = (file, cfg, transform)
    return root, occurrences
