"""Bind a STEP snapshot to independently placed nominal solids, without realignment."""



def _unique(candidates):
    """Peel forced pairs. A perfect matching without a forced row has an alternating cycle."""
    result = {}
    while candidates:
        name = min(candidates, key=lambda key: len(candidates[key]))
        choices = candidates.pop(name)
        if not choices:
            raise ValueError(f"missing or changed snapshot member at registered placement: {name}")
        if len(choices) != 1:
            raise ValueError("no unique one-to-one snapshot binding")
        index, = choices
        result[name] = index
        for other in candidates.values():
            other.discard(index)
    return result
