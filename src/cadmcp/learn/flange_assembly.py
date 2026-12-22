"""Reopen each imported solid and compare the resolved instances to the seven-body witness."""
import base64
import gzip
from hashlib import sha256

from .bench_export import _match, _roundtrip
from .captive_joint import _body
from .step_leaf import _measure
from .step_pair import _bounds, _mounted, _read, _volume
from .stepped_flange import compare, replay


def bottom_targets(assembly, keys, solids):
    """Find exposed faces along bottom-view rays, including recessed fasteners."""
    from OCP.IntCurvesFace import IntCurvesFace_ShapeIntersector
    from OCP.gp import gp_Dir, gp_Lin, gp_Pnt

    roles = {v: k for k, v in keys.items()}
    queries = {}
    boxes = {}
    for i in assembly.instances:
        body = _mounted(solids[roles[i.source.source]], i.transform[:3])
        query = IntCurvesFace_ShapeIntersector()
        query.Load(body, 1e-7)
        queries[i.id] = query
        boxes[i.id] = i.world_bbox
    base = assembly.bbox.zmin-1
    span = assembly.bbox.zmax-base+1

    def first(x, y):
        ray = gp_Lin(gp_Pnt(x, y, base), gp_Dir(0., 0., 1.))
        hits = []
        for name, query in queries.items():
            query.Perform(ray, 0., span)
            if not query.IsDone():
                raise ValueError("unresolved balloon visibility")
            if query.NbPnt():
                hits.append((min(query.WParameter(j+1) for j in range(query.NbPnt()))+base, name))
        hits.sort()
        if not hits or (len(hits)>1 and hits[1][0]-hits[0][0] < 1e-5):
            return None, None
        return hits[0]

    def pick(row):
        for u, v in ((.5,.85),(.15,.5),(.7,.5),(.5,.3),(.3,.7),(.7,.7),(.5,.5),(.1,.1),(.9,.9)):
            for name in row["instances"]:
                b = boxes[name]
                x, y = b.xmin+u*(b.xmax-b.xmin), b.ymin+v*(b.ymax-b.ymin)
                z, owner = first(x, y)
                if owner == name and all(first(x+dx,y+dy)[1] == name for dx,dy in
                                         ((-.1,0.),(.1,0.),(0.,-.1),(0.,.1))):
                    return name, (x, y, z)
        raise ValueError("no exposed bottom-view target for "+row["part_no"])

    return dict(pick(row) for row in assembly.bom()), first


def prepare_solids(plate, pin, screw, model, built, design, candidate):
    solids = {"Flange": _read(built) if built else replay(model)}
    metrics, staged = {}, {}
    for role, raw, datum, key in (
        ("Plate", plate, design["joint"]["plate"], "frame_mm"),
        ("Insert", pin, design["joint"]["insert"], "frame_mm"),
        ("Screw", screw, candidate["measured"], "frame"),
    ):
        body, _, evidence = _body(raw)
        if evidence["sha256"] != datum["sha256"]:
            raise ValueError("source changed during assembly preparation")
        placed = _mounted(body, datum[key])
        back, data = _roundtrip({role: placed})
        proof = compare(placed, back[role])
        if not proof["matched"]:
            raise ValueError("import preparation changed "+role)
        solids[role] = back[role]
        staged[role] = data
        metrics[role] = dict(source_sha256=datum["sha256"], excluded_open_sheets=datum["excluded_open_sheets"],
                             frame_mm=datum[key], bounds_mm=_bounds(back[role]), volume_mm3=_volume(back[role]),
                             comparison=proof, step_sha256=sha256(data).hexdigest())
    return solids, metrics, staged


def verify_locations(assembly, keys, solids, diag):
    data = gzip.decompress(base64.b64decode(diag["step_gzip_base64"], validate=True))
    if sha256(data).hexdigest() != diag["sha256"] or len(assembly.instances) != 7:
        raise ValueError("invalid seven-body reference")
    reference = []
    _measure(7, data, _capture=reference)
    roles = {v: k for k, v in keys.items()}
    rebuilt = {item.component: _mounted(solids[roles[item.source.source]], item.transform[:3])
               for item in assembly.instances}
    bindings = _match(reference, [sum(_bounds(s), ()) for s in rebuilt.values()])
    proofs = {}
    for (name, obj), index in zip(rebuilt.items(), bindings, strict=True):
        proof = compare(reference[index], obj)
        if not proof["matched"]:
            raise ValueError("resolved instance differs from diagnostic: "+name)
        proofs[name] = dict(body_index=index, **proof)
    return proofs
