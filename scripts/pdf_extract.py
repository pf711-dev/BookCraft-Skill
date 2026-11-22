#!/usr/bin/env python3
"""PDF 结构化提取模块（BookCraft PDF 支持 · 提取层）

将文本型 PDF 提取为章节块序列，输出与 BookCraft 翻译流程兼容的 paragraphs.json。

版面分析（pdf_layout.py）把每页判定为：
  prose   正文页 → 段落块（保留字号/粗体/对齐，译文渲染为 h2/h3/p）
  table   规整数据表 → 表格块（保留原文，不进翻译流）
  figure  图表/地图/复杂表 → 整页渲染 PNG（版式保真，不进翻译流）
  toc     目录页 → toc_item 块（标题参与翻译，页码保留）
  scan    整页无文本层 → 截图存 scans/（由 Agent 识图翻译）

章节检测策略（--chapters）：
  auto     默认。优先解析目录页（标题+页码）；失败则书签 outline；再失败则 heading
  toc      解析目录页，按标题定位起始页；定位失败用页码偏移兜底
  outline  按 PDF 书签目录（get_toc）分章
  heading  字号明显大于正文（>= 正文字号 + heading_delta）的页首短文本视为章节标题
  pattern  按用户正则匹配每页开头若干行（配合 --chapter-pattern）

净化与保留规则：
  - 制版元数据（Merrill 排版系统页眉/页脚/裁剪标记）整行剔除
  - 页码、跨页重复页眉页脚剔除
  - 表格 / 图表页保留原文（用户设定：纯数字表格与复杂图表都不翻译）
  - 电话/数据行/公式行 → verbatim（保留原文，不进翻译批次）
  - 跨页段落合并（上段无句末标点 + 下段小写开头）
  - 断词修复 "exam- ple" → "example"

依赖：PyMuPDF（fitz）
"""

import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from pdf_layout import (  # noqa: E402
    Span, clean_rows, cluster_rows, row_text, row_cells, cell_text,
    is_slug, is_numeric, split_paragraphs, classify_page, build_grid,
    numeric_columns, detect_running_heads, detect_band_lines,
    drop_running_heads, find_toc_page, locate_chapters,
    render_page_png, content_vband,
)

PHONE_RE = re.compile(r'[TtF]:\s*\+\d+|tel[:.].{0,20}\d{6,}|fax[:.].{0,20}\d{6,}', re.I)
HEADING_TEXT_RE = re.compile(r'^\s*[\dIVXLC]+[\.\)]?\s+\S+|^第.章|^Chapter\b|^[A-Z\u4e00-\u9fff]', re.I)
PAGE_NUM_RE = re.compile(r'^\s*\d{1,4}\s*$')


# ============================================================
# 文本工具
# ============================================================

def normalize(text):
    t = re.sub(r'\s+', ' ', text).strip()
    t = re.sub(r'(\w)- (\w)', r'\1\2', t)  # 断词修复
    return t


def detect_body_size(doc):
    """统计正文字号（按字符量加权）"""
    size_chars = Counter()
    for pno in range(doc.page_count):
        for block in doc[pno].get_text("dict")["blocks"]:
            if block["type"] != 0:
                continue
            for line in block["lines"]:
                for span in line["spans"]:
                    size_chars[round(span["size"], 1)] += len(span["text"])
    if not size_chars:
        return 12.0
    return size_chars.most_common(1)[0][0]


# ============================================================
# 章节检测
# ============================================================

def collect_heading_candidates(doc, body_size, delta, head_lines=6):
    """heading 策略：每页开头 head_lines 行内，字号 >= body+delta 的短文本视为章节标题"""
    titles = {}
    for pno in range(doc.page_count):
        rows = clean_rows(doc[pno])
        for b in rows[:head_lines]:
            txt = normalize(row_text(b))
            if not txt or PAGE_NUM_RE.match(txt) or len(txt) > 100:
                continue
            max_size = max(s.size for s in b)
            if max_size >= body_size + delta and HEADING_TEXT_RE.match(txt):
                titles[pno] = txt
                break
    return titles


def collect_pattern_matches(doc, pattern, head_lines=10):
    """pattern 策略：正则匹配每页开头（去页码）若干行的拼接文本。
    支持多行标题（如 "Interim Letter\\nFor the period ended ..."）：
    以命中所在的起始行作为章节标题锚点。"""
    rx = re.compile(pattern, re.I | re.M)
    titles = {}
    for pno in range(doc.page_count):
        raw = doc[pno].get_text("text")
        lines = [l.strip() for l in raw.split('\n')
                 if l.strip() and not PAGE_NUM_RE.match(l.strip())][:head_lines]
        joined = '\n'.join(lines)
        m = rx.search(joined)
        if m:
            start_line = joined[:m.start()].count('\n')
            title = lines[start_line] if start_line < len(lines) else m.group(0)
            titles[pno] = title[:100]
    return titles


def outline_toc(doc):
    """outline 策略：PDF 书签一级条目 -> {pno: title}"""
    toc = doc.get_toc()
    if not toc:
        return {}
    min_level = min(t[0] for t in toc)
    titles = {}
    for level, title, pno in toc:
        if level == min_level and pno - 1 not in titles:
            titles[pno - 1] = title.strip()
    return titles


def resolve_titles_with_offset(located, items, page_count, toc_pno):
    """目录定位结果 + 页码偏移兜底 → {pno: title}

    部分标题与正文措辞不同（如 "Letter to Shareholders" 实际是 "TO OUR SHAREHOLDERS"），
    精确匹配会漏。用已匹配条目的 (pdf_page - toc_page) 中位数作偏移量补齐。
    """
    offsets = []
    found = {}
    for pno, title in located:
        for it in items:
            if it['title'] == title:
                offsets.append(pno + 1 - it['page'])
                break
        found[title] = pno
    if not offsets:
        return {pno: t for pno, t in located}
    offsets.sort()
    offset = offsets[len(offsets) // 2]

    titles, used = {}, set()
    for it in items:
        pno = found.get(it['title'])
        if pno is None:
            cand = it['page'] - 1 + offset
            if 0 <= cand < page_count:
                pno = cand
        if pno is None or pno in used:
            continue
        used.add(pno)
        titles[pno] = it['title']
    return dict(sorted(titles.items()))


# ============================================================
# 正文段落
# ============================================================

MATH_CHARS_RE = re.compile(
    r'[\u221a\u2211\u222b\u222e\u220f\u00b1\u2264\u2265\u2260\u2248\u2261\u221e\u2202\u2207\u2206\u00d7\u00f7\u2208\u2209\u2282\u2283\u222a\u2229\u22a5\u2220\u00b5\u00b0\u2032\u2033'
    r'\u0391-\u03c9\u03d0-\u03ff]')


def math_symbol_count(text):
    return len(MATH_CHARS_RE.findall(text))


def is_verbatim(text):
    """信头地址/电话/纯数据行/公式行 → 保留原文不翻译"""
    t = text.strip()
    if len(t) <= 2:
        return True
    if PHONE_RE.search(t) and len(t) < 150:
        return True
    toks = t.split()
    if len(toks) >= 3:
        numish = sum(1 for x in toks if re.fullmatch(r'[\d.,%()$+-]+|[AU]?\$[\d.,bnm]*', x))
        if numish / len(toks) > 0.45:
            return True
    math_n = math_symbol_count(t)
    if math_n >= 3 or (math_n >= 2 and math_n / max(1, len(t)) >= 0.08):
        return True
    if t.count('·') >= 3:
        return True
    return False


def page_body_size(rows, default=10.0):
    """页面正文字号（按字符量加权的众数）：不同章节可有不同字号（如致股东信 9.3pt）"""
    c = Counter()
    for r in rows:
        for s in r:
            c[s.size] += len(s.text)
    return c.most_common(1)[0][0] if c else default


def caption_rows(rows, page_width=600, body_size=10.0):
    """图表/表格页里可翻译的说明文字（脚注、图注、正文段落、小标题）

    保留条件（任一）：
      - 句子特征：以 . ! ? : 结尾，或 >= 10 词
      - 标题特征：字号大于正文，或整行加粗
    排除：同行的多个分散标签（表头/图例）、数字占比高的数据行、过短行。
    """
    out = []
    for r in rows:
        # 连续文本行才算说明文字；同一行多个分散标签是图形的一部分
        if len(row_cells(r, gap=page_width * 0.08)) > 1:
            continue
        text = row_text(r).strip()
        if len(text) < 25:
            continue
        toks = text.split()
        numish = sum(1 for t in toks
                     if re.fullmatch(r'[\d.,%()$+-]+|[AU]?\$[\d.,bnm]*', t))
        # 公式行（图表页里的算式）保留原文，交给 verbatim 渲染
        if math_symbol_count(text) >= 3:
            out.append(r)
            continue
        if numish / len(toks) > 0.25 or is_numeric(text):
            continue
        big = max(s.size for s in r) >= body_size + 1.5
        bold = all(s.bold for s in r)
        sentence = bool(re.search(r'[.!?:]$', text)) or len(toks) >= 10
        if sentence or big or bold:
            out.append(r)
    return out


def para_style(rows, body_size, page_w):
    """段落样式：字号档位 / 加粗 / 对齐"""
    size = max(s.size for r in rows for s in r)
    bold = all(s.bold for r in rows for s in r)
    italic = all(s.italic for r in rows for s in r)
    text = normalize(" ".join(row_text(r) for r in rows))
    xs0 = min(r[0].x0 for r in rows)
    xs1 = max(r[-1].x1 for r in rows)
    center = (xs0 + xs1) / 2
    align = "center" if abs(center - page_w / 2) < 18 and len(text) < 90 else "left"
    return {"size": size, "bold": bold, "italic": italic, "align": align}


def heading_level(style, body_size, single_line=True):
    """字号/加粗/斜体 → 标题层级（2=h2, 3=h3, 4=h4）；非标题返回 0"""
    if style["align"] == "center" and style["bold"] and style["size"] >= body_size:
        return 2
    if style["bold"] and style["size"] >= body_size + 1.5:
        return 2
    if style["bold"] and style["size"] >= body_size:
        return 3
    if style["size"] >= body_size + 3.5:
        return 2
    # 附注小标题常用斜体（如 "Basis of Presentation"），仅限单行短文本
    if (single_line and style.get("italic") and style["size"] >= body_size - 0.5
            and style["align"] != "center"):
        return 4
    return 0


def split_page_paragraphs(rows, body_size):
    """先切出公式/数据行（verbatim 自成一段），其余行按缩进/间距分段"""
    groups, cur = [], []
    for r in rows:
        if is_verbatim(row_text(r)):
            if cur:
                groups.append(cur)
                cur = []
            groups.append([r])
        else:
            cur.append(r)
    if cur:
        groups.append(cur)
    out = []
    for g in groups:
        if len(g) == 1 and is_verbatim(row_text(g[0])):
            out.append(g)
        else:
            out.extend(split_paragraphs(g, body_size))
    return out


def prose_blocks(page, rows, body_size, drop_vb=True):
    """正文页 → 段落/标题块（body_size 传页面级字号，标题判定才准确）"""
    blocks = []
    page_w = page.rect.width
    paras = split_page_paragraphs(rows, body_size)
    for pr in paras:
        text = normalize(" ".join(row_text(r) for r in pr))
        if len(text) <= 1:
            continue
        style = para_style(pr, body_size, page_w)
        lvl = heading_level(style, body_size, single_line=(len(pr) == 1))
        if lvl:
            # 同一标题跨行（如 "...CONDITION" / "AND RESULTS OF OPERATIONS"）→ 合并
            if (blocks and blocks[-1]["t"] == "heading"
                    and blocks[-1]["level"] == lvl
                    and abs(blocks[-1]["style"]["size"] - style["size"]) < 0.2
                    and len(blocks[-1]["text"]) + len(text) < 160):
                blocks[-1]["text"] = normalize(blocks[-1]["text"] + " " + text)
                continue
            blocks.append({"t": "heading", "level": lvl, "text": text, "style": style})
        elif drop_vb and is_verbatim(text):
            blocks.append({"t": "p", "text": text, "verbatim": True, "style": style})
        else:
            blocks.append({"t": "p", "text": text, "style": style})
    return blocks


# ============================================================
# 主提取
# ============================================================

def extract_pdf(input_path: str, workdir: str, chapters_mode: str = 'auto',
                chapter_pattern: str = None, heading_delta: float = 2.0,
                scan_min_chars: int = 20, no_merge: bool = False,
                translate_type: str = 'chinese_only', output: str = '',
                page_dpi: int = 150, table_mode: str = 'image', legacy_blocks: bool = False):
    """入口：提取 PDF → workdir（chapters/ + paragraphs.json + meta.json 等）"""
    import fitz

    doc = fitz.open(input_path)
    workdir = Path(workdir)
    for sub in ('chapters', 'images', 'scans', 'pages'):
        (workdir / sub).mkdir(parents=True, exist_ok=True)

    body_size = detect_body_size(doc)
    headers, footers = detect_running_heads(doc, body_size)
    band_top, band_bot = detect_band_lines(doc, body_size)
    if band_top or band_bot:
        parts = []
        if band_top:
            parts.append(f"顶部 {', '.join(f'{y:.0f}pt' for y in band_top)}")
        if band_bot:
            parts.append(f"底部 {', '.join(f'{y:.0f}pt' for y in band_bot)}")
        print(f"页眉/页脚固定线：{'；'.join(parts)}（带内整行剔除）", file=sys.stderr)

    # ---------- 1. 章节定位 ----------
    titles, toc_page = {}, None
    detected_by = chapters_mode

    if chapters_mode in ('auto', 'toc'):
        toc_page, items = find_toc_page(doc)
        if items:
            located = locate_chapters(doc, items, start_after=toc_page)
            titles = resolve_titles_with_offset(located, items, doc.page_count, toc_page)
            detected_by = 'toc'
            print(f"目录页解析：第 {toc_page + 1} 页，{len(items)} 条；"
                  f"定位到 {len(titles)} 章", file=sys.stderr)
        elif chapters_mode == 'toc':
            raise SystemExit("未找到目录页（含 ≥5 条 `标题 .... 页码` 行的页）。"
                             "请改用 --chapters outline/heading/pattern")

    if len(titles) < 2 and chapters_mode in ('auto', 'outline'):
        if doc.get_toc():
            titles = outline_toc(doc)
            detected_by = 'outline'
        else:
            titles = collect_heading_candidates(doc, body_size, heading_delta)
            detected_by = 'heading'
    elif chapters_mode == 'heading':
        titles = collect_heading_candidates(doc, body_size, heading_delta)
        detected_by = 'heading'
    elif chapters_mode == 'pattern':
        if not chapter_pattern:
            raise ValueError("--chapters pattern 需要 --chapter-pattern 正则")
        titles = collect_pattern_matches(doc, chapter_pattern)
        detected_by = 'pattern'

    if len(titles) < 2:
        if detected_by == 'pattern':
            raise SystemExit(
                f"正则未匹配到章节标题（{len(titles)} 个）。"
                f"请检查 --chapter-pattern：{chapter_pattern}")
        print(f"⚠️  自动章节检测仅命中 {len(titles)} 个标题，回退为整本单章。"
              f"若为图片型 PDF，将由预检判断模型视觉能力后走整本识图翻译", file=sys.stderr)
        titles = {}

    # ---------- 2. 章节页区间 ----------
    starts = sorted(titles.keys())
    chapters = []
    if not starts:
        chapters.append({"id": "book", "title_en": Path(input_path).stem,
                         "pages": [1, doc.page_count], "blocks": []})
    else:
        if starts[0] > 0:
            chapters.append({"id": "front", "title_en": "Front Matter",
                             "pages": [1, starts[0]], "blocks": []})
        # 同页多章节：保留首个标题，其余页码顺延（避免空章）
        uniq = []
        for pno in starts:
            if uniq and pno <= uniq[-1]:
                continue
            uniq.append(pno)
        for i, pno in enumerate(uniq):
            end = uniq[i + 1] if i + 1 < len(uniq) else doc.page_count
            chapters.append({"id": f"chapter_{i + 1:02d}", "title_en": titles[pno],
                             "pages": [pno + 1, end], "blocks": [],
                             "heading_page": pno})

    # ---------- 3. 逐页分析 ----------
    page_kind = {}   # pno -> (kind, info)
    page_rows = {}
    scan_count = 0
    img_count = 0
    for pno in range(doc.page_count):
        rows = clean_rows(doc[pno])
        rows = drop_running_heads(rows, headers, footers, doc[pno].rect.height,
                                  band_top=band_top, band_bot=band_bot)
        page_rows[pno] = rows
        chars = sum(len(s.text) for r in rows for s in r)
        if chars < scan_min_chars:
            pix = doc[pno].get_pixmap(dpi=200)
            fn = f"scans/scan_p{pno + 1:03d}.png"
            pix.save(str(workdir / fn))
            page_kind[pno] = ('scan', {"file": fn})
            scan_count += 1
            continue
        kind, info = classify_page(doc[pno], rows, body_size=body_size)
        page_kind[pno] = (kind, info)

    # 内嵌位图（非整页 figure 时按 y 锚定进正文）
    embedded = {}
    for pno in range(doc.page_count):
        kind, _ = page_kind[pno]
        if kind in ('figure', 'scan'):
            continue
        imgs = []
        for b in doc[pno].get_text('dict')['blocks']:
            if b['type'] != 1:
                continue
            img_count += 1
            fn = f"images/img_{img_count:03d}_p{pno + 1:03d}.{b.get('ext', 'png')}"
            (workdir / fn).write_bytes(b['image'])
            small = min(b.get('width', 0), b.get('height', 0)) < 60
            imgs.append({"t": "img", "file": fn, "y": round(b['bbox'][1]),
                         **({"small": True} if small else {})})
        embedded[pno] = imgs

    # ---------- 4. 组装章节块 ----------
    para_chars = 0
    n_tables = n_figures = n_verbatim = 0
    prev_para = None  # 跨页段落合并用

    def emit_prose(ch, pno, rows=None, filter_short=False):
        nonlocal para_chars, n_verbatim, prev_para
        if rows is None:
            rows = page_rows[pno]
        if filter_short:
            # 表格页残余行：短标签（"Total" / "Other" / "High Low"）是表格附属
            # 文字，不是正文，丢弃避免翻译出无意义中文
            rows = [r for r in rows
                    if len(row_text(r).split()) >= 4 or len(row_text(r)) >= 30]
        if not rows:
            return
        blocks = prose_blocks(doc[pno], rows, page_body_size(rows, body_size))
        for blk in blocks:
            if prev_para is not None and blk["t"] == "p" and not blk.get("verbatim"):
                if (prev_para["text"][-1:] not in '.!?:;”"\')'
                        and blk["text"][:1].islower()):
                    prev_para["text"] = normalize(prev_para["text"] + " " + blk["text"])
                    prev_para = None if not no_merge else prev_para
                    continue
            prev_para = None
            if blk.get("verbatim"):
                n_verbatim += 1
            else:
                para_chars += len(blk["text"])
                prev_para = blk
            ch["blocks"].append(blk)

    for ch in chapters:
        p0, p1 = ch["pages"]
        for pno in range(p0 - 1, p1):
            if pno >= doc.page_count:
                break
            kind, info = page_kind[pno]
            if kind == 'blank':
                continue
            if kind == 'scan':
                ch["blocks"].append({"t": "scan", "file": info["file"], "page": pno + 1})
                prev_para = None
                continue
            if kind == 'figure':
                fn = f"pages/page_{pno + 1:03d}.png"
                render_page_png(doc[pno], workdir / fn, page_rows[pno], dpi=page_dpi)
                ch["blocks"].append({"t": "figure", "file": fn, "page": pno + 1,
                                     "reason": info.get("reason", "chart")})
                n_figures += 1
                # 图表整页保真，但页面上的脚注/说明文字仍翻译
                caps = caption_rows(page_rows[pno], doc[pno].rect.width,
                                    page_body_size(page_rows[pno], body_size))
                if caps:
                    emit_prose(ch, pno, caps)
                prev_para = None
                continue
            if kind == 'table' and table_mode == 'image':
                # 用户设定：财务表格保留原文图片，脚注/说明文字翻译
                fn = f"pages/page_{pno + 1:03d}.png"
                render_page_png(doc[pno], workdir / fn, page_rows[pno], dpi=page_dpi)
                ch["blocks"].append({"t": "figure", "file": fn, "page": pno + 1,
                                     "reason": "table"})
                n_figures += 1
                n_tables += 1
                caps = caption_rows(page_rows[pno], doc[pno].rect.width,
                                    page_body_size(page_rows[pno], body_size))
                if caps:
                    emit_prose(ch, pno, caps)
                prev_para = None
                continue
            if kind == 'table':
                # 混合页：表格区间之外的文本仍按正文处理，避免丢内容
                rows = page_rows[pno]
                pos = 0
                for (a, b), grid in sorted(zip(info["ranges"], info["grids"])):
                    if a > pos:
                        emit_prose(ch, pno, rows[pos:a], filter_short=True)
                    if grid and any(any(c for c in r) for r in grid):
                        ch["blocks"].append({
                            "t": "table", "page": pno + 1, "rows": grid,
                            "numeric": numeric_columns(grid),
                        })
                        n_tables += 1
                    pos = b
                if pos < len(rows):
                    emit_prose(ch, pno, rows[pos:], filter_short=True)
                prev_para = None
                continue
            if kind == 'toc':
                # 目录页常混有正文（如公司简介）：按行顺序输出，目录行→toc_item，
                # 其余行→正文段落，避免整页只留目录而丢正文
                from pdf_layout import parse_toc_row
                buf = []
                for r in page_rows[pno]:
                    got = parse_toc_row(row_text(r))
                    if got:
                        if buf:
                            emit_prose(ch, pno, buf)
                            buf = []
                        ch["blocks"].append({"t": "toc_item", "title": got[0],
                                             "page": got[1]})
                    else:
                        buf.append(r)
                if buf:
                    emit_prose(ch, pno, buf)
                prev_para = None
                continue
            # prose：先放页内嵌图（按 y），再段落（图文相对顺序由 y 近似）
            emit_prose(ch, pno)
            for blk in embedded.get(pno, []):
                ch["blocks"].append(blk)

        ch.pop("heading_page", None)
        ch["words"] = sum(len(b.get("text", "").split()) for b in ch["blocks"])
        with open(workdir / "chapters" / f"{ch['id']}.json", "w", encoding="utf-8") as f:
            json.dump(ch, f, ensure_ascii=False, indent=1)

    # ---------- 5. 翻译单元（段落/标题/目录条目）----------
    paragraphs, pids = [], []
    for ch in chapters:
        for idx, blk in enumerate(ch["blocks"]):
            if blk["t"] in ("p", "heading"):
                if blk.get("verbatim"):
                    continue
                paragraphs.append(blk["text"])
                pids.append(f"{ch['id']}:{idx}")
            elif blk["t"] == "toc_item":
                paragraphs.append(blk["title"])
                pids.append(f"{ch['id']}:{idx}")

    with open(workdir / "paragraphs.json", "w", encoding="utf-8") as f:
        json.dump({"paragraphs": paragraphs}, f, ensure_ascii=False, indent=2)
    with open(workdir / "pids.json", "w", encoding="utf-8") as f:
        json.dump({"pids": pids}, f, ensure_ascii=False, indent=2)

    # 术语表候选
    try:
        from translate import extract_glossary_candidates
        candidates = extract_glossary_candidates(paragraphs)
    except Exception:
        freq = Counter()
        for p in paragraphs:
            for m in re.finditer(r"\b[A-Z][a-z]+(?:\s+[A-Z][a-z]+){0,3}\b", p):
                freq[m.group(0)] += 1
        candidates = [t for t, c in freq.most_common(300) if c >= 2]
    with open(workdir / "glossary_candidates.json", "w", encoding="utf-8") as f:
        json.dump({"candidates": candidates}, f, ensure_ascii=False, indent=2)

    total_words = sum(len(p.split()) for p in paragraphs)
    est_batches = -(-total_words // 3000)
    kinds = Counter(k for k, _ in page_kind.values())

    meta = {
        "type": "pdf", "input": str(input_path), "output": output,
        "translate_type": translate_type,
        "chapter_strategy": detected_by, "chapter_pattern": chapter_pattern,
        "body_font_size": body_size,
        "chapters": [{"id": c["id"], "title_en": c["title_en"], "pages": c["pages"],
                      "words": c["words"]} for c in chapters],
        "total_paragraphs": len(paragraphs),
        "verbatim_paragraphs": n_verbatim,
        "content_images": img_count, "scan_pages": scan_count,
        "tables_kept": n_tables, "figure_pages": n_figures,
        "table_mode": table_mode,
        "page_types": dict(kinds),
        "total_words": total_words, "est_batches": est_batches,
        "pdf_layout": "v1",
    }
    with open(workdir / "meta.json", "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)

    print(json.dumps({
        "status": "extracted", "type": "pdf",
        "chapter_strategy": detected_by,
        "chapters": len(chapters),
        "total_paragraphs": len(paragraphs),
        "verbatim_paragraphs": n_verbatim,
        "content_images": img_count, "scan_pages": scan_count,
        "tables_kept": n_tables, "figure_pages": n_figures,
        "table_mode": table_mode,
        "page_types": dict(kinds),
        "total_words": total_words, "est_batches": est_batches,
        "workdir": str(workdir),
        "next_step": "按 SKILL.md 步骤 1.2 生成预检报告，用户确认后先翻译术语表写入 glossary.json，"
                     "再分批翻译段落写入 translations.json（数组与 paragraphs.json 一一对应）；"
                     "表格与图表页保留原文，不参与翻译；扫描页识图翻译写 scan_translations.json",
    }, ensure_ascii=False, indent=1))
    return meta


if __name__ == '__main__':
    ap = argparse.ArgumentParser(description='BookCraft PDF 提取层')
    ap.add_argument('--input', required=True)
    ap.add_argument('--workdir', required=True)
    ap.add_argument('--chapters', choices=['auto', 'toc', 'outline', 'heading', 'pattern'],
                    default='auto')
    ap.add_argument('--chapter-pattern', help='章节标题正则（--chapters pattern 时必需）')
    ap.add_argument('--heading-delta', type=float, default=2.0,
                    help='标题字号超出正文的差值，默认 2.0pt')
    ap.add_argument('--scan-min-chars', type=int, default=20,
                    help='整页文本少于该字符数判定为扫描页，默认 20')
    ap.add_argument('--page-dpi', type=int, default=150,
                    help='图表页整页渲染分辨率，默认 150')
    ap.add_argument('--table-mode', choices=['image', 'rebuild'], default='image',
                    help='数据表处理：image=整页原图保真（默认，脚注翻译）；rebuild=重建 HTML 表格')
    ap.add_argument('--no-merge', action='store_true', help='禁用跨页段落合并')
    ap.add_argument('--type', choices=['bilingual', 'chinese_only'],
                    default='chinese_only')
    a = ap.parse_args()
    extract_pdf(a.input, a.workdir, a.chapters, a.chapter_pattern, a.heading_delta,
                a.scan_min_chars, a.no_merge, a.type, page_dpi=a.page_dpi,
                table_mode=a.table_mode)
