"""接入前自检：平台的契约测试套件。实现了新能力并在 capabilities() 声明后，它会自动开始检查那项能力。

模板原样时本测试失败（未达接入最低要求：零件建模 + 出图）——这是预期的，实现第 3、5 步后才会通过。"""
from cadmcp.sdk import check_adapter

from cadmcp_example_cad.adapter import ExampleCadAdapter


def test_contract(tmp_path):
    report = check_adapter(lambda: ExampleCadAdapter("1.0"), tmp_path)
    assert report.ok, report.text()
