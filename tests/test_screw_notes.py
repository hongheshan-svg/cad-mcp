import pytest

from cadmcp.screw_notes import check_screw_notes, plan_screw_notes


def sample():
    parts = {"a": ("bolt", "A", None), "b": ("bolt", "A", None), "c": ("short", "B", None),
             "plate": ("plate", "A", None)}
    rows = [dict(item=str(n), model=k, configuration=cfg)
            for n, k, cfg in ((3, "bolt", "A"), (4, "short", "B"), (11, "plate", "A"))]
    sites = [dict(screw=n, receiver="plate", dimensions=dict(length_mm=8.0000000001), issues=[]) for n in "ab"]
    trials = [dict(screw=n, candidate=dict(candidate_occurrences=["c"], dimensions=dict(length_mm=6.5))) for n in "ab"]
    result = dict(sites=sites, mixups=dict(trials=trials), unassigned_holes=[], other_hits=[])
    return parts, rows, result


def test_item_numbers_are_resolved_again_after_bom_reorder():
    parts, rows, result = sample()
    first = plan_screw_notes(parts, rows, result)
    assert first["notes"][1:] == ["防错 件3头下长8 mm，装入件11，共2处。", "防错 件4头下长6.5 mm，不得替代件3。"]
    assert not first["production_release"] and not first["purchase_authorized"]
    rows[0]["item"], rows[-1]["item"] = "11", "3"
    assert "件11头下长8 mm，装入件3" in plan_screw_notes(parts, rows[::-1], result)["notes"][1]


@pytest.mark.parametrize("problem", ["partial", "configuration", "extra", "measurement", "duplicate",
                                     "unassigned", "location", "mixed", "no_trials"])
def test_ambiguous_notes_blocked(problem):
    parts, rows, result = sample()
    if problem == "partial":
        parts["d"] = parts["a"]
    elif problem == "configuration":
        rows[0]["configuration"] = "other"
    elif problem == "extra":
        result["other_hits"].append({})
    elif problem == "measurement":
        result["sites"][0]["dimensions"]["length_mm"] = 8.00045
    elif problem == "duplicate":
        rows[0]["item"] = rows[-1]["item"]
    elif problem == "unassigned":
        result["unassigned_holes"].append({})
    elif problem == "location":
        parts["extra"] = parts["plate"]
    elif problem == "mixed":
        parts["b"] = ("other", "A", None)
        rows.append(dict(item="12", model="other", configuration="A"))
    else:
        result["mixups"]["trials"].clear()
    with pytest.raises(ValueError):
        plan_screw_notes(parts, rows, result)


def test_native_and_printed_lines_must_match_the_whole_plan():
    plan = plan_screw_notes(*sample())

    def check(lines, printed=None):
        text = "\n".join(["技术要求："]+[f"{i}. {s}" for i, s in enumerate(lines, 1)])
        native = [dict(id="N", sheet=1, text=text)]
        block = dict(name="N", page=1, text=text.replace("\n", "\r\n"), status="verified",
                     printed_lines=printed or text.splitlines())
        return check_screw_notes(plan, native, block)["status"]

    notes = plan["notes"]
    assert check(["去毛刺。"]) == "proposal_only"
    assert check(["去毛刺。", *notes]) == "printed_lines_verified"
    for wrong in [notes[:-1], notes[::-1], notes+notes, [s.replace("件11", "件1") for s in notes]]:
        with pytest.raises(ValueError):
            check(wrong)
    with pytest.raises(ValueError):
        check(notes, ["not printed"])
