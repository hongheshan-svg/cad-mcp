"""Compare swept service envelopes in a hash-bound, flat assembly pose."""
from pathlib import Path

from pydantic import Field, model_validator

from ..drawing_delivery import Digest, Label
from ..guide_screw_check import RouteExport
from ..ir.common import Strict
from ..stepped_joint import _rigid_matrix


class RegisteredScrews(Strict):
    basis: Label
    structure: str = Field(min_length=1, max_length=2048)
    structure_sha256: Digest
    assembly_sha256: Digest
    configuration: Label
    exports: list[RouteExport] = Field(min_length=2, max_length=64)
    screws: list[Label] = Field(min_length=1, max_length=16)

    @model_validator(mode="after")
    def unique_sources(self):
        if (len(set(self.screws)) != len(self.screws)
                or len({(e.native_sha256, e.configuration) for e in self.exports}) != len(self.exports)):
            raise ValueError("duplicate export or occurrence")
        return self


def flat_parts(snapshot, configuration, assembly_sha256):
    """Require the root and every unsuppressed child to agree in both readback lists."""
    if (snapshot.get("ok") is not True or snapshot.get("suppressed") != []
            or snapshot.get("configuration") != configuration):
        raise ValueError("expected a resolved unsuppressed assembly in the requested configuration")
    rows, locations, digests = snapshot["native"], snapshot["locations"], snapshot["native_sha256"]
    if (not isinstance(rows, list) or not isinstance(locations, list) or not isinstance(digests, dict)
            or not 2 <= len(locations) <= 128 or len(rows) != len(locations)+1):
        raise ValueError("incomplete or oversized structure")
    root, = [row for row in rows if row["path"] == []]
    assembly, config = root["definition"].rsplit("|", 1)
    if config != configuration or digests[assembly] != assembly_sha256:
        raise ValueError("assembly identity mismatch")
    children = {}
    for item in rows:
        if item is root:
            continue
        path = item["path"]
        if not isinstance(path, list) or len(path) != 1 or not isinstance(path[0], str) or not path[0].strip():
            raise ValueError("expected a flat assembly")
        if path[0] in children:
            raise ValueError("duplicate instance")
        children[path[0]] = item["definition"]
    used = {assembly}
    parts = {}
    for location in locations:
        path = location["path"]
        if not isinstance(path, list) or len(path) != 1 or children.pop(path[0]) != location["definition"]:
            raise ValueError("inconsistent occurrence pose")
        native, config = location["definition"].rsplit("|", 1)
        if Path(native).suffix.lower() != ".sldprt":
            raise ValueError("expected native part")
        used.add(native)
        parts[path[0]] = (native, config, _rigid_matrix(location["matrix_mm"]))
    if used != set(digests):
        raise ValueError("native files differ from captured structure")
    return assembly, parts


def registered_parts(snapshot, study):
    assembly, parts = flat_parts(snapshot, study.configuration, study.assembly_sha256)
    expected = {(native, config, snapshot["native_sha256"][native]) for native, config, _ in parts.values()}
    if expected != {(e.native, e.configuration, e.native_sha256) for e in study.exports}:
        raise ValueError("export coverage differs from captured structure")
    if not set(study.screws) <= parts.keys():
        raise ValueError("screw instance not in assembly")
    return assembly, parts
