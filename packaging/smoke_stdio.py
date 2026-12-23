"""有授权时的完整冒烟：以 stdio 启动打包程序（core 目录），读技能，再从 cad_project_begin 走到 cad_project_check。

  CADMCP_LICENSE=<授权码> python packaging/smoke_stdio.py <打包后的程序> [服务参数…]

由 build.py 调用；也可对安装目录里的 CadMCP.exe 单独运行（在源码目录、构建环境里）。"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))

import anyio  # noqa: E402
from mcp import ClientSession, StdioServerParameters  # noqa: E402
from mcp.client.stdio import stdio_client  # noqa: E402

import design_flow as flow  # noqa: E402


async def smoke(command: list[str], folder: Path) -> None:
    inputs = folder / "inputs"
    inputs.mkdir()
    policy = folder / "policy.yaml"
    policy.write_text(f"read_allow:\n  - '{inputs}'\n", encoding="utf-8")
    args = [*command[1:], "serve", "--stdio", "--tool-profile", "core", "--policy", str(policy),
            "--workspace", str(folder / "workspaces")]
    params = StdioServerParameters(command=command[0], args=args, env=dict(os.environ))
    references = {f"references/{p.name}" for p in (ROOT / "skills" / "mechanical-drawing" / "references").glob("*.md")}

    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        await session.initialize()

        async def call(name, **arguments):
            reply = await session.call_tool(name, arguments)
            # 带缩略图的工具只有文字结果
            out = reply.structured_content or json.loads(reply.content[0].text)
            assert out and out.get("ok"), (name, out)
            return out

        tools = (await session.list_tools()).tools
        assert len(tools) == 40, len(tools)
        assert set((await call("cad_get_workflow", include_all=True))["references"]) == references
        for activity in ("learn-method", "new-design", "pass-guide"):
            plan = await call("cad_plan_workflow", specs=[], activities=[activity])
            assert plan["pending_count"] == 1 and plan["topics"]
            assert len((await call("cad_get_workflow", topics=plan["topics"]))["references"]) == len(plan["topics"])
        await call("cad_list_targets")
        begun = await call("cad_project_begin", project="Smoke", files=flow.inputs(inputs))
        assert [f["read_status"] for f in begun["files"]] == ["read", "read"], begun["files"]
        assert begun["files"][0]["facts"]["solids"] == 1, begun["files"][0]
        for kind, value in (("requirements", flow.requirements()), ("stations", flow.stations()),
                            ("concept", flow.concept("module/four-post-support"))):
            await call("cad_project_put", project="Smoke", kind=kind, value=value)
        checked = await call("cad_project_check", project="Smoke")
        errors = [f for f in checked["findings"] if f["level"] == "error"]
        assert checked["passed"] and not errors, errors
    print(f"smoke ok: core 工具 {len(tools)} 个，cad_project_begin → cad_project_check 通过")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # Windows CI 默认 cp1252
    if len(sys.argv) < 2 or not os.environ.get("CADMCP_LICENSE"):
        raise SystemExit("用法：CADMCP_LICENSE=<授权码> python packaging/smoke_stdio.py <程序> [参数…]")
    with tempfile.TemporaryDirectory() as temp:
        anyio.run(smoke, sys.argv[1:], Path(temp).resolve())
