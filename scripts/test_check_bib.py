"""Exercise the CLI with offline HTTP responses in each provider's wire format."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import tempfile
from threading import Barrier
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

if __package__:
    from . import check_bib as runner
else:
    import check_bib as runner


TITLE = "Accel-Sim & GPUs"
ARTICLE = r"@article{a,title={{Accel-Sim} \& GPUs},author={Jane Smith},year=2021,journal={Proc. X}}"
PREPRINT = r"@misc{a,title={{Accel-Sim} \& GPUs},author={Smith, Jane},year=2021,eprint={2101.12345}}"


def cross(**changes):
    work = {"title": [TITLE], "container-title": ["Proc. X"], "type": "proceedings-article",
            "published": {"date-parts": [[2021, 6]]}, "DOI": "10.1234/example",
            "author": [{"family": "Smith", "given": "Jane"}]}
    work.update(changes)
    return work


class CheckBibTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.bib = self.root / "refs.bib"
        self.bib.write_text(ARTICLE)
        self.hits = []
        self.items = []
        self.works = []
        self.direct = cross()
        self.requests = []
        mock = patch("urllib.request.urlopen", side_effect=self.respond)
        self.http = mock.start()
        self.addCleanup(mock.stop)

    def respond(self, request, timeout):
        url = urlsplit(request.full_url)
        self.requests.append((url, parse_qs(url.query), request.headers, timeout))
        if url.hostname == "dblp.org":
            self.assertEqual(url.path, "/search/publ/api")
            hits = {"@total": str(len(self.hits))}
            if self.hits:
                hits["hit"] = [{"info": info} for info in self.hits]
            data = {"result": {"hits": hits}}
        elif url.hostname == "api.crossref.org":
            data = {"message": self.direct if url.path.startswith("/works/") else {"items": self.items}}
        else:
            self.assertEqual(url.hostname, "api.openalex.org")
            data = {"results": self.works}
        return io.BytesIO(json.dumps(data).encode())

    def cli(self, *flags, expected=0):
        out = io.StringIO()
        with redirect_stdout(out):
            status = runner.main([str(self.bib), "--json", "--delay", "0", *map(str, flags)])
        self.assertEqual(status, expected, out.getvalue())
        return json.loads(out.getvalue())

    def test_parser(self):
        self.bib.write_text(r"""
        % @misc{ignore,title={ignored}}
        @string{short = "{Accel-Sim}"}
        @article(k, title = short # " \& {GPU {Models}} --
               {Garc\'ia}", author = {Jane Smith and M{\"u}ller, Eva},
               year=2024, archivePrefix={arXiv}, eprint="2401.12345")
        @article{b,title="B",journal={CoRR}}
        @inproceedings{c,title={C},eprint={2020.11111},booktitle={ISCA}}
        @article{d,title={D},note={arXiv preprint}}
        """)
        a, b, c, d = self.cli("--offline")["entries"]
        self.assertEqual(a["title"], "Accel-Sim & GPU Models - Garcia")
        self.assertEqual(a["surnames"], ["smith", "muller"])
        self.assertEqual(a["archiveprefix"], "arXiv")
        self.assertEqual([e["is_preprint"] for e in (a, b, c, d)], [True, True, False, True])
        self.http.assert_not_called()

    def test_citations(self):
        main = self.root / "main.tex"
        main.write_text(r"""% \cite{hidden}
        \input{part} % \cite{other}
        50\% \citep[see][p. 2]{x, y}""")
        (self.root / "part.tex").write_text(r"\input{main}\textcite{z}")
        for path in (main, self.root):
            results = self.cli("--offline", "--strict", "--tex-root", path, expected=1)["results"]
            self.assertEqual([(r["key"], r["code"]) for r in results],
                             [(k, "UNDEFINED_CITE") for k in "xyz"] + [("a", "UNCITED_BIB")])
        self.http.assert_not_called()

    def test_cite_variants_and_missing_include(self):
        main = self.root / "main.tex"
        main.write_text(r"\input{missing}\include{plot.pgf}\input{part}")
        commands = ("cite citep Citet citealt citealp citeauthor citeyear citeyearpar "
                    "autocite textcite parencite footcite fullcite nocite").split()
        (self.root / "plot.pgf").write_text(" ".join(
            rf"\{cmd}*[see]{{{cmd}}}" for cmd in commands))
        (self.root / "plot.pgf.tex").write_text(r"\cite{wrong}")
        (self.root / "part.tex").write_text(r"\Citet{a}")
        results = self.cli("--offline", "--tex-root", main)["results"]
        self.assertEqual((results[0]["code"], results[0]["key"]), ("INCLUDE_WARNING", "missing"))
        self.assertEqual([r["key"] for r in results[1:]], sorted(commands))

    def test_nocite_all(self):
        self.bib.write_text(ARTICLE + "@misc{b,title={Other}}")
        main = self.root / "main.tex"
        main.write_text(r"\nocite{*}\cite{unknown}")
        summary = self.cli("--only-cited", "--tex-root", main)["summary"]
        self.assertEqual(summary["checked"], 2)
        self.assertEqual(summary["counts"], {"NOT_FOUND": 2, "UNDEFINED_CITE": 1})

    def test_only_cited_requires_root(self):
        with redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit):
            runner.main([str(self.bib), "--only-cited"])
        self.assertIn("--only-cited 需要同时指定 --tex-root", err.getvalue())
        self.http.assert_not_called()

    def test_only_cited_and_parameters(self):
        self.bib.write_text(ARTICLE + "@misc{b,title={Other}}")
        (self.root / "main.tex").write_text(r"\citealt{a}")
        self.items.append(cross())
        result = self.cli("--tex-root", self.root, "--only-cited", "--mailto", "test@example.org", "--timeout", "7")
        self.assertEqual(result["summary"]["counts"], {"OK": 1, "UNCITED_BIB": 1})
        self.assertEqual(len(self.requests), 3)
        for url, params, headers, timeout in self.requests:
            self.assertIn([TITLE], params.values())
            self.assertIn("User-agent", headers)
            self.assertEqual(timeout, 7)
            if url.hostname != "dblp.org":
                self.assertEqual(params["mailto"], ["test@example.org"])

    def test_published_and_preprint_filter(self):
        self.bib.write_text(PREPRINT)
        self.hits.append({"title": TITLE + ".", "venue": "CoRR", "year": "2021",
                          "authors": {"author": {"text": "Jane Smith 0001"}}})
        self.items.append(cross(**{"container-title": ["bioRxiv"]}))
        self.works.append({"display_name": TITLE, "publication_year": 2021,
                           "primary_location": {"source": {"display_name": "Zenodo"}}})
        self.assertEqual(self.cli("--strict")["summary"]["counts"], {"OK": 1})
        self.hits.append({"title": TITLE, "venue": "ISCA", "year": "2022",
                          "doi": "10.1234/conf", "authors": {"author": ["J. Smith"]}})
        issue, = self.cli("--strict", expected=1)["results"]
        self.assertEqual(issue["code"], "ARXIV_PUBLISHED")
        for value in ("ISCA", "2022", "10.1234/conf"):
            self.assertIn(value, issue["message"])

    def test_retracted(self):
        self.items.append(cross())
        self.works.append({"title": TITLE, "is_retracted": True, "doi": "https://doi.org/10.1234/example",
                           "authorships": [{"author": {"display_name": "Jane Smith"}}]})
        issue, = self.cli()["results"]
        self.assertEqual((issue["code"], issue["severity"]), ("RETRACTED", "error"))
        self.works.clear()
        for fields in ({"update-to": [{"type": "retraction"}]}, {"relation": {"is-retracted-by": [{"id": "10.1/x"}]}}):
            self.items = [cross(**fields)]
            self.assertEqual(self.cli()["results"][0]["code"], "RETRACTED")

    def test_doi_first_and_year_mismatch(self):
        self.bib.write_text(ARTICLE[:-1] + ",doi={https://doi.org/10.1234/example}}")
        self.direct = cross(published={"date-parts": [[2023]]})
        issue, = self.cli()["results"]
        self.assertEqual(self.requests[0][0].path, "/works/10.1234/example")
        self.assertEqual(issue["code"], "METADATA_MISMATCH")
        self.direct = cross(title=["Unrelated publication"])
        self.assertEqual(self.cli()["results"][0]["code"], "METADATA_MISMATCH")

    def test_not_found_and_wrong_author(self):
        self.items.append(cross(author=[{"family": "Lee"}]))
        issue, = self.cli()["results"]
        self.assertEqual(issue["code"], "NOT_FOUND")
        self.assertIn("未在公开库命中，需人工复核", issue["message"])

    def test_timeouts_count_entries(self):
        self.http.side_effect = TimeoutError("read timed out")
        result = self.cli("--strict", expected=1)
        self.assertEqual(result["summary"]["counts"], {"LOOKUP_ERROR": 1})
        self.assertEqual(result["summary"]["incomplete"], 1)
        self.assertEqual(result["summary"]["source_failures"], {"CrossRef": 1, "OpenAlex": 1, "DBLP": 1})
        self.assertEqual(result["summary"]["affected_entries"], 1)
        self.assertIn("read timed out", result["results"][0]["message"])

    def test_doi_404(self):
        self.bib.write_text(ARTICLE[:-1] + ",doi={10.1234/example}}")
        self.http.side_effect = [HTTPError("url", 404, "Not Found", {"Content-Type": "text/html"}, None),
                                 io.BytesIO(json.dumps({"message": {"items": [cross()]}}).encode())]
        result = self.cli("--sources", "crossref", "--strict", expected=1)
        issue, = result["results"]
        self.assertEqual((issue["code"], issue["severity"]), ("DOI_NOT_FOUND", "warning"))
        self.assertEqual(result["summary"]["source_failures"], {})
        self.bib.write_text(ARTICLE)
        self.http.side_effect = HTTPError("url", 404, "Not Found", {}, None)
        self.assertEqual(self.cli("--sources", "crossref")["summary"]["counts"], {"LOOKUP_ERROR": 1})

    def test_retry_success(self):
        self.http.side_effect = [HTTPError("url", 429, "Too Many Requests", {}, None),
                                 io.BytesIO(b'{"results":[]}')]
        with patch.object(runner.time, "sleep") as sleep:
            result = self.cli("--sources", "openalex", "--delay", "1")
            sleep.assert_called_once_with(4)
        self.assertEqual(result["summary"]["source_failures"], {})
        self.assertEqual(self.http.call_count, 2)

    def test_partial_failure(self):
        self.http.side_effect = [HTTPError("url", 429, "Too Many Requests", {}, None),
                                 HTTPError("url", 429, "Too Many Requests", {}, None),
                                 io.BytesIO(json.dumps({"message": {"items": [cross()]}}).encode()),
                                 io.BytesIO(b"<html>Challenge</html>")]
        with patch.object(runner.time, "sleep") as sleep:
            result = self.cli()
            sleep.assert_called_once_with(1.5)
        self.assertEqual(result["summary"]["counts"], {"OK": 1})
        self.assertEqual(result["summary"]["incomplete"], 0)
        self.assertEqual(result["summary"]["source_failures"], {"DBLP": 1, "OpenAlex": 1})
        first, second = result["results"][0]["partial_errors"]
        self.assertIn("429", first["message"])
        self.assertIn("OpenAlex 返回非 JSON 响应", second["message"])

    def test_incomplete_without_title(self):
        self.bib.write_text("@misc{key,year=2020}")
        result = self.cli("--strict", expected=1)
        self.assertEqual(result["summary"]["incomplete"], 1)
        self.assertEqual(result["summary"]["counts"], {"METADATA_MISMATCH": 1})
        self.http.assert_not_called()

    def test_failure_keeps_other_findings(self):
        self.bib.write_text(PREPRINT)
        self.items.append(cross())
        self.works.append({"title": TITLE, "is_retracted": True})

        def fail_dblp(request, timeout):
            if request.host == "dblp.org":
                raise TimeoutError("timeout")
            return self.respond(request, timeout)

        self.http.side_effect = fail_dblp
        result = self.cli()
        self.assertEqual(result["summary"]["counts"],
                         {"ARXIV_PUBLISHED": 1, "RETRACTED": 1})
        self.assertEqual(result["summary"]["source_failures"], {"DBLP": 1})

    def test_controls(self):
        self.bib.write_text("""
        @IEEEtranBSTCTL{ctl, CTLuse_forced_etal = "yes"}
        @ieeetranbstctl(other)
        @PREAMBLE{"text"}
        @Comment{ @article{ignored,title={X}} }
        @String{short = "Paper"}
        @article{a,title=short}
        """)
        (self.root / "main.tex").write_text(r"\cite{a}")
        result = self.cli("--tex-root", self.root)
        self.assertEqual(result["summary"]["entries"], 1)
        self.assertEqual(result["summary"]["counts"], {"NOT_FOUND": 1})
        self.assertEqual(result["entries"][0]["title"], "Paper")

    def test_sources_and_throttle(self):
        self.bib.write_text(ARTICLE[:-1] + ",doi={10.1234/example}}")
        with patch.object(runner.time, "monotonic", return_value=10), patch.object(runner.time, "sleep") as sleep:
            self.cli("--sources", "crossref,openalex", "--delay", "1")
            sleep.assert_called_once_with(1)
        self.assertEqual([r[0].hostname for r in self.requests],
                         ["api.crossref.org", "api.crossref.org", "api.openalex.org"])
        self.requests.clear()
        self.cli("--sources", "dblp")
        self.assertEqual([r[0].hostname for r in self.requests], ["dblp.org"])

    def test_invalid_options(self):
        for flags in (["--workers", "0"], ["--sources", "bad"], ["--sources", ""]):
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                runner.main([str(self.bib), *flags])
        self.http.assert_not_called()

    def test_html_partial_no_match(self):
        def respond(request, timeout):
            if request.host == "dblp.org":
                response = io.BytesIO(b'{"result":{"hits":{"@total":"0"}}}')
                response.headers = {"Content-Type": "text/html; charset=utf-8"}
                return response
            return self.respond(request, timeout)

        self.http.side_effect = respond
        self.assertEqual(self.cli()["summary"]["counts"], {"NOT_FOUND": 1})
        self.bib.write_text(ARTICLE + "@misc{b,title={Other}}")
        for sources in ("dblp", "dblp,crossref"):
            args = [str(self.bib), "--sources", sources, "--delay", "0"]
            with redirect_stdout(io.StringIO()) as out:
                runner.main(args)
            self.assertEqual(out.getvalue().count("返回非 JSON 响应"), 1)
            self.assertIn("DBLP 2 条", out.getvalue())
            self.assertIn("--verbose", out.getvalue())
            with redirect_stdout(io.StringIO()) as out:
                runner.main(args + ["--verbose"])
            self.assertEqual(out.getvalue().count("DBLP 返回非 JSON 响应"), 2)

    def test_concurrent_cache(self):
        self.bib.write_text(ARTICLE + "@misc{b,title={Other}}")
        cache = self.root / "cache.json"
        barrier = Barrier(2, timeout=3)

        def respond(request, timeout):
            barrier.wait()
            return self.respond(request, timeout)

        self.http.side_effect = respond
        result = self.cli("--cache", cache, "--workers", "2", "--sources", "dblp")
        self.assertEqual([r["key"] for r in result["results"]], ["a", "b"])
        self.assertEqual(len(json.loads(cache.read_text())), 2)

    def test_interrupted_cache(self):
        self.bib.write_text(ARTICLE + "@misc{b,title={Other}}")
        cache = self.root / "cache.json"
        self.http.side_effect = [io.BytesIO(b'{"results":[]}'), KeyboardInterrupt()]
        with self.assertRaises(KeyboardInterrupt):
            self.cli("--cache", cache, "--workers", "1", "--sources", "openalex")
        self.assertEqual(len(json.loads(cache.read_text())), 1)

    def test_broken_pipe(self):
        with patch("builtins.print", side_effect=BrokenPipeError):
            self.assertEqual(runner.main([str(self.bib), "--offline"]), 0)

    def test_cache(self):
        cache = self.root / "cache.json"
        self.items.append(cross())
        first = self.cli("--cache", cache)
        self.assertEqual(len(json.loads(cache.read_text())), 3)
        self.http.reset_mock()
        self.assertEqual(self.cli("--cache", cache), first)
        self.http.assert_not_called()
        self.bib.write_text(ARTICLE + "@misc{b,title={Other}}")
        self.cli("--cache", cache)
        self.assertEqual(self.http.call_count, 3)
        self.assertEqual(len(json.loads(cache.read_text())), 6)

    def test_refresh_cache(self):
        cache = self.root / "cache.json"
        self.cli("--cache", cache)
        self.items.append(cross())
        refreshed = self.cli("--cache", cache, "--refresh", "--sources", "crossref")
        self.assertEqual(refreshed["summary"]["counts"], {"OK": 1})
        self.http.reset_mock()
        self.assertEqual(self.cli("--cache", cache), refreshed)
        self.http.assert_not_called()

    def test_invalid_input(self):
        with redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit) as raised:
            runner.main([str(self.root / "missing.bib")])
        self.assertEqual(raised.exception.code, 2)
        self.assertIn("missing.bib", err.getvalue())
        self.http.assert_not_called()


if __name__ == "__main__":
    unittest.main()
