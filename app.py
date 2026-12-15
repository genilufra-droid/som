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
import re
import difflib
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
    # Mbaj të njëjtin kufi praktik me ekstraktimin e shtresës së tekstit;
    # faturat me disa faqe nuk duhen prerë pas faqes së pestë.
    for i in range(min(len(doc), 8)):
        buf = io.BytesIO()
        doc[i].render(scale=2.0).to_pil().save(buf, format='PNG')
        out.append(buf.getvalue())
    return out


def _ocr_quality(lines):
    """Vlerëson një kalim OCR pa e futur ende në parser.

    Përdoret vetëm për të vendosur nëse duhet të provohet varianti i
    normalizuar; nuk zëvendëson confidence e fushave.
    """
    if not lines:
        return 0.0
    texts = [str(t or '').strip() for t, _, _ in lines if str(t or '').strip()]
    if not texts:
        return 0.0
    scores = [float(s) for _, s, _ in lines]
    chars = sum(len(t) for t in texts)
    useful = sum(1 for t in texts if re.search(r'[A-Za-zÀ-ÿ]', t))
    avg = sum(scores) / len(scores)
    return round(2.0 * avg + 0.018 * chars + 0.08 * useful + 0.04 * len(texts), 4)


def _preprocess_page(page_img):
    """Krijon një variant më të lexueshëm për skanime/foto të zbehta.

    Varianti ruan të njëjtën madhësi pikselësh, kështu që kutitë e OCR-it
    mbeten të vlefshme për resplit dhe për parser-in gjeometrik. Në rast
    gabimi kthehet None dhe përdoret imazhi origjinal.
    """
    try:
        import cv2
        import numpy as np
        raw = np.frombuffer(page_img, dtype=np.uint8)
        bgr = cv2.imdecode(raw, cv2.IMREAD_COLOR)
        if bgr is None or bgr.size == 0:
            return None
        gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
        # CLAHE rrit kontrastin lokal të skanimeve të zbehta.
        enhanced = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8)).apply(gray)

        # Deskew konservativ për foto të anuar: përdor vetëm kënde të vogla
        # dhe ruan dimensionet, që koordinatat e OCR-it të mbeten në të njëjtin
        # plan. Dokumentet pa sinjal të qartë nuk rrotullohen.
        try:
            ink = cv2.threshold(enhanced, 0, 255,
                                cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)[1]
            coords = np.column_stack(np.where(ink > 0))
            if len(coords) > 80:
                angle = cv2.minAreaRect(coords)[-1]
                angle = -(90.0 + angle) if angle < -45.0 else -angle
                if 0.7 <= abs(angle) <= 12.0:
                    h, w = enhanced.shape[:2]
                    matrix = cv2.getRotationMatrix2D((w / 2.0, h / 2.0), angle, 1.0)
                    enhanced = cv2.warpAffine(
                        enhanced, matrix, (w, h),
                        flags=cv2.INTER_CUBIC,
                        borderMode=cv2.BORDER_CONSTANT,
                        borderValue=255,
                    )
        except Exception:
            pass

        ok, encoded = cv2.imencode('.png', enhanced)
        return encoded.tobytes() if ok else None
    except Exception:
        return None


def _low_contrast(page_img):
    """Sinjal i lirë për foto/skanime ku një kalim i dytë ia vlen."""
    try:
        import cv2
        import numpy as np
        image = cv2.imdecode(np.frombuffer(page_img, dtype=np.uint8), cv2.IMREAD_GRAYSCALE)
        if image is None:
            return False
        p1, p99 = np.percentile(image, (1, 99))
        # Devijimi i faqes së plotë është shpesh i ulët vetëm sepse shumica
        # është letër e bardhë; përdorim diapazonin real të bojës.
        return float(p99 - p1) < 90.0
    except Exception:
        return False


def _ocr_page(page_img, ocr):
    """OCR adaptiv: kalimi origjinal fiton, normalizimi provohet vetëm kur duhet."""
    def run(image):
        result, _ = ocr(image)
        raw_lines = [(t, float(s), b) for b, t, s in (result or [])]
        return resplit_lines(image, raw_lines, ocr)

    original = run(page_img)
    texts = sum(len(str(t or '').strip()) for t, _, _ in original)
    avg = (sum(float(s) for _, s, _ in original) / len(original)) if original else 0.0
    # Dokumentet e qarta nuk paguajnë një kalim të dytë. Për skanimet e zbehta
    # provohet vetëm kur leximi është dukshëm i varfër.
    if original and avg >= 0.82 and texts >= 80 and not _low_contrast(page_img):
        return page_img, original
    enhanced_img = _preprocess_page(page_img)
    if not enhanced_img:
        return page_img, original
    enhanced = run(enhanced_img)
    if _ocr_quality(enhanced) > _ocr_quality(original) + 0.12:
        return enhanced_img, enhanced
    return page_img, original


def _merge_page_results(results):
    """Bashkon rezultatet e faqeve pa lidhur kutitë e faqeve me njëra-tjetrën."""
    results = [r for r in results if isinstance(r, dict)]
    if not results:
        return {}
    if len(results) == 1:
        return results[0]

    out = dict(max(results, key=_score))
    out['items'] = []
    seen = set()
    for result in results:
        for item in result.get('items') or []:
            key = (str(item.get('name') or '').strip().lower(),
                   item.get('qty'), item.get('unit'), item.get('price'))
            if key not in seen:
                seen.add(key)
                out['items'].append(item)
    # Fushat e dokumentit merren nga faqja me provën më të mirë, jo nga
    # faqja që rastësisht ka më shumë tekst bankar.
    def identity_evidence(result, field, index):
        evidence = 0.0
        source = ((result.get('provenance') or {}).get(field) or {}).get('source')
        confidence = (result.get('fieldConfidence') or {}).get(field)
        if confidence is not None:
            evidence += float(confidence) * 4.0
        if source == 'party_geometry':
            evidence += 4.0
        if field == 'vendor' and result.get('nuis'):
            evidence += 2.0
        if field == 'buyer' and result.get('buyerNuis'):
            evidence += 2.0
        if field == 'currency' and result.get('total') is not None:
            evidence += 1.0
        return evidence - index * 0.001

    for field in ('vendor', 'buyer', 'date', 'invoiceNo', 'nuis', 'buyerNuis', 'plate', 'currency'):
        candidates = [(identity_evidence(result, field, index), result)
                      for index, result in enumerate(results) if result.get(field)]
        if candidates:
            out[field] = max(candidates, key=lambda item: item[0])[1][field]

    def numeric_evidence(result):
        """Peshë për një faqe, jo numër fushash të mbushura.

        Një faqe bankare mund të ketë shumë numra dhe madje zero të vlefshme;
        ajo nuk duhet të fitojë mbi faqen e faturës. Bilanci i shumave dhe
        lidhja me rreshtat e artikujve janë prova të pavarura.
        """
        total, subtotal, vat = (result.get(k) for k in ('total', 'subtotal', 'vat'))
        score = 0.0
        if result.get('financial_confidence') is not None:
            score += 7.0 * float(result.get('financial_confidence') or 0)
        if result.get('table_confidence') is not None:
            score += 2.5 * float(result.get('table_confidence') or 0)
        if total is not None and subtotal is not None and vat is not None:
            if abs(float(total) - float(subtotal) - float(vat)) <= max(0.05, 0.002 * max(abs(float(total)), 1.0)):
                score += 5.0
            else:
                score -= 5.0
        items = result.get('items') or []
        if items and subtotal is not None:
            line_sum = 0.0
            usable = 0
            for item in items:
                qty, price = item.get('qty'), item.get('price')
                if isinstance(qty, (int, float)) and isinstance(price, (int, float)):
                    line_sum += float(qty) * float(price)
                    usable += 1
            if usable:
                if abs(line_sum - float(subtotal)) <= max(0.05, 0.002 * max(abs(float(subtotal)), 1.0)):
                    score += 4.0
                else:
                    score -= 4.0
        if total is not None and float(total) > 0:
            score += 0.25
        return score

    scored = [(numeric_evidence(result), index, result) for index, result in enumerate(results)]
    scored.sort(key=lambda x: (x[0], -x[1]), reverse=True)
    numeric_result = scored[0][2] if scored else {}
    # Mos i përziej subtotalin/TVSH-në/totalin nga faqe të ndryshme. Një
    # treshe duhet të vijë nga e njëjta faqe dhe të kalojë rikonsilimin.
    for field in ('total', 'subtotal', 'vat', 'vat_rate', 'liter', 'pricePerL'):
        if numeric_result.get(field) is not None:
            out[field] = numeric_result[field]
    if numeric_result.get('currency'):
        out['currency'] = numeric_result['currency']
    for result in results:
        if result.get('table_confidence') is not None:
            out['table_confidence'] = max(float(out.get('table_confidence') or 0),
                                          float(result['table_confidence']))
    if numeric_result.get('financial_confidence') is not None:
        out['financial_confidence'] = numeric_result['financial_confidence']

    # Mbaj gjurmën e fushës që u zgjodh; provenance i faqes numerike nuk
    # duhet të zëvendësohet nga metadata e një faqeje tjetër.
    merged_provenance = {}
    merged_field_confidence = {}
    for result in results:
        for field, evidence in (result.get('provenance') or {}).items():
            merged_provenance.setdefault(field, evidence)
        for field, value in (result.get('fieldConfidence') or {}).items():
            merged_field_confidence.setdefault(field, value)
    for field in ('total', 'subtotal', 'vat', 'vat_rate', 'liter', 'pricePerL'):
        if field in (numeric_result.get('provenance') or {}):
            merged_provenance[field] = numeric_result['provenance'][field]
        if field in (numeric_result.get('fieldConfidence') or {}):
            merged_field_confidence[field] = numeric_result['fieldConfidence'][field]
    if merged_provenance:
        out['provenance'] = merged_provenance
    if merged_field_confidence:
        out['fieldConfidence'] = merged_field_confidence
    out['ocrText'] = '\n'.join(str(r.get('ocrText') or '') for r in results if r.get('ocrText'))
    out['lineCount'] = sum(int(r.get('lineCount') or 0) for r in results)
    confidences = [float(r['confidence']) for r in results if r.get('confidence') is not None]
    if confidences:
        out['confidence'] = round(sum(confidences) / len(confidences), 3)
    return out


def _pdf_text_pages(img):
    """Nxjerr faqet e një PDF-je me tekst si qeliza me koordinata reale.

    Faqet kthehen veçmas. Kjo është e rëndësishme: koordinatat e PDFium nisin
    nga zero në çdo faqe dhe bashkimi i tyre në një plan të vetëm bënte që
    adresat/bankat e faqes së dytë të lidheshin gabimisht me tabelën e faqes së
    parë.
    """
    import io
    import pypdfium2 as pdfium

    doc = pdfium.PdfDocument(io.BytesIO(img))
    pages = []
    for page_index in range(min(len(doc), 8)):
        page = doc[page_index]
        textpage = page.get_textpage()
        rect_count = textpage.count_rects()
        _page_w, page_h = page.get_size()
        out = []
        for rect_index in range(rect_count):
            left, bottom, right, top = textpage.get_rect(rect_index)
            text = textpage.get_text_bounded(left, bottom, right, top)
            text = ' '.join(str(text or '').replace('\r', ' ').replace('\n', ' ').split())
            if not text:
                continue
            # PDF coordinates grow upward; parser-i i tabelës punon me Y që
            # rritet poshtë, si kutitë e OCR-it.
            y0, y1 = page_h - top, page_h - bottom
            box = [[left, y0], [right, y0], [right, y1], [left, y1]]
            out.append((text, 1.0, box))
        if out:
            pages.append(out)
    return pages


def _pdf_text_lines(img):
    """PDF me tekst të brendshëm → listë e sheshtë me qeliza reale.

    Ky helper ruhet për përdoruesit/testet ekzistuese. Për interpretim përdorni
    faqet nga ``_pdf_text_pages`` që tabela të mos përzihet ndërmjet faqeve.
    """
    pages = _pdf_text_pages(img)
    if not pages:
        return None
    out = [line for page in pages for line in page]
    total_chars = sum(len(str(t or '')) for t, _, _ in out)
    return out if total_chars >= 150 else None


def _score(d):
    """Sa më shumë fusha të plota + bilanci total = nëntotal + TVSH.

    Zero është vlerë e vlefshme (p.sh. faturë me TVSH 0%), jo fushë bosh.
    """
    n = sum(1 for f in ('vendor', 'date', 'invoiceNo', 'total', 'subtotal', 'vat')
            if d.get(f) is not None and d.get(f) != '')
    if d.get('items'):
        n += 1
    t, s, v = d.get('total'), d.get('subtotal'), d.get('vat')
    if (t is not None and s is not None and v is not None
            and abs(t - s - v) < 0.05):
        n += 2
    # Fushat e mbushura nga faqet bankare shpesh japin një treshe
    # aritmetikisht të vlefshme, por jo shumën e artikujve. Mos e shpërble
    # atë si rezultat më të mirë vetëm sepse ka më shumë fusha.
    items = d.get('items') or []
    if items and s is not None:
        line_sum = 0.0
        usable = 0
        for item in items:
            qty, price = item.get('qty'), item.get('price')
            if isinstance(qty, (int, float)) and isinstance(price, (int, float)):
                line_sum += float(qty) * float(price)
                usable += 1
        if usable and abs(line_sum - float(s)) > max(0.05, 0.01 * max(abs(float(s)), 1.0)):
            n -= 3
    if d.get('vat_rate') is not None and not 0 <= float(d['vat_rate']) <= 100:
        n -= 2
    if d.get('financial_confidence') is not None:
        n += round(2.0 * float(d.get('financial_confidence') or 0))
    if d.get('confidence') is not None and float(d.get('confidence') or 0) < 0.75:
        n -= 2
    field_conf = d.get('fieldConfidence') or {}
    numeric_conf = [float(field_conf[f]) for f in ('subtotal', 'vat', 'total')
                    if field_conf.get(f) is not None]
    if numeric_conf and sum(numeric_conf) / len(numeric_conf) < 0.70:
        n -= 2
    return max(0, n)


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
    ' "buyer": string|null,       // customer/buyer name when printed\n'
    ' "date": string|null,        // YYYY-MM-DD; 2-digit years: <70 -> 20xx, else 19xx\n'
    ' "invoiceNo": string|null,   // e.g. "3449/2026"\n'
    ' "nuis": string|null,        // seller NIPT/NUS tax id\n'
    ' "buyerNuis": string|null,   // buyer/customer NIPT/NUS tax id\n'
    ' "currency": "EUR"|"ALL"|"USD"|"GBP"|"CHF"|null, // currency printed on the invoice\n'
    ' "total": number|null,       // grand total incl. tax, in the printed currency\n'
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
    out = {'vendor': None, 'buyer': None, 'date': None, 'total': None,
           'subtotal': None, 'vat': None, 'vat_rate': None, 'liter': None,
           'pricePerL': None, 'plate': None, 'invoiceNo': None, 'nuis': None,
           'buyerNuis': None, 'currency': None, 'items': []}
    currency = str(d.get('currency') or '').upper().strip()
    if currency in {'EUR', 'ALL', 'USD', 'GBP', 'CHF'}:
        out['currency'] = currency
    for k in ('vendor', 'buyer', 'date', 'invoiceNo', 'nuis', 'buyerNuis', 'plate'):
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


# --- Pastrim i emrave të artikujve me AI (vetëm emrat) ----------------------
# Kur ndarja lokale e hapësirave nuk mjafton (në rreshtin e emrit mbeten boshllëqe
# boje pa hapësirë), dërgohet imazhi i faqes + emrat te Gemini. Pranohen vetëm emrat
# që ruajnë të njëjtat shkronja (ndryshojnë hapësirat, ose korrigjohet një shkronjë
# e lexuar gabim nga OCR) dhe vetëm kur hapësirat e shtuara janë mbi boshllëqe boje
# të imazhit; sasitë, njësitë, çmimet dhe fushat e tjera nuk preken kurrë.
AI_NAMES_PROMPT = (
    "You clean product names that an OCR engine read from an invoice or receipt image. "
    "Input: a JSON array of names exactly as OCR read them; some words may be glued together "
    "(for example \"FILMDORE2.5KG\" for \"FILM DORE 2.5 KG\"). "
    "Look at the image and return the SAME names with the spaces restored between words, "
    "exactly as written on the document. "
    "Rules: keep the same order and the same number of names; never translate; never add or "
    "remove words; keep every character as OCR read it, except that you may correct a single "
    "character when the image clearly shows an OCR misread (0/O, 1/I/l, 5/S); do not remove "
    "spaces that are already there; insert a space only where the image clearly shows a gap "
    "between two separate words; if a name is a single word, return it unchanged and never "
    "split a word into parts; if you are not sure, return the name unchanged. "
    "Return ONLY a JSON array of strings, no markdown."
)


def _ai_parse_names(names, images):
    """Gemini -> listë emrash të pastruar (të njëjtës gjatësie si `names`) ose None."""
    key = (os.environ.get('GEMINI_API_KEY') or '').strip()
    if not key or not names:
        return None
    model = (os.environ.get('GEMINI_MODEL') or 'gemini-2.5-flash').strip()
    parts = []
    for im in (images or [])[:3]:
        mime = 'image/png' if im.startswith(b'\x89PNG') else 'image/jpeg'
        parts.append({'inline_data': {'mime_type': mime,
                                      'data': base64.b64encode(im).decode('ascii')}})
    parts.append({'text': 'NAMES (JSON array): ' + json.dumps(names, ensure_ascii=False)})
    body = {
        'system_instruction': {'parts': [{'text': AI_NAMES_PROMPT}]},
        'contents': [{'parts': parts}],
        'generationConfig': {'response_mime_type': 'application/json', 'temperature': 0},
    }
    url = ('https://generativelanguage.googleapis.com/v1beta/models/'
           + model + ':generateContent?key=' + key)
    req = urllib.request.Request(url, data=json.dumps(body).encode('utf-8'),
                                 headers={'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            resp = json.loads(r.read().decode('utf-8'))
        txt = resp['candidates'][0]['content']['parts'][0]['text'].strip()
        if txt.startswith('```'):
            txt = txt.strip('`').split('\n', 1)[-1].rsplit('```', 1)[0].strip()
        out = json.loads(txt)
        if isinstance(out, dict):               # disa modele e mbështjellin: {"names": [...]}
            out = out.get('names') or out.get('items') or out.get('result')
        if not isinstance(out, list) or len(out) != len(names):
            return None
        return [str(x) for x in out]
    except Exception:
        traceback.print_exc()
        return None


def _name_ok_ai(old, new, max_spaces):
    """Emri i AI-t pranohet vetëm nëse ruan shkronjat (ose zëvendëson një të vetme) dhe nuk heq hapësira."""
    new = ' '.join(str(new).split())
    if not new or len(new) > 60:
        return None
    if new.count(' ') < old.count(' '):         # hapësirat ekzistuese ruhen
        return None
    if new.count(' ') > max(old.count(' '), max_spaces):   # jo më shumë ndarje se boshllëqet në imazh
        return None
    a = re.sub(r'\s+', '', old).lower()
    b = re.sub(r'\s+', '', new).lower()
    if a == b:                                  # vetëm hapësira të shtuara
        return new
    if len(a) != len(b):                        # korrigjim vetëm me zëvendësim shkronje
        return None
    same = sum(m.size for m in difflib.SequenceMatcher(None, a, b, autojunk=False).get_matching_blocks())
    if same < len(a) - 1:                       # më shumë se një shkronjë e ndryshuar
        return None
    return new


def _space_bounds(s):
    """Kufijtë e hapësirave të brendshme: sa shkronja (pa hapësira) ka majtas secilës hapësire."""
    out, n = set(), 0
    for i, ch in enumerate(s):
        if ch.isspace():
            if 0 < i < len(s) - 1:
                out.add(n)
        else:
            n += 1
    return out


def _gap_at(i, c, info):
    """A bie boshllëku me qendër `c` në kufirin pas shkronjës së i-të të emrit?
    Pozicionet e shkronjave nga recognizer-i dalin pak majtas (≤ ~0.2h), ndaj dritarja është asimetrike."""
    m = (info['xs'][i - 1] + info['xs'][i]) / 2.0
    return m - 0.13 * info['h'] <= c <= m + 0.35 * info['h']


def _spaces_at_gaps(old, new, info):
    """Hapësirat ekzistuese ruhen; çdo hapësirë e shtuar nga AI duhet të jetë mbi boshllëk boje."""
    o = re.sub(r'\s+', '', old).lower()
    n = re.sub(r'\s+', '', new).lower()
    if len(o) != len(n) or len(o) != len(info['xs']):
        return False
    keep = _space_bounds(old)
    new_b = _space_bounds(new)
    if not keep <= new_b:
        return False                            # asnjë hapësirë ekzistuese nuk hiqet
    for i in new_b - keep:
        if not any(_gap_at(i, c, info) for _k, c, _w in info['gaps']):
            return False
    return True


def _ai_fix_names(data, lines, line_pages, page_imgs, ocr):
    """Pastron me AI vetëm emrat e artikujve që mbeten të ngjitur pas ndarjes lokale."""
    try:
        items = data.get('items') or []
        if not items or not (os.environ.get('GEMINI_API_KEY') or '').strip():
            return data
        from ocr_engine import word_gaps, name_gaps, page_bgr
        cand, pages, bgrs = [], [], {}
        for k, it in enumerate(items):
            nm = (it.get('name') or '').strip()
            if not nm:
                continue
            idx = next((i for i, (t, _s, _b) in enumerate(lines) if t.strip() == nm), None)
            if idx is None:
                idx = next((i for i, (t, _s, _b) in enumerate(lines) if nm in t), None)
            if idx is None or idx >= len(line_pages):
                continue
            t, _s, b = lines[idx]
            pg = line_pages[idx]
            if pg >= len(page_imgs):
                continue
            if pg not in bgrs:
                bgrs[pg] = page_bgr(page_imgs[pg], ocr)   # dekodohet një herë për faqe
            gaps = word_gaps(page_imgs[pg], b, ocr, bgr=bgrs[pg])
            if gaps <= t.count(' '):             # rreshti nuk ka boshllëqe pa hapësirë
                continue
            info = name_gaps(page_imgs[pg], b, t, nm, ocr, bgr=bgrs[pg])
            if info is None:                     # pa pozicione shkronjash: mbetet numërimi i rreshtit
                bounds = None
            else:
                if len(info['xs']) != len(re.sub(r'\s+', '', nm)):
                    continue                     # pozicionet e shkronjave nuk përputhen me emrin
                old_b = _space_bounds(nm)
                if all(any(_gap_at(s, c, info) for s in old_b) for _k, c, _w in info['wide']):
                    continue                     # boshllëqet e gjera brenda emrit kanë tashmë hapësirë
                bounds = info
            if pg not in pages:
                if len(pages) >= 3:
                    continue
                pages.append(pg)
            cand.append((k, nm, gaps if bounds is None else len(bounds['gaps']), bounds))
        if not cand:
            return data
        fixed = _ai_parse_names([c[1] for c in cand], [page_imgs[p] for p in pages])
        if not fixed:
            return data
        changed = 0
        for (k, nm, max_sp, bounds), nw in zip(cand, fixed):
            ok = _name_ok_ai(nm, nw, max_sp)
            if ok and ok != nm and (bounds is None or _spaces_at_gaps(nm, ok, bounds)):
                items[k]['name'] = ok
                changed += 1
        if changed:
            data['aiNames'] = True
        return data
    except Exception:
        traceback.print_exc()
        return data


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
        line_pages = []
        page_imgs = []
        page_results = []
        for pi, page_img in enumerate(_rasterize(img)):
            ocr = get_ocr()
            used_img, page_lines = _ocr_page(page_img, ocr)
            page_imgs.append(used_img)
            lines.extend(page_lines)
            line_pages.extend([pi] * len(page_lines))
            # Parse each faqe veçmas: koordinatat e faqeve nisin nga zero dhe
            # nuk duhet të përzihen në zbulimin e kolonave të tabelës.
            page_results.append(parse_receipt(page_lines))
        data = _merge_page_results(page_results)
        ai_text, ai_imgs = None, None
        from_text = False
        # PDF me tekst të brendshëm: interpreto çdo faqe veçmas. Nëse
        # bashkohen koordinatat e faqeve, tabelat dhe bankat e faqes tjetër
        # duken si pjesë e së njëjtës faturë.
        if img.startswith(b'%PDF'):
            tpages = _pdf_text_pages(img)
            tlines = [line for page in tpages for line in page]
            if tlines and sum(len(t) for t, _, _ in tlines) >= 150:
                text_results = [parse_receipt(page) for page in tpages]
                d2 = _merge_page_results(text_results)
                # Teksti vektorial ruan kolonat dhe rolet pa gabimin e OCR-it
                # raster. Mos e humb vetëm sepse OCR-i gjeti më shumë fusha;
                # krahaso strukturën/matematikën dhe përdor rasterin vetëm kur
                # shtresa e tekstit nuk jep asnjë sinjal të dobishëm.
                text_has_structure = bool(
                    d2.get('total') is not None
                    and (d2.get('items') or d2.get('vendor') or d2.get('invoiceNo'))
                )
                if text_has_structure or _score(d2) >= _score(data):
                    data, from_text = d2, True
                ai_text = '\n\n'.join(
                    '--- PAGE %d ---\n%s' % (i + 1, '\n'.join(t for t, _, _ in page))
                    for i, page in enumerate(tpages)
                )
                # Kur zbulimi i faqeve vektoriale ka boshllëqe, imazhi i jep
                # modelit pamjen e layout-it për një adjudikim më të sigurt.
                ai_imgs = page_imgs
            else:
                ai_imgs = page_imgs
        else:
            ai_imgs = page_imgs
        # Emrat e artikujve që mbeten të ngjitur: pastrim vetëm për emrat me AI
        if not from_text and _score(data) >= 8:
            data = _ai_fix_names(data, lines, line_pages, page_imgs, get_ocr())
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
