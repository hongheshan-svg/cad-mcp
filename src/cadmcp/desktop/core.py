"""托盘程序中与界面无关的部分：设置、各客户端接入配置、开机自启、后台 HTTP 服务线程。"""
from __future__ import annotations

import json
import logging
import os
import socket
import subprocess
import sys
import threading
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from ..gateway.http_auth import new_token
from ..licensing import config_dir, is_packaged
from ..program import program_path
from ..textfile import read_user_text

APP_NAME = "CadMCP"
REPO_ROOT = Path(__file__).resolve().parents[3]


# ---------- 设置 ----------
@dataclass
class Settings:
    port: int = 8765
    token: str = field(default_factory=new_token)
    public_host: str = ""          # 经隧道/反向代理对外的域名（ChatGPT 用），空 = 只在本机
    node_config: str = ""          # CAD 节点配置文件（SolidWorks / Creo 等），空 = 模拟目标
    workspace: str = ""            # 工作区目录，空 = 默认 ~/cadmcp
    start_service: bool = True     # 启动程序时自动启动服务
    tool_profile: str = "core"     # 给 AI 客户端的工具目录：core（默认，40 个，其余能力按需检索）或 full（全部）
    autostart: bool = sys.platform == "win32"  # 开机自启：Windows 默认开（客户端都连托盘里的服务）
    # 客户端接入方式：http = 连托盘程序的本机服务（共用一个 CAD 会话，Windows 默认）；
    # stdio = 客户端各自拉起进程（不驱动 CAD 的 macOS / Linux 默认，只出预览）
    client_mode: str = "http" if sys.platform == "win32" else "stdio"
    debug_log: bool = True         # 详细日志：记下 AI 每次调用的参数和结果摘要；调试阶段默认开

    @staticmethod
    def path() -> Path:
        return config_dir() / "settings.json"

    @classmethod
    def load(cls) -> "Settings":
        p = cls.path()
        if p.is_file():
            try:
                return cls._parse(json.loads(read_user_text(p)))
            except (ValueError, TypeError, AttributeError):  # 留下原文件：里面有访问令牌，重新生成后客户端要重新接入
                bad = p.with_name("settings.bad.json")
                os.replace(p, bad)
                logging.getLogger("cadmcp").warning("设置文件读不出来，已改名为 %s 并恢复默认设置；访问令牌已更换，客户端需重新接入", bad)
        s = cls()
        if sys.platform == "win32" and is_packaged():  # 首次运行：沿用安装时“开机自动运行”的勾选
            s.autostart = autostart_registered()
        s.save()
        return s

    @classmethod
    def _parse(cls, data: dict[str, Any]) -> "Settings":
        """类型不对的单个字段用默认值，不连累其他设置。"""
        default = cls()
        return cls(**{k: v for k, v in data.items()
                      if k in cls.__dataclass_fields__ and type(v) is type(getattr(default, k))})

    def save(self) -> None:
        p = self.path()
        p.parent.mkdir(parents=True, exist_ok=True)
        part = p.with_name(f"settings.{os.getpid()}.tmp")
        part.write_text(json.dumps(asdict(self), ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(part, p)


def clean_host(text: str) -> str:
    """对外域名：用户常把整段网址粘进来。"""
    return text.strip().split("://", 1)[-1].split("/", 1)[0].strip()


def log_path() -> Path:
    return config_dir() / "logs" / "cadmcp.log"


# ---------- 程序路径 ----------
def app_executable() -> str:
    """打包后的主程序。Windows 上即使当前是控制台入口 cadmcp-cli.exe，也指向 CadMCP.exe。"""
    exe = program_path()
    main = exe.with_name("CadMCP.exe")
    return str(main if sys.platform == "win32" and main.is_file() else exe)


# ---------- 各客户端接入配置 ----------
def stdio_command(settings: Settings | None = None) -> list[str]:
    """本机客户端启动 cad-mcp 的命令：打包后直接调安装目录里的程序，开发环境用 uv。"""
    if is_packaged():  # 安装目录里的 CadMCP 程序，带参数时走命令行
        cmd = [app_executable(), "serve", "--stdio"]
    else:
        cmd = ["uv", "run", "--project", str(REPO_ROOT), "cadmcp", "serve", "--stdio"]
    if (settings or Settings()).tool_profile == "core":
        cmd += ["--tool-profile", "core"]
    return cmd


def _env(settings: Settings) -> dict[str, str]:
    env = {}
    if settings.node_config:
        env["CADMCP_NODE_CONFIG"] = settings.node_config
    if settings.workspace:
        env["CADMCP_WORKSPACE"] = settings.workspace
    return env


def local_url(settings: Settings) -> str:
    """托盘服务的本机接入地址（令牌在路径里：各客户端都支持，不依赖自定义请求头）。"""
    return f"http://127.0.0.1:{int(settings.port)}/mcp/{settings.token}"


# 同名的不能重复添加：换接入方式或令牌后要先删旧的
_REPLACE = "# 以前接入过的先运行：claude mcp remove cad --scope user\n"


def _http_configs(settings: Settings) -> dict[str, str]:
    url = local_url(settings)
    note = "（连托盘程序里的服务：CadMCP 须在运行、服务已启动；地址含令牌，不要外传）"
    claude = f"# {note}\n{_REPLACE}claude mcp add --transport http --scope user cad {url}"
    codex = (f"# 写进 ~/.codex/config.toml，已有 [mcp_servers.cad] 段就整段替换 {note}\n[mcp_servers.cad]\n"
             f"url = {json.dumps(url)}\nstartup_timeout_sec = 60\ntool_timeout_sec = 900\n")
    antigravity = (f"// 合并到 ~/.gemini/config/mcp_config.json {note}\n"
                   + json.dumps({"mcpServers": {"cad": {"serverUrl": url, "timeoutSeconds": 900}}}, ensure_ascii=False, indent=2))
    return {"Claude Code": claude, "Codex": codex, "Antigravity": antigravity}


def client_configs(settings: Settings) -> dict[str, str]:
    """各客户端的接入配置文本（复制粘贴即用）：按 settings.client_mode 给本机 HTTP 或 stdio 配置。"""
    if settings.client_mode == "http":
        return {**_http_configs(settings), "ChatGPT": _chatgpt_config(settings)}
    cmd = stdio_command(settings)
    env = _env(settings)
    q = lambda a: f'"{a}"' if " " in a else a  # noqa: E731
    claude = _REPLACE + "claude mcp add cad --scope user " + "".join(f"-e {k}={q(v)} " for k, v in env.items()) + \
        "-- " + " ".join(q(a) for a in cmd)
    toml_args = ", ".join(json.dumps(a, ensure_ascii=False) for a in cmd[1:])
    codex = ("# 写进 ~/.codex/config.toml，已有 [mcp_servers.cad] 段就整段替换\n[mcp_servers.cad]\n"
             f"command = {json.dumps(cmd[0], ensure_ascii=False)}\nargs = [{toml_args}]\n"
             + (f"env = {{ {', '.join(f'{k} = {json.dumps(v, ensure_ascii=False)}' for k, v in env.items())} }}\n" if env else "")
             + "startup_timeout_sec = 60\ntool_timeout_sec = 900\n")
    anti = {"command": cmd[0], "args": cmd[1:], **({"env": env} if env else {}), "timeoutSeconds": 900}
    antigravity = "// 合并到 ~/.gemini/config/mcp_config.json\n" + \
        json.dumps({"mcpServers": {"cad": anti}}, ensure_ascii=False, indent=2)
    return {"Claude Code": claude, "Codex": codex, "Antigravity": antigravity, "ChatGPT": _chatgpt_config(settings)}


def _chatgpt_config(settings: Settings) -> str:
    desktop = ("【桌面版，推荐】与 Codex 共用 ~/.codex/config.toml：把“Codex”那段配置写进去，重启 ChatGPT，"
               "在输入框打 /mcp 能看到 cad 即可，不需要域名和隧道。\n"
               "也可在 设置 → MCP servers → Add server 里添加，但工具超时默认只有 60 秒，建模容易超时，"
               "仍要在该文件里写 tool_timeout_sec = 900。\n\n【网页版】")
    if settings.public_host:
        chatgpt = ("ChatGPT → 设置 → 开发者模式 → 新建连接器\n"
                   f"MCP 服务器地址：https://{settings.public_host}/mcp/{settings.token}\n认证：不认证（No authentication）\n"
                   "该地址即密钥，不要外传；需在“设置”页确认服务已启动，并由反向代理/隧道把该域名转到本机 "
                   f"127.0.0.1:{settings.port}。")
    else:
        chatgpt = ("网页版只能连接公网 HTTPS 地址：先用反向代理或 Cloudflare Tunnel 把一个域名转到本机 "
                   f"127.0.0.1:{settings.port}，再在“设置”页填写该域名，这里会生成连接器地址。")
    return desktop + chatgpt


# ---------- 开机自启 ----------
_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"


def autostart_registered() -> bool:
    import winreg  # noqa: PLC0415
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _RUN_KEY) as k:
            winreg.QueryValueEx(k, APP_NAME)
        return True
    except OSError:
        return False


def _launch_command() -> list[str]:
    return [app_executable()] if is_packaged() else [sys.executable, "-m", "cadmcp.desktop"]


def set_autostart(enabled: bool) -> None:
    cmd = _launch_command() + ["--minimized"]
    if sys.platform == "win32":
        import winreg  # noqa: PLC0415
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
            if enabled:
                winreg.SetValueEx(k, APP_NAME, 0, winreg.REG_SZ, subprocess.list2cmdline(cmd))
            else:
                try:
                    winreg.DeleteValue(k, APP_NAME)
                except FileNotFoundError:
                    pass
    elif sys.platform == "darwin":
        p = Path.home() / "Library" / "LaunchAgents" / "com.cadmcp.desktop.plist"
        if enabled:
            args = "".join(f"<string>{a}</string>" for a in cmd)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text('<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
                         '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n<plist version="1.0"><dict>'
                         '<key>Label</key><string>com.cadmcp.desktop</string>'
                         f'<key>ProgramArguments</key><array>{args}</array>'
                         '<key>RunAtLoad</key><true/></dict></plist>\n', encoding="utf-8")
        elif p.exists():
            p.unlink()
    else:
        p = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "autostart" / "cadmcp.desktop"
        if enabled:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("[Desktop Entry]\nType=Application\nName=CadMCP\n"
                         f"Exec={subprocess.list2cmdline(cmd)}\nX-GNOME-Autostart-enabled=true\n", encoding="utf-8")
        elif p.exists():
            p.unlink()


# ---------- 后台 HTTP 服务 ----------
def require_free_port(port: int) -> None:
    """uvicorn 绑定失败只会 sys.exit，界面看不出原因：先试一次。"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        if sys.platform != "win32":  # 重启时旧连接的 TIME_WAIT 不算占用；Windows 上这个选项会允许抢占别人的端口
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind(("127.0.0.1", port))
        except OSError as e:
            raise RuntimeError(f"本机端口 {port} 不能用（可能被其他程序占用）：请在“设置”页换一个端口，"
                               "保存后再启动，并更新各客户端的接入地址") from e


class ServiceThread:
    """在后台线程里跑 cad-mcp Streamable HTTP 服务（带令牌，见 gateway.http_auth）。

    CadService 和 CAD 适配器在 serve_on_worker 的专用线程上创建和调用（COM 要求同一线程），
    与命令行 serve --http 一致；连接 CAD 较慢时也不卡界面。"""

    def __init__(self, settings: Settings):
        self.settings = settings
        self._server: Any = None
        self._thread: threading.Thread | None = None
        self._stopping = False
        self._restart = False
        self.error: str = ""
        self.cad: Any = None  # 运行中的 CadService，只供界面读连接状态

    @property
    def running(self) -> bool:
        return bool(self._alive and not self._stopping and self._server and self._server.started)

    @property
    def _alive(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    @property
    def stopping(self) -> bool:
        """已要求停止，但还有 CAD 调用没返回。"""
        return self._alive and self._stopping

    @property
    def starting(self) -> bool:
        return bool(self._alive and not self._stopping and not (self._server and self._server.started))

    def start(self) -> None:
        if self._alive:
            self._restart = self._stopping  # 旧服务还在收尾：记下来，由 poll 在它结束后启动
            return
        self._restart = False
        import anyio.to_thread
        import uvicorn

        from .. import projects
        from ..drawing_info import info_path
        from ..gateway import cad_owner
        from ..gateway.http_auth import build_http_app
        from ..gateway.server import _run_on_service_thread, serve_on_worker
        from ..gateway.service import CadService
        from ..gateway.tool_profile import core_server
        s = self.settings
        port, token, host = int(s.port), s.token, s.public_host
        node_config, workspace, profile = s.node_config, s.workspace, s.tool_profile
        self.error, self._server, self._stopping, self.cad = "", None, False, None
        drawing_info = info_path()

        def make_service():
            service = CadService.from_config(node_config or None, None, workspace or None,
                                             owner=("tray", f"http://127.0.0.1:{port}/mcp"),
                                             on_demand=True)  # 开机自启时不打开 SolidWorks，AI 首次使用才连接
            service.drawing_info_file = drawing_info
            self.cad = service
            return service

        class Server(uvicorn.Server):
            async def shutdown(self, sockets=None):
                # 先等专用线程上的 CAD 调用跑完，让客户端拿到结果；再限时断开客户端常驻的推送流，不断就停不下来。
                await anyio.to_thread.run_sync(_run_on_service_thread, lambda: None)
                self.config.timeout_graceful_shutdown = 3
                await super().shutdown(sockets)

        def run():
            try:
                require_free_port(port)
                # 与 serve 一致：core 不挂项目包；切回全部工具时恢复
                projects.mount([] if profile == "core" else None)
                with serve_on_worker(make_service) as server:
                    focused = core_server() if profile == "core" else server
                    app = build_http_app(focused, "127.0.0.1", token, [host] if host else [], rest_server=server)
                    cfg = uvicorn.Config(app, host="127.0.0.1", port=port, log_config=None,
                                         access_log=False)  # 访问日志会记下 /mcp/<令牌> 地址：关掉，令牌不落盘
                    self._server = Server(cfg)
                    logging.getLogger("cadmcp").info("服务已启动，端口 %s，工具目录 %s", port, profile)
                    if not self._stopping:
                        self._server.run()
            except BaseException as e:  # noqa: BLE001  端口占用等：记下给界面显示
                self.error = str(e) or type(e).__name__
                logging.getLogger("cadmcp").exception("服务异常退出")
            finally:
                logging.getLogger("cadmcp").info("服务已停止")
                self.cad = None
                # 走到这里 serve_on_worker 已退出：专用线程上的 CAD 调用都返回、COM 引用也已在该线程释放；
                # 停止、启动失败、异常退出都交还占用。
                cad_owner.release()
        self._thread = threading.Thread(target=run, name="cadmcp-http", daemon=True)
        self._thread.start()

    def poll(self) -> None:
        """界面定时调用：停止期间又要求启动的，等旧服务结束后启动。"""
        if self._restart and not self._alive:
            self.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stopping, self._restart = True, False
        from ..gateway.server import request_stop
        request_stop()  # 先拦住排队的调用，再等正在执行的那一个
        if self._server:
            self._server.should_exit = True
        if self._thread:
            self._thread.join(timeout)
            if self._thread.is_alive():  # CAD 调用还没返回：保留引用，避免同时起两个服务
                logging.getLogger("cadmcp").warning(
                    "停止服务超过 %.0f 秒：CAD 调用或 COM 释放尚未完成，CAD 占用未交还", timeout)
                return
        self._thread = None
