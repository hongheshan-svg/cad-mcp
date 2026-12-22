from dataclasses import replace
from pathlib import Path

import pytest

from cadmcp.errors import CadError
from cadmcp.native_bom import NativeBomOccurrence, balloon_inventory, shared_balloon_children


def tree():
    leaf = NativeBomOccurrence(Path("cap"), "part", "product-1/lid-1/cap-1", "C", {})
    lid = NativeBomOccurrence(Path("lid"), "assembly", "lid-1", "L", {}, children=(leaf,))
    sub = NativeBomOccurrence(Path("product"), "assembly", "product-1", "P", {}, children=(lid,))
    root = NativeBomOccurrence(Path("station"), "assembly", "station", "S", {}, children=(sub,))
    return root, sub, lid, leaf, {node.file: str(i)*64 for i, node in enumerate((root, sub, lid, leaf))}


def test_nested_balloon_inventory():
    root, sub, lid, leaf, hashes = tree()
    full = balloon_inventory(root, hashes)
    assert full["inventory"] == {"product-1/lid-1/cap-1": ["3"*64, "C"]}
    inventory = balloon_inventory(root, hashes, "product-1")
    assert inventory["scope_configuration"] == "P" and inventory["scope_sha256"] == "1"*64
    assert inventory["inventory"] == {"lid-1/cap-1": ["3"*64, "C"]}
    assert shared_balloon_children([inventory["inventory"]]*2) == ["lid-1/cap-1"]


@pytest.mark.parametrize("fault", ["empty", "wrong_parent", "duplicate", "no_digest", "no_config", "unknown", "bad_name"])
def test_bad_inventory(fault):
    root, sub, lid, leaf, hashes = tree()
    if fault == "wrong_parent":
        leaf = replace(leaf, instance="other/lid-1/cap-1")
    if fault == "no_config":
        leaf = replace(leaf, configuration=None)
    if fault == "no_digest":
        del hashes[lid.file]
    if fault == "bad_name":
        leaf = replace(leaf, instance="..")
    children = () if fault == "empty" else (leaf,)
    if fault == "duplicate":
        children += (replace(leaf, instance="CAP-1"),)
    root = replace(root, children=(replace(sub, children=(replace(lid, children=children),)),))
    with pytest.raises(CadError):
        balloon_inventory(root, hashes, "other" if fault == "unknown" else "product-1")


def test_top_level_ambiguity_and_invalid_root():
    root, sub, _, leaf, hashes = tree()
    other = replace(sub, instance=sub.instance.upper())
    for model, scope in [(replace(root, children=(sub, other)), sub.instance),
                         (replace(root, children=(replace(sub, instance="/bad"),)), None),
                         (leaf, None)]:
        with pytest.raises(CadError):
            balloon_inventory(model, hashes, scope)
