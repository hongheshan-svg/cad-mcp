"""Use one open part at a time and only transform detached copies."""
from ...learn.placed_pair import check_extents, separating_plane
from .executor import OpFailed, _assembly_transform_data
from .interference_check import _kernel_result
from .plate import _exact_box, _extreme_point


def _copy(ex, raw):
    body = ex._qi(ex._qi(raw, "Body2").Copy(), "Body2")
    if body is None:
        raise ValueError("could not copy temporary solid")
    return body


def _placed(ex, member):
    if ex.model.ConfigurationManager.ActiveConfiguration.Name != member["configuration"]:
        raise ValueError("unexpected active part configuration")
    raw = ex._qi(ex.model, "PartDoc").GetBodies2(ex._k("swSolidBody", 0), False) or ()
    if len(raw) != len(member["boxes_mm"]):
        raise ValueError("part and installation have different body counts")
    transform = ex.math.CreateTransform(_assembly_transform_data(member["matrix_mm"]))
    placed, inventory = [], []
    for source in raw:
        body = _copy(ex, source)
        if not body.ApplyTransform(transform):
            raise ValueError("failed to place a temporary body")
        box = [x*1000 for x in _exact_box(ex, body)]
        inventory.append(dict(name=ex._qi(source, "Body2").Name, bounds_mm=box))
        placed.append(body)
    check_extents(member["boxes_mm"], [s["bounds_mm"] for s in inventory])
    return placed, inventory


def _check(ex, placed, inventory):
    modeler = ex._qi(ex.sw.GetModeler(), "Modeler")
    pairs = []
    for i, left in enumerate(placed[0]):
        for j, right in enumerate(placed[1]):
            x, y = inventory[0][i]["bounds_mm"], inventory[1][j]["bounds_mm"]
            if any(max(x[k], y[k])-min(x[k+3], y[k+3]) > 1e-6 for k in range(3)):
                pairs.append(dict(indices=[i, j], separated_by_box=True))
                continue
            orders = []
            for a, b in ((left, right), (right, left)):
                try:
                    orders.append(_kernel_result(ex, modeler, _copy(ex, a), _copy(ex, b), False))
                except (ValueError, TypeError, OSError, getattr(ex.pythoncom, "com_error", OSError)) as exc:
                    orders.append(dict(error=str(exc)))
            row = dict(indices=[i, j], orders=orders)
            if all("error" in t for t in orders):
                def support(k, axis):
                    return [float(v)*1000 for v in _extreme_point(ex, (left, right)[k], axis)]

                try:
                    row["separation"] = separating_plane([x, y], support)
                except (OpFailed, ValueError, TypeError, OSError, getattr(ex.pythoncom, "com_error", OSError)) as exc:
                    row["separation_error"] = str(exc)
            pairs.append(row)
    return dict(bodies=inventory, pairs=pairs)


def measure(adapter, paths, members, before_open):
    placed, inventory = [], []
    for path, member in zip(paths, members, strict=True):
        before_open()
        adapter.require_idle_readback("placed part measurement")
        with adapter._close_opened_documents(), adapter._native_document(
                path, configuration=member["configuration"], readonly=True, close_after=True) as ex:
            group, bodies = _placed(ex, member)
            placed.append(group)
            inventory.append(bodies)
            if len(placed) == 2:
                result = _check(ex, placed, inventory)
        del ex
    adapter.require_idle_readback("placed part measurement")
    return result
