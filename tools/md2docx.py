"""Собирает docx в формате примера курса из простого markdown.

Использование: python md2docx.py input.md output.docx [ширины колонок через запятую, dxa]
Поддержка: '# ' (первый = Title, далее Heading 1), '## ' сразу после Title = Subtitle,
'- ' = список, '|' = таблица (на отдельной альбомной странице), остальное = абзац.
"""
import re
import sys

from docx import Document
from docx.enum.section import WD_ORIENT, WD_SECTION
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Pt, Twips, RGBColor

HEADER_FILL = "E1EAF3"
BORDER = "D9D9D9"


def set_cell_fill(cell, fill):
    shd = OxmlElement("w:shd")
    shd.set(qn("w:val"), "clear")
    shd.set(qn("w:fill"), fill)
    cell._tc.get_or_add_tcPr().append(shd)


def set_table_borders(table):
    tblPr = table._tbl.tblPr
    borders = OxmlElement("w:tblBorders")
    for side in ("top", "left", "bottom", "right", "insideH", "insideV"):
        el = OxmlElement(f"w:{side}")
        el.set(qn("w:val"), "single")
        el.set(qn("w:sz"), "5")
        el.set(qn("w:color"), BORDER)
        borders.append(el)
    tblPr.append(borders)
    layout = OxmlElement("w:tblLayout")
    layout.set(qn("w:type"), "fixed")
    tblPr.append(layout)


def row_flags(row, header=False):
    trPr = row._tr.get_or_add_trPr()
    trPr.append(OxmlElement("w:cantSplit"))
    if header:
        trPr.append(OxmlElement("w:tblHeader"))


def add_runs(par, text, size=None, bold=False):
    """Поддержка **жирного** внутри текста. Ссылки [текст](url) -> текст."""
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
    for i, part in enumerate(re.split(r"\*\*", text)):
        if not part:
            continue
        r = par.add_run(part)
        r.bold = bold or (i % 2 == 1)
        if size:
            r.font.size = Pt(size)


def new_section(doc, landscape):
    sec = doc.add_section(WD_SECTION.NEW_PAGE)
    if landscape:
        sec.orientation = WD_ORIENT.LANDSCAPE
        sec.page_width, sec.page_height = Twips(15840), Twips(12240)
        sec.left_margin = sec.right_margin = Twips(720)
        sec.top_margin, sec.bottom_margin = Twips(792), Twips(821)
    else:
        sec.orientation = WD_ORIENT.PORTRAIT
        sec.page_width, sec.page_height = Twips(12240), Twips(15840)
        sec.left_margin = sec.right_margin = Twips(1224)
        sec.top_margin, sec.bottom_margin = Twips(1037), Twips(1008)


def build_table(doc, rows, widths):
    ncol = len(rows[0])
    if not widths or len(widths) != ncol:
        widths = [14400 // ncol] * ncol
    t = doc.add_table(rows=0, cols=ncol)
    t.alignment = WD_TABLE_ALIGNMENT.CENTER
    t.autofit = False
    set_table_borders(t)
    for ri, cells in enumerate(rows):
        row = t.add_row()
        row_flags(row, header=ri == 0)
        for ci, text in enumerate(cells):
            c = row.cells[ci]
            c.width = Twips(widths[ci])
            p = c.paragraphs[0]
            p.paragraph_format.space_after = Pt(0)
            p.paragraph_format.line_spacing = 1.0
            if ri == 0:
                set_cell_fill(c, HEADER_FILL)
                p.alignment = WD_ALIGN_PARAGRAPH.CENTER
                add_runs(p, text, size=9, bold=True)
            else:
                add_runs(p, text, size=8.5, bold=(ci == 0))
    for ci, w in enumerate(widths):
        t.columns[ci].width = Twips(w)


def split_row(line):
    return [c.strip() for c in line.strip().strip("|").split("|")]


def main(src, dst, widths=None):
    doc = Document()
    st = doc.styles["Normal"]
    st.font.name = "Calibri"
    st.font.size = Pt(11)
    st.element.rPr.rFonts.set(qn("w:eastAsia"), "Calibri")
    for name in ("Title", "Subtitle", "Heading 1", "Heading 2"):
        s = doc.styles[name]
        s.font.name = "Calibri"
        s.element.rPr.rFonts.set(qn("w:ascii"), "Calibri")
        s.element.rPr.rFonts.set(qn("w:hAnsi"), "Calibri")
    doc.styles["Heading 1"].font.color.rgb = RGBColor(0x1F, 0x3A, 0x5F)
    sec = doc.sections[0]
    sec.page_width, sec.page_height = Twips(12240), Twips(15840)
    sec.left_margin = sec.right_margin = Twips(1224)

    lines = open(src, encoding="utf-8").read().splitlines()
    seen_title = False
    after_title = False
    i = 0
    while i < len(lines):
        line = lines[i]
        if line.startswith("|"):
            block = []
            while i < len(lines) and lines[i].startswith("|"):
                if not re.match(r"^\|\s*-", lines[i]):
                    block.append(split_row(lines[i]))
                i += 1
            if len(block[0]) <= 4:
                # маленькая таблица остаётся на книжной странице
                n = len(block[0])
                small = [9792 // n] * n
                if n == 3:
                    small = [2600, 5192, 2000]
                build_table(doc, block, small)
                doc.add_paragraph()
            else:
                new_section(doc, landscape=True)
                build_table(doc, block, widths)
                new_section(doc, landscape=False)
            continue
        if line.startswith("## ") and after_title:
            doc.add_paragraph(line[3:], style="Subtitle")
        elif line.startswith("# "):
            if not seen_title:
                doc.add_paragraph(line[2:], style="Title")
                seen_title = True
                after_title = True
                i += 1
                continue
            doc.add_heading(line[2:], level=1)
        elif line.startswith("## "):
            doc.add_heading(line[3:], level=2)
        elif line.startswith("- "):
            add_runs(doc.add_paragraph(style="List Bullet"), line[2:])
        elif line.startswith("  - "):
            add_runs(doc.add_paragraph(style="List Bullet 2"), line[4:])
        elif line.startswith("  ") and line.strip():
            p = doc.add_paragraph(style="List Continue")
            add_runs(p, line.strip())
        elif line.strip():
            add_runs(doc.add_paragraph(), line)
        if line.strip():
            after_title = False
        i += 1
    doc.save(dst)


if __name__ == "__main__":
    w = [int(x) for x in sys.argv[3].split(",")] if len(sys.argv) > 3 else None
    main(sys.argv[1], sys.argv[2], w)
