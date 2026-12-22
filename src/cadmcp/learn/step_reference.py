"""Check a single-part reference before acquiring a native CAD project."""
from collections import Counter
import io
from itertools import islice
import re

from .locator_walls import _items
from .step_pair import _require_solid, _volume
from .step_structure import _entities, _STRING


def _source_topology(data):
    """Source identifiers describe the file, never OCCT's post-transfer face order."""
    counts = Counter()
    bounds, surfaces, faces = set(), {}, []
    string = re.compile(_STRING)
    names = (b"MANIFOLD_SOLID_BREP", b"BREP_WITH_VOIDS", b"CLOSED_SHELL", b"ADVANCED_FACE")

    def visit(key, name, statement):
        if name in names:
            counts[name.decode()] += 1
        if name == b"FACE_OUTER_BOUND":
            bounds.add(key)
        elif name == b"ADVANCED_FACE":
            refs = [int(x) for x in re.findall(rb"#(\d+)", string.sub(b"", statement))]
            if len(refs) < 3 or refs[0] != key:
                raise ValueError("unsupported face reference list")
            faces.append((key, refs[1:-1], refs[-1]))
        elif name and (name.endswith(b"_SURFACE") or name == b"PLANE"):
            surfaces[key] = name.decode()
        if len(faces)+len(bounds)+len(surfaces) > 200000:
            raise ValueError("surface inventory budget exceeded")

    for _ in _entities(data, _visit=visit):
        pass
    candidates = []
    total = 0
    for face, ids, surface in faces:
        outer = [i for i in ids if i in bounds]
        if len(outer) > 1:
            total += 1
            if len(candidates) < 5:
                candidates.append(dict(face=face, outer=outer[:8], surface=surface,
                                       type=surfaces.get(surface, "unknown")))
    return dict(simple_entity_counts=dict(counts), multiple_outer_count=total,
                multiple_outer_examples=candidates)


def _body_review(shape):
    from OCP.BRepCheck import BRepCheck_Analyzer
    from OCP.TopAbs import TopAbs_FACE, TopAbs_SOLID

    solids = list(islice(_items(shape, TopAbs_SOLID, "Solid"), 65))
    examples = []
    for i, body in enumerate(solids[:64]):
        valid = BRepCheck_Analyzer(body).IsValid()
        if not valid or len(examples) < 2:
            examples.append(dict(index=i, valid=valid,
                                 faces=sum(1 for _ in _items(body, TopAbs_FACE, "Face"))))
    return dict(solids=min(64, len(solids)), truncated=len(solids) > 64,
                examples=sorted(examples, key=lambda s: s["valid"])[:5])


def inspect_reference(data):
    """Do not heal, discard fragments or substitute a largest-body estimate."""
    from OCP.IFSelect import IFSelect_RetDone
    from OCP.STEPControl import STEPControl_Reader

    shape = None
    try:
        reader = STEPControl_Reader()
        if reader.ReadStream("reference.step", io.BytesIO(data)) != IFSelect_RetDone:
            raise ValueError("STEP read failed")
        roots = reader.NbRootsForTransfer()
        if roots != 1 or reader.TransferRoots() != 1:
            raise ValueError(f"expected a single transferable root, found {roots}")
        shape = reader.OneShape()
        volume = _volume(_require_solid(shape))
        if volume <= 0:
            raise ValueError("nonpositive solid volume")
        return dict(ready=True, volume_mm3=volume)
    except (ValueError, ArithmeticError, RuntimeError) as exc:
        report = dict(ready=False, reason=str(exc)[:256])
    try:
        if shape is not None and not shape.IsNull():
            report["imported"] = _body_review(shape)
    except (ValueError, ArithmeticError, RuntimeError):
        report["imported"] = None
    try:
        report["source"] = _source_topology(data)
    except (ValueError, ArithmeticError, RuntimeError, UnicodeError):
        report["source"] = None
    return report
