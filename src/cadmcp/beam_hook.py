"""Removable plate hooks on a receiver. Nominal, one-direction screening only."""


from .ir.resolve import Box


def socket_catalog(library, code, length=None, diameter=None):
    item = library.get(code)
    if len(item.threads) != 1 or item.parameters:
        raise ValueError("expected a dimensioned, non-parametric catalog screw")
    if length is None:
        length = -item.threads[0][0]
    if diameter is None:
        diameter = item.threads[0][2]
    ref = item.references.get("CS_Head")
    if (item.category != "standard" or not ref or any((*ref.origin, *ref.rotate))
            or len(item.revolve) != 2 or item.threads != [(-length, 0., diameter)]
            or item.revolve[1] != (-length, 0., diameter, 0.)):
        raise ValueError("expected a matching full-thread screw with a head seat at the origin")
    start, height, head, bore = item.revolve[0]
    socket = library.items[code].get("socket_mm")
    if (start or bore or height <= 0 or head <= diameter or not socket
            or item.bbox != Box(-head/2, head/2, -head/2, head/2, -length, height)):
        raise ValueError("expected a solid socket head with known dimensions")
    return item, socket
