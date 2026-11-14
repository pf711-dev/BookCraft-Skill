#!/usr/bin/env python3
"""PDF 翻译结果组装模块（BookCraft PDF 支持 · 组装层）

从 chapters/*.json + paragraphs/pids/translations/scan_translations 组装：
  - 中文（chinese_only）或中英对照（bilingual）EPUB
  - 合并版 Markdown 备份

块类型渲染（由 pdf_extract + pdf_layout 产出）：
  p         正文段落（style: size/bold/align）；verbatim 段落浅灰底保留原文
  heading   标题（level 2/3）；译文存在时用译文
  table     数据表 → <table>（保留原文，数字列右对齐，不翻译）
  figure    图表/地图/复杂表 → 整页原图（版式保真，不翻译）
  toc_item  目录条目 → 标题 + 点线 + 页码（标题翻译，页码保留）
  img       正文内嵌图
  scan      无文本层扫描页 → 译文在前 + 原图附后

依赖：ebooklib
"""

import json
from pathlib import Path

CSS = """
body { font-family: 'PingFang SC', 'Hiragino Sans GB', 'Noto Serif CJK SC', serif;
       line-height: 1.75; margin: 0.5em 1em; color: #1a1a1a; }
h1 { font-size: 1.4em; text-align: center; margin: 1.2em 0 0.8em; line-height: 1.45;
     font-weight: 600; letter-spacing: 0.02em; }
h2 { font-size: 1.08em; margin: 1.4em 0 0.5em; font-weight: 600; }
h3 { font-size: 1em; margin: 1.1em 0 0.35em; font-weight: 600; }
h4 { font-size: 0.94em; margin: 0.9em 0 0.25em; font-weight: 600;
     font-style: italic; color: #333; }
p { text-indent: 2em; margin: 0.3em 0; text-align: justify; }
p.align-center { text-indent: 0; text-align: center; }
p.en { text-indent: 2em; color: #666; font-size: 0.92em; margin-top: 0; }
p.zh { text-indent: 2em; }
h2.en, h3.en, h4.en { color: #888; font-weight: 400; font-size: 0.9em; font-style: normal; }
.table-verbatim { font-family: 'SF Mono', Menlo, monospace; font-size: 0.78em;
                  color: #333; background: #f7f7f5; padding: 0.6em 0.8em;
                  margin: 0.6em 0; white-space: pre-wrap; word-break: break-all; }
.table { font-size: 0.76em; color: #222; background: #fbfbfa; padding: 0.3em 0 0.5em
         /* table */ }
table.data { border-collapse: collapse; width: 100%; margin: 0.6em 0; font-size: 0.76em; }
table.data th { background: #f2f2ef; font-weight: 600; text-align: left;
                padding: 0.35em 0.5em; border-bottom: 1px solid #d8d8d2; }
table.data td { padding: 0.28em 0.5em; border-bottom: 1px solid #ececea;
                vertical-align: top; }
table.data td.num { text-align: right; font-variant-numeric: tabular-nums;
                    white-space: nowrap; }
table.data tr:last-child td { border-bottom: 1px solid #d8d8d2; }
.figure { margin: 0.8em 0; text-align: center; }
.figure img { max-width: 100%; height: auto; display: block; margin: 0 auto;
              border: 1px solid #e8e8e4; }
.figure .cap { font-size: 0.75em; color: #999; margin-top: 0.3em; text-indent: 0; }
.toc { margin: 0.6em 0 1.2em; }
.toc-line { display: flex; align-items: baseline; margin: 0.42em 0; font-size: 0.95em; }
.toc-line .t { flex: none; }
.toc-line .dots { flex: 1; border-bottom: 1px dotted #bbb; margin: 0 0.4em;
                  transform: translateY(-0.18em); }
.toc-line .p { flex: none; font-variant-numeric: tabular-nums; color: #444; }
.toc-line .en { display: block; font-size: 0.72em; color: #999; }
.scan-note { text-indent: 0; font-size: 0.85em; color: #666; }
.scan-box { background: #f7f7f5; padding: 0.6em 0.8em; margin: 0.6em 0; }
.scan-box p { text-indent: 0; font-size: 0.9em; margin: 0.3em 0; }
img { max-width: 100%; }
hr { border: none; border-top: 1px solid #ddd; margin: 1.4em 0; }
"""


def esc(t):
    return (t or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def img_media_type(fn):
    low = fn.lower()
    if low.endswith((".jpg", ".jpeg")):
        return "image/jpeg"
    if low.endswith(".gif"):
        return "image/gif"
    if low.endswith(".svg"):
        return "image/svg+xml"
    return "image/png"


# ============================================================
# 单块渲染
# ============================================================

def render_para(blk, zh, bilingual):
    """正文段落 → html/md"""
    text = esc(blk["text"])
    style = blk.get("style") or {}
    cls = " class='align-center'" if style.get("align") == "center" else ""
    html = []
    md = []
    if blk.get("verbatim"):
        html.append(f"<div class='table-verbatim'>{text}</div>")
        md.append(f"```\n{blk['text']}\n```\n")
        return html, md
    if bilingual:
        html.append(f"<p class='en'{cls}>{text}</p>")
        if zh:
            html.append(f"<p class='zh'{cls}>{esc(zh)}</p>")
            md.append(f"{blk['text']}\n\n> 🇨🇳 {zh}\n")
        else:
            md.append(f"{blk['text']}\n")
    else:
        body = esc(zh) if zh else text
        html.append(f"<p{cls}>{body}</p>")
        md.append(f"{zh or blk['text']}\n")
    return html, md


def render_heading(blk, zh, bilingual):
    lvl = blk.get("level", 2)
    tag = f"h{lvl}"
    html, md = [], []
    title = esc(zh) if zh else esc(blk["text"])
    html.append(f"<{tag}>{title}</{tag}>")
    if bilingual and zh:
        html.append(f"<{tag} class='en'>{esc(blk['text'])}</{tag}>")
    md.append(f"\n{'#' * (lvl + 1)} {zh or blk['text']}\n")
    return html, md


def render_table(blk):
    """数据表 → HTML 表格 + Markdown 表格（保留原文）"""
    rows = blk.get("rows") or []
    if not rows:
        return [], []
    numeric = blk.get("numeric") or [False] * len(rows[0])
    head, body = rows[0], rows[1:]
    html = ["<table class='data'>",
            "<thead><tr>" + "".join(
                f"<th>{esc(c)}</th>" for c in head) + "</tr></thead>", "<tbody>"]
    for r in body:
        cells = []
        for i, c in enumerate(r):
            cls = " class='num'" if i < len(numeric) and numeric[i] else ""
            cells.append(f"<td{cls}>{esc(c)}</td>")
        html.append("<tr>" + "".join(cells) + "</tr>")
    html.append("</tbody></table>")
    # Markdown：表头 + 分隔行 + 数据行
    md = ["| " + " | ".join(head) + " |",
          "|" + "|".join("---:" if i < len(numeric) and numeric[i] else "---"
                        for i in range(len(head))) + "|"]
    for r in body:
        md.append("| " + " | ".join(r) + " |")
    md.append("")
    return html, md


def render_figure(blk, ch_title=""):
    """图表/地图/复杂表：整页原图保真"""
    fn = blk["file"]
    page = blk.get("page")
    cap = f"第 {page} 页原图" if page else "整页原图"
    html = [f"<div class='figure'><img src='{fn}' alt='{esc(cap)}'/>"
            f"<p class='cap'>{esc(cap)}</p></div>"]
    md = [f"![{ch_title} {cap}]({fn})\n"]
    return html, md


def render_toc_item(blk, zh):
    """目录条目：标题 + 点线 + 页码（页码保留原书页码）"""
    title = zh or blk.get("title", "")
    en = blk.get("title", "")
    page = blk.get("page", "")
    sub = f"<span class='en'>{esc(en)}</span>" if zh and zh != en else ""
    html = (f"<div class='toc-line'><span class='t'>{esc(title)}{sub}</span>"
            f"<span class='dots'></span><span class='p'>{esc(str(page))}</span></div>")
    md = f"- {title}{'（' + en + '）' if zh and zh != en else ''} …… {page}"
    return [html], [md]


def render_scan(scan_file, info, bilingual):
    """扫描页：译文在前 + 原图附后"""
    parts = ["<hr/>"]
    md = []
    if info:
        title = info.get("title", "原件扫描图")
        parts.append(f"<h3>{esc(title)}</h3>")
        note = info.get("note", "此页为原件扫描图，以下为译文")
        parts.append(f"<p class='scan-note'>［{esc(note)}］</p>")
        md += [f"\n### {title}\n", f"*{note}*\n"]
        in_box = False
        for b in info.get("blocks", []):
            kind = "h" if "h" in b else ("p" if "p" in b else "i")
            text = b.get(kind, "")
            if kind == "i" and text.startswith("［"):
                if not in_box:
                    parts.append("<div class='scan-box'>")
                    in_box = True
            if kind == "h":
                parts.append(f"<p><strong>{esc(text)}</strong></p>")
                md.append(f"**{text}**\n")
            else:
                cls = " class='scan-note'" if kind == "i" else ""
                parts.append(f"<p{cls}>{esc(text).replace(chr(10), '<br/>')}</p>")
                md.append((f"*{text}*\n" if kind == "i" else f"{text}\n"))
        if in_box:
            parts.append("</div>")
    else:
        parts.append("<p class='scan-note'>［原件扫描图］</p>")
    parts.append(f"<div class='figure'><img src='{scan_file}' alt='原件扫描图'/></div>")
    md.append(f"（原件扫描图：{scan_file}）\n")
    return "\n".join(parts), md


# ============================================================
# 主组装
# ============================================================

def build_pdf(meta, translations, workdir):
    """入口：组装 EPUB + Markdown。translations 与 pids.json 一一对应。"""
    from ebooklib import epub

    workdir = Path(workdir)
    translate_type = meta.get("translate_type", "chinese_only")
    bilingual = translate_type == "bilingual"

    pids = json.load(open(workdir / "pids.json", encoding="utf-8"))["pids"]
    src_paragraphs = json.load(open(workdir / "paragraphs.json", encoding="utf-8"))["paragraphs"]
    pid2zh = {pid: (translations[i].strip() if i < len(translations) and translations[i] else None)
              for i, pid in enumerate(pids)}
    pid2src = dict(zip(pids, src_paragraphs))

    scan_cn = {}
    st = workdir / "scan_translations.json"
    if st.exists():
        scan_cn = json.load(open(st, encoding="utf-8"))

    book = epub.EpubBook()
    stem = Path(meta["input"]).stem
    book.set_identifier(f"bookcraft-pdf-{stem}")
    book.set_title(stem)
    book.set_language("zh")
    book.add_item(epub.EpubItem(uid="style", file_name="style/main.css",
                                media_type="text/css", content=CSS))

    for sub in ("images", "scans", "pages"):
        d = workdir / sub
        if not d.exists():
            continue
        for fn in sorted(d.iterdir()):
            if fn.is_file():
                book.add_item(epub.EpubItem(
                    uid=f"{sub}_{fn.name}", file_name=f"{sub}/{fn.name}",
                    media_type=img_media_type(fn.name), content=fn.read_bytes()))

    spine, toc = ["nav"], []
    md_all = [f"# {stem}\n",
              "> BookCraft PDF 翻译：正文重排译出；数据表与图表页保留原文；扫描页译文在前、原图附后。\n"]

    def flush(cur):
        """当前章写入 EPUB（扫描页 chapter_start 会在中途触发一次切章）"""
        ecl = epub.EpubHtml(title=cur["title"], file_name=f"{cur['id']}.xhtml", lang="zh")
        ecl.content = ("<html><head><link rel='stylesheet' href='style/main.css'/></head><body>"
                       + "\n".join(cur["html"]) + "</body></html>")
        book.add_item(ecl)
        spine.append(ecl)
        toc.append(ecl)
        md_all.extend(cur["md"])

    for chmeta in meta["chapters"]:
        cid = chmeta["id"]
        ch = json.load(open(workdir / "chapters" / f"{cid}.json", encoding="utf-8"))
        title = chmeta["title_en"]
        cur = {"id": cid, "title": title,
               "html": [f"<h1>{esc(title)}</h1>"],
               "md": [f"\n---\n\n## {title}\n"]}
        toc_open = False

        for idx, blk in enumerate(ch["blocks"]):
            pid = f"{cid}:{idx}"
            zh = pid2zh.get(pid)
            t = blk["t"]
            if t == "scan":
                info = scan_cn.get(Path(blk["file"]).name)
                # 识图标记 chapter_start：落盘当前章、开新章（首块不切，防空章）
                if info and info.get("chapter_start") and len(cur["html"]) > 1:
                    flush(cur)
                    new_title = (info.get("chapter_title") or info.get("title")
                                 or f"第 {len(toc) + 1} 部分")
                    cur = {"id": f"{cid}_s{idx}", "title": new_title,
                           "html": [f"<h1>{esc(new_title)}</h1>"],
                           "md": [f"\n---\n\n## {new_title}\n"]}
                    toc_open = False
                h, m = render_scan(blk["file"], info, bilingual)
            elif t == "p":
                h, m = render_para(blk, zh, bilingual)
            elif t == "heading":
                h, m = render_heading(blk, zh, bilingual)
            elif t == "toc_item":
                if not toc_open:
                    cur["html"].append("<div class='toc'>")
                    toc_open = True
                h, m = render_toc_item(blk, zh)
            elif t == "table":
                h, m = render_table(blk)
            elif t == "figure":
                h, m = render_figure(blk, cur["title"])
            elif t == "img":
                if blk.get("small"):
                    continue
                h = [f"<div class='figure'><img src='{blk['file']}' alt='插图'/></div>"]
                m = [f"![插图]({blk['file']})\n"]
            else:
                continue
            cur["html"].extend(h)
            cur["md"].extend(m)

        if toc_open:
            cur["html"].append("</div>")
        flush(cur)

    book.toc = tuple(toc)
    book.add_item(epub.EpubNcx())
    book.add_item(epub.EpubNav())
    book.spine = spine

    output = meta.get("output") or str(
        Path(meta["input"]).parent /
        f"{stem}{'_bilingual' if bilingual else '_chinese_only'}.epub")
    epub.write_epub(output, book)

    md_path = str(Path(output).with_suffix(".md"))
    with open(md_path, "w", encoding="utf-8") as f:
        f.write("\n".join(md_all))

    n_translated = sum(1 for p in pids if pid2zh.get(p))
    print(json.dumps({
        "status": "built", "output": output, "markdown": md_path,
        "paragraphs_total": len(pids), "paragraphs_translated": n_translated,
        "untranslated_kept_original": len(pids) - n_translated,
        "chapters": len(meta["chapters"]),
        "tables_kept": meta.get("tables_kept", 0),
        "figure_pages": meta.get("figure_pages", 0),
    }, ensure_ascii=False, indent=1))
    return output
