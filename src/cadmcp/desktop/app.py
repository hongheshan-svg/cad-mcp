"""CadMCP 桌面托盘程序（PySide6）。

- 主窗口六页：状态 / 授权 / 客户端接入 / 设置 / 图纸信息 / 设计审核；点关闭只隐藏到托盘（Windows 右下角、macOS 菜单栏、Linux 托盘），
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
    import time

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


def run_gui(argv: list[str]) -> int:
    from PySide6.QtCore import Qt, QTimer
    from PySide6.QtGui import QAction, QGuiApplication
    from PySide6.QtNetwork import QLocalServer, QLocalSocket
    from PySide6.QtWidgets import (QApplication, QCheckBox, QComboBox, QFileDialog, QFormLayout, QHBoxLayout, QLabel,
                                   QLineEdit, QMenu, QMessageBox, QPlainTextEdit, QPushButton, QSpinBox,
                                   QSystemTrayIcon, QTabWidget, QVBoxLayout, QWidget)

    from .review import Pending, projects_root
    from .ui import CadStatusTable, DrawingInfoPage, MainWindow, ReviewPage, WorkloadPage
    from .workload import release_projects, release_root

    app = QApplication(argv)
    app.setApplicationName(APP_NAME)
    app.setQuitOnLastWindowClosed(False)  # 关窗口不退出：常驻托盘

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

    win = MainWindow()
    win.setWindowTitle("CadMCP")
    win.resize(900, 680)
    tabs = QTabWidget()
    win.setCentralWidget(tabs)

    # --- 状态 ---
    st_page = QWidget()
    st_lay = QVBoxLayout(st_page)
    st_service = QLabel()
    st_license = QLabel()
    st_url = QLabel()
    st_url.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    btn_row = QHBoxLayout()
    b_start, b_stop, b_log = QPushButton("启动服务"), QPushButton("停止服务"), QPushButton("打开日志目录")
    b_quit = QPushButton("退出 CadMCP")
    for b in (b_start, b_stop, b_log, b_quit):
        btn_row.addWidget(b)
    log_view = QPlainTextEdit()
    log_view.setReadOnly(True)
    for w in (st_service, st_license, st_url):
        st_lay.addWidget(w)
    st_cad = CadStatusTable()
    st_lay.addWidget(st_cad)
    st_lay.addLayout(btn_row)
    st_lay.addWidget(QLabel("最近日志："))
    st_lay.addWidget(log_view, 1)
    tabs.addTab(st_page, "状态")

    # --- 授权 ---
    lic_page = QWidget()
    lic_lay = QVBoxLayout(lic_page)
    mc = licensing.machine_code()
    lic_lay.addWidget(QLabel(f"本机机器码：<b>{mc}</b>（购买或绑定授权时提供给我们）"))
    b_copy_mc = QPushButton("复制机器码")
    lic_lay.addWidget(b_copy_mc)
    lic_state = QLabel()
    lic_lay.addWidget(lic_state)
    lic_edit = QPlainTextEdit()
    lic_edit.setPlaceholderText("在此粘贴授权码（CADMCP1. 开头）")
    lic_lay.addWidget(lic_edit, 1)
    b_activate = QPushButton("激活")
    lic_lay.addWidget(b_activate)
    tabs.addTab(lic_page, "授权")

    # --- 客户端接入 ---
    cl_page = QWidget()
    cl_lay = QVBoxLayout(cl_page)
    cl_tabs = QTabWidget()
    cl_hint = QLabel()
    cl_hint.setWordWrap(True)
    cl_lay.addWidget(cl_hint)
    cl_lay.addWidget(cl_tabs, 1)
    cl_views: dict[str, QPlainTextEdit] = {}
    for name in client_configs(settings):
        pg = QWidget()
        lay = QVBoxLayout(pg)
        v = QPlainTextEdit()
        v.setReadOnly(True)
        b = QPushButton(f"复制 {name} 配置")
        b.clicked.connect(lambda _=False, n=name: QGuiApplication.clipboard().setPlainText(cl_views[n].toPlainText()))
        lay.addWidget(v, 1)
        lay.addWidget(b)
        cl_views[name] = v
        cl_tabs.addTab(pg, name)
    tabs.addTab(cl_page, "客户端接入")

    # --- 设置 ---
    set_page = QWidget()
    form = QFormLayout(set_page)
    f_port = QSpinBox()
    f_port.setRange(1024, 65535)
    f_host = QLineEdit()
    f_host.setPlaceholderText("例如 cad.example.com（ChatGPT 经隧道/反向代理访问时填写）")
    f_node = QLineEdit()
    b_node = QPushButton("选择…")
    node_row = QHBoxLayout()
    node_row.addWidget(f_node, 1)
    node_row.addWidget(b_node)
    f_ws = QLineEdit()
    f_ws.setPlaceholderText("留空 = 默认 ~/cadmcp")
    f_start = QCheckBox("打开程序时自动启动服务")
    f_auto = QCheckBox("开机自动运行（最小化到托盘）")
    f_mode = QComboBox()
    f_mode.addItem("连接本程序的服务（推荐：所有客户端共用一个 CAD 会话）", "http")
    f_mode.addItem("客户端各自启动（只出预览、不驱动 CAD 时）", "stdio")
    f_profile = QComboBox()
    f_profile.addItem("常用工具（推荐：约 40 个，其余能力由 AI 按需检索）", "core")
    f_profile.addItem("全部工具（数量很多，占用 AI 客户端大量上下文）", "full")
    b_token = QPushButton("重新生成访问令牌（所有客户端要重新接入）")
    b_save = QPushButton("保存设置")
    form.addRow("本机端口", f_port)
    form.addRow("对外域名", f_host)
    form.addRow("CAD 节点配置", node_row)
    form.addRow("工作区目录", f_ws)
    form.addRow("客户端接入方式", f_mode)
    form.addRow("工具目录", f_profile)
    form.addRow(f_start)
    form.addRow(f_auto)
    form.addRow(b_token)
    form.addRow(b_save)
    tabs.addTab(set_page, "设置")
    tabs.addTab(DrawingInfoPage(), "图纸信息")

    # --- 设计审核 ---
    seen = Pending(licensing.config_dir() / "review-seen.json")
    notified: dict[str, tuple[str, str]] = {}

    def on_overview(rows):
        if found := seen.new(rows):
            notified["target"] = found[0]
            names = "、".join(dict.fromkeys(name for name, _ in found))
            tray.showMessage("CadMCP：有待审核签署的设计项目", f"{names}（点击打开“设计审核”页）",
                             QSystemTrayIcon.MessageIcon.Information, 10000)

    review_page = ReviewPage(lambda: projects_root(settings.node_config, settings.workspace), on_overview)
    tabs.addTab(review_page, "设计审核")
    tabs.addTab(WorkloadPage(lambda: release_root(settings.node_config, settings.workspace),
                             projects=lambda: release_projects(settings.node_config, settings.workspace)), "工作量")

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

    def open_review_page():
        show_window()
        if target := notified.pop("target", None):  # “仍在后台运行”的提示点了只打开窗口
            tabs.setCurrentWidget(review_page)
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

    def load_form():
        f_port.setValue(settings.port)
        f_host.setText(settings.public_host)
        f_node.setText(settings.node_config)
        f_ws.setText(settings.workspace)
        f_start.setChecked(settings.start_service)
        f_auto.setChecked(settings.autostart)
        f_mode.setCurrentIndex(max(0, f_mode.findData(settings.client_mode)))
        f_profile.setCurrentIndex(max(0, f_profile.findData(settings.tool_profile)))

    def refresh():
        service.poll()
        lic = licensing.current() if licensing.is_packaged() else licensing.LicenseStatus(True, "开发环境（不校验授权）")
        st_license.setText(f"授权：{lic.summary()}")
        lic_state.setText(f"当前授权：{lic.summary()}")
        if service.running:
            st_service.setText(f"服务：<b style='color:#2e7d32'>运行中</b>　http://127.0.0.1:{settings.port}/mcp（需令牌）")
        elif service.stopping:
            st_service.setText("服务：<b>正在停止…</b>（等正在执行的 CAD 操作完成）")
        elif service.starting:
            st_service.setText("服务：<b>启动中…</b>（连接 CAD 可能需要一两分钟）")
        elif service.error:
            st_service.setText(f"服务：<b style='color:#c62828'>启动失败</b>　{service.error}")
        else:
            st_service.setText("服务：<b>已停止</b>")
        st_url.setText(f"ChatGPT 连接器地址：https://{settings.public_host}/mcp/&lt;令牌&gt;（见“客户端接入”页）"
                       if settings.public_host else "未设置对外域名：仅本机客户端可用")
        busy = service.running or service.starting
        a_start.setEnabled(not busy)
        a_stop.setEnabled(busy)
        b_start.setEnabled(not busy)
        b_stop.setEnabled(busy)
        connected = st_cad.show_status(service.cad if service.running else None)
        tray.setToolTip("CadMCP — " + (f"服务运行中，{connected}" if service.running else "服务已停止"))
        try:
            lines = log_path().read_text(encoding="utf-8", errors="replace").splitlines()[-200:]
            text = "\n".join(lines)
            if text != log_view.toPlainText():  # 没有新日志就不动，免得打断翻看和复制
                bar = log_view.verticalScrollBar()
                at, follow = bar.value(), bar.value() >= bar.maximum()
                log_view.setPlainText(text)
                bar.setValue(bar.maximum() if follow else at)
        except OSError:
            pass

    def refresh_clients():
        cl_hint.setText("把下面的配置加到对应客户端。" + (
            "各客户端都连本程序里的服务（同一台电脑只能有一个进程驱动 CAD）：保持 CadMCP 运行、服务已启动。"
            if settings.client_mode == "http" else
            "Claude Code / Codex / Antigravity 会用本机程序各自以 stdio 启动服务（不驱动 CAD 时用；"
            "驱动 SolidWorks / Creo 请在“设置”页改为连接本程序的服务）。"))
        for name, text in client_configs(settings).items():
            cl_views[name].setPlainText(text)

    def start_service():
        lic = licensing.current()
        if licensing.is_packaged() and not lic.valid:
            show_window()
            tabs.setCurrentWidget(lic_page)
            QMessageBox.warning(win, "CadMCP", f"无法启动服务：{lic.reason}")
            return
        service.start()
        QTimer.singleShot(1500, refresh)

    def stop_service():
        service.stop(0.3)  # 有 CAD 调用在跑时不卡界面，状态显示“正在停止”
        refresh()

    def activate():
        st = licensing.activate(lic_edit.toPlainText())
        if st.valid:
            QMessageBox.information(win, "CadMCP", f"激活成功：{st.summary()}")
            lic_edit.clear()
            if settings.start_service and not service.running:
                start_service()
        else:
            QMessageBox.warning(win, "CadMCP", f"激活失败：{st.reason}")
        refresh()

    def save_settings():
        host = clean_host(f_host.text())
        f_host.setText(host)
        restart = (service.running or service.starting) and (
                                       f_port.value() != settings.port or host != settings.public_host
                                       or f_node.text().strip() != settings.node_config
                                       or f_ws.text().strip() != settings.workspace
                                       or f_profile.currentData() != settings.tool_profile)
        settings.port = f_port.value()
        settings.public_host = host
        settings.node_config = f_node.text().strip()
        settings.workspace = f_ws.text().strip()
        settings.start_service = f_start.isChecked()
        settings.client_mode = f_mode.currentData()
        settings.tool_profile = f_profile.currentData()
        if f_auto.isChecked() != settings.autostart:
            try:
                set_autostart(f_auto.isChecked())
                settings.autostart = f_auto.isChecked()
            except OSError as e:
                QMessageBox.warning(win, "CadMCP", f"开机自启设置失败：{e}")
        settings.save()
        refresh_clients()
        if restart:
            stop_service()
            start_service()
        refresh()

    def regen_token():
        from ..gateway.http_auth import new_token
        if QMessageBox.question(win, "CadMCP", "重新生成后，旧地址立即作废：Claude Code、Codex、Antigravity（连接本程序的服务时）和 ChatGPT 都要按“客户端接入”页重新接入。继续？") != \
                QMessageBox.StandardButton.Yes:
            return
        settings.token = new_token()
        settings.save()
        refresh_clients()
        if service.running or service.starting:
            stop_service()
            start_service()

    def open_logs():
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices
        log_path().parent.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(log_path().parent)))

    def pick_node():
        f, _ = QFileDialog.getOpenFileName(win, "选择 CAD 节点配置", "", "YAML (*.yaml *.yml)")
        if f:
            f_node.setText(f)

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

    b_copy_mc.clicked.connect(lambda: QGuiApplication.clipboard().setText(mc))
    b_activate.clicked.connect(activate)
    b_start.clicked.connect(start_service)
    b_stop.clicked.connect(stop_service)
    b_log.clicked.connect(open_logs)
    b_node.clicked.connect(pick_node)
    b_save.clicked.connect(save_settings)
    b_token.clicked.connect(regen_token)
    a_show.triggered.connect(show_window)
    a_start.triggered.connect(start_service)
    a_stop.triggered.connect(stop_service)
    a_quit.triggered.connect(quit_app)
    tray.activated.connect(on_tray)
    single.newConnection.connect(on_peer)
    tray.messageClicked.connect(open_review_page)
    app.commitDataRequest.connect(lambda *_: setattr(win, "quitting", True))  # 系统注销 / 关机时放行
    b_quit.clicked.connect(quit_app)

    if licensing.is_packaged():  # 按设置登记或撤销开机自启：程序路径变了重写；升级安装重新勾上的也按用户设置撤掉
        try:
            set_autostart(settings.autostart)
        except OSError:
            logging.getLogger("cadmcp").exception("开机自启登记失败")
    load_form()
    refresh_clients()
    timer = QTimer()
    timer.timeout.connect(refresh)
    timer.start(3000)
    refresh()
    watch = QTimer()
    watch.timeout.connect(watch_projects)
    watch.start(10000)
    watch_projects()
    scan = QTimer()
    scan.timeout.connect(st_cad.scan)
    scan.start(10000)
    st_cad.scan()
    if "--minimized" not in argv:
        show_window()
    elif not QSystemTrayIcon.isSystemTrayAvailable():  # 没有托盘：至少在任务栏留一个能点开的窗口
        win.showMinimized()
    if settings.start_service:  # 窗口先出来，再导入服务代码（要一两秒）
        QTimer.singleShot(50, lambda: (start_service(), refresh()))
    if (licensing.is_packaged() and "--minimized" not in argv and not provision.detect_solidworks()
            and provision.unsupported_solidworks()):
        QMessageBox.warning(win, "CadMCP", "本机的 SolidWorks 版本不在支持范围内（支持 2020–2026），"
                            "目前只能出预览图，不会生成 SolidWorks 文件。")
    snap = os.environ.get("CADMCP_DESKTOP_SNAPSHOT")  # 界面截图（测试/文档用）：各页存 PNG 后退出
    if snap:
        def shoot():
            if review_page.work.active:
                QTimer.singleShot(500, shoot)
                return
            for i in range(tabs.count()):
                tabs.setCurrentIndex(i)
                app.processEvents()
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
