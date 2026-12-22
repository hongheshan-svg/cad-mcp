"""Shared definitions with STEP solid properties must retain their instance frames."""
import pytest

from cadmcp.learn.step_placement import step_placements
from test_step_placement import assembly


def with_properties():
    # The auxiliary representation may precede the product representation.
    raw = assembly().replace(b"'pin',(#75)", b"'pin',(#75,#203)")
    auxiliary = b"""
#200=PROPERTY_DEFINITION('', 'solid property', #201);
#201=SHAPE_ASPECT('', 'geometry data', #33,.F.);
#202=SHAPE_REPRESENTATION('', (#203), #61);
#203=MANIFOLD_SOLID_BREP('', #204);
#204=CLOSED_SHELL('', (#205));
#206=SHAPE_DEFINITION_REPRESENTATION(#200,#202);
"""
    return raw.replace(b"DATA;", b"DATA;" + auxiliary)


def test_shared_brep_property_is_not_a_second_component_frame():
    assert step_placements(with_properties()) == step_placements(assembly())


@pytest.mark.parametrize("old,new", [
    (b"#33,.F.", b"#32,.F."),  # another component
    (b"#33,.F.", b"#33,.T."),
    (b"#33,.F.", b"#999,.F."),
    (b"#200,#202", b"#200,#53"),  # main representation reused
    (b"(#203), #61", b"(#203), #62"),
    (b"(#203), #61", b"(#75), #61"),  # location, not a solid
    (b"(#203), #61", b"(#203,#75), #61"),
    (b"'pin',(#75,#203)", b"'pin',(#75)"),
    (b"MANIFOLD_SOLID_BREP", b"OTHER"),
    (b"SHAPE_ASPECT", b"OTHER"),
    (b"PROPERTY_DEFINITION", b"OTHER"),
    (b"(#200,#202);", b"(#200,#202);#207=SHAPE_DEFINITION_REPRESENTATION(#200,#202);"),
])
def test_unrelated_or_ambiguous_property_cannot_bypass_placement_checks(old, new):
    data = with_properties()
    assert old in data
    with pytest.raises(ValueError):
        step_placements(data.replace(old, new, 1))
