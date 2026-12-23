"""A recessed support can be reachable even if the outside ribs are too small."""

from test_jaw_pickup import box


def ribbed(*, obstruction=False):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Fuse

    shape = box(y=-11, width=22)
    for z in (-4, 3):
        rib = box(y=-12.5, width=25, z=z, height=1)
        shape = BRepAlgoAPI_Fuse(shape, rib).Shape()
    if obstruction:
        # Beyond the intended contact, but in the axial insertion path.
        tip = box(x=-35, y=-12.5, length=.5, width=25)
        shape = BRepAlgoAPI_Fuse(shape, tip).Shape()
    return {"case": shape}
