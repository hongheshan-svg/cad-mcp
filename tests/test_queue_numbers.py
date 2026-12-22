from types import SimpleNamespace

import pytest

from project_queue_stress import project_drawings
from cadmcp.errors import CadError
from cadmcp.gateway.drawing_pool import DrawingJob
from cadmcp.gateway.sw_preflight import preflight
from cadmcp.ir.assembly_resolve import check_bom_numbers


def queue():
    pairs, assembly, drawing = project_drawings()
    return [DrawingJob(part=p, drawing=d) for p, d in pairs], assembly, drawing


@pytest.mark.parametrize("case", ["parent", "two_parts", "missing"])
def test_queue_stops_before_checkpoint_or_cad(svc, case):
    jobs, assembly, drawing = queue()
    number = " " + jobs[0].part.part_no.lower() + " "
    if case == "parent":
        assembly.part_no = number
    else:
        jobs[1].part.part_no = number if case == "two_parts" else "  "
    with pytest.raises(CadError, match="part number"):
        preflight(svc, jobs, assembly, drawing, 25)
    svc.change_begin("QueueCheck")
    with pytest.raises(CadError, match="part number"):
        svc.drawing_pool.run(svc, jobs, assembly, drawing)
    assert not svc._models() and not list(svc._session().root.glob("project-*.json"))


def test_reused_source_checked_before_writing_first_new_part(svc):
    svc.change_begin("ReusedCheck")
    jobs, assembly, drawing = queue()
    reused = jobs.pop().part
    svc.build(reused)
    jobs[0].part.part_no = reused.part_no
    with pytest.raises(CadError, match="shared") as err:
        svc.drawing_pool.run(svc, jobs, assembly, drawing)
    assert set(err.value.details["sources"]) == {"part:" + reused.name, "part:" + jobs[0].part.name}
    assert list(svc._models()) == [reused.name]
    assert not list(svc._session().root.glob("project-*.json"))


def test_assembly_build_checks_existing_sources_even_without_queue(svc):
    svc.change_begin("BuildCheck")
    jobs, assembly, _ = queue()
    for job in jobs:
        svc.build(job.part)
    assembly.part_no = jobs[0].part.part_no
    with pytest.raises(CadError, match="shared"):
        svc.build(assembly)
    assert assembly.name not in svc._models()


def test_nested_parts_with_same_number_cannot_be_merged():
    def child(name):
        return SimpleNamespace(source=SimpleNamespace(source="part:" + name, part_no="N1", children=[], child_extras=[]))

    def parent(name, part):
        return SimpleNamespace(source="asm:" + name, part_no=name, children=[child(part), child(part)], child_extras=[])

    check_bom_numbers([], [parent("Upper", "Plate"), parent("Lower", "Plate")])
    with pytest.raises(CadError, match="shared"):
        check_bom_numbers([], [parent("N1", "Plate")])
    with pytest.raises(CadError, match="shared"):
        check_bom_numbers([], [parent("Upper", "Plate"), parent("Lower", "Door")])

    parent_with_extra = parent("Frame", "Plate")
    parent_with_extra.child_extras.append(child("Extra").source)
    with pytest.raises(CadError, match="shared"):
        check_bom_numbers([], [parent_with_extra])


def test_bom_only_source_conflict_in_preflight_and_queue(svc):
    from cadmcp.ir.assembly import BomExtra

    jobs, assembly, drawing = queue()
    extra = BomExtra(source="lib:SHCS-M8x16", qty=2)
    assembly.bom_extras = [extra]
    jobs[0].part.part_no = svc._source_info(extra.source, {}).part_no
    with pytest.raises(CadError, match="shared"):
        preflight(svc, jobs, assembly, drawing, 25)
    svc.change_begin("ExtraCheck")
    with pytest.raises(CadError, match="shared"):
        svc.drawing_pool.run(svc, jobs, assembly, drawing)
    assert not svc._models()
