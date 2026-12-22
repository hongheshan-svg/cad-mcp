# 真机证据

把接口元素登记为稳定（`src/cadmcp/data/interface_stability.yaml`）需要本目录下的一份 `*.json`。
目前没有任何证据，所以没有任何触碰 CAD 的元素是稳定的。

```json
{
  "adapter": "solidworks",
  "commit": "<运行时的提交哈希>",
  "elements": ["tool:cad_build_part"]
}
```

- `adapter`：`solidworks` 或 `creo` 真机。可以直接放 `scripts/win/verify_interface.py` 报告里的 `adapter` 段；模拟目标不算。
- `commit`：以提交哈希开头。
- `elements`：这次运行实际验证过的元素，逐个列；`<类>:*` 通配不算。

门禁只能核对格式，内容真假靠评审：改本目录、登记表和绊线测试的提交要单独审。
不要写入客户名、项目代号、人名、机器名等信息。
