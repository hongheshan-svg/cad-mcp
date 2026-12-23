# 接入 ChatGPT

## 桌面版（推荐，不需要域名和隧道）

ChatGPT 桌面版与 Codex 共用 `~/.codex/config.toml`（Windows 为 `%USERPROFILE%\.codex\config.toml`），可以直接连本机服务：

1. 在 CadMCP 的“客户端接入”页复制“Codex”配置，写进该文件；已有 `[mcp_servers.cad]` 段就整段替换。
2. 重启 ChatGPT 桌面版，在输入框打 `/mcp`，能看到 `cad` 即已接通。

3. 在“客户端接入”页点“安装 /cad 命令”。以后输入 `/cad 画一个带底板和立柱的支架` 就直接用 CadMCP 画，不用再说明用哪个工具；不打 `/cad`、直接说画零件或出图，AI 一般也会自动用它。命令没出现就重启 ChatGPT。

零件、装配建好后会返回缩略图，AI 会把成品图贴进回答。原图是模型旁边的 `<模型名>.thumbnail.png`，CadMCP 首页也能看。

也可在 设置 → MCP servers → Add server 里添加（选 Streamable HTTP，填本机地址），但工具超时默认 60 秒，建模容易超时，仍要在配置文件里加 `tool_timeout_sec = 900`。
依据：<https://learn.chatgpt.com/docs/extend/mcp>、<https://learn.chatgpt.com/docs/build-skills>。尚未在 Windows 上实测。

## 网页版（远程 HTTP）

网页版不读本机配置，只连接公网可访问的 **HTTPS** 地址（Streamable HTTP）。因此要把 cad-mcp 以 HTTP 模式运行在装 CAD 的机器上（模拟目标可在任意机器），再经反向代理或隧道对外提供 HTTPS。

> 服务能写文件、驱动 CAD。对外时**必须**带访问令牌；监听非本机地址或给了 `--public-host` 而没有令牌时，服务拒绝启动。

## 1. 生成令牌并启动服务

```powershell
uv run --project D:\cad-mcp cadmcp token          # 输出一串随机令牌，妥善保存
$env:CADMCP_HTTP_TOKEN = "<令牌>"
$env:CADMCP_NODE_CONFIG = "D:\cadmcp\node.yaml"
uv run --project D:\cad-mcp cadmcp serve --http 127.0.0.1:8765 --public-host cad.example.com
```

- 只监听 `127.0.0.1`，由反向代理/隧道把公网请求转进来。
- `--public-host` 填对外的域名（可写多个）。MCP SDK 默认只接受 Host 为 localhost 的请求（防 DNS 重绑定），不放行的话经代理来的请求会被拒绝。也可用环境变量 `CADMCP_PUBLIC_HOST`（逗号分隔）。

令牌有两种带法：

| 方式 | 地址 | 适用 |
|---|---|---|
| 地址路径 | `https://cad.example.com/mcp/<令牌>` | ChatGPT（连接器认证选“不认证”） |
| 请求头 | `https://cad.example.com/mcp`，加 `Authorization: Bearer <令牌>` | Claude Code、Codex 等支持自定义请求头的客户端 |

带令牌的地址本身就是密钥：只经 HTTPS 传输，不要贴到公开场合；泄露后换一个令牌重启服务即可作废旧地址。

## 2. 对外提供 HTTPS（任选其一）

**Caddy 反向代理**（有自己的域名和公网 IP，自动申请证书）：

```
cad.example.com {
    reverse_proxy 127.0.0.1:8765
}
```

**Cloudflare Tunnel**（无公网 IP）：用自己的域名建命名隧道，把 `cad.example.com` 指向 `http://127.0.0.1:8765`。临时测试可用 `cloudflared tunnel --url http://127.0.0.1:8765`，它会给出一个随机的 `*.trycloudflare.com` 域名，把这个域名填进 `--public-host` 后重启服务。

## 3. 在 ChatGPT 里添加连接器

1. 设置里打开**开发者模式**（Developer mode；不同版本的菜单位置在“应用/连接器 → 高级设置”或“安全”下）。
2. 新建连接器（应用）：名称填 `cad`，MCP 服务器地址填 `https://cad.example.com/mcp/<令牌>`，认证选**不认证**（No authentication）。
3. 新对话里启用这个连接器。模型会先调用 `cad_get_workflow()` 读通用要求，再按任务补读专题。例如单根销出图用 `topics=["shaft","drawing"]`。长文可先用 `topics=["project-workflow#"]` 查目录。

## 注意

- **图纸保存位置**：AI 开工时须在 `cad_change_begin` 传 `output_dir`（当前项目文件夹的绝对路径），图纸保存到那里；它不知道时会问你。
- **套餐**：公开资料说法不一。有说法称 Plus / Pro 的开发者模式只允许只读工具，而建模、出图的核心工具都是写入；完整读写可能需要 Business / Enterprise / Edu。以你账号里的实际表现为准。
- **耗时**：SolidWorks / Creo 单步建模、出图可能较慢，ChatGPT 端的工具调用超时未公开；遇到超时可先在模拟目标上验证流程。
- **本机客户端不受影响**：Claude Code / Codex / Antigravity 仍用 stdio，本机 `--http 127.0.0.1:<端口>` 不加 `--public-host` 时也不强制令牌。
