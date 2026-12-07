#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
python_pdf.py — Gjeneron raport PDF (A4) identik me pamjen e shtypit.
Hyrje: të njëjtin JSON që dërgon report_lib.js
"""
import io
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape as LS
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import (BaseDocTemplate, Frame, PageTemplate, Paragraph,
                                Spacer, Table, TableStyle, KeepTogether)

FONT = 'Helvetica'
FONT_B = 'Helvetica-Bold'
try:
    pdfmetrics.registerFont(TTFont('DejaVu', '/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf'))
    pdfmetrics.registerFont(TTFont('DejaVu-Bold', '/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf'))
    pdfmetrics.registerFontFamily('DejaVu', normal='DejaVu', bold='DejaVu-Bold')
    FONT, FONT_B = 'DejaVu', 'DejaVu-Bold'
except Exception:
    pass

INK = colors.HexColor('#1b2432')
MUTED = colors.HexColor('#667085')
LINE = colors.HexColor('#e4e9f2')
BLUE = colors.HexColor('#2b62d9')
TAGS = {
    'red':    ('#fdecec', '#c92a2a'),
    'green':  ('#e6f6ee', '#1d7a4c'),
    'amber':  ('#fff3d6', '#9a6a00'),
    'blue':   ('#eef2ff', '#2b62d9'),
    'gray':   ('#eef1f6', '#475467'),
    'purple': ('#f3e8ff', '#7c3aed'),
}


def esc(s):
    return (str(s if s is not None else '')
            .replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;'))


def norm(c):
    if c is None:
        return {'v': '', 't': 'str'}
    if not isinstance(c, dict):
        s = str(c)
        for tag in TAGS:
            pref = '[' + tag + ']'
            if s.startswith(pref):
                return {'v': s[len(pref):], 'tag': tag}
        if s.startswith('[strong]'):
            return {'v': s[len('[strong]'):], 'b': True}
        return {'v': s, 't': 'str'}
    return c


ST = {
    'h2': ParagraphStyle('h2', fontName=FONT_B, fontSize=8.5, leading=11, textColor=INK,
                         spaceBefore=10, spaceAfter=5, tracking=0.6),
    'th': ParagraphStyle('th', fontName=FONT_B, fontSize=7, leading=9, textColor=colors.white),
    'td': ParagraphStyle('td', fontName=FONT, fontSize=7.6, leading=9.6, textColor=INK, splitLongWords=0),
    'tdm': ParagraphStyle('tdm', fontName=FONT, fontSize=6.8, leading=9, textColor=MUTED),
    'foot': ParagraphStyle('foot', fontName=FONT, fontSize=6.8, leading=9, textColor=MUTED),
    'body': ParagraphStyle('body', fontName=FONT, fontSize=8, leading=11.5, textColor=INK),
}


def cell_flow(c, col=None, bold=False):
    c = norm(c)
    align = (col or {}).get('align')
    ta = {'right': 2, 'center': 1}.get(align, 0)
    if c.get('tag'):
        bg, fg = TAGS.get(c['tag'], TAGS['gray'])
        st = ParagraphStyle('tg', fontName=FONT_B, fontSize=6.8, leading=9.2,
                            textColor=colors.HexColor(fg), backColor=colors.HexColor(bg),
                            borderPadding=(1.2, 3, 1.2, 3), alignment=ta, splitLongWords=0)
        return Paragraph(esc(c['v']), st)
    st = ParagraphStyle('c', parent=ST['td'], alignment=ta, splitLongWords=0,
                        fontName=(FONT_B if (c.get('b') or bold) else FONT),
                        textColor=(MUTED if c.get('muted') else INK))
    return Paragraph(esc(c['v']), st)


ST_LBL = ParagraphStyle('lbl', fontName=FONT, fontSize=5.6, leading=7.4, textColor=colors.HexColor('#8893a8'))
ST_VAL = ParagraphStyle('val', fontName=FONT_B, fontSize=7.6, leading=10, textColor=INK)


def build_meta(meta, avail_w=186 * mm):
    cells = []
    for k, v in meta:
        cells.append([Paragraph(esc(k).upper(), ST_LBL), Paragraph(esc(v), ST_VAL)])
    ncol = 4 if len(cells) <= 8 else 6
    while len(cells) % ncol:
        cells.append('')
    rows = [cells[i:i + ncol] for i in range(0, len(cells), ncol)]
    t = Table(rows, colWidths=[avail_w / float(ncol)] * ncol)
    t.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, -1), colors.HexColor('#f7f9fc')),
        ('BOX', (0, 0), (-1, -1), 0.5, LINE),
        ('ROUNDEDCORNERS', [6, 6, 6, 6]),
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('TOPPADDING', (0, 0), (-1, -1), 4),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 5),
        ('LEFTPADDING', (0, 0), (-1, -1), 6),
    ]))
    return t


def build_table(sec, avail):
    cols = sec.get('cols') or []
    n = max(len(cols), 1)
    # gjerësia e kolonave
    widths = []
    total_w = 0
    for cl in cols:
        w = cl.get('w')
        if w and str(w).endswith('%'):
            widths.append(float(str(w).rstrip('%')))
            total_w += float(str(w).rstrip('%'))
        else:
            widths.append(None)
    rest = max(100 - total_w, 10)
    unknown = sum(1 for w in widths if w is None) or 1
    widths = [(rest / unknown if w is None else w) for w in widths]
    ssum = sum(widths) or 1
    widths = [w * 100.0 / ssum for w in widths]        # gjithmonë saktësisht 100%
    cw = [avail * w / 100.0 for w in widths]

    head = [Paragraph(esc(cl.get('h', '')).upper(), ST['th']) for cl in cols]
    data = [head]
    for r in sec.get('rows') or []:
        data.append([cell_flow(r[i] if i < len(r) else '', cols[i] if i < len(cols) else None)
                     for i in range(n)])
    nbody = len(data) - 1
    if sec.get('total'):
        tot = sec['total']
        data.append([cell_flow(tot[i] if i < len(tot) else '', cols[i] if i < len(cols) else None, bold=True)
                     for i in range(n)])

    t = Table(data, colWidths=cw, repeatRows=1)
    style = [
        ('BACKGROUND', (0, 0), (-1, 0), INK),
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('TOPPADDING', (0, 0), (-1, -1), 3.6),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 3.6),
        ('LEFTPADDING', (0, 0), (-1, -1), 4),
        ('RIGHTPADDING', (0, 0), (-1, -1), 4),
        ('LINEBELOW', (0, 1), (-1, nbody), 0.4, colors.HexColor('#eceff5')),
    ]
    for i in range(1, nbody + 1):
        if i % 2 == 0:
            style.append(('BACKGROUND', (0, i), (-1, i), colors.HexColor('#fafbfd')))
    if sec.get('total'):
        last = len(data) - 1
        style += [('BACKGROUND', (0, last), (-1, last), colors.HexColor('#eef2ff')),
                  ('LINEABOVE', (0, last), (-1, last), 1, colors.HexColor('#c9d4ea'))]
    t.setStyle(TableStyle(style))
    return t


def build_pdf(ctx):
    """Kthen bytes të PDF-së."""
    buf = io.BytesIO()
    PW, PH = LS(A4) if ctx.get('landscape') else A4
    L = R = (10 * mm if ctx.get('landscape') else 11 * mm)
    avail = PW - L - R
    doc = BaseDocTemplate(buf, pagesize=(PW, PH), leftMargin=L, rightMargin=R,
                          topMargin=21 * mm, bottomMargin=16 * mm,
                          title=ctx.get('title', 'Raport'), author='SOM')
    frame = Frame(L, 16 * mm, avail, PH - 21 * mm - 16 * mm, id='f', showBoundary=0,
                  leftPadding=0, rightPadding=0, topPadding=0, bottomPadding=0)

    co = ctx.get('company') or {}
    title = ctx.get('title', '')

    def deco(canv, d):
        canv.saveState()
        # header
        canv.setFillColor(INK)
        canv.roundRect(L, PH - 13 * mm - 2 * mm, 11 * mm, 11 * mm, 2 * mm, stroke=0, fill=1)
        canv.setFillColor(colors.white)
        canv.setFont(FONT_B, 7.5)
        canv.drawCentredString(L + 5.5 * mm, PH - 13 * mm + 2 * mm, 'SOM')
        canv.setFillColor(INK)
        canv.setFont(FONT_B, 9)
        canv.drawString(L + 14 * mm, PH - 13 * mm + 6.4 * mm, co.get('name', 'SHA. Ndërtimi'))
        canv.setFont(FONT, 6.4)
        canv.setFillColor(MUTED)
        canv.drawString(L + 14 * mm, PH - 13 * mm + 3.6 * mm, f"NUI {co.get('nui','')} · {co.get('addr','')}")
        canv.drawString(L + 14 * mm, PH - 13 * mm + 1.4 * mm, 'Sistemi i Operacioneve — dokument i gjeneruar automatikisht')
        # titulli djathtas
        canv.setFont(FONT_B, 10)
        canv.setFillColor(INK)
        canv.drawRightString(PW - R, PH - 13 * mm + 6.4 * mm, title)
        canv.setFont(FONT, 6.4)
        canv.setFillColor(MUTED)
        canv.drawRightString(PW - R, PH - 13 * mm + 3.8 * mm, ctx.get('docId', ''))
        canv.setStrokeColor(INK)
        canv.setLineWidth(1)
        canv.line(L, PH - 13 * mm - 0.6 * mm, PW - R, PH - 13 * mm - 0.6 * mm)
        # footer
        canv.setStrokeColor(LINE)
        canv.setLineWidth(0.5)
        canv.line(L, 13 * mm, PW - R, 13 * mm)
        canv.setFont(FONT, 6.2)
        canv.setFillColor(MUTED)
        canv.drawString(L, 9.5 * mm, f"{co.get('name','')} · SOM v1.0 · {ctx.get('docId','')}")
        canv.drawRightString(PW - R, 9.5 * mm, f"Faqja {d.page}")
        canv.restoreState()

    doc.addPageTemplates([PageTemplate(id='main', frames=[frame], onPage=deco)])

    flow = []
    if ctx.get('subtitle'):
        flow.append(Paragraph(esc(ctx['subtitle']), ParagraphStyle('sub', fontName=FONT, fontSize=8.4,
                                                                   leading=11, textColor=colors.HexColor('#475467'))))
        flow.append(Spacer(1, 5))
    if ctx.get('meta'):
        flow.append(build_meta(ctx['meta'], avail))
        flow.append(Spacer(1, 6))

    for sec in ctx.get('sections') or []:
        t = sec.get('type')
        if t == 'kpi':
            items = sec.get('items') or []
            cells = []
            for k in items:
                col = {'red': '#c92a2a', 'green': '#1d7a4c', 'amber': '#9a6a00', 'blue': '#2b62d9'}.get(k.get('color'), INK)
                stv = ParagraphStyle('kv', fontName=FONT_B, fontSize=10.5, leading=13, textColor=colors.HexColor(col))
                stack = [Paragraph(esc(k.get('label', '')).upper(), ST_LBL), Paragraph(esc(k.get('value', '')), stv)]
                if k.get('sub'):
                    stack.append(Paragraph(esc(k['sub']), ParagraphStyle('ks', fontName=FONT, fontSize=5.8,
                                                                         leading=8, textColor=MUTED)))
                cells.append(stack)
            while len(cells) % 8:
                cells.append('')
            rows = [cells[i:i + 8] for i in range(0, len(cells), 8)]
            tb = Table(rows, colWidths=[avail / 8.0] * 8)
            tb.setStyle(TableStyle([
                ('BOX', (0, 0), (-1, -1), 0.5, LINE),
                ('INNERGRID', (0, 0), (-1, -1), 0.5, LINE),
                ('BACKGROUND', (0, 0), (-1, -1), colors.HexColor('#fbfcfe')),
                ('VALIGN', (0, 0), (-1, -1), 'TOP'),
                ('TOPPADDING', (0, 0), (-1, -1), 5),
                ('BOTTOMPADDING', (0, 0), (-1, -1), 5),
                ('LEFTPADDING', (0, 0), (-1, -1), 6),
            ]))
            flow.append(tb)
            flow.append(Spacer(1, 4))
        elif t == 'text':
            tb = Table([[Paragraph(esc(sec.get('text', '')).replace('\n', '<br/>'), ST['body'])]],
                       colWidths=[avail])
            tb.setStyle(TableStyle([
                ('BACKGROUND', (0, 0), (-1, -1), colors.HexColor('#f7f9fc')),
                ('LINEBEFORE', (0, 0), (0, -1), 2.5, BLUE),
                ('LEFTPADDING', (0, 0), (-1, -1), 8),
                ('TOPPADDING', (0, 0), (-1, -1), 6),
                ('BOTTOMPADDING', (0, 0), (-1, -1), 6),
            ]))
            flow.append(tb)
        elif t == 'notes':
            if sec.get('title'):
                flow.append(Paragraph(esc(sec['title']).upper(), ST['h2']))
            for i in sec['items']:
                txt = i.get('text') or ''
                if not txt and i.get('html'):
                    import re
                    txt = re.sub(r'<[^>]+>', '', i['html'])
                dotc = {'red': '#c92a2a', 'green': '#1d7a4c', 'amber': '#e0a800', 'blue': '#2b62d9'}.get(i.get('c'), '#98a2b3')
                flow.append(Paragraph(f'<font color="{dotc}">●</font>&nbsp;&nbsp;{txt}', ST['table_note'] if 'table_note' in ST else
                                      ParagraphStyle('nt', fontName=FONT, fontSize=7.6, leading=11, textColor=INK)))
        elif t == 'table':
            if sec.get('title'):
                flow.append(Paragraph(esc(sec['title']).upper(), ST['h2']))
            if not sec.get('rows'):
                box = Table([[Paragraph('Nuk ka të dhëna për këtë raport.',
                                        ParagraphStyle('e', fontName=FONT, fontSize=8, textColor=MUTED))]],
                            colWidths=[avail])
                box.setStyle(TableStyle([('BACKGROUND', (0, 0), (-1, -1), colors.HexColor('#f7f9fc')),
                                         ('BOX', (0, 0), (-1, -1), 0.5, LINE),
                                         ('TOPPADDING', (0, 0), (-1, -1), 10),
                                         ('BOTTOMPADDING', (0, 0), (-1, -1), 10)]))
                flow.append(box)
                continue
            flow.append(build_table(sec, avail))
            if sec.get('foot'):
                flow.append(Spacer(1, 2))
                flow.append(Paragraph(esc(sec['foot']), ST['foot']))
            flow.append(Spacer(1, 4))
        elif t == 'sign':
            flow.append(Spacer(1, 16))
            cw = avail / 2.0
            sm = ParagraphStyle('sm', fontName=FONT_B, fontSize=7.6, textColor=INK)
            sl = ParagraphStyle('sl', fontName=FONT, fontSize=6.4, textColor=MUTED)
            tb = Table([['', ''],
                        [Paragraph('_______________________', sl), Paragraph('_______________________', sl)],
                        [Paragraph(esc(sec.get('left', 'Bëri raportin')).upper(), sl),
                         Paragraph(esc(sec.get('right', 'Aprovoi')).upper(), sl)],
                        [Paragraph(esc(sec.get('leftName', '')), sm), Paragraph(esc(sec.get('rightName', '')), sm)]],
                       colWidths=[cw, cw])
            tb.setStyle(TableStyle([('VALIGN', (0, 0), (-1, -1), 'BOTTOM'),
                                    ('TOPPADDING', (0, 0), (-1, -1), 1),
                                    ('BOTTOMPADDING', (0, 0), (-1, -1), 1)]))
            flow.append(KeepTogether(tb))

    doc.build(flow)
    return buf.getvalue()


if __name__ == '__main__':
    import json, sys
    ctx = json.load(open(sys.argv[1], encoding='utf-8'))
    out = sys.argv[2] if len(sys.argv) > 2 else 'raport.pdf'
    open(out, 'wb').write(build_pdf(ctx))
    print('OK', out)
