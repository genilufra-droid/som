#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
OCR i vërtetë për SOM — lexon kupon/faturë nga foto dhe kthen të dhëna të strukturuara.
Përdor RapidOCR (ONNX, offline) + parser heuristic shqip/anglisht.
"""
import io, re, json, base64
from rapidocr_onnxruntime import RapidOCR

_engine = None
def engine():
    global _engine
    if _engine is None:
        _engine = RapidOCR()
    return _engine


# ---------- Ndihmës ----------
def _num(s):
    """Kthen numrin nga '1.234,56' ose '1,234.56' ose '12.95'."""
    s = s.strip().replace('€', '').replace('EUR', '').replace(' ', '')
    if not s:
        return None
    # formato evropiane: 1.234,56
    if re.fullmatch(r'\d{1,3}(\.\d{3})+,\d{1,2}', s):
        s = s.replace('.', '').replace(',', '.')
    elif re.fullmatch(r'\d+,\d{1,2}', s):
        s = s.replace(',', '.')
    else:
        s = s.replace(',', '')
    try:
        return float(s)
    except ValueError:
        return None


def _clean(t):
    t = t.replace('|', 'I').replace('  ', ' ')
    return t.strip()


# ---------- Parser ----------
# fjalë kyçe shqip + holandisht + anglisht (fatura reale vijnë në të gjitha)
TOTAL_WORDS = ['totali', 'total', 'totaal', 'shuma', 'gjithsej', 'te betalen', 'paguar',
               'per pagese', 'amount due', 'grand total', 'totaalbedrag', 'eindtotaal']
VAT_WORDS   = ['tvsh', 'vat', 'btw', 'taksa', 'tax', 'mwst']
SUBTOTAL_W = ['nentotali', 'nëntotali', 'subtotal', 'subtotaal', 'neto', 'netto', 'excl',
              'total pa tvsh', 'totali pa tvsh']
DATE_RE     = re.compile(r'(\d{1,2})[./\-](\d{1,2})[./\-](\d{2,4})')
LITERS_RE   = re.compile(r'(\d{1,3}(?:[.,]\d{1,3})?)\s*(?:l|lt|litra|ltr)\b', re.I)
PLATE_RE    = re.compile(r'\b([A-Z]{2}[- ]?\d{2,4}[- ]?[A-Z]{1,3})\b')
INV_RE      = re.compile(r'(?:fatura?|invoice|kupon|fiskale|num[eë]?ri)\b[^\d]{0,12}(?:nr\.?|no\.?|#)?\s*[:#]?\s*([A-Z0-9]*\d[A-Z0-9/\-]{0,19})', re.I)
NUIS_RE     = re.compile(r'\b([A-Z]\d{8}[A-Z0-9])\b')


def parse(lines):
    """lines = [(tekst, score, box), ...] -> dict i strukturuar"""
    texts = [( _clean(t), s, b) for t, s, b in lines if _clean(t)]
    full  = ' \n'.join(t for t, _, _ in texts)
    low   = full.lower()

    out = {
        'vendor': None, 'date': None, 'total': None, 'subtotal': None, 'vat': None,
        'vat_rate': None, 'liter': None, 'pricePerL': None, 'plate': None,
        'invoiceNo': None, 'nuis': None, 'items': [], 'ocrText': full,
        'confidence': 0.0, 'lineCount': len(texts),
    }
    out['confidence'] = round(sum(s for _, s, _ in texts) / len(texts), 3) if texts else 0.0

    # --- Furnitori: rreshti i parë që duket emër firme ---
    for t, s, b in texts[:4]:
        if re.search(r'[A-Za-z]{3}', t) and not DATE_RE.search(t) and not any(w in t.lower() for w in TOTAL_WORDS):
            if len(t) <= 60:
                out['vendor'] = t
                break

    # --- Data ---
    for t, _, _ in texts:
        m = DATE_RE.search(t)
        if m:
            d, mo, y = m.group(1), m.group(2), m.group(3)
            y = '20' + y if len(y) == 2 else y
            try:
                if 1 <= int(d) <= 31 and 1 <= int(mo) <= 12:
                    out['date'] = f"{y}-{int(mo):02d}-{int(d):02d}"
                    break
            except ValueError:
                pass

    # --- Numri i faturës / NUIS ---
    m = INV_RE.search(full)
    if m:
        out['invoiceNo'] = m.group(1).strip(':/')
    m = NUIS_RE.search(full.replace(' ', ''))
    if m:
        out['nuis'] = m.group(1)

    # --- Totali, nëntotali, TVSH ---
    # Rregull: TOTALI = shuma më e madhe NË FUNDIN e dokumentit, ose vlera pas fjalës "TOTALI".
    # (kurrë numri i NUIS-it, datës, ose numrit të faturës)
    def _money_in(t):
        """Kthen numrin monetar në rresht: 52,740.00 / 1.234,56 / 12.50 (jo numra ID)."""
        cands = re.findall(
            r'\b\d{1,3}(?:[.,]\d{3})+[.,]\d{1,2}\b'
            r'|\b\d{1,3}(?:[.,]\d{3})+\b'
            r'|\d+[.,]\d{2}\b', t)
        if cands:
            return _num(cands[-1])
        return None

    for i, (t, _, _) in enumerate(texts):
        tl = t.lower()
        val = _money_in(t)
        # rresht vetëm me fjalë kyçe (vlera është në rreshtin tjetër)
        if val is None and i + 1 < len(texts):
            if any(w in tl for w in SUBTOTAL_W + VAT_WORDS + TOTAL_WORDS):
                val = _money_in(texts[i + 1][0])
        if val is None:
            continue
        if any(w in tl for w in SUBTOTAL_W) and out['subtotal'] is None:
            out['subtotal'] = val
        elif any(w in tl for w in VAT_WORDS) and out['vat'] is None and 'total' not in tl.replace('totali', ''):
            out['vat'] = val
            mr = re.search(r'(\d{1,2})\s*%', t)
            if mr:
                out['vat_rate'] = int(mr.group(1))
        elif any(w in tl for w in TOTAL_WORDS) and out['total'] is None:
            out['total'] = val

    # Nëse s'u gjet: merr vlerën monetare më të madhe në gjysmën e poshtme të dokumentit
    if out['total'] is None:
        half = max(1, len(texts) // 2)
        tail = texts[half:] if len(texts) > 3 else texts
        cand = [v for t, _, _ in tail for v in [_money_in(t)] if v]
        if not cand:
            cand = [v for t, _, _ in texts for v in [_money_in(t)] if v]
        if cand:
            out['total'] = max(cand)

    # Nëse TVSH-ja nuk u lexua drejtpërdrejt: totali − nëntotali
    if out['vat'] is None and out['total'] and out['subtotal'] and out['subtotal'] < out['total']:
        out['vat'] = round(out['total'] - out['subtotal'], 2)
    if out['vat_rate'] is None:
        m = re.search(r'(\d{1,2})\s*%', full)
        if m:
            out['vat_rate'] = int(m.group(1))
        elif out['vat'] and out['subtotal']:
            try:
                out['vat_rate'] = int(round(out['vat'] / out['subtotal'] * 100))
            except ZeroDivisionError:
                pass

    # Konsistencë: TVSH duhet të jetë më e vogël se totali
    if out['vat'] and out['total'] and out['vat'] >= out['total']:
        out['vat'] = None
    if out['subtotal'] and out['total'] and out['subtotal'] > out['total']:
        out['subtotal'] = None

    # --- Litrat (për karburant) ---
    m = LITERS_RE.search(full)
    if m:
        out['liter'] = _num(m.group(1))
    # çmimi për litër
    m = re.search(r'(\d[.,]\d{2,3})\s*(?:€|eur)?\s*(?:/|per|për)\s*(?:l|lt|lit[ëe]r)', full, re.I)
    if m:
        out['pricePerL'] = _num(m.group(1))
    elif out['liter'] and out['total']:
        try:
            out['pricePerL'] = round(out['total'] / out['liter'], 3)
        except ZeroDivisionError:
            pass

    # --- Targa ---
    m = PLATE_RE.search(full.upper())
    if m:
        out['plate'] = m.group(1)

    # --- Artikujt: rresht emri + çmim (dhe sasi opsionale) ---
    skip = TOTAL_WORDS + VAT_WORDS + SUBTOTAL_W + [
        'data', 'date', 'datum', 'fature', 'invoice', 'factuur', 'bon nr', 'nuis', 'kvk', 'tel', 'tel.',
        'ora', 'targa', 'karta', 'card', 'tarja', 'klant', 'kassa', 'kasir', 'nr:', 'nentotali']

    def _name_ok(s):
        s = s.strip()
        if not (3 <= len(s) <= 45):
            return False
        if not re.search(r'[A-Za-z\u00C0-\u024F]{3}', s):
            return False
        tl = s.lower()
        if any(w in tl for w in skip):
            return False
        if DATE_RE.search(s) or NUIS_RE.search(s.replace(' ', '')):
            return False
        if _money_in(s) is not None:
            return False
        return True

    # Tabelë fature: emri -> (kod/njesi) -> sasi -> shuma e rreshtit (me TVSH)
    seq = [t for t, _, _ in texts]
    qty_re = re.compile(r'^\d{1,2}[.,]\d{2}$')
    table = []
    qi = 0
    while qi < len(seq):
        if qty_re.match(seq[qi].strip()):
            monies, j = [], qi + 1
            while j < len(seq) and j - qi <= 10:
                w = seq[j].strip()
                mv = _money_in(w)
                if mv is not None:
                    monies.append(mv)
                elif monies and re.search(r'[A-Za-z\u00C0-\u024F]{3}', w):
                    break
                j += 1
            if len(monies) >= 3:
                k, block = qi - 1, []
                while k >= 0 and k >= qi - 3:
                    w = seq[k].strip()
                    if _money_in(w) is not None:
                        break
                    block.insert(0, w)
                    k -= 1
                name = next((b for b in block if re.search(r'[A-Za-z\u00C0-\u024F]{3}', b)), '')
                if name and _name_ok(name):
                    qty = _num(seq[qi].strip()) or 0
                    if qty > 0:
                        table.append({'name': name.strip(' .:-'), 'qty': qty,
                                      'price': round(monies[-1] / qty, 2)})
        qi += 1
    if table:
        out['items'] = table[:15]

    for i, (t, _, _) in enumerate([] if table else texts):
        tl = t.lower()
        if any(w in tl for w in skip):
            continue
        # mos i marr si artikull rreshtat me fjalë totale/tvsh
        if re.fullmatch(r'[a-zëç\s%.:]+', tl) and any(w in tl for w in TOTAL_WORDS + VAT_WORDS + SUBTOTAL_W):
            continue
        if DATE_RE.search(t) or NUIS_RE.search(t.replace(' ', '')):
            continue
        # rresht me tekst + numër në fund
        m = re.match(r'^(.*?[A-Za-z\u00C0-\u024F]{3,}.*?)\s+(\d{1,3}(?:[.,]\d{1,2})?)\s*$', t)
        if m:
            name = m.group(1).strip(' .:-')
            val  = _num(m.group(2))
            if val and 0 < val < 100000 and len(name) > 2:
                out['items'].append({'name': name, 'qty': 1, 'price': val})
        else:
            # rresht emri, numri në rreshtin tjetër
            if re.search(r'[A-Za-z\u00C0-\u024F]{3,}', t) and len(t) <= 45 and not re.search(r'\d{3,}', t):
                if i + 1 < len(texts):
                    nxt = texts[i + 1][0]
                    if re.fullmatch(r'\d{1,4}[.,]\d{2}', nxt.strip()):
                        out['items'].append({'name': t.strip(' .:-'), 'qty': 1, 'price': _num(nxt)})

    # pastro dublikatat
    seen, uniq = set(), []
    for it in out['items']:
        k = it['name'].lower()
        if k not in seen:
            seen.add(k); uniq.append(it)
    out['items'] = uniq[:15]

    return out


def process(image_bytes, kind='purchase'):
    """kind: 'purchase' | 'fuel'"""
    result, _ = engine()(image_bytes)
    lines = [(t, float(s), b) for b, t, s in (result or [])]
    data = parse(lines)
    data['kind'] = kind
    return data


if __name__ == '__main__':
    import sys
    path = sys.argv[1] if len(sys.argv) > 1 else '/tmp/fature.jpg'
    kind = sys.argv[2] if len(sys.argv) > 2 else 'purchase'
    print(json.dumps(process(path, kind), ensure_ascii=False, indent=2))
