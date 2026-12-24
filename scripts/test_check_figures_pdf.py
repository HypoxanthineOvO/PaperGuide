"""Run with python3 -m unittest scripts/test_check_figures_pdf.py -v."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

if __package__:
    from . import check_figures_pdf as checker
else:
    import check_figures_pdf as checker


HEADER = """name                                 type              encoding         emb sub uni object ID
------------------------------------ ----------------- ---------------- --- --- --- ---------
"""


IMAGES = """page num type width height color comp bpc enc interp object ID x-ppi y-ppi size ratio
-------------------------------------------------------------------------------------
"""


def font(text, size):
    chars = "".join(f'<char c="{c}"/>' for c in text)
    return f'<font name="Test" size="{size}">{chars}</font>'


def line(text="Main", size=10, box="10 10 40 20", extra=""):
    return f'<line bbox="{box}">{font(text, size)}{extra}</line>'


def stroke(x=0, y=15, u=50, v=15, color="0", space="DeviceGray",
           matrix="1 0 0 1 0 0", alpha=None):
    opacity = "" if alpha is None else f' alpha="{alpha}"'
    return (f'<stroke_path colorspace="{space}" color="{color}" transform="{matrix}"{opacity}>'
            f'<moveto x="{x}" y="{y}"/><lineto x="{u}" y="{v}"/></stroke_path>')


def invoke(*args):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        status = checker.main([str(arg) for arg in args])
    return status, out.getvalue(), err.getvalue()


class MockTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.pdf = Path(directory.name) / "example.pdf"
        self.pdf.touch()
        tools = patch.object(shutil, "which", side_effect=lambda name: name)
        tools.start()
        self.addCleanup(tools.stop)

    def scan(self, lines="", trace="", fonts=HEADER, pages=1, options=(),
             expected=0, override=None):
        info = f"Pages: {pages}\n" + "".join(
            f"Page    {i} size:  100 x 80 pts\nPage    {i} rot:   0\n"
            for i in range(1, pages+1))
        page = f'<page width="100" height="80"><block>{lines}</block></page>'
        output = {
            "pdfinfo": info, "pdffonts": fonts, "pdfimages": IMAGES,
            "mutool draw": "<document>" + page * pages + "</document>",
            "mutool trace": "<document>" + f'<page>{trace}</page>' * pages + "</document>",
        }
        output.update(override or {})
        calls = []

        def run(cmd, **kwargs):
            key = " ".join(cmd[:2]) if cmd[0] == "mutool" else cmd[0]
            calls.append(key)
            result = output[key]
            if result is None:
                return subprocess.CompletedProcess(cmd, 1, "", "invalid PDF")
            return subprocess.CompletedProcess(cmd, 0, result, "")

        with patch.object(subprocess, "run", side_effect=run):
            status, out, err = invoke(self.pdf, "--json", *options)
        self.assertEqual(status, expected, err or out)
        self.calls = calls
        report, = json.loads(out)
        if expected == 2:
            self.assertTrue(err)
            self.assertIn(report["error"], err)
        else:
            self.assertFalse(err)
            self.issues = report["issues"]
            self.codes = [row["code"] for row in self.issues]
        return report

    def test_fonts_with_spaces(self):
        rows = HEADER
        for name, kind, embedded in [("Some Font", "Type 3", "no"),
                                     ("Normal Type 3 Name", "CID TrueType", "yes")]:
            rows += f"{name:<36} {kind:<17} {'Custom':<16} {embedded:<3} yes yes      3  0\n"
        self.scan(fonts=rows)
        self.assertEqual(self.codes, ["FONT_TYPE3", "FONT_NOT_EMBEDDED"])
        for row in self.issues:
            self.assertEqual((row["severity"], row["font"]), ("error", "Some Font"))

    def test_scaling_thresholds_and_samples(self):
        lines = (line("large", 14, extra=font("12", 4)) + line("medium", 12)
                 + line("small", 11, extra=font("er", 11)) + line("medium", 12))
        report = self.scan(lines, options=["--target-width-pt", 50])
        self.assertEqual(report["pages"][0]["scale"], .5)
        self.assertEqual(report["min_font_pt"], 5.5)
        self.assertEqual([(i["text"], i["severity"]) for i in self.issues
                          if i["code"] == "FONT_TOO_SMALL"],
                         [("medium", "warning"), ("smaller", "error")])
        self.assertEqual(self.scan(line(size=7))["min_font_pt"], 7)
        self.assertFalse(self.codes)
        self.scan(line(size=6), options=["--strict"], expected=1)
        self.assertEqual(self.issues[0]["severity"], "warning")

    def test_page_statistics_and_samples(self):
        lines = "".join(line(f"tiny{i}", 5) for i in range(15)) + line("warn", 6)
        pages = "".join(f'<page width="100" height="80"><block>{lines}{line(str(i)+"pt", 4)}'
                        '</block></page>' for i in range(14))
        report = self.scan(pages=14, override={"mutool draw": f"<document>{pages}</document>"})
        self.assertEqual((report["below_error"], report["below_warn"]), (224, 238))
        self.assertEqual({i["page"] for i in report["issues"]}, set(range(1, 15)))
        for page in report["pages"]:
            self.assertEqual((page["below_error"], page["below_warn"], page["min_font_pt"]),
                             (16, 17, 4))
            self.assertEqual(len(page["samples"]), 3)
            self.assertTrue(all(i["page"] == page["page"] for i in page["samples"]))
        figure = self.scan(lines)
        self.assertEqual((figure["below_error"], figure["below_warn"], figure["min_font_pt"]),
                         (15, 16, 5))
        self.assertEqual(self.codes.count("FONT_TOO_SMALL"), 3)

    def test_margins(self):
        def check(trace, box="10 2 185 78"):
            page = f'<page width="200" height="80"><block>{line(box=box)}</block></page>'
            self.scan(trace=trace, override={"pdfinfo": "Pages: 1\nPage size: 200 x 80 pts",
                                            "mutool draw": f"<document>{page}</document>"})
        check("")
        self.assertFalse(self.codes)
        check("", "15 2 185 78")
        self.assertEqual(self.codes, ["FIG_EXCESS_MARGIN"])
        check(stroke(0, 0, 200, 80, color="1").replace("stroke_path", "fill_path"), "20 2 198 78")
        self.assertEqual(self.issues[0]["left"], .1)
        check(stroke(0, 0, 95, 0, matrix="2 0 0 1 5 0"), "20 2 150 78")
        self.assertFalse(self.codes)
        check("", "2 10 198 78")
        self.assertEqual(self.issues[0]["top"], .125)

    def test_raster_scale_and_optional_tool(self):
        images = IMAGES + "".join(
            f"1 {i} image 100 100 rgb 3 8 jpeg no 5 0 800 {dpi} 76K 30%\n"
            for i, dpi in enumerate((149, 150, 299, 300)))
        self.scan(options=["--target-width-pt", 50], override={"pdfimages": images})
        self.assertEqual(self.codes.count("RASTER_IMAGE_EMBEDDED"), 4)
        self.assertEqual([(i["effective_dpi"], i["severity"]) for i in self.issues
                          if i["code"] == "RASTER_LOW_DPI"],
                         [(298, "error")])
        with patch.object(shutil, "which", side_effect=lambda name: name != "pdfimages"):
            self.scan()
            self.assertNotIn("pdfimages", self.calls)
        self.scan(override={"pdfimages": None}, expected=2)
        self.scan(pages=2)
        self.assertNotIn("pdfimages", self.calls)

    def test_font_votes_ignore_math_and_ties(self):
        for name, expected in [("ABCD+LiberationSerif-Bold", "Serif"), ("Arial", "Sans-serif"),
                               ("NimbusRoman-Regular", "Serif"), ("STIXSans", None),
                               ("CMSY10", None), ("CMMI", None), ("NimbusMono", None)]:
            report = self.scan(line().replace("Test", name))
            self.assertEqual(report["font_family"], expected)
            self.assertFalse(self.codes)

    def test_figure_width_grouping(self):
        root = self.pdf.parent / "main.tex"
        root.write_text(r"""
\begin{figure}\includegraphics[width=.95\linewidth]{example}\end{figure}
\begin{figure}\includegraphics[width=.95\columnwidth]{example}\end{figure}
\begin{figure*}\includegraphics[width=.74\textwidth]{example}\end{figure*}
\begin{figure*}\includegraphics[width=.83\textwidth]{example}\end{figure*}
\begin{figure}\includegraphics[width=.4\linewidth]{example}\includegraphics{a.png}\end{figure}
\begin{figure}\subfloat{\includegraphics[width=.3\linewidth]{example}}\end{figure}
\begin{figure}\begin{subfigure}{.5\linewidth}\includegraphics[width=.4\linewidth]{example}\end{subfigure}\end{figure}
\begin{figure}\begin{minipage}[t]{.5\linewidth}\includegraphics[width=.4\linewidth]{example}\end{minipage}\end{figure}
\begin{figure}\includegraphics{example}\end{figure}
\begin{figure}\includegraphics[width=\linewidth]{example}\end{figure}
""")
        args = checker.argparse.Namespace(text_width_pt=516, col_width_pt=252, min_width_ratio=.90)
        jobs, warnings = checker.tex_figures(root, args)
        self.assertFalse(warnings)
        self.assertEqual(len(jobs), 10)
        self.assertEqual([j.width for j in jobs[:4]], [.95*252, .95*252, .74*516, .83*516])
        self.assertEqual([j.width for j in jobs[6:8]], [.4*126, .4*126])
        self.assertEqual([j.width for j in jobs[-2:]], [None, 252])
        self.assertCountEqual([i["code"] for job in jobs for i in job.issues],
                              ["FIG_TOO_NARROW"]*2 + ["FIG_WIDTH_INCONSISTENT"])

    def test_tex_units_and_panel_scope(self):
        root = self.pdf.parent / "main.tex"
        root.write_text(r"""\begin{figure}\includegraphics[width=.48\textwidth]{example}\end{figure}
\begin{figure}\includegraphics[width={2.5in}]{example}\end{figure}
\begin{figure}\includegraphics[width=240pt]{example}\end{figure}
\begin{figure}\begin{subfigure}{.5\linewidth}\includegraphics[width=.45\textwidth]{example}\end{subfigure}\end{figure}
\begin{figure}\begin{minipage}{.4\textwidth}\includegraphics[width=\columnwidth]{example}
\includegraphics[width=.45\textwidth]{example}\end{minipage}\end{figure}
\begin{figure}\subcaptionbox[short]{A {nested} title}[.48\linewidth][c]{\includegraphics[width=\linewidth]{example}}
\includegraphics[width=\linewidth]{example}\end{figure}
\begin{figure}\subcaptionbox{B}[.48\linewidth]{\includegraphics[width=.7\linewidth]{example}}\end{figure}""")
        args = checker.argparse.Namespace(text_width_pt=516, col_width_pt=252, min_width_ratio=.9)
        jobs, warnings = checker.tex_figures(root, args)
        self.assertFalse(warnings)
        self.assertEqual([j.width for j in jobs], [.48*516, 2.5*72.27, 240, .45*516,
                                                   .4*516, .45*516, .48*252, 252, .48*252*.7])
        self.assertAlmostEqual(jobs[0].ratio, .48*516/252)
        self.assertAlmostEqual(jobs[1].ratio, 2.5*72.27/252)
        issues = [i for j in jobs for i in j.issues]
        self.assertEqual([i["code"] for i in issues], ["FIG_TOO_NARROW", "FIG_WIDTH_INCONSISTENT"])
        self.assertEqual((issues[1]["file"], issues[1]["line"]), (str(root), 2))

    def test_resolve_graphics_extensions(self):
        root = self.pdf.parent / "main.tex"
        folder = root.parent / "plots"
        folder.mkdir()
        for name in ("data.v2.pdf", "chart.png", "also.v1.jpg", "both.pdf", "upper.PDF"):
            (folder / name).touch()
        (root.parent / "both.png").touch()
        names = ["data.v2", "chart", "also.v1", "both", "upper.PDF", "missing.v2"]
        names.extend("unused." + ext for ext in "png JPG jpeg eps tif tiff svg bmp webp".split())
        root.write_text(r"\graphicspath{{plots/}}\begin{figure}" +
                        "".join(r"\includegraphics{" + n + "}" for n in names) + r"\end{figure}")
        args = checker.argparse.Namespace(text_width_pt=516, col_width_pt=252, min_width_ratio=.9)
        jobs, warnings = checker.tex_figures(root, args)
        self.assertFalse(warnings)
        self.assertEqual([j.path for j in jobs], [folder / "data.v2.pdf", folder / "both.pdf",
                                                folder / "upper.PDF", root.parent / "missing.v2.pdf"])
        root.write_text(r"\begin{figure}\includegraphics{missing.v2}\end{figure}")
        status, _, err = invoke("--tex-root", root)
        self.assertEqual(status, 2)
        self.assertIn("missing.v2.pdf", err)

    def test_raster_invalid_rows_masks_and_strict(self):
        rows = [("mask", "1 1"), ("smask", "1 1"), ("image", "inf 600"),
                ("image", "600 -"), ("image", "nan 72"), ("image", "1200 1200")]
        table = IMAGES + "".join(f"1 {i} {kind} 50 50 rgb 3 8 jpeg no 5 0 {ppi} 1K 10%\n"
                                 for i, (kind, ppi) in enumerate(rows))
        self.scan(options=["--strict"], override={"pdfimages": table})
        self.assertEqual(self.codes, ["RASTER_IMAGE_EMBEDDED"])
        self.assertEqual((self.issues[0]["severity"], self.issues[0]["effective_dpi"]), ("info", 1200))
        self.scan(options=["--strict"], override={"pdfimages": table.replace("1200 1200", "299 299")},
                  expected=1)
        self.assertEqual(self.codes[-1], "RASTER_LOW_DPI")

    def test_document_side_review_numbers_are_ignored(self):
        lines = line("1", 5, "31 40 35 46") + line("2", 5, "35 50 39 56")
        self.scan(lines, options=["--mode", "document"])
        self.assertNotIn("FONT_TOO_SMALL", self.codes)

    def test_math_subscript_does_not_lower_label_size(self):
        lines = line("D_clip", 8, "10 10 80 20", extra=font("clip", 5))
        self.scan(lines)
        self.assertNotIn("FONT_TOO_SMALL", self.codes)
        self.scan(line("allsmall", 5))
        self.assertIn("FONT_TOO_SMALL", self.codes)

    def test_math_operator_subscript_contact_is_allowed(self):
        lines = line("∑", 10, "20 20 30 35") + "</block><block>" + line("g", 5, "25 30 29 37")
        self.scan(lines)
        self.assertNotIn("TEXT_OVERLAP", self.codes)

    def test_raster_300_dpi_is_print_ready(self):
        images = IMAGES + "1 1 image 100 100 rgb 3 8 jpeg no 5 0 300 300 76K 30%\n"
        self.scan(override={"pdfimages": images})
        self.assertNotIn("RASTER_LOW_DPI", self.codes)

    def test_additional_families(self):
        groups = {"Serif": "LMRoman10 TeXGyreTermes LinLibertine CMUSerif",
                  "Sans-serif": "SegoeUI Inter Lato SFPro TeXGyreHeros LinBiolinum",
                  None: "CMMI CMSY CMEX CMR CMBX CMTI CMSL CMSS CMTT"}
        for expected, names in groups.items():
            for name in names.split():
                with self.subTest(name=name):
                    report = self.scan(line().replace("Test", "ABCDEF+" + name + "-Regular"))
                    self.assertEqual(report["font_family"], expected)

    def test_margin_nested_clips_tile_and_pop(self):
        def check(trace, left, right):
            page = checker.ET.fromstring("<page><group>" + trace + "</group></page>")
            issue = checker.margin_issue(page, [], 200, 100)
            self.assertEqual((issue["left"], issue["right"]), (left, right))

        outer = '<clip_path><moveto x="20" y="0"/><lineto x="170" y="100"/></clip_path>'
        inner = '<clip_text bbox="40 0 150 100"/>'
        tile = ('<tile area="0 -100 60 0" transform="2 0 0 -1 30 0">' +
                stroke(0, 0, 200, 100) + '</tile>')
        image = '<fill_image transform="200 0 0 100 0 0"/>'
        check(tile, .15, .25)
        check(outer + inner + tile + '<pop_clip/><pop_clip/>', .2, .25)
        check(outer + inner + image, .2, .25)
        check(outer + inner + '<pop_clip/>' + image, .1, .15)
        check(outer + stroke(0, 0, 200, 100), .1, .15)
        check(outer + stroke(0, 0, 10, 100) + '<pop_clip/>' + tile, .15, .25)
        check(outer + '<clip_text bbox="0 0 10 100"/>' + image +
              '<pop_clip/><pop_clip/>' + tile, .15, .25)

    def test_margin_text_quad_clipping(self):
        page = checker.ET.fromstring("""<page><char x="10" y="50"
            quad="10 40 180 40 10 60 180 60" c="A"/></page>""")
        trace = checker.ET.fromstring("""<page>
          <clip_path><moveto x="25" y="0"/><lineto x="190" y="100"/></clip_path>
          <fill_text transform="1 0 0 -1 10 50"><span trm="10 0 0 10">
            <g x="0" y="0" adv="1" unicode="A"/></span></fill_text><pop_clip/></page>""")
        issue = checker.margin_issue(trace, [], 200, 100, page)
        self.assertEqual((issue["left"], issue["right"]), (.125, .1))

    def test_bounds(self):
        self.scan(line(box="-1 -1 101 81") + line(" ", box="-2 -2 110 100"))
        self.assertFalse(self.codes)
        self.scan(line(box="-1.01 0 10 15"))
        self.assertEqual(self.codes, ["TEXT_OUT_OF_BOUNDS"])

    def test_overlap_and_formula(self):
        self.scan(line() + line("2", 8, "12 11 16 16"))
        self.assertFalse(self.codes)
        self.scan(line() + "</block><block>" + line("2", 8, "12 11 16 16"))
        self.assertEqual(self.codes, ["TEXT_OVERLAP"])
        self.assertEqual(self.issues[0]["other"], "2")
        pair = line() + line("Other", box="34 10 64 20")
        self.scan(pair)
        self.assertAlmostEqual(self.issues[0]["ratio"], .2)
        self.scan(pair, options=["--overlap-ratio", .21])
        self.assertFalse(self.codes)
        self.scan(line() + line("Other", box="10 18.5 40 28.5"))
        self.assertFalse(self.codes)

    def test_auto_and_document(self):
        lines = line() + line("Other") + line("tiny", 5, "90 60 102 70")
        fig = self.scan(lines, stroke())
        self.assertEqual(fig["mode"], "figure")
        self.assertIn("LINE_THROUGH_TEXT", self.codes)
        self.assertIn("TEXT_OVERLAP", self.codes)
        doc = self.scan(lines, stroke(), pages=2, options=["--target-width-pt", 50])
        self.assertEqual(doc["mode"], "document")
        self.assertEqual(doc["min_font_pt"], 5)
        self.assertNotIn("mutool trace", self.calls)
        self.assertEqual(self.codes, ["FONT_TOO_SMALL", "TEXT_OUT_OF_BOUNDS",
                                      "TEXT_OUT_OF_BOUNDS"])
        self.scan(line(), stroke(), pages=2, options=["--mode", "figure"])
        self.assertEqual(self.codes, ["LINE_THROUGH_TEXT"] * 2)

    def test_document_page_numbers_and_font_tolerance(self):
        doc = ["--mode", "document"]
        margins = line("1", 4, "10 30 14 36") + line("2", 4, "10 44 14 50")
        report = self.scan(margins + line("body", 6.97), options=doc)
        self.assertEqual(report["min_font_pt"], 6.97)
        self.assertFalse(self.codes)
        self.scan(line("3", 6.94, "10 37 14 43") + line("Fig", 6.95)
                  + line("header", 5.97) + line("tiny", 5.94), options=doc)
        self.assertEqual([(i["text"], i["severity"]) for i in self.issues],
                         [("3", "warning"), ("header", "warning"), ("tiny", "error")])
        self.scan(line("1", 6.97))
        self.assertEqual(self.codes, ["FONT_TOO_SMALL"])

    def test_transparent_grids_and_dark_strokes(self):
        self.scan(line(), stroke(color=".6901961", alpha=".4")
                  + stroke(space="DeviceRGB", color=".69 .71 .72", alpha=".4"))
        self.assertFalse(self.codes)
        for color, alpha in [("0", "1"), (".6901961", "1"), ("1 0 0", "1"),
                             ("1 .4 1", ".4")]:
            with self.subTest(color=color, alpha=alpha):
                space = "DeviceRGB" if " " in color else "DeviceGray"
                self.scan(line(), stroke(color=color, space=space, alpha=alpha))
                self.assertEqual(self.codes, ["LINE_THROUGH_TEXT"])

    def test_transform_and_grouping(self):
        self.scan(line(), stroke(0, 0, 0, 50, matrix="0 1 -1 0 50 15") + stroke())
        self.assertEqual(self.codes, ["LINE_THROUGH_TEXT"])
        self.assertEqual(self.issues[0]["segment"], [[50, 15], [0, 15]])

    def test_grids_ticks_frames_and_missed_core(self):
        box = ('<moveto x="5" y="15"/><lineto x="70" y="15"/>'
               '<lineto x="70" y="75"/><lineto x="5" y="75"/><closepath/>')
        frame = f"<clip_path>{box}</clip_path><stroke_path>{box}</stroke_path>"
        self.scan(line(), frame + stroke(color="1") + stroke(color=".78")
                  + stroke(color="1 1 1", space="DeviceRGB")
                  + stroke(color=".78 .81 .92", space="DeviceRGB")
                  + stroke(20, 15, 25, 15) + stroke(0, 11, 50, 11)
                  + stroke(0, 20, 20, 0))
        self.assertFalse(self.codes)
        self.scan(line(), stroke(20, 15, 26, 15, color=".77"))
        self.assertEqual(self.codes, ["LINE_THROUGH_TEXT"])

    def test_hatch_nested_clips_and_pop(self):
        outer = ('<clip_path transform="2 0 0 1 20 0">'
                 '<moveto x="0" y="0"/><lineto x="5" y="25"/>'
                 '<moveto x="5" y="0"/><lineto x="10" y="25"/></clip_path>')
        inner = ('<clip_path><moveto x="30" y="0"/>'
                 '<lineto x="60" y="25"/></clip_path>')
        hatch = stroke(0, 40, 40, 0)
        self.scan(line(), outer + inner + hatch + '<pop_clip/>' + stroke(y=30, v=30))
        self.assertFalse(self.codes)
        self.scan(line(), outer + inner + stroke(u=70))
        self.assertEqual(self.issues[0]["segment"], [[30, 15], [40, 15]])
        self.scan(line(), outer + inner + '<pop_clip/>' + hatch)
        self.assertEqual(self.issues[0]["segment"], [[20, 20], [40, 0]])
        self.scan(line(), outer + '<pop_clip/>' + stroke())
        self.assertEqual(self.issues[0]["segment"], [[0, 15], [50, 15]])

    def test_rotated_labels(self):
        def label(offset):
            chars = ""
            for x in (10, 20):
                y = x + offset
                chars += (f'<char c="A" quad="{x} {y} {x+10} {y+10} '
                          f'{x-4} {y+4} {x+6} {y+14}"/>')
            return (f'<line dir="1 1" bbox="6 {10+offset} 30 {34+offset}">'
                    f'<font size="10">{chars}</font></line>')

        self.scan(label(0) + label(10), options=["--overlap-ratio", 0])
        self.assertFalse(self.codes)
        self.scan(label(0) + label(4))
        self.assertEqual(self.codes, ["TEXT_OVERLAP"])
        self.assertAlmostEqual(self.issues[0]["ratio"], .45)
        self.scan(line(box="20 10 30 17") + label(0))
        self.assertFalse(self.codes)
        missing = line().replace('<line ', '<line dir="1 1" ')
        self.scan(missing + line())
        self.assertEqual(self.issues[0]["ratio"], 1)

    def test_xml_controls(self):
        invalid = [*range(9), 11, 12, *range(14, 32)]
        junk = "".join(f"&#{n};&#x{n:04X};{chr(n)}" for n in invalid)
        self.scan(line("Z", 5).replace("Z", "A" + junk + "&#x20;&#32;B"), junk + stroke())
        self.assertEqual(self.codes, ["FONT_TOO_SMALL", "LINE_THROUGH_TEXT"])
        self.assertEqual(self.issues[0]["text"], "A  B")

    def test_font_results_survive_broken_xml(self):
        fonts = HEADER + f"{'Some Font':<36} {'Type 3':<17} {'Custom':<16} no  yes yes      3  0\n"
        for tool in ("mutool draw", "mutool trace"):
            with self.subTest(tool=tool):
                report = self.scan(fonts=fonts, expected=2, override={tool: "<broken"})
                self.assertEqual(self.calls[0], "pdffonts")
                self.assertEqual([i["code"] for i in report["issues"]],
                                 ["FONT_TYPE3", "FONT_NOT_EMBEDDED"])

    def test_invalid_output_and_command_failures(self):
        for tool, result in [("pdfinfo", "Pages: 2\n"),
                             ("pdfinfo", "Pages: 1\nPage size: 90 x 80 pts"),
                             ("mutool draw", "<broken"), ("mutool trace", "<document/>"),
                             ("pdffonts", ""), ("pdffonts", None), ("mutool draw", None)]:
            with self.subTest(tool=tool, result=result):
                self.scan(expected=2, override={tool: result})

    def test_missing_commands_and_file(self):
        with patch.object(shutil, "which", return_value=None), patch.object(subprocess, "run") as run:
            status, _, err = invoke(self.pdf)
            self.assertEqual(status, 2)
            for name in ("mutool", "pdffonts", "pdfinfo"):
                self.assertIn(name, err)
            run.assert_not_called()
        status, _, err = invoke(self.pdf.with_name("absent.pdf"))
        self.assertEqual(status, 2)
        self.assertIn("absent.pdf", err)


def make_pdf(family=b"Helvetica", stream=None):
    stream = stream or b"BT /F1 10 Tf 10 50 Td (Sample) Tj ET\n0 53 m 80 53 l S\n"
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Count 1 /Kids [3 0 R] >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 100 80] "
        b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /%s >>" % family,
        b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"endstream",
    ]
    data = b"%PDF-1.4\n"
    entries = b"0000000000 65535 f \n"
    for i, obj in enumerate(objects, 1):
        entries += b"%010d 00000 n \n" % len(data)
        data += b"%d 0 obj\n" % i + obj + b"\nendobj\n"
    return (data + b"xref\n0 6\n" + entries + b"trailer\n<< /Size 6 /Root 1 0 R >>\n"
            + b"startxref\n%d\n%%%%EOF\n" % len(data))


@unittest.skipUnless(all(shutil.which(t) for t in ("mutool", "pdfinfo", "pdffonts")),
                     "requires MuPDF and Poppler tools")
class SmokeTests(unittest.TestCase):
    def test_tex_cli_and_family_majority(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "main.tex"
            folder = root.parent / "plots"
            folder.mkdir()
            a, b, c = [folder / f"{name}.pdf" for name in "abc"]
            a.write_bytes(make_pdf(b"Times-Roman"))
            b.write_bytes(make_pdf(b"Times-Bold"))
            c.write_bytes(make_pdf())
            root.write_text(r"\graphicspath{{unused/}{plots/}}\input{part}")
            (root.parent / "part.tex").write_text(r"""\include{main}
% \begin{figure}\includegraphics{missing}\end{figure}
\begin{figure*}\includegraphics[trim=0 0 0 0,width=.8\textwidth]{a}\end{figure*}
\begin{figure}\includegraphics[width=.5\columnwidth]{c.pdf}\end{figure}""")
            status, out, err = invoke(b, "--tex-root", root, "--text-width-pt", 200,
                                      "--col-width-pt", 120, "--min-width-ratio", .7,
                                      "--target-width-pt", 150, "--json")
            self.assertEqual(status, 0, err)
            reports = json.loads(out)
            self.assertEqual(reports[0]["issues"][0]["code"], "INCLUDE_WARNING")
            self.assertEqual([r["min_font_pt"] for r in reports[1:]], [10, 16, 6])
            self.assertEqual([r["path"] for r in reports[1:]], list(map(str, [b, a, c])))
            for code in ("FONT_FAMILY_MIXED", "FIG_TOO_NARROW"):
                self.assertEqual([r["path"] for r in reports
                                  if any(i["code"] == code for i in r["issues"])], [str(c)])
            for files in [(a,), (a, b), (a, c), (a, a, c)]:
                self.assertNotIn("FONT_FAMILY_MIXED", invoke(*files)[1])
            self.assertEqual(invoke(a, b, c)[1].count("FONT_FAMILY_MIXED"), 1)

    @unittest.skipUnless(shutil.which("pdfimages"), "requires pdfimages")
    def test_real_inline_raster(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "inline.pdf"
            path.write_bytes(make_pdf(stream=b"q 72 0 0 72 0 0 cm BI /W 2 /H 2 /CS /G /BPC 8 ID "
                                             b"\x00\xff\xff\x00 EI Q\n"))
            status, out, err = invoke(path, "--json")
            self.assertEqual(status, 0, err)
            low, = [i for i in json.loads(out)[0]["issues"] if i["code"] == "RASTER_LOW_DPI"]
            self.assertEqual((low["severity"], low["effective_dpi"]), ("error", 2))

    def test_closed_stdout_pipe(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "generated.pdf"
            path.write_bytes(make_pdf())
            reader, writer = os.pipe()
            os.close(reader)
            with os.fdopen(writer, "wb") as pipe:
                proc = subprocess.run([sys.executable, checker.__file__, path],
                                      stdout=pipe, stderr=subprocess.PIPE)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(proc.stderr, b"")

    def test_real_pdf(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "generated.pdf"
            path.write_bytes(make_pdf())
            status, out, err = invoke(path, "--json", "--strict")
            self.assertEqual(status, 1, err or out)
            report, = json.loads(out)
            self.assertEqual(report["min_font_pt"], 10)
            font_issue, crossing = report["issues"]
            self.assertEqual(font_issue["code"], "FONT_NOT_EMBEDDED")
            self.assertEqual(crossing["code"], "LINE_THROUGH_TEXT")
            self.assertEqual(crossing["segment"], [[0, 27], [80, 27]])


if __name__ == "__main__":
    unittest.main()
