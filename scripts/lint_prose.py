"""Read-only English prose checks and manuscript data comparisons."""
import argparse
from bisect import bisect_right
from collections import defaultdict
import difflib
from itertools import zip_longest
import json
import os
from pathlib import Path
import re
import subprocess
import sys


def finding(code, location, snippet, message, severity="warning"):
    file, line = location
    return dict(code=code, severity=severity, file=str(file), line=line,
                snippet=" ".join(snippet.split())[:180], message=message)


def blank(match):
    return " " * len(match[0])


# Keep substitutions width-preserving so every match maps to its source.
COMMENT = re.compile(r"(?<!\\)((?:\\\\)*)%[^\n]*")
CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f]")
INPUT = re.compile(r"\\(?:input|include)\s*\{([^{}]+)\}")
BLOCK = re.compile(
    r"\\begin\s*\{((?:equation|align|algorithm|tikzpicture|lstlisting|verbatim|thebibliography)\*?)\}"
    r".*?\\end\s*\{\1\}|\\\[.*?\\\]|\$\$.*?\$\$", re.S)
TABULAR = re.compile(r"\\begin\s*\{((?:tabular|tblr|talltblr)\*?)\}.*?\\end\s*\{\1\}", re.S)
FLOAT = re.compile(r"\\begin\s*\{((?:table|figure)\*?)\}.*?\\end\s*\{\1\}", re.S)
METADATA = re.compile(r"\\begin\s*\{(IEEEkeywords|keywords|abstract)\}.*?\\end\s*\{\1\}", re.S)
INLINE = re.compile(r"(?<!\\)\$(?:\\.|[^$\\])*\$")
BEGIN = re.compile(r"\\begin\s*\{document\}")
RESET = re.compile(r"\\glsresetall\b")
EXPANSION = r"\\(?:[gG]ls(?:pl)?|acrfull|acrlong|glsxtrfull)\b"


class Source:
    def __init__(self):
        self.parts = []
        self.offsets = []
        self.locations = []
        self.size = 0
        self.issues = []

    def add(self, text, file, line):
        for chunk in text.splitlines(keepends=True):
            self.offsets.append(self.size)
            self.locations.append((file, line))
            self.size += len(chunk)
            self.parts.append(chunk)
            line += chunk.count("\n")

    def locate(self, pos):
        return self.locations[bisect_right(self.offsets, pos) - 1]

    def read(self, file, root, stack, tex):
        text = file.read_bytes().decode("utf-8").replace("\r\n", "\n")
        if tex:
            text = COMMENT.sub(r"\1", text)
        for m in CONTROL.finditer(text):
            self.issues.append(finding("CONTROL_BYTE", (file, text.count("\n", 0, m.start()) + 1),
                                       repr(m[0]), "Remove control character.", "error"))
        text = CONTROL.sub(" ", text)
        if not tex:
            self.add(text, file, 1)
            return
        text = BLOCK.sub(lambda m: re.sub(r"[^\n]", " ", m[0]), text)
        text = INLINE.sub(lambda m: "M" + re.sub(r"[^\n]", " ", m[0][1:]), text)
        if root is None:
            self.add(INPUT.sub(lambda m: re.sub(r"[^\n]", " ", m[0]), text), file, 1)
            return
        start, line = 0, 1
        for m in INPUT.finditer(text):
            before = text[start:m.start()]
            self.add(before, file, line)
            line += before.count("\n")
            name = m[1].strip()
            if not name.endswith(".tex"):
                name += ".tex"
            child = root / name
            if not child.is_file():
                child = file.parent / name
            if child.resolve() in stack or not child.is_file():
                reason = "Recursive" if child.is_file() else "Missing"
                self.issues.append(finding("INCLUDE_WARNING", (file, line), m[0],
                                           f"{reason} include skipped: {child}"))
            else:
                self.read(child, root, stack | {child.resolve()}, True)
            line += m[0].count("\n")
            start = m.end()
        self.add(text[start:], file, line)


def group(text, pos, opening):
    """Read one balanced command argument, including nested formatting."""
    while pos < len(text) and text[pos].isspace():
        pos += 1
    if not text.startswith(opening, pos):
        return None
    stack = []
    i = pos
    while i < len(text):
        c = text[i]
        if c == "\\":
            i += 2
            continue
        if c == "{":
            stack.append("}")
        elif c == "[" and (not stack or stack[-1] == "]"):
            stack.append("]")
        elif stack and c == stack[-1]:
            stack.pop()
            if not stack:
                return text[pos+1:i].strip(), i + 1
        i += 1
    return None


def commands(text, pattern, count=1):
    for m in re.finditer(pattern, text):
        option = group(text, m.end(), "[")
        end = option[1] if option else m.end()
        args = []
        for _ in range(count):
            arg = group(text, end, "{")
            if not arg:
                break
            value, end = arg
            args.append(value)
        else:
            yield m.start(), end, args


def mask(text, spans):
    chars = list(text)
    for a, b in spans:
        chars[a:b] = " " * (b - a)
    return "".join(chars)


def acronyms(text, src, documents, check_order):
    definitions = list(commands(text, r"\\newacronym\b", 3))
    shorts = {key: short for _, _, (key, short, _) in definitions}
    text = mask(text, [(a, b) for a, b, _ in definitions])
    hidden = []
    metadata = []
    abstracts = []
    for m in METADATA.finditer(text):
        metadata.append(m.span())
        if check_order and m[1] == "abstract":
            abstracts.append(m)
    metadata.extend((a, b) for a, b, _ in commands(text, r"\\(?:title|author|hypersetup)\b"))
    metadata.extend((a, b) for a, b, _ in commands(text, r"\\markboth\b", 2))
    prose = text
    text = mask(text, metadata)
    resets = []
    abstract_uses = []
    for start, stop in documents:
        begin = BEGIN.search(text, start, stop)
        if begin:
            hidden.append((start, begin.end()))
            start = begin.end()
        end = re.compile(r"\\end\s*\{document\}").search(text, start, stop)
        if end:
            hidden.append((end.start(), stop))
            stop = end.start()
        if check_order:
            resets.extend(m.end() for m in RESET.finditer(prose, start, stop))
            for m in abstracts:
                if start <= m.start() < stop:
                    abstract_uses.extend((m.start() + a, "", args[0])
                                         for a, _, args in commands(m[0], EXPANSION))
    text = mask(text, hidden)
    # Tables are excluded from prose, but retain short forms for the first-use check.
    tables = [m.span() for m in TABULAR.finditer(text)]
    if not check_order:
        return mask(prose, hidden + tables)
    floats = sorted(tables + [m.span() for m in FLOAT.finditer(text)])
    uses = list(commands(text, r"\\acrshort\b"))
    text = mask(text, tables)
    captions = [(a, b) for a, b, _ in commands(text, r"\\caption\b")]
    uses.extend(commands(text, EXPANSION))
    # Bare abbreviations inside any command argument are not prose first uses.
    arguments = []
    for m in re.finditer(r"\\[a-zA-Z]+\*?", text):
        pos = m.end()
        while True:
            arg = group(text, pos, "[") or group(text, pos, "{")
            if not arg:
                break
            pos = arg[1]
        arguments.append((m.start(), pos))
    bare = mask(text, arguments)
    keys = {v: k for k, v in shorts.items() if v.isupper()}
    events = [(a, prose[a:b], args[0]) for a, b, args in uses]
    events.extend(abstract_uses)
    if keys:
        for m in re.finditer(r"(?<!\w)(?:" + "|".join(map(re.escape, keys)) + r")(?!\w)", bare):
            events.append((m.start(), m[0], keys[m[0]]))
    seen = set()
    abstract_seen = set()
    reset_index = caption_index = float_index = 0
    for pos, token, key in sorted(events):
        while reset_index < len(resets) and pos >= resets[reset_index]:
            seen.clear()
            abstract_seen.clear()
            reset_index += 1
        if not token:
            abstract_seen.add(key)
            continue
        while caption_index < len(captions) and captions[caption_index][1] <= pos:
            caption_index += 1
        auto = re.match(r"\\[gG]ls(?:pl)?\b", token)
        while float_index < len(floats) and floats[float_index][1] <= pos:
            float_index += 1
        in_caption = caption_index < len(captions) and captions[caption_index][0] <= pos
        in_float = float_index < len(floats) and floats[float_index][0] <= pos
        if auto and not (in_caption or in_float) and key in abstract_seen:
            src.issues.append(finding("ACRONYM_MISSING_RESET", src.locate(pos), token,
                                      r"摘要已消耗首次展开，正文前缺少 \glsresetall"))
            abstract_seen.remove(key)
        if resets and pos < resets[0]:
            continue
        if in_caption or in_float:
            if key in shorts and key not in seen and token.startswith(r"\acrshort"):
                src.issues.append(finding("ACRONYM_FIRST_USE", src.locate(pos), token,
                                          f"浮动体/表格早于正文使用 \\acrshort{{{key}}}，"
                                          f"请确认正文是否已用 \\gls{{{key}}} 首次展开", "info"))
            elif in_caption and auto:
                src.issues.append(finding("ACRONYM_CAPTION_GLS", src.locate(pos), token,
                                          f"Use \\acrshort{{{key}}} in captions to preserve first expansion."))
        elif key in shorts and key not in seen:
            if not re.match(EXPANSION, token):
                src.issues.append(finding("ACRONYM_FIRST_USE", src.locate(pos), token,
                                          f"Expand with \\gls{{{key}}} first."))
            seen.add(key)
    return mask(prose, hidden + tables)


def split_lists(text):
    depth = 0
    chars = list(text)
    for m in re.finditer(r"\\(begin|end)\s*\{(?:itemize|enumerate|description)\}|\\item\b", text):
        if m[1]:
            depth = max(0, depth + (1 if m[1] == "begin" else -1))
        elif not depth:
            continue
        chars[m.start():m.end()] = "\n\n".ljust(len(m[0]))
    return "".join(chars)


ABBR = re.compile(r"\b(?:Fig|Tab|Sec|Eq|Ref|e\.g|i\.e|et\s+al|vs|No|Prof|Dr|Vol|pp|cf)\.", re.I)
WORD = re.compile(r"\\[A-Za-z][A-Za-z0-9]*|\d+(?:\.\d+)?|[A-Za-z]+(?:[-'][A-Za-z]+)*")
TAIL = re.compile(r",\s*(?:making|enabling|highlighting|demonstrating|resulting\s+in|leading\s+to|"
                  r"ensuring|allowing|showing|indicating|reflecting|suggesting|providing|yielding|achieving)\b", re.I)
HARD = re.compile(r"\b(?:harness|orchestration|orchestrate|end-to-end\s+workflow|"
                  r"plug-and-play|one-way\s+read-only|zero-drift|quality\s+gate|CI\s+pipeline|"
                  r"Steelman|three-arm|four-arm|delve|tapestry|pivotal|multifaceted|game-changer|"
                  r"unprecedented|under\s+the\s+hood|move\s+the\s+needle|leverag(?:e[sd]?|ing)|Crucially)\b", re.I)
CONTEXT = re.compile(r"\b(?:pipeline|gate|hook|audit|workflow|modular\s+integration|"
                     r"rollback|closed-loop|fallback|wrapper)\b", re.I)
EM_DASH = re.compile(r"(?<!-)---(?!-)")
HARDWARE = re.compile(r"\b(?:stages?|stall\w*|fetch\w*|decod\w*|issu\w*|execut\w*|front-end|back-end|"
                      r"warps?|SMs?|instructions?|microarchitect\w*|processors?|hardware)\b", re.I)
LOGIC = re.compile(r"\b(?:(?i:logic|clock|power|NAND|NOR|XOR|transistors?|SRAM|DRAM|circuits?|threshold|delay)|AND|OR)\b")


def sentences(text):
    protected = ABBR.sub(lambda m: m[0].replace(".", "_"), text)
    for m in re.finditer(r'''\S.*?(?:[.!?]+["')\]}]*(?=\s|$)|\Z)''', protected, re.S):
        yield m.start(), text[m.start():m.end()].rstrip()


def jargon(sentence, offset, src):
    hard = list(HARD.finditer(sentence))
    for m in hard:
        if m[0].lower() == "leverage" and re.search(
                r"\b(?:mechanical|physical|lever|fulcrum|torque)\b", sentence, re.I):
            continue
        src.issues.append(finding("JARGON_HARD", src.locate(offset + m.start()), sentence,
                                  f"Replace '{m[0]}' with a concrete description."))
    for m in CONTEXT.finditer(sentence):
        if any(h.start() <= m.start() < h.end() for h in hard):
            continue
        word = m[0].lower()
        if word == "pipeline" and HARDWARE.search(sentence):
            continue
        if word == "gate" and LOGIC.search(sentence):
            continue
        src.issues.append(finding("JARGON_CONTEXT", src.locate(offset + m.start()), sentence,
                                  f"Check technical context for '{m[0]}'.", "info"))


LENGTH = re.compile(r"([+-]?(?:\d+(?:\.\d*)?|\.\d+))\s*(pt|mm|cm|in)\b")
POINTS = {"pt": 1., "mm": 72.27/25.4, "cm": 72.27/2.54, "in": 72.27}


def points(raw):
    if raw.strip() == "0":
        return 0.
    match = LENGTH.fullmatch(raw.strip())
    if match:
        return float(match[1]) * POINTS[match[2]]


def glue_points(length):
    return points(re.split(r"\s*(?:plus|minus)\b", length, maxsplit=1)[0])


def fixed_table_width(options):
    """Estimate only complete fixed Q column sets. Unknown columns invalidate the sum."""
    if re.search(r"\bwidth\s*=", options):
        return None
    key = re.search(r"\bcolspec\s*=", options)
    spec = group(options, key.end(), "{") if key else None
    if not spec:
        return None
    outside = options[:key.start()] + options[spec[1]:]
    sep = re.search(r"\bcolsep\s*=\s*\{?\s*([^,}\]]+)", outside)
    padding = points(sep[1]) if sep else 6.
    if padding is None:
        return None
    columns = re.sub(r"[\s|]+", "", spec[0])
    total = 0.
    pos = 0
    while pos < len(columns):
        arg = group(columns, pos+1, "[") if columns[pos] == "Q" else None
        if not arg:
            return None
        fields, pos = arg
        lengths = (points(re.sub(r"^wd=", "", field)) for field in fields.split(","))
        widths = [length for length in lengths if length is not None]
        if len(widths) != 1:
            return None
        total += widths[0] + 2*padding
    return total or None


def check_layout(text, src, start, stop):
    def warn(code, pos, snippet, message):
        src.issues.append(finding(code, src.locate(start + pos), snippet, message))

    body = re.split(r"\\end\s*\{document\}", text[start:stop], maxsplit=1)[0]
    for m in re.finditer(r"\\setlength\b\s*(?:\{\s*(\\[a-zA-Z]+)\s*\}|(\\[a-zA-Z]+))", body):
        key = m[1] or m[2]
        arg = group(body, m.end(), "{")
        if arg and key in (r"\dbltextfloatsep", r"\textfloatsep", r"\dblfloatsep"):
            value = glue_points(arg[0])
            if value is not None and value < 5:
                warn("LAYOUT_SQUEEZE", m.start(), body[m.start():arg[1]], f"{key} is {value:g}pt (<5pt).")

    floats = list(FLOAT.finditer(body))
    nearby = [m.span() for m in floats]
    nearby.extend((a, b) for a, b, _ in commands(body, r"\\caption\b\*?"))
    for a, b, (length,) in commands(body, r"\\vspace\b\*?"):
        value = glue_points(length)
        if value is not None and value <= -6 and any(
                left <= a < right or (right <= a and not body[right:a].strip())
                or (b <= left and not body[b:left].strip()) for left, right in nearby):
            warn("LAYOUT_SQUEEZE", a, body[a:b], f"Float spacing reduced by {-value:g}pt.")

    tables = [m for m in floats if m[1].startswith("table")]
    for table in tables:
        for m in re.finditer(r"\\(?:resizebox|scalebox)\b\*?", table[0]):
            warn("RESIZEBOX_USED", table.start()+m.start(), m[0],
                 "Scaling a table also scales its text.")
    for a, b, (options,) in commands(body, r"\\begin\s*\{(?:tall)?tblr\}"):
        for row in re.finditer(r"\browsep\s*=\s*\{?\s*([^,}\]]+)", options):
            value = points(row[1])
            if value is not None and value < .5:
                warn("LAYOUT_SQUEEZE", body.index(options, a, b) + row.start(),
                     row[0], f"Table rowsep is {value:g}pt (<0.5pt).")
        table = next((m for m in tables if m.start() <= a < m.end()), None)
        if table:
            target = 516 if table[1] == "table*" else 252
            width = fixed_table_width(options)
            if width is not None and width < .92 * target:
                warn("TABLE_FIXED_NARROW", a, body[a:b],
                     f"Estimated fixed width {width:.1f}/{target}pt ({width/target:.1%}).")


def lint(args, files):
    src = Source()
    tex = args.mode == "tex"
    single = (tex and len(args.paths) == 1 and Path(args.paths[0]).is_file()
              and Path(args.paths[0]).suffix.lower() == ".tex")
    if tex and (len(args.paths) > 1 or Path(args.paths[0]).is_dir()):
        src.issues.append(finding("MULTI_FILE_MODE", (args.paths[0], 1), " ".join(args.paths),
                                  r"多文件/目录模式未跟踪 \input 且已跳过缩写首现顺序检查；完整顺序检查请传入单个主 .tex", "info"))
    documents = []
    for file in files:
        start = src.size
        src.read(file, file.parent if single else None, {file.resolve()}, tex)
        documents.append((start, src.size))
        src.add("\n\n", file, 1)
    text = "".join(src.parts)
    if tex:
        for start, stop in documents:
            check_layout(text, src, start, stop)
        text = split_lists(acronyms(text, src, documents, single))
        text = re.sub(r"\\(?:begin|end|label)\s*\{[^{}]*\}|\\glsresetall\b", blank, text)
        text = re.sub(r"\\(?:sub)*section\*?\{[^{}]*\}|\\par\b", lambda m: "\n\n".ljust(len(m[0])), text)
        text = re.sub(r"(?:" + EXPANSION + r"|\\(?:acrshort|cite|ref))\{[^{}]*\}", lambda m: "X".ljust(len(m[0])), text)
        text = re.sub(r"\\(?:caption|textbf|emph|textit)\b", blank, text).replace("~", " ")
    for m in re.finditer(r"\b(?:TODO|TBD|FIXME|XXXX)\b", text):
        src.issues.append(finding("PLACEHOLDER", src.locate(m.start()), m[0], "Resolve manuscript placeholder."))
    total = 0
    tails = []
    for para in re.finditer(r"\S.*?(?=\n[ \t]*\n|\Z)", text, re.S):
        count = len(WORD.findall(para[0]))
        if len(EM_DASH.findall(para[0])) >= 3:
            src.issues.append(finding("EM_DASH_DENSE", src.locate(para.start()), para[0],
                                      "段内长破折号插话偏密集，建议精简", "info"))
        if count > args.max_para_words:
            src.issues.append(finding("LONG_PARAGRAPH", src.locate(para.start()), para[0],
                                      f"Split paragraph ({count} words)."))
        run = []
        hits = []
        for start, sentence in sentences(para[0]):
            offset = para.start() + start
            jargon(sentence, offset, src)
            words = len(WORD.findall(sentence))
            if not words:
                continue
            total += 1
            if words < args.short_words:
                run.append((offset, sentence))
                if len(run) == args.short_run:
                    src.issues.append(finding("SHORT_RUN", src.locate(run[0][0]),
                                              " ".join(s for _, s in run),
                                              f"At least {args.short_run} consecutive short sentences."))
            else:
                run.clear()
            tail = TAIL.search(sentence)
            if tail:
                hits.append((src.locate(offset + tail.start()), sentence))
        tails.extend((loc, s, len(hits)) for loc, s in hits)
    ratio = len(tails) / total if total else 0
    for loc, sentence, local in tails:
        if ratio >= .15 or local >= 2:
            src.issues.append(finding("PARTICIPLE_TAIL", loc, sentence,
                                      f"Check participle tail ({ratio:.1%} overall, {local} in paragraph)."))
    return src.issues, dict(sentences=total, participle_tails=len(tails), participle_ratio=ratio)


NUMBER = re.compile(r"(?<![\w.])[+-]?(?:\d+(?:\.\d+)?|\.\d+)(?:\\?%|[xX×])?")
DOWN = re.compile(r"\b(?:decreas\w*|reduc\w*|lower\w*|drop\w*|declin\w*|fall\w*|fell|down|"
                  r"improv\w*|better|cut\w*|shrink\w*|save\w*|outperform\w*|faster|less|fewer)\b", re.I)
UP = re.compile(r"\b(?:increas\w*|rais\w*|higher|ris\w*|rose|up|grow\w*|grew|wors\w*|"
                r"degrad\w*|deteriorat\w*|slower|more|underperform\w*)\b", re.I)
NEG = re.compile(r"\b(?:not|no|never|without|cannot|fail(?:s|ed|ing)?|neither|nor)\b", re.I)


def units(raw):
    # Preserve literal percentages even when the manuscript is plain text.
    raw = re.sub(r"(?<![\\\d])%[^\n]*", "", raw)
    rows = []
    line = 1
    last = 0
    for para in re.finditer(r"\S.*?(?=\n[ \t]*\n|\Z)", raw, re.S):
        for offset, sentence in sentences(para[0]):
            pos = para.start() + offset
            line += raw.count("\n", last, pos)
            last = pos
            rows.append((" ".join(sentence.split()), line))
    return rows


def changed_pairs(left, right, macro):
    """Anchor unchanged sentences, then align edited data sentences around insertions."""
    def shape(row):
        s = NUMBER.sub("#", macro.sub("#", row[0]))
        return " ".join(NEG.sub("", DOWN.sub("@", UP.sub("@", s))).split())

    matcher = difflib.SequenceMatcher(None, [s for s, _ in left], [s for s, _ in right], autojunk=False)
    for tag, a, b, c, d in matcher.get_opcodes():
        if tag == "equal":
            continue
        old, new = left[a:b], right[c:d]
        if tag == "replace" and len(old) != len(new):
            aligned = difflib.SequenceMatcher(None, list(map(shape, old)), list(map(shape, new)), autojunk=False)
            for _, p, q, r, s in aligned.get_opcodes():
                yield from zip_longest(old[p:q], new[r:s], fillvalue=("", 0))
        else:
            yield from zip_longest(old, new, fillvalue=("", 0))


def without_dimensions(text):
    spans = []
    for pattern, count in (
        (r"\\(?:includegraphics|vspace|hspace)\b\*?", 1),
        (r"\\(?:setlength|resizebox)\b\*?", 2),
        (r"\\begin\s*\{minipage\}", 1),
    ):
        spans.extend((a, b) for a, b, _ in commands(text, pattern, count))
    return mask(text, spans)


DATA_MACRO = re.compile(r"\\([A-Z][A-Za-z0-9]{4,})\b(?!\s*(?:\[|\{(?!\})))")
COMMON_COMMANDS = set("Cref SI SIrange Metric SysName PowerName Gls Glspl Begin End Section Table Figure "
                      "CrefRange Crefrange Crefname Crefalias Glssymbol Glsentryshort Glsentrylong "
                      "Chapter Subsection Appendix Algorithm Require Ensure State Return While EndWhile EndFor EndIf".split())


def compare(pairs, prefix):
    macro = re.compile(r"\\" + re.escape(prefix) + r"[A-Za-z0-9]+")
    issues = []
    changes = defaultdict(lambda: [[], []])
    prefix_found = False
    hint = None
    for old_file, old, new_file, new in pairs:
        left, right = units(old), units(new)
        prefix_found = prefix_found or any(macro.search(t) for rows in (left, right) for t, _ in rows)
        for (x, i), (y, j) in changed_pairs(left, right, macro):
            loc = (new_file, j) if j else (old_file, i)
            snippet = f"{x} -> {y}"
            if not prefix_found and hint is None:
                for file, line, sentence in ((new_file, j, y), (old_file, i, x)):
                    if any(m[1] not in COMMON_COMMANDS for m in DATA_MACRO.finditer(sentence)):
                        hint = finding("MACRO_PREFIX_HINT", (file, line), snippet,
                                       "变更区未检出指定前缀宏，如项目使用其他数据宏前缀请传 --macro-prefix", "info")
                        break
            mx, my = macro.findall(x), macro.findall(y)
            for op, p, q, r, s in difflib.SequenceMatcher(None, mx, my, autojunk=False).get_opcodes():
                if op != "equal":
                    for name in mx[p:q]:
                        changes[name][0].append(((old_file, i), x))
                    for name in my[r:s]:
                        changes[name][1].append(((new_file, j), y))
            nx, ny = (NUMBER.findall(macro.sub(" ", without_dimensions(t))) for t in (x, y))
            if nx != ny:
                issues.append(finding("LITERAL_NUMBER_DIFF", loc, snippet, f"Numbers: {nx} -> {ny}"))
            if not (x and y and (mx or my or nx or ny)):
                continue
            directions = [tuple(bool(rx.search(t)) for rx in (DOWN, UP)) for t in (x, y)]
            reasons = []
            if all(map(any, directions)) and directions[0] != directions[1]:
                reasons.append("direction changed")
            if (len(NEG.findall(x)) + len(NEG.findall(y))) % 2:
                reasons.append("negation parity changed")
            if reasons:
                issues.append(finding("POLARITY_FLIP", loc, snippet, ", ".join(reasons)))
    if hint and not prefix_found:
        issues.append(hint)
    for name, (removed, added) in changes.items():
        for before, after in zip_longest(removed, added):
            loc, snippet = after or before
            if before and after:
                origin, original = before
                message = f"{name} moved from {origin[0]}:{origin[1]} to {loc[0]}:{loc[1]}"
                snippet = f"{original} -> {snippet}"
            else:
                message = f"{name} " + ("added" if after else "removed")
            issues.append(finding("MACRO_DIFF", loc, snippet, message))
    return issues, {}


def git_pairs(args):
    def git(*params):
        result = subprocess.run(["git", "-C", args.repo, *params], capture_output=True)
        if result.returncode:
            raise ValueError(result.stderr.decode(errors="replace").strip() or "git failed")
        return result.stdout.decode()

    a, b = [git("rev-parse", "--verify", "--end-of-options", rev + "^{commit}").strip()
            for rev in args.git_diff]
    for path in args.paths:
        if not any(git("ls-tree", "-r", "-z", rev, "--", path) for rev in (a, b)):
            raise ValueError(f"missing path in both revisions: {path}")
    records = git("diff", "--name-status", "-z", "--no-renames", a, b, "--", *args.paths).split("\0")
    for status, name in zip(records[::2], records[1::2]):
        if not name.endswith((".tex", ".txt", ".md", ".ltx")):
            continue
        old = "" if status == "A" else git("show", f"{a}:{name}")
        new = "" if status == "D" else git("show", f"{b}:{name}")
        yield name, old, name, new


def positive(raw):
    value = int(raw)
    if value <= 0:
        raise argparse.ArgumentTypeError("expected a positive integer")
    return value


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("paths", nargs="*")
    parser.add_argument("--mode", choices=("tex", "plain"), default="tex")
    parser.add_argument("--max-para-words", type=positive, default=200)
    parser.add_argument("--short-run", type=positive, default=3)
    parser.add_argument("--short-words", type=positive, default=15)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--strict", action="store_true")
    diff = parser.add_mutually_exclusive_group()
    diff.add_argument("--diff-macros", nargs=2, metavar=("OLD", "NEW"))
    diff.add_argument("--git-diff", nargs=2, metavar=("REV_A", "REV_B"))
    parser.add_argument("--repo", default=".")
    parser.add_argument("--macro-prefix", default="Metric")
    args = parser.parse_intermixed_args(argv)
    if not args.macro_prefix:
        parser.error("empty macro prefix")
    try:
        if args.git_diff:
            issues, stats = compare(git_pairs(args), args.macro_prefix)
        elif args.diff_macros:
            if args.paths:
                parser.error("unexpected paths with --diff-macros")
            a, b = map(Path, args.diff_macros)
            issues, stats = compare([(a, a.read_text(encoding="utf-8"), b, b.read_text(encoding="utf-8"))],
                                    args.macro_prefix)
        else:
            if not args.paths:
                parser.error("supply at least one input path")
            files = []
            for path in map(Path, args.paths):
                if path.is_dir():
                    files.extend(sorted(path.rglob("*.tex" if args.mode == "tex" else "*.txt")))
                elif path.is_file():
                    files.append(path)
                else:
                    parser.error(f"missing input: {path}")
            issues, stats = lint(args, files)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    try:
        if args.json:
            print(json.dumps(dict(findings=issues, summary=stats), ensure_ascii=False))
        else:
            for item in issues:
                print("{file}:{line}: {severity} {code}: {message} | {snippet}".format(
                    **dict(item, severity=item["severity"].upper())))
            if stats:
                print("Participle tails: {participle_tails}/{sentences} ({participle_ratio:.1%})".format(**stats))
        sys.stdout.flush()
    except BrokenPipeError:
        # Prevent another flush to the closed pipe during interpreter shutdown.
        with open(os.devnull, "w") as sink:
            os.dup2(sink.fileno(), sys.stdout.fileno())
        return 0
    return int(args.strict and any(f["severity"] != "info" for f in issues))


if __name__ == "__main__":
    sys.exit(main())
