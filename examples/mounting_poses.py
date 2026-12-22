"""Unkeyed and keyed mounting at four sites. Nominal reference geometry, no CAD calls."""
from cadmcp.ir.assembly import Placement
from cadmcp.mount_search import MountSearch, search_mounting_poses


def index_mounts():
    seats = [
        dict(id="primary", group="pin", xy_mm=[0, 16], width_mm=5),
        dict(id="secondary", group="pin", xy_mm=[0, -16], width_mm=5, slot_vector_mm=[0, 1]),
    ]
    stations = (1, 1j, -1, -1j)
    axes = []
    for i, rot in enumerate(stations):
        for suffix, y in (("plus", 16), ("minus", -16)):
            p = complex(142, y) * rot
            axes.append(dict(id=f"P{i}_{suffix}", group="pin", xy_mm=[p.real, p.imag], diameter_mm=5))
        for k, (x, y) in enumerate(((-30, -15), (-30, 15), (30, -15), (30, 15))):
            if i == 0:
                seats.append(dict(id=f"H{k}", group="M6", xy_mm=[x, y], width_mm=6.6))
            p = complex(142 + x, y) * rot
            axes.append(dict(id=f"T{i}_{k}", group="M6", xy_mm=[p.real, p.imag], diameter_mm=6))
    return MountSearch(basis="虚构示例。局部 XZ 对应盘面 XY，销径仅为试算假设。",
                       seats=seats, axes=axes, datums=("primary", "secondary"))


def trial_placement(request, primary_axis):
    # Independent occurrence measurements establish which axis takes the round bore.
    result = search_mounting_poses(dict(request.model_dump(), required_pairs={"primary": primary_axis}))
    if not result["complete"] or len(result["candidates"]) != 1 or result["candidates"][0]["alternate_assignment"]:
        raise ValueError("mounting orientation unresolved")
    pose = result["candidates"][0]
    # Local Y=-9 touches Z=0. Rx(-90) maps local X,Z to disk X,Y before Rz.
    return Placement(mode="fixed", offset=(*pose["translation_mm"], -9), rotate=(-90, 0, pose["angle_deg"]))


if __name__ == "__main__":
    request = index_mounts()
    print(search_mounting_poses(request)["same_axes_alternatives"])
    for i in range(4):
        print(trial_placement(request, f"P{i}_minus").model_dump_json())
