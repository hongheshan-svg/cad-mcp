"""发布前的实体干涉检查和图纸签署（模拟工程师本人走查看页签署）。"""
import tempfile
from pathlib import Path

from cadmcp.design import approval
from cadmcp.desktop import review
from cadmcp.gateway import release_gates


def check_assemblies(svc):
    s = svc._session()
    adapter = svc._target(s.target_id).adapter
    if adapter.capabilities().get("interference.exact", "none") == "none":
        return  # 目标做不了精确检查，发布记“未检查”
    for file, name in release_gates.assemblies(svc, s, adapter).items():
        if name in svc._models():
            svc.interference(name)
        elif adapter.verifies_native_edit_interference:
            svc.interference(file=str(s.work / file))


def sign_release(svc):
    """对当前内容做干涉检查、生成签审包并签图纸门。签审包的查看件用占位 PDF，不驱动假 CAD 另行出图。"""
    check_assemblies(svc)
    s = svc._session()
    adapter = svc._target(s.target_id).adapter
    viewed = Path(tempfile.mkdtemp()) / "view.pdf"
    viewed.write_bytes(b"%PDF-1.4 review copy")
    views = {path: [viewed] for path in adapter.native_documents(s.work, ("drawing",))}
    packages = release_gates.prepare(svc, s, adapter, views)
    for package in packages:
        opened = review.open_review(approval.service_root(svc), package["project"], "drawings")
        rows = opened.review.pending
        review.sign(opened, "张工", review.Form(
            decisions={r["key"]: "接受" for r in rows}, reasons={r["key"]: "已核对" for r in rows},
            limits_accepted=True, code=opened.code))


def sign_release_with_clear_assemblies(svc, monkeypatch):
    """假 CAD 搭出的装配引用关系做不了原生干涉测量时用：只替换测量结果为无干涉，记录、签审包和签署照走。"""
    with monkeypatch.context() as patch:
        patch.setattr(svc, "_measure_interference", lambda name=None, **_: {"method": "exact", "interferences": []})
        sign_release(svc)
