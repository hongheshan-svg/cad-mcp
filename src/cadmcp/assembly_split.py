"""Check standalone subassembly exports against their occurrences in a master tree."""
from collections import defaultdict

from pydantic import Field

from .assembly_compare import _Tree
from .drawing_delivery import Digest
from .ir.assembly_resolve import invert_rigid, matmul
from .ir.common import Strict
from .occurrence_poses import LocatedOccurrence, PoseCheck, check_occurrence_poses
from .stepped_joint import _rigid_matrix


class LocatedTree(Strict):
    sha256: Digest
    rows: list[LocatedOccurrence] = Field(min_length=2, max_length=100_000)


class SplitCheck(Strict):
    master: LocatedTree
    modules: list[LocatedTree] = Field(min_length=1, max_length=256)


def _index(tree):
    index = _Tree(tree.rows, {})
    for row in tree.rows:
        _rigid_matrix(row.matrix_mm)
    root = next(r for r in tree.rows if not r.path)
    return index, root


def check_split(request: SplitCheck) -> dict:
    """Compare in the installed coordinate system. Never infer physical interchangeability."""
    if sum(len(t.rows) for t in request.modules) > 100_000:
        raise ValueError("too many standalone occurrences")
    master, _ = _index(request.master)
    modules = {}
    digests = {request.master.sha256}
    for module in request.modules:
        index, root = _index(module)
        if root.name in modules or module.sha256 in digests:
            raise ValueError("expected one independent export per distinct module")
        modules[root.name] = module, index, root
        digests.add(module.sha256)

    branches = defaultdict(list)
    top = {}
    for row in request.master.rows:
        if len(row.path) == 1:
            top[row.path[0]] = row
        elif row.path:
            branches[row.path[0]].append(row.model_copy(update={"path": row.path[1:]}))
    top_poses = check_occurrence_poses(PoseCheck(exchange=list(top.values())))
    required = {top[key].name for key in branches}
    extra = sorted(modules.keys() - required)
    missing = sorted(required - modules.keys())
    if sum(len(modules[top[key].name][0].rows) for key in branches if top[key].name in modules) > 200_000:
        raise ValueError("standalone comparison expansion too large")

    results = []
    for key, rows in sorted(branches.items()):
        installed = top[key]
        if installed.name not in modules:
            continue
        module, tree, root = modules[installed.name]
        transform = matmul(installed.matrix_mm, invert_rigid(root.matrix_mm))
        aligned = [r.model_copy(update={"matrix_mm": matmul(transform, r.matrix_mm)})
                   for r in module.rows if r.path]
        poses = check_occurrence_poses(PoseCheck(native=rows, exchange=aligned))
        same_structure = master.signatures[(key,)] == tree.signatures[()]
        paired = {tuple(m["native_path"]): tuple(m["exchange_path"]) for m in poses["matches"]}
        paired[()] = ()
        wrong_parent = [m for m in poses["matches"]
                        if paired.get(tuple(m["native_path"][:-1])) != tuple(m["exchange_path"][:-1])]
        results.append(dict(name=installed.name, master_path=[key], sha256=module.sha256,
                            module_to_master_mm=transform, same_structure=same_structure,
                            passed=same_structure and poses["passed"] and not wrong_parent,
                            parent_mismatches=wrong_parent, poses=poses))
    direct = [top[key].model_dump(mode="json") for key in sorted(top.keys() - branches.keys())]
    return dict(ok=True, scope="direct_subassembly_exports", master_sha256=request.master.sha256,
                passed=bool(results) and top_poses["passed"] and not extra and not missing
                and all(row["passed"] for row in results), top_coincidences=top_poses["coincident"],
                source_verified=False, production_release=False, missing=missing, extra=extra,
                direct_leaves=direct, comparisons=results)
