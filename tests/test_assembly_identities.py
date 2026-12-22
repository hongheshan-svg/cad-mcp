from copy import deepcopy

import pytest

from cadmcp.assembly_identities import NamedTree, SavedInventory, audit_assembly_identities


def tree(source, nested):
    rows = [dict(path=[], name="line", definition="line-"+source)]
    for i, names in enumerate(nested):
        parent = source+str(i)
        rows.append(dict(path=[parent], name="frame", definition="frame-"+source))
        rows.extend(dict(path=[parent, str(j)], name=name, definition=name+source) for j, name in enumerate(names))
    return NamedTree(source=source, sha256=source*64, rows=rows)


def saved(source, items):
    return SavedInventory(source=source, scope_part_no="P", scope_configuration="default", scope_sha256=source*64,
                          inventory={name: (digest*64, config) for name, digest, config in items})


def test_file_ids_order_and_duplicates():
    a = tree("a", [["pad", "nut"], ["nut", "pad"]])
    b = tree("b", [["nut", "pad"], ["pad", "nut"]])
    report = audit_assembly_identities([a, b])
    assert not report["requires_review"] and not report["production_release"]
    c = tree("c", [["nut", "nut"], ["pad", "pad"]])
    changed = audit_assembly_identities([a, b, c])
    frame, line = changed["conflicts"]
    assert line["key"] == "line" and line["common_quantity"] == 2
    assert not any(v["beyond_common"] for v in line["variants"])
    assert frame["key"] == "frame" and len(frame["variants"]) == 3
    assert sum(o["count"] for v in frame["variants"] for o in v["observations"].values()) == 6


def test_same_number_and_same_saved_name_do_not_prove_interchangeability():
    a = saved("a", [("cap", "c", "A"), ("body", "b", "A")])
    b = saved("b", [("cap-1", "c", "A"), ("body-1", "b", "A")])
    assert not audit_assembly_identities([a, b])["conflicts"]
    for delta in [[("body", "b", "B")], [("body", "a", "A")], [("body", "b", "A"), ("body-2", "b", "A")]]:
        c = saved("c", [("cap", "c", "A"), *delta])
        result = audit_assembly_identities([a, c])
        assert result["requires_review"] and not result["source_verified"]
        assert result["conflicts"][0]["common_quantity"] == (2 if len(delta) == 2 else 1)


def test_refuse_incomparable_or_ambiguous_scope():
    a = saved("a", [("cap", "c", "A")])
    for other in [deepcopy(a), tree("b", [["cap"]]),
                  saved("b", [("x", "d", "B"), ("x/y", "c", "A")]),
                  saved("b", [("x", "d", "B"), ("X", "c", "A")])]:
        with pytest.raises(ValueError):
            audit_assembly_identities([a, other])


def test_archive_preserves_evidence_across_batches_and_duplicate_copies():
    from cadmcp.assembly_identities import audit_tree_archive

    def archive():
        for n in range(150):
            yield tree("a", [["pad"]]).model_copy(update={"source": f"copy{n}"})
        yield tree("b", [["nut"]])

    result = audit_tree_archive(archive())
    assert len(result["sources"]) == 151 and result["identifiers_in_distinct_files"] == 2
    assert {r["key"] for r in result["conflicts"]} == {"line", "frame"}
    copies = audit_tree_archive(record for record in archive() if record.source != "b")
    assert copies["identifiers_in_multiple_sources"] == 2 and not copies["identifiers_in_distinct_files"]
    assert not copies["conflicts"] and not copies["production_release"]
    with pytest.raises(ValueError):
        audit_tree_archive(iter([tree("a", [["pad"]]), tree("a", [["nut"]])]))
