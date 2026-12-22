"""Read nominal ± limit pairs by glyph position on a SolidWorks vector PDF.

The input text stream may interleave unrelated dimensions. Report unreadable
signs explicitly. A PDF match alone does not verify the native attached edges.
"""
import argparse
import hashlib
import io
import json
import math
import re
from ctypes import byref, c_double
from pathlib import Path

import pypdfium2 as pdf
import pypdfium2.raw as raw


def pairs(glyphs):
    """Use glyph origins in paper mm. PDFium reports clockwise text angles."""
    for char, x, y, angle in glyphs:
        if char != "±":
            continue
        co, si = math.cos(angle), math.sin(angle)
        columns = []
        for symbol, a, b, direction in glyphs:
            along = (a - x) * co - (b - y) * si
            across = (a - x) * si + (b - y) * co
            if (abs(across) <= .25 and abs(along) <= 24 and math.cos(direction - angle) > .9999):
                columns.append((along, symbol))
        columns.sort()
        results = []
        for sign in (-1, 1):
            last = 0
            digits = []
            for distance, symbol in (columns if sign == 1 else reversed(columns)):
                if sign * distance <= 0:
                    continue
                if symbol not in "0123456789." or abs(distance - last) > (4.2 if not digits else 2.2):
                    break
                digits.append(symbol)
                last = distance
            results.append("".join(digits if sign == 1 else reversed(digits)))
        row = dict(sign_position_mm=[round(x, 3), round(y, 3)], angle_deg=round(math.degrees(angle), 2))
        if (sum(abs(offset) < .01 for offset, symbol in columns) == 1
                and all(re.fullmatch(r"\d+(?:\.\d+)?", number) and float(number) > 0 for number in results)):
            row.update(nominal=float(results[0]), limit=float(results[1]))
        else:
            row.update(unresolved=True, fragments=results)
        yield row


def read_pdf(path):
    data = Path(path).read_bytes()
    evidence = []
    with pdf.PdfDocument(io.BytesIO(data)) as doc:
        for index, page in enumerate(doc, 1):
            text = page.get_textpage()
            glyphs = []
            for i in range(text.count_chars()):
                symbol = chr(raw.FPDFText_GetUnicode(text, i))
                if symbol.isspace():
                    continue
                x, y = c_double(), c_double()
                if not raw.FPDFText_GetCharOrigin(text, i, byref(x), byref(y)):
                    raise ValueError(f"unknown glyph position on page {index}")
                glyphs.append((symbol, x.value * 25.4 / 72, y.value * 25.4 / 72, raw.FPDFText_GetCharAngle(text, i)))
            evidence.extend(dict(page=index, **pair) for pair in pairs(glyphs))
            text.close()
            page.close()
    return dict(file=Path(path).name, sha256=hashlib.sha256(data).hexdigest(), marks=evidence)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pdf", type=Path)
    args = parser.parse_args()
    print(json.dumps(read_pdf(args.pdf), ensure_ascii=False, indent=2))
