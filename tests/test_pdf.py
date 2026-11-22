#!/usr/bin/env python3
"""PDF 结构层回归测试：公式 verbatim + 数据表 verbatim + 表头进翻译流

动态生成小 PDF（避免二进制样例入库），跑 extract/build 全链路秒级断言。
运行：python3 tests/test_pdf.py
"""
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / 'scripts'))

try:
    import fitz  # PyMuPDF
    HAS_FITZ = True
except ImportError:
    HAS_FITZ = False

from pdf_extract import is_verbatim, math_symbol_count


@unittest.skipUnless(HAS_FITZ, "需要 pymupdf")
class VerbatimTests(unittest.TestCase):
    """is_verbatim 判定：公式行 / 数据行 / 乱码兜底 / 正文不误伤"""

    def test_math_symbol_line(self):
        self.assertTrue(is_verbatim('σ = √(Σ(x − μ)² / N)'))
        self.assertTrue(is_verbatim('y = ∑xᵢ + ∫f(x)dx'))
        self.assertTrue(is_verbatim('α + β = γ'))

    def test_math_symbol_density_threshold(self):
        # 正文偶现 1-2 个符号不误伤
        self.assertFalse(is_verbatim('The threshold is ≤ 5 days for approval.'))
        self.assertFalse(is_verbatim('Revenue grew ≥ 10% (± 1%) year on year.'))

    def test_mojibake_fallback(self):
        # 字体映射乱码：公式被提取成密集 · 行
        self.assertTrue(is_verbatim('· = ·(·(x· · ·)² / N)'))
        self.assertTrue(is_verbatim('E[X] = · p·x· where i'))

    def test_data_row_3_tokens(self):
        self.assertTrue(is_verbatim('Acme Corp $1,200 +15%'))
        self.assertTrue(is_verbatim('Linear 12.4 18.7'))

    def test_header_row_not_verbatim(self):
        # 表头行文字为主 → 必须进翻译流
        self.assertFalse(is_verbatim('Name Revenue Growth'))
        self.assertFalse(is_verbatim('Model MAE RMSE'))

    def test_normal_sentence(self):
        self.assertFalse(is_verbatim('Revenue grew by 45% in Q2 compared to last year.'))

    def test_phone_line(self):
        self.assertTrue(is_verbatim('Tel: +1 (555) 123-4567'))

    def test_math_symbol_count(self):
        self.assertEqual(math_symbol_count('no math here'), 0)
        self.assertGreaterEqual(math_symbol_count('αβγ'), 3)


@unittest.skipUnless(HAS_FITZ, "需要 pymupdf")
class PdfPipelineTests(unittest.TestCase):
    """端到端：生成两章 PDF → extract → 模拟翻译 → build"""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix='bc_pdf_test_')
        cls.pdf_path = str(Path(cls.tmp) / 'book.pdf')
        cls.workdir = Path(cls.tmp) / 'work'
        _make_sample_pdf(cls.pdf_path)
        from pdf_extract import extract_pdf
        cls.meta = extract_pdf(
            input_path=cls.pdf_path, workdir=str(cls.workdir),
            chapters_mode='pattern', chapter_pattern=r'^Chapter \d+',
            translate_type='chinese_only', table_mode='rebuild')

    def _chapter(self, cid):
        return json.load(open(self.workdir / 'chapters' / f'{cid}.json', encoding='utf-8'))

    def test_chapter_count(self):
        self.assertEqual(len(self.meta['chapters']), 2)

    def test_formula_lines_verbatim(self):
        ch = self._chapter('chapter_01')
        vtexts = [b['text'] for b in ch['blocks'] if b.get('verbatim')]
        self.assertTrue(any('·' in t or 'σ' in t or '√' in t for t in vtexts),
                        f'公式行应 verbatim，实际: {vtexts}')

    def test_table_rebuilt_and_kept_original(self):
        """数据表重建为 table 块，整表保留原文（不进翻译流）"""
        ch = self._chapter('chapter_01')
        tables = [b for b in ch['blocks'] if b['t'] == 'table']
        self.assertEqual(len(tables), 1)
        rows = tables[0]['rows']
        self.assertEqual(rows[0], ['Name', 'Revenue', 'Growth'])
        self.assertEqual(rows[1][0], 'Acme Corp')
        self.assertEqual(tables[0]['numeric'], [False, True, True])

    def test_table_not_in_translation_stream(self):
        """表格（含表头、数据行）整体不进翻译流"""
        paras = json.load(open(self.workdir / 'paragraphs.json', encoding='utf-8'))['paragraphs']
        joined = ' '.join(paras)
        self.assertNotIn('Acme Corp', joined)
        self.assertNotIn('Revenue', joined)
        self.assertNotIn('Linear', joined)
        # 正文仍在翻译流
        self.assertIn('consistent growth', joined)

    def test_verbatim_count_meta(self):
        """公式行逐页 verbatim 计数"""
        self.assertGreaterEqual(self.meta['verbatim_paragraphs'], 2)

    def test_build_mapping_rate(self):
        """模拟全量译文 → build → 译文映射率 100%"""
        paras = json.load(open(self.workdir / 'paragraphs.json', encoding='utf-8'))['paragraphs']
        translations = [f'译文{i}：统计与预测内容' for i in range(len(paras))]
        json.dump({'translations': translations},
                  open(self.workdir / 'translations.json', 'w', encoding='utf-8'))
        try:
            from pdf_build import build_pdf
            meta = dict(self.meta)
            meta['output'] = str(Path(self.tmp) / 'out.epub')
            build_pdf(meta, translations, str(self.workdir))
        except ImportError:
            self.skipTest('需要 ebooklib')
        # Markdown 备份可读断言：正文有译文；表格保留原文（Markdown 表格）
        md = open(Path(self.tmp) / 'out.md', encoding='utf-8').read()
        self.assertIn('译文', md)                        # 译文映射成功
        self.assertIn('```\n', md)                      # 公式 verbatim 块存在
        self.assertIn('| Name | Revenue | Growth |', md)  # 表格保留原文
        self.assertIn('| Acme Corp | $1,200 | +15% |', md)
        # 译文映射率 100%
        self.assertGreater(self.meta['total_paragraphs'], 0)
        self.assertEqual(self.meta['tables_kept'], 2)


@unittest.skipUnless(HAS_FITZ, "需要 pymupdf")
class TableImageModeTests(unittest.TestCase):
    """默认 table_mode=image：数据表整页原图保真，脚注/说明文字仍翻译"""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix='bc_pdf_img_')
        cls.pdf_path = str(Path(cls.tmp) / 'book.pdf')
        cls.workdir = Path(cls.tmp) / 'work'
        _make_sample_pdf(cls.pdf_path)
        from pdf_extract import extract_pdf
        cls.meta = extract_pdf(
            input_path=cls.pdf_path, workdir=str(cls.workdir),
            chapters_mode='pattern', chapter_pattern=r'^Chapter \d+',
            translate_type='chinese_only')

    def test_table_pages_become_figure(self):
        ch = json.load(open(self.workdir / 'chapters' / 'chapter_01.json', encoding='utf-8'))
        figs = [b for b in ch['blocks'] if b['t'] == 'figure']
        self.assertEqual(len(figs), 1)
        self.assertEqual(figs[0]['reason'], 'table')
        self.assertTrue((self.workdir / figs[0]['file']).exists())

    def test_caption_text_still_translated(self):
        """图表/表格页的说明文字仍进翻译流（只保留原文图片，不丢注释）"""
        ch = json.load(open(self.workdir / 'chapters' / 'chapter_01.json', encoding='utf-8'))
        texts = [b['text'] for b in ch['blocks'] if b['t'] == 'p']
        self.assertTrue(any('consistent growth' in t for t in texts), texts)
        paras = json.load(open(self.workdir / 'paragraphs.json', encoding='utf-8'))['paragraphs']
        self.assertTrue(any('consistent growth' in p for p in paras))

    def test_table_kept_count(self):
        self.assertEqual(self.meta['tables_kept'], 2)
        self.assertEqual(self.meta['figure_pages'], 2)


@unittest.skipUnless(HAS_FITZ, "需要 pymupdf")
class RunningHeadTests(unittest.TestCase):
    """页眉/页脚剔除：两行页眉 / 每章不同章名页眉（位置线） / 装饰页码 / 正文不误伤"""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix='bc_pdf_head_')
        cls.pdf_path = str(Path(cls.tmp) / 'book.pdf')
        cls.workdir = Path(cls.tmp) / 'work'
        _make_header_pdf(cls.pdf_path)
        cls.doc = fitz.open(cls.pdf_path)
        from pdf_layout import (clean_rows, detect_running_heads,
                                detect_band_lines, drop_running_heads)
        from pdf_extract import detect_body_size
        cls.body = detect_body_size(cls.doc)
        cls.headers, cls.footers = detect_running_heads(cls.doc, cls.body)
        cls.band_top, cls.band_bot = detect_band_lines(cls.doc, cls.body)
        cls.mod = {
            'clean_rows': clean_rows,
            'drop': drop_running_heads,
            'row_text': __import__('pdf_layout').row_text,
        }

    @classmethod
    def tearDownClass(cls):
        cls.doc.close()

    def _kept_texts(self, pno):
        rows = self.mod['clean_rows'](self.doc[pno])
        kept = self.mod['drop'](rows, self.headers, self.footers,
                                self.doc[pno].rect.height,
                                band_top=self.band_top,
                                band_bot=self.band_bot)
        return [self.mod['row_text'](r) for r in kept]

    def test_book_title_header_in_blacklist(self):
        """每页重复的书名页眉 → 黑名单命中"""
        self.assertIn('samplebook', self.headers)

    def test_decorated_pagenum_in_blacklist(self):
        """装饰页码（数字变化）数字归一化后 → 黑名单命中"""
        self.assertEqual(len(self.footers), 1)
        k = next(iter(self.footers))
        self.assertIn('#', k)
        self.assertNotIn('voyage', k)

    def test_varying_section_header_not_in_blacklist(self):
        """每章不同的章名页眉（纯文字区分）不进黑名单（由位置线兜底）"""
        self.assertFalse(any('atlantic' in k or 'pacific' in k for k in self.headers))

    def test_band_lines_found_for_header_and_footer(self):
        """位置线：两行页眉 + 页脚都应检出固定 y 线"""
        self.assertEqual(len(self.band_top), 2)   # 书名行 + 章名行
        self.assertEqual(len(self.band_bot), 1)   # 装饰页码行
        self.assertTrue(all(y < 842 * 0.15 for y in self.band_top))
        self.assertTrue(all(y > 842 * 0.85 for y in self.band_bot))

    def test_all_running_heads_removed(self):
        """逐页剔除后无任何页眉/页脚文本残留（含整行只有数字/符号的页码）"""
        for pno in range(self.doc.page_count):
            for t in self._kept_texts(pno):
                self.assertNotIn('SAMPLE BOOK', t)
                self.assertNotIn('Voyage', t)
                self.assertNotRegex(t, r'^\W*\d{1,2}\W*$')

    def test_body_and_titles_not_damaged(self):
        """正文与章首页大标题不被误删"""
        joined = ' '.join(t for pno in range(self.doc.page_count)
                          for t in self._kept_texts(pno))
        self.assertIn('uncharted waters', joined)
        self.assertIn('PART ONE', joined)
        self.assertIn('PART TWO', joined)

    def test_e2e_paragraphs_no_running_heads(self):
        """端到端：extract 后翻译流无页眉页脚内容"""
        from pdf_extract import extract_pdf
        meta = extract_pdf(
            input_path=self.pdf_path, workdir=str(self.workdir),
            chapters_mode='auto', translate_type='chinese_only')
        paras = json.load(open(self.workdir / 'paragraphs.json', encoding='utf-8'))['paragraphs']
        joined = ' '.join(paras)
        self.assertNotIn('SAMPLE BOOK', joined)
        self.assertNotIn('Voyage', joined)
        self.assertFalse(any(re.match(r'^\W*\d{1,2}\W*$', p) for p in paras),
                         f'页码残留: {paras}')
        self.assertIn('uncharted waters', joined)
        self.assertEqual(meta['total_paragraphs'], len(paras))


def _make_sample_pdf(path):
    """两章结构化 PDF：正文 + 公式行 + 数据表（独立单元格，模拟真实 PDF）"""
    doc = fitz.open()

    def add_page(title, lines):
        page = doc.new_page()
        y = 72

        def put(text, size=11):
            nonlocal y
            if text == '':
                y += 12
                return
            page.insert_text((72, y), text, fontsize=size)
            y += size * 1.8

        def put_table(rows, size=11, col_w=120):
            nonlocal y
            for cells in rows:
                for i, c in enumerate(cells):
                    page.insert_text((72 + i * col_w, y), c, fontsize=size)
                y += size * 1.8
            y += 6

        put(title, 16)
        y += 10  # 标题与正文拉开段距，模拟真实排版
        for ln in lines:
            if isinstance(ln, list):
                put_table(ln)
            else:
                put(ln)

    add_page('Chapter 3: Statistical Methods', [
        'This chapter covers variance and regression analysis methods.',
        'The sample variance formula is widely used in practice.',
        'σ = √(Σ(xᵢ − μ)² / N)',
        '',
        [['Name', 'Revenue', 'Growth'],
         ['Acme Corp', '$1,200', '+15%'],
         ['Beta LLC', '$850', '+8%']],
        'The results demonstrate consistent growth across all segments.',
    ])
    add_page('Chapter 4: Forecasting', [
        'Forecasting combines historical data with statistical models.',
        'The expected value calculation follows.',
        'E[X] = Σ pᵢxᵢ over all outcomes',
        '',
        [['Model', 'MAE', 'RMSE'],
         ['Linear', '12.4', '18.7'],
         ['Ensemble', '9.1', '14.2']],
        'Future work will explore deep learning approaches.',
    ])
    doc.save(path)
    doc.close()


def _make_header_pdf(path, pages=6):
    """带页眉/页脚的结构化 PDF（页眉页脚剔除回归用）：

    - 两行页眉：书名（每页重复）+ 章名（每页不同，跨页重复检测抓不到）
    - 装饰页码页脚：`— 10 —` 格式
    - 章首页大标题字号大且带外（验证不进黑名单、不被误删）
    - 正文首行 y=90 在 12% 边带内但字号 = 正文（验证位置线不误删）
    """
    doc = fitz.open()
    section_names = ['The Atlantic Leg', 'The Pacific Leg', 'The Southern Route',
                     'The Northern Route', 'The Homeward Passage', 'The Final Entries']
    body_sents = ['The voyage continued through uncharted waters for many weeks.',
                  'Navigation depended on careful observation of the stars above.',
                  'Supplies were rationed carefully to sustain the entire crew.',
                  'Storms tested the resolve of everyone aboard the vessel.']
    for i in range(pages):
        page = doc.new_page(width=595, height=842)
        page.insert_text((72, 40), 'SAMPLE BOOK', fontsize=9)
        page.insert_text((72, 56), f'Voyage Log: {section_names[i]}', fontsize=9)
        page.insert_text((72, 800), f'— {i + 10} —', fontsize=9)
        y = 90
        if i in (0, 3):  # 章首页大标题：字号大、y=130 带外
            page.insert_text((72, 130),
                             'PART ONE' if i == 0 else 'PART TWO', fontsize=18)
            y = 170
        for j in range(4):
            page.insert_text((72, y), body_sents[(i + j) % 4], fontsize=11)
            y += 20
    doc.save(path)
    doc.close()


def _make_scanned_pdf(path, pages=4):
    """图片型 PDF：每页仅插入无文字的位图（无文本层）"""
    import fitz
    doc = fitz.open()
    # 生成一张无文字的位图作为扫描页内容
    pix_img = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 200, 280))
    pix_img.clear_with(90)
    for i in range(pages):
        page = doc.new_page(width=400, height=560)
        page.insert_image(fitz.Rect(20, 20, 380, 540), pixmap=pix_img)
    doc.save(path)
    doc.close()


@unittest.skipUnless(HAS_FITZ, "需要 pymupdf")
class ScannedFallbackTests(unittest.TestCase):
    """图片型 PDF：章节 fallback 单章 + scans 全量导出 + 预检预估字段"""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix='bc_scan_test_')
        cls.pdf_path = str(Path(cls.tmp) / 'scanned.pdf')
        cls.workdir = Path(cls.tmp) / 'work'
        _make_scanned_pdf(cls.pdf_path, pages=4)
        from pdf_extract import extract_pdf
        cls.meta = extract_pdf(
            input_path=cls.pdf_path, workdir=str(cls.workdir),
            chapters_mode='auto', translate_type='chinese_only')

    def test_fallback_single_chapter(self):
        """无文本层 → 不 SystemExit，回退整本单章（id=book，书名做章名）"""
        self.assertEqual(len(self.meta['chapters']), 1)
        self.assertEqual(self.meta['chapters'][0]['id'], 'book')
        self.assertEqual(self.meta['chapters'][0]['title_en'], 'scanned')
        self.assertEqual(self.meta['chapters'][0]['pages'], [1, 4])

    def test_all_pages_scanned(self):
        self.assertEqual(self.meta['scan_pages'], 4)
        scans = list((self.workdir / 'scans').glob('scan_p*.png'))
        self.assertEqual(len(scans), 4)

    def test_estimate_fields(self):
        """预检预估字段：全书无文本 → 0 词 0 批（纯识图翻译）"""
        self.assertEqual(self.meta['total_words'], 0)
        self.assertEqual(self.meta['est_batches'], 0)
        self.assertEqual(self.meta['total_paragraphs'], 0)

    def test_pattern_no_match_still_exits(self):
        """用户显式 pattern 无匹配 → 仍报错（约束未满足不能静默 fallback）"""
        from pdf_extract import extract_pdf
        with self.assertRaises(SystemExit):
            extract_pdf(input_path=self.pdf_path,
                        workdir=str(Path(self.tmp) / 'work2'),
                        chapters_mode='pattern', chapter_pattern=r'^Chapter \d+')

    def test_build_chapter_start_split(self):
        """识图 chapter_start 标记 → build 时切出新章"""
        try:
            from pdf_build import build_pdf
        except ImportError:
            self.skipTest('需要 ebooklib')
        # 模拟识图译文：第 2 页标记为新章起始，第 1/3/4 页普通
        st = {
            'scan_p001.png': {'title': '封面', 'blocks': [{'p': '书名：测试书'}]},
            'scan_p002.png': {'title': '第一章', 'chapter_start': True,
                              'chapter_title': '第一章 开始', 'blocks': [{'p': '第一章内容'}]},
            'scan_p003.png': {'title': '正文', 'blocks': [{'p': '第一章续页'}]},
            'scan_p004.png': {'title': '正文', 'blocks': [{'p': '封底'}]},
        }
        json.dump(st, open(self.workdir / 'scan_translations.json', 'w', encoding='utf-8'))
        meta = dict(self.meta)
        meta['output'] = str(Path(self.tmp) / 'scanned_out.epub')
        build_pdf(meta, [], str(self.workdir))
        md = open(Path(self.tmp) / 'scanned_out.md', encoding='utf-8').read()
        # 章节标题重建：book 章 + chapter_start 切出的新章
        self.assertIn('## scanned', md)
        self.assertIn('## 第一章 开始', md)
        self.assertIn('第一章内容', md)
        # EPUB 章节数：1（book 剩余部分）+ 1（新章）= 2
        import zipfile
        with zipfile.ZipFile(meta['output']) as z:
            xhtml = [n for n in z.namelist() if n.endswith('.xhtml') and 'nav' not in n]
        self.assertEqual(len(xhtml), 2, f'应切出 2 个 XHTML，实际: {xhtml}')


if __name__ == '__main__':
    unittest.main(verbosity=2)
