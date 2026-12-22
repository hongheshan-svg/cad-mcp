# Codex 在 Windows 上部署并验证 cad-mcp（SolidWorks）

本说明写给在 Windows 测试机上运行的 **Codex**：按顺序执行，每步核对“期望结果”。
不需要隧道或公网地址：MCP 服务由本机直接启动（stdio）。

**执行规则（Codex 必读）**
- 按步骤顺序执行；某步的期望结果不满足时**停下**，按第 8 步格式报告到此为止的情况，不要自行改仓库代码绕过。
- 不删除 `D:\cadmcp\` 下已有的文件（工作区、发布目录、已有配置）。
- 命令都在 PowerShell 里、仓库根目录 `D:\cad-mcp` 下运行（另有说明的除外）。
- 每步把关键输出（最后 20 行左右）记下来，第 8 步要用。

## 0. 前提（由人准备，Codex 只核对）

| 项目 | 核对方法 |
|---|---|
| Windows 10/11 64 位 | `[Environment]::OSVersion` |
| SolidWorks 2024 已授权、能正常打开 | 开始菜单能启动 SolidWorks，无许可弹窗 |
| Git | `git --version` |
| 能访问 github.com/hongheshan-svg/cad-mcp | `git ls-remote https://github.com/hongheshan-svg/cad-mcp.git` 能列出分支；不行则请人执行 `gh auth login` 或配置 SSH key |
| D 盘 | `Test-Path D:\` 为 True |

## 1. 获取代码

```powershell
if (Test-Path D:\cad-mcp\.git) { git -C D:\cad-mcp pull --ff-only } else { git clone https://github.com/hongheshan-svg/cad-mcp.git D:\cad-mcp }
cd D:\cad-mcp
git log --oneline -1
```
期望：最后一行显示最新提交（含“真机批量出图”字样或更新）。

## 2. 安装

```powershell
powershell -ExecutionPolicy Bypass -File scripts\win\setup.ps1
```
脚本会：装 uv（没有时）→ `uv sync --extra windows` → 建 `D:\cadmcp\workspaces` 等目录 →
首次复制 `D:\cadmcp\node.yaml`、`D:\cadmcp\policy.yaml` → 跑全部模拟测试 → `cadmcp doctor`。

期望：
- pytest 最后一行 `... passed`，没有 `failed`（约 5–10 分钟）；
- 新开的 PowerShell 里 `uv --version` 可用（若提示找不到 uv，把 `$env:USERPROFILE\.local\bin` 加进 PATH 再继续）。

## 3. 节点配置与连通

`D:\cadmcp\node.yaml` 由样例复制而来，含 sw2024、creo10、inventor2026 等多个目标。
本机只装 SolidWorks 时其他目标会显示为不可用，**不影响**，不必删除。

```powershell
uv run cadmcp doctor --node-config D:\cadmcp\node.yaml
```
期望：输出 JSON 的 `targets` 里有 `"id": "sw2024"`。
若 sw2024 出现在 `unavailable` 中：记下给出的原因，停下报告（常见：SolidWorks 未授权、COM 未注册、版本不是 2024——把
`node.yaml` 里 sw2024 的 `version` 改成本机实际大版本号后可重试一次）。

## 4. 先跑 2 个零件试通

```powershell
$out = "D:\cadmcp\native\smoke-" + (Get-Date -Format yyyyMMdd-HHmm)
uv run python scripts\win\native_batch.py --node-config D:\cadmcp\node.yaml --target sw2024 `
    --workspace D:\cadmcp\workspaces --batch examples\native_batch\smoke --output $out --limit 2
```
期望：
- 屏幕上 SolidWorks 被启动，依次建出零件和工程图（`visible: true`）；
- 输出两行 `[1/2] ... ok`、`[2/2] ... ok`，最后 `完成：2 成功，0 失败`；
- `$out\<零件id>\` 下有 `export.pdf`（原生工程图 PDF）、`export.dxf`、`export.svg`（平台预览）、`drawing.json`、`part.json`。

平台保存并关闭自己创建的文档，保持桌面 SolidWorks 实例开启。已有唯一实例时按 PID 从运行对象表连接。多个实例、未完成注册或 PID 变化时停止连接。使用 `cad_drawing_capacity(inspect_solidworks=true)` 对照系统提交余量和 SW 进程提交量。只有启用提交内存硬上限的[专用后台节点](WINDOWS_TEST.md#solidworks-后台批次内存保护)才按 `recycle_memory_mb` 或 `recycle_every` 回收进程。已锁定的项目、打开的文档和执行中的命令都阻止主动重启。

某项是 `error`/`timeout`/`crash`：看 `$out\results.jsonl` 里该项的 `error`，记下后继续第 5 步（单项失败不必停）。
**两项都失败**才停下报告。

## 5. 跑完整冒烟批次（14 个零件：板、轴、盘、钣金、焊接件和几个疑难样例）

```powershell
uv run python scripts\win\native_batch.py --node-config D:\cadmcp\node.yaml --target sw2024 `
    --workspace D:\cadmcp\workspaces --batch examples\native_batch\smoke --output $out
```
同一个 `$out`：已完成的 2 项自动跳过。单个零件超时 600 秒（`--timeout` 可调）。中途中断时重新执行同一命令即可续跑；
想重试失败项加 `--retry-failed`。

期望：最后一行 `完成：N 成功，M 失败`。逐项结果在 `$out\results.jsonl`。

## 6. 把结果推回仓库（单独分支，供开发机检查）

```powershell
$name = Split-Path $out -Leaf
git switch -c "native/$name"
New-Item -ItemType Directory -Force native_results | Out-Null
Copy-Item -Recurse $out "native_results\$name"
git add "native_results\$name"
git commit -m "真机冒烟出图结果 $name（sw2024）"
git push -u origin "native/$name"
git switch main
```
期望：push 成功，打印出远程分支名。**不要推到 main。**
（若无推送权限：改为 `Compress-Archive $out "$out.zip"`，在报告里给出 zip 路径，由人拷回。）

## 7. 交互验证：Codex 直接通过 MCP 出图（可选，需人配合重启 Codex）

1. 把下面内容追加到 `%USERPROFILE%\.codex\config.toml`（已有 `[mcp_servers.cad]` 段就跳过）：
   ```toml
   [mcp_servers.cad]
   command = "uv"
   args = ["run", "--project", "D:/cad-mcp", "cadmcp", "serve", "--stdio"]
   env = { CADMCP_NODE_CONFIG = "D:/cadmcp/node.yaml" }
   startup_timeout_sec = 60
   tool_timeout_sec = 600        # SolidWorks 建模/出图单步可能较慢
   ```
2. 提示人：**重启 Codex**（MCP 配置在启动时加载），重启后 `codex mcp list` 应能看到 `cad`。
3. 重启后的新会话里用这段提示词：
   > 用 cad MCP，先调用 cad_get_workflow 按工作流执行；调用 cad_list_targets，选择 sw2024。设计一块安装板：200×120×20，材料 Q235，
   > 四角 4×Φ9 通孔距边 15，中心 Φ20H7 通孔，顶面 Ra 1.6、平面度 0.02。建模、出工程图并导出 PDF，告诉我文件路径和出图检查结果。

## 8. 标准接口验证（契约测试 + 统一原语 + REST）

```powershell
$iface = "D:\cadmcp\native\iface-sw2024-" + (Get-Date -Format yyyyMMdd-HHmm)
uv run python scripts\win\verify_interface.py --node-config D:\cadmcp\node.yaml --target sw2024 `
    --workspace D:\cadmcp\workspaces --output $iface
```
做什么：先用适配器契约测试套件在 SolidWorks 上建板、轴、装配、工程图，回读并导出 STEP/PDF/DXF，核对能力声明与实际行为；
再经 REST（`/v1/tools/...`，与 MCP 同一套工具）对这些文件做 `cad_doc_read` → `cad_doc_set`（真改一个尺寸 +5 mm 并回读核对）→
`cad_doc_structure` → `cad_doc_export`。约 3–10 分钟。

期望：最后一行 `完成：N 步通过/跳过，0 步失败`；结果在 `$iface\report.md`（逐项）与 `report.json`。
有失败项不必重跑，照第 6 步的办法把 `$iface` 整个目录一起推回（分支名用 `native/iface-<日期>`）。
装了 Creo 时把 `--target` 换成 `creo10` 再跑一次（另起一个 `$iface` 目录）。

## 9. 学习现有项目试扫（可选，需人给出一个老项目目录）

```powershell
uv run cadmcp learn scan "<人给的老项目目录>" --target sw2024 --limit 20 --node-config D:\cadmcp\node.yaml
uv run cadmcp learn draft --node-config D:\cadmcp\node.yaml
```
只读回读：不会修改老文件。期望 scan 输出一行统计 JSON（`errors` 尽量为 0），draft 生成 `report.md`；
**不要运行 approve**（由人看报告后确认）。把 scan 的统计 JSON 和 `report.md` 的前 60 行贴进报告。

## 10. 报告格式

完成或中途停下时，按下面格式回复（中文）：

```
## cad-mcp Windows 验证报告
- 机器：Windows 版本 / SolidWorks 版本与 SP / 语言（中文或英文）
- 提交：git log --oneline -1 的输出
- 第 2 步 pytest：xx passed / xx failed
- 第 3 步 doctor：sw2024 可用 / 不可用（原因）
- 第 4–5 步批量出图：N 成功，M 失败；失败项 id 与 error 摘要（每项一行）
- 平均每个零件耗时：约 xx 秒（results.jsonl 的 seconds）
- 第 6 步：分支 native/<名称> 已推送 / zip 路径
- 第 7 步：做了 / 没做；结果
- 第 8 步标准接口：N 步通过/跳过，M 步失败；失败项名称与 error 摘要（每项一行），report.md 已随分支推回
- 第 9 步学习试扫：做了 / 没做；scan 统计 JSON；report.md 前 60 行
- 停在哪一步、为什么（若中途停下）
```
