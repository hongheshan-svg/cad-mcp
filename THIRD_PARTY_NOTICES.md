# 第三方组件许可声明

CadMCP 安装包包含以下第三方开源组件，各组件按其各自许可证授权（与 CadMCP 本身的商业许可无关）。版本为本清单生成时的锁定版本，以安装包实际附带的为准。

## 需特别遵守的组件

- **Qt / PySide6 / Shiboken6（LGPL-3.0）**：以动态库形式随安装包分发（未静态链接、未修改）。用户有权用自行构建的兼容版本替换安装目录中的 Qt / PySide6 库；可从 https://download.qt.io/ 与 https://code.qt.io/ 获取对应源代码，或联系我们索取。LGPL-3.0 全文：`licenses/LGPL-3.0.txt`（其引用的 GPL-3.0 见 `licenses/GPL-3.0.txt`）。
- **Python 运行时（PSF License 2.0）**：安装包内含 CPython 运行时库。https://docs.python.org/3/license.html
- **Nuitka（Apache-2.0）**：构建工具，编译产物中含其运行时支持代码。https://nuitka.net/
- **certifi（MPL-2.0）**：CA 证书包，未修改；源代码 https://github.com/certifi/python-certifi
- **xlrd 2.0.2（BSD，含早期 BSD-4-Clause 部分）**：读取旧版 .xls，未修改。许可文本 `licenses/xlrd.txt`。按其要求声明：This product includes software developed by David Giffin <david@giffin.org>.
- Windows 安装包另含 **pywin32**、**creopyson**（SolidWorks / Creo 接口），许可以各包附带的许可文件为准。

## Open CASCADE 与读取 STEP 的组件

读取产品 STEP 用到以下组件，全部以独立动态库随包分发（未静态链接、未修改），许可文本在安装目录的 `licenses\` 下。

- **Open CASCADE Technology 8.0（LGPL-2.1，附 Open CASCADE 例外）**：本软件使用 Open CASCADE Technology 提供的功能。动态库为 `TK*`（Windows 在 `cadquery_ocp_novtk.libs\`，文件名带内容摘要后缀）。许可文本 `licenses/LGPL-2.1.txt`、`licenses/OCCT_LGPL_EXCEPTION.txt`。源代码：https://github.com/Open-Cascade-SAS/OCCT ，对应版本的源码也可向我们索取。
- **cadquery-ocp-novtk 8.0.1.1.0（OCP，Python 绑定，Apache-2.0）**：https://github.com/CadQuery/OCP
- **FreeImage 3（按 FreeImage Public License 1.0 分发）**：未修改。许可文本 `licenses/FreeImage-FIPL-1.0.txt`；源代码：https://freeimage.sourceforge.io/ ，也可向我们索取。
- **LibRaw（按 LGPL-2.1 分发）**：https://www.libraw.org/ 。许可文本同上 `licenses/LGPL-2.1.txt`。
- **FreeType（按 FreeType License）**：Portions of this software are copyright © The FreeType Project (https://freetype.org). All rights reserved.
- **libjpeg / libjpeg-turbo**：this software is based in part on the work of the Independent JPEG Group.
- 其余随 OCP 分发的动态库均为宽松许可：libtiff、libpng、zlib、zstd、liblzma（0BSD）、libdeflate、{fmt}、lcms2、OpenJPEG、OpenJPH、OpenEXR、Imath、libwebp、jxrlib、LERC（Apache-2.0）；Windows 另含微软 Visual C++ 运行库（msvcp140、vcomp140，按微软再发行条款）。

**替换动态库（LGPL-2.1 第 6 条）**：用户可以用接口兼容的自行构建版本替换安装目录中的上述动态库，保持文件名不变即可；为调试自己修改过的库而对本软件做的必要反向工程不受本软件许可协议限制。Qt / PySide6 同样适用。

## 全部 Python 依赖

| 组件 | 版本 | 许可证 | 主页 |
|---|---|---|---|
| absl-py | 2.5.1 | Apache-2.0 | https://github.com/abseil/abseil-py |
| annotated-types | 0.8.0 | MIT | https://github.com/annotated-types/annotated-types |
| anyio | 4.16.0 | MIT | https://anyio.readthedocs.io/en/latest/ |
| attrs | 26.1.0 | MIT | https://www.attrs.org/ |
| cadquery-ocp-novtk | 8.0.1.1.0 | Apache-2.0（Open CASCADE 部分 LGPL-2.1，见上） | https://github.com/CadQuery/OCP |
| cadquery-ocp-proxy | 8.0.1.1.0 | Apache-2.0 | https://github.com/CadQuery/OCP |
| certifi | 2026.11.20 | Mozilla Public License 2.0 (MPL 2.0) | https://github.com/certifi/python-certifi |
| cffi | 2.1.1 | MIT-0 | https://cffi.readthedocs.io/ |
| charset-normalizer | 3.5.3 | MIT | https://github.com/jawah/charset_normalizer |
| click | 8.5.1 | BSD-3-Clause | https://click.palletsprojects.com/page/changes/ |
| creopyson | 0.7.8 | MIT | https://github.com/Zepmanbc/creopyson |
| cryptography | 50.0.2 | Apache-2.0 OR BSD-3-Clause | https://cryptography.io/en/latest/changelog/ |
| h11 | 0.16.0 | MIT License | https://github.com/python-hyper/h11 |
| httpcore | 1.0.9 | BSD-3-Clause | https://www.encode.io/httpcore |
| httpcore2 | 2.16.2 | BSD-3-Clause | https://github.com/pydantic/httpx2/blob/main/src/httpcore2/CHANGELOG.md |
| httpx | 0.29.0 | BSD-3-Clause | https://github.com/encode/httpx/blob/master/CHANGELOG.md |
| httpx2 | 2.16.2 | BSD-3-Clause | https://github.com/pydantic/httpx2/blob/main/src/httpx2/CHANGELOG.md |
| idna | 3.20 | BSD-3-Clause | https://github.com/kjd/idna/blob/master/HISTORY.md |
| immutabledict | 4.3.1 | MIT | https://github.com/Corpus-Forge/immutabledict |
| jsonschema | 4.26.0 | MIT | https://github.com/python-jsonschema/jsonschema |
| jsonschema-specifications | 2025.9.1 | MIT | https://jsonschema-specifications.readthedocs.io/ |
| mcp | 2.3.0 | MIT License | https://modelcontextprotocol.io |
| mcp-types | 2.3.0 | MIT License | https://modelcontextprotocol.io |
| numpy | 2.5.5 | BSD-3-Clause（及所附组件许可） | https://numpy.org |
| opentelemetry-api | 1.45.2 | Apache-2.0 | https://github.com/open-telemetry/opentelemetry-python/tree/main/opentelemetry-api |
| ortools | 9.15.6755 | Apache-2.0 | https://developers.google.com/optimization/ |
| pandas | 3.1.2 | BSD-3-Clause | https://pandas.pydata.org |
| pillow | 13.0.0 | MIT-CMU | https://pillow.readthedocs.io/en/stable/releasenotes/index.html |
| protobuf | 6.33.6 | BSD-3-Clause | https://developers.google.com/protocol-buffers/ |
| pycparser | 3.12 | BSD-3-Clause | https://github.com/eliben/pycparser |
| pydantic | 2.14.4 | MIT | https://github.com/pydantic/pydantic |
| pydantic_core | 2.50.5 | MIT | https://github.com/pydantic/pydantic |
| PyJWT | 2.15.1 | MIT | https://github.com/jpadilla/pyjwt |
| pypdfium2 | 5.15.2 | BSD-3-Clause, Apache-2.0, dependency licenses | https://github.com/pypdfium2-team/pypdfium2 |
| PySide6_Essentials | 6.12.0 | LGPL-3.0-only OR GPL-2.0-only OR GPL-3.0-only | https://pyside.org |
| python-dateutil | 4.0.0 | BSD-3-Clause | https://github.com/dateutil/dateutil |
| python-multipart | 0.0.34 | Apache-2.0 | https://github.com/Kludex/python-multipart |
| pywin32 | 312 | PSF-2.0 | https://github.com/mhammond/pywin32 |
| PyYAML | 6.0.4 | MIT License | https://pyyaml.org/ |
| referencing | 0.37.0 | MIT | https://referencing.readthedocs.io/ |
| requests | 2.34.2 | Apache-2.0 | https://requests.readthedocs.io |
| rpds-py | 2026.9.1 | MIT | https://rpds.readthedocs.io/ |
| shiboken6 | 6.12.0 | LGPL-3.0-only OR GPL-2.0-only OR GPL-3.0-only | https://pyside.org |
| sse-starlette | 3.7.1 | BSD-3-Clause | https://github.com/sysid/sse-starlette |
| starlette | 1.10.0 | BSD-3-Clause | https://github.com/Kludex/starlette |
| truststore | 0.10.5 | MIT | https://truststore.readthedocs.io |
| typing-inspection | 0.4.5 | MIT | https://github.com/pydantic/typing-inspection |
| typing_extensions | 4.16.0 | PSF-2.0 | https://github.com/python/typing_extensions/issues |
| tzdata | 2026.6 | Apache-2.0 | https://github.com/python/tzdata |
| urllib3 | 2.8.0 | MIT | https://urllib3.readthedocs.io |
| uvicorn | 0.54.0 | BSD-3-Clause | https://uvicorn.dev/release-notes |
| xlrd | 2.0.2 | BSD-3-Clause、BSD-4-Clause（见上） | https://github.com/python-excel/xlrd |

各组件许可证全文见其源码仓库或安装目录中随包附带的许可文件。
