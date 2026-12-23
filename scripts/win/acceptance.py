"""真机验收：虚构的“产品 STEP + 工艺表”→ 原生模型 + 图纸 + 发布归档，产出一份可核对的证据文件夹。

走 AI 客户端同样的通用工具（core 目录）。审批门只能由人签，共三次（需求、方案、图纸）：脚本停下来，工程师
在桌面程序“设计审核”页或命令行签完后按回车。步骤见 docs/WINDOWS_INSTALL_TEST.md。
发布前中途退出后，可用同样的参数加 --resume <项目名> 续做：签过且内容没变的门不用重签。

在仓库根目录运行（三种连接方式任选一种）：
  uv run python scripts\\win\\acceptance.py --url http://127.0.0.1:8765/mcp/<令牌>   连正在运行的托盘服务（推荐）
  uv run python scripts\\win\\acceptance.py --exe "C:\\Program Files\\CadMCP\\cadmcp-cli.exe"   安装版，脚本自己启动进程（先在托盘程序点“停止服务”）
  uv run python scripts\\win\\acceptance.py                                        源码
节点配置缺省取安装版的 node.yaml；没有（或给了 --mock）就用模拟目标，只能检查脚本本身，不算真机验收。
退出码：0 通过，1 失败或中断，2 有未决项。
"""
from __future__ import annotations

import argparse
import getpass
import hashlib
import json
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import anyio
import yaml
from mcp import Client, StdioServerParameters

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from cadmcp.desktop import cad_status, workload
from cadmcp.licensing import config_dir
from cadmcp.policy import Policy

EXAMPLE = ROOT / "examples" / "acceptance"
PASS, FAIL, OPEN = "通过", "失败", "未决"
TARGET_FIELDS = ("cad", "version", "revision", "adapter")  # 不记节点名、桌面会话等本机信息


class Stopped(Exception):
    """停在当前步骤：保留工作区和设计项目，写出已有证据。"""


class ToolFailed(Stopped):
    def __init__(self, tool: str, error: dict[str, Any]):
        super().__init__(f"{tool}: {error.get('code', '?')} {error.get('message', '')}")
        self.code = error.get("code")


def _text_body(response):
    """带缩略图的工具只返回文字和图片，没有结构化结果。"""
    try:
        return json.loads(next(c.text for c in response.content if getattr(c, "type", "") == "text"))
    except (StopIteration, ValueError):
        return None


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


def private_names() -> list[str]:
    names = [getpass.getuser(), socket.gethostname(), socket.gethostname().partition(".")[0],
             os.environ.get("COMPUTERNAME", ""), os.environ.get("USERDOMAIN", "")]
    return sorted({n for n in names if len(n) >= 3}, key=len, reverse=True)


def scrubber(roots: dict[str, Path]) -> Callable[[Any], Any]:
    """去掉证据里的绝对路径、用户名和机器名。"""
    known = []
    for label, path in roots.items():
        text = str(path)
        known += [(v, f"<{label}>") for v in {text, text.replace("\\", "/"), text.replace("\\", "\\\\")}]
    known.sort(key=lambda row: len(row[0]), reverse=True)
    # 其余绝对路径只留文件名
    absolute = re.compile(r"(?:[A-Za-z]:[\\/]|\\\\|/(?:Users|home|private|var|tmp|Volumes|opt)/)[^\s\"'<>|，；：）]*")

    def clean(value: Any) -> Any:
        if isinstance(value, dict):
            return {clean(k): clean(v) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [clean(v) for v in value]
        if not isinstance(value, str):
            return value
        for old, label in known:
            value = value.replace(old, label)
        value = re.sub(r"/mcp/[^\s\"'/]+", "/mcp/<令牌>", value)  # --url 的地址含访问令牌
        value = absolute.sub(lambda m: "…/" + re.split(r"[\\/]+", m.group(0).rstrip("\\/"))[-1], value)
        for name in private_names():
            value = re.sub(re.escape(name), "<已隐去>", value, flags=re.IGNORECASE)
        return value

    return clean


def leaks_name(path: Path) -> bool:
    """文件里有没有本机用户名、机器名（只能查未压缩的内容，如 PDF 的文档属性）。"""
    data = path.read_bytes().lower()
    return any(name.lower().encode(enc) in data for name in private_names() for enc in ("utf-8", "utf-16-be", "utf-16-le"))


class Evidence:
    def __init__(self, folder: Path, clean: Callable[[Any], Any]):
        self.folder, self.clean = folder, clean
        folder.mkdir(parents=True, exist_ok=True)
        self.data: dict[str, Any] = {"steps": [], "checks": []}

    def check(self, item: str, result: str, **detail: Any) -> None:
        self.data["checks"].append({"item": item, "result": result, **detail})
        print(f"  [{result}] {item}" + (f"  {detail['note']}" if detail.get("note") else ""), flush=True)

    def compare(self, item: str, expected: Any, actual: Any, *, tol: float, relative: bool = False,
                measured: bool = True) -> None:
        """measured=False：这个值不是 CAD 实测的（如模拟目标的估算），差值照记，结果只能是未决。"""
        if actual is None:
            return self.check(item, OPEN, expected=expected, actual=None, note="CAD 没有返回这个量")
        pairs = list(zip(expected, actual, strict=True)) if isinstance(expected, list) else [(expected, actual)]
        delta = [a - e for e, a in pairs]
        within = all(abs(d) <= (tol * abs(e) if relative else tol) for d, (e, _) in zip(delta, pairs, strict=True))
        result = OPEN if not measured else PASS if within else FAIL
        self.check(item, result, expected=expected, actual=actual,
                   delta=[round(d, 6) for d in delta] if isinstance(expected, list) else round(delta[0], 6),
                   tolerance=f"{tol:g}" + ("（相对）" if relative else ""),
                   **({} if measured else {"note": "不是 CAD 实测值"}))

    def verdict(self) -> str:
        results = {c["result"] for c in self.data["checks"]}
        if self.data.get("stopped") or FAIL in results:
            return FAIL
        return OPEN if OPEN in results or not self.data.get("finished") else PASS

    def write(self) -> None:
        self.data["verdict"] = self.verdict()
        data = self.clean(self.data)
        (self.folder / "evidence.json").write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        lines = [f"结论：{data['verdict']}" + ("" if data.get("real_cad") else "（模拟运行，不算真机验收）"),
                 f"项目：{data.get('project')}    CAD：{data.get('cad', {})}"]
        if data.get("stopped"):
            lines.append(f"停在：{data['stopped']}")
        lines += ["", "步骤（秒）："] + [f"  {s['seconds']:>8.1f}  {s['status']}  {s['step']}" for s in data["steps"]]
        lines += ["", "核对项："] + [
            f"  [{c['result']}] {c['item']}" + (f"  期望 {c['expected']} 实得 {c['actual']}" if "expected" in c else "")
            + (f"  {c['note']}" if c.get("note") else "") for c in data["checks"]]
        (self.folder / "summary.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
        files = sorted(p for p in self.folder.rglob("*") if p.is_file() and p.name != "SHA256SUMS")
        (self.folder / "SHA256SUMS").write_text(
            "".join(f"{sha256(p)}  {p.relative_to(self.folder).as_posix()}\n" for p in files), encoding="utf-8")


class Run:
    def __init__(self, args: argparse.Namespace, pause: Callable[[str], str]):
        self.args, self.pause = args, pause
        run_id = args.resume.removeprefix("Accept") if args.resume else datetime.now().strftime("%Y%m%d%H%M%S")
        self.project = f"Accept{run_id}"
        self.expected = json.loads((EXAMPLE / "expected.json").read_text(encoding="utf-8"))
        self.values = json.loads((EXAMPLE / "project.json").read_text(encoding="utf-8"))
        self.folder = (args.output or Path.home() / "cadmcp" / "acceptance" / run_id).resolve()
        self.folder.mkdir(parents=True, exist_ok=True)

        app_node = config_dir() / "node.yaml"
        node = args.node_config
        if node is None and not args.mock and app_node.is_file() and (args.url or args.exe or sys.platform == "win32"):
            node = app_node
        if node is None:
            if args.url:
                raise SystemExit("--url 需要知道服务用的节点配置：加 --node-config <node.yaml>")
            node = self._mock_node()
        self.node = node.resolve()
        cfg = yaml.safe_load(self.node.read_text(encoding="utf-8")) or {}
        policy = Policy.load(cfg.get("policy"), args.workspace or cfg.get("workspace_root"))
        base = policy.read_allow[0] if policy.read_allow else policy.workspace_root
        self.inputs = base / f"acceptance-{run_id}"

        self.evidence = Evidence(self.folder / "evidence", scrubber({
            "验收目录": self.folder, "工作区": policy.workspace_root, "发布目录": policy.release_root,
            "输入目录": self.inputs, "用户目录": Path.home(), "仓库": ROOT}))
        self.evidence.data.update(
            project=self.project, started=datetime.now(UTC).isoformat(timespec="seconds"),
            os=platform.platform(), connect="url" if args.url else "exe" if args.exe else "source",
            example={p.name: sha256(p) for p in sorted(EXAMPLE.iterdir()) if p.is_file()})
        if args.exe:
            self.evidence.data["program"] = {"name": Path(args.exe).name, "sha256": sha256(Path(args.exe))}
        git = shutil.which("git")
        if git:
            head = subprocess.run([git, "-C", str(ROOT), "rev-parse", "HEAD"], capture_output=True, text=True, check=False)
            self.evidence.data["script_commit"] = head.stdout.strip()

    def _mock_node(self) -> Path:
        (self.folder / "inputs").mkdir(exist_ok=True)
        policy = self.folder / "policy.yaml"
        policy.write_text(yaml.safe_dump({"read_allow": [str(self.folder / "inputs")]}, allow_unicode=True), encoding="utf-8")
        node = self.folder / "node.yaml"
        config = {"node_id": "local", "workspace_root": str(self.folder / "workspaces"), "policy": str(policy),
                  "workers": [{"id": "mock-sw2024", "adapter": "mock", "cad": "solidworks", "version": "2024"}]}
        node.write_text(yaml.safe_dump(config, allow_unicode=True), encoding="utf-8")
        return node

    # ---------- 连接与记录 ----------
    def client(self) -> Client:
        if self.args.url:
            return Client(self.args.url, read_timeout_seconds=self.args.timeout)
        program = [self.args.exe] if self.args.exe else [sys.executable, "-c", "import sys; from cadmcp.cli import main; sys.exit(main())"]
        command = [*program, "serve", "--stdio", "--tool-profile", "core", "--node-config", str(self.node)]
        if self.args.workspace:
            command += ["--workspace", str(self.args.workspace)]
        env = dict(os.environ)
        if not self.args.exe:
            env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(ROOT / "src"), env.get("PYTHONPATH")]))
        return Client(StdioServerParameters(command=command[0], args=command[1:], env=env),
                      read_timeout_seconds=self.args.timeout)

    async def step(self, title: str, client: Client, tool: str, **arguments: Any) -> dict[str, Any]:
        """调一次工具并计时；失败时记下错误并抛出。证据里的返回内容由调用方挑选后补进 data。"""
        print(f"- {title}", flush=True)
        row = {"step": title, "tool": tool, "status": "ok", "seconds": 0.0, "data": {}}
        self.evidence.data["steps"].append(row)
        start = time.monotonic()
        try:
            response = await client.call_tool(tool, arguments)
            body = response.structured_content or _text_body(response)
            if response.is_error or not isinstance(body, dict) or not body.get("ok"):
                error = body.get("error") if isinstance(body, dict) else None
                raise ToolFailed(tool, error or {"message": str(response.content)[:2000]})
        except Exception as exc:
            row["status"] = "failed"
            row["data"] = {"error": str(exc)[:2000]}
            raise
        finally:
            row["seconds"] = round(time.monotonic() - start, 1)
            self.evidence.write()
        return body

    def keep(self, data: dict[str, Any]) -> None:
        self.evidence.data["steps"][-1]["data"] = data
        self.evidence.write()

    def ask(self, message: str) -> None:
        try:
            answer = self.pause(message)
        except (EOFError, KeyboardInterrupt):
            raise Stopped("等待人工操作时没有可用的终端输入或被中断") from None
        if answer.strip().lower() == "q":
            raise Stopped("操作者选择退出")

    def approve_command(self, gate: str) -> str:
        program = f'& "{self.args.exe}"' if self.args.exe else "uv run cadmcp"
        extra = f' --workspace "{self.args.workspace}"' if self.args.workspace else ""
        return f'{program} design approve {self.project} {gate} --by <你的姓名> --node-config "{self.node}"{extra}' + (" --open" if gate == "drawings" else "")

    async def signed(self, client: Client, gate: str) -> None:
        """停下来等工程师签署。脚本不签，也没有跳过的参数。"""
        label = {"requirements": "需求", "concept": "方案", "drawings": "图纸"}[gate]
        where = "打开审查 → 打开图纸逐张看 → 逐条作答 → 签署" if gate == "drawings" else "打开审查 → 逐条作答 → 签署"
        waited = time.monotonic()
        asked = bool(self.args.resume)  # 续做时先查一次：签过且内容没变的门不用重签
        while True:
            if asked:
                state = await self.step(f"核对 {label} 门签署状态", client, "cad_project_get", project=self.project)
                got = state["gates"][gate]
                self.keep({"gate": gate, "status": got["status"], "waited_s": round(time.monotonic() - waited, 1)})
                if got["status"] == "valid":
                    return
                why = "还没有签" if got["status"] == "unsigned" else "签过但已失效，变化的对象：" + "、".join(got.get("changed", []))
                print(f"  {label}门{why}，不能继续", flush=True)
            self.ask(f"\n需要工程师本人签署{label}门（项目 {self.project}）。二选一：\n"
                     f"  桌面程序“设计审核”页 → 点该项目的“{label}”那一格 → {where}\n"
                     f"  另开一个终端：{self.approve_command(gate)}\n"
                     "签完按回车继续（输入 q 退出）：")
            asked = True

    async def sign_drawings(self, client: Client) -> None:
        """生成签审包，停下来请工程师签图纸门。"""
        review = await self.step("生成图纸签审包", client, "cad_prepare_review")
        packages = review.get("signoff") or []
        self.keep({"signoff": [{k: p.get(k) for k in ("project", "required", "problems", "error")} for p in packages]})
        problems = [str(x) for p in packages for x in (p.get("problems") or [p.get("error")]) if x]
        if problems or [p.get("project") for p in packages] != [self.project]:
            raise Stopped("签审包不完整，不能请工程师签署：" + ("；".join(problems[:5]) or "没有生成本项目的签审包"))
        await self.signed(client, "drawings")

    # ---------- 主流程 ----------
    async def design(self, client: Client) -> None:
        ev, project = self.evidence, self.project
        info = getattr(client, "server_info", None)
        ev.data["cadmcp_version"] = getattr(info, "version", None)
        self.inputs.mkdir(parents=True, exist_ok=True)
        if self.args.resume:
            got = await self.step("续做：读回产品和工艺文件", client, "cad_project_get", project=project, part="inputs")
            rows = got["value"]["files"]
        else:
            files = [{"path": str(shutil.copy2(EXAMPLE / name, self.inputs / name))}
                     for name in ("product.step", "process.xlsx")]
            begun = await self.step("读产品和工艺文件", client, "cad_project_begin", project=project, files=files)
            rows = begun["files"]
        self.keep({"files": [{k: r[k] for k in ("id", "role", "read_status", "reason")} for r in rows]})
        for row, name in zip(rows, ("产品 STEP", "工艺表"), strict=True):
            ev.check(f"{name}读取完整", PASS if row["read_status"] == "read" else FAIL,
                     note=row["reason"] or None)
        product, facts = self.expected["product"], rows[0]["facts"]
        ev.compare("产品实体数", product["solids"], facts.get("solids"), tol=0)
        ev.compare("产品包络 mm", product["bbox_mm"], facts.get("bbox_mm"), tol=self.expected["tolerance"]["bbox_mm"])
        ev.compare("产品体积 mm3", product["volume_mm3"], facts.get("volume_mm3"),
                   tol=self.expected["tolerance"]["volume_rel"], relative=True)

        submitted = set()  # 续做时已提交的对象不重交：签署绑定的就是项目里现有的内容
        if self.args.resume:
            submitted = set((await self.step("续做：读项目状态", client, "cad_project_get", project=project))["objects"])

        async def put(kind: str, title: str) -> None:
            if kind not in submitted:
                await self.step(title, client, "cad_project_put", project=project, kind=kind, value=self.values[kind])

        await put("requirements", "提交需求")
        await self.signed(client, "requirements")
        await put("stations", "提交工位划分")
        await put("concept", "提交方案")
        checked = await self.step("项目检查", client, "cad_project_check", project=project)
        errors = [f"{f['path']}：{f['message']}" for f in checked["findings"] if f["level"] == "error"]
        self.keep({"passed": checked["passed"], "errors": errors})
        if errors:
            raise Stopped("项目检查有错误：" + "；".join(errors[:5]))
        await self.signed(client, "concept")

        expanded = await self.step("展开正式规格", client, "cad_project_expand", project=project)
        steps = [s for request in expanded["requests"] for s in request["steps"]]
        # 续做时脚本从头重建，不接上次没提交的会话
        arguments = {"project": project, "existing": "new"} | ({"target": self.args.target} if self.args.target else {})
        change = await self.step("开变更会话", client, "cad_change_begin", **arguments)
        target = {k: change["target"].get(k) for k in TARGET_FIELDS}
        ev.data["cad"] = target
        ev.data["real_cad"] = target["adapter"] != "mock"
        self.keep({"target": target})
        print(f"  CAD：{target}", flush=True)

        drawings, assemblies = [], []
        for spec in steps:
            kind = spec["spec"]["kind"]
            name = spec["spec"].get("name") or spec["spec"].get("model")
            built = await self.step(f"建{ {'part': '零件', 'assembly': '装配', 'drawing': '图纸'}[kind] } {name}", client,
                                    "cad_build_checked",
                                    request={"change_id": change["change_id"], "dry_run": False, "steps": [spec]})
            row = built["steps"][0]
            self.keep({k: row[k] for k in ("name", "kind", "regen", "warning_rules", "readback", "sheet", "dimensions",
                                           "pdf_pages") if k in row})
            if kind == "drawing":
                drawings.append(row["name"])
                continue
            if kind == "assembly":
                assemblies.append(row["name"])
            # 装配建模时平台只回读包络；装配质量在重开后读
            self.geometry(row["name"], kind, row.get("readback") or {}, (row.get("readback") or {}).get("source") == "cad",
                          "建模", keys=("volume_mm3", "mass_kg", "bbox_mm") if kind == "part" else ("bbox_mm",))
        ev.check("图纸张数", PASS if len(drawings) == self.expected["drawings"] else FAIL,
                 expected=self.expected["drawings"], actual=len(drawings))

        for name in assemblies:
            found = await self.step(f"干涉检查 {name}", client, "cad_check_interference", name=name)
            method, count = found["method"], found["count"]
            self.keep({"method": method, "count": count, "interferences": found["interferences"][:20]})
            exact = method == "exact"
            result = OPEN if not exact else PASS if count == self.expected["assembly"]["interferences"] else FAIL
            ev.check(f"{name} 干涉", result, expected=self.expected["assembly"]["interferences"], actual=count,
                     note=None if exact else f"不是 CAD 实体干涉结果：{method}")
            require_no_interference(name, found)

        validated = await self.step("设计规则与出图检查", client, "cad_validate")
        self.keep({"gates": validated["gates"], "findings": [
            {"model": m["name"], **{k: f.get(k) for k in ("rule", "severity", "message")}}
            for m in validated["models"] for f in m["findings"] if f.get("severity") in ("error", "warning")]})
        ev.check("提交门禁", PASS if all(validated["gates"].values()) else FAIL, gates=validated["gates"])
        await self.verify_drawings(client, drawings, "发布前")

        await self.sign_drawings(client)

        revision = self.expected["release"]["revision"]
        committed = await self.step("发布归档", client, "cad_change_commit", revision=revision, description="真机验收")
        self.drawings, self.published = drawings, committed["published_files"]
        self.released = Path(committed["release"])
        signoff = (committed.get("drawing_signoff") or {}).get("status")  # 不记签署人
        ev.check("图纸签署门", PASS if signoff == "signed" else FAIL, note=None if signoff == "signed" else f"发布记录为 {signoff}")
        self.release(self.released, committed)

    def geometry(self, name: str, kind: str, got: dict[str, Any], measured: bool, when: str,
                 keys: tuple[str, ...]) -> None:
        want = self.expected["parts"].get(name) if kind == "part" else self.expected["assembly"]
        if want is None:
            self.evidence.check(f"{when}：{name} 有计算值", FAIL, note="expected.json 里没有这个模型")
            return
        tolerance = self.expected["tolerance"]
        for key, label, tol, relative in (("volume_mm3", "体积 mm3", tolerance["volume_rel"], True),
                                          ("mass_kg", "质量 kg", tolerance["mass_rel"], True),
                                          ("bbox_mm", "包络 mm", tolerance["bbox_mm"], False)):
            if key in keys and key in want:
                actual = got.get(key)
                self.evidence.compare(f"{when}：{name} {label}", want[key], list(actual) if key == "bbox_mm" and actual else actual,
                                      tol=tol, relative=relative, measured=measured)

    async def verify_drawings(self, client: Client, drawings: list[str], when: str) -> None:
        for name in drawings:
            try:
                got = await self.step(f"{when}复核图纸 {name}", client, "cad_verify_drawing", name=name)
            except ToolFailed as exc:
                self.evidence.check(f"{when}：{name} 原生图纸复核",
                                    OPEN if exc.code == "CAPABILITY_UNSUPPORTED" else FAIL, note=str(exc)[:300])
                continue
            self.keep({k: v for k, v in got.items() if k in ("layout", "dimensions", "native_sha256")})
            self.evidence.check(f"{when}：{name} 原生图纸复核", PASS)

    def release(self, release: Path, committed: dict[str, Any]) -> None:
        ev = self.evidence
        files = {p.relative_to(release).as_posix(): sha256(p) for p in sorted(release.rglob("*")) if p.is_file()}
        ev.data["release"] = {"revision": self.expected["release"]["revision"], "files": files}
        self.keep({"published_files": committed["published_files"]})
        real = ev.data.get("real_cad")
        pdfs = committed.get("published_pdfs") or {}
        if len(pdfs) != self.expected["drawings"]:
            ev.check("图纸 PDF 齐全", FAIL if real else OPEN, expected=self.expected["drawings"], actual=len(pdfs),
                     note=None if real else "模拟目标不出 PDF")
        else:
            ev.check("图纸 PDF 齐全", PASS)
        out = ev.folder / "drawings"
        for relative in pdfs.values():
            source = release / relative
            if leaks_name(source):
                ev.check(f"PDF {source.name} 不含本机信息", OPEN, note="PDF 里有用户名或机器名，没有放进证据文件夹")
                continue
            out.mkdir(exist_ok=True)
            shutil.copy2(source, out / source.name)

        releases, _ = workload.scan(release.parent.parent)
        mine = [r for r in releases if r.project == self.project]
        counted = {k: sum(r.new[k] for r in mine) for k in workload.KINDS}
        want = self.expected["release"]["new"]
        ev.check("工作量统计（本项目新做零件/装配/图纸）", PASS if counted == want and len(mine) == 1 else FAIL,
                 expected=want, actual=counted, releases=len(mine), simulated=any(r.simulated for r in mine))

    async def reopen(self, client: Client) -> None:
        arguments = {"project": self.project, "base_revision": self.expected["release"]["revision"]}
        if self.args.target:
            arguments["target"] = self.args.target
        try:
            restored = await self.step("从发布版重新打开", client, "cad_change_begin", **arguments)
        except ToolFailed as exc:
            if self.evidence.data.get("real_cad"):
                raise
            # 模拟目标的发布版没有原生引用记录，恢复不了：把发布的文件复制进新会话读回，只为检查脚本本身
            self.evidence.check("从发布版恢复模型和图纸", OPEN, note=str(exc)[:300])
            del arguments["base_revision"]
            sources = [str(self.released / f) for f in self.published.values()]
            await self.step("复制发布文件重新打开", client, "cad_change_begin", sources=sources, **arguments)
            restored = None
        else:
            self.keep({"restored_models": restored.get("restored_models"),
                       "drawing_prints_verified": sorted(restored.get("restored_drawing_print_verifications") or {})})
            self.evidence.check("从发布版恢复模型和图纸", PASS)
        for name, relative in self.published.items():
            if name in self.drawings:
                continue
            got = await self.step(f"读回 {name}", client, "cad_doc_read", file=relative)
            doc = got["document"]
            self.keep({k: doc.get(k) for k in ("kind", "material", "mass_kg", "bbox_mm")})
            kind = "assembly" if name == self.expected["assembly"]["name"] else "part"
            self.geometry(name, kind, doc, bool(self.evidence.data.get("real_cad")), "重开后",
                          keys=("mass_kg", "bbox_mm") if kind == "part" else ("mass_kg",))
        if restored is not None:
            await self.verify_drawings(client, self.drawings, "重开后")

    async def run(self) -> str:
        ev = self.evidence
        try:
            async with self.client() as client:
                await self.design(client)
            real = bool(ev.data.get("real_cad"))
            if self.args.url:
                self.ask("\n检查重开：在 CadMCP“状态”页点“停止服务”，保存提示选否并退出 SolidWorks，再点“启动服务”。完成后按回车：")
            elif real:
                self.ask("\n检查重开：请退出 SolidWorks（任务管理器里没有 SLDWORKS.exe）后按回车：")
            if real:
                processes = cad_status.running_processes() if ev.data["cad"]["cad"] == "solidworks" else None
                closed = None if processes is None else "sldworks.exe" not in processes
                ev.check("重开前 CAD 已退出", OPEN if closed is None else PASS if closed else FAIL,
                         note="脚本无法确认，请人工核对" if closed is None else None)
            async with self.client() as client:
                await self.reopen(client)
            ev.data["finished"] = True
        except BaseException as exc:  # noqa: BLE001  包括连接断开时的异常组和 Ctrl+C：都要留下证据
            failed = [s["step"] for s in ev.data["steps"] if s["status"] == "failed"]
            ev.data["stopped"] = f"{failed[-1]}：" if failed else ""
            ev.data["stopped"] += str(_leaf(exc))[:2000] or type(_leaf(exc)).__name__
        ev.data["ended"] = datetime.now(UTC).isoformat(timespec="seconds")
        ev.write()
        print(f"\n结论：{ev.data['verdict']}" + ("" if ev.data.get("real_cad") else "（模拟运行，不算真机验收）"))
        if ev.data.get("stopped"):
            print(f"停在：{ev.data['stopped']}\n现场保留：设计项目 {self.project}、工作区和 CAD 窗口都没有清理。")
            if any(s["tool"] == "cad_project_begin" and s["status"] == "ok" for s in ev.data["steps"]) and not ev.data.get("release") \
                    or self.args.resume and not ev.data.get("release"):
                print(f"处理完后可续做：命令和参数照旧，末尾加 --resume {self.project}")
        print(f"证据文件夹：{ev.folder}")
        return ev.data["verdict"]


def require_no_interference(name: str, found: dict[str, Any]) -> None:
    """虚构例子按设计没有任何重叠：出现重叠就停下来改模型，脚本不替它写豁免原因。"""
    hits = (found.get("release_record") or {}).get("hits") or []
    if hits:
        raise Stopped(f"{name} 有 {len(hits)} 项实体干涉：" + "；".join(
            " 与 ".join(h["components"]) + f" 重叠 {h.get('volume_mm3')} mm3" for h in hits[:5]))


def _leaf(exc: BaseException) -> BaseException:
    while isinstance(exc, BaseExceptionGroup):
        exc = exc.exceptions[0]
    return exc


def bypass_proxy() -> None:
    """服务就在本机。系统或环境里设了代理时，127.0.0.1 也会被送去代理而连不上。"""
    for key in ("NO_PROXY", "no_proxy"):
        hosts = [h for h in os.environ.get(key, "").split(",") if h.strip()]
        os.environ[key] = ",".join(dict.fromkeys([*hosts, "127.0.0.1", "localhost"]))


def parse(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    how = ap.add_mutually_exclusive_group()
    how.add_argument("--url", help="正在运行的 HTTP 服务地址（含令牌，不会写进证据）")
    how.add_argument("--exe", help="安装版的 cadmcp-cli.exe")
    ap.add_argument("--node-config", type=Path, help="节点配置；缺省为安装版的 node.yaml")
    ap.add_argument("--workspace", type=Path, help="覆盖节点配置里的工作区（桌面程序“设置”页填过工作区时要给）")
    ap.add_argument("--mock", action="store_true", help="用模拟目标（只检查脚本本身）")
    ap.add_argument("--target", help="节点配置里有多个目标时指定")
    ap.add_argument("--output", type=Path, help="本次验收目录；缺省 ~/cadmcp/acceptance/<时间>")
    ap.add_argument("--resume", metavar="项目名", help="续做发布前中途退出的那次验收（Accept 加 14 位时间）")
    ap.add_argument("--timeout", type=float, default=1800, help="单次工具调用超时秒数")
    args = ap.parse_args(argv)
    if args.resume and not re.fullmatch(r"Accept\d{14}", args.resume):
        ap.error("--resume 要给上次打印的项目名，形如 Accept20260101120000")
    return args


def main(argv: list[str] | None = None, pause: Callable[[str], str] = input) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    bypass_proxy()
    run = Run(parse(argv), pause)
    return {PASS: 0, FAIL: 1, OPEN: 2}[anyio.run(run.run)]


if __name__ == "__main__":
    raise SystemExit(main())
