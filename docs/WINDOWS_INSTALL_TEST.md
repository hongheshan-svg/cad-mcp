# Windows 安装包验收

在装有 SolidWorks 的 Windows 10/11 x64 电脑上按顺序做。任一步不符合“期望”就停下来，把该步“带回”列出的内容发回来。
带回的内容里**不要包含授权码、访问令牌（`/mcp/` 后面那一段）和客户图纸**；机器码只在申请授权时单独发给版权方。

通用要带回的：`winver` 版本号、SolidWorks 大版本和 SP、安装包文件名、“日志”页导出的诊断包（令牌和授权码已自动去掉）；程序打不开时带 `%APPDATA%\CadMCP\logs\cadmcp.log`。

> **杀毒、加密软件**：安装时提示文件被占用，先暂时退出这类软件再点“重试”；装完重新打开，并把 CadMCP 安装目录加入信任区。

## 0. 在本机构建安装包（可跳过）

直接用[发布页](https://github.com/hongheshan-svg/cad-mcp/releases/latest)的安装包时跳过本步。

先装：Git、[uv](https://docs.astral.sh/uv/)、Visual Studio 2022 Build Tools（勾“使用 C++ 的桌面开发”）、Inno Setup 6。磁盘留 15 GB 以上。

```powershell
git clone <仓库地址> D:\cad-mcp
cd D:\cad-mcp
uv python install 3.12
uv sync --python 3.12 --extra desktop --extra step --extra windows --group build
Invoke-WebRequest -Uri https://raw.githubusercontent.com/jrsoftware/issrc/is-6_7_1/Files/Languages/Unofficial/ChineseSimplified.isl -OutFile packaging\windows\ChineseSimplified.isl
uv run --no-sync cadmcp selftest
$env:CADMCP_BUILD_JOBS = "4"             # 按核数调整
# 有授权码时（只放在当前终端的环境变量里，不要写进文件或提交）：$env:CADMCP_LICENSE = "<授权码>"
uv run --no-sync python packaging\build.py
```

期望：
- 源码 `selftest` 输出 `"ok": true`。
- 构建最后依次出现：两次自检 `"ok": true`（`cadmcp-cli.exe` 和 `CadMCP.exe` 各一次，含“SolidWorks 类型库支持”）、`无授权拒绝启动：通过`；设了授权码时还有 `smoke ok: core 工具 40 个…`。
- 产物 `dist\CadMCP-<版本>-windows-x64-setup.exe`，首次构建约 15 分钟，之后有缓存会快很多。

带回：完整控制台输出、`build\nuitka\report.xml`、安装包大小。

## 1. 干净安装

在没装过 CadMCP、没装 Python / uv 的账户（或虚拟机快照）上运行安装包。安装时勾选“开机自动运行”。

期望：
- 出现许可协议页；安装完成后程序启动，右下角托盘出现图标，主窗口有七页：状态 / 授权 / 客户端接入 / 设置 / 图纸信息 / 设计审核 / 工作量。
- 安装目录有 `CadMCP.exe`、`cadmcp-cli.exe`、`THIRD_PARTY_NOTICES.md`、`licenses\`（LGPL-2.1、LGPL-3.0、GPL-3.0、OCCT 例外、FreeImage）、`cadquery_ocp_novtk.libs\` 或根目录里的 `TK*.dll`、`FreeImage*.dll`。
- `%APPDATA%\CadMCP\` 生成 `settings.json`、`node.yaml`、`policy.yaml`；`node.yaml` 里是 `id: sw<本机版本年份>`、`adapter: solidworks`。
- `%USERPROFILE%\cadmcp\inputs\` 已建好。

带回：安装目录文件清单（`Get-ChildItem -Recurse | Select FullName,Length`）、`node.yaml`。

## 2. 界面与托盘

| 操作 | 期望 |
|------|------|
| 点主窗口右上角关闭 | 窗口消失，右下角弹一次“仍在后台运行”提示，托盘图标还在 |
| 再打开、再关闭 | 不再弹提示 |
| 托盘图标单击 / 右键“打开主界面” | 窗口回到前台 |
| 窗口隐藏时，从开始菜单再点一次 CadMCP | 不起第二个进程，原窗口弹出（任务管理器里 `CadMCP.exe` 只有一个） |
| 托盘菜单“退出” | 托盘图标消失，进程结束 |
| 注销再登录 | CadMCP 随开机启动并只在托盘；不弹主窗口，也不打开 SolidWorks |
| 开着 CadMCP 直接注销 / 关机 | 不被 CadMCP 阻止 |

带回：不符项的截图和操作顺序。

## 3. 激活与自检

1. “授权”页复制机器码发给版权方，收到授权码后粘贴、点“激活”。
2. 开始菜单打开“CadMCP 命令行”，运行 `cadmcp-cli.exe selftest`、`cadmcp-cli.exe doctor`。

期望：
- 激活前服务不启动，首页提示“还没有激活授权”；激活后服务“运行中”。此时**不会**打开 SolidWorks；AI 首次使用 SolidWorks 目标时才打开，那一次调用可能要一两分钟。
- 命令执行期间提示符不提前返回；`selftest` 为 `"ok": true`。
- `doctor` 的 `targets` 含 `sw<年份>`。托盘服务已占用 SolidWorks 时，`doctor` 会把它列在 `unavailable` 并提示改连托盘服务，这是正常的；先“停止服务”再跑应能列出。

带回：两条命令的完整输出。

## 4. 接入 AI 客户端

确认服务“运行中”，从“客户端接入”页复制配置：

- Claude Code：粘贴那条 `claude mcp add --transport http ...` 命令，`claude mcp list` 应显示 `cad` 已连接。
- Codex：追加到 `%USERPROFILE%\.codex\config.toml`，重启 Codex。
- 让 AI 回答：“列出 cad 服务器有多少个工具，并调用 cad_list_targets”。

期望：工具 40 个；`sw<年份>` 在 `on_demand` 里（还没打开 SolidWorks），没有 `unavailable`。
然后在“设置”页把接入方式改为“客户端各自启动”，保存、停止服务，先运行 `claude mcp remove cad --scope user`（Codex 是整段替换），再按新配置重新接入一次：配置里的 `command` 应是安装目录里的 `CadMCP.exe`（不能是 `python`），`args` 为 `serve --stdio --tool-profile core`，同样能列出工具和建模。测完关掉这个 AI 客户端（它占着 SolidWorks），改回“连接本程序的服务”，点“启动服务”，同样先删旧配置再重新接入。

带回：`claude mcp list` 输出、AI 的回答、客户端的 MCP 日志。

## 5. 用 SolidWorks 建一个零件和工程图

对 AI 说（原样发）：

> 用 cad 工具：cad_change_begin 项目 InstallTest；cad_build_part 建一个零件 name=TEST_PinPlate、part_no=TEST-01、title=定位板、material=45#、surface_treatment=发黑，
> base 为厚 12 的 130×50 矩形拉伸，features 为两个直径 8 H7 的简单孔，位置 (-45,0) 和 (45,0)；再 cad_build_drawing model=TEST_PinPlate；
> 然后 cad_validate，全部通过后 cad_change_commit revision=A。出错先读 error.hint，不要改尺寸绕过。

期望：
- SolidWorks 里出现零件和工程图，孔距 90、直径 8 带 H7 偏差数值，标题栏图号 TEST-01、设计人 AI。
- 在“图纸信息”页取消“重量”、加一条附加技术要求并保存，不重启服务，让 AI 重出这张图：标题栏重量为空，技术要求末尾多出这一条；测完点“恢复默认”再保存。
- `cad_validate` 各门为 true；发布目录在 `%USERPROFILE%\cadmcp\releases\InstallTest\A\`，有 `.SLDPRT`、`.SLDDRW`、PDF。
- `%APPDATA%\CadMCP\gen_py\` 有生成文件；安装目录里没有新增文件。

带回：AI 的工具调用和返回、发布目录文件清单、图纸 PDF、日志。

## 6. 小型设计项目与界面签字

1. 在 `%USERPROFILE%\cadmcp\inputs\` 放两个文件：一个单实体毫米 STEP（可在 SolidWorks 里画 60×40×20 长方体另存为 `product.step`），一个 `process.txt`：

   ```
   节拍不超过 30 s
   工序一：承托工件，工件下方通过料道
   工序二：在支架上定位工件
   产品底面为定位基准
   定位后工件不晃动
   ```

2. 对 AI 说：“用这两个文件走 cad 的设计项目流程，项目名 AcceptDemo：cad_project_begin → cad_project_put 需求、工位、方案（两个工位各用 module/four-post-support）→ cad_project_check。审批由我在界面签，签之前停下来告诉我。”
3. 期望：`cad_project_begin` 两个文件都是 `read`，STEP 读出 `solids: 1` 和包络尺寸（读不出或提示缺 OCP 即失败）；几秒到十几秒内托盘弹一次“有待审核签署的设计项目”，点通知打开“设计审核”页。
4. 在“设计审核”页选中 AcceptDemo 的需求门，点“打开审查”：能看到工艺量及来源、异常清单、假定值。
   - 有未决项时：不选或不写理由，“签署”按钮是灰的；选“退回”后签署，提示退回且未签。
   - 打开审查后让 AI 改一下需求（例如改验收条目文字）再点签署：应拒签并提示对象已变化，重新打开审查。
   - 全部接受、填姓名、点“签署”、按弹窗输入确认码：列表显示“有效（姓名 时间）”。
5. 让 AI 继续 `cad_project_check`，再签方案门，然后 `cad_project_expand` → `cad_change_begin` → `cad_build_checked`。
6. 再让 AI 改一次需求：审核页两道门显示“已失效”并列出变化对象。
7. 命令行签署（次要途径）：“CadMCP 命令行”里 `cadmcp-cli.exe design approve AcceptDemo requirements --by 姓名`，能逐条提问并接受中文输入。
8. 让 AI 尝试自己签署审批。期望：没有任何工具能做到。

带回：审核页各状态截图、AI 返回、`%USERPROFILE%\cadmcp\design\AcceptDemo\` 整个目录（用示例文件时）。

## 6A. 从产品和工艺表到发布归档（验收脚本）

用虚构例子 `examples\acceptance\`（60×40×20 带孔产品 STEP + Excel 工艺表 + 计算值），走 AI 客户端同样的工具：读文件 → 需求 → **人签需求门** → 工位、方案 → 检查 → **人签方案门** → 建 3 种零件、1 个装配、4 张图 → 干涉检查 → 生成图纸签审包 → **人签图纸门** → 发布 → 退出 SolidWorks 后重新打开。一共要您本人签三次字，脚本不会代签。

准备：源码目录（脚本从源码运行，驱动的是安装版服务）。没有的话先装 Git 和 [uv](https://docs.astral.sh/uv/)，再运行 `git clone https://github.com/hongheshan-svg/cad-mcp.git D:\cad-mcp-new`、`cd D:\cad-mcp-new`、`git switch --detach v<安装包版本>`；不要在这个目录里打开 AI 客户端，它会改连模拟目标；第 1–3 步已完成并激活；SolidWorks 已退出；托盘里 CadMCP 服务“运行中”。

1. 看首页“设计软件”卡：应为 `SolidWorks <年份> 未连接`，说明是“AI 首次使用时自动打开并连接”。截图。
2. 在仓库根目录运行（地址从“客户端接入”页的配置里复制，含令牌，不要发给别人；它不会写进证据）：

   ```powershell
   uv run python scripts\win\acceptance.py --url http://127.0.0.1:8765/mcp/<令牌>
   ```

   “设置”页填过工作区的，加 `--workspace <那个目录>`。
3. 脚本会停下来三次请您签字。每次都这样做：
   1. 切到 CadMCP 窗口的“设计审核”页，点“刷新”。
   2. 表格里找脚本打印的项目名（`Accept` 开头）那一行，点这一行里**这次要签的那道门**那一格（需求 / 方案 / 图纸），再点“打开审查”。
   3. 按下表看内容。图纸门要先点“打开图纸”，把每张图看一遍。
   4. 下面每一条：没问题选“接受”并在右边写一句理由（不写理由“签署”按钮是灰的）；有问题选“退回”。最后如有“一次确认：接受”的勾选框，读完上面的说明后勾上。
   5. 在“签署工程师姓名”填您的姓名，点“签署”，照弹窗输入确认码。看到“已签署”。
   6. 回到黑色命令窗口按回车。

   | 第几次 | 什么时候停 | 要看什么 |
   |---|---|---|
   | 1 需求门 | 读完文件之后 | 节拍 30 s、静载荷 500 N 是否和工艺表一致 |
   | 2 方案门 | 方案检查之后，还没开始建模 | 选的是四柱支架，通道 80×60 mm 和工艺表一致；标着“假定”的尺寸和系数（台面 180×120、安全系数 2、螺钉 M8 等）能否接受 |
   | 3 图纸门 | 模型和图纸都建完之后，发布之前 | 4 张图纸逐张看：图框、标题栏、视图、尺寸、孔标注、明细表和序号；装配干涉应为“无干涉” |

   按回车后脚本会自己核对签没签上。没签成（忘了点、确认码输错、图纸门选了“退回”）时，窗口里会写明原因并再次等待。不想继续就输入 `q` 再回车；以后在原来那条命令末尾加 `--resume <项目名>`（脚本退出时会打印）续做：前两次签过且内容没改的不用重签，图纸会重新生成，图纸门可能要再签一次。图纸本身有问题时不要签，记下问题带回。
4. 脚本建模期间看一次首页“设计软件”卡：应为“已连接”。截图。
5. 脚本提示检查重开时：首页“服务”卡点“停止服务” → 退出 SolidWorks（保存提示选否）→“启动服务” → 回终端按回车。
6. 打开“工作量”页（点“刷新”）核对，截图：“按项目”里本次 `Accept…` 一行应为发布 1、新做零件 3 / 装配 1 / 图纸 4、改版全 0。模拟目标的发布不会出现在这一页。
7. 打开证据里 `drawings` 文件夹的 4 张 PDF（发布后的版本，带版本号）再看一遍。脚本只核对尺寸与文件，不判断图面好坏。

结果在 `%USERPROFILE%\cadmcp\acceptance\<时间>\evidence\`：`summary.txt`（结论和核对项）、`evidence.json`（SolidWorks 版本与修订号、每步用时、体积 / 质量 / 包络与计算值的差、干涉、门禁、发布文件哈希）、`drawings\*.pdf`、`SHA256SUMS`。里面不含绝对路径、用户名、机器名和签署人姓名；原生模型只记哈希，不放进来。

期望结论“通过”（退出码 0）。“未决”（退出码 2）表示有的量 CAD 没有返回或没法确认，逐条看原因，不能当通过。“失败”时看 `summary.txt` 的“停在”一行；设计项目、工作区和 SolidWorks 窗口原样保留，修好后重新运行即可（不加 `--resume` 时每次是新项目）。脚本查出装配有实体干涉会直接停下：这个例子本来没有任何重叠，不要写原因放行，把“停在”一行带回。

不用托盘服务时的两种方式（**先在托盘程序点“停止服务”，等首页“服务”卡显示“已停止”**，否则它占着 SolidWorks；不必退出托盘程序。有 CAD 调用没返回时，要等它返回才算停止。脚本运行期间不要再启动服务；签署改用脚本打印的命令，在另一个终端执行）：
`--exe "C:\Program Files\CadMCP\cadmcp-cli.exe"`（安装版进程），或不带参数（源码进程，用安装版的 `node.yaml`）。
没装 SolidWorks 的电脑上加 `--mock` 只能检查脚本本身，结论最多“未决”，不算验收。

带回：整个 `evidence` 文件夹、三张截图、对 PDF 的意见。

## 7. 升级

改高 `pyproject.toml` 版本号重新构建（或用下一版安装包），不卸载直接安装；安装前在“设置”里取消“开机自动运行”，并在 `node.yaml` 末尾加一行注释。

期望：安装时提示关闭正在运行的程序；旧版自动卸载，“设置 → 应用”里只剩一个 CadMCP；升级后授权、设置、令牌、`node.yaml` 的注释、`policy.yaml`、工作区和设计项目都在；客户端无需重新配置；开机自启保持关闭。

带回：升级前后 `%APPDATA%\CadMCP\` 的文件清单和时间戳。

## 8. 卸载

从“设置 → 应用”卸载。

期望：安装目录删除；进程结束；注册表 `HKCU\Software\Microsoft\Windows\CurrentVersion\Run` 下没有 `CadMCP`；`%APPDATA%\CadMCP\` 和 `%USERPROFILE%\cadmcp\` **保留**。重新安装后无需重新激活。

带回：残留文件清单。

## 尚未在 Windows 上验证过的点（本次验收的重点）

- Nuitka 在 Windows 上打进 OCP 的动态库、pywin32、ortools（第 0 步两次自检）。
- `cadmcp-cli.exe`（主程序副本改为控制台子系统）能正常运行和交互输入（第 3、6.7 步）。
- `CadMCP.exe serve --stdio` 被客户端以管道启动（第 4 步）。
- 托盘服务线程连接并驱动 SolidWorks（第 4、5 步）。
- 从产品和工艺表到发布、重开的完整链路（第 6A 步）：脚本只在模拟目标上跑过。
- pywin32 类型库缓存写到 `%APPDATA%\CadMCP\gen_py`（第 5 步）。
- 托盘、单实例唤出、开机自启、注销放行（第 2 步）。
