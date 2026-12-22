import re

import anyio
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from cadmcp.cli import main
from cadmcp.gateway.server import INSTRUCTIONS, mcp
from cadmcp.gateway.tool_profile import DRAWING, drawing_server


def test_drawing_profile_keeps_contracts_and_isolates_specialists():
    full = {t.name: t for t in anyio.run(mcp.list_tools)}
    assert {"cad_drawing_capacity", "cad_preflight_sw_queue", "cad_draw_parallel",
            "cad_compare_step_slots", "cad_verify_drawing", "cad_job_status",
            "cad_plan_machine_work", "cad_read_machine_work"} <= DRAWING
    assert set(re.findall(r"cad_[a-z_]+", INSTRUCTIONS)) <= DRAWING
    focused = drawing_server([])
    selected = {t.name: t for t in anyio.run(focused.list_tools)}
    assert selected == {name: full[name] for name in DRAWING}
    assert sum(len(t.model_dump_json()) for t in selected.values()) < (
        sum(len(t.model_dump_json()) for t in full.values()) / 10)
    result = anyio.run(focused.call_tool, "cad_get_workflow", {})
    assert not result.is_error and "available_topics" in str(result)
    name = "cad_plan_buffer_rack"
    with pytest.raises(ToolError, match=name):
        anyio.run(focused.call_tool, name, {})
    extended = drawing_server([name, name])
    assert {t.name for t in anyio.run(extended.list_tools)} == DRAWING | {name}
    assert name not in {t.name for t in anyio.run(focused.list_tools)}
    assert full == {t.name: t for t in anyio.run(mcp.list_tools)}


@pytest.mark.parametrize("args", [
    ["--tool-profile", "drawing", "--extra-tool", "cad_typo"],
    ["--extra-tool", "cad_plan_buffer_rack"],
    ["--tool-profile", "drawing", "--http", "127.0.0.1:8765"],
])
def test_invalid_catalog_rejected_before_startup(args):
    with pytest.raises(SystemExit) as exc:
        main(["serve", *args])
    assert exc.value.code == 2
