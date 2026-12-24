#!/usr/bin/env python3
"""Check PDF text and vector artwork in page points, without rasterizing."""
import argparse
from collections import Counter
from dataclasses import dataclass
from itertools import combinations
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET


if __package__:
    from .lint_prose import Source, FLOAT, commands, group, points
else:
    from lint_prose import Source, FLOAT, commands, group, points


def run(*cmd):
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", env=dict(os.environ, LC_ALL="C"))
    if proc.returncode:
        raise ValueError(f"{' '.join(cmd[:-1])} ({proc.returncode}): "
                         f"{proc.stderr.strip() or proc.stdout.strip()}")
    return proc.stdout


INVALID_XML = re.compile(
    r"[\x00-\x08\x0b\x0c\x0e-\x1f]|&#(?:0*(?:[0-8]|1[124-9]|2[0-9]|3[01])"
    r"|[xX]0*(?:[0-8bBcCeEfF]|1[0-9a-fA-F]));")


def mutool_pages(*args):
    xml = INVALID_XML.sub("", run("mutool", *args))
    return ET.fromstring(xml).findall("page")


def number(value):
    n = float(value)
    if not math.isfinite(n):
        raise ValueError(f"invalid number {value}")
    return n


def dimensions(pages, info):
    count = re.search(r"^Pages:\s+(\d+)", info, re.M)
    if not pages or not count or int(count[1]) != len(pages):
        raise ValueError("missing or conflicting page counts from pdfinfo and mutool")
    sizes = {}
    rotations = {}
    for line in info.splitlines():
        match = re.match(r"Page\s+(?:(\d+)\s+)?(size|rot):\s*(.*)", line)
        if match:
            i = int(match[1] or 1)
            if match[2] == "rot":
                rotations[i] = int(match[3])
            else:
                w, _, h = match[3].split()[:3]
                sizes[i] = (number(w), number(h))
    for i, page in enumerate(pages, 1):
        w, h = number(page.attrib["width"]), number(page.attrib["height"])
        expected = sizes.get(i)
        if not expected or min(w, h) <= 0:
            raise ValueError(f"missing or invalid page {i} size")
        if rotations.get(i, 0) % 180:
            expected = expected[::-1]
        if not all(math.isclose(a, b, abs_tol=.01, rel_tol=1e-5)
                   for a, b in zip((w, h), expected)):
            raise ValueError(f"page {i}: mutool size {(w, h)} != pdfinfo {expected}")
        yield w, h


def font_issues(table):
    header, separator, *rows = table.splitlines()
    start, end, emb = map(header.index, ("type", "encoding", "emb"))
    if not separator.startswith("---"):
        raise ValueError("invalid pdffonts header")
    for row in rows:
        if not row.strip():
            continue
        # Poppler uses minimum column widths. Long names shift later fields.
        flags = re.search(r"\s(yes|no)\s+(?:yes|no)\s+(?:yes|no)\s+\d+\s+\d+\s*$", row)
        offset = max(0, flags.start(1) - emb) if flags else 0
        name = row[:start+offset].strip()
        kind = row[start+offset:end+offset].strip()
        embedded = row[emb+offset:emb+offset+3].strip()
        if embedded not in ("yes", "no") or not kind:
            raise ValueError(f"invalid pdffonts row: {row}")
        for code, hit in (("FONT_TYPE3", "Type 3" in kind),
                          ("FONT_NOT_EMBEDDED", embedded == "no")):
            if hit:
                yield dict(code=code, severity="error", font=name, type=kind)


@dataclass
class Line:
    block: int
    text: str
    bbox: tuple
    size: float
    minimum: float
    direction: tuple = (1., 0.)
    obb: tuple = None

    @property
    def rotated(self):
        return all(abs(d) > .1 for d in self.direction)


def oriented_box(line, dx, dy):
    along, across = [], []
    for char in line.iter("char"):
        values = char.get("quad", "").split()
        if len(values) != 8:
            return None
        try:
            coords = iter(map(number, values))
            for x, y in zip(coords, coords):
                along.append(x*dx + y*dy)
                across.append(y*dx - x*dy)
        except ValueError:
            return None
    left, right = min(along), max(along)
    top, bottom = min(across), max(across)
    if right <= left or bottom <= top:
        return None
    return tuple((u*dx - v*dy, u*dy + v*dx) for u, v in
                 ((left, top), (right, top), (right, bottom), (left, bottom)))


def area(poly):
    return abs(sum(x*v - y*u for (x, y), (u, v) in
                   zip(poly, poly[1:] + poly[:1]))) / 2


def intersection_area(poly, box):
    # Sutherland-Hodgman clipping against each directed edge of the box.
    for (x, y), (u, v) in zip(box, box[1:] + box[:1]):
        if not poly:
            return 0.
        result = []
        a, b = poly[-1]
        prev = (u-x)*(b-y) - (v-y)*(a-x)
        for c, d in poly:
            curr = (u-x)*(d-y) - (v-y)*(c-x)
            if (prev < 0) != (curr < 0):
                t = prev / (prev-curr)
                result.append((a+t*(c-a), b+t*(d-b)))
            if curr >= 0:
                result.append((c, d))
            a, b, prev = c, d, curr
        poly = result
    return area(poly)


def read_lines(page):
    for block_id, block in enumerate(page.iter("block")):
        for line in block.findall("line"):
            parts = []
            for font in line.findall("font"):
                text = "".join(c.attrib["c"] for c in font.findall("char"))
                parts.append((text, number(font.attrib["size"])))
            text = "".join(t for t, _ in parts).strip()
            if not text:
                continue
            largest = max(s for t, s in parts if t.strip())
            nonempty = [(t.strip(), s) for t, s in parts if t.strip()]
            minimum = min(s for t, s in nonempty if len(t) > 2 or s == largest)
            # Math subscripts and superscripts are emitted as short, separate
            # spans.  They are part of an otherwise readable label, so use the
            # dominant label size when the small spans are only a small fraction
            # of the line.  A line made entirely of small text remains strict.
            if largest >= 7.5:
                small = sum(len(t) for t, s in nonempty if s < .85 * largest)
                total = sum(len(t) for t, _ in nonempty)
                if small <= 6 and small <= .5 * total:
                    minimum = largest
            x, y, r, b = map(number, line.attrib["bbox"].split())
            dx, dy = map(number, line.get("dir", "1 0").split())
            norm = math.hypot(dx, dy)
            direction = (dx/norm, dy/norm) if norm else (1., 0.)
            yield Line(block_id, text, (x, y, r, b), largest, minimum,
                       direction, oriented_box(line, *direction) if norm else None)


def overlaps(lines, threshold):
    operators = set("∑∏∫⋂⋃⋀⋁∮")

    def math_contact(a, b):
        small, large = sorted((a, b), key=lambda line: line.size)
        operator_line = next((line for line in (a, b)
                              if any(c in operators for c in line.text)), None)
        if operator_line is None:
            return False
        other = b if operator_line is a else a
        tokens = re.findall(r"[A-Za-z0-9]{1,2}", other.text)
        if not tokens or not (len(other.text.strip()) <= 2 or any(len(t) <= 2 for t in tokens)):
            return False
        x, y, r, bottom = small.bbox
        u, v, s, t = large.bbox
        return min(r, s) - max(x, u) > 0 and min(bottom, t) - max(y, v) > 0

    for a, b in combinations(lines, 2):
        if math_contact(a, b) or (
                a.block == b.block
                and re.fullmatch(r"[a-zα-ω0-9\s]+", a.text)
                and re.fullmatch(r"[a-zα-ω0-9\s]+", b.text)
                and max(map(len, re.findall(r"[a-zα-ω0-9]+", a.text))) <= 2
                and max(map(len, re.findall(r"[a-zα-ω0-9]+", b.text))) <= 2):
            continue
        small, large = sorted((a, b), key=lambda line: line.size)
        if (a.block == b.block and len(small.text) <= 2
                and small.size < .85 * large.size):
            continue
        x, y, r, bottom = a.bbox
        u, v, s, t = b.bbox
        dx, dy = min(r, s) - max(x, u), min(bottom, t) - max(y, v)
        if dx > 1.5 and dy > 1.5:
            if (a.rotated and a.obb) or (b.rotated and b.obb):
                first = a.obb or ((x, y), (r, y), (r, bottom), (x, bottom))
                second = b.obb or ((u, v), (s, v), (s, t), (u, t))
                shared = intersection_area(first, second)
                if not shared:
                    continue
                ratio = min(1., shared / min(area(first), area(second)))
            else:
                ratio = dx * dy / min((r-x)*(bottom-y), (s-u)*(t-v))
            if ratio >= threshold:
                yield dict(code="TEXT_OVERLAP", severity="warning", ratio=ratio,
                           text=a.text, bbox=a.bbox, other=b.text, other_bbox=b.bbox)


def path_operations(node, include_controls=False):
    a, b, c, d, e, f = map(number, node.get("transform", "1 0 0 1 0 0").split())
    for op in node:
        # Use the convex hull of curve controls for conservative margin estimates.
        if include_controls and op.tag == "curveto":
            for index in ("1", "2"):
                x, y = number(op.attrib["x"+index]), number(op.attrib["y"+index])
                yield "control", (a*x+c*y+e, b*x+d*y+f)
        suffix = "3" if op.tag == "curveto" else ""
        point = None
        if "x"+suffix in op.attrib:
            x, y = number(op.attrib["x"+suffix]), number(op.attrib["y"+suffix])
            point = (a*x+c*y+e, b*x+d*y+f)
        yield op.tag, point


def paths(node):
    points = []
    for tag, point in path_operations(node):
        if tag == "closepath":
            if points:
                yield points, True
                points = points[:1]
            continue
        if tag != "lineto":
            if len(points) > 1:
                yield points, False
            points = []
        # A curve breaks a straight run. Resume at its endpoint.
        if point is not None:
            points.append(point)
    if len(points) > 1:
        yield points, False


def rectangle(points):
    if points[0] == points[-1]:
        points = points[:-1]
    if len(points) != 4 or len(set(points)) != 4:
        return None
    xs, ys = zip(*points)
    if len(set(xs)) == len(set(ys)) == 2 and all(
            x == u or y == v for (x, y), (u, v) in zip(points, points[1:]+points[:1])):
        return min(xs), min(ys), max(xs), max(ys)
    return None


def segments(page, width, height):
    frames = {(0, 0, width, height)}
    for clip in page.iter("clip_path"):
        for points, closed in paths(clip):
            rect = rectangle(points)
            if rect and closed:
                frames.add(rect)
    clip_stack = []
    for stroke in page.iter():
        if stroke.tag == "clip_path":
            points = [pt for tag, pt in path_operations(stroke)
                      if tag in ("moveto", "lineto") and pt is not None]
            bounds = None
            if points:
                xs, ys = zip(*points)
                bounds = min(xs), min(ys), max(xs), max(ys)
            clip_stack.append(bounds)
            continue
        if stroke.tag == "pop_clip":
            if clip_stack:
                clip_stack.pop()
            continue
        if stroke.tag != "stroke_path":
            continue
        channels = {"DeviceGray": 1, "DeviceRGB": 3}.get(stroke.get("colorspace"))
        color = list(map(number, stroke.get("color", "").split()))
        alpha = number(stroke.get("alpha", "1"))
        # Composite each channel over white before filtering pale grid lines.
        if len(color) == channels and all(1 - alpha * (1 - c) >= .78 for c in color):
            continue
        for points, closed in paths(stroke):
            if closed:
                rect = rectangle(points)
                if rect and any(max(abs(a-b) for a, b in zip(rect, frame)) <= 1
                                for frame in frames):
                    continue
                points.append(points[0])
            for p, q in zip(points, points[1:]):
                for bounds in clip_stack:
                    if bounds is None:
                        continue
                    visible = clip_segment(bounds, p, q)
                    if visible is None:
                        break
                    p, q = visible
                else:
                    if math.hypot(p[0]-q[0], p[1]-q[1]) >= 6:
                        yield p, q


def clip_segment(bbox, p, q):
    # Liang-Barsky: restrict the segment parameter to both axis intervals.
    lo, hi = 0., 1.
    for i in (0, 1):
        left, right = bbox[i], bbox[i+2]
        delta = q[i]-p[i]
        if not delta:
            if not left <= p[i] <= right:
                return None
        else:
            t, u = sorted(((left-p[i])/delta, (right-p[i])/delta))
            lo, hi = max(lo, t), min(hi, u)
            if hi <= lo:
                return None
    return tuple((p[0]+t*(q[0]-p[0]), p[1]+t*(q[1]-p[1])) for t in (lo, hi))


def crosses(bbox, p, q):
    core = list(bbox)
    for i, (fraction, minimum) in enumerate(((.15, 2.), (.25, 1.5))):
        length = bbox[i+2]-bbox[i]
        if length < minimum:
            return False
        inset = min(length*fraction, (length-minimum)/2)
        core[i] += inset
        core[i+2] -= inset
    return clip_segment(core, p, q) is not None


@dataclass
class Placement:
    path: Path
    width: float
    ratio: float
    issues: list
    file: Path
    line: int


RELATIVE = r"(\d+(?:\.\d*)?|\.\d+)?\s*\\(textwidth|linewidth|columnwidth)"
WIDTH = re.compile(r"(?:^|,)\s*width\s*=\s*(?:\{([^{}]*)\}|([^,]+))\s*(?=,|$)")
PANEL_BOUNDARY = re.compile(r"\\(?:(begin|end)\s*\{(?:subfigure|minipage)\}|subcaptionbox\b)")
GRAPHIC = re.compile(r"\\includegraphics\b\*?")
PANEL = re.compile(r"\\(?:subfloat\b|subfigure\b|subcaptionbox\b|begin\s*\{(?:subfigure|minipage)\})")
OTHER_IMAGES = (".png", ".jpg", ".jpeg", ".eps", ".tif", ".tiff", ".svg", ".bmp", ".webp")


def resolve_pdf(raw, dirs):
    suffix = Path(raw).suffix.lower()
    if suffix in OTHER_IMAGES:
        return None
    name = raw if suffix == ".pdf" else raw + ".pdf"
    for directory in dirs:
        if (directory / name).is_file():
            return directory / name
    if suffix != ".pdf" and any((directory / (raw + ext)).is_file()
                                for directory in dirs for ext in OTHER_IMAGES):
        return None
    return dirs[0] / name  # Let scan report the missing PDF.


def rendered_width(raw, local, text_width):
    relative = re.fullmatch(RELATIVE, raw.strip())
    if not relative:
        return points(raw)
    base = text_width if relative[2] == "textwidth" else local
    return base * float(relative[1] or 1) if base is not None else None


def local_width(text, start, stop, base, text_width):
    """Track panel widths up to this image, including optional alignment."""
    stack = [base]
    for boundary in PANEL_BOUNDARY.finditer(text, start, stop):
        if boundary[1] == "end":
            if len(stack) > 1:
                stack.pop()
            continue
        pos = boundary.end()
        option = group(text, pos, "[")
        while option:
            pos = option[1]
            option = group(text, pos, "[")
        raw, pos = group(text, pos, "{") or ("", pos)
        if boundary[1] is None:
            # subcaptionbox: caption, optional width and alignment, then body.
            width = group(text, pos, "[")
            if not width:
                continue
            raw, pos = width
            _, pos = group(text, pos, "[") or ("", pos)
            body = group(text, pos, "{")
            if not body or not pos <= stop < body[1]:
                continue
        stack.append(rendered_width(raw, stack[-1], text_width))
    return stack[-1]


def tex_figures(root, args):
    src = Source()
    src.read(root, root.parent, {root.resolve()}, True)
    text = re.split(r"\\end\s*\{document\}", "".join(src.parts), maxsplit=1)[0]
    paths = iter(commands(text, r"\\graphicspath\b"))
    current = next(paths, None)
    dirs = []
    jobs = []
    singles = {"figure": [], "figure*": []}
    for env in FLOAT.finditer(text):
        if env[1] not in singles:
            continue
        graphics = list(GRAPHIC.finditer(text, env.start(), env.end()))
        single = len(graphics) == 1 and not PANEL.search(env[0])
        base = args.text_width_pt if env[1] == "figure*" else args.col_width_pt
        for m in graphics:
            while current and current[0] < m.start():
                dirs = [root.parent / name.strip() for name in re.findall(r"\{([^{}]+)\}", current[2][0])]
                current = next(paths, None)
            options, end = group(text, m.end(), "[") or ("", m.end())
            arg = group(text, end, "{")
            if not arg:
                continue
            file, line = src.locate(m.start())
            path = resolve_pdf(arg[0], [root.parent, *dirs, file.parent])
            if path is None:
                continue
            match = WIDTH.search(options)
            width = None
            if match:
                available = local_width(text, env.start(), m.start(), base, args.text_width_pt)
                width = rendered_width(match[1] or match[2] or "", available, args.text_width_pt)
            ratio = width / base if width is not None else None
            job = Placement(path, width, ratio, [], file, line)
            jobs.append(job)
            if single and ratio is not None:
                singles[env[1]].append(job)
                if ratio < args.min_width_ratio:
                    job.issues.append(dict(code="FIG_TOO_NARROW", severity="warning",
                                           file=str(file), line=line, ratio=ratio,
                                           threshold=args.min_width_ratio))
    for kind, group_jobs in singles.items():
        if not group_jobs:
            continue
        smallest = min(group_jobs, key=lambda job: job.ratio)
        largest = max(group_jobs, key=lambda job: job.ratio)
        if largest.ratio - smallest.ratio > .05 + 1e-12:
            smallest.issues.append(dict(code="FIG_WIDTH_INCONSISTENT", severity="warning",
                                        file=str(smallest.file), line=smallest.line,
                                        environment=kind, minimum=smallest.ratio,
                                        maximum=largest.ratio, widest=str(largest.path)))
    return jobs, src.issues


def font_family(page):
    counts = Counter()
    for font in page.iter("font"):
        name = font.get("name", "").split("+")[-1].lower()
        name = name.replace(" ", "")
        if re.search(r"^cm(?:mi|sy|ex|r|bx|ti|sl|ss|tt)|^stix|mono|math|symbol|dingbat", name):
            continue
        if re.search("sans|arial|helvetica|calibri|verdana|nimbussan|roboto|"
                     "segoeui|^inter|^lato|sfpro|texgyreheros|linbiolinum", name):
            family = "Sans-serif"
        elif re.search("serif|times|nimbusrom|georgia|palatino|garamond|cambria|baskerville|"
                       "lmroman|texgyretermes|linlibertine", name):
            family = "Serif"
        else:
            continue
        counts[family] += sum(bool(c.get("c", "").strip()) for c in font.iter("char"))
    return counts


def majority(counts):
    for family, votes in counts.items():
        if votes > sum(counts.values()) / 2:
            return family
    return None


def mixed_families(reports):
    figures = {Path(r["path"]).resolve(): r["font_family"] for r in reports if r.get("font_family")}
    prevailing = majority(Counter(figures.values()))
    for report in reports:
        style = report.get("font_family")
        if prevailing and style and prevailing != style:
            report["issues"].append(dict(code="FONT_FAMILY_MIXED", severity="warning",
                                         family=style, majority=prevailing))


def bounds(coords):
    pairs = list(coords)
    if pairs:
        xs, ys = zip(*pairs)
        return min(xs), min(ys), max(xs), max(ys)


def intersect_box(box, clip):
    if box is None or clip is None:
        return None
    x, y = max(box[0], clip[0]), max(box[1], clip[1])
    r, b = min(box[2], clip[2]), min(box[3], clip[3])
    if x <= r and y <= b:
        return x, y, r, b


def transformed_box(matrix, box):
    a, b, c, d, e, f = matrix
    return bounds((a*x+c*y+e, b*x+d*y+f) for x in box[::2] for y in box[1::2])


def glyph_boxes(page):
    # stext quads are in page coordinates. Match trace glyphs by baseline origin.
    boxes = {}
    if page is not None:
        for char in page.iter("char"):
            if all(key in char.attrib for key in ("x", "y", "quad")):
                key = tuple(round(number(char.get(k)), 3) for k in ("x", "y"))
                coords = iter(map(number, char.get("quad").split()))
                boxes[key] = bounds(zip(coords, coords))
    return boxes


def text_boxes(node, matrix, glyphs):
    if "bbox" in node.attrib:
        yield transformed_box(matrix, tuple(map(number, node.get("bbox").split())))
        return
    a, b, c, d, e, f = matrix
    for span in node.iter("span"):
        u, v, w, z = map(number, span.get("trm", "1 0 0 1").split())
        for g in span.iter("g"):
            x, y = number(g.get("x")), number(g.get("y"))
            key = (round(a*x+c*y+e, 3), round(b*x+d*y+f, 3))
            if key in glyphs:
                yield glyphs[key]
            else:
                # Clip-only glyphs may not occur in stext. Estimate their em box.
                local = transformed_box((u, v, w, z, x, y), (0, -.25, number(g.get("adv", "1")), 1))
                yield transformed_box(matrix, local)


def visible_boxes(trace, lines, width, height, page):
    clip_stack = [(0, 0, width, height)]
    glyphs = glyph_boxes(page)
    saw_text = False

    def walk(parent):
        nonlocal saw_text
        for node in parent:
            tag = node.tag
            if tag == "pop_clip":
                if len(clip_stack) > 1:
                    clip_stack.pop()
                continue
            matrix = tuple(map(number, node.get("transform", "1 0 0 1 0 0").split()))
            if tag in ("stroke_path", "fill_path", "clip_path", "clip_stroke_path"):
                box = bounds(p for _, p in path_operations(node, include_controls=True) if p)
            elif tag in ("fill_image", "fill_image_mask", "clip_image_mask"):
                box = transformed_box(matrix, (0, 0, 1, 1))
            elif tag == "tile":
                # Hatch children are in pattern space and repeat over this area.
                box = transformed_box(matrix, tuple(map(number, node.attrib["area"].split())))
            elif tag in ("fill_text", "stroke_text", "clip_text", "clip_stroke_text"):
                saw_text = True
                boxes = list(text_boxes(node, matrix, glyphs))
                if not tag.startswith("clip_"):
                    if number(node.get("alpha", "1")):
                        for glyph in boxes:
                            yield intersect_box(glyph, clip_stack[-1])
                    continue
                box = bounds(pt for glyph in boxes if glyph for pt in (glyph[:2], glyph[2:]))
            else:
                yield from walk(node)
                continue
            visible = intersect_box(box, clip_stack[-1])
            if tag.startswith("clip_"):
                clip_stack.append(visible)
                continue
            if tag in ("stroke_path", "fill_path"):
                color = tuple(map(number, node.get("color", "").split()))
                if color in ((1.,), (1., 1., 1.), (0., 0., 0., 0.)):
                    continue
            if number(node.get("alpha", "1")):
                yield visible

    yield from walk(trace)
    if not saw_text:
        for line in lines:
            yield intersect_box(line.bbox, clip_stack[0])


def margin_issue(trace, lines, width, height, page=None):
    if width <= 100:
        return None
    boxes = visible_boxes(trace, lines, width, height, page)
    content = bounds(pt for box in boxes if box for pt in (box[:2], box[2:]))
    if not content:
        return None
    left, top, right, bottom = content
    margins = dict(left=max(0, left/width), right=max(0, (width-right)/width),
                   top=max(0, top/height), bottom=max(0, (height-bottom)/height))
    if max(margins.values()) > .08 or margins["left"] + margins["right"] > .14 + 1e-12:
        return dict(code="FIG_EXCESS_MARGIN", severity="warning",
                    **{k: round(v, 4) for k, v in margins.items()})


def raster_issues(table, pages):
    rows = table.splitlines()
    if not rows or "x-ppi" not in rows[0] or "y-ppi" not in rows[0]:
        raise ValueError("invalid pdfimages header")
    for row in rows[2:]:
        fields = row.split()
        if not fields or fields[2] in ("smask", "mask"):
            continue
        # Count from the end because inline images lack a two-part object ID.
        page = int(fields[0])
        try:
            x_ppi, y_ppi = map(number, fields[-4:-2])
        except ValueError:
            # Poppler may print inf or a placeholder for degenerate images.
            continue
        dpi = min(x_ppi, y_ppi) / pages[page-1]["scale"]
        loc = dict(page=page, image=int(fields[1]), effective_dpi=dpi)
        yield dict(code="RASTER_IMAGE_EMBEDDED", severity="info", **loc)
        if dpi < 300:
            yield dict(code="RASTER_LOW_DPI", severity="error" if dpi < 300 else "warning", **loc)


def scan(path, args, issues=None, placement=None):
    if not path.is_file():
        raise FileNotFoundError(f"file not found: {path}")
    src = str(path.absolute())
    if issues is None:
        issues = []
    issues.extend(font_issues(run("pdffonts", src)))
    pages = mutool_pages("draw", "-F", "stext", src)
    info = run("pdfinfo", "-f", "1", "-l", str(len(pages)), src)
    sizes = list(dimensions(pages, info))
    mode = "figure" if placement else args.mode
    if mode == "auto":
        mode = "figure" if len(pages) == 1 else "document"
    if mode == "figure":
        traces = mutool_pages("trace", src)
        if len(traces) != len(pages):
            raise ValueError("trace and stext page counts differ")
    report = dict(path=str(path), mode=mode, pages=[], min_font_pt=None, issues=issues)
    target = placement.width if placement else args.target_width_pt
    if placement:
        report.update(width_ratio=placement.ratio, target_width_pt=target)
    families = Counter()
    reported = {}
    report.update(below_error=0, below_warn=0)
    tolerance = .05 if mode == "document" else 0.
    for i, (page, (w, h)) in enumerate(zip(pages, sizes), 1):
        scale = target/w if mode == "figure" and target else 1.
        lines = list(read_lines(page))
        report["pages"].append(dict(page=i, width=w, height=h, scale=scale,
                                    text_lines=len(lines), min_font_pt=None,
                                    below_error=0, below_warn=0, samples=[]))
        stats = report["pages"][-1]
        candidates = {}
        line_issues = []
        if mode == "figure":
            issues.extend(dict(issue, page=i) for issue in overlaps(lines, args.overlap_ratio))
            strokes = list(segments(traces[i-1], w, h))
            families.update(font_family(page))
            margin = margin_issue(traces[i-1], lines, w, h, page)
            if margin:
                issues.append(dict(margin, page=i))
        for line in lines:
            x, y, r, b = line.bbox
            if (mode == "document" and line.text.isdecimal()
                    and (b <= 36 or y >= h - 36
                         or (line.minimum <= 6.5 and (x <= 45 or r >= w - 45)))):
                continue
            loc = dict(page=i, text=line.text, bbox=line.bbox)
            effective = line.minimum * (scale if placement else min(scale, 1.))
            for summary in (stats, report):
                if summary["min_font_pt"] is None or effective < summary["min_font_pt"]:
                    summary["min_font_pt"] = effective
                summary["below_warn"] += effective < args.min_font_warn - tolerance
                summary["below_error"] += effective < args.min_font_error - tolerance
            if effective < args.min_font_warn - tolerance:
                level = "error" if effective < args.min_font_error - tolerance else "warning"
                key = (level, line.text)
                if key not in candidates or candidates[key]["effective_pt"] > effective:
                    candidates[key] = dict(code="FONT_TOO_SMALL", severity=level,
                                           effective_pt=effective, **loc)
            if x < -1 or y < -1 or r > w+1 or b > h+1:
                line_issues.append(dict(code="TEXT_OUT_OF_BOUNDS", severity="warning", **loc))
            if mode == "figure":
                for p, q in strokes:
                    if crosses(line.bbox, p, q):
                        line_issues.append(dict(code="LINE_THROUGH_TEXT", severity="warning",
                                           segment=(p, q), **loc))
                        break
        # Keep source order for the three smallest distinct examples on each page.
        samples = sorted(candidates.values(), key=lambda item: item["effective_pt"])[:3]
        for issue in candidates.values():
            if issue not in samples:
                continue
            stats["samples"].append(issue.copy())
            key = (issue["text"], issue["effective_pt"], issue["bbox"])
            if key in reported:
                previous = reported[key]
                previous.setdefault("pages", [previous["page"]]).append(i)
            else:
                reported[key] = issue
                issues.append(issue)
        issues.extend(line_issues)
    if mode == "figure":
        report["font_family"] = majority(families)
        if shutil.which("pdfimages"):
            issues.extend(raster_issues(run("pdfimages", "-list", src), report["pages"]))
    return report


def print_report(report):
    minimum = report["min_font_pt"]
    label = f"{minimum:g} pt" if minimum is not None else "no extractable text"
    print(f"{report['path']} ({report['mode']}) minimum font: {label}, "
          f"below error: {report['below_error']}, below warn: {report['below_warn']}")
    for page in report["pages"]:
        print("  page {page}: {width:g} x {height:g} pt, scale {scale:g}, "
              "{text_lines} text lines, below error: {below_error}, below warn: {below_warn}"
              .format(**page) + (f", minimum font: {page['min_font_pt']:g} pt"
                                if page["min_font_pt"] is not None else ""))
    print_issues(report["issues"])


def print_issues(issues):
    for issue in issues:
        details = " ".join(f"{k}={v}" for k, v in issue.items() if k not in ("code", "severity"))
        print(f"  {issue['severity']} {issue['code']} {details}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pdf", nargs="*", type=Path)
    parser.add_argument("--tex-root", type=Path)
    parser.add_argument("--min-width-ratio", type=number, default=.90)
    parser.add_argument("--text-width-pt", type=number, default=516.)
    parser.add_argument("--col-width-pt", type=number, default=252.)
    parser.add_argument("--mode", choices=("auto", "figure", "document"), default="auto")
    parser.add_argument("--target-width-pt", type=number)
    parser.add_argument("--min-font-warn", type=number, default=7.)
    parser.add_argument("--min-font-error", type=number, default=6.)
    parser.add_argument("--overlap-ratio", type=number, default=.15)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--strict", action="store_true")
    args = parser.parse_intermixed_args(argv)
    if not args.pdf and not args.tex_root:
        parser.error("supply PDF files or --tex-root")
    if min(args.text_width_pt, args.col_width_pt) <= 0 or args.min_width_ratio < 0:
        parser.error("expected positive widths and non-negative minimum ratio")
    if args.target_width_pt is not None and args.target_width_pt <= 0:
        parser.error("target width must be positive")
    if not 0 <= args.overlap_ratio <= 1 or args.min_font_error > args.min_font_warn:
        parser.error("expected overlap ratio in [0,1] and error threshold <= warning")
    missing = [tool for tool in ("mutool", "pdffonts", "pdfinfo") if not shutil.which(tool)]
    if missing:
        print("Missing required commands:", ", ".join(missing), file=sys.stderr)
        return 2
    status = 0
    reports = []
    tasks = [(path, None) for path in args.pdf]
    if args.tex_root:
        try:
            jobs, warnings = tex_figures(args.tex_root, args)
            tasks.extend((job.path, job) for job in jobs)
            if warnings:
                reports.append(dict(path=str(args.tex_root), issues=warnings))
        except (OSError, ValueError) as exc:
            print(f"{args.tex_root}: {exc}", file=sys.stderr)
            reports.append(dict(path=str(args.tex_root), error=str(exc), issues=[]))
            status = 2
    for path, job in tasks:
        issues = job.issues if job else []
        try:
            report = scan(path, args, issues, job)
        except (OSError, ValueError, KeyError, IndexError, ET.ParseError) as exc:
            print(f"{path}: {exc}", file=sys.stderr)
            report = dict(path=str(path), error=str(exc), issues=issues)
            status = 2
        reports.append(report)
    mixed_families(reports)
    for report in reports:
        if not args.json:
            if "pages" in report:
                print_report(report)
            else:
                print_issues(report["issues"])
        if args.strict and any(i.get("severity") != "info" for i in report["issues"]):
            status = max(status, 1)
    if args.json:
        print(json.dumps(reports, ensure_ascii=False, indent=2))
    return status


if __name__ == "__main__":
    try:
        status = main()
        sys.stdout.flush()
    except BrokenPipeError:
        # Prevent another flush to the closed pipe at interpreter shutdown.
        with open(os.devnull, "w") as sink:
            os.dup2(sink.fileno(), sys.stdout.fileno())
        sys.exit(0)
    sys.exit(status)
