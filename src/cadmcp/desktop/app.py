"""CadMCP 桌面托盘程序（PySide6）。

- 主窗口左侧导航：首页 / 设计审核 / 工作量 / 图纸信息 / 客户端接入 / 日志 / 设置 / 授权；点关闭只隐藏到托盘（Windows 右下角、macOS 菜单栏、Linux 托盘），
  托盘菜单“退出”才真正退出。
- 单实例：再次启动时唤出已运行的窗口。
- 带命令行参数（serve / doctor / token / design / selftest）时不起界面，直接走 cadmcp 命令行——客户端用同一个程序
  以 stdio 启动服务。"""
from __future__ import annotations

import logging
import logging.handlers
import os
import sys
import threading
import time

from .. import licensing
from ..program import STEP_WORKER
from . import provision
from .core import APP_NAME, ServiceThread, Settings, clean_host, client_configs, log_path, program_path, set_autostart

CLI_COMMANDS = {"serve", "doctor", "token", "selftest", "design", STEP_WORKER}


def set_debug_log(on: bool) -> None:
    """详细日志只对本程序自己的记录生效；第三方库保持 INFO，它们的调试信息可能带出令牌。"""
    logging.getLogger("cadmcp").setLevel(logging.DEBUG if on else logging.INFO)


def _setup_logging(name: str = "cadmcp.log", debug: bool = True) -> None:
    p = log_path().with_name(name)
    p.parent.mkdir(parents=True, exist_ok=True)
    h = logging.handlers.RotatingFileHandler(p, maxBytes=10_000_000, backupCount=5, encoding="utf-8")
    h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.addHandler(h)
    root.setLevel(logging.INFO)
    set_debug_log(debug)
    log = logging.getLogger("cadmcp")
    sys.excepthook = lambda *exc: log.critical("程序出错", exc_info=exc)
    threading.excepthook = lambda a: log.critical(
        "后台线程 %s 出错", a.thread.name if a.thread else "?", exc_info=(a.exc_type, a.exc_value, a.exc_traceback))


def _icon():
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QBrush, QColor, QFont, QIcon, QPainter, QPen, QPixmap
    pm = QPixmap(64, 64)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setBrush(QBrush(QColor("#1f5fa8")))
    p.setPen(QPen(QColor("#ffffff"), 3))
    p.drawRoundedRect(4, 4, 56, 56, 12, 12)
    f = QFont()
    f.setBold(True)
    f.setPixelSize(26)
    p.setFont(f)
    p.drawText(pm.rect(), Qt.AlignmentFlag.AlignCenter, "CM")
    p.end()
    return QIcon(pm)


def _reopen_unelevated() -> bool:
    """以管理员权限打开时，经资源管理器换成普通权限重开：否则和普通权限的 SolidWorks 互相看不见，连不上。
    返回 True 表示已另开，本进程应退出。勾了“以管理员身份运行”时重开后仍是管理员，一分钟内不再重复。"""
    if sys.platform != "win32" or not licensing.is_packaged():
        return False
    import subprocess

    from ..win_processes import elevated_by_uac

    log = logging.getLogger("cadmcp")
    try:
        if not elevated_by_uac():
            return False
        mark = log_path().with_name("reopen-unelevated")
        if mark.is_file() and abs(time.time() - mark.stat().st_mtime) < 60:
            log.warning("CadMCP 仍是管理员权限，可能连不上 SolidWorks。请在程序图标的“属性 → 兼容性”里取消“以管理员身份运行此程序”")
            return False
        mark.parent.mkdir(parents=True, exist_ok=True)
        mark.write_text("", encoding="utf-8")
        subprocess.Popen([os.path.join(os.environ["SystemRoot"], "explorer.exe"), str(program_path())])
    except (OSError, KeyError):
        log.exception("换成普通权限重开失败，继续以管理员权限运行")
        return False
    log.info("CadMCP 以管理员权限打开，已换成普通权限重开")
    return True


def _build_window(settings: Settings, service: ServiceThread, app):
    """把各页装进主窗口并接好线；返回 (窗口, 部件字典)。"""
    from .. import __version__
    from .pages_access import ClientsPage, LicensePage
    from .pages_home import HomePage
    from .pages_log import LogPage
    from .pages_settings import SettingsPage
    from .review import projects_root
    from .ui import DrawingInfoPage, MainWindow, ReviewPage, Shell, WorkloadPage
    from .widgets import button
    from .workload import release_projects, release_root

    home = HomePage(settings)
    review_page = ReviewPage(lambda: projects_root(settings.node_config, settings.workspace))
    workload_page = WorkloadPage(lambda: release_root(settings.node_config, settings.workspace),
                                 projects=lambda: release_projects(settings.node_config, settings.workspace))
    parts = {
        "home": home, "review": review_page, "workload": workload_page, "drawing": DrawingInfoPage(),
        "clients": ClientsPage(settings), "logs": LogPage(settings),
        "settings": SettingsPage(settings, service_busy=lambda: service.running or service.starting),
        "license": LicensePage(licensing.machine_code(), licensing.activate),
    }
    titles = {"home": "首页", "review": "设计审核", "workload": "工作量", "drawing": "图纸信息",
              "clients": "客户端接入", "logs": "日志", "settings": "设置", "license": "授权"}
    b_quit = button("退出 CadMCP", "quiet")
    shell = Shell([(key, titles[key], page) for key, page in parts.items()], footer=[b_quit])
    win = MainWindow()
    win.setWindowTitle(f"CadMCP {__version__}")
    win.setCentralWidget(shell)
    win.setMinimumSize(820, 560)
    screen = app.primaryScreen().availableGeometry()
    win.resize(min(1000, screen.width()), min(720, screen.height() - 40))
    parts.update(shell=shell, quit=b_quit)
    return win, parts


def _license_status():
    return licensing.current() if licensing.is_packaged() else licensing.LicenseStatus(True, "开发环境（不校验授权）")


def run_gui(argv: list[str]) -> int:
    from PySide6.QtCore import QTimer
    from PySide6.QtGui import QAction
    from PySide6.QtNetwork import QLocalServer, QLocalSocket
    from PySide6.QtWidgets import QApplication, QMenu, QMessageBox, QSystemTrayIcon

    from . import theme
    from .overview import Situation, pending_count
    from .review import Pending, projects_root

    app = QApplication(argv)
    app.setApplicationName(APP_NAME)
    app.setQuitOnLastWindowClosed(False)  # 关窗口不退出：常驻托盘
    theme.apply(app)

    sock_name = f"{APP_NAME}-single-instance"
    probe = QLocalSocket()
    probe.connectToServer(sock_name)
    if probe.waitForConnected(300):  # 已有实例在跑：让它显示窗口后退出
        probe.write(b"show")
        probe.flush()
        probe.waitForBytesWritten(300)
        return 0
    QLocalServer.removeServer(sock_name)
    single = QLocalServer()
    single.listen(sock_name)

    _setup_logging()
    from .. import __version__

    logging.getLogger("cadmcp").info("CadMCP %s 启动", __version__)
    if _reopen_unelevated():
        single.close()  # 先让出“只开一个”的登记，新开的才不会以为已有实例
        return 0
    settings = Settings.load()
    set_debug_log(settings.debug_log)
    if licensing.is_packaged():
        try:
            provision.ensure_config(settings)
        except Exception:  # noqa: BLE001  配置写坏了也要能打开界面
            logging.getLogger("cadmcp").exception("读取或生成节点配置失败")
    from .diagnostics import environment

    logging.getLogger("cadmcp").info("运行环境 %s", environment(settings))
    service = ServiceThread(settings)
    icon = _icon()
    app.setWindowIcon(icon)
    win, parts = _build_window(settings, service, app)
    shell, home, review_page = parts["shell"], parts["home"], parts["review"]
    settings_page, clients_page, license_page = parts["settings"], parts["clients"], parts["license"]
    unsupported = (licensing.is_packaged() and not provision.detect_solidworks()
                   and bool(provision.unsupported_solidworks()))

    # --- 托盘 ---
    tray = QSystemTrayIcon(icon)
    menu = QMenu()
    a_show, a_start, a_stop, a_quit = QAction("打开主界面"), QAction("启动服务"), QAction("停止服务"), QAction("退出")
    for a in (a_show, a_start, a_stop):
        menu.addAction(a)
    menu.addSeparator()
    menu.addAction(a_quit)
    tray.setContextMenu(menu)
    tray.setToolTip("CadMCP")
    tray.show()

    win.tray = tray

    def show_window():
        win.bring_up()

    # --- 设计审核 ---
    seen = Pending(licensing.config_dir() / "review-seen.json")
    notified: dict[str, tuple[str, str]] = {}

    def on_overview(rows):
        count = pending_count(rows)
        shell.set_badge("review", str(count) if count else "")
        home.set_pending(count)
        if found := seen.new(rows):
            notified["target"] = found[0]
            names = "、".join(dict.fromkeys(name for name, _ in found))
            tray.showMessage("CadMCP：有待审核签署的设计项目", f"{names}（点击打开“设计审核”页）",
                             QSystemTrayIcon.MessageIcon.Information, 10000)

    review_page.on_overview = on_overview

    def open_review_page():
        show_window()
        if target := notified.pop("target", None):  # “仍在后台运行”的提示点了只打开窗口
            shell.go("review")
            review_page.select(*target)

    signature = {"value": None}

    def watch_projects():  # 项目文件没变就不重新检查（检查要展开模板，较慢）
        try:
            root = projects_root(settings.node_config, settings.workspace)
            now = (str(root), sorted((str(p), p.stat().st_mtime_ns) for p in root.glob("*/*.json")))
        except Exception:  # noqa: BLE001  配置写坏等：审核页刷新时会显示原因
            now = ("error",)
        if now != signature["value"]:
            signature["value"] = now
            review_page.refresh()

    def refresh():
        service.poll()
        lic = _license_status()
        license_page.show_license(lic)
        state = ("running" if service.running else "stopping" if service.stopping else
                 "starting" if service.starting else "stopped")
        busy = state in ("running", "starting")
        a_start.setEnabled(not busy)
        a_stop.setEnabled(busy)
        connected = home.cad_card.show_status(service.cad if service.running else None)
        home.update_activity()
        situation = Situation(service=state, error=service.error, licensed=lic.valid, license_reason=lic.reason,
                              cad=tuple(home.cad_card.rows), unsupported_sw=unsupported, busy=home.busy,
                              called=home.called, http=settings.client_mode == "http")
        address = f"本机地址：127.0.0.1:{settings.port}"
        if settings.public_host:
            address += f"；对外域名：{settings.public_host}"
        home.show_state(situation, lic.summary(), address)
        tray.setToolTip("CadMCP — " + (f"服务运行中，{connected}" if service.running else "服务已停止"))

    def start_service():
        lic = licensing.current()
        if licensing.is_packaged() and not lic.valid:
            show_window()
            shell.go("license")
            license_page.say(f"服务没有启动：{lic.reason}")
            return
        service.start()
        QTimer.singleShot(1500, refresh)
        refresh()

    def stop_service():
        service.stop(0.3)  # 有 CAD 调用在跑时不卡界面，状态显示“正在停止”
        refresh()

    def restart_service():
        stop_service()
        start_service()

    def saved(restart: bool):
        set_debug_log(settings.debug_log)  # 详细日志立即生效，不用重启服务
        clients_page.refresh()
        if restart:
            restart_service()
        home.refresh_folders()
        refresh()

    def activated():
        if settings.start_service and not service.running:
            start_service()
        refresh()

    def quit_app():
        service.stop()
        force = service.stopping
        if force and QMessageBox.question(
                win, "CadMCP", "SolidWorks 等 CAD 操作还没结束。\n\n选“是”：现在强制退出，这一步可能做到一半。\n"
                "选“否”：先不退出，等它做完再退出。") != QMessageBox.StandardButton.Yes:
            refresh()
            return
        win.quitting = True
        tray.hide()
        if force:  # CAD 调用占着工作线程，正常退出会一直等它，留下看不见的进程
            logging.shutdown()
            os._exit(0)
        app.quit()

    def on_tray(reason):
        if reason in (QSystemTrayIcon.ActivationReason.Trigger, QSystemTrayIcon.ActivationReason.DoubleClick) \
                and sys.platform != "darwin":  # macOS 单击即弹菜单
            show_window()

    def on_peer():  # 再次启动程序：唤出这个已运行的窗口
        if single.nextPendingConnection():
            show_window()

    def on_action(key: str):
        if key == "start":
            start_service()
        elif key == "stop":
            stop_service()
        elif key == "restart":
            restart_service()
        else:
            shell.go(key)

    home.action.connect(on_action)
    clients_page.command_missing.connect(home.set_command_missing)
    clients_page.upgrade_commands()  # 后台更新已经装过的 /cad 命令；没装过的不擅自装
    settings_page.on_saved = saved
    settings_page.dirty_changed.connect(lambda dirty: shell.set_badge("settings", "•" if dirty else ""))
    license_page.on_activated = activated
    a_show.triggered.connect(show_window)
    a_start.triggered.connect(start_service)
    a_stop.triggered.connect(stop_service)
    a_quit.triggered.connect(quit_app)
    tray.activated.connect(on_tray)
    single.newConnection.connect(on_peer)
    tray.messageClicked.connect(open_review_page)
    app.commitDataRequest.connect(lambda *_: setattr(win, "quitting", True))  # 系统注销 / 关机时放行
    parts["quit"].clicked.connect(quit_app)

    if licensing.is_packaged():  # 按设置登记或撤销开机自启：程序路径变了重写；升级安装重新勾上的也按用户设置撤掉
        try:
            set_autostart(settings.autostart)
        except OSError:
            logging.getLogger("cadmcp").exception("开机自启登记失败")
    timer = QTimer()
    timer.timeout.connect(refresh)
    timer.start(3000)
    refresh()
    watch = QTimer()
    watch.timeout.connect(watch_projects)
    watch.start(10000)
    watch_projects()
    scan = QTimer()
    scan.timeout.connect(home.cad_card.scan)
    scan.timeout.connect(home.refresh_folders)
    scan.start(10000)
    home.cad_card.scan()
    home.refresh_folders()
    if "--minimized" not in argv:
        show_window()
    elif not QSystemTrayIcon.isSystemTrayAvailable():  # 没有托盘：至少在任务栏留一个能点开的窗口
        win.showMinimized()
    if settings.start_service:  # 窗口先出来，再导入服务代码（要一两秒）
        QTimer.singleShot(50, start_service)
    snap = os.environ.get("CADMCP_DESKTOP_SNAPSHOT")  # 界面截图（测试/文档用）：各页存 PNG 后退出
    if snap:
        def shoot():
            if review_page.work.active or home.folder_work.active or home.cad_card.background.active \
                    or parts["workload"].work.active:
                QTimer.singleShot(500, shoot)
                return
            refresh()
            for i, key in enumerate(shell.keys):
                shell.go(key)
                for _ in range(20):
                    app.processEvents()
                    parts["workload"].work.active and time.sleep(0.05)
                win.grab().save(f"{snap}-{i}.png")
            quit_app()
        QTimer.singleShot(2500, shoot)
    return app.exec()


def _prepare_packaged(argv: list[str]) -> None:
    """安装版命令行入口：类型库缓存放到可写目录；serve / doctor / design 默认用本机的节点配置和工作区。"""
    provision.prepare_com_cache()
    if len(argv) < 2 or argv[1] not in ("serve", "doctor", "design", "learn"):
        return
    if argv[1] == "serve":  # stdio 客户端看不到标准错误，单独记一份
        _setup_logging("cadmcp-serve.log")
    settings = Settings.load()
    if not os.environ.get("CADMCP_NODE_CONFIG"):
        provision.ensure_config(settings)
        if settings.node_config:
            os.environ["CADMCP_NODE_CONFIG"] = settings.node_config
    if settings.workspace:
        os.environ.setdefault("CADMCP_WORKSPACE", settings.workspace)


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv if argv is None else argv)
    console = licensing.is_packaged() and program_path().stem.lower() == "cadmcp-cli"  # 控制台入口只做命令行
    if console or (len(argv) > 1 and argv[1] in CLI_COMMANDS):  # 客户端以 stdio 启动服务等：走命令行
        if licensing.is_packaged():
            _prepare_packaged(argv)
        from ..cli import main as cli_main
        return cli_main(argv[1:])
    try:
        if licensing.is_packaged():
            _prepare_packaged(argv)
        return run_gui(argv)
    except Exception as e:  # noqa: BLE001  图形程序没有控制台：不弹窗用户只会看到双击没反应
        logging.getLogger("cadmcp").critical("界面启动失败", exc_info=True)
        from PySide6.QtWidgets import QApplication, QMessageBox

        app = QApplication.instance() or QApplication(argv)  # noqa: F841
        QMessageBox.critical(None, "CadMCP", f"程序启动失败：{type(e).__name__}: {e}\n\n日志：{log_path()}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
