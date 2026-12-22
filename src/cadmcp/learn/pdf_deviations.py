"""Read spatially stacked signed deviations without trusting PDF stream order."""
from __future__ import annotations

import hashlib
import math
import re
from collections import Counter
from contextlib import closing
from dataclasses import dataclass
from decimal import Decimal

from ..pdf_delivery import MM_PER_POINT, _PDFIUM_LOCK, _visible_pdf_text

_NUMBER = re.compile(r"[+-]?(?:[0-9]{1,9}(?:\.[0-9]{1,9})?|\.[0-9]{1,9})")


@dataclass(frozen=True)
class Run:
    text: str
    angle: int
    box: tuple
    overlay: bool = False

    @property
    def local(self):
        x, y, r, t = self.box
        return {0: (x, y, r, t), 90: (y, -r, t, -x), 180: (-r, -t, -x, -y), 270: (-t, x, -y, r)}[self.angle]


def _numbers(page):
    import pypdfium2 as pdfium
    import pypdfium2.raw as raw

    if page.get_rotation():
        raise ValueError("page rotation is unsupported; use an unrotated export")
    w, h = page.get_size()
    with closing(page.get_textpage()) as tp:
        for i, obj in enumerate(page.get_objects(filter=[raw.FPDF_PAGEOBJ_TEXT], textpage=tp)):
            if i >= 20000:
                raise ValueError("too many text objects on PDF page")
            overlay = raw.FPDFTextObj_GetTextRenderMode(obj.raw) == raw.FPDF_TEXTRENDERMODE_INVISIBLE
            if not overlay and not _visible_pdf_text(obj):
                continue
            try:
                value = obj.extract().strip().replace("−", "-")
            except (pdfium.PdfiumError, UnicodeError):
                continue
            zero_through = bool(re.fullmatch(r"0\s+通", value))
            if not zero_through and value not in ("+", "-") and not _NUMBER.fullmatch(value):
                continue
            m = obj.get_matrix()
            if not (m.a*m.d-m.b*m.c > 0):
                continue
            angle = math.degrees(math.atan2(m.b, m.a))
            quarter = round(angle/90)*90
            if abs(angle-quarter) > .1 or abs(m.a*m.c+m.b*m.d) > .002*math.hypot(m.a, m.b)*math.hypot(m.c, m.d):
                continue
            x, y, r, t = obj.get_bounds()
            if 0 <= x < r <= w and 0 <= y < t <= h:
                if zero_through:
                    # The exporter puts a lower zero and the through-hole suffix
                    # in a single object. Use just the zero's printed glyph box.
                    index = raw.FPDFText_GetCharIndexAtPos(tp.raw, x, (y+t)/2, (t-y)*.35, (t-y)*.35)
                    if (quarter != 0 or index < 0 or raw.FPDFText_GetUnicode(tp.raw, index) != ord("0")):
                        continue
                    glyph = tp.get_charbox(index)
                    if not (x-.1 <= glyph[0] < glyph[2] <= r+.1 and y-.1 <= glyph[1] < glyph[3] <= t+.1):
                        continue
                    yield Run("0", 0, glyph, overlay)
                else:
                    yield Run(value, quarter % 360, (x, y, r, t), overlay)


def _attach_signs(items):
    """A separate sign must precede one number on the same local baseline."""
    signs = [row for row in items if row.text in ("+", "-")]
    numbers = [row for row in items if row.text not in ("+", "-")]
    if len(signs)*len(numbers) > 2_000_000:
        raise ValueError("too many detached signs")
    links = {}
    for sign in signs:
        _, y, r, t = sign.local
        matches = []
        for i, row in enumerate(numbers):
            if row.overlay != sign.overlay or row.angle != sign.angle or row.text.startswith(("+", "-")):
                continue
            a, b, _, d = row.local
            if -.05*(d-b) <= a-r <= .38*(d-b) and abs((d+b)-(t+y)) <= .55*(d-b):
                matches.append(i)
        if len(matches) == 1:
            links.setdefault(matches[0], []).append(sign)
    for i, row in enumerate(numbers):
        if i not in links:
            yield row
        elif len(links[i]) == 1:
            sign, = links[i]
            bounds = tuple(op(a, b) for op, a, b in zip((min, min, max, max), row.box, sign.box))
            yield Run(sign.text + row.text, row.angle, bounds, row.overlay)


def _matches(nominal, deviations):
    x, y, r, t = nominal.local
    height = t-y
    center = (t+y)/2
    upper, lower, high, baseline = [], [], [], []
    for index, row in deviations:
        if row.angle != nominal.angle or row.overlay != nominal.overlay:
            continue
        a, b, _, d = row.local
        if not (-.1*height <= a-r <= 1.4*height and .32*height <= d-b <= 1.05*height):
            continue
        offset = ((b+d)/2-center)/height
        if .08 <= abs(offset) <= .95:
            (upper if offset > 0 else lower).append(index)
        # SW may align the lower deviation with the nominal baseline.
        # The zero can be above a negative value or below a positive one.
        # The caller still requires one signed value and a unique pairing.
        elif .95 < offset <= 1.65:
            high.append(index)
        elif abs(offset) <= .08:
            baseline.append(index)
    if high and baseline:
        return upper + high, lower + baseline
    return upper, lower


def inspect_runs(runs):
    deviations = [(i, row) for i, row in enumerate(runs) if row.text.startswith(("+", "-")) or not Decimal(row.text)]
    if len(runs) * len(deviations) > 2_000_000:
        raise ValueError("too many numeric candidates on PDF page")
    proposals, usage = [], Counter()
    for row in runs:
        if row.text.startswith(("+", "-")) or Decimal(row.text) <= 0:
            continue
        upper, lower = _matches(row, deviations)
        if upper and lower:
            usage.update(upper + lower)
            proposals.append((row, upper, lower))
    readings = []
    for row, upper, lower in proposals:
        if len(upper) != 1 or len(lower) != 1 or usage[upper[0]] != 1 or usage[lower[0]] != 1:
            continue
        a, b = runs[upper[0]], runs[lower[0]]
        hi, lo = Decimal(a.text), Decimal(b.text)
        height = row.local[3]-row.local[1]
        if (abs(a.local[0]-b.local[0]) > (.85 if not hi or not lo else .45)*height or a.local[1] < b.local[3]-.08*height
                or max(a.local[3]-a.local[1], b.local[3]-b.local[1]) >
                1.5*min(a.local[3]-a.local[1], b.local[3]-b.local[1])):
            continue
        if not (a.text.startswith(("+", "-")) or b.text.startswith(("+", "-"))):
            continue
        readings.append(dict(nominal=row.text, upper=a.text, lower=b.text, direction_deg=row.angle,
                             source="invisible_overlay" if row.overlay else "printed_text",
                             status="reversed_limits" if hi < lo else "equal_limits" if hi == lo else "ordered",
                             boxes_mm={name: [round(x*MM_PER_POINT, 4) for x in item.box]
                                       for name, item in (("nominal", row), ("upper", a), ("lower", b))}))
    readings.sort(key=lambda v: (-v["boxes_mm"]["nominal"][1], v["boxes_mm"]["nominal"][0]))
    return dict(readings=readings, rejected_groups=len(proposals)-len(readings),
                reversed_count=sum(v["status"] == "reversed_limits" for v in readings),
                numeric_objects=len(runs), unconfirmed_groups=0, complete_verified=False, production_release=False, status="hold")


def _check_overlay(page, report):
    """Ink can corroborate position, never the numeric content of a hidden text layer."""
    rows = [row for row in report["readings"] if row["source"] == "invisible_overlay"]
    if not rows:
        return
    width, height = page.get_size()
    scale = min(5., math.sqrt(8_000_000/(width*height)))
    if scale < 1 or max(width, height)*scale > 12000:
        raise ValueError("page too large for bounded overlay comparison")
    with closing(page.render(scale=scale, grayscale=True)) as bitmap:
        image = bitmap.to_pil()
        for row in rows:
            for bounds in row["boxes_mm"].values():
                x, y, right, top = [v/MM_PER_POINT for v in bounds]
                region = image.crop((math.floor(x*scale), math.floor((height-top)*scale),
                                     math.ceil(right*scale), math.ceil((height-y)*scale)))
                pixels = region.width * region.height
                if pixels < 24 or sum(region.histogram()[:200]) < max(4, pixels*.02):
                    row["source"] = "unconfirmed_overlay"
                    break
            else:
                row["source"] = "overlay_with_ink"
    report["unconfirmed_groups"] = sum(row["source"] == "unconfirmed_overlay" for row in rows)
    report["readings"] = [r for r in report["readings"] if r["source"] != "unconfirmed_overlay"]
    report["reversed_count"] = sum(r["status"] == "reversed_limits" for r in report["readings"])


def inspect_pdf_deviations(path, expected_sha256, page_number=1, *, single_sheet=False):
    import pypdfium2 as pdfium

    if page_number < 1 or not re.fullmatch("[0-9a-fA-F]{64}", expected_sha256):
        raise ValueError("expected a positive page number and SHA-256")
    limit = 32*1024*1024
    with path.open("rb") as stream:
        data = stream.read(limit+1)
    if len(data) > limit:
        raise ValueError("PDF exceeds 32 MiB")
    digest = hashlib.sha256(data).hexdigest()
    if digest != expected_sha256.lower():
        raise ValueError("PDF digest differs from reviewed source")
    try:
        with _PDFIUM_LOCK, closing(pdfium.PdfDocument(data)) as doc:
            if single_sheet and len(doc) != 1:
                raise ValueError("expected one drawing sheet")
            if page_number > len(doc):
                raise ValueError("page exceeds document length")
            with closing(doc[page_number-1]) as page:
                report = inspect_runs(list(_attach_signs(list(_numbers(page)))))
                _check_overlay(page, report)
    except pdfium.PdfiumError as exc:
        raise ValueError("cannot read PDF") from exc
    return dict(pdf_sha256=digest, page=page_number, **report)


def verify_printed_deviations(path, expected, digest):
    """Check explicit bilateral dimensions on a generated single-sheet drawing.

    This is a print check. It cannot replace native feature binding checks.
    """
    report = inspect_pdf_deviations(path, digest, single_sheet=True)
    if report["rejected_groups"] or report["unconfirmed_groups"]:
        raise ValueError("unresolved stacked deviation groups in PDF")
    readings = {}
    for row in report["readings"]:
        if row["status"] != "ordered":
            raise ValueError(f"PDF {row['status']} at {row['nominal']}: upper {row['upper']}, lower {row['lower']}")
        readings.setdefault(Decimal(row["nominal"]), []).append(row)
    planned = {}
    for item in expected:
        key = Decimal(str(item["nominal"]))
        planned.setdefault(key, []).append(item)
    checks = []
    for nominal, group in planned.items():
        refs = [item["ref"] for item in group]
        pairs = {(Decimal(str(item["lower"])), Decimal(str(item["upper"]))) for item in group}
        if len(pairs) != 1:
            raise ValueError(f"{refs}: distinct tolerances at {nominal} require positional verification")
        lower, upper = pairs.pop()
        if lower >= upper:
            raise ValueError(f"{refs}: invalid planned deviations")
        observed = readings.get(nominal, [])
        if len(observed) != len(group):
            raise ValueError(f"{refs}: expected {len(group)} stacked dimensions at {nominal}, found {len(observed)}")
        for row in observed:
            if row["source"] != "printed_text":
                raise ValueError(f"{refs}: hidden PDF text cannot verify printed deviations")
            if (Decimal(row["lower"]), Decimal(row["upper"])) != (lower, upper):
                raise ValueError(f"{refs}: expected lower {lower}, upper {upper} at {nominal}, "
                                 f"printed lower {row['lower']}, upper {row['upper']}")
        checks.append(dict(refs=refs, readings=observed))
    return dict(page=report["page"], pdf_sha256=digest, groups=checks, native_binding_verified=False)
