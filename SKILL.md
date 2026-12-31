---
name: bookcraft
version: 1.6.6
display_name: "BookCraft 电子书双语翻译"
display_name_en: "BookCraft"
description_zh: "把英文 EPUB / Markdown / PDF 电子书一键翻译成中英对照或纯中文。不止逐段直译：先提取全书结构，用术语表统一人名译名，公式与表格原样保护；翻译前给出耗时与费用预估，确认后自动跑完全程不再打断。PDF 支持版面重建——正文按原书段落与标题层级重排翻译，数据表与图表页整页原图保真，目录重建为中文点线目录，扫描页自动识图翻译，译文排版与原书一致。"
description_en: "Translate English EPUB / Markdown / PDF ebooks into English-Chinese bilingual or Chinese-only, with the original layout preserved. Pre-flight time and cost estimates, unified glossary for names, formula and table protection; PDF layout reconstruction reflows body text and keeps data tables and figure pages as original images."
description: >-
  BookCraft 把英文 EPUB/Markdown/PDF 电子书翻译成中英对照或仅中文的 EPUB/Markdown。
  触发条件：用户说「翻译」「双语翻译」「中英对照」「translate」「翻译 EPUB / Markdown / PDF / 电子书」，
  或提供 EPUB/Markdown/PDF 文件要求翻译成中文。
---

# BookCraft 电子书双语翻译

BookCraft 把英文电子书翻译成中文——不止逐段直译，而是先提取全书结构与术语表，
统一人名译名、保护公式与表格，翻译前预估耗时与费用，确认后自动跑完全程，
译文排版与原书一致。

## 能力速览

- EPUB / Markdown / PDF 三种输入（PDF 含文本型与图片型/扫描版）
- 中英对照 或 仅中文 两种输出
- **翻译前预检**：时间 / token 消耗 / 输出文件预估，一次确认后自动跑完
- 表格逐格翻译（Markdown / EPUB；PDF 数据行保留原文、表头翻译）
- 数学公式一律原样保留，译文中的公式与原文完全一致
- 扫描页识图翻译（需模型视觉能力，预检时自动判断）
- 术语表统一全书人名译名（支持手动术语表）
- 数据表行、电话、地址自动保留原文，防数字误译

## 支持的文件类型

| 类型 | 扩展名 | 输出 |
|------|--------|------|
| EPUB | `.epub` | 中英对照 EPUB（双语 CSS 样式）/ 仅中文 EPUB |
| Markdown | `.md` `.markdown` | 中英对照 Markdown（中文用 `>` 引用块标注，表格附中文表副本）/ 仅中文 Markdown；**支持表格逐格翻译与公式保护** |
| PDF | `.pdf` | 仅中文或中英对照 EPUB + Markdown 备份；公式行自动原样保留 |

**PDF 按页面类型分治处理**，译文版式与原书一致：

| 页面类型 | 处理 |
|---------|------|
| 正文页 | 恢复段落/标题层级、粗体、居中后重排翻译 |
| 数据表 | **整页原图保真**（默认）；页面上的脚注/说明文字仍翻译 |
| 图表页 | 图表、地图、复杂表、封面 → **整页渲染保真**；脚注/说明文字仍翻译 |
| 目录页 | 结构化目录：**仅中文标题 + 点线 + 原书页码**；同页正文一并保留 |
| 扫描页 | 截图识图翻译，「译文在前 + 原图附后」 |

同时自动剔除页眉、页脚、页码与排版系统元数据，译文不再夹杂杂质；
图片型 PDF（扫描页占比高）走整本识图翻译，是否可译取决于模型视觉能力——预检时自动判断。

## 翻译类型

| 类型 | 说明 |
|------|------|
| `bilingual` | 中英对照（默认，标题保留英文并在其后附中文） |
| `chinese_only` | 仅中文（正文与标题均只保留中文，EPUB 标题标签保留以沿用原书样式） |

## 手动术语表（可选）

当用户要求"补充术语"、"修正译名"、"加个术语表"时：

1. 创建或编辑 `~/.bookcraft/glossary.json`：
   ```json
   {
     "Elizabeth": "伊丽莎白",
     "William": "威廉"
   }
   ```
2. 翻译时会自动读取该文件，且**优先于自动生成的术语表**使用
3. 用于固定人名/地名/机构名等专有名词的译名，保证全书一致

## 使用示例

| 用户说 | 行为 |
|--------|------|
| "翻译 book.epub" | 执行翻译工作流 |
| "把这个 Markdown 翻译成中文" | 翻译 Markdown |
| "翻译 book.epub，只要中文" | 使用 chinese_only 类型 |

## 依赖检查

首次使用时，检查 Python 依赖是否安装：

```bash
python3 -c "from bs4 import BeautifulSoup; import lxml; print('OK')"
```

如果缺少依赖，提示用户安装：
```bash
pip3 install beautifulsoup4 lxml
```

Markdown 翻译可选安装 `mistune`（未安装时使用内置简易解析器）：
```bash
pip3 install mistune
```

**PDF 翻译额外依赖**（仅处理 .pdf 输入时需要）：
```bash
python3 -c "import fitz; import ebooklib; print('PDF OK')"
```
缺失时：`pip3 install pymupdf ebooklib`

## 边界

- 只翻译英文到中文，不支持其他语言对
- 处理 EPUB、Markdown、PDF 三种格式
- PDF：文本型按页面类型分治（正文重排翻译 / 数据表与图表页保真）；图片型（扫描版）走整本识图翻译，
  **需当前模型具备视觉能力**（预检时自动探测）；无视觉时可跳过扫描页只译文本
  （扫描块保留原图，不丢内容）或建议用户换多模态模型
- 扫描页识图翻译是模型多模态能力，不是 OCR 流水线；无视觉模型自动降级并告知
- 不做网页抓取翻译
- 翻译质量取决于模型能力，不提供人工审校

## Agent 执行指引

收到翻译任务后，**完整执行指令见 `references/workflow.md`**（提取 → 预检确认 →
术语表 → 分批翻译 → 组装 → 校验报告全流程，含章节检测参数、翻译 Prompt、
质量校验规则），执行前通读该文件并严格按步骤执行。
