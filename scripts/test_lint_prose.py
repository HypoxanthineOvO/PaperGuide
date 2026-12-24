"""CLI tests for deterministic prose checks, including real Git snapshots."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().with_name("lint_prose.py")


class ProseTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def write(self, name, content):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return path

    def cli(self, *args, status=0):
        result = subprocess.run([sys.executable, SCRIPT, *args], capture_output=True, text=True)
        self.assertEqual(result.returncode, status, result.stderr + result.stdout)
        if status == 2:
            self.assertTrue(result.stderr)
        return result.stdout

    def report(self, *args, status=0):
        result = json.loads(self.cli(*args, "--json", status=status))
        self.summary = result["summary"]
        self.items = result["findings"]
        for item in self.items:
            self.assertGreaterEqual(item["line"], 1)
            self.assertTrue(item["file"] and item["snippet"] and item["message"])
            self.assertIn(item["severity"], ("warning", "error", "info"))
        return [f["code"] for f in self.items]

    def scan(self, text, *args, status=0):
        return self.report(self.write("main.tex", text), *args, status=status)

    def diff(self, a, b, *args, status=0):
        return self.report("--diff-macros", self.write("a.tex", a), self.write("b.tex", b),
                           *args, status=status)

    def test_include(self):
        child = self.write("sub/b.tex", "% TODO\nFIXME.\n" + r"\input{main}")
        self.write("sub/a.tex", r"\include{b.tex}")
        codes = self.scan(r"\input{sub/a} \input{missing} % \input{ignored}")
        self.assertCountEqual(codes, ["PLACEHOLDER", "INCLUDE_WARNING", "INCLUDE_WARNING"])
        item = next(f for f in self.items if f["code"] == "PLACEHOLDER")
        self.assertEqual((item["file"], item["line"]), (str(child), 2))
        self.assertIn("WARNING", self.cli(self.root / "main.tex"))

    def test_paths(self):
        a = self.write("a.tex", r"\input{sub/b} TODO")
        b = self.write("sub/b.tex", "TBD")
        self.write("ignore.txt", "XXXX")
        for args in [(a, b), (self.root,)]:
            self.assertEqual(self.report(*args), ["MULTI_FILE_MODE"] + ["PLACEHOLDER"] * 2)
        self.write("a.tex", r"TODO \begin{document}FIXME\end{document} TBD")
        self.assertEqual(self.report(a, b), ["MULTI_FILE_MODE"] + ["PLACEHOLDER"] * 2)

    def test_skip_order_for_directory_and_multiple_paths(self):
        folder = self.root / "paper"
        a = self.write("paper/a.tex", r"\newacronym{a}{CPU}{unit} CPU \caption{\gls{a}} \input{missing}")
        b = self.write("b.tex", r"\begin{abstract}\gls{a}\end{abstract}\gls{a}")
        for paths in [(folder,), (a, b)]:
            self.assertEqual(self.report(*paths, "--strict"), ["MULTI_FILE_MODE"])
            self.assertEqual(self.items[0]["severity"], "info")

    def test_blocks_and_math(self):
        envs = "equation equation* align align* algorithm tikzpicture tabular tblr lstlisting verbatim"
        text = "".join("\\begin{" + e + "}\nTODO. A. B.\n\\end{" + e + "}\n" for e in envs.split())
        text += r"\[TODO. A. B.\] $$TODO$$ $a. b. TODO$ passes. Next."
        self.assertEqual(self.scan(text, "--max-para-words", "3"), [])
        self.assertEqual(self.summary["sentences"], 2)
        self.assertIn("LONG_PARAGRAPH", self.scan(text, "--max-para-words", "2"))

    def test_bibliography_is_not_prose(self):
        entries = "\\begin{thebibliography}{99}\n" + "A. B. C. D. " * 80 + "\n\\end{thebibliography}"
        self.assertEqual(self.scan(r"\begin{document}Body text.\end{document}" + entries), [])

    def test_placeholders_controls_and_comments(self):
        text = "TODO TBD FIXME XXXX TODOs " + r"14\% TODO % FIXME" + "\n\x00\x08\x0b\x1f"
        self.assertCountEqual(self.scan(text, "--strict", status=1),
                              ["PLACEHOLDER"] * 5 + ["CONTROL_BYTE"] * 4)
        self.assertEqual(self.scan("14% TODO", "--mode", "plain"), ["PLACEHOLDER"])
        self.assertEqual(self.scan("A. % TODO\nB.\n\nC."), [])

    def test_split_and_short_boundaries(self):
        text = (r"Fig. Tab. Sec. Eq. Ref. e.g. i.e. et al. vs. No. Prof. Dr. Vol. pp. cf. "
                r"3.25 \MetricA2. We win.")
        self.assertEqual(self.scan(text), [])
        self.assertEqual(self.summary["sentences"], 2)
        self.assertEqual(self.scan("A. B. C. D."), ["SHORT_RUN"])
        self.assertEqual(self.scan("A. B. C D.", "--short-words", "2"), [])
        self.assertEqual(self.scan("A. B.", "--short-run", "2"), ["SHORT_RUN"])
        self.assertEqual(self.scan("w " * 200), [])
        self.assertEqual(self.scan("w " * 201), ["LONG_PARAGRAPH"])

    def test_tails(self):
        def paper(k, n, sep="\n\n"):
            return sep.join(["It works, resulting in gains."] * k + ["We test."] * (n-k))
        self.assertEqual(self.scan(paper(1, 7)), [])
        self.assertAlmostEqual(self.summary["participle_ratio"], 1/7)
        self.assertEqual(self.scan(paper(3, 20)), ["PARTICIPLE_TAIL"] * 3)
        self.assertEqual(self.scan(paper(2, 20, " "), "--short-run", "30"), ["PARTICIPLE_TAIL"] * 2)
        words = ("making enabling highlighting demonstrating ensuring allowing showing indicating "
                 "reflecting suggesting providing yielding achieving").split() + ["leading to"]
        self.assertEqual(self.scan("\n\n".join(f"A, {w} B." for w in words)),
                         ["PARTICIPLE_TAIL"] * len(words))

    def test_jargon(self):
        words = ("harness orchestration orchestrate plug-and-play zero-drift "
                 "Steelman three-arm four-arm delve tapestry pivotal multifaceted game-changer "
                 "unprecedented leverage leverages leveraged leveraging Crucially").split()
        words += ["end-to-end workflow", "one-way read-only", "quality gate", "CI pipeline",
                  "under the hood", "move the needle"]
        self.assertEqual(self.scan("\n\n".join(words)), ["JARGON_HARD"] * len(words))
        self.assertEqual(self.scan("A--B 1--5 clock schedule producer consumer budget gap mechanical leverage."), [])
        self.assertEqual(self.scan("Pipeline and gate, hook audit workflow modular integration.", "--strict"),
                         ["JARGON_CONTEXT"] * 6)
        self.assertTrue(all(f["severity"] == "info" for f in self.items))

    def test_technical_terms_and_dashes(self):
        self.assertEqual(self.scan("Branch rollback, closed-loop DVFS, HTM fallback path, IEEE 1500 test wrapper.",
                                   "--strict"), ["JARGON_CONTEXT"] * 4)
        self.assertEqual(self.scan("A---B---C.\n\nD---E ---- F."), [])
        self.assertEqual(self.scan("A---B---C. D---E.\n\nA---B---C---D---E.", "--strict"),
                         ["EM_DASH_DENSE"] * 2)

    def test_hardware_context_in_same_sentence(self):
        hardware = "stage stall fetch decode issue execute front-end back-end warp SM instruction microarchitecture processor hardware"
        logic = "logic clock power NAND NOR XOR AND OR transistor SRAM DRAM circuit threshold delay"
        text = [w + " pipeline." for w in hardware.split()] + [w + " gate." for w in logic.split()]
        self.assertEqual(self.scan("\n\n".join(text) + "\n\nPipeline. Gate."), ["JARGON_CONTEXT"] * 2)

    def test_acronym_stream(self):
        self.write("fig.tex", r"""\caption[\Gls{a}]{\textbf{CPU} \gls{a} \Glspl{b}
\glspl{a} \acrshort{b}}""")
        codes = self.scan(r"""\newacronym[plural={CPUs}]{a}{CPU}{central unit}
\newacronym{b}{GPU}{graphics unit}
\begin{document}
GPU \caption{\gls{b}} \gls{a}
\glsresetall
\input{fig}
\label{CPU} \emph{GPU}
CPU CPU \gls{a}
\acrshort{b} \glspl{b} GPU
\end{document}""")
        self.assertEqual(codes, ["ACRONYM_CAPTION_GLS"] * 4 + ["ACRONYM_FIRST_USE"] * 3)
        self.assertEqual([f["line"] for f in self.items], [1, 1, 1, 2, 2, 8, 9])
        self.assertEqual(self.items[4]["severity"], "info")

    def test_acronym_document_default(self):
        base = r"\newacronym{a}{CPU}{unit} CPU \begin{document}"
        self.assertEqual(self.scan(base + r"\caption{CPU} \Gls{a} CPU"), [])
        self.assertEqual(self.scan(base + " CPU"), ["ACRONYM_FIRST_USE"])
        self.assertEqual(self.scan(base + r"\glsresetall \gls{a} \glsresetall CPU"), ["ACRONYM_FIRST_USE"])

    def test_abstract_reset(self):
        body = self.write("body.tex", r"\gls{other} \Gls{a} \glspl{a}")
        for cmd in "gls Gls glspl Glspl acrfull acrlong glsxtrfull".split():
            with self.subTest(cmd=cmd):
                base = r"\begin{abstract}" + rf"\{cmd}[foo]{{a}}" + r"\end{abstract}"
                self.assertEqual(self.scan(base + r"\input{body}", "--strict", status=1),
                                 ["ACRONYM_MISSING_RESET"])
                self.assertEqual(self.items[0]["file"], str(body))
                self.assertEqual(self.items[0]["severity"], "warning")
                self.assertEqual(self.scan(base + r"\glsresetall\input{body}"), [])
        self.assertEqual(self.scan(base + r"\Glspl{a}\glsresetall"), ["ACRONYM_MISSING_RESET"])
        self.assertEqual(self.scan(base + r"\acrshort{a}\glsxtrfull{a}"), [])

    def test_explicit_expansions(self):
        for cmd in "acrfull acrlong glsxtrfull".split():
            self.assertEqual(self.scan(r"\newacronym{a}{CPU}{unit}" + rf"\{cmd}{{a}} CPU"), [])

    def test_closed_pipe(self):
        for count in (1, 1000):
            path = self.write("pipe.tex", "TODO\n" * count)
            reader, writer = os.pipe()
            os.close(reader)
            with os.fdopen(writer, "wb") as output:
                result = subprocess.run([sys.executable, SCRIPT, path, "--strict"],
                                        stdout=output, stderr=subprocess.PIPE)
            self.assertEqual((result.returncode, result.stderr), (0, b""))

    def test_acronym_metadata(self):
        text = r"""\newacronym{a}{CPU}{unit}\glsresetall
\begin{IEEEkeywords}CPU\end{IEEEkeywords}
\begin{keywords}CPU\end{keywords}
\begin{abstract}CPU \gls{a}\end{abstract}
\title{CPU}\author{CPU}\markboth{CPU}{CPU}\hypersetup{pdftitle={CPU}}
CPU"""
        self.assertEqual(self.scan(text), ["ACRONYM_FIRST_USE"])
        self.assertEqual(self.items[0]["line"], 6)

    def test_float_short_forms(self):
        base = r"\newacronym{a}{CPU}{unit}\glsresetall "
        short = r"\acrshort{a}"
        bodies = [rf"\begin{{{env}}}{short}\end{{{env}}}"
                  for env in ("tabular", "tblr", "table*", "figure")]
        bodies.append(r"\caption{Result \acrshort{a}}")
        for body in bodies:
            with self.subTest(body=body):
                self.assertEqual(self.scan(base + body + r"\gls{a}" + body, "--strict"),
                                 ["ACRONYM_FIRST_USE"])
                self.assertEqual(self.items[0]["severity"], "info")
                self.assertIn(r"\gls{a}", self.items[0]["message"])
        self.assertEqual(self.scan(base + bodies[0] + short), ["ACRONYM_FIRST_USE"] * 2)
        self.assertEqual([f["severity"] for f in self.items], ["info", "warning"])

    def test_list_paragraphs(self):
        for env in ("itemize", "enumerate", "description"):
            text = (rf"\begin{{{env}}}" + (r"\item " + "w " * 60) * 4 +
                    r"\item " + "w " * 200 + "\n" + r"\item " + "w " * 201 +
                    rf"\end{{{env}}} After.")
            self.assertEqual(self.scan(text), ["LONG_PARAGRAPH"])
            self.assertEqual(self.items[0]["line"], 2)
            self.assertIn("201 words", self.items[0]["message"])

    def test_layout_includes_and_scaling(self):
        child = self.write("tables/data.tex", r"""\begin{table*}
\resizebox{\textwidth}{!}{data}
\scalebox{.9}{data}
\begin{tblr}[caption={A}]{
 colspec = { Q[l,m,1in] | Q[c,25.4mm] Q[2.54cm] Q[72.27pt] },
 rowsep=.49pt,
 colsep=2pt}
\end{tblr}
\end{table*}""")
        codes = self.scan(r"""\resizebox{5pt}{!}{logo}
\begin{document}
\input{tables/data}
\end{document}""", "--strict", status=1)
        self.assertCountEqual(codes, ["RESIZEBOX_USED"]*2 + ["LAYOUT_SQUEEZE", "TABLE_FIXED_NARROW"])
        self.assertTrue(all(f["file"] == str(child) and f["severity"] == "warning" for f in self.items))
        self.assertCountEqual([f["line"] for f in self.items], [2, 3, 4, 6])
        self.assertIn("305.1/516pt (59.1%)", next(f["message"] for f in self.items
                                                if f["code"] == "TABLE_FIXED_NARROW"))

    def test_fixed_table_boundaries(self):
        def table(options):
            return (r"\begin{table}\begin{tblr}{" + options +
                    r"}Data\end{tblr}\end{table}")
        for options in [r"width=\textwidth,colspec={X Q[c,10pt]}",
                        r"width=\linewidth,colspec={Q[10pt]}", "colspec={Q[10pt]X}",
                        "colspec={Q[10pt]Q[c,m]}", "colspec={lQ[10pt]}",
                        "colspec={Q[10pt]},colsep=1em", "colspec={Q[219.84pt]},rowsep=.5pt",
                        "colspec={Q[10pt]Q[1em]}"]:
            with self.subTest(options=options):
                self.assertEqual(self.scan(table(options)), [])
        self.assertEqual(self.scan(table("colspec={Q[219pt]}")), ["TABLE_FIXED_NARROW"])
        self.assertIn("231.0/252pt", self.items[0]["message"])
        self.assertEqual(self.scan(table("colspec={Q[1cm]}"), "--mode", "plain"), [])

    def test_layout_squeeze(self):
        text = r"""\setlength{\dbltextfloatsep}{3pt plus 2pt minus 1pt}
\setlength{\textfloatsep}{4.99pt}
\setlength{\dblfloatsep}{1mm}
\setlength{\textfloatsep}{5pt}
\setlength{\tabcolsep}{1pt}
% \vspace{-9pt}
\begin{document}
\vspace{-8pt} Ordinary prose.
\vspace*{-6pt}
\begin{figure}\vspace{-5.99pt}\caption{Title}\vspace{-7pt}\end{figure}
\vspace{-3mm}
Some text. \caption{Title}\vspace{-6pt}
\begin{tblr}{colspec={X},rowsep=0pt}\end{tblr}
\end{document}
\setlength{\dblfloatsep}{2pt}"""
        self.assertEqual(self.scan(text), ["LAYOUT_SQUEEZE"]*8)
        self.assertCountEqual([f["line"] for f in self.items], [1, 2, 3, 9, 10, 11, 12, 13])
        self.assertEqual(self.diff(text, text.replace("3pt plus", "9pt plus")), [])

    def test_tall_table_width_and_nested_spacing(self):
        text = r"""\begin{table}
\begin{talltblr}{
 colspec={Q[l,m,wd=2.6cm] Q[c,wd=20pt,colsep=40pt]},
 columns={colsep=2pt},
 rowsep=0.5pt,
 rows={rowsep=0.1pt},
 row{2-Z}={rowsep={0.2pt}},
 row{4}={rowsep=0}
}
TODO.
\end{talltblr}
\end{table}"""
        self.assertCountEqual(self.scan(text), ["TABLE_FIXED_NARROW"] + ["LAYOUT_SQUEEZE"]*3)
        self.assertCountEqual([i["line"] for i in self.items], [2, 6, 7, 8])
        self.assertIn("102.0/252pt", next(i["message"] for i in self.items
                                        if i["code"] == "TABLE_FIXED_NARROW"))
        for sep, expected in [("colsep={2pt}", "102.0"), ("colsep=0", "94.0"),
                              ("columns=[colsep=2pt]", "102.0")]:
            with self.subTest(sep=sep):
                self.scan(text.replace("columns={colsep=2pt}", sep))
                self.assertIn(expected, next(i["message"] for i in self.items
                                             if i["code"] == "TABLE_FIXED_NARROW"))

    def test_unbraced_lengths_zero_and_glue(self):
        text = r"""\setlength\textfloatsep{3pt plus 1pt}
\setlength{\textfloatsep}{0}
\setlength \dbltextfloatsep {4pt minus 1pt}
\setlength\dblfloatsep{5pt minus 3pt}
\setlength\textfloatsepfoo{2pt}
\begin{figure}\vspace{-6pt plus 1pt}
\vspace*{-7pt minus 2pt}
\vspace{-5pt minus 2pt}\end{figure}"""
        self.assertEqual(self.scan(text), ["LAYOUT_SQUEEZE"]*5)
        self.assertEqual([i["line"] for i in self.items], [1, 2, 3, 6, 7])

    def test_layout_numbers(self):
        old = r"""\includegraphics[width=0.92\textwidth]{fig.pdf}
\vspace*{0.92em}\hspace{0.92pt}\setlength{\tabcolsep}{0.92pt}
\begin{minipage}[t]{0.92\linewidth}
\resizebox{0.92\linewidth}{!}{Gain 14\%.}\end{minipage}"""
        new = old.replace("0.92", "0.83")
        self.assertEqual(self.diff(old, new), [])
        self.assertEqual(self.diff(old, new.replace("14", "17")), ["LITERAL_NUMBER_DIFF"])
        self.assertNotIn("0.92", self.items[0]["message"])

    def test_macro_diff(self):
        a = r"A uses \MetricOne1. Same. B uses \MetricTwo2."
        b = r"A uses \MetricTwo2. Same. B uses \MetricOne1."
        self.assertEqual(self.diff(a, b, "--strict", status=1), ["MACRO_DIFF"] * 2)
        self.assertTrue(all("moved" in f["message"] for f in self.items))
        self.assertEqual(self.diff(r"\ValA1", r"\ValB2", "--macro-prefix", "Val"), ["MACRO_DIFF"] * 2)
        self.assertEqual(self.diff(a, a.replace("uses", "has")), [])

    def test_numbers(self):
        self.assertEqual(self.diff("Gain 14% and 11 at 3.2x.", "Gain 27% at 3.1x."), ["LITERAL_NUMBER_DIFF"])
        for token in ["14%", "27%", "11", "3.2x"]:
            self.assertIn(token, self.items[0]["message"])
        self.assertEqual(self.diff("", r"Gain 14\%."), ["LITERAL_NUMBER_DIFF"])
        self.assertEqual(self.diff("11.", ""), ["LITERAL_NUMBER_DIFF"])

    def test_macro_prefix_hint(self):
        self.assertEqual(self.diff(r"\ValueOld.", r"\ValueNew{}. \SpeedGain.", "--strict"),
                         ["MACRO_PREFIX_HINT"])
        self.assertEqual(self.items[0]["severity"], "info")
        self.assertEqual(self.diff(r"\ValueOld.", ""), ["MACRO_PREFIX_HINT"])
        common = (r"\Cref \SI \SIrange \Metric \SysName \PowerName \Gls \Glspl \Begin \End "
                  r"\Section \Table \Figure \Custom{arg} \Other[opt]{arg}")
        self.assertEqual(self.diff("", common), [])
        self.assertEqual(self.diff(r"\ValueOld. A.", r"\ValueOld. B."), [])
        self.assertEqual(self.diff(r"\MetricA. A.", r"\MetricA. \ValueNew."), [])

    def test_polarity(self):
        self.assertEqual(self.diff(r"Cost decreases \MetricA.", r"New text. Cost increases \MetricA."),
                         ["POLARITY_FLIP"])
        self.assertEqual(self.diff(r"Reduced \MetricA.", r"Increased \MetricA."), ["POLARITY_FLIP"])
        self.assertEqual(self.diff("Improves 11.", "Worsens 11."), ["POLARITY_FLIP"])
        self.assertEqual(self.diff("Improves.", "Worsens."), [])
        self.assertEqual(self.diff("11.", "Neither 11 nor zero."), [])
        words = "not no never without cannot fail neither nor".split()
        self.assertEqual(self.diff(" ".join(f"A{i} 11." for i in range(8)),
                                   " ".join(f"A{i} {w} 11." for i, w in enumerate(words))),
                         ["POLARITY_FLIP"] * len(words))

    def test_git(self):
        def git(*args):
            subprocess.run(["git", "-C", self.root, "-c", "user.name=Test", "-c",
                            "user.email=test@example.org", "-c", "commit.gpgsign=false", *args],
                           capture_output=True, check=True)
        git("init")
        self.write("a.tex", r"\MetricA")
        self.write("sub/b.tex", "12.")
        self.write("layout.tex", r"\includegraphics[width=0.92\textwidth]{plot}")
        git("add", ".")
        git("commit", "-m", "old")
        git("rm", "a.tex")
        self.write("c.tex", r"\MetricA")
        self.write("sub/b.tex", "13.")
        self.write("layout.tex", r"\includegraphics[width=0.83\textwidth]{plot}")
        git("add", ".")
        git("commit", "-m", "new")
        self.write("sub/b.tex", "12.")
        args = ["--git-diff", "HEAD~1", "HEAD", "--repo", self.root]
        self.assertCountEqual(self.report(*args), ["MACRO_DIFF", "LITERAL_NUMBER_DIFF"])
        self.assertCountEqual(self.report(*args, "--macro-prefix", "Val", "--strict", status=1),
                              ["MACRO_PREFIX_HINT", "LITERAL_NUMBER_DIFF"])
        self.assertEqual(self.report(*args, "sub/", "--strict", status=1), ["LITERAL_NUMBER_DIFF"])
        self.cli(*args, "missing", status=2)
        self.cli("--git-diff", "invalid", "HEAD", "--repo", self.root, status=2)

    def test_errors(self):
        for args in [[], [self.root / "missing"], ["--short-run", "0", self.root],
                     ["--mode", "bad"], ["--diff-macros", "missing", "missing"]]:
            self.cli(*args, status=2)


if __name__ == "__main__":
    unittest.main()
