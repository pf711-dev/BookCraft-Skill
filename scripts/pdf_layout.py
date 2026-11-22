#!/usr/bin/env python3
"""PDF 版面分析层（BookCraft PDF 支持）

把 PyMuPDF 的 span 流还原成语义结构，供 pdf_extract 组装章节块：

  prose   正文页   → 段落（保留字号/粗体/对齐，供 h2/h3/strong 渲染）
  table   规整数据表 → 行列网格（表格保留原文，不进翻译流）
  figure  图表/地图/复杂表 → 整页渲染 PNG（版式 100% 保真）
  toc     目录页   → [{title, page}]
  blank   空白页

同时处理：
  - 制版元数据过滤（Merrill 等排版系统的页眉/页脚/裁剪标记）
  - 页眉页脚跨页重复检测（数字归一化后比对）
  - 页码剔除
  - 图表页渲染时裁掉页眉页脚带

依赖：PyMuPDF（fitz）
"""

import re
from dataclasses import dataclass
from statistics import median

# ============================================================
# 文本净化
# ============================================================

# 制版系统元数据（Merrill Corporation 等）：整行丢弃
SLUG_PATTERNS = [
    re.compile(r'MERRILL CORPORATION', re.I),
    re.compile(r'NETWORK COMPOSITION SYSTEM', re.I),
    re.compile(r'IMAGES:\[', re.I),
    re.compile(r'pag\$fmt:', re.I),
    re.compile(r'\bC Cs:\s*\d+', re.I),
    re.compile(r'\bProj:\s*[A-Z]?\d{4,}', re.I),
    re.compile(r'\bJob:\s*\d{2}SEA\d+', re.I),
    re.compile(r'Page Dim:\s*[\d.]+N', re.I),
    re.compile(r'Copy Dim:', re.I),
    re.compile(r'Merrill/Seattle', re.I),
    re.compile(r'DISK\d+:\[', re.I),
    re.compile(r'\bFoot:\s*[\d.]+\w*/', re.I),
    re.compile(r'\bVJ R Seq:', re.I),
]

# 裁剪标记 / 装饰性短符号（不含纯点：目录点线是合法内容）
CROP_RE = re.compile(r'^[\s|+\-—–_]+$')
PAGE_NUM_RE = re.compile(r'^\s*\d{1,4}\s*$')


def is_slug(text):
    """制版元数据（强特征）→ 命中即整行丢弃"""
    t = (text or '').strip()
    if not t:
        return True
    return any(p.search(t) for p in SLUG_PATTERNS)


def is_symbol_noise(text):
    """孤立装饰符号（裁剪标记）：仅当整行只有符号时才算噪音

    注意不能用于「行内有别的文本」的场景：表格空值占位符就是单个 `-`。
    """
    t = (text or '').strip()
    return bool(t) and bool(CROP_RE.match(t))


def norm_key(text):
    """跨页重复判定用：数字归一化 + 去空白 + 小写"""
    t = re.sub(r'\d+', '#', (text or '').strip().lower())
    return re.sub(r'\s+', '', t)


# 装饰性页码（页眉/页脚带内整行匹配）：`· 12 ·`、`- 42 -`、`Page 12`、`12 of 200`、`12/200`
DECOR_PAGE_RE = re.compile(
    r'^[\s\-–—·.·|:~=*\[\]()]*\d{1,4}'
    r'(?:\s*(?:of|/)\s*\d{1,4})?[\s\-–—·.·|:~=*\[\]()]*$', re.I)


# ============================================================
# span / 行 / 单元格
# ============================================================

@dataclass
class Span:
    text: str
    x0: float
    y0: float
    x1: float
    y1: float
    size: float
    font: str

    @property
    def bold(self):
        return 'bold' in self.font.lower() or 'black' in self.font.lower()

    @property
    def italic(self):
        return 'italic' in self.font.lower() or 'oblique' in self.font.lower()

    @property
    def yc(self):
        return (self.y0 + self.y1) / 2

    @property
    def xc(self):
        return (self.x0 + self.x1) / 2


def page_spans(page, drop_slug=True):
    """收集页面 span（默认过滤制版元数据）；返回 [Span]"""
    out = []
    for b in page.get_text('dict')['blocks']:
        if b['type'] != 0:
            continue
        for line in b['lines']:
            for s in line['spans']:
                if drop_slug and is_slug(s['text']):
                    continue
                out.append(Span(
                    text=s['text'], x0=s['bbox'][0], y0=s['bbox'][1],
                    x1=s['bbox'][2], y1=s['bbox'][3],
                    size=round(s['size'], 1), font=s['font']))
    return out


def _dedupe_overlap(spans):
    """去重叠重复 span（封面艺术字常有描边+填充双层，文本重复）"""
    out = []
    for s in sorted(spans, key=lambda z: (round(z.y0), z.x0, -len(z.text))):
        dup = False
        for t in out[-6:]:
            if abs(t.x0 - s.x0) < 6 and abs(t.y0 - s.y0) < 6:
                if s.text in t.text or t.text in s.text:
                    dup = True
                    break
        if not dup:
            out.append(s)
    return out


def clean_rows(page):
    """页面 → 清洗后的行列表

    制版元数据按「整行」丢弃（避免 `C Cs: 2249` 过滤后残留孤立的 `9`），
    页码行、空行、重叠重复 span 一并剔除。
    """
    spans = _dedupe_overlap(page_spans(page, drop_slug=False))
    rows = cluster_rows(spans)
    out = []
    for r in rows:
        texts = [s.text.strip() for s in r if s.text.strip()]
        if not texts:
            continue
        raw = ''.join(s.text for s in r)
        # 行内任一非空白 span 命中制版元数据 → 整行丢弃
        if any(is_slug(t) for t in texts):
            continue
        # 孤立裁剪符号（整行只有一个符号），表格空值 `-` 不会命中
        if len(texts) == 1 and is_symbol_noise(texts[0]):
            continue
        text = re.sub(r'\s+', ' ', raw).strip()
        if not text or PAGE_NUM_RE.match(text):
            continue
        out.append([s for s in r if s.text.strip()])
    return [r for r in out if r]


def cluster_rows(spans, ytol=None):
    """按 y 中心聚行；ytol 缺省取字号中位数的一半（最小 1.5）"""
    if not spans:
        return []
    if ytol is None:
        ytol = max(1.5, median(s.size for s in spans) * 0.35)
    spans = sorted(spans, key=lambda s: (s.yc, s.x0))
    rows, cur = [], []
    for s in spans:
        if cur and abs(s.yc - cur[-1].yc) > ytol:
            rows.append(sorted(cur, key=lambda z: z.x0))
            cur = []
        cur.append(s)
    if cur:
        rows.append(sorted(cur, key=lambda z: z.x0))
    # 同一行内 y 差异过大的（如上下标）按 x 重排已足够
    return rows


def row_cells(row, gap=6.0):
    """行内相邻 span 间隙 > gap → 不同单元格"""
    if not row:
        return []
    cells, cur = [], [row[0]]
    for s in row[1:]:
        if s.x0 - cur[-1].x1 > gap:
            cells.append(cur)
            cur = [s]
        else:
            cur.append(s)
    cells.append(cur)
    return cells


def cell_text(cell):
    """单元格文本：有间距补空格，压缩空白"""
    parts = []
    for i, s in enumerate(cell):
        if (i and s.x0 - cell[i - 1].x1 > 1.0
                and parts and not parts[-1].endswith(' ')
                and not s.text.startswith(' ')):
            parts.append(' ')
        parts.append(s.text)
    return re.sub(r'\s+', ' ', ''.join(parts)).strip()


def row_text(row):
    return cell_text(row)


def group_paragraphs(rows, body_size=10.0):
    """行 → 段落边界（首行缩进 / 行距突增 / 加粗标题行）

    年报正文段落首行缩进 2em（约 20pt），续行齐左；行内行距约 12pt，
    段间距明显更大。加粗短行视为标题，前后自成段落。
    """
    if not rows:
        return []
    xs = sorted(r[0].x0 for r in rows)
    base_x = xs[len(xs) // 2]  # 续行基准 x（中位数）
    indent = max(6.0, body_size * 0.6)

    def is_bold_heading(row):
        text = row_text(row)
        return bool(text) and len(text) <= 90 and all(s.bold for s in row)

    starts = [0]
    prev = rows[0]
    for i, r in enumerate(rows[1:], 1):
        gap = r[0].y0 - prev[-1].y1
        if (r[0].x0 > base_x + indent or gap > body_size * 1.2
                or is_bold_heading(r) or is_bold_heading(prev)):
            starts.append(i)
        prev = r
    return starts


def split_paragraphs(rows, body_size=10.0):
    """行 → [段落行列表]"""
    starts = group_paragraphs(rows, body_size)
    if not starts:
        return []
    out = []
    for k, s in enumerate(starts):
        e = starts[k + 1] if k + 1 < len(starts) else len(rows)
        out.append(rows[s:e])
    return out


NUMERIC_RE = re.compile(r"^[\s$€£¥()\[\]%.,\-–—*†‡§+/\d]*\d[\s$€£¥()\[\]%.,\-–—*†‡§+/\d]*$")


def is_numeric(text):
    """纯数字/金额/百分比/括号负数"""
    return bool(NUMERIC_RE.match((text or '').strip()))


LEADER_RE = re.compile(r'\.(?:\s*\.){2,}')


def has_leader_dots(text):
    """目录/表单里的点线引导符"""
    return len(LEADER_RE.findall(text or '')) >= 2


# ============================================================
# 表格检测与重建
# ============================================================

def table_ranges(rows, min_cols=3, max_gap=2):
    """连续表格行区间 [(start, end)]；允许中间 ≤max_gap 行断开"""
    flags = [len(row_cells(r)) >= min_cols for r in rows]
    ranges, i = [], 0
    while i < len(rows):
        if not flags[i]:
            i += 1
            continue
        j = last = i
        while j < len(rows):
            if flags[j]:
                last = j
            elif j - last > max_gap:
                break
            j += 1
        if last - i + 1 >= 3:
            ranges.append((i, last + 1))
        i = last + 1
    return ranges


def _mode_cols(table_rows):
    """行内单元格数的众数（目标列数）"""
    from collections import Counter as _C
    counts = _C(len(row_cells(r)) for r in table_rows if row_cells(r))
    return counts.most_common(1)[0][0] if counts else 0


def _column_bounds(table_rows, tol=3.0, cross_frac=0.10):
    """列边界投票：只保留「几乎没有单元格跨越」的 x 位置作为列分隔线。

    比「中心聚类」稳健：表头/表体的列中心会漂移（数字右对齐宽度不同），
    但列分隔线是稳定的。合并单元格会跨越边界，故允许 cross_frac 比例的跨越。
    """
    cells = [(c[0].x0, c[-1].x1) for r in table_rows for c in row_cells(r)]
    if not cells:
        return []
    xs = sorted({round(x, 1) for p in cells for x in p})
    merged = []
    for x in xs:
        if merged and x - merged[-1][-1] <= tol:
            merged[-1].append(x)
        else:
            merged.append([x])
    bounds = []
    for g in merged:
        b = sum(g) / len(g)
        crossing = sum(1 for x0, x1 in cells if x0 < b - 0.5 and x1 > b + 0.5)
        if crossing <= len(cells) * cross_frac:
            bounds.append(b)
    return bounds


def _assign_cell(cell, bounds):
    """单元格 → 列索引；不落在单列内时取左边界最近的列"""
    x0, x1 = cell[0].x0, cell[-1].x1
    for i in range(len(bounds) - 1):
        if x0 >= bounds[i] - 1.5 and x1 <= bounds[i + 1] + 1.5:
            return i
    return min(range(len(bounds) - 1), key=lambda i: abs(bounds[i] - x0))


def grid_quality(table_rows, bounds):
    """单元格落在单列内的比例（<0.85 说明合并单元格多，不适合重建）"""
    cells = [c for r in table_rows for c in row_cells(r)]
    if not cells or len(bounds) < 2:
        return 0.0
    good = 0
    for c in cells:
        x0, x1 = c[0].x0, c[-1].x1
        if any(x0 >= bounds[i] - 1.5 and x1 <= bounds[i + 1] + 1.5
               for i in range(len(bounds) - 1)):
            good += 1
    return good / len(cells)


def _merge_symbol_columns(grid):
    """只有货币符号/括号的列并入相邻数字列（`$` + `361,974` → `$361,974`）"""
    if not grid or len(grid[0]) < 2:
        return grid
    symbols = {'$', '€', '£', '¥', '(', 'US$'}
    ncol = len(grid[0])
    merge_into_next = set()
    for j in range(ncol - 1):
        vals = [r[j] for r in grid if r[j]]
        if vals and all(v.strip() in symbols for v in vals):
            merge_into_next.add(j)
    if not merge_into_next:
        return grid
    for r in grid:
        for j in sorted(merge_into_next, reverse=True):
            if r[j]:
                r[j + 1] = r[j] + r[j + 1]
            r[j] = ''
    keep = [j for j in range(ncol) if any(r[j] for r in grid)]
    return [[r[j] for j in keep] for r in grid]


def merge_header_rows(grid, max_rows=4):
    """连续非数字行拼成单行表头（多行表头 → "52 Weeks Ended August 30, 1998"）"""
    if len(grid) < 2:
        return grid
    n = 0
    while n < min(max_rows, len(grid) - 1):
        vals = [c for c in grid[n] if c]
        if vals and all(not is_numeric(v) for v in vals):
            n += 1
        else:
            break
    if n < 2:
        return grid
    header = [' '.join(grid[i][j] for i in range(n) if grid[i][j]).strip()
              for j in range(len(grid[0]))]
    return [header] + grid[n:]


def build_grid(table_rows, tol=3.0):
    """表格行 → 二维文本网格

    列边界投票 + 按行内单元格众数选参数（避免表格被切得过碎或多列合并）
    + 多行表头合并。
    """
    if not table_rows:
        return []
    target = _mode_cols(table_rows)
    best = None
    for cf in (0.02, 0.04, 0.06, 0.08, 0.10, 0.15):
        bounds = _column_bounds(table_rows, tol, cross_frac=cf)
        ncol = len(bounds) - 1
        if ncol < 2:
            continue
        score = -abs(ncol - target)
        if best is None or score > best[0]:
            best = (score, bounds)
        if ncol == target:
            break
    if best is None:
        return []
    bounds = best[1]
    grid = []
    for row in table_rows:
        line = [''] * (len(bounds) - 1)
        for c in row_cells(row):
            k = _assign_cell(c, bounds)
            line[k] = (line[k] + ' ' + cell_text(c)).strip()
        grid.append(line)
    keep = [i for i in range(len(bounds) - 1) if any(r[i] for r in grid)]
    grid = [[r[i] for i in keep] for r in grid]
    grid = _merge_symbol_columns(grid)
    return merge_header_rows(grid)


def numeric_columns(grid):
    """哪些列是数字列（跳过表头行）"""
    if len(grid) < 2:
        return [False] * (len(grid[0]) if grid else 0)
    body = grid[1:]
    out = []
    for i in range(len(grid[0])):
        vals = [r[i] for r in body if r[i]]
        out.append(bool(vals) and all(is_numeric(v) for v in vals))
    return out


# ============================================================
# 目录页
# ============================================================

TOC_LINE_RE = re.compile(r'^(?P<title>.*?)\s*(?:\.\s*){3,}\s*(?P<page>\d{1,4})\s*$')


def parse_toc_row(text):
    """`Financial Highlights . . . . . . 1` → (title, page)"""
    t = re.sub(r'\s+', ' ', (text or '').strip())
    m = TOC_LINE_RE.match(t)
    if not m:
        return None
    title = re.sub(r'[\s.·]+$', '', m.group('title')).strip()
    if not title or len(title) < 2:
        return None
    return title, int(m.group('page'))


def toc_items(rows):
    """目录页行 → [{title, page}]"""
    items = []
    for r in rows:
        got = parse_toc_row(row_text(r))
        if got:
            items.append({'title': got[0], 'page': got[1]})
    return items


# ============================================================
# 页面分类
# ============================================================

def is_multi_column_page(rows, page_width, min_rows=8, max_frac=0.5):
    """双列版式检测（名录/索引页）：过半数行有两个间距很大的短单元格

    这类页面按行拼接会把左右两列内容交错（如董事名录：姓名+职位），
    重排无法保证语义，整页保真更合适。
    """
    if len(rows) < min_rows:
        return False
    two = 0
    for r in rows:
        cells = row_cells(r, gap=page_width * 0.10)
        if len(cells) == 2:
            texts = [cell_text(c) for c in cells]
            if all(0 < len(t) <= 60 for t in texts):
                two += 1
    return two / len(rows) >= max_frac


def page_profile(page, rows):
    """页面统计特征（用于分类与日志）"""
    chars = sum(len(s.text) for r in rows for s in r)
    return {
        'drawings': len(page.get_drawings()),
        'rows': len(rows),
        'chars': chars,
        'avg_chars': chars / max(1, len(rows)),
        'sizes': len({s.size for r in rows for s in r}),
    }


def classify_page(page, rows, cfg=None, body_size=10.0):
    """页面类型判定。

    返回 (kind, info)：
      figure  图表/地图/复杂表 → 整页保真（drawings 多且行短；或表结构过于复杂）
      table   规整数据表 → 行列网格（保留原文）
      toc     目录页
      prose   正文页
      blank   空白页
    cfg 可覆盖阈值：{'figure_drawings', 'figure_avg_chars', 'table_coverage',
                     'table_max_cols'}
    """
    cfg = cfg or {}
    if not rows:
        return 'blank', {}

    prof = page_profile(page, rows)
    fig_drawings = cfg.get('figure_drawings', 80)
    fig_avg = cfg.get('figure_avg_chars', 45)

    # 封面/装饰页：字号极大且文本很少 → 整页保真
    if rows and prof['chars'] < 250:
        max_size = max(s.size for r in rows for s in r)
        if max_size > body_size * 3:
            return 'figure', {**prof, 'reason': 'cover'}

    # 图表/地图：矢量绘图密集 + 每行文本短
    if prof['drawings'] >= fig_drawings and prof['avg_chars'] < fig_avg:
        return 'figure', {**prof, 'reason': 'chart'}

    # 目录页（先于双列判定：目录行也是「标题 + 页码」两段）
    items = toc_items(rows)
    if len(items) >= 5:
        return 'toc', {**prof, 'items': items}

    # 双列版式（名录/索引）→ 整页保真，避免左右列交错
    if is_multi_column_page(rows, page.rect.width):
        return 'figure', {**prof, 'reason': 'two-column'}

    # 表格候选
    ranges = table_ranges(rows)
    covered = sum(b - a for a, b in ranges) / max(1, len(rows))
    if covered >= cfg.get('table_coverage', 0.30):
        grids, quality = [], []
        for a, b in ranges:
            sub = rows[a:b]
            g = build_grid(sub)
            grids.append(g)
            quality.append(grid_quality(sub, _column_bounds(sub)))
        max_cols = max((len(g[0]) for g in grids if g), default=0)
        min_cols = min((len(g[0]) for g in grids if g), default=0)
        min_q = min(quality) if quality else 0
        # 合并单元格多 / 列数失控（过少=切分失败，过多=切碎）→ 整页保真
        if (min_q < cfg.get('table_min_quality', 0.45) or max_cols > cfg.get('table_max_cols', 14)
                or min_cols < 3):
            return 'figure', {**prof, 'reason': 'complex-table',
                              'table_coverage': covered, 'cols': max_cols,
                              'quality': round(min_q, 2)}
        return 'table', {**prof, 'ranges': ranges, 'grids': grids,
                         'table_coverage': covered, 'cols': max_cols}

    return 'prose', prof


# ============================================================
# 页眉/页脚与内容区
# ============================================================

def detect_running_heads(doc, body_size=None, sample=120):
    """跨页重复的页眉/页脚（数字归一化后比对）→ (top_set, bottom_set)

    只看每页首/末各 4 行，阈值取抽样页数的 25%（至少 2 页）。
    body_size 给定时跳过明显大于正文的行（章节大标题不算页眉）。
    """
    n = doc.page_count
    step = max(1, n // sample)
    top, bot = {}, {}
    sampled = 0

    def _big(row):
        return body_size is not None and median(s.size for s in row) > body_size * 1.15

    for pno in range(0, n, step):
        rows = clean_rows(doc[pno])
        h = doc[pno].rect.height
        # 只采样真正的页眉/页脚带，避免把正文首行（如公司抬头）误判成页眉
        top_texts = [row_text(r) for r in rows if r[0].y0 < h * 0.12 and row_text(r)
                     and not _big(r)][:4]
        bot_texts = [row_text(r) for r in rows if r[0].y0 > h * 0.88 and row_text(r)
                     and not _big(r)][-4:]
        for t in top_texts:
            top[norm_key(t)] = top.get(norm_key(t), 0) + 1
        for t in bot_texts:
            bot[norm_key(t)] = bot.get(norm_key(t), 0) + 1
        sampled += 1
    if not sampled:
        return set(), set()
    thresh = max(2, int(sampled * 0.25))
    return ({k for k, c in top.items() if c >= thresh},
            {k for k, c in bot.items() if c >= thresh})


def detect_band_lines(doc, body_size, sample=120, band=0.12):
    """位置型页眉/页脚固定线：文本可每章变化但 y 固定（如章名页眉）→ (top_ys, bot_ys)

    与 detect_running_heads 互补：跨页重复检测抓「文本重复」，本函数抓「位置重复」。
    判据（全部满足才算可靠页眉/页脚线，防误删正文首行）：
      - 行落在页面 12% 边带内
      - 该 y 线（3pt 桶）覆盖 ≥ 50% 抽样页（正文行位置随段落流动，聚不成桶）
      - 线上平均字号 ≤ 正文字号 * 0.98（页眉页脚字号不大于正文；
        正文首行 y 虽固定但字号 = 正文 → 被此条排除）
    返回各条固定线的 y0 中位数列表，无可靠线为空列表。
    """
    n = doc.page_count
    step = max(1, n // sample)
    tops, bots = {}, {}   # 3pt 桶 key -> [(y0, 行字号中位数), ...]
    sampled = 0
    for pno in range(0, n, step):
        page = doc[pno]
        h = page.rect.height
        rows = clean_rows(page)
        for r in [r for r in rows if r[0].y0 < h * band][:4]:
            tops.setdefault(round(r[0].y0 / 3.0), []).append(
                (r[0].y0, median(s.size for s in r)))
        for r in [r for r in rows if r[-1].y1 > h * (1 - band)][-4:]:
            bots.setdefault(round(r[0].y0 / 3.0), []).append(
                (r[0].y0, median(s.size for s in r)))
        sampled += 1
    if not sampled:
        return [], []
    need = max(3, int(sampled * 0.5))

    def _lines(buckets):
        ys = []
        for items in buckets.values():
            if len(items) < need:
                continue
            if median(sz for _, sz in items) > body_size * 0.98:
                continue
            ys.append(median(y for y, _ in items))
        return sorted(ys)

    return _lines(tops), _lines(bots)


def drop_running_heads(rows, headers, footers, page_height=None,
                       band_top=None, band_bot=None):
    """剔除页眉/页脚行（仅限页首/页尾边带，正文首行不误伤）：

    1) 跨页重复黑名单：带内首/末行**连续**剔除（支持两行页眉：书名 + 章名）
    2) 位置型固定线：y 落在检测线 ±4pt 内（每章不同的章名页眉，文本抓不到时兜底）
    3) 装饰性页码：带内 `· 12 ·` / `Page 3 of 60` 等（黑名单采样不足时兜底）
    band_top / band_bot 传 detect_band_lines() 返回的 y 线列表。
    """
    if not rows:
        return rows
    out = list(rows)
    h = page_height or 0
    # 1) 黑名单：从首行 / 末行起连续剔除带内命中行
    while out:
        if h and out[0][0].y0 >= h * 0.15:
            break
        if norm_key(row_text(out[0])) not in headers:
            break
        out.pop(0)
    while out:
        if h and out[-1][0].y0 <= h * 0.85:
            break
        if norm_key(row_text(out[-1])) not in footers:
            break
        out.pop()
    # 2) 位置型固定线
    for line in (band_top or []):
        while out and abs(out[0][0].y0 - line) <= 4.0:
            out.pop(0)
    for line in (band_bot or []):
        while out and abs(out[-1][0].y0 - line) <= 4.0:
            out.pop()
    # 3) 装饰性页码行（行短才删，防误伤正文）
    if out and (not h or out[0][0].y0 < h * 0.15):
        t = row_text(out[0])
        if len(t) <= 40 and DECOR_PAGE_RE.match(t):
            out.pop(0)
    if out and (not h or out[-1][0].y0 > h * 0.85):
        t = row_text(out[-1])
        if len(t) <= 40 and DECOR_PAGE_RE.match(t):
            out.pop()
    return out


def content_vband(page, rows, pad=6):
    """内容区纵向范围（去掉页眉/页脚空白带），用于整页渲染裁剪"""
    if not rows:
        return 0, page.rect.height
    # 用所有 span 的极值：行内字号不同时 r[0]/r[-1] 未必是最上/最下
    y0 = max(0, min(s.y0 for r in rows for s in r) - pad)
    y1 = min(page.rect.height, max(s.y1 for r in rows for s in r) + pad)
    return y0, y1


def render_page_png(page, path, rows=None, dpi=150):
    """整页渲染 PNG（裁掉页眉/页脚空白带）"""
    import fitz
    y0, y1 = content_vband(page, rows) if rows else (0, page.rect.height)
    clip = fitz.Rect(0, y0, page.rect.width, y1)
    pix = page.get_pixmap(dpi=dpi, clip=clip)
    pix.save(str(path))
    return str(path)


# ============================================================
# 章节定位（优先目录页）
# ============================================================

def _norm_title(text):
    return re.sub(r'[^a-z0-9]', '', (text or '').lower())


def find_toc_page(doc, max_scan=12):
    """在前 max_scan 页中找目录页 → (page_index, items)"""
    for pno in range(min(max_scan, doc.page_count)):
        rows = clean_rows(doc[pno])
        items = toc_items(rows)
        if len(items) >= 5:
            return pno, items
    return None, []


def locate_chapters(doc, items, start_after=0):
    """按目录条目顺序在 PDF 中定位章节起始页。

    返回 [(page_index, title)]；匹配失败的条目跳过。
    """
    results = []
    cursor = max(0, start_after + 1)
    for it in items:
        key = _norm_title(it['title'])
        if len(key) < 4:
            continue
        probe = key[:48]
        for pno in range(cursor, doc.page_count):
            text = _norm_title(doc[pno].get_text('text'))
            if probe and probe in text:
                results.append((pno, it['title']))
                cursor = pno
                break
    return results


def find_title_rows(rows, body_size, delta=1.5):
    """正文页内的标题行（加粗或字号明显大于正文的短行）→ [(row_index, level, text)]"""
    out = []
    for i, r in enumerate(rows):
        text = row_text(r)
        if not text or len(text) > 90:
            continue
        size = max(s.size for s in r)
        bold = all(s.bold for s in r)
        centered = abs(sum(s.xc for s in r) / len(r) - r[0].x0 * 0) > 0  # 占位，调用方传宽度
        if bold and size >= body_size + delta:
            out.append((i, 2, text))
        elif bold and len(text) <= 60:
            out.append((i, 3, text))
        elif size >= body_size + 3 and len(text) <= 90:
            out.append((i, 2, text))
        _ = centered
    return out
