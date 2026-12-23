"""成品缩略图：真实 CAD 存盘后截一张等轴测图，随建模、装配和发布结果返回给 AI 和用户。

图在 `<模型目录>/<模型名>.thumbnail.png`，只供查看，不作为检查依据。取不到图不影响建模。"""
from __future__ import annotations

import base64
import io
import logging
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from . import platform_files

log = logging.getLogger("cadmcp.sw")
SIZE = (800, 600)
SUFFIX = ".thumbnail.png"
_SENT = (640, 480)      # 发给 AI 客户端的尺寸，原图留在磁盘上
MAX_IMAGES = 4
_MAX_BYTES = 300_000


def path_for(folder: Path, name: str) -> Path:
    return folder / f"{name}{SUFFIX}"


def store(bitmap: Path, target: Path) -> None:
    """CAD 截出的 BMP 转成 PNG。整张一个颜色（窗口最小化、显卡没画出来）时不留图。"""
    from PIL import Image

    with Image.open(bitmap) as source:
        picture = source.convert("RGB")
    if all(low == high for low, high in picture.getextrema()):
        raise ValueError("截到的是空白画面")
    part = target.with_name(target.name + ".part")
    try:
        picture.save(part, "PNG", optimize=True)
        part.replace(target)
    finally:
        part.unlink(missing_ok=True)
    platform_files.record(target)


def rows(models: Iterable[Any]) -> list[dict[str, Any]]:
    """这些模型现有的缩略图。模型在截图之后又存过盘的，注明图可能不是最新。"""
    found = []
    for model in models:
        path = path_for(model.file.parent, model.name)
        try:
            taken = path.stat().st_mtime
            newer = model.file.stat().st_mtime
        except OSError:
            continue
        found.append({"name": model.name, "kind": model.kind, "path": str(path), "markdown": markdown(model.name, path),
                      **({"note": "模型后来又改过，这张图可能不是最新"} if newer > taken + 2 else {})})
    return found


def markdown(name: str, path: Path) -> str:
    """贴进回答就能显示的本机图片链接。Windows 路径用正斜杠，有空格或括号时加尖括号。"""
    link = str(path).replace("\\", "/")
    return f"![{name}]({f'<{link}>' if set(link) & set(' ()') else link})"


def products(models: dict[str, Any]) -> list[dict[str, Any]]:
    """成品：没有被别的装配用到的总装；没有装配时是各零件。"""
    built = [m for m in models.values() if m.kind in ("part", "assembly")]
    used = {name for m in built for name in m.deps}
    top = [m for m in built if m.kind == "assembly" and m.name not in used]
    return rows((top or built)[:MAX_IMAGES])


def images(result: Any) -> list[tuple[str, str]]:
    """结果里列出的缩略图：(模型名, base64 PNG)。后台任务的结果在 result.result 里。"""
    if not isinstance(result, dict):
        return []
    listed = result.get("thumbnails")
    if not listed and isinstance(result.get("result"), dict):
        listed = result["result"].get("thumbnails")
    out = []
    for row in (listed or [])[:MAX_IMAGES]:
        try:
            out.append((row["name"], _encode(Path(row["path"]))))
        except Exception as exc:  # noqa: BLE001  图只是附带的，读不了不能让调用失败
            log.warning("缩略图没有附上 %s：%s: %s", row, type(exc).__name__, exc)
    return out


def _encode(path: Path) -> str:
    from PIL import Image

    with Image.open(path) as source:
        picture = source.convert("RGB")
    size = _SENT
    while True:
        picture.thumbnail(size)
        stream = io.BytesIO()
        picture.save(stream, "PNG", optimize=True)
        if stream.tell() <= _MAX_BYTES or size[0] <= 160:
            return base64.b64encode(stream.getvalue()).decode("ascii")
        size = (size[0] * 3 // 4, size[1] * 3 // 4)
