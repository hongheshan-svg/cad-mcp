import pytest

from cadmcp.virtual_sharp import compare_virtual_sharp


def compare(first=((8, 10), (0, 10)), second=((10, 8), (10, 1)), **options):
    args = dict(bounds=(0, 9.5), axis=0, side=1, printed=10, decimals=1)
    args.update(options)
    return compare_virtual_sharp(first, second, (8, 8), 2, **args)


def test_arc_edge_witness_and_wrong_projection():
    # 30 degree corner with its R2 fillet extending past the endpoints.
    r = compare_virtual_sharp(((0, -2), (20, -2)), ((-1, 3**.5), (3**.5*10-1, 10+3**.5)),
                              (0, 0), 2, bounds=(-2, 20), axis=0, side=-1, printed=27.5, decimals=1)
    assert r["virtual_matches"] and not r["envelope_matches"]
    assert r["extension_mm"] == pytest.approx(5.464101615)
    assert not r["production_release"] and not r["witness_verified"]


@pytest.mark.parametrize("args", [
    {}, {"first": ((8, 10), (8, 10))}, {"second": ((10, 8), (8, 1))},
    {"second": ((8, 6), (1, 6))}, {"first": ((8, 10), (12, 10))},
    {"bounds": (0, 12)}, {"printed": float("nan")},
])
def test_reject_invalid_edges_or_bounds(args):
    with pytest.raises(ValueError):
        compare(**args)
