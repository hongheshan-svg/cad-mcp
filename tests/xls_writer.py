"""现写最小的 .xls（BIFF8 + OLE 复合文件），供测试用；不为测试另加依赖。"""
import struct

# 单元格样式号：0 常规，1 日期，2 百分比，3 带单位，4 删除线，5 黄底，6 自定义日期时间
FORMATS = {164: '0"s"', 165: 'yyyy"年"m"月"d"日"\\ h:mm'}
STYLES = [(0, 0, 0), (0, 14, 0), (0, 10, 0), (0, 164, 0), (1, 0, 0), (0, 0, 13), (0, 165, 0)]  # 字体、格式、底色


def rec(code, data=b""):
    return struct.pack("<HH", code, len(data)) + data


def text(value, width="<H"):
    return struct.pack(width, len(value)) + b"\x01" + value.encode("utf-16-le")


def anchor(row, col):
    """绘图记录：一个形状容器，左上角在 (row, col)（从 0 起）。"""
    place = struct.pack("<HHI9H", 0, 0xF010, 18, 0, col, 0, row, 0, col + 1, 0, row + 1, 0)
    return struct.pack("<HHI", 0xF, 0xF004, len(place)) + place


def obj(kind, number):
    return rec(0x5D, struct.pack("<HHHHH12x", 0x15, 18, kind, number, 0) + struct.pack("<HH", 0, 0))


def cell(row, col, value, style=0):
    """值：str、数字、bool、("e", 错误码)、("f", 缓存值或 None)。"""
    head = struct.pack("<HHH", row, col, 15 + style)
    if isinstance(value, tuple) and value[0] == "f":
        result = b"\x03\0\0\0\0\0\xff\xff" if value[1] is None else struct.pack("<d", value[1])
        return rec(0x06, head + result + struct.pack("<HIH", 0, 0, 3) + b"\x1e\x01\x00")
    if isinstance(value, (bool, tuple)):
        code = value[1] if isinstance(value, tuple) else int(value)
        return rec(0x205, head + bytes([code, isinstance(value, tuple)]))
    if isinstance(value, str):
        return rec(0x204, head + text(value))
    return rec(0x203, head + struct.pack("<d", value))


def ole(stream, name="Workbook"):
    """512 字节扇区的复合文件：分配表 1 个扇区起，目录 1 个扇区，其余放一个数据流。"""
    stream = stream.ljust(4096, b"\0")
    stream += b"\0" * (-len(stream) % 512)
    count = len(stream) // 512
    tables = (count + 2 + 127) // 128 + 1
    fat = [0xFFFFFFFD] * tables + [0xFFFFFFFE] + [tables + 2 + i for i in range(count - 1)] + [0xFFFFFFFE]
    fat += [0xFFFFFFFF] * (tables * 128 - len(fat))

    def entry(label, kind, child, start, size):
        raw = label.encode("utf-16-le") + b"\0\0" if label else b""
        return (raw.ljust(64, b"\0") + struct.pack("<HBBiii", len(raw), kind, 1, -1, -1, child) + b"\0" * 36
                + struct.pack("<iII", start, size, 0))

    header = (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\0" * 16 + struct.pack("<HHHHH", 0x3E, 3, 0xFFFE, 9, 6) + b"\0" * 10
              + struct.pack("<IIIIiIiI", tables, tables, 0, 4096, -2, 0, -2, 0)
              + struct.pack("<109i", *range(tables), *[-1] * (109 - tables)))
    folder = entry("Root Entry", 5, 1, -2, 0) + entry(name, 2, -1, tables + 1, len(stream)) + entry("", 0, -1, 0, 0) * 2
    return header + struct.pack(f"<{len(fat)}I", *fat) + folder + stream


def sheet(cells=(), merges=(), hidden_rows=(), hidden_cols=(), extra=b""):
    """cells：[(行, 列, 值[, 样式])]，行列从 0 起；merges：[(行1, 行2, 列1, 列2)]。"""
    body = b"".join(rec(0x7D, struct.pack("<HHHHHH", c, c, 2000, 15, 1, 0)) for c in hidden_cols)
    body += rec(0x200, struct.pack("<IIHHH", 0, 1 + max([x[0] for x in cells], default=0), 0, 20, 0))
    body += b"".join(rec(0x208, struct.pack("<HHHHHHI", r, 0, 20, 300, 0, 0, 0x120)) for r in hidden_rows)
    body += b"".join(cell(*x) for x in cells)
    if merges:
        body += rec(0xE5, struct.pack("<H", len(merges)) + b"".join(struct.pack("<4H", *m) for m in merges))
    return rec(0x809, struct.pack("<HHHHII", 0x600, 0x10, 0, 0, 0, 6)) + body + extra + rec(0x0A)


def make_xls(path, sheets, *, date1904=False, before=b""):
    """sheets：[(名称, 状态 0/1/2, 类型 0=工作表 2=图表, 表的记录流)]。"""
    head = rec(0x809, struct.pack("<HHHHII", 0x600, 5, 0, 0, 0, 6)) + before + rec(0x42, struct.pack("<H", 1200))
    head += rec(0x22, struct.pack("<H", date1904))
    for strike in (0, 8, 0, 0):
        head += rec(0x31, struct.pack("<HHHHHBBBB", 200, strike, 0x7FFF, 400, 0, 0, 0, 0, 0) + text("Arial", "<B"))
    head += b"".join(rec(0x41E, struct.pack("<H", k) + text(v)) for k, v in FORMATS.items())
    for number, (font, form, fill) in enumerate([(0, 0, 0)] * 15 + STYLES):
        kind = 0xFFF5 if number < 15 else 1
        head += rec(0xE0, struct.pack("<HHHBBBBIIH", font, form, kind, 0x20, 0, 0, 0xFC, 0,
                                      (1 << 26) if fill else 0, fill | 64 << 7))
    names = [text(name, "<B") for name, *_ in sheets]
    at, bounds = len(head) + sum(4 + 6 + len(n) for n in names) + 4, b""
    for name, (_, state, kind, body) in zip(names, sheets):
        bounds += rec(0x85, struct.pack("<IBB", at, state, kind) + name)
        at += len(body)
    path.write_bytes(ole(head + bounds + rec(0x0A) + b"".join(s[3] for s in sheets)))
    return path
