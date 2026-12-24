"""Check BibTeX references against TeX, Crossref, DBLP and OpenAlex."""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from difflib import SequenceMatcher
import html
import http.client
import json
import math
from pathlib import Path
import re
import sys
import tempfile
from threading import Lock
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request


def clean(s):
    s = re.sub(r"\\(?:url|text\w+|emph|mathrm|mathit|mathbf|mbox)\s*(?=\{)", "", s)
    s = re.sub(r"""\\(?:['`^"~=.]|[uvHckbrd](?![A-Za-z]))\s*\{?([A-Za-z])""",
               r"\1", s)
    s = re.sub(r"\\([&%_$#{}])", r"\1", s)
    return " ".join(s.replace("{", "").replace("}", "").replace("--", "-").split())


def normalize(s):
    s = unicodedata.normalize("NFKD", s.casefold())
    return " ".join(re.findall(r"[^\W_]+", "".join(
        c for c in s if not unicodedata.combining(c))))


def surnames(names):
    result = []
    for name in names:
        name = re.sub(r"\s+\d{4}$", "", name.strip())
        words = normalize(name.split(",")[0]).split()
        if words and words[-1] != "others":
            result.append(words[-1])
    return result


PREPRINT = re.compile(r"arxiv|\bcorr\b|preprint|biorxiv|medrxiv|ssrn|zenodo", re.I)


class BibParser:
    def __init__(self, text):
        self.text = text
        self.pos = 0
        self.macros = {}

    def take(self, pattern):
        match = re.compile(pattern).match(self.text, self.pos)
        if not match:
            raise ValueError(f"BibTeX 第 {self.text.count(chr(10), 0, self.pos)+1} 行需匹配 {pattern}")
        self.pos = match.end()
        return match.group()

    def peek(self):
        self.take(r"(?:\s|%[^\n]*)*")
        return self.text[self.pos:self.pos+1]

    def group(self):
        opening = self.take(r'[{"(]')
        end = {"{": "}", '"': '"', "(": ")"}[opening]
        start = self.pos
        depth = 0
        while self.pos < len(self.text):
            c = self.text[self.pos]
            self.pos += 1
            if c == "\\":
                self.pos += 1
            elif c == end and depth == 0:
                return self.text[start:self.pos-1]
            elif c == "{":
                depth += 1
            elif c == "}":
                depth -= 1
        raise ValueError(f"BibTeX 未闭合的 {opening}，位置 {start}")

    def value(self):
        parts = []
        while True:
            if self.peek() in ('"', '{'):
                parts.append(self.group())
            else:
                word = self.take(r"[^\s,#})%]+")
                parts.append(self.macros.get(word.lower(), word))
            if self.peek() != "#":
                return "".join(parts)
            self.pos += 1

    def parse(self):
        entries = {}
        header = re.compile(r"%[^\n]*|@([\w-]+)\s*(?=[{(])")
        while match := header.search(self.text, self.pos):
            self.pos = match.end()
            if not match[1]:
                continue
            kind = match[1].lower()
            if kind in ("comment", "preamble", "ieeetranbstctl"):
                self.group()
                continue
            end = "}" if self.take(r"[{(]") == "{" else ")"
            fields = {}
            if kind != "string":
                self.peek()
                key = self.take(r"[^\s,})]+")
                self.peek()
                self.take(",")
            while self.peek() != end:
                name = self.take(r"[\w:.-]+").lower()
                self.peek()
                self.take("=")
                fields[name] = self.value()
                if self.peek() != end:
                    self.take(",")
            self.pos += 1
            if kind == "string":
                self.macros.update(fields)
                continue
            if key in entries:
                raise ValueError(f"重复 BibTeX 键 {key}")
            names = "title author year doi eprint archiveprefix journal booktitle url note"
            e = {k: clean(fields.get(k, "")) for k in names.split()}
            e.update(key=key, entry_type=kind,
                     surnames=surnames(re.split(r"\s+and\s+", e["author"], flags=re.I)))
            e["is_preprint"] = bool(kind == "misc" or any(
                PREPRINT.search(e[k]) for k in ("archiveprefix", "journal", "booktitle", "url", "note"))
                or (e["eprint"] and not (e["journal"] or e["booktitle"])))
            entries[key] = e
        return entries


CITE = re.compile(r"\\(cite(?:p|t|alt|alp|author|year(?:par)?)?|(?:auto|text|paren|foot|full|no)cite)"
                  r"\*?\s*(?:\[[^\]]*\]\s*)*\{([^{}]*)\}", re.I)


def citations(root, entries, results):
    if not root.exists():
        raise FileNotFoundError(str(root))
    todo = list(root.rglob("*.tex")) if root.is_dir() else [root]
    seen, keys = set(), set()
    while todo:
        path = todo.pop().resolve()
        if path in seen:
            continue
        seen.add(path)
        text = re.sub(r"(?<!\\)((?:\\\\)*)%[^\n]*", r"\1", path.read_text(encoding="utf8"))
        for command, group in CITE.findall(text):
            for key in map(str.strip, group.split(",")):
                if command.lower() == "nocite" and key == "*":
                    keys.update(entries)
                elif key:
                    keys.add(key)
        if root.is_file():
            for name in re.findall(r"\\(?:include|input)\s*\{([^{}]+)\}", text):
                name = name.strip()
                child = next((base / filename for filename in (name, name + ".tex")
                              for base in (root.parent, path.parent) if (base / filename).is_file()), None)
                if child:
                    todo.append(child)
                else:
                    results.append(dict(key=name, code="INCLUDE_WARNING", severity="warning",
                                        message=f"{path} 引用的文件 {name} 未找到，已跳过"))
    return keys


def doi(value):
    return re.sub(r"^(?:https?://(?:dx\.)?doi.org/|doi:\s*)", "", (value or "").strip(), flags=re.I)


def row(source, title, names, year, venue, identifier, url, kind, retracted=False):
    identifier = doi(identifier)
    venue = venue or ""
    kind = (kind or "").lower()
    preprint = (PREPRINT.search(f"{venue} {kind} {url} {identifier}")
                or identifier.lower().startswith(("10.1101/", "10.2139/", "10.5281/"))
                or kind in ("posted-content", "repository"))
    formal = bool(venue and not preprint and kind not in
                  ("dataset", "dissertation", "thesis", "report", "book", "book-chapter"))
    return dict(source=source, title=html.unescape(re.sub("<[^>]+>", "", title or "")),
                surnames=surnames(names), year=str(year or ""), venue=venue,
                doi=identifier, url=url or (f"https://doi.org/{identifier}" if identifier else ""),
                formal=formal, retracted=retracted)


def crossref(work):
    year = ""
    for field in ("published", "published-print", "published-online", "issued"):
        parts = (work.get(field) or {}).get("date-parts")
        if parts and parts[0]:
            year = parts[0][0]
            break
    updates = (work.get("update-to") or []) + (work.get("updated-by") or [])
    retracted = any("retract" in str(u.get("type", "")).lower() for u in updates)
    for relation, links in (work.get("relation") or {}).items():
        if links and "retract" in relation.lower():
            retracted = True
    return row("CrossRef", (work.get("title") or [""])[0],
               [a.get("family") or a.get("name") or "" for a in work.get("author", [])],
               year, (work.get("container-title") or [""])[0], work.get("DOI"),
               work.get("URL"), work.get("type"), retracted)


def dblp(info):
    authors = (info.get("authors") or {}).get("author", [])
    if not isinstance(authors, list):
        authors = [authors]
    names = [a.get("text", "") if isinstance(a, dict) else a for a in authors]
    venue = info.get("venue")
    if isinstance(venue, list):
        venue = " / ".join(venue)
    return row("DBLP", info["title"], names, info.get("year"), venue,
               info.get("doi"), info.get("url") or info.get("ee"), info.get("type"))


def openalex(work):
    location = work.get("primary_location") or {}
    source = location.get("source") or {}
    names = [(a.get("author") or {}).get("display_name") or a.get("raw_author_name") or ""
             for a in work.get("authorships", [])]
    kind = "repository" if source.get("type") == "repository" else work.get("type")
    return row("OpenAlex", work.get("title") or work.get("display_name"), names,
               work.get("publication_year"), source.get("display_name"), work.get("doi"),
               location.get("landing_page_url") or work.get("id"), kind,
               work.get("is_retracted") is True)


def decode(source, data):
    if source == "CrossRef DOI":
        return [crossref(data["message"])]
    if source == "CrossRef":
        return [crossref(w) for w in data["message"]["items"]]
    if source == "OpenAlex":
        return [openalex(w) for w in data["results"]]
    hits = data["result"]["hits"]
    if str(hits.get("@total")) == "0":
        return []
    return [dblp(h["info"]) for h in hits["hit"]]


def queries(e):
    base = "https://api.crossref.org/works"
    if e["doi"]:
        yield "CrossRef DOI", base + "/" + urllib.parse.quote(doi(e["doi"])), {}
    title = e["title"]
    if normalize(title):
        yield "DBLP", "https://dblp.org/search/publ/api", dict(q=title, format="json", h=5)
        yield "CrossRef", base, {"query.title": title, "rows": 5}
        yield "OpenAlex", "https://api.openalex.org/works", {"search": title, "per-page": 5}


SOURCES = ("crossref", "openalex", "dblp")


def provider(source):
    return source.split()[0]


class NonJSONResponse(ValueError):
    pass


def is_html(response):
    headers = getattr(response, "headers", None) or {}
    return "text/html" in headers.get("Content-Type", "").lower()


class Client:
    def __init__(self, args):
        self.args = args
        self.cache = {}
        self.last = {}
        self.locks = {name: Lock() for name in args.sources}
        self.cache_lock = Lock()
        self.dirty = False
        if args.cache and args.cache.exists():
            self.cache = json.loads(args.cache.read_text(encoding="utf8"))
            if not isinstance(self.cache, dict):
                raise ValueError("缓存必须是 JSON 对象")

    def fetch(self, source, base, params):
        key = base + ("?" + urllib.parse.urlencode(params) if params else "")
        with self.cache_lock:
            if not self.args.refresh and key in self.cache:
                return decode(source, self.cache[key])
        agent = "PaperGuide/1.0"
        if self.args.mailto and source != "DBLP":
            params["mailto"] = self.args.mailto
            agent += f" (mailto:{self.args.mailto})"
        url = base + ("?" + urllib.parse.urlencode(params) if params else "")
        req = urllib.request.Request(url, headers={"User-Agent": agent, "Accept": "application/json"})
        name = provider(source).lower()
        for attempt in range(2):
            with self.locks[name]:
                if attempt:
                    time.sleep(max(1.5, self.args.delay * 4))
                elif name in self.last:
                    wait = self.args.delay - (time.monotonic() - self.last[name])
                    if wait > 0:
                        time.sleep(wait)
                self.last[name] = time.monotonic()
            try:
                response = urllib.request.urlopen(req, timeout=self.args.timeout)
                break
            except urllib.error.HTTPError as exc:
                exc.close()
                if exc.code == 429 and not attempt:
                    continue
                if (source == "CrossRef DOI" and exc.code == 404) or not is_html(exc):
                    raise
                raise NonJSONResponse(f"HTTP {exc.code}") from exc
        with response:
            if is_html(response):
                raise NonJSONResponse()
            try:
                data = json.load(response)
            except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                raise NonJSONResponse() from exc
        rows = decode(source, data)
        with self.cache_lock:
            self.cache[key] = data
            self.dirty = True
        return rows

    def save(self):
        path = self.args.cache
        with self.cache_lock:
            if not path or not self.dirty:
                return
            path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile("w", dir=path.parent, encoding="utf8", delete=False) as tmp:
                json.dump(self.cache, tmp, ensure_ascii=False)
            Path(tmp.name).replace(path)
            self.dirty = False


def check(entry, client):
    local = normalize(entry["title"])
    local_doi = doi(entry["doi"]).casefold()
    matches, issues, errors = [], [], []
    succeeded = False

    def report(code, message, **details):
        issues.append(dict(key=entry["key"], code=code, message=message,
                           severity="error" if code == "RETRACTED" else "warning", **details))

    if not local:
        report("METADATA_MISMATCH", "缺少可比较的标题，无法完成标题检索", incomplete=True)
    for source, base, params in queries(entry):
        if provider(source).lower() not in client.args.sources:
            continue
        try:
            candidates = client.fetch(source, base, params)
        except (OSError, http.client.HTTPException, ValueError, KeyError, IndexError,
                TypeError, AttributeError) as exc:
            if source == "CrossRef DOI" and isinstance(exc, urllib.error.HTTPError) and exc.code == 404:
                report("DOI_NOT_FOUND", "条目的 DOI 在 CrossRef 未找到，请核对是否拼写错误或无效")
                continue
            if isinstance(exc, NonJSONResponse):
                message = f"{source} 返回非 JSON 响应（可能受限流或人机验证拦截）"
                if str(exc):
                    message += f" {exc}"
            else:
                message = f"{source} {type(exc).__name__}: {exc}"
            errors.append(dict(source=provider(source), message=message))
            continue
        succeeded = True
        for candidate in candidates:
            title = normalize(candidate["title"])
            score = SequenceMatcher(None, local, title, autojunk=False).ratio()
            authors = candidate["surnames"]
            overlap = not (authors and entry["surnames"]) or set(authors).intersection(entry["surnames"])
            if not title or (local and score < 0.88) or not overlap:
                if source == "CrossRef DOI":
                    report("METADATA_MISMATCH", f"DOI 对应的标题或作者不符 {candidate['title']}",
                           match=candidate)
                continue
            same_doi = bool(local_doi and local_doi == candidate["doi"].casefold())
            matches.append((score, same_doi, candidate))

    if errors and not succeeded:
        report("LOOKUP_ERROR", "；".join(e["message"] for e in errors), errors=errors)
        return issues
    if not matches:
        if not issues:
            report("NOT_FOUND", "未在公开库命中，需人工复核")
        if errors:
            issues[0]["partial_errors"] = errors
        return issues
    for _, _, item in matches:
        if item["retracted"]:
            report("RETRACTED", f"{item['source']} 有撤稿标记 {item['doi'] or item['url']}", match=item)
            break

    def rank(match):
        score, same_doi, item = match
        return same_doi, score, bool(item["doi"]), bool(item["year"])

    formal = [m for m in matches if m[2]["formal"]]
    if local and entry["is_preprint"] and formal:
        published = max(formal, key=rank)[2]
        report("ARXIV_PUBLISHED", "建议核对正式版本 " + " ".join(
            published[k] for k in ("venue", "year", "doi", "url") if published[k]), match=published)
    preferred = matches if entry["is_preprint"] else formal or matches
    best = max(preferred, key=rank)[2]
    conflicts = []
    if (entry["year"].isdecimal() and best["year"].isdecimal()
            and abs(int(entry["year"]) - int(best["year"])) >= 2):
        conflicts.append(f"年份 {entry['year']} / {best['year']}")
    if (not entry["is_preprint"] and local_doi and best["doi"]
            and local_doi != best["doi"].casefold()):
        conflicts.append(f"DOI {local_doi} / {best['doi']}")
    if conflicts:
        report("METADATA_MISMATCH", "，".join(conflicts), match=best)
    if not issues:
        issues.append(dict(key=entry["key"], code="OK", severity="info",
                           message=f"{best['source']} 匹配 {best['title']}", match=best))
    if errors:
        issues[0]["partial_errors"] = errors
    return issues


def run(args):
    entries = BibParser(args.bib_path.read_text(encoding="utf-8-sig")).parse()
    selected = entries.keys()
    results = []
    if args.tex_root:
        cited = citations(args.tex_root, entries, results)
        for key in sorted(cited - entries.keys()):
            results.append(dict(key=key, code="UNDEFINED_CITE", severity="error", message="正文引用缺少文献条目"))
        for key in sorted(entries.keys() - cited):
            results.append(dict(key=key, code="UNCITED_BIB", severity="warning", message="正文未引用"))
        if args.only_cited:
            selected = [key for key in entries if key in cited]
    if not args.offline:
        client = Client(args)

        def check_one(key):
            findings = check(entries[key], client)
            client.save()
            return findings

        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            for findings in pool.map(check_one, selected):
                results.extend(findings)
    counts = Counter(r["code"] for r in results)
    incomplete = len({r["key"] for r in results if r["code"] == "LOOKUP_ERROR" or r.get("incomplete")})
    summary = dict(entries=len(entries), checked=0 if args.offline else len(selected),
                   offline=args.offline, incomplete=incomplete, counts=counts)
    failures = Counter()
    affected = set()
    partial = []
    for result in results:
        errors = result.get("errors") or result.get("partial_errors")
        if errors:
            failures.update(e["source"] for e in errors)
            affected.add(result["key"])
            if "partial_errors" in result:
                partial.append(result)
    summary.update(source_failures=failures, affected_entries=len(affected))
    if partial:
        summary["warning"] = "部分数据源查询失败，可重跑或用 --sources 指定可用源"

    try:
        output(args, entries, results, summary, partial)
        sys.stdout.flush()
    except BrokenPipeError:
        # Avoid another flush of the broken pipe at interpreter shutdown.
        if sys.stdout is sys.__stdout__:
            sys.stdout = None
        return 0
    return int(args.strict and any(r["severity"] != "info" for r in results))


def output(args, entries, results, summary, partial):
    if args.json:
        print(json.dumps(dict(summary=summary, results=results, entries=list(entries.values())),
                         ensure_ascii=False, indent=2))
    else:
        for r in results:
            if args.verbose or r["code"] not in ("OK", "LOOKUP_ERROR"):
                print(f"{r['code']} [{r['key']}] {r['message']}")
        mode = ("离线，跳过联网核查" if args.offline else
                f"核查 {summary['checked']} 条，未完成联网核查 {summary['incomplete']} 条")
        print(f"共 {len(entries)} 条，{mode}。", " ".join(f"{k}={v}" for k, v in summary["counts"].items()))
        if args.verbose:
            for result in partial:
                for error in result["partial_errors"]:
                    print(f"[{result['key']}] {error['message']}")
            if summary["source_failures"]:
                print(f"数据源查询失败，影响 {summary['affected_entries']} 条。",
                      " ".join(f"{k}={v}" for k, v in summary["source_failures"].items()))
        elif summary["source_failures"]:
            reasons = {}
            for result in results:
                for error in result.get("errors") or result.get("partial_errors", []):
                    source = error["source"]
                    reason = error["message"].removeprefix(source + " ")
                    reason = re.sub(r"^HTTPError: HTTP Error (\d+).*", r"HTTP \1", reason)
                    reasons.setdefault(source, Counter())[reason] += 1
            groups = []
            for source, counts in reasons.items():
                detail = "、".join(reason for reason, _ in counts.most_common(2))
                if len(counts) > 2:
                    detail += "等"
                groups.append(f"{source} {sum(counts.values())} 条（{detail}）")
            print("数据源查询失败：" + "；".join(groups) + "。可用 --sources 指定可用源，或加 --verbose 查看逐条明细。")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bib_path", type=Path)
    parser.add_argument("--tex-root", type=Path)
    parser.add_argument("--cache", type=Path)
    parser.add_argument("--timeout", type=float, default=10)
    parser.add_argument("--delay", type=float, default=0.3)
    parser.add_argument("--mailto")
    parser.add_argument("--sources", default=",".join(SOURCES))
    parser.add_argument("--workers", type=int, default=4)
    for flag in ("offline", "only-cited", "json", "strict", "verbose", "refresh"):
        parser.add_argument("--" + flag, action="store_true")
    args = parser.parse_args(argv)
    if args.only_cited and not args.tex_root:
        parser.error("--only-cited 需要同时指定 --tex-root")
    args.sources = {name.strip().lower() for name in args.sources.split(",")}
    if not args.sources.issubset(SOURCES):
        parser.error("--sources 必须从 crossref,openalex,dblp 中选择")
    if args.workers < 1:
        parser.error("--workers 必须为正整数")
    if not math.isfinite(args.timeout) or args.timeout <= 0:
        parser.error("--timeout 必须为有限正数")
    if not math.isfinite(args.delay) or args.delay < 0:
        parser.error("--delay 必须为有限非负数")
    try:
        return run(args)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    raise SystemExit(main())
