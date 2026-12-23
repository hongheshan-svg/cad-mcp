"""离线授权：Ed25519 签名的授权码，程序内只含公钥做校验；签发私钥由版权方离线保管（scripts/license_tool.py）。

授权码格式：CADMCP1.<载荷 base64url>.<签名 base64url>
载荷（JSON）：
  lic       授权编号
  customer  客户名称
  edition   版本（standard / pro …）
  issued    签发日 YYYY-MM-DD
  expires   到期日 YYYY-MM-DD，null = 永久
  machines  绑定的机器码列表，空 = 不绑定
  features  功能开关列表（预留）

只有打包后的程序（Nuitka 编译 / 冻结）才强制校验；从源码运行的开发环境不校验。"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import platform
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

PREFIX = "CADMCP1"
# 版权方签发公钥（Ed25519，raw 32 字节 base64）。换钥后旧授权码全部失效。
PUBLIC_KEY_B64 = "pVRYxKwVD8JynqmHqUqTQsuTLyrc0os9Mc1tTCfuaw0="


def _b64e(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _b64d(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def is_packaged() -> bool:
    """打包后的程序（Nuitka 编译或 PyInstaller 冻结）。"""
    return bool(getattr(sys, "frozen", False)) or "__compiled__" in globals()


def config_dir() -> Path:
    """用户配置目录：Windows %APPDATA%\\CadMCP，macOS ~/Library/Application Support/CadMCP，Linux ~/.config/cadmcp。"""
    if sys.platform == "win32":
        base = Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming")
        return base / "CadMCP"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "CadMCP"
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "cadmcp"


def license_path() -> Path:
    return Path(os.environ["CADMCP_LICENSE_FILE"]) if os.environ.get("CADMCP_LICENSE_FILE") else config_dir() / "license.key"


def _raw_machine_id() -> str:
    try:
        if sys.platform == "win32":
            import winreg  # noqa: PLC0415
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography",
                                0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as k:
                return str(winreg.QueryValueEx(k, "MachineGuid")[0])
        if sys.platform == "darwin":
            out = subprocess.run(["ioreg", "-rd1", "-c", "IOPlatformExpertDevice"], capture_output=True, text=True,
                                 timeout=10).stdout
            for line in out.splitlines():
                if "IOPlatformUUID" in line:
                    return line.split("=")[-1].strip().strip('"')
        for p in ("/etc/machine-id", "/var/lib/dbus/machine-id"):
            if Path(p).is_file():
                return Path(p).read_text(encoding="utf-8").strip()
    except Exception:  # noqa: BLE001
        pass
    return platform.node()


def machine_code() -> str:
    """本机机器码（16 位十六进制，四段）：客户激活时发给版权方绑定。不含原始硬件信息。"""
    h = hashlib.sha256(("cadmcp|" + _raw_machine_id()).encode()).hexdigest()[:16].upper()
    return "-".join(h[i:i + 4] for i in range(0, 16, 4))


@dataclass
class LicenseStatus:
    valid: bool
    reason: str
    payload: dict[str, Any] = field(default_factory=dict)

    def summary(self) -> str:
        if not self.valid or not self.payload:
            return self.reason
        p = self.payload
        exp = p.get("expires") or "永久"
        return f"{p.get('customer', '')}（{p.get('edition', '')}，到期 {exp}）"


def sign(payload: dict[str, Any], private_key: Any) -> str:
    """用 Ed25519 私钥签发授权码（只在签发工具里用）。"""
    body = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    return f"{PREFIX}.{_b64e(body)}.{_b64e(private_key.sign(body))}"


def _clean(key: str | None) -> str:
    """从邮件、聊天工具复制的授权码常被折行或夹带空格。"""
    return "".join((key or "").replace("\ufeff", "").replace("\u200b", "").split())


def verify(key: str, public_key_b64: str | None = None, today: date | None = None,
           machine: str | None = None) -> LicenseStatus:
    """校验授权码：签名、到期日、机器绑定。"""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    pk_b64 = public_key_b64 or PUBLIC_KEY_B64
    if pk_b64.startswith("__"):
        return LicenseStatus(False, "本程序未配置授权公钥（构建错误）")
    parts = _clean(key).split(".")
    if len(parts) != 3 or parts[0] != PREFIX:
        return LicenseStatus(False, "授权码格式不正确")
    try:
        body, sig = _b64d(parts[1]), _b64d(parts[2])
        Ed25519PublicKey.from_public_bytes(base64.b64decode(pk_b64)).verify(sig, body)
        payload = json.loads(body)
    except (InvalidSignature, ValueError):
        return LicenseStatus(False, "授权码无效（签名校验失败）")
    exp = payload.get("expires")
    if exp and (today or date.today()) > date.fromisoformat(exp):
        return LicenseStatus(False, f"授权已于 {exp} 到期", payload)
    machines = payload.get("machines") or []
    if machines and (machine or machine_code()) not in machines:
        return LicenseStatus(False, "授权码未绑定本机（机器码不符）", payload)
    return LicenseStatus(True, "有效", payload)


def current() -> LicenseStatus:
    """读取本机已激活的授权（环境变量 CADMCP_LICENSE 优先，其次授权文件）。"""
    key = os.environ.get("CADMCP_LICENSE")
    if not key:
        p = license_path()
        if not p.is_file():
            return LicenseStatus(False, "未激活：请在“授权”页输入授权码")
        key = p.read_text(encoding="utf-8")
    return verify(key)


def activate(key: str) -> LicenseStatus:
    """校验通过后保存授权码到用户配置目录。"""
    st = verify(key)
    if st.valid:
        p = license_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(_clean(key), encoding="utf-8")
    return st


def require() -> LicenseStatus:
    """打包后的程序启动服务前调用：无有效授权时抛 SystemExit。开发环境直接放行。"""
    if not is_packaged():
        return LicenseStatus(True, "开发环境（不校验授权）")
    st = current()
    if not st.valid:
        raise SystemExit(f"cadmcp: {st.reason}。机器码 {machine_code()}")
    return st
