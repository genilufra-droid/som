#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Serveri OCR i SOM-it — Vercel (Flask).
Rrugët:
  POST /api/ocr?kind=purchase|fuel  -> OCR real (RapidOCR) + parser i strukturuar
  POST /api/report/pdf              -> gjeneron raportin PDF (reportlab)
"""
import json
import base64
import traceback

from flask import Flask, request, jsonify, Response

from rapidocr_onnxruntime import RapidOCR
from ocr_engine import parse as parse_receipt
from python_pdf import build_pdf

app = Flask(__name__)

_ocr = None


def get_ocr():
    """Motori ngarkohet një herë dhe ripërdoret në kontenier të ngrohtë."""
    global _ocr
    if _ocr is None:
        _ocr = RapidOCR()
    return _ocr


@app.after_request
def add_cors(resp):
    resp.headers['Access-Control-Allow-Origin'] = '*'
    resp.headers['Access-Control-Allow-Methods'] = 'GET, POST, OPTIONS'
    resp.headers['Access-Control-Allow-Headers'] = 'Content-Type'
    resp.headers['Cache-Control'] = 'no-store'
    return resp


def _json(obj, code=200):
    return Response(
        json.dumps(obj, ensure_ascii=False),
        status=code,
        mimetype='application/json; charset=utf-8',
    )


def _read_image():
    """Nxjerr imazhin nga multipart (FormData) ose JSON base64."""
    ctype = request.headers.get('Content-Type', '')
    if 'application/json' in ctype:
        payload = request.get_json(silent=True) or {}
        b64 = payload.get('image', '') or ''
        if ',' in b64:
            b64 = b64.split(',', 1)[1]
        return payload.get('kind'), (base64.b64decode(b64) if b64 else b'')
    f = request.files.get('image') or request.files.get('file')
    return None, (f.read() if f else b'')


@app.route('/', methods=['GET'])
def home():
    return _json({'service': 'SOM OCR', 'ok': True,
                  'routes': ['/api/ocr', '/api/report/pdf']})


def _rasterize(img):
    """Imazhi normal kthehet i tillë; PDF-ja renditet në faqe PNG (maks. 5)."""
    if not img.startswith(b'%PDF'):
        return [img]
    import io
    import pypdfium2 as pdfium
    doc = pdfium.PdfDocument(io.BytesIO(img))
    out = []
    for i in range(min(len(doc), 5)):
        buf = io.BytesIO()
        doc[i].render(scale=2.0).to_pil().save(buf, format='PNG')
        out.append(buf.getvalue())
    return out


def _pdf_text_lines(img):
    """PDF me tekst të brendshëm → rreshta (saktësi 100%); null nëse tekst i pamjaftueshëm."""
    import io
    import pypdfium2 as pdfium
    doc = pdfium.PdfDocument(io.BytesIO(img))
    parts = [doc[i].get_textpage().get_text_range() for i in range(min(len(doc), 5))]
    lns = [x.strip() for x in '\n'.join(parts).replace('\r', '\n').split('\n') if x.strip()]
    if len(' '.join(lns)) < 150:
        return None
    return [(x, 1.0, [[0, 0], [1, 0], [1, 1], [0, 1]]) for x in lns]


def _score(d):
    """Sa më shumë fusha të plota + bilanci totali = nëntotal + TVSH."""
    n = sum(1 for f in ('vendor', 'date', 'invoiceNo', 'total', 'subtotal', 'vat') if d.get(f))
    if d.get('items'):
        n += 1
    t, s, v = d.get('total'), d.get('subtotal'), d.get('vat')
    if t and s and v and abs(t - s - v) < 0.05:
        n += 2
    return n


@app.route('/api/ocr', methods=['POST', 'OPTIONS'])
def ocr():
    if request.method == 'OPTIONS':
        return ('', 204)
    try:
        kind_q = request.args.get('kind', 'purchase')
        kind, img = _read_image()
        kind = kind or kind_q
        if not img:
            return _json({'ok': False, 'error': 'Nuk u gjet imazhi'}, 400)

        lines = []
        for page_img in _rasterize(img):
            result, _ = get_ocr()(page_img)
            lines.extend((t, float(s), b) for b, t, s in (result or []))
        data = parse_receipt(lines)
        # PDF me tekst të brendshëm: provo edhe atë dhe zgjidh leximin më të saktin
        if img.startswith(b'%PDF'):
            tlines = _pdf_text_lines(img)
            if tlines:
                d2 = parse_receipt(tlines)
                if _score(d2) > _score(data):
                    data = d2
        data['kind'] = kind
        data['ok'] = True
        return _json(data)

    except Exception as e:
        traceback.print_exc()
        return _json({'ok': False, 'error': str(e)}, 500)


@app.route('/api/report/pdf', methods=['POST', 'OPTIONS'])
def report_pdf():
    if request.method == 'OPTIONS':
        return ('', 204)
    try:
        ctx = request.get_json(silent=True) or {}
        pdf = build_pdf(ctx)
        name = ctx.get('file') or 'raport'
        name = ''.join(ch for ch in str(name)
                       if ch.isalnum() or ch in '-_ ').strip().replace(' ', '-') or 'raport'
        return Response(pdf, mimetype='application/pdf', headers={
            'Content-Disposition': f'attachment; filename="{name}.pdf"',
        })
    except Exception as e:
        traceback.print_exc()
        return _json({'ok': False, 'error': str(e)}, 500)


if __name__ == '__main__':
    app.run(host='0.0.0.0', port=8080)
