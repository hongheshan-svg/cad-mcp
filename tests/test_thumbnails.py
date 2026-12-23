"""画好的零件、装配要带成品缩略图返回；取不到图不影响建模，旧图不能冒充新结果。"""
import asyncio
import base64
import io
import json
import os
from types import SimpleNamespace

import pytest
from PIL import Image

from cadmcp import thumbnails
from cadmcp.gateway import calllog, server
from cadmcp.gateway.tool_profile import core_server
from cadmcp.ir import PartSpec
from test_output_dir import BASE_PLATE, build, out, sw_svc  # noqa: F401  夹具


def picture(path, color=(90, 120, 160), size=(800, 600)):
    image = Image.new("RGB", size, "white")
    image.paste(color, (100, 100, 300, 300))
    image.save(path)


@pytest.fixture
def client(sw_svc, monkeypatch):  # noqa: F811
    monkeypatch.setattr(server, "_svc", sw_svc[0])
    focused = core_server()
    calllog.watch_rejected(focused)

    def call(name, **arguments):
        answer = asyncio.run(focused.call_tool(name, arguments))
        assert name == "cad_change_begin" or answer.structured_content is None  # 带了结构化结果，ChatGPT 桌面版会丢图
        return json.loads(answer.content[0].text), [c for c in answer.content if c.type == "image"]
    return call


def test_part_build_returns_a_picture(client, out):  # noqa: F811
    begun, none = client("cad_change_begin", project="P", output_dir=str(out))
    assert not none
    result, shown = client("cad_build_part", spec=BASE_PLATE)
    path = os.path.join(begun["model_dir"], BASE_PLATE["name"] + ".thumbnail.png")
    assert [row["path"] for row in result["thumbnails"]] == [path] and "note" not in result["thumbnails"][0]
    with Image.open(io.BytesIO(base64.b64decode(shown[0].data))) as image:
        assert image.size == (640, 480) and shown[0].mime_type == "image/png"
    assert not [n for n in os.listdir(begun["model_dir"]) if n.endswith((".bmp", ".part"))]


def test_release_returns_the_product_picture(client, sw_svc, out):  # noqa: F811
    sw_svc = sw_svc[0]
    client("cad_change_begin", project="P", output_dir=str(out))
    build(sw_svc)
    result, shown = client("cad_change_commit", revision="A")
    assert result["ok"], result
    assert result["thumbnails"][0]["name"] == BASE_PLATE["name"] and len(shown) == 1


@pytest.mark.parametrize("failure", ["raises", "refuses", "blank"])
def test_missing_picture_never_fails_the_build_and_drops_the_old_one(sw_svc, out, monkeypatch, failure):  # noqa: F811
    from fake_sw import FakeMethod

    sw_svc = sw_svc[0]
    sw_svc.change_begin("P", output_dir=str(out))
    first = build(sw_svc)
    assert first["thumbnails"]
    real = FakeMethod.__call__

    def call(self, *args):
        if self._name != "SaveBMP":
            return real(self, *args)
        if failure == "raises":
            raise RuntimeError("no graphics")
        if failure == "blank":
            Image.new("RGB", args[1:], "black").save(args[0], "BMP")
            return True
        return False
    monkeypatch.setattr(FakeMethod, "__call__", call)
    again = sw_svc.build(PartSpec.model_validate(BASE_PLATE))
    assert again["regen"]["status"] == first["regen"]["status"] and "thumbnails" not in again
    assert not list(sw_svc._session().work.glob("*thumbnail*"))


def model(tmp_path, name, kind="part", deps=()):
    file = tmp_path / f"{name}.sldprt"
    file.write_bytes(b"x")
    picture(thumbnails.path_for(tmp_path, name))
    return SimpleNamespace(name=name, kind=kind, deps=set(deps), file=file)


def test_link_works_for_windows_paths_with_spaces():
    from pathlib import PureWindowsPath
    assert thumbnails.markdown("总装", PureWindowsPath(r"D:\CAD测试\总装.thumbnail.png")) == "![总装](D:/CAD测试/总装.thumbnail.png)"
    assert thumbnails.markdown("总装", PureWindowsPath(r"D:\我的 图\a.png")) == "![总装](<D:/我的 图/a.png>)"


def test_product_is_the_top_assembly(tmp_path):
    models = {m.name: m for m in (model(tmp_path, "板"), model(tmp_path, "子装配", "assembly", ["板"]),
                                  model(tmp_path, "总装", "assembly", ["子装配"]))}
    assert [r["name"] for r in thumbnails.products(models)] == ["总装"]
    models.pop("子装配"), models.pop("总装")
    assert [r["name"] for r in thumbnails.products(models)] == ["板"]


def test_picture_older_than_the_model_says_so(tmp_path):
    m = model(tmp_path, "板")
    os.utime(thumbnails.path_for(tmp_path, "板"), (1, 1))
    assert "不是最新" in thumbnails.rows([m])[0]["note"]


def test_images_come_from_finished_jobs_and_survive_bad_files(tmp_path):
    good = thumbnails.path_for(tmp_path, "好")
    picture(good)
    bad = tmp_path / "坏.png"
    bad.write_bytes(b"not a picture")
    listed = [dict(name="坏", path=str(bad)), dict(name="好", path=str(good))]
    assert [n for n, _ in thumbnails.images({"ok": True, "result": {"thumbnails": listed}})] == ["好"]
    assert thumbnails.images({"ok": True}) == [] and thumbnails.images(None) == []


def test_large_picture_is_reduced(tmp_path):
    path = thumbnails.path_for(tmp_path, "噪")
    Image.frombytes("RGB", (800, 600), os.urandom(800 * 600 * 3)).save(path)
    data = thumbnails.images({"thumbnails": [dict(name="噪", path=str(path))]})[0][1]
    assert len(base64.b64decode(data)) <= thumbnails._MAX_BYTES
