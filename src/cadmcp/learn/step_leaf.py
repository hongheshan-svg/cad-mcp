"""Measure STEP leaf solids with explicit shape bindings one definition at a time."""
from array import array
from collections import defaultdict
from decimal import Decimal
import io
import math
import mmap
import re
import tempfile

from .step_structure import _read_tree, _STRING
from .step_pair import _bounds, _require_solid, _volume
from .step_shoulders import _millimetre_binding


class SourceMismatch(ValueError):
    """Input does not match the digest pinned by the caller."""


class PlacementOnly(ValueError):
    """The STEP definition supplies a frame without a solid."""


def _body(statement):
    return b"".join(re.sub(_STRING, b"", statement.split(b"=", 1)[1]).split())


def _refs(body):
    return [int(x) for x in re.findall(rb"#(\d+)", body)]


def _same_context(records, left, right):
    """Compare the bounded unit/precision graphs, ignoring local entity numbers."""
    pending = [(left, right)]
    for _ in range(128):
        if not pending:
            return True
        a, b = pending.pop()
        if a == b:
            continue
        x, y = records[a][2], records[b][2]
        if re.sub(rb"#\d+", b"#", x) != re.sub(rb"#\d+", b"#", y):
            return False
        pending.extend(zip(_refs(x), _refs(y), strict=True))
    return False


def _identity_frame(records, key):
    frame = re.fullmatch(rb"AXIS2_PLACEMENT_3D\(,#(\d+),#(\d+),#(\d+)\)", records[key][2])
    if not frame:
        return False
    for ref, kind, expected in zip(frame.groups(), (b"CARTESIAN_POINT", b"DIRECTION", b"DIRECTION"),
                                   ((0, 0, 0), (0, 0, 1), (1, 0, 0)), strict=True):
        triple = re.fullmatch(kind + rb"\(,\(([^()]+)\)\)", records[int(ref)][2])
        if not triple:
            return False
        values = triple[1].split(b",")
        if any(not re.fullmatch(rb"[+-]?(?:\d+\.?\d*|\.\d+)(?:[Ee][+-]?\d{1,4})?", v) for v in values):
            return False
        if tuple(Decimal(v.decode("ascii")) for v in values) != expected:
            return False
    return True


class _Index:
    def __init__(self, spool):
        self.spool = spool
        self.offsets = array("I", [0])
        self.links = defaultdict(list)
        self.related = defaultdict(list)
        self.shapes = defaultdict(list)
        self.header = bytearray(b"ISO-10303-21;\nHEADER;\n")

    def add_header(self, statement):
        if len(self.header) + len(statement) > 1048576:
            raise ValueError("STEP header too large")
        self.header.extend(statement + b";\n")

    def add(self, key, kind, statement):
        if key > 50_000_000:
            raise ValueError("STEP index too sparse for solid review")
        if key >= len(self.offsets):
            self.offsets.extend(array("I", [0]) * (key + 65536 - len(self.offsets)))
        self.offsets[key] = self.spool.tell() + 1
        self.spool.write(statement + b"\n")
        if kind == b"PRODUCT_DEFINITION_SHAPE":
            match = re.fullmatch(rb"PRODUCT_DEFINITION_SHAPE\(,\$?,#(\d+)\)", _body(statement))
            if not match:
                raise ValueError("unsupported product shape binding")
            self.shapes[int(match[1])].append(key)
        elif kind == b"SHAPE_REPRESENTATION_RELATIONSHIP":
            match = re.fullmatch(rb"SHAPE_REPRESENTATION_RELATIONSHIP\(,\$?,#(\d+),#(\d+)\)", _body(statement))
            if not match:
                raise ValueError("unsupported shape relationship")
            source, target = map(int, match.groups())
            self.related[source].append((key, target))
            self.related[target].append((key, source))
        elif kind == b"SHAPE_DEFINITION_REPRESENTATION":
            match = re.fullmatch(rb"SHAPE_DEFINITION_REPRESENTATION\(#(\d+),#(\d+)\)", _body(statement))
            if not match:
                raise ValueError("unsupported representation link")
            self.links[int(match[1])].append((key, int(match[2])))

    def _statement(self, data, key):
        if key >= len(self.offsets) or not self.offsets[key]:
            raise ValueError("missing STEP dependency")
        start = self.offsets[key] - 1
        end = data.find(b"\n", start)
        if end < 0:
            raise ValueError("incomplete STEP index")
        return data[start:end]

    def extract(self, data, definition, *, identity_trace=None):
        links = [link for shape in self.shapes[definition] for link in self.links[shape]]
        if len(links) != 1:
            raise ValueError("expected one direct shape binding")
        root, representation = links[0]
        pending = [root]
        base = None
        if self.related.get(representation):
            base = representation
            links = self.related[base]
            if len(links) != 1:
                kinds = {_body(self._statement(data, k)).split(b"(", 1)[0]: (link, k)
                         for link, k in links} if len(links) == 2 else {}
                if kinds.keys() != {b"ADVANCED_BREP_SHAPE_REPRESENTATION", b"MANIFOLD_SURFACE_SHAPE_REPRESENTATION"}:
                    raise ValueError("ambiguous shape relationships")
                if identity_trace is None:
                    raise ValueError("mixed solid and surface representations")
                # A usage can identify one BREP even when it also carries a
                # separate surface model. Never silently measure that subset.
                _, surface = kinds[b"MANIFOLD_SURFACE_SHAPE_REPRESENTATION"]
                if len(self.related[surface]) != 1:
                    raise ValueError("shared or chained surface relationship")
                identity_trace["unverified_surface"] = f"#{surface}"
                links = [kinds[b"ADVANCED_BREP_SHAPE_REPRESENTATION"]]
            relation, representation = links[0]
            if representation == base or len(self.related[representation]) != 1:
                raise ValueError("shared or chained shape relationship")
            pending.append(relation)
        records = {}
        result = self.header + b"ENDSEC;\nDATA;\n"
        while pending:
            key = pending.pop()
            if key in records:
                continue
            statement = self._statement(data, key)
            body = _body(statement)
            if len(records) >= 150000 or len(result) + len(statement) > 16 * 1024**2:
                raise ValueError("single definition exceeds review budget")
            records[key] = (None, None, body)
            result.extend(statement + b";\n")
            pending.extend(_refs(body))
        rep = records[representation][2]
        if not re.fullmatch(rb"ADVANCED_BREP_SHAPE_REPRESENTATION\(,\(#\d+(?:,#\d+)*\),#\d+\)", rep):
            if rep.startswith(b"MANIFOLD_SURFACE_SHAPE_REPRESENTATION("):
                raise ValueError("surface representation without a bound solid")
            if (re.fullmatch(rb"SHAPE_REPRESENTATION\(,\(#\d+\),#\d+\)", rep)
                    and records[_refs(rep)[0]][2].startswith(b"AXIS2_PLACEMENT_3D(")):
                raise PlacementOnly("placement only without a bound solid")
            kind = rep.split(b"(", 1)[0][:64].decode("ascii", "replace")
            raise ValueError(f"unsupported direct representation: {kind}")
        refs = _refs(rep)
        items = [records[k][2] for k in refs[:-1]]
        if base is not None:
            frame = re.fullmatch(rb"SHAPE_REPRESENTATION\(,\(#(\d+)\),#(\d+)\)", records[base][2])
            if not frame or not _same_context(records, int(frame[2]), refs[-1]):
                raise ValueError("related shapes require a common context")
            axes = [k for k in refs[:-1] if records[k][2].startswith(b"AXIS2_PLACEMENT_3D(")]
            # Some exporters omit the BREP placement when the base axes are
            # explicitly the origin and unit directions. Never infer a transform.
            distinct_origins = (identity_trace is not None and len(axes) == 1
                                and _identity_frame(records, axes[0]) and _identity_frame(records, int(frame[1])))
            if not distinct_origins and axes != [int(frame[1])] and (axes or not _identity_frame(records, int(frame[1]))):
                raise ValueError("related shapes require a common frame")
        solid_types = (b"MANIFOLD_SOLID_BREP(", b"BREP_WITH_VOIDS(")
        count = sum(s.startswith(solid_types) for s in items)
        if (not 1 <= count <= 128
                or not all(s.startswith((*solid_types, b"AXIS2_PLACEMENT_3D(")) for s in items)):
            kinds = sorted({s.split(b"(", 1)[0][:64].decode("ascii", "replace") for s in items})
            raise ValueError(f"unsupported representation items ({count} solids): {kinds[:8]}")
        _millimetre_binding(records, [(representation, refs[-1])])
        return count, bytes(result + b"ENDSEC;\nEND-ISO-10303-21;\n")


def _invalid_members(shape):
    """List invalid subshape kinds, including ancestors, without healing."""
    from OCP.BRepCheck import BRepCheck_Analyzer
    from OCP.TopoDS import TopoDS_Iterator

    analyzer = BRepCheck_Analyzer(shape)
    findings = set()
    pending = [shape]
    while pending:
        member = pending.pop()
        if analyzer.IsValid(member):
            continue
        findings.add(member.ShapeType().name.removeprefix("TopAbs_"))
        children = TopoDS_Iterator(member)
        while children.More():
            pending.append(children.Value())
            children.Next()
    return sorted(findings)


def _measure(count, data, *, members=False, _capture=None, max_count=None):
    from OCP.IFSelect import IFSelect_RetDone
    from OCP.STEPControl import STEPControl_Reader
    from OCP.TopAbs import TopAbs_COMPOUND
    from OCP.TopoDS import TopoDS_Iterator

    reader = STEPControl_Reader()
    if reader.ReadStream("leaf.step", io.BytesIO(data)) != IFSelect_RetDone or reader.TransferRoots() != 1:
        raise ValueError("STEP transfer failed")
    shape = reader.OneShape()
    if shape.IsNull():
        raise ValueError("empty leaf shape")
    pending = [shape]
    volumes = []
    solids = []
    candidates = []
    while pending:
        current = pending.pop()
        if current.ShapeType() == TopAbs_COMPOUND:
            children = TopoDS_Iterator(current)
            if not children.More():
                raise ValueError("empty compound")
            while children.More():
                pending.append(children.Value())
                children.Next()
        else:
            try:
                solid = _require_solid(current)
            except ValueError as exc:
                if str(exc) != "invalid imported STEP solid topology":
                    raise
                issues = _invalid_members(current)
                if not issues:
                    raise
                raise ValueError(f"{exc}: {', '.join(issues)}") from exc
            if max_count is not None and len(volumes) >= max_count:
                raise ValueError("imported STEP exceeds solid review limit")
            volumes.append(_volume(solid))
            if _capture is not None:
                solids.append(solid)
            if members:
                from .step_members import screen_member
                if candidate := screen_member(solid, volumes[-1]):
                    candidates.append(dict(body_index=len(volumes), volume_mm3=volumes[-1], **candidate))
    if count is None and max_count is not None:
        count = len(volumes)
    if not volumes or len(volumes) != count:
        raise ValueError("imported solid count differs from representation")
    lo, hi = _bounds(shape)
    size = [b-a for a, b in zip(lo, hi)]
    if not all(math.isfinite(n) and n > 0 for n in [*size, *volumes]):
        raise ValueError("invalid solid measures")
    result = dict(local_size_mm=size, body_volumes_mm3=sorted(volumes))
    if _capture is not None:
        _capture.extend(solids[i] for i in sorted(range(count), key=volumes.__getitem__))
    if members:
        # Index the returned sorted volume list, not the transient kernel traversal.
        positions = {i+1: rank for rank, i in enumerate(sorted(range(count), key=volumes.__getitem__), 1)}
        for row in candidates:
            row["body_index"] = positions[row["body_index"]]
        result["member_candidates"] = sorted(candidates, key=lambda r: r["body_index"])
    return result


def review_leaf_solids(path, definitions, sha256, *, members=False, _capture=None):
    """Use original file-local IDs and a pinned source digest, never product labels."""
    if not re.fullmatch("[0-9a-f]{64}", sha256) or not all(re.fullmatch(r"#\d{1,12}", d) for d in definitions):
        raise ValueError("expected a STEP SHA256 and file-local definition IDs")
    if not 1 <= len(definitions) <= 256 or len(set(definitions)) != len(definitions):
        raise ValueError("expected 1 to 256 distinct STEP definitions")
    if _capture is not None and (len(definitions) != 1 or _capture or not members):
        raise ValueError("solid capture requires a single member definition and empty buffer")
    with tempfile.TemporaryFile() as spool:
        index = _Index(spool)
        rows, digest = _read_tree(path, None, _visit=index.add, _header=index.add_header)
        if digest != sha256:
            raise SourceMismatch("STEP digest mismatch")
        parents = {tuple(r["path"][:-1]) for r in rows if r["path"]}
        names = {r["definition"]: r["name"] for r in rows}
        assemblies = {r["definition"] for r in rows if tuple(r["path"]) in parents}
        if not set(definitions) <= names.keys() - assemblies:
            raise ValueError("expected leaf definitions in this STEP file")
        spool.flush()
        evidence = []
        with mmap.mmap(spool.fileno(), 0, access=mmap.ACCESS_READ) as data:
            for key in definitions:
                item = dict(definition=key, name=names[key])
                try:
                    args = index.extract(data, int(key[1:]))
                    item.update(_measure(*args, members=True, _capture=_capture) if members else _measure(*args))
                except (ValueError, RuntimeError) as exc:
                    item["unresolved"] = str(exc)
                evidence.append(item)
    return dict(sha256=digest, solids=evidence, identity_verified=False, production_release=False)
