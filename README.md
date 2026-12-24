# PaperGuide

通用的学术论文写作、审校与图表规范指南及零依赖校验脚本集。以读者能否抓住研究问题、方法和贡献为中心，优先处理写作重心、段落组织、自然英文与图表可读性，再检查术语、LaTeX 和投稿规范；输出可实施的修改建议，确认后再改稿。

## 结构

- `SKILL.md`：基本原则、整篇阅读方法、阶段路由与合并报告要求。
- `skills/`：主线、章节段落、语言、图表公式、术语数据、投稿、修复复查及对照示例；支持只调用一个阶段。
- `.agents/agents/`：通用的论文编辑、写作复核、含义保持三个只读角色定义，可按需接入支持自定义 Agent 的工具。
- `assets/`：推荐配色色卡（`palette_gallery.png` 与 `sci_palette_candidates.png`）。
- `scripts/lint_prose.py`：零依赖扫描 `.tex` 碎短句、分词拖尾、双栏超长段、双层工程黑词、`\glsresetall` 缩写顺序、固定窄表／`\resizebox`／极端压间距与改前后宏 diff。
- `scripts/check_figures_pdf.py`：零依赖扫描原图或整篇 PDF 的按页过小字号、文字重叠／出界、线条穿字、字体嵌入／Type 3、跨图字体族一致、白边与嵌入光栅 DPI；支持 `--tex-root main.tex` 自动读取 `.tex` 实际图宽并检查偏窄／不统一。
- `scripts/check_bib.py`：联网核查 `.bib` 条目真伪、撤稿标记以及 arXiv 预印本是否已有正式会议／期刊发表版本。
- `scripts/render_palette_gallery.py`：生成 `assets/palette_gallery.png` 配色总览图（需 `matplotlib` 与 `numpy`）。
- `references/`（本地可选，已加入 `.gitignore`）：使用者本地资料与草稿，不进入公开仓库，运行不依赖这些私有文件。

## 使用 Skill

让支持本地 Skill 的 Agent 加载 `SKILL.md`，提供论文、当前目标及允许修改的范围。例如：

> 按这个 Skill 检查论文全文。先判断读者最容易记住的内容，再逐段检查英文；结构成立不代表语言已经自然。重点说明最值得调整的地方和对症改法，明确保留已经讲清楚的内容。现在只给建议，不修改原稿。

全文检查还需提供可阅读的排版页面和 LaTeX 源码；纯文字审读不能替代实际看图、编译和官方投稿规则核验。

图表检查应使用具备实际读图能力的 Agent，提供原始图文件、最终页面、相关正文和 caption，读取 `skills/figures-tables-equations.md`。先比较正常页宽下的字号、主次和整体协调，再看局部；不要只交给纯文本模型判断，也不要从渲染截图的像素推算素材的印刷分辨率。

## 核心零依赖检查脚本

以下三个脚本均仅依赖 Python 3 标准库（`check_figures_pdf.py` 另需本机 `mutool`、`pdffonts` 与 `pdfinfo`，本机有 `pdfimages` 时自动开启嵌入光栅 DPI 检查；`--tex-root` 复用同目录 `lint_prose.py` 的 `.tex` 展开逻辑），可按需单独运行：

```bash
# 1. 正文节奏、双层工程黑词、\glsresetall 缩写首现检查（完整顺序检查请传单个主 .tex）
python3 scripts/lint_prose.py /path/to/paper/main.tex

#    改稿前后数据宏与非宏数字比对（默认前缀 Metric，其他前缀用 --macro-prefix 指定）
python3 scripts/lint_prose.py --diff-macros old.tex new.tex --macro-prefix Metric
#    或直接对比 git 版本：
python3 scripts/lint_prose.py --git-diff HEAD~1 HEAD --repo /path/to/repo --macro-prefix Metric papers/foo/sections/

# 2. 按 .tex 实际图宽体检全部引用图件（含窄图、宽窄不统一、真实缩放字号、字体族、白边与光栅 DPI）
python3 scripts/check_figures_pdf.py --tex-root /path/to/paper/main.tex
#    单图或整篇 PDF 体检（document 模式按页汇总过小字号，不再截断后续页面）
python3 scripts/check_figures_pdf.py /path/to/paper/figures/*.pdf --target-width-pt 252
python3 scripts/check_figures_pdf.py /path/to/paper/build/main.pdf --mode document

# 3. .bib 条目真伪、撤稿与 arXiv 转正核查（支持 --cache 缓存、--mailto、--sources 选源）
python3 scripts/check_bib.py /path/to/paper/references.bib --tex-root /path/to/paper/main.tex --sources crossref,openalex,dblp
```

## 色卡生成脚本

需要 `matplotlib` 与 `numpy`，用于重新生成 `assets/palette_gallery.png`：

```bash
python3 scripts/render_palette_gallery.py -o assets/palette_gallery.png
```

## 单元测试

```bash
python3 -m unittest discover -s scripts -p 'test_*.py' -v
```

测试验证三个核心检查脚本的解析、规则判定与异常处理，不代表论文写作效果。
