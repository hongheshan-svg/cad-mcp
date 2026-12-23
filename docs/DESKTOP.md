# 桌面安装包与授权

CadMCP 以安装包形式交付：一个常驻托盘的桌面程序（Windows 右下角 / macOS 菜单栏 / Linux 托盘），后台运行 cad-mcp 服务，管理授权、客户端接入、开机自启和日志。

## 用户侧

- **安装**：Windows 运行 `CadMCP-<版本>-windows-x64-setup.exe`；macOS 打开 `.dmg` 把 CadMCP 拖进“应用程序”；Linux 安装 `.deb`（`sudo apt install ./cadmcp_<版本>_amd64.deb`）。
- **常驻**：点窗口关闭按钮只隐藏到托盘，服务继续运行（没有系统托盘时只最小化）；托盘菜单或左侧导航底部的“退出 CadMCP”才关闭。再次启动程序会唤出已运行的窗口（单实例）。
- **激活**：“授权”页显示本机机器码，把机器码发给我们，收到授权码后粘贴并点“激活”。授权保存在用户配置目录（Windows `%APPDATA%\CadMCP\license.key`，macOS `~/Library/Application Support/CadMCP/`，Linux `~/.config/cadmcp/`）。未激活时服务不启动。
- **客户端接入**：“客户端接入”页给出 Claude Code / Codex / Antigravity 的配置和 ChatGPT 的连接器地址（网页版需在“设置”页的高级部分填对外域名，见 `docs/CHATGPT.md`）。接入方式在“设置”页选：
  - **连接本程序的服务**（Windows 默认）：客户端都连托盘里的本机服务 `http://127.0.0.1:<端口>/mcp/<令牌>`，共用一个 CAD 会话；托盘程序默认开机自启，但不会随之打开 SolidWorks / Creo：AI 首次使用该目标时才启动并连接，`cad_list_targets` 在此之前把它列在 `on_demand`。驱动 SolidWorks / Creo 时用这种。
  - **客户端各自启动**（macOS / Linux 默认）：客户端用安装目录里的程序以 stdio 各自拉起服务，只出预览、不驱动 CAD 时用。
  - 同一台电脑只允许一个进程驱动真实 CAD（SolidWorks 经 COM 驱动同一个会话，多个进程同时驱动会互相抢文档）：先启动的进程持有 `<配置目录>/cad-owner.lock`，其后的进程只保留模拟目标，`cad_list_targets` 里真实目标标为不可用并提示改连托盘服务。
  - 不要做成 Windows 系统服务：系统服务跑在看不见的会话里，连不上用户桌面上的 CAD。
- **图纸保存位置**：安装版要求 AI 在 `cad_change_begin` 传 `output_dir`（AI 当前项目文件夹）。原生模型和图纸在 `<output_dir>/<项目>/模型图纸`，PDF、STEP、BOM 在 `导出`，发布在 `<output_dir>/发布`；已有的文件不会被覆盖。工作区只留源文件副本、快照和操作记录。
- **首次运行**：Windows 上按注册表找本机 SolidWorks，在配置目录生成 `node.yaml`（目标配置）和 `policy.yaml`。产品 STEP、工艺表放进 `%USERPROFILE%\cadmcp\inputs`（或改 `policy.yaml` 的 `read_allow`）。已有文件永远不覆盖。
- **工具目录**：默认给 AI 客户端 core 目录（40 个，其余能力按需检索）；“设置”页可改为全部工具。命令行不带 `--tool-profile` 时仍是全部。
- **界面**：左侧导航、右侧内容：首页、设计审核、工作量、图纸信息、客户端接入、日志、设置、授权。固定浅色样式（系统深色模式下也一样）；内容放不下时整页滚动。
- **首页**：顶部一句总状态（例如“一切就绪，AI 可以画图了”“服务没有启动”“SolidWorks 2024 连接失败”），下面是下一步该做什么和对应按钮。有待签项目时显示提醒条。四张卡片：服务（启动/停止）、设计软件、授权、AI 客户端。
  - 设计软件卡列出已连接、未连接（AI 首次使用时才打开）、连接失败、软件已关闭，以及本机装了但没启用的 SolidWorks；查看状态不会启动软件。Creo 等不自动检测，要先写进 CAD 节点配置。
  - “AI 正在做什么”：正在执行的步骤和已用时间，最近十几步的结果、用时、失败原因。客户端接入方式为“各自启动”时，调用发生在别的进程里，这里看不到。
  - “图纸保存在哪里”：最近的项目文件夹，可点开（只读登记文件 `output-areas.json`）。文件夹里有 `模型图纸/<模型名>.thumbnail.png` 时显示缩略图（装配优先于零件，取最新的一张），点击放大；读不了的图跳过。
- **设计审核**：项目列表按需求门、方案门、图纸门显示状态，导航上的数字是等你签的个数。打开审查后整页从上往下读：审查内容（异常、警告、假定值都直接显示）、逐条作答区，最下面填姓名签署。校验码和内部编号收在“技术详情”里。规则与 `cadmcp design approve` 同一套（超过 20 条拒签、对象变化拒签）。有新的待签项目时托盘提醒一次。MCP / HTTP 接口不能签署。
- **工作量**：统计已正式发布的零件、装配、图纸数量，可选全部、本月、近 30 天、今年，按月和按项目列出。新做 = 第一次发布，改版 = 再次发布且内容有变化，或直接修改已有的 SolidWorks / Creo 文件后发布；没发布的不算，模拟目标的发布单独注明。数据直接取自发布归档，以前发布过的也算在内。
- **图纸信息**：设置图纸上显示什么——公司名称、未注公差、其余粗糙度、附加技术要求、自定义标题栏栏目，以及是否显示重量、表面处理、极限偏差、孔标注、明细表、序号。保存在 `<配置目录>/drawing-info.json`，从下一张图生效，不用重启服务。取消显示的内容 AI 不能打开；公差和粗糙度以 AI 为单张图写明的为准。设计人固定为 AI，审核、批准不能预填。公司名称写入图纸属性 `Company`，项目名称写入 `Project`（AI 没为这张图单独写时），自定义栏目写入同名属性，图框模板要有对应的属性链接才会印出来。“图纸命名规范”可设图号格式（`#` = 一位数字，`@` = 一个字母，多种用逗号隔开）和文件名规则，页面上给出示例；只管以后新建的零件和装配，不符合就不建并给出应有的名字；工程图默认与模型同名；标准件、外购件和已有文件不改名。走“设计审核”流程签署过的方案按方案里的名字，不受这条规则拦截。Creo 文件名不能用中文，带中文的文件名规则对 Creo 不生效。
- **客户端接入**：首选 ChatGPT 桌面版 / Codex，按 1、2、3 步做；其他客户端收在下面。访问令牌默认打码，复制时带完整内容。第 4 步可安装 `/cad` 命令（ChatGPT 桌面版 / Codex 写到 `~/.agents/skills/cad`，有 Claude Code 时另写 `~/.claude/skills/cad`），之后输入 `/cad 画一个支架` 即可；同名的自定义命令不改动，程序升级后启动时自动更新已装过的。
- **日志页**：显示日志末尾并随时追加，可只看警告和错误、搜索、关闭自动滚动；可打开日志目录、复制最近日志、导出诊断包。
- **设置**：常用项是开机自动运行、打开时自动启动服务、详细日志（保存后立即生效）。高级项（默认收起）是端口、对外域名、CAD 节点配置（见 `docs/WINDOWS_TEST.md`）、工作区（只放程序内部记录，图纸不存这里）、客户端接入方式、给 AI 的工具、重新生成访问令牌。改了没保存时导航上有圆点提示。
- **授权页**：未激活时列出激活步骤；已激活时显示客户、版本、到期日，输入框收起。
- **日志**：`<配置目录>/logs/cadmcp.log`，每个 10 MB，保留 5 个旧的。记录 AI 每次调用（工具、对象、用时、失败原因）、参数不合格被退回的调用、SolidWorks 打开/保存/关闭了哪个文件、SolidWorks 程序何时启动或退出以及当时在执行哪一步、被拒绝的客户端连接。“详细日志”默认打开，另记每次调用的入参、返回和 SolidWorks 每一步。HTTP 访问日志已关闭，带令牌的地址不会写进日志。
- **诊断包**：一个 zip，含日志、运行环境、设置、节点配置和最近的操作记录，令牌和授权码已去掉，不含模型和图纸。操作记录里有零件名称、尺寸和本机路径，发给别人前可以先看一遍。

同一个程序带参数时就是命令行：`CadMCP serve --stdio`、`CadMCP doctor`、`CadMCP token`、`CadMCP selftest`、`CadMCP design approve`。
Windows 上在终端里手工运行请用同目录的 `cadmcp-cli.exe`（主程序的控制台子系统副本：终端会等它结束，交互输入正常）；`CadMCP.exe` 供双击和客户端管道启动，不会弹黑框。

## 授权（版权方）

离线授权，Ed25519 签名：程序里只有公钥（`src/cadmcp/licensing.py` 的 `PUBLIC_KEY_B64`），签发私钥只在版权方电脑上。

```bash
uv run python scripts/license_tool.py keygen          # 只做一次；私钥写到 ~/.cadmcp-license/ed25519_private.pem
uv run python scripts/license_tool.py issue --customer "某某公司" --days 365 --machine XXXX-XXXX-XXXX-XXXX
uv run python scripts/license_tool.py issue --customer "某某公司" --days 0             # 永久、不绑机器
uv run python scripts/license_tool.py check <授权码>
```

- **私钥务必离线备份**：丢了就无法再签发与已发布程序匹配的授权码；泄露则任何人都能签发。重新 `keygen` 会换公钥，已售出的授权码全部失效。
- 授权码载明客户、版本、到期日、绑定机器码（可多台、可不绑）、功能开关（预留）。
- 只有打包后的程序强制校验；从源码运行（开发）不校验。
- 代码保护：只有启动程序和授权校验（`cadmcp.licensing`）编译成本机代码，其余代码以字节码随包，可以反编译。源代码仓库本来就公开，防止未授权使用主要靠许可协议。若以后源代码转为私有，可去掉 `packaging/build.py` 里的 `--user-plugin` 恢复全部编译（打包约需一小时）。

## 构建（开发侧）

Nuitka 不能交叉编译，三个平台各在本平台构建：

```bash
uv sync --extra desktop --extra step --group build   # Windows 另加 --extra windows（pywin32 / creopyson）
uv run --no-sync python packaging/build.py           # 编译 + 自检 + 安装包，产物在 dist/
# 设了 CADMCP_LICENSE=<CI 授权码> 时另做 stdio 服务冒烟（cad_project_begin → cad_project_check）
```

- Windows 需要 MSVC 和 Inno Setup 6（`ISCC`），以及 `packaging/windows/ChineseSimplified.isl`（CI 自动从 Inno Setup 官方仓库下载）。
- Linux 需要 `patchelf`、`dpkg-dev`；托盘在 GNOME 下需要 AppIndicator 扩展。
- `step` 依赖（OCP / Open CASCADE，LGPL-2.1）以独立动态库随包分发，许可文本在 `packaging/licenses/`，声明见 `THIRD_PARTY_NOTICES.md`。
- 自检（`selftest`）和“无授权拒绝启动”不需要授权码，每次构建都做。
- CI：`.github/workflows/desktop.yml`，手动触发默认只构建 Windows（可选 macos / linux / all），推 `v*` 标签时三平台构建并附到 Release。只有启动程序和授权校验编译成机器码，其余代码以字节码随包（见 `packaging/nuitka_bytecode.py`）；编译结果会缓存。
- Windows 本机构建与安装验收步骤见 `docs/WINDOWS_INSTALL_TEST.md`。

## 发布前待办

- **代码签名**：Windows 未签名的安装包会触发 SmartScreen 警告，需购买代码签名证书（EV 证书可立即建立信誉）；macOS 需 Apple Developer ID 签名并公证（notarize），否则 Gatekeeper 拦截，用户要右键“打开”。
- **许可协议**：`LICENSE` 是框架草案，条款请律师审定；安装程序会显示它。
- **第三方许可**：已整理进 `THIRD_PARTY_NOTICES.md` 并随安装包分发；PySide6 / Qt 为 LGPL-3.0（动态链接，须保留声明、允许用户替换 Qt 库、提供源码获取方式）。依赖升级后重新核对。
- **实机验证**：Windows 托盘、关闭隐藏、开机自启、`CadMCP.exe serve --stdio` 被 Claude Code / Codex 以管道启动，需在 Windows 上实际走一遍。
