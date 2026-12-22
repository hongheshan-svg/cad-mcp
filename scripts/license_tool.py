"""授权码签发工具（版权方内部使用，不随安装包分发）。

  uv run python scripts/license_tool.py keygen                 # 生成签发密钥对：私钥写到仓库外，公钥写进 src/cadmcp/licensing.py
  uv run python scripts/license_tool.py issue --customer 某某公司 --days 365 [--machine XXXX-XXXX-XXXX-XXXX ...]
                                                [--edition standard] [--lic 编号]
  uv run python scripts/license_tool.py check <授权码>

私钥位置：环境变量 CADMCP_LICENSE_PRIVATE_KEY，缺省 ~/.cadmcp-license/ed25519_private.pem。
私钥丢失就无法再签发与现有公钥匹配的授权码；泄露则任何人都能签发——离线备份、不要放进仓库。"""
from __future__ import annotations

import argparse
import base64
import os
import re
import sys
import uuid
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from cadmcp import licensing  # noqa: E402

LIC_PY = ROOT / "src" / "cadmcp" / "licensing.py"


def key_path() -> Path:
    return Path(os.environ.get("CADMCP_LICENSE_PRIVATE_KEY") or Path.home() / ".cadmcp-license" / "ed25519_private.pem")


def load_private():
    from cryptography.hazmat.primitives.serialization import load_pem_private_key
    p = key_path()
    if not p.is_file():
        raise SystemExit(f"找不到签发私钥 {p}，先运行 keygen")
    return load_pem_private_key(p.read_bytes(), password=None)


def keygen(force: bool) -> None:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    p = key_path()
    if ROOT in p.resolve().parents:
        raise SystemExit("私钥不能放在仓库目录里")
    if p.exists() and not force:
        raise SystemExit(f"{p} 已存在；重新生成会让已签发的授权码全部失效，确需如此加 --force")
    k = Ed25519PrivateKey.generate()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(k.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                  serialization.NoEncryption()))
    os.chmod(p, 0o600)
    pub = base64.b64encode(k.public_key().public_bytes(serialization.Encoding.Raw,
                                                       serialization.PublicFormat.Raw)).decode()
    s = LIC_PY.read_text(encoding="utf-8")
    s = re.sub(r'PUBLIC_KEY_B64 = "[^"]*"', f'PUBLIC_KEY_B64 = "{pub}"', s, count=1)
    LIC_PY.write_text(s, encoding="utf-8")
    print(f"私钥：{p}（请离线备份）\n公钥已写入 {LIC_PY.relative_to(ROOT)}：{pub}")


def issue(a) -> None:
    payload = {"lic": a.lic or uuid.uuid4().hex[:12].upper(), "customer": a.customer, "edition": a.edition,
               "issued": date.today().isoformat(),
               "expires": (date.today() + timedelta(days=a.days)).isoformat() if a.days else None,
               "machines": [m.upper() for m in a.machine], "features": a.feature}
    key = licensing.sign(payload, load_private())
    st = licensing.verify(key, machine=(payload["machines"] or [None])[0])
    if not st.valid:
        raise SystemExit(f"签出的授权码自检失败：{st.reason}（licensing.py 里的公钥与私钥不匹配？）")
    print(key)


def main() -> None:
    ap = argparse.ArgumentParser(prog="license_tool")
    sub = ap.add_subparsers(dest="cmd", required=True)
    g = sub.add_parser("keygen")
    g.add_argument("--force", action="store_true")
    i = sub.add_parser("issue")
    i.add_argument("--customer", required=True)
    i.add_argument("--days", type=int, default=365, help="有效天数，0 = 永久")
    i.add_argument("--machine", action="append", default=[], help="绑定机器码（可多次）")
    i.add_argument("--edition", default="standard")
    i.add_argument("--feature", action="append", default=[])
    i.add_argument("--lic")
    c = sub.add_parser("check")
    c.add_argument("key")
    a = ap.parse_args()
    if a.cmd == "keygen":
        keygen(a.force)
    elif a.cmd == "issue":
        issue(a)
    else:
        st = licensing.verify(a.key, machine=None)
        print(st.valid, st.reason, st.payload)


if __name__ == "__main__":
    main()
