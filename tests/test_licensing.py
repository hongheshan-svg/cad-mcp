"""离线授权：签名、到期、机器绑定、激活保存、打包后强制校验（用临时密钥，不碰签发私钥）。"""
import base64
from datetime import date

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from cadmcp import licensing as L


@pytest.fixture()
def keys(monkeypatch, tmp_path):
    k = Ed25519PrivateKey.generate()
    pub = base64.b64encode(k.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)).decode()
    monkeypatch.setattr(L, "PUBLIC_KEY_B64", pub)
    monkeypatch.setenv("CADMCP_LICENSE_FILE", str(tmp_path / "license.key"))
    monkeypatch.delenv("CADMCP_LICENSE", raising=False)
    return k


def _key(k, **kw):
    return L.sign({"lic": "T1", "customer": "客户", "edition": "standard", "issued": "2026-11-30",
                   "expires": None, "machines": [], "features": [], **kw}, k)


def test_valid_expired_bound_tampered(keys):
    assert L.verify(_key(keys)).valid
    st = L.verify(_key(keys, expires="2026-12-31"), today=date(2027, 1, 1))
    assert not st.valid and "到期" in st.reason
    assert L.verify(_key(keys, machines=["AAAA-BBBB-CCCC-DDDD"]), machine="AAAA-BBBB-CCCC-DDDD").valid
    assert not L.verify(_key(keys, machines=["AAAA-BBBB-CCCC-DDDD"]), machine="1111-2222-3333-4444").valid
    head, body, sig = _key(keys).split(".")
    forged = L._b64e(L._b64d(body).replace("standard".encode(), "pro".encode()))
    assert not L.verify(f"{head}.{forged}.{sig}").valid  # 改载荷签名不符
    assert not L.verify(_key(Ed25519PrivateKey.generate())).valid  # 别的私钥签的
    assert not L.verify("garbage").valid


def test_activate_and_require(keys, monkeypatch):
    assert not L.current().valid
    assert L.activate(_key(keys)).valid and L.current().valid
    monkeypatch.setattr(L, "is_packaged", lambda: True)
    assert L.require().valid
    L.license_path().unlink()
    with pytest.raises(SystemExit, match="机器码"):
        L.require()
    monkeypatch.setattr(L, "is_packaged", lambda: False)
    assert L.require().valid  # 开发环境不校验


def test_machine_code_format():
    mc = L.machine_code()
    assert len(mc) == 19 and mc.count("-") == 3 and mc == L.machine_code()


def test_embedded_public_key_configured():
    assert not L.PUBLIC_KEY_B64.startswith("__") and len(base64.b64decode(L.PUBLIC_KEY_B64)) == 32


def test_key_copied_from_mail_with_line_breaks_still_activates(keys):
    key = _key(keys)
    folded = "\ufeff" + "\r\n".join(key[i:i + 40] for i in range(0, len(key), 40)) + " \n"
    assert L.activate(folded).valid and L.license_path().read_text(encoding="utf-8") == key
