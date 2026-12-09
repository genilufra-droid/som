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
import os
import traceback
import urllib.request

from flask import Flask, request, jsonify, Response

from rapidocr_onnxruntime import RapidOCR
from ocr_engine import parse as parse_receipt, resplit as resplit_lines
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


# --- Kuptim inteligjent i faturave (Gemini) --------------------------------
# Aktivizohet VETËM kur leximi lokal nuk e kupton dokumentin (score < 8).
# Çelësi ruan si env var sekret në Vercel (GEMINI_API_KEY), kurrë në kod.
AI_PROMPT = (
    "You are an expert invoice and receipt data extractor for an Albanian accounting app. "
    "Understand ANY document format, language (Albanian, English, Dutch, ...), layout, "
    "and writing — printed or handwritten. Identify the SEMANTIC columns even when headers "
    "are missing, abbreviated, or unconventional: the quantity column (sasi), the "
    "unit-of-measure column (njesia: cop, kg, g, ltri, ore, perdorim, muaj, ...), the "
    "unit-price column (cim per njesi), and the line-amount column. "
    "Return ONLY a JSON object with exactly these keys:\n"
    "{\n"
    ' "vendor": string|null,      // seller/shop/company; for a personal slip use the document title (e.g. "FLETE-DALJE")\n'
    ' "date": string|null,        // YYYY-MM-DD; 2-digit years: <70 -> 20xx, else 19xx\n'
    ' "invoiceNo": string|null,   // e.g. "3449/2026"\n'
    ' "nuis": string|null,        // NIPT/NUS tax id\n'
    ' "total": number|null,       // grand total incl. tax\n'
    ' "subtotal": number|null,    // total excl. tax\n'
    ' "vat": number|null,         // tax amount\n'
    ' "vat_rate": number|null,    // percent, e.g. 20\n'
    ' "liter": number|null,       // fuel liters if any\n'
    ' "pricePerL": number|null,   // fuel price per liter if any\n'
    ' "plate": string|null,       // vehicle plate if present\n'
    ' "items": [{"name": string, "qty": number|null, "unit": string|null, "price": number|null}]\n'
    "}\n"
    "Rules: never invent values that are absent (use null); numbers are JSON numbers "
    'with "." as decimal separator; item "price" is PER-UNIT price (if only a line total '
    "is shown and qty > 1, compute price = total / qty); qty = 1 when a single service/unit "
    "is implied but no quantity is printed; keep items in document order; raw JSON only, no markdown."
)


def _ai_f(v):
    """Kthen numër nga çdo formë (20, '20', '20%', '1.234,56'), ose None."""
    from ocr_engine import _num
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip().replace('%', '').replace(' ', '')
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        return _num(s)


def _ai_normalize(d):
    """JSON-i i Gemini -> i njëjti strukturë si parse() lokalja."""
    if not isinstance(d, dict):
        return None
    out = {'vendor': None, 'date': None, 'total': None, 'subtotal': None, 'vat': None,
           'vat_rate': None, 'liter': None, 'pricePerL': None, 'plate': None,
           'invoiceNo': None, 'nuis': None, 'items': []}
    for k in ('vendor', 'date', 'invoiceNo', 'nuis', 'plate'):
        v = d.get(k)
        if v not in (None, ''):
            out[k] = str(v).strip()
    for k in ('total', 'subtotal', 'vat', 'vat_rate', 'liter', 'pricePerL'):
        out[k] = _ai_f(d.get(k))
    for it in (d.get('items') or []):
        if not isinstance(it, dict):
            continue
        nm = str(it.get('name') or '').strip()
        if not nm or len(nm) > 120:
            continue
        unit = it.get('unit')
        out['items'].append({
            'name': nm,
            'qty': _ai_f(it.get('qty')),
            'unit': str(unit).strip() if unit not in (None, '') else None,
            'price': _ai_f(it.get('price')),
        })
    out['items'] = out['items'][:20]
    return out


def _ai_parse(kind, text=None, images=None):
    """Thirrje Gemini për kuptim fature. Kthen dict ose None (dështim -> lokalja)."""
    key = (os.environ.get('GEMINI_API_KEY') or '').strip()
    if not key:
        return None
    model = (os.environ.get('GEMINI_MODEL') or 'gemini-2.5-flash').strip()
    hint = ('DOKUMENT: kupon karburanti (fuel receipt).' if kind == 'fuel'
            else 'DOKUMENT: fature blerjeje / kupon (invoice / purchase receipt).')
    parts = []
    if text:
        parts.append({'text': hint + '\n\nTEKSTI I DOKUMENTIT:\n' + text})
    else:
        for im in (images or [])[:3]:
            mime = 'image/png' if im.startswith(b'\x89PNG') else 'image/jpeg'
            parts.append({'inline_data': {'mime_type': mime,
                                          'data': base64.b64encode(im).decode('ascii')}})
        parts.append({'text': hint})
    if not parts:
        return None
    body = {
        'system_instruction': {'parts': [{'text': AI_PROMPT}]},
        'contents': [{'parts': parts}],
        'generationConfig': {'response_mime_type': 'application/json', 'temperature': 0},
    }
    url = ('https://generativelanguage.googleapis.com/v1beta/models/'
           + model + ':generateContent?key=' + key)
    req = urllib.request.Request(url, data=json.dumps(body).encode('utf-8'),
                                 headers={'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=40) as r:
            resp = json.loads(r.read().decode('utf-8'))
        txt = resp['candidates'][0]['content']['parts'][0]['text'].strip()
        if txt.startswith('```'):
            txt = txt.strip('`').split('\n', 1)[-1].rsplit('```', 1)[0].strip()
        return _ai_normalize(json.loads(txt))
    except Exception:
        traceback.print_exc()
        return None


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
        page_imgs = []
        for page_img in _rasterize(img):
            page_imgs.append(page_img)
            ocr = get_ocr()
            result, _ = ocr(page_img)
            page_lines = [(t, float(s), b) for b, t, s in (result or [])]
            lines.extend(resplit_lines(page_img, page_lines, ocr))
        data = parse_receipt(lines)
        ai_text, ai_imgs = None, None
        # PDF me tekst të brendshëm: provo edhe atë dhe zgjidh leximin më të saktin
        if img.startswith(b'%PDF'):
            tlines = _pdf_text_lines(img)
            if tlines:
                d2 = parse_receipt(tlines)
                if _score(d2) >= _score(data):   # teksti i PDF-it është i saktë: barazim → ai fiton
                    data = d2
                ai_text = '\n'.join(t for t, _, _ in tlines)
            else:
                ai_imgs = page_imgs
        else:
            ai_imgs = page_imgs
        # Kuptim inteligjent (Gemini): vetëm kur lokalja nuk e kupton dokumentin
        if _score(data) < 8:
            ai = _ai_parse(kind, text=ai_text, images=ai_imgs)
            if ai and _score(ai) > _score(data):
                ai['kind'] = kind
                ai['ai'] = True
                data = ai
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
