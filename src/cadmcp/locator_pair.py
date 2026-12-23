"""Register two parallel plates by two locating holes and independent fasteners."""
import math




def _seats(base, slots):
    """Match the actual slot floor, not similarly named pockets on another face."""
    found = []
    for slot in slots.instances:
        candidates = []
        for pocket in base.pockets:
            profile = pocket["profile"]
            if (pocket["face"] != "top" or pocket["through"] or profile.shape != "slot"
                    or pocket["at"] is not None):
                continue
            data = profile.data
            if (math.dist(data["center"], slot.xyz[:2]) <= 1e-7
                    and abs(math.remainder(data["angle"]-slots.slot["angle"], 180)) <= 1e-7
                    and abs(base.bbox.zmax-pocket["depth"]-slot.xyz[2]) <= 1e-7
                    and data["width"] > slots.slot["width"]
                    and data["length"] >= slots.slot["width"]+slots.slot["length"]):
                candidates.append((pocket["name"], data["width"], data["length"]-data["width"], pocket["depth"]))
        found.append(candidates[0] if len(candidates) == 1 else None)
    return found
