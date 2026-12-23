"""命令行：cadmcp serve [--stdio|--http HOST:PORT [--token T] [--public-host NAME]...] [--node-config FILE] [--policy FILE] [--workspace DIR]
       cadmcp token  —— 生成 HTTP 访问令牌

也可用环境变量 CADMCP_NODE_CONFIG / CADMCP_POLICY / CADMCP_WORKSPACE / CADMCP_HTTP_TOKEN / CADMCP_PUBLIC_HOST（逗号分隔）。
HTTP 模式监听非本机地址或给了公网域名（隧道/反向代理）时必须带令牌，否则拒绝启动（--no-auth 显式放开，仅限可信内网）。"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from .gateway.service import CadService
from .program import STEP_WORKER
from .textfile import read_user_text


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="cadmcp")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve", help="run the MCP server")
    s.add_argument("--http", metavar="HOST:PORT", help="streamable HTTP (MCP at /mcp, REST at /v1) instead of stdio")
    s.add_argument("--stdio", action="store_true", help="stdio transport (default)")
    s.add_argument("--tool-profile", choices=("full", "core", "drawing"), default="full",
                   help="expose a smaller catalog: core (generic library tools, stdio or HTTP) or drawing (stdio)")
    s.add_argument("--extra-tool", action="append", default=[], metavar="NAME",
                   help="include an additional tool in the drawing profile (repeatable)")
    s.add_argument("--project-pack", action="append", default=[], metavar="NAME",
                   help="mount an installed project pack's library entries and topics (repeatable). "
                        "full/drawing mount every installed pack by default, core mounts none")
    s.add_argument("--step-validator-config", type=Path, help="override the independent STEP validator from policy")
    s.add_argument("--token", help="HTTP access token (or CADMCP_HTTP_TOKEN); clients send Bearer or use /mcp/<token>")
    s.add_argument("--public-host", action="append", default=[], metavar="NAME",
                   help="public host name allowed in the Host header behind a tunnel/reverse proxy (repeatable)")
    s.add_argument("--no-auth", action="store_true", help="allow non-loopback HTTP without a token (trusted LAN only)")
    sub.add_parser("token", help="print a new random HTTP access token")
    sub.add_parser("selftest", help="不需要授权和 CAD 的安装自检：数据文件、模板、STEP、Excel、工具目录")
    sub.add_parser(STEP_WORKER)  # 内部用：程序给自己起的几何检查子进程，不列说明
    ip = sub.add_parser("interface", help="标准接口规范：export 导出快照 / check 检查与已发布快照的兼容性")
    ip.add_argument("action", choices=["export", "check"])
    ip.add_argument("--out", type=Path, default=Path("interface"), help="快照目录（默认 ./interface）")
    adp = sub.add_parser("adapter", help="适配器 SDK：check 对第三方适配器跑契约测试套件")
    adp.add_argument("action", choices=["check"])
    adp.add_argument("adapter", help="入口点名（cadmcp.adapters 组）或 包.模块:类名")
    adp.add_argument("--version", default="", help="传给适配器构造的 CAD 版本")
    adp.add_argument("--option", action="append", default=[], metavar="KEY=VALUE", help="构造参数（可多个，值按 YAML 解析）")
    adp.add_argument("--workdir", type=Path, help="契约测试工作目录（默认临时目录）")
    adp.add_argument("--static", action="store_true", help="只做静态检查（不建模，不需要 CAD 运行）")
    adp.add_argument("--json", action="store_true", help="输出 JSON 报告")
    lp = sub.add_parser("learn", help="学习现有 SolidWorks/Creo 项目：scan → draft → approve")
    lsub = lp.add_subparsers(dest="learn_cmd", required=True)
    ls = lsub.add_parser("scan", help="扫描项目目录（原生文件用真 CAD 只读回读；PDF/DXF/STEP 离线解析），可中断续跑")
    ls.add_argument("roots", nargs="+", type=Path, help="项目目录（可多个）")
    ls.add_argument("--target", action="append", default=[], help="用哪个 CAD 目标读原生文件（node.yaml 里的 id，可多个）")
    ls.add_argument("--only", action="append", default=[], choices=["solidworks", "creo", "pdf", "dxf", "step"],
                    help="只扫这些来源")
    ls.add_argument("--limit", type=int, default=0, help="只扫前 N 个（先试）")
    plate = lsub.add_parser("step-plate", help="从毫米 STEP 单实体直边台阶孔板生成待审规格")
    plate.add_argument("file", type=Path)
    plate.add_argument("--name", required=True, help="独立复核件名称")
    plate.add_argument("--material", required=True, help="仅供试算的材料牌号")
    shoulders = lsub.add_parser("step-shoulders", help="离线量取毫米 STEP 实体的环形台阶、分段孔壁及锐边外台阶")
    shoulders.add_argument("file", type=Path)
    selection = shoulders.add_mutually_exclusive_group()
    selection.add_argument("--all-solids", action="store_true", help="按实体编号分别量测，排除内腔和开放曲面")
    selection.add_argument("--solid", type=int, help="只量测指定的 STEP 实体编号，可配合 --spec")
    shoulders.add_argument("--thread-sites", type=Path, help="按同一实体的孔口坐标、方向和底孔径匹配攻牙证据 JSON")
    shoulders.add_argument("--spec", type=Path, help="与首个 YAML 零件规格逐孔配准，保留所有对称解")
    threads = lsub.add_parser("member-threads", help="通过独立孔组配准单页 PDF，核对机架杆件贯穿螺纹标注")
    threads.add_argument("step", type=Path)
    threads.add_argument("pdf", type=Path)
    threads.add_argument("--depth-tail", type=float, help="复核配准孔组的螺纹深度及末段材料，指定末段长度 mm")
    for key in ("sha256", "definition", "part-no", "side"):
        threads.add_argument("--"+key, required=True)
    for key in ("scale", "landmark", "pilot"):
        threads.add_argument("--"+key, type=float, required=True)
    solids = lsub.add_parser("step-leaf-solids", help="按来源摘要及定义号逐件复核 STEP 局部尺寸与各实体体积")
    solids.add_argument("file", type=Path)
    solids.add_argument("--sha256", required=True)
    solids.add_argument("--members", action="store_true", help="复核沿局部坐标轴的空心直杆候选及侧面加工差异")
    solids.add_argument("--definitions", nargs="+", required=True)
    tree = lsub.add_parser("step-structure", help="按完整实例路径展开 STEP，核查层级和重合位姿")
    tree.add_argument("file", type=Path)
    tree.add_argument("--review-product-bytes", action="store_true", help="隔离核对原始产品字段及 UTF-8、GBK 候选，不认定名称")
    tree.add_argument("--poses", action="store_true", help="解析毫米制装配位姿并核查同位实例")
    tree.add_argument("--native", type=Path, help="原生启用树 JSON，包含范围根")
    tree.add_argument("--aliases", type=Path, help="外发全名到原生全名的 JSON 映射")
    links = lsub.add_parser("verify-part-links", help="只读核实两目录同相对路径的 SW 零件，登记本地哈希证据")
    links.add_argument("project", type=Path)
    links.add_argument("archive", type=Path)
    history = lsub.add_parser("creo-history", help="核对单目录内 Creo 工程图各数字迭代的模型引用变化")
    history.add_argument("directory", type=Path)
    history.add_argument("--model-directory", type=Path, help="另查指定目录中的同名模型，不自动绑定")
    screws = lsub.add_parser("creo-screws", help="按保存的料号与头型筛查螺钉，仅读取本地清单")
    screws.add_argument("size", help="规格标记，例如 M4x8，第二数的含义须另核")
    meta = lsub.add_parser("creo-metadata", help="离线清查 Creo 保存属性，独立于原生回读及工程规则")
    meta.add_argument("roots", nargs="+", type=Path, help="项目目录（多迭代取最新）")
    meta.add_argument("--limit", type=int, default=0, help="本次最多读取的文件数，0 表示不限制")
    lsub.add_parser("draft", help="统计语料，生成 draft.yaml 与 report.md（都不生效）")
    la = lsub.add_parser("approve", help="确认草案条目：默认采用 draft.yaml 中 enabled: true 的条目")
    la.add_argument("--ids", help="逗号分隔的条目 id（只加这些，其他已确认的保留）")
    la.add_argument("--by", default="", help="确认人")
    lr = lsub.add_parser("revoke", help="撤销已确认的条目")
    lr.add_argument("ids", help="逗号分隔的条目 id")
    lsub.add_parser("status", help="查看学习进度")
    for p in lsub.choices.values():
        p.add_argument("--node-config")
        p.add_argument("--policy")
        p.add_argument("--workspace")
        p.add_argument("--learn-dir", help="学习结果目录（默认 node.yaml 的 learn_dir，或工作区旁的 learned/）")
    review = sub.add_parser("turned-review", help="compile or run one SW review in an existing desktop")
    review.add_argument("request", type=Path, help="shaft, hollow insert, bend guide or arc mate request JSON")
    review.add_argument("--workspace", required=True, type=Path)
    review.add_argument("--component", choices=("body", "insert", "design", "bend", "arc-mate", "pivot", "access"), default="body")
    review.add_argument("--execute-existing", action="store_true", help="write new review files in idle SW 2024")
    design = sub.add_parser("design", help="design project status and signed approval")
    dsub = design.add_subparsers(dest="design_cmd", required=True)
    approve = dsub.add_parser("approve", help="sign a gate; requires an interactive terminal")
    approve.add_argument("project")
    approve.add_argument("gate", choices=("requirements", "concept", "drawings"))
    approve.add_argument("--by", required=True, help="签署工程师姓名")
    approve.add_argument("--open", action="store_true", help="drawings 门：用系统默认程序打开图纸")
    approve.add_argument("--details", action="store_true", help="逐条列出假定值（默认只按机构计数）")
    status = dsub.add_parser("status", help="show gates and findings")
    status.add_argument("project")
    for p in (approve, status):
        p.add_argument("--node-config")
        p.add_argument("--policy")
        p.add_argument("--workspace")
        p.add_argument("--design-dir", help="设计项目目录（默认 node.yaml 的 design_dir，或工作区旁的 design/）")
    doctor = sub.add_parser("doctor", help="check targets and configuration")
    doctor.add_argument("--sw-existing", metavar="YEAR", help="probe one running SolidWorks without launching CAD")
    for p in (s, doctor):
        p.add_argument("--node-config")
        p.add_argument("--policy")
        p.add_argument("--workspace")
    a = ap.parse_args(argv)
    if a.cmd == "design":
        return _design(a)
    if a.cmd == "turned-review":
        from .gateway.turned_review import run_review

        result = run_review(a.request, a.workspace, a.component, a.execute_existing)
        print(json.dumps(result, ensure_ascii=False, indent=1))
        return 0 if result["ok"] else 1
    if a.cmd == "doctor" and a.sw_existing is not None:
        from .adapters.solidworks.parallel import probe_existing

        result = probe_existing(a.sw_existing)
        print(json.dumps(result, ensure_ascii=False, indent=1))
        return 0 if result["ok"] else 1
    if a.cmd == STEP_WORKER:
        from .gateway.step_review import worker_main
        return worker_main()
    if a.cmd == "selftest":
        from .selftest import main as selftest
        return selftest()
    if a.cmd == "token":
        from .gateway.http_auth import new_token
        print(new_token())
        return 0
    if a.cmd == "interface":
        from . import interface
        if a.action == "export":
            try:
                print(json.dumps(interface.export(a.out), ensure_ascii=False, indent=1))
            except ValueError as exc:
                print(f"cadmcp interface: {exc}", file=sys.stderr)
                return 2
            return 0
        snapshot = a.out / f"v{interface.INTERFACE_VERSION.split('.')[0]}" / "interface.json"
        breaks = interface.breaking_changes(json.loads(snapshot.read_text(encoding="utf-8")), interface.describe())
        print("\n".join(breaks) or f"与 {snapshot} 兼容")
        return 1 if breaks else 0
    if a.cmd == "adapter":
        return _adapter_check(a)
    token = public_hosts = None
    if a.cmd == "serve":
        if a.extra_tool and a.tool_profile != "drawing":
            ap.error("--extra-tool requires --tool-profile drawing")
        if a.http and a.tool_profile == "drawing":
            ap.error("--tool-profile drawing requires stdio")
    if a.cmd == "serve" and a.http:
        from .gateway.http_auth import needs_token
        token = a.token or os.environ.get("CADMCP_HTTP_TOKEN") or None
        public_hosts = a.public_host + [h.strip() for h in os.environ.get("CADMCP_PUBLIC_HOST", "").split(",") if h.strip()]
        host_ = a.http.rpartition(":")[0] or "127.0.0.1"
        if needs_token(host_, public_hosts) and not token and not a.no_auth:
            print("cadmcp: 对外提供 HTTP 服务（非本机地址或给了 --public-host）必须设置令牌：--token 或 CADMCP_HTTP_TOKEN"
                  "（用 `cadmcp token` 生成）；仅在可信内网可加 --no-auth。", file=sys.stderr)
            return 2
    node_config = a.node_config or os.environ.get("CADMCP_NODE_CONFIG") or None
    policy = a.policy or os.environ.get("CADMCP_POLICY") or None
    workspace = a.workspace or os.environ.get("CADMCP_WORKSPACE") or None
    if a.cmd == "learn":
        return _learn(a, node_config, policy, workspace)
    owner = ("doctor", "")
    if a.cmd == "serve":
        h_, _, p_ = (a.http or "").rpartition(":")
        owner = ("http", f"http://{h_ or '127.0.0.1'}:{p_}/mcp") if a.http else ("stdio", "")
    if a.cmd == "doctor":
        service = CadService.from_config(node_config, policy, workspace, owner=owner)
        print(json.dumps({"python": sys.version.split()[0], "platform": sys.platform,
                          "workspace_root": str(service.policy.workspace_root),
                          "release_root": str(service.policy.release_root),
                          "output_release_roots": [str(p) for p in service.policy.release_roots()[1:]],
                          **service.list_targets()}, ensure_ascii=False, indent=1))
        return 0 if service.targets else 1

    from .gateway.server import serve_on_worker
    from .licensing import require

    require()  # 打包后的程序无有效授权拒绝启动；源码运行不校验

    from . import projects
    from .drawing_info import info_path

    try:
        # core 默认不带任何项目内容；full / drawing 保持原行为，挂载全部已安装包。
        if a.project_pack or a.tool_profile == "core":
            projects.mount(a.project_pack)
    except ValueError as exc:
        ap.error(str(exc))
    focused = None
    if a.tool_profile != "full":
        from .gateway.tool_profile import core_server, drawing_server

        try:
            focused = core_server() if a.tool_profile == "core" else drawing_server(a.extra_tool)
        except ValueError as exc:
            ap.error(str(exc))

    def make_service():
        service = CadService.from_config(node_config, policy, workspace, owner=owner,
                                         on_demand=True)  # 等 SolidWorks 启动要一两分钟，客户端握手会超时
        service.drawing_info_file = info_path()  # 与托盘服务一致：套用桌面程序里设置的图纸信息
        if a.step_validator_config is not None:
            service.policy.step_validator_config = a.step_validator_config.resolve()
        return service

    with serve_on_worker(make_service) as server:
        if a.http:
            import uvicorn

            from .gateway.http_auth import build_http_app
            host, _, port = a.http.rpartition(":")
            host = host or "127.0.0.1"
            # 精简目录只限 MCP；REST 仍提供全部工具。
            app = build_http_app(focused or server, host, token, public_hosts or [], rest_server=server)
            uvicorn.run(app, host=host, port=int(port),
                        access_log=False)  # 访问日志会记下 /mcp/<令牌> 地址：关掉，令牌不落盘
        else:
            (focused or server).run("stdio")
    return 0


def _design(a) -> int:
    """不创建 CadService：审批和查看状态不需要 CAD。"""
    import yaml

    from .design import approval, check
    from .design.store import Project, design_root
    from .errors import CadError
    from .policy import Policy

    for stream in (sys.stdout, sys.stderr):  # GBK 控制台、管道遇到 Ø、³ 等字符时用 ? 代替，不能中断签署
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    node_config = a.node_config or os.environ.get("CADMCP_NODE_CONFIG")
    cfg = yaml.safe_load(read_user_text(node_config)) if node_config else {}
    rules = Policy.load(a.policy or os.environ.get("CADMCP_POLICY") or cfg.get("policy"),
                        a.workspace or os.environ.get("CADMCP_WORKSPACE") or cfg.get("workspace_root"))
    root = Path(a.design_dir).resolve() if a.design_dir else design_root(cfg, rules.workspace_root)
    try:
        project = approval.open_project(root, a.project, getattr(a, "gate", ""))
        if a.design_cmd == "approve":
            result = approval.sign(project, a.gate, a.by, details=a.details, open_files=a.open)
        else:
            findings, derived = check.run(project)
            result = {"ok": True, "project": a.project, "directory": str(project.path),
                      "gates": approval.statuses(project, derived, findings), "findings": findings}
    except CadError as exc:
        print(json.dumps(exc.to_dict(), ensure_ascii=False, indent=1))
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=1))
    return 0


def _learn(a, node_config, policy, workspace) -> int:
    from .learn.scan import scan
    from .learn.store import Learned

    def learned_dir(service=None) -> Path:
        if a.learn_dir:
            return Path(a.learn_dir)
        return service.learned.root if service is not None else CadService.from_config(node_config, policy, workspace,
                                                                                         owner=("learn", "")).learned.root
    if a.learn_cmd == "step-plate":
        from .errors import CadError
        from .learn.step_plate import draft_plate
        try:
            report = draft_plate(a.file, name=a.name, material=a.material)
            print(json.dumps(report, ensure_ascii=False, allow_nan=False))
        except (OSError, ValueError, CadError) as exc:
            print(f"cadmcp learn step-plate: {exc}", file=sys.stderr)
            return 2
        return 0
    if a.learn_cmd == "step-shoulders":
        from .errors import CadError
        from .learn.step_shoulders import review_step_shoulders
        try:
            if a.all_solids and a.thread_sites:
                raise ValueError("thread sites require one solid; select --solid NUMBER")
            if a.all_solids and a.spec:
                raise ValueError("spec registration requires one solid; select --solid NUMBER")
            if a.all_solids or a.solid is not None:
                report = review_step_shoulders(a.file, all_solids=a.all_solids, solid_id=a.solid)
            else:
                report = review_step_shoulders(a.file)
            if a.thread_sites:
                from .learn.step_taps import review_tap_locations
                report["thread_sites"] = review_tap_locations(report, a.thread_sites)
            if a.spec:
                from .learn.shoulder_registration import compare_part_file
                report["registration"] = compare_part_file(report, a.spec)
            print(json.dumps(report, ensure_ascii=False, allow_nan=False))
        except (OSError, ValueError, CadError) as exc:
            print(f"cadmcp learn step-shoulders: {exc}", file=sys.stderr)
            return 2
        return 0
    if a.learn_cmd == "member-threads":
        from .learn.member_threads import review_member_threads
        try:
            result = review_member_threads(a.step, a.pdf, a.sha256, a.definition, a.part_no,
                                           a.side, a.scale, a.landmark, a.pilot, depth_tail=a.depth_tail)
        except (OSError, ImportError, ValueError, RuntimeError) as exc:
            print(f"cadmcp learn member-threads: {exc}", file=sys.stderr)
            return 2
        print(json.dumps(result, ensure_ascii=False, allow_nan=False))
        return 0
    if a.learn_cmd == "step-leaf-solids":
        from .learn.step_leaf import review_leaf_solids
        try:
            result = review_leaf_solids(a.file, a.definitions, a.sha256, members=a.members)
        except (OSError, ImportError, ValueError) as exc:
            print(f"cadmcp learn step-leaf-solids: {exc}", file=sys.stderr)
            return 2
        print(json.dumps(result, ensure_ascii=False, allow_nan=False))
        return 0
    if a.learn_cmd == "step-structure":
        from .learn.step_review import review_step
        try:
            if a.review_product_bytes:
                from .learn.step_structure import review_product_bytes
                if a.poses or a.native or a.aliases:
                    raise ValueError("product byte review cannot be combined with placement or identity checks")
                result = review_product_bytes(a.file)
            else:
                result = review_step(a.file, poses=a.poses, native=a.native, aliases=a.aliases)
        except (OSError, ValueError) as exc:
            print(f"cadmcp learn step-structure: {exc}", file=sys.stderr)
            return 2
        print(json.dumps(result, ensure_ascii=False, allow_nan=False))
        return 0
    if a.learn_cmd == "verify-part-links":
        from .learn.part_links import verify_links
        try:
            print(json.dumps(verify_links(learned_dir() / "corpus", a.project, a.archive), ensure_ascii=False))
        except (OSError, ValueError) as exc:
            print(str(exc), file=sys.stderr)
            return 2
        return 0
    if a.learn_cmd == "creo-history":
        from .learn.creo_history import audit_directory
        try:
            report = audit_directory(a.directory, a.model_directory)
        except (OSError, ValueError) as exc:
            print(str(exc), file=sys.stderr)
            return 2
        print(json.dumps(report, ensure_ascii=False))
        return 0
    if a.learn_cmd == "creo-screws":
        from .learn.creo_screws import screw_candidates
        try:
            report = screw_candidates(learned_dir() / "corpus" / "creo-metadata.jsonl", a.size)
        except (OSError, ValueError) as exc:
            print(str(exc), file=sys.stderr)
            return 2
        print(json.dumps(report, ensure_ascii=False))
        return 0
    if a.learn_cmd == "creo-metadata":
        from .learn.creo_scan import scan_creo_metadata
        if a.limit < 0 or not all(root.is_dir() for root in a.roots):
            print("请提供可读项目目录和非负读取上限", file=sys.stderr)
            return 2
        root = learned_dir() / "corpus"
        stats = scan_creo_metadata(a.roots, root, limit=a.limit)
        print(json.dumps(stats, ensure_ascii=False))
        return 0
    if a.learn_cmd == "scan":
        needs_cad = bool(a.target)
        service = CadService.from_config(node_config if needs_cad else None, policy, workspace, owner=("learn", ""))
        adapters = {}
        for tid in a.target:
            if tid not in service.targets:
                print(f"目标 {tid} 不可用：{service.target_errors.get(tid, '未配置')}", file=sys.stderr)
                return 2
            adapter = service.targets[tid].adapter
            adapters[adapter.cad] = adapter
        root = learned_dir(service)
        stats = scan(a.roots, root / "corpus", adapters, limit=a.limit, kinds=set(a.only) or None)
        print(json.dumps(stats, ensure_ascii=False))
        print(f"下一步：cadmcp learn draft --learn-dir {root}")
        return 0
    store = Learned(learned_dir())
    try:
        if a.learn_cmd == "draft":
            draft = store.make_draft()
            print(f"{draft['records']} 个文件 → {len(draft['items'])} 条草案；看 {store.root / 'report.md'}，"
                  f"在 {store.root / 'draft.yaml'} 勾选 enabled: true 后运行 cadmcp learn approve")
        elif a.learn_cmd == "approve":
            ids = [x.strip() for x in a.ids.split(",") if x.strip()] if a.ids else None
            print(json.dumps(store.approve(ids, a.by), ensure_ascii=False))
        elif a.learn_cmd == "revoke":
            print(json.dumps(store.revoke([x.strip() for x in a.ids.split(",") if x.strip()]), ensure_ascii=False))
        else:
            print(json.dumps(store.status(), ensure_ascii=False, indent=1))
    except ValueError as exc:
        print(f"cadmcp learn: {exc}", file=sys.stderr)
        return 2
    return 0


def _adapter_check(a) -> int:
    import tempfile

    import yaml

    from .errors import CadError
    from .sdk import check_adapter
    from .sdk.plugins import load_adapter, resolve

    options = {}
    for kv in a.option:
        k, _, v = kv.partition("=")
        options[k] = yaml.safe_load(v)
    cfg = {"adapter": a.adapter, "version": a.version, "options": options}

    def factory():
        return load_adapter(cfg)
    factory.__name__ = a.adapter
    try:
        resolve(a.adapter)  # 先确认能加载，加载不了直接报原因
        workdir = a.workdir or Path(tempfile.mkdtemp(prefix="cadmcp-contract-"))
        report = check_adapter(factory, workdir, deep=not a.static)
    except CadError as exc:
        print(f"cadmcp adapter: {exc.message}", file=sys.stderr)
        return 2
    print(json.dumps(report.to_dict(), ensure_ascii=False, indent=1) if a.json else report.text())
    return 0 if report.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

