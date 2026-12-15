#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
OCR i vërtetë për SOM — lexon kupon/faturë nga foto dhe kthen të dhëna të strukturuara.
Përdor RapidOCR (ONNX, offline) + parser heuristic shqip/anglisht.
"""
import io, re, json, base64, bisect, difflib, unicodedata
import numpy as np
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


def _semantic_penalty(data):
    """Penalizon besimin kur vlerat e nxjerra bien ndesh me aritmetikën e faturës."""
    penalty = 0.0
    total = data.get('total')
    subtotal = data.get('subtotal')
    vat = data.get('vat')
    rate = data.get('vat_rate')
    numeric = [x for x in (total, subtotal, vat) if isinstance(x, (int, float))]
    if any(x < 0 for x in numeric):
        penalty = max(penalty, 0.30)
    if total is not None and subtotal is not None and vat is not None:
        if total < subtotal or total < vat:
            penalty = max(penalty, 0.30)
        if abs(total - subtotal - vat) > 0.05:
            penalty = max(penalty, 0.35)
        if subtotal > 0 and rate is not None:
            expected = vat / subtotal * 100.0
            if abs(expected - rate) > 1.5:
                penalty = max(penalty, 0.15)
        elif subtotal == 0 and vat != 0:
            penalty = max(penalty, 0.25)
    if rate is not None and not 0 <= rate <= 100:
        penalty = max(penalty, 0.20)
    for item in data.get('items') or []:
        qty, price = item.get('qty'), item.get('price')
        if ((isinstance(qty, (int, float)) and qty < 0)
                or (isinstance(price, (int, float)) and price < 0)):
            penalty = max(penalty, 0.25)
    return min(penalty, 0.80)


def _money_list(t):
    """Të gjitha vlerat monetare në tekst, të renditura (p.sh. rreshti i totaleve)."""
    # Datat (27.11.2026 / 27.11) nuk janë shuma. Hiq datën para se
    # të kërkohen numrat, përndryshe një faqe pa tabelë mund ta kthejë ditën
    # si total.
    t = ISO_DATE_RE.sub(' ', t)
    t = DATE_RE.sub(' ', t)
    # Përmasa si "15.5 X 0.80" nuk janë dy vlera monetare.
    t = re.sub(r'\d+(?:[.,]\d+)?\s*[xX×*]\s*\d+(?:[.,]\d+)?', ' ', t)
    cands = re.findall(
        r'\b\d{1,3}(?: \d{3})+[.,]\d{1,2}\b'
        r'|\b\d{1,3}(?:[.,]\d{3})+[.,]\d{1,2}\b'
        r'|\b\d{1,3}(?:[.,]\d{3})+\b'
        r'|\d+[.,]\d{2}\b', t)
    return [v for v in (_num(c) for c in cands) if v is not None]


# ---------- Parser ----------
# fjalë kyçe shqip + holandisht + anglisht (fatura reale vijnë në të gjitha)
TOTAL_WORDS = ['totali', 'total', 'totaal', 'shuma', 'gjithsej', 'te betalen', 'paguar',
               'per pagese', 'amount due', 'grand total', 'totaalbedrag', 'eindtotaal']
VAT_WORDS   = ['tvsh', 'vat', 'btw', 'taksa', 'tax', 'mwst']
SUBTOTAL_W = ['nentotali', 'nëntotali', 'subtotal', 'subtotaal', 'neto', 'netto', 'excl',
              'total pa tvsh', 'totali pa tvsh', 'pa tvsh']
DATE_RE     = re.compile(r'(?<!\d)(\d{1,2})[./\-](\d{1,2})[./\-](\d{2,4})')
ISO_DATE_RE = re.compile(r'\b(\d{4})-(\d{2})-(\d{2})\b')
LITERS_RE   = re.compile(r'(?<![A-Za-z0-9])(\d{1,3}(?:[.,]\d{1,3})?)\s*(?:l|lt|litra|ltr)\b', re.I)
PLATE_RE    = re.compile(r'\b([A-Z]{2}[- ]?\d{2,4}[- ]?[A-Z]{1,3})\b')
INV_RE      = re.compile(r'(?:fatura?|invoice|kupon|fiskale|num[eë]?ri)\b[^\d]{0,12}(?:nr\.?|no\.?|#)?\s*[:#]?\s*([A-Z0-9]*\d[A-Z0-9/\-]{0,19})', re.I)
NUIS_RE     = re.compile(r'\b([A-Z]\d{8}[A-Z0-9])\b')
_TAX_ID_RE  = re.compile(
    r'(?:nipt(?:\s*/\s*id)?|tax\s*id)\s*\)?\s*[:./-]?\s*'
    r'([A-Z]{1,3}[A-Z0-9]{7,24})\b', re.I)


def _tax_id_in(text):
    """Lexon NIPT/Id edhe kur identifikuesi nuk është formati shqiptar 10-shkronjash."""
    m = _TAX_ID_RE.search(str(text or ''))
    if not m:
        return None
    value = m.group(1).upper()
    return value if re.search(r'\d', value) else None


_CURRENCY_RE = re.compile(
    r'(?<![A-Za-z])(?:€|EUR|EURO|ALL|LEK(?:Ë|E)?|USD|US\s*DOLLAR|GBP|CHF)'
    r'(?![A-Za-z])', re.I)


def _currency_in(text):
    """Kthen monedhën e shfaqur në një qelizë, pa ngatërruar numrat me Lekun."""
    raw = str(text or '')
    m = _CURRENCY_RE.search(raw)
    if not m:
        return None
    token = m.group(0).upper().replace('Ë', 'E').replace(' ', '')
    if token in ('€', 'EUR', 'EURO'):
        return 'EUR'
    if token in ('ALL', 'LEK', 'LEKE'):
        return 'ALL'
    if token in ('USD', 'USDOLLAR'):
        return 'USD'
    if token == 'GBP':
        return 'GBP'
    if token == 'CHF':
        return 'CHF'
    return None


# ---------- Zbulimi gjeometrik i tabelës ----------
# OCR-i kthen rreshta, jo kolona. Në faturat e skanuara kjo humbet lidhjen mes
# "10 cop", çmimit dhe vlerës së rreshtit. Këtu përdoren kutitë e OCR-it vetëm
# për tabelën: titujt japin ankorat e kolonave dhe numrat e rreshtit lidhen me
# ankorën më të afërt. Parser-i tekstual më poshtë mbetet fallback për faturat
# pa kuti ose pa tituj.
_TABLE_ROLE_TERMS = {
    # Fjalor i përzier sepse faturat reale ndryshojnë gjuhë dhe OCR-i shpesh
    # heq hapësirat/diakritikat (p.sh. "quantity" → "quantiti").
    'description': ('pershkrim', 'description', 'desc', 'product', 'goods', 'article',
                    'artikull', 'artikel', 'omschrijving', 'artikelomschrijving',
                    'productomschrijving', 'itemdescription', 'itemname', 'item',
                    'designation', 'details', 'detail', 'name', 'emertim', 'mallit',
                    'sherbim', 'service'),
    'unit': ('njesiaematjes', 'njesi', 'njm', 'njmatjes', 'unitofmeasure', 'measureunit',
             'unit', 'units', 'uom', 'um', 'measure', 'matjes', 'mase', 'unidad',
             'eenheid', 'eenheden', 'stuk', 'stuks', 'uur', 'uren'),
    'qty': ('sasia', 'sasi', 'quantity', 'quantita', 'quantiti', 'qty', 'qte', 'quant',
            'cantidad', 'cant', 'numberofunits', 'noofunits', 'unitsqty', 'aantal',
            'hoeveelheid', 'hoeveelheden'),
    'unit_price': ('cmimipernjesi', 'cmimunitar', 'cmim', 'unitprice', 'unitcost',
                   'priceperunit', 'priceunit', 'price', 'prijs', 'rate', 'tariff', 'cost',
                   'costperunit', 'eenheidsprijs', 'prijsperstuk', 'prijspereenheid',
                   'prixunitaire', 'prezzounitario'),
    'net': ('vleftapatvsh', 'vlerapatvsh', 'vleftapavtsh', 'vlerapavtsh',
            'vlpatvsh', 'vlpavtsh', 'vleftapa', 'vlerapa', 'totalpa', 'totalipa',
            'totalsansvat', 'netamount', 'netvalue', 'taxbase', 'baseamount',
            'amountwithoutvat', 'amountwithouttax', 'amountexclvat', 'amountexcltax',
            'excludingtax', 'exclvat', 'bedragexclbtw', 'bedragzonderbtw', 'btwgrondslag',
            'subtotal', 'subtotaal', 'netto', 'net'),
    'vat': ('vleftaetvsh', 'vleratvsh', 'vatamount', 'taxamount', 'tvshamount',
            'btwbedrag', 'vat', 'tva', 'iva', 'gst', 'tax', 'tvsh', 'btw'),
    'gross': ('vleftametvsh', 'vlerametvsh', 'vlmetvsh', 'vleftame', 'vlerame',
              'totalme', 'totalime', 'totalinclvat', 'amountinclvat', 'grossamount',
              'amountincltax', 'amountdue', 'dueamount', 'totaldue', 'payable',
              'tebetalen', 'bedraginclbtw', 'bedraginclusiefbtw', 'bruto',
              'totalamount', 'grandtotal', 'eindtotaal', 'total'),
}
_TABLE_STRUCTURAL = frozenset(_TABLE_ROLE_TERMS)
_TABLE_SUMMARY_WORDS = ('shuma', 'totali', 'total', 'subtotal', 'grandtotal',
                        'eindtotaal', 'amountdue', 'totaletvsh')


def _fold_key(value):
    """Kthen tekstin në çelës krahasimi pa thekse, hapësira ose shenja."""
    value = unicodedata.normalize('NFKD', str(value or ''))
    value = ''.join(ch for ch in value if not unicodedata.combining(ch))
    return re.sub(r'[^a-z0-9]+', '', value.lower().replace('ë', 'e'))


def _box_stats(box):
    """Kthen kufijtë dhe qendrën e kutisë së OCR-it, ose None për kuti të pavlefshme."""
    if box is None:
        return None
    try:
        pts = [(float(p[0]), float(p[1])) for p in box if len(p) >= 2]
        if len(pts) < 2:
            return None
        x0, x1 = min(p[0] for p in pts), max(p[0] for p in pts)
        y0, y1 = min(p[1] for p in pts), max(p[1] for p in pts)
        if x1 <= x0 or y1 <= y0:
            return None
        return {'x0': x0, 'x1': x1, 'y0': y0, 'y1': y1,
                'cx': (x0 + x1) / 2.0, 'cy': (y0 + y1) / 2.0,
                'w': x1 - x0, 'h': y1 - y0}
    except Exception:
        return None


def _table_roles(text):
    """Gjen rolet e mundshme të një titulli kolone."""
    key = _fold_key(text)
    roles = set()

    def has_term(term):
        # "um" është titull i vlefshëm, por nuk duhet të kapë "Shuma".
        if len(term) <= 2:
            return key == term
        if term in key:
            return True
        # Tolerancë e vogël ndaj gabimeve të OCR-it vetëm për tituj të shkurtër;
        # nuk përdoret për rreshtat e të dhënave.
        return len(key) <= max(18, len(term) + 5) and difflib.SequenceMatcher(
            None, key, term, autojunk=False).ratio() >= 0.84

    if any(has_term(term) for term in _TABLE_ROLE_TERMS['description']):
        roles.add('description')
    if any(has_term(term) for term in _TABLE_ROLE_TERMS['qty']):
        roles.add('qty')
    # "çmimi për njësi" përmban edhe fjalën njësi, por është çmim, jo kolona njësi.
    if any(has_term(term) for term in _TABLE_ROLE_TERMS['unit_price']):
        roles.add('unit_price')
    elif any(has_term(term) for term in _TABLE_ROLE_TERMS['unit']):
        roles.add('unit')
    for role in ('net', 'vat', 'gross'):
        terms = _TABLE_ROLE_TERMS[role]
        if role == 'vat':
            # TVSH-ja në "Vlefta pa/me TVSH" ose "Total incl VAT" i
            # përket netos/gross-it, jo një kolone të veçantë TVSH.
            terms = tuple(term for term in terms if term != 'tvsh')
            gross_marker = any(term in key for term in _TABLE_ROLE_TERMS['gross'])
            net_marker = any(term in key for term in _TABLE_ROLE_TERMS['net'])
            if gross_marker or net_marker:
                continue
            if key == 'tvsh':
                roles.add('vat')
        if any(term in key for term in terms):
            roles.add(role)
    # Shumë formate përdorin vetëm "Total" për kolonën me TVSH.
    if key in ('total', 'totali', 'amount'):
        roles.add('gross')
    return roles


def _table_number(text):
    """Lexon një qelizë numerike të tabelës, pa marrë numrat e emrit të artikullit."""
    s = str(text or '').strip()
    # Monedha mund të jetë në të njëjtën kuti (p.sh. "55,833 L" ose
    # "11,167L"). Lejo vetëm prapashtesa monetare të njohura; "1750m" në
    # përshkrim nuk është qelizë numerike.
    s = re.sub(r'(?i)\b(?:all|lek|eur|euro|usd|gbp|l)\b', '', s).strip()
    glued = re.fullmatch(r'(?i)([-+]?\d[\d\s.,]*)(all|lek|eur|usd|gbp|l)', s)
    if glued and (glued.group(2).lower() != 'l'
                  or re.search(r'[.,]', glued.group(1))):
        s = glued.group(1).strip()
    # Një numër i ngjitur me shkronja (p.sh. 1750m në përshkrim) nuk është
    # qelizë numerike; njësitë me hapësirë lejohen pas heqjes së monedhës.
    if re.search(r'\d[A-Za-zÀ-ÿ]', s):
        return None
    # Përmasat në përshkrim nuk janë qeliza çmimi.
    s = re.sub(r'\d+(?:[.,]\d+)?\s*[xX×*]\s*\d+(?:[.,]\d+)?', ' ', s)
    if not s or '/' in s or ':' in s:
        return None
    vals = re.findall(r'(?<![A-Za-z])[-+]?\d[\d\s.,]*(?![A-Za-z])', s)
    if len(vals) != 1:
        return None
    token = vals[0].strip(' .,')
    if not token:
        return None
    return _num(token)


def _currency_token(text, allow_l=False):
    """Monedhë e lexuar në një qelizë, me mbështetje për ``L`` të izoluar.

    ``L`` nuk pranohet nga kërkimi i përgjithshëm sepse mund të jetë njësia e
    litrit. Pranohet vetëm nga logjika e faturës kur ndodhet pranë etiketës së
    monedhës ose një përmbledhjeje financiare.
    """
    currency = _currency_in(text)
    if currency:
        return currency
    if allow_l and re.search(r'(?<![A-Za-z])L(?![A-Za-z])', str(text or ''), re.I):
        return 'ALL'
    return None


def _summary_role(text):
    """Roli matematikor i një etikete përmbledhëse, jo vetëm fjala ``total``."""
    key = _fold_key(text)
    if not key:
        return None
    # Kontrollo formatet specifike para ``total`` të përgjithshëm.
    if any(x in key for x in (
            'shumatotalenet', 'shumatotalneto', 'nentotali', 'nentotal',
            'nettotal', 'netto', 'shumatotalpatvsh',
            'shumatotalepatvsh', 'shumatotalepatvshse',
            'totalpatvsh', 'totalipatvsh', 'vleftapatvsh', 'vlerapatvsh',
            'vleftapavtsh', 'vlerapavtsh', 'totalsansvat', 'subtotal',
            'subtotaal', 'netamount', 'netvalue', 'amountwithoutvat',
            'amountwithouttax', 'amountexclvat', 'netto')):
        return 'net'
    if any(x in key for x in (
            'shumatotaletvsh', 'shumatotalee', 'shumatotaleetvsh',
            'totaletvsh', 'totaltvsh', 'vatamount', 'taxamount',
            'tvshamount', 'vleftaetvsh', 'vleraetvsh', 'vleratvsh',
            'vleratotaletvsh', 'vleratotaletvshse')):
        return 'vat'
    if any(x in key for x in (
            'shumatotalemetvsh', 'totalmetvsh', 'totalimetvsh',
            'totalinclvat', 'amountinclvat', 'amountincltax', 'grossamount',
            'grandtotal', 'totaldue', 'amountdue', 'dueamount', 'payable',
            'tepaguar', 'tebetalen', 'shumatotalembetur')):
        return 'gross'
    if key.startswith('total') or key.startswith('totali') or key.startswith('totaal'):
        return 'gross'
    if key in ('shuma', 'shumatotale', 'totalpa', 'totali pa', 'totalsans'):
        return 'gross'
    if key in ('totalme', 'totali me'):
        return 'gross'
    if key in ('tvsh', 'vat', 'btw', 'tax', 'tva', 'iva', 'gst'):
        return 'vat'
    return None


def _financial_reconcile(lines):
    """Nxjerr neton/TVSH-në/gross-in nga etiketat dhe kontrolli aritmetik.

    Parser-i i vjetër merrte numrin e parë pas fjalës ``TVSH`` dhe pastaj
    mund ta kthente një shumë të rreshtit si TVSH. Këtu ruhen kandidatë të
    lidhur me etiketën, provohen treshet ``net + vat = gross`` dhe zgjidhet
    kombinimi më i fortë. Kjo punon edhe kur kolonat janë në rend tjetër.
    """
    objs = []
    for idx, (text, score, box) in enumerate(lines):
        text = _clean(text)
        st = _box_stats(box)
        if not text or not st:
            continue
        value = _table_number(text)
        if value is None:
            # _table_number është konservativ për disa etiketa me vlerë inline;
            # këtu lejohet vetëm një shumë e vetme, jo data/ID.
            vals = _money_list(text)
            value = vals[-1] if len(vals) == 1 else None
        objs.append(dict(st, idx=idx, text=text, value=value,
                         currency=_currency_token(text, allow_l=True)))
    if not objs:
        return {}
    heights = [o['h'] for o in objs if o['h'] > 1]
    med_h = float(np.median(heights)) if heights else 12.0
    row_tol = max(1.5 * med_h, 8.0)
    forward_tol = max(8.0 * med_h, 75.0)
    labels = [(o, _summary_role(o['text'])) for o in objs]
    labels = [(o, role) for o, role in labels if role]
    if not labels:
        return {}

    # Një titull si ``Total``/``VAT`` në kokën e tabelës nuk është vlerë
    # përmbledhëse. Nëse rreshti ka disa etiketa të tjera dhe asnjë numër në
    # të njëjtin rresht, mos e lidh me rreshtin e parë të artikujve vetëm sepse
    # ai ndodhet më poshtë.
    def header_like(label):
        row_words = [o for o in objs
                     if o['idx'] != label['idx']
                     and abs(o['cy'] - label['cy']) <= row_tol
                     and o['value'] is None]
        return len(row_words) >= 2

    candidates = {'net': [], 'vat': [], 'gross': []}
    triple_candidates = []

    def close(a, b):
        return abs(a - b) <= max(0.05, 0.002 * max(abs(a), abs(b), 1.0))

    for label, role in labels:
        nearby = [o for o in objs if o['value'] is not None
                  and abs(o['cy'] - label['cy']) <= row_tol]
        # Në formatet "Totali në LEK" / "Shuma" vlerat mund të jenë në
        # qelizat vijuese, jo në të njëjtën rresht. Kjo lejohet vetëm kur
        # etiketa nuk duket si një titull tabele.
        if not nearby and not header_like(label):
            nearby = [o for o in objs if o['value'] is not None
                      and 0 <= o['cy'] - label['cy'] <= forward_tol
                      and o['x1'] >= label['x0'] - max(40.0, 3.0 * med_h)]
        if not nearby:
            continue
        # Kur ka dy rreshta afër një etikete (artikulli dhe përmbledhja),
        # përdor grupin numerik më të afërt me etiketën. Kjo shmang që
        # ``Shuma`` të përziejë sasinë e artikullit me totalet e tij.
        nearest_delta = min(abs(o['cy'] - label['cy']) for o in nearby)
        cluster_tol = max(0.85 * med_h, 5.0)
        nearest = [o for o in nearby
                   if abs(abs(o['cy'] - label['cy']) - nearest_delta) <= cluster_tol]
        if nearest:
            nearby = nearest
        nearby.sort(key=lambda o: (o['cy'], o['x0']))
        for value_obj in nearby:
            value = value_obj['value']
            # Një etiketë e përmbledhjes duhet të lidhet me një shumë në të
            # njëjtën monedhë kur të dyja janë të deklaruara.
            if label['currency'] and value_obj['currency'] \
                    and label['currency'] != value_obj['currency']:
                continue
            same_row = abs(value_obj['cy'] - label['cy']) <= row_tol
            strength = 5.0 if same_row else 2.5
            strength -= min(1.5, abs(value_obj['cy'] - label['cy']) / max(med_h, 1.0) * 0.15)
            if value_obj['currency'] or label['currency']:
                strength += 1.0
            candidates[role].append((strength, value, value_obj.get('currency'), label['idx']))

        # Një rresht me 3+ shuma (neto | TVSH | total) është dëshmi më e
        # fortë se roli i izoluar i kolonës.
        row_values = [o for o in nearby if o['value'] is not None]
        if row_values and max(o['cy'] for o in row_values) - min(o['cy'] for o in row_values) <= row_tol:
            row_values.sort(key=lambda o: o['x0'])
        if len(row_values) >= 3:
            for a_i in range(len(row_values) - 2):
                for b_i in range(a_i + 1, len(row_values) - 1):
                    for c_i in range(b_i + 1, len(row_values)):
                        a, b, c = (row_values[a_i]['value'], row_values[b_i]['value'],
                                   row_values[c_i]['value'])
                        if a >= 0 and b >= 0 and c >= 0 and close(a + b, c):
                            # Prefer a plausible tax triplet over accidental
                            # identities such as ``qty + net = net``. The
                            # rate is a check, never a hard-coded invoice rule.
                            triple_score = 12.0
                            if c > a and c >= b:
                                triple_score += 1.0
                            if a > 0:
                                implied_rate = b / a * 100.0
                                if 0 <= implied_rate <= 100:
                                    triple_score += 3.0
                                if any(abs(implied_rate - rate) <= 1.5
                                       for rate in (0, 5, 6, 8, 10, 13, 18, 20, 21, 22, 23, 24, 25, 27)):
                                    triple_score += 2.0
                            if len({round(a, 6), round(b, 6), round(c, 6)}) == 3:
                                triple_score += 0.5
                            triple_candidates.append((
                                triple_score, a, b, c,
                                row_values[a_i].get('currency')
                                or row_values[b_i].get('currency')
                                or row_values[c_i].get('currency'),
                            ))

    # Edhe kur rolet janë të sakta, kombinimi aritmetik vendos cili kandidat
    # është real dhe cili është një përsëritje e tabelës.
    best = None
    for net in candidates['net']:
        for vat in candidates['vat']:
            for gross in candidates['gross']:
                if not close(net[1] + vat[1], gross[1]):
                    continue
                currencies = [x[2] for x in (net, vat, gross) if x[2]]
                currency_bonus = 1.5 if currencies and len(set(currencies)) == 1 else 0.0
                score = net[0] + vat[0] + gross[0] + currency_bonus
                item = (score, net[1], vat[1], gross[1], currencies[0] if currencies else None)
                if best is None or item[0] > best[0]:
                    best = item
    if triple_candidates:
        triple = max(triple_candidates, key=lambda x: x[0])
        if best is None or triple[0] > best[0]:
            best = triple

    values = {}
    if best:
        values.update({'subtotal': round(best[1], 4), 'vat': round(best[2], 4),
                       'total': round(best[3], 4), 'currency': best[4]})
    else:
        for role in ('net', 'vat', 'gross'):
            if candidates[role]:
                chosen = max(candidates[role], key=lambda x: x[0])
                values[{'net': 'subtotal', 'vat': 'vat', 'gross': 'total'}[role]] = round(chosen[1], 4)
                if chosen[2] and not values.get('currency'):
                    values['currency'] = chosen[2]
        net, vat, gross = values.get('subtotal'), values.get('vat'), values.get('total')
        if gross is None and net is not None and vat is not None:
            values['total'] = round(net + vat, 4)
        elif net is None and gross is not None and vat is not None and gross >= vat:
            values['subtotal'] = round(gross - vat, 4)
        elif vat is None and gross is not None and net is not None and gross >= net:
            values['vat'] = round(gross - net, 4)
    if values.get('subtotal') is not None and values.get('vat') is not None:
        values['vat_rate'] = round(values['vat'] / values['subtotal'] * 100) if values['subtotal'] else 0
    if not values:
        return {}
    values['financial_confidence'] = round(min(1.0, (best[0] / 18.0) if best else 0.45), 3)
    return values


def _document_currency(lines, financial=None):
    """Zgjedh monedhën e faturës pa marrë USD/EUR nga IBAN-et e bankës."""
    objs = []
    for idx, (text, score, box) in enumerate(lines):
        text = _clean(text)
        st = _box_stats(box)
        if text and st:
            objs.append(dict(st, idx=idx, text=text,
                             currency=_currency_token(text, allow_l=True)))
    if not objs:
        return None
    heights = [o['h'] for o in objs if o['h'] > 1]
    med_h = float(np.median(heights)) if heights else 12.0
    candidates = []
    for o in objs:
        key = _fold_key(o['text'])
        if not o['currency']:
            continue
        is_label = any(x in key for x in ('monedha', 'currency', 'valuta'))
        is_summary = _summary_role(o['text']) is not None
        # IBAN/SWIFT/bank rows janë burim monedhe vetëm kur janë të lidhura
        # me etiketën e faturës, jo nga prania e rastësishme e "USD".
        if any(x in key for x in ('iban', 'swift', 'banka', 'bank', 'llogari')) and not is_label:
            continue
        strength = 2.0 + (8.0 if is_label else 0.0) + (3.0 if is_summary else 0.0)
        candidates.append((strength, o['currency'], o['cy']))
    # Monedha e gjetur nga treshe financiare fiton ndaj fjalëve në fund të
    # dokumentit; ``L`` në rreshtin e etiketes së monedhës bëhet ALL.
    if financial and financial.get('currency'):
        candidates.append((10.0, financial['currency'], 0.0))
    if candidates:
        return max(candidates, key=lambda x: x[0])[1]

    full = ' '.join(o['text'] for o in objs)
    low = full.lower()
    # Faturat tatimore shqiptare pa simbol monedhe zakonisht janë në lekë.
    # Mos e bëj këtë kur dokumenti deklaron qartë një monedhë të huaj pranë
    # totalit/etiketës së monedhës.
    if (re.search(r'\b(?:fatur[eë]|invoice|tvsh|nipt)\b', low, re.I)
            and not re.search(r'(?:monedh[aë]|currency|total(?:i)?[^\n]{0,30})[^\n]*\b(?:eur|usd|gbp|chf)\b', low, re.I)):
        return 'ALL'
    return None


def _table_name_ok(text):
    """Kontroll minimal për tekstin e përshkrimit të një rreshti."""
    s = ' '.join(str(text or '').split()).strip(' .:-')
    key = _fold_key(s)
    if not (2 <= len(s) <= 120 and len(re.findall(r'[A-Za-zÀ-ÿ]', s)) >= 3):
        return False
    if any(word in key for word in (
            'sasia', 'njesia', 'cmimi', 'vlefta', 'tvsh', 'subtotal', 'totali',
            'shuma', 'fature', 'invoice', 'pershkrim', 'skonto')):
        return False
    if DATE_RE.search(s) or NUIS_RE.search(s.replace(' ', '')):
        return False
    # "PET 15.5*0.70" është emër me përmasë, jo vlerë monetare.
    probe = re.sub(r'\d+(?:[.,]\d+)?\s*[xX×*]\s*\d+(?:[.,]\d+)?', ' ', s)
    if _table_number(probe) is not None and not re.search(r'[A-Za-zÀ-ÿ]', probe):
        return False
    return True


def _table_summary_key(text):
    key = _fold_key(text)
    return any(word in key for word in _TABLE_SUMMARY_WORDS)


def _table_infer_from_rows(objs, med_h):
    """Inferon kolonat nga forma e vlerave kur titujt mungojnë ose janë të panjohur.

    Kjo nuk supozon emra kolonash: përdor rreshtat, koordinatat, madhësinë e
    numrave dhe kontrollin ``sasi × çmim = vlerë``. Nëse sinjali nuk mjafton,
    kthen bosh që parser-i tekstual/AI të bëjë fallback pa shpikur të dhëna.
    """
    # Lartësia e kutisë mund të jetë sa një rresht i plotë; 2.3h do të
    # bashkonte edhe header-in me artikullin në skanime me font të madh.
    row_tol = max(1.2 * med_h, 12.0)
    rows = []
    for obj in sorted(objs, key=lambda x: (x['cy'], x['x0'])):
        if not rows or abs(obj['cy'] - rows[-1]['cy']) > row_tol:
            rows.append({'cy': obj['cy'], 'items': [obj]})
        else:
            rows[-1]['items'].append(obj)
            rows[-1]['cy'] = sum(x['cy'] for x in rows[-1]['items']) / len(rows[-1]['items'])

    def is_summary(row):
        keys = [_fold_key(o['text']) for o in row['items'] if re.search(r'[A-Za-zÀ-ÿ]', o['text'])]
        return any(any(w in key for w in _TABLE_SUMMARY_WORDS + ('tvsh', 'vat', 'tax')) for key in keys)

    candidate_rows = []
    for row in rows:
        nums = [o for o in row['items'] if _table_number(o['text']) is not None]
        texts = [o for o in row['items'] if _table_number(o['text']) is None]
        if len(nums) >= 2 and texts and not is_summary(row):
            candidate_rows.append((row, nums, texts))
    if not candidate_rows:
        return {}

    col_tol = max(2.5 * med_h, 12.0)
    clusters = []
    for row, nums, _texts in candidate_rows:
        for obj in nums:
            cluster = min(clusters, key=lambda c: abs(c['cx'] - obj['cx']), default=None)
            if cluster is None or abs(cluster['cx'] - obj['cx']) > col_tol:
                clusters.append({'cx': obj['cx'], 'cells': [obj]})
            else:
                cluster['cells'].append(obj)
                cluster['cx'] = sum(x['cx'] for x in cluster['cells']) / len(cluster['cells'])
    clusters.sort(key=lambda c: c['cx'])
    if len(clusters) < 2:
        return {}

    def cluster_index(obj):
        return min(range(len(clusters)), key=lambda i: abs(clusters[i]['cx'] - obj['cx']))

    values = {i: [_table_number(o['text']) for o in c['cells']]
              for i, c in enumerate(clusters)}

    row_cells = []
    for row, nums, texts in candidate_rows:
        by_col = {}
        for obj in nums:
            by_col.setdefault(cluster_index(obj), []).append((_table_number(obj['text']), obj))
        # Nëse një rresht ka dy numra në të njëjtën kolonë, mbaj atë më afër qendrës.
        by_col = {i: min(cells, key=lambda x: abs(x[1]['cy'] - row['cy']))
                  for i, cells in by_col.items()}
        row_cells.append((row, by_col, texts))
    if not row_cells:
        return {}

    def close(a, b):
        return abs(a - b) <= max(0.05, 0.025 * max(abs(a), abs(b), 1.0))

    def quantity_quality(index):
        vals = [v for v in values[index] if v is not None and v > 0]
        if not vals:
            return 0.0
        cells = clusters[index]['cells']
        integerish = sum(abs(v - round(v)) < 0.01 for v in vals) / len(vals)
        small = sum(v <= 100 for v in vals) / len(vals)
        plain_integer = sum(bool(re.fullmatch(r'[-+]?\d+', c['text'].strip()))
                            for c in cells) / len(cells)
        # Një sasi e shkruar "2"/"3" është sinjal më i fortë se një çmim
        # "12.00"/"4.00" kur renditja e kolonave është e panjohur.
        median = sorted(vals)[len(vals) // 2]
        return integerish + small + 0.8 * plain_integer - 0.0005 * median

    # Mos supozo që sasia është majtas ose që çmimi është para totalit.
    # Provo të gjitha treshet dhe zgjidh atë që shpjegon më shumë rreshta me
    # kontrollin sasi × çmim = vlerë. Kjo mbulon edhe tabela me kolona të
    # renditura si Total | Çmim | Njësi | Sasi.
    triple_scores = []
    for qty_idx in range(len(clusters)):
        q_quality = quantity_quality(qty_idx)
        if q_quality < 0.45:
            continue
        for price_idx in range(len(clusters)):
            if price_idx == qty_idx:
                continue
            for amount_idx in range(len(clusters)):
                if amount_idx in (qty_idx, price_idx):
                    continue
                matches = 0
                for _row, by_col, _texts in row_cells:
                    q = by_col.get(qty_idx, (None, None))[0]
                    p = by_col.get(price_idx, (None, None))[0]
                    a = by_col.get(amount_idx, (None, None))[0]
                    if q is not None and q > 0 and p is not None and p >= 0 \
                            and a is not None and a >= 0 and close(q * p, a):
                        matches += 1
                if matches:
                    triple_scores.append((matches, q_quality, -qty_idx,
                                          -price_idx, -amount_idx,
                                          qty_idx, price_idx, amount_idx))

    if triple_scores:
        (_matches, _quality, _q, _p, _a,
         qty_idx, price_idx, amount_idx) = max(triple_scores)
    else:
        qty_candidates = [(i, quantity_quality(i), min(v for v in values[i]
                           if v is not None and v > 0))
                          for i in range(len(clusters))
                          if any(v is not None and v > 0 for v in values[i])
                          and quantity_quality(i) >= 0.45]
        if not qty_candidates:
            return {}
        qty_idx = max(qty_candidates, key=lambda x: (x[1], -x[0]))[0]
        other = [i for i in range(len(clusters)) if i != qty_idx]
        if len(other) < 2:
            return {}
        price_idx, amount_idx = other[:2]

    # Tani mbaj vetëm rreshtat ku u gjet një sasi e vlefshme.
    row_cells = [(row, by_col, texts, by_col[qty_idx][0])
                 for row, by_col, texts in row_cells
                 if qty_idx in by_col and by_col[qty_idx][0] is not None
                 and by_col[qty_idx][0] > 0]
    if not row_cells:
        return {}

    items = []
    line_amounts = []
    unit_words = {
        'pcs', 'pc', 'cope', 'cop', 'kg', 'g', 'gr', 'mg', 'l', 'lt', 'm', 'meter',
        'metra', 'ore', 'orë', 'hour', 'hours', 'uur', 'set', 'pak', 'box', 'bidon',
        'st', 'stuk', 'stuks', 'eenheid', 'unit', 'r', 'days', 'day', 'dagen', 'maand',
    }
    for row, by_col, texts, q in row_cells:
        amount = by_col.get(amount_idx, (None, None))[0]
        price = by_col.get(price_idx, (None, None))[0]
        if amount is None and price is not None:
            amount = q * price
        if price is None and amount is not None:
            price = amount / q if q else None
        if price is None or amount is None or price < 0 or amount < 0:
            continue

        unit_candidates = []
        for obj in texts:
            raw = obj['text'].strip()
            folded = _fold_key(raw)
            if not (len(raw) <= 14 and re.fullmatch(r'[A-Za-zÀ-ÿ./]+', raw)):
                continue
            distance = abs(obj['cx'] - clusters[qty_idx]['cx'])
            known = folded in unit_words
            if known or distance <= max(80.0, 4.0 * med_h):
                unit_candidates.append((0 if known else 1, distance, obj))
        unit = None
        unit_obj = None
        if unit_candidates:
            _known, _distance, unit_obj = min(unit_candidates, key=lambda x: (x[0], x[1]))
            unit = unit_obj['text'].strip()

        name_parts = [o['text'].strip(' .:-') for o in sorted(texts, key=lambda x: x['x0'])
                      if unit_obj is None or o['idx'] != unit_obj['idx']]
        name = ' '.join(x for x in name_parts if x).strip()
        if not _table_name_ok(name):
            continue
        items.append({'name': name, 'qty': q, 'unit': unit, 'price': round(price, 4)})
        line_amounts.append(amount)

    if not items:
        return {}
    gross = round(sum(line_amounts), 4)
    return {
        'items': items[:50], 'subtotal': gross, 'vat': None, 'total': gross,
        'vat_rate': None, 'currency': None,
        'header_roles': ['inferred', 'description', 'qty', 'unit_price', 'gross'],
        'table_confidence': 0.65,
    }


def _table_extract(lines):
    """Zbulon kolonat, rreshtat, artikujt dhe totalet nga kutitë e OCR-it.

    Kthen dict bosh kur tabela nuk ka sinjal të mjaftueshëm. Kjo është e
    qëllimshme: në atë rast parser-i ekzistues dhe porta e AI-së vazhdojnë të
    punojnë si më parë.
    """
    objs = []
    for idx, (text, score, box) in enumerate(lines):
        text = _clean(text)
        st = _box_stats(box)
        if text and st:
            obj = dict(st, idx=idx, text=text, score=float(score))
            obj['roles'] = _table_roles(text)
            objs.append(obj)
    if len(objs) < 3:
        return {}
    heights = [o['h'] for o in objs if o['h'] > 1]
    if not heights:
        return {}
    med_h = float(np.median(heights))
    # Kutitë dummy të PDF-së me tekst të brendshëm kanë zakonisht madhësi 1x1;
    # ato nuk duhen përdorur si koordinata reale.
    if med_h < 3 or max(o['x1'] for o in objs) - min(o['x0'] for o in objs) < 40:
        return {}

    headers = [o for o in objs if o['roles'] & _TABLE_STRUCTURAL]
    if not headers:
        return _table_infer_from_rows(objs, med_h)
    headers.sort(key=lambda o: (o['cy'], o['x0']))
    # Mos lejo se rreshti real i header-it: një emër firme si "Services"
    # mund të marrë rolin description, por nuk duhet të bashkohet me tabelën.
    window = max(45.0, 3.0 * med_h)
    seed = None
    seed_group = []
    for candidate in headers:
        group = [o for o in headers if abs(o['cy'] - candidate['cy']) <= window]
        roles = set().union(*(o['roles'] for o in group)) if group else set()
        if len(roles & _TABLE_STRUCTURAL) >= 3 and ('qty' in roles or 'unit_price' in roles):
            seed, seed_group = candidate, group
            break
    if seed is None:
        return _table_infer_from_rows(objs, med_h)

    # Titujt me dy rreshta (p.sh. "Çmimi për njësi" / "pa TVSH") janë pjesë
    # e të njëjtit bllok; përmbledhja poshtë tabelës është jashtë këtij kufiri.
    # Gjejmë rreshtin e parë me të paktën dy qeliza numerike pas titujve, që
    # një emër artikulli si "Service" të mos merret gabimisht si header.
    header_ceiling = seed['cy'] + max(60.0, 3.0 * med_h)
    data_start_cy = None
    row_probe_tol = max(1.6 * med_h, 10.0)
    probe_rows = []
    for obj in sorted(objs, key=lambda x: (x['cy'], x['x0'])):
        if not probe_rows or abs(obj['cy'] - probe_rows[-1]['cy']) > row_probe_tol:
            probe_rows.append({'cy': obj['cy'], 'items': [obj]})
        else:
            probe_rows[-1]['items'].append(obj)
            probe_rows[-1]['cy'] = sum(x['cy'] for x in probe_rows[-1]['items']) / len(probe_rows[-1]['items'])
    for row in probe_rows:
        if row['cy'] <= seed['cy'] + max(1.0, 0.3 * med_h):
            continue
        if sum(1 for o in row['items'] if _table_number(o['text']) is not None) >= 2:
            data_start_cy = row['cy']
            break
    if data_start_cy is not None:
        header_ceiling = min(header_ceiling,
                             data_start_cy - max(1.0, 0.2 * med_h))
    header_floor = seed['cy'] - max(2.0 * med_h, 20.0)
    header_group = [o for o in headers
                    if header_floor <= o['cy'] <= header_ceiling
                    and (not _table_summary_key(o['text'])
                         or abs(o['cy'] - seed['cy']) <= max(2.5 * med_h, 30.0))]
    roles_present = set().union(*(o['roles'] for o in header_group))
    if len(roles_present & _TABLE_STRUCTURAL) < 3:
        return {}
    anchors = {}
    for role in _TABLE_STRUCTURAL:
        xs = [o['cx'] for o in header_group if role in o['roles']]
        if xs:
            anchors[role] = float(np.median(xs))
    numeric_roles = [r for r in ('qty', 'unit_price', 'net', 'vat', 'gross') if r in anchors]
    if 'qty' not in anchors or len(numeric_roles) < 2:
        return {}
    header_bottom = max(o['y1'] for o in header_group)
    data = [o for o in objs if o['cy'] >= header_bottom - max(2.0, 0.3 * med_h)]
    if not data:
        return {}

    def value_role(obj):
        if not numeric_roles:
            return None
        return min(numeric_roles, key=lambda r: abs(obj['cx'] - anchors[r]))

    header_ids = {o['idx'] for o in header_group}
    summary_labels = [o for o in data
                      if o['idx'] not in header_ids and _table_summary_key(o['text'])]
    summary_y = min((o['cy'] for o in summary_labels), default=None)
    if summary_y is None:
        row_data = data
    else:
        # Mos e përdor rreshtin "Shuma" si artikull; vlerat e tij lexohen më poshtë.
        row_data = [o for o in data if o['cy'] < summary_y - max(1.0, 0.15 * med_h)]

    number_cache = {}
    currency_cache = {}
    for o in data:
        number_cache[o['idx']] = _table_number(o['text'])
        currency_cache[o['idx']] = _currency_token(o['text'], allow_l=True)

    # Kur dokumenti shfaq edhe monedhën bazë edhe kundërvlerën (p.sh. EUR dhe
    # LEK), zgjidh monedhën e parë të përmbledhjes si monedhën e faturës dhe
    # mos e zëvendëso më poshtë me një konvertim tjetër.
    summary_labels.sort(key=lambda o: (o['cy'], o['x0']))
    # Përmbledhja është një rresht etiketë + vlerë; dritarja nuk duhet të
    # përfshijë tabelën e TVSH-së që ndodhet disa rreshta më sipër.
    summary_tol = max(min(2.5 * med_h, 24.0), 14.0)
    summary_currency = None
    for label in summary_labels:
        nearby = [o for o in data if abs(o['cy'] - label['cy']) <= summary_tol]
        explicit = [currency_cache[o['idx']] for o in nearby if currency_cache[o['idx']]]
        if explicit:
            summary_currency = explicit[0]
            break

    # Sasia është sinjali më i mirë për një rresht artikulli. Rreshti i emrit
    # mund të jetë pak më lart, prandaj përdorim një dritare rreth saj.
    qty_cells = [o for o in row_data
                 if number_cache[o['idx']] is not None and value_role(o) == 'qty'
                 and number_cache[o['idx']] is not None and number_cache[o['idx']] > 0]
    qty_cells.sort(key=lambda o: o['cy'])
    row_tol = max(2.3 * med_h, 18.0)

    def row_owner(obj):
        """Lidh një kuti me sasinë e rreshtit; emri zakonisht është sipër saj."""
        if not qty_cells:
            return None
        # Përshkrimi i rreshtit të dytë mund të jetë më afër sasisë së parë
        # për shkak të fontit të vogël; zgjidh sasinë e parë poshtë tij.
        below = [q for q in qty_cells if q['cy'] >= obj['cy'] - 0.4 * med_h]
        if below:
            q = min(below, key=lambda x: x['cy'])
            if q['cy'] - obj['cy'] <= row_tol:
                return q['idx']
        q = min(qty_cells, key=lambda x: abs(x['cy'] - obj['cy']))
        return q['idx'] if abs(q['cy'] - obj['cy']) <= row_tol else None

    item_rows = []
    for q in qty_cells:
        group = [o for o in row_data if row_owner(o) == q['idx']]
        name_candidates = []
        for o in group:
            if o['idx'] == q['idx'] or number_cache[o['idx']] is not None:
                continue
            if o['roles'] & _TABLE_STRUCTURAL:
                # Emrat realë mund të jenë "Service", "Product" ose
                # "Description" dhe prapë të ndodhen në kolonën e përshkrimit;
                # pas kufizimit te rreshtat e të dhënave nuk i heqim verbërisht.
                description_cell = (
                    'description' in o['roles'] and 'description' in anchors
                    and abs(o['cx'] - anchors['description']) <= max(2.0 * row_tol, 35.0)
                )
                if not description_cell:
                    continue
            fragment_ok = bool(re.fullmatch(r'\d{1,5}[A-Za-zÀ-ÿ]{1,8}', o['text'].strip()))
            if _table_name_ok(o['text']) or fragment_ok:
                # Njësia e shkurtër (p.sh. "R", "KG", "COP") nuk është emër.
                if len(o['text'].strip()) <= 8 and 'unit' in anchors:
                    if abs(o['cx'] - anchors['unit']) <= max(25.0, 2.5 * med_h):
                        continue
                if 'unit_price' in anchors and o['cx'] > anchors['unit_price'] + row_tol:
                    continue
                # Kur ka kolonë kodi, kufizo emrin te zona mes përshkrimit dhe
                # njësisë (p.sh. KLAJDI: Kodi është në kolonën menjëherë djathtas).
                if 'description' in anchors and 'unit' in anchors and anchors['unit'] > anchors['description']:
                    left = anchors['description'] - row_tol
                    right = (anchors['description'] + anchors['unit']) / 2.0
                    if not left <= o['cx'] <= right:
                        continue
                name_candidates.append(o)
        if not name_candidates:
            continue
        # OCR-i mund ta ndajë emrin në disa kuti/rreshta ("Tray", "Substrate",
        # "70L"). Bashko vetëm kandidatët brenda zonës së përshkrimit dhe të
        # të njëjtit rresht të sasisë.
        name_candidates.sort(key=lambda o: (o['cy'], o['x0']))
        name_indices = {o['idx'] for o in name_candidates}
        name = ' '.join(o['text'].strip(' .:-') for o in name_candidates).strip()
        name = re.sub(r'^\s*\d{1,3}[.)-]?\s+', '', name).strip(' .:-')
        if not _table_name_ok(name):
            longest = max(name_candidates, key=lambda o: len(o['text']))
            name = re.sub(r'^\s*\d{1,3}[.)-]?\s+', '', longest['text']).strip(' .:-')
            name_indices = {longest['idx']}
        if not _table_name_ok(name):
            continue

        values = {}
        for o in group:
            val = number_cache[o['idx']]
            if val is None:
                continue
            role = value_role(o)
            if role is None:
                continue
            # Në të njëjtën kolonë ruaj qelizën më pranë qendrës së sasisë.
            old = values.get(role)
            distance = abs(o['cy'] - q['cy'])
            if old is None or distance < old[1]:
                values[role] = (val, distance)
        qty = number_cache[q['idx']]
        price = values.get('unit_price', (None, 0))[0]
        net = values.get('net', (None, 0))[0]
        vat = values.get('vat', (None, 0))[0]
        gross = values.get('gross', (None, 0))[0]
        if price is None:
            base = net if net is not None else gross
            if base is not None and qty:
                price = base / qty
        if price is None or price < 0:
            continue

        unit = None
        unit_candidates = []
        for o in group:
            if any(ch.isdigit() for ch in o['text']) or not re.search(r'[A-Za-zÀ-ÿ]', o['text']):
                continue
            if o['idx'] in name_indices or len(o['text'].strip()) > 20:
                continue
            if 'unit' in anchors:
                unit_candidates.append((abs(o['cx'] - anchors['unit']), o['text'].strip()))
        if unit_candidates:
            unit = min(unit_candidates, key=lambda x: x[0])[1]

        item = {'name': name, 'qty': qty, 'unit': unit,
                'price': round(price, 4)}
        item_rows.append({'item': item, 'net': net, 'vat': vat, 'gross': gross})

    # Vlerat e rreshtit janë burim i mirë për përmbledhjen, por përparësi kanë
    # vlerat e shtypura në rreshtin "Shuma".
    summary = {}
    for label in summary_labels:
        nearby = [o for o in data if abs(o['cy'] - label['cy']) <= summary_tol]
        nearby_currencies = {currency_cache[o['idx']] for o in nearby
                             if currency_cache[o['idx']]}
        # Nëse etiketa është pranë një shume në monedhë tjetër, është rreshti
        # i kundërvlerës dhe nuk duhet të përziejë numrat e tabelës së TVSH-së.
        if (summary_currency and nearby_currencies
                and summary_currency not in nearby_currencies):
            continue
        # Një qelizë që ka EUR/LEK e përcakton vetë monedhën; qelizat pa
        # prapashtesë lejohen si pjesë e së njëjtës përmbledhje.
        allowed = lambda o: (summary_currency is None
                             or currency_cache[o['idx']] in (None, summary_currency))
        for role in numeric_roles:
            vals = [(abs(o['cy'] - label['cy']), number_cache[o['idx']], o)
                    for o in nearby if number_cache[o['idx']] is not None
                    and allowed(o) and value_role(o) == role]
            if vals:
                vals.sort(key=lambda x: x[0])
                summary.setdefault(role, vals[0][1])
        key = _fold_key(label['text'])
        nearby_numbers = [(abs(o['cy'] - label['cy']), abs(o['cx'] - label['cx']),
                           number_cache[o['idx']])
                          for o in nearby if number_cache[o['idx']] is not None
                          and allowed(o)]
        # Në disa formate përmbledhja vendos "Total pa TVSH", "TVSH" dhe
        # "Total me TVSH" në të njëjtën kolonë vizuale. Etiketa, jo vetëm
        # ankorat e tabelës, përcakton rolin matematikor.
        if ('totalpa' in key or 'totalipa' in key or 'totalsansvat' in key) and nearby_numbers:
            summary['net'] = min(nearby_numbers, key=lambda x: (x[0], x[1]))[2]
        elif ('totalme' in key or 'totalime' in key or 'totalinclvat' in key) and nearby_numbers:
            summary['gross'] = min(nearby_numbers, key=lambda x: (x[0], x[1]))[2]
        # Në disa fatura "Total TVSH" ka vlerën në kolonën e majtë, jo nën
        # ankorën TVSH; lidhja me etiketën është më e besueshme në atë rast.
        # "Total pa/me TVSH" janë etiketa neto/gross, jo shuma e TVSH-së.
        is_net_label = ('totalpa' in key or 'totalipa' in key or 'totalsansvat' in key)
        is_gross_label = ('totalme' in key or 'totalime' in key or 'totalinclvat' in key)
        if 'tvsh' in key and not (is_net_label or is_gross_label) and nearby_numbers:
            summary['vat'] = min(nearby_numbers, key=lambda x: (x[0], x[1]))[2]
        if (('totali' in key or key in ('total', 'grandtotal', 'amountdue'))
                and not ('totalpa' in key or 'totalipa' in key or 'totalme' in key or 'totalime' in key)):
            vals = [number_cache[o['idx']] for o in nearby
                    if number_cache[o['idx']] is not None]
            if vals:
                summary['gross'] = max(vals)

    net = summary.get('net')
    vat = summary.get('vat')
    gross = summary.get('gross')
    if net is None:
        vals = [r['net'] for r in item_rows if r['net'] is not None]
        net = round(sum(vals), 4) if vals else None
    if vat is None:
        vals = [r['vat'] for r in item_rows if r['vat'] is not None]
        vat = round(sum(vals), 4) if vals else None
    if gross is None:
        vals = [r['gross'] for r in item_rows if r['gross'] is not None]
        gross = round(sum(vals), 4) if vals else None
    if net is None and gross is not None and vat is not None and gross >= vat:
        net = round(gross - vat, 4)
    if vat is None and gross is not None and net is not None and gross >= net:
        vat = round(gross - net, 4)

    if not item_rows and not any(v is not None for v in (net, vat, gross)):
        return {}
    return {'items': [r['item'] for r in item_rows[:50]],
            'subtotal': net, 'vat': vat, 'total': gross,
            'vat_rate': (round(vat / net * 100) if vat is not None and net else None),
            'currency': summary_currency,
            'header_roles': sorted(roles_present),
            'table_confidence': round(min(1.0, 0.35 + 0.10 * len(roles_present)
                                         + 0.15 * min(1, len(item_rows))), 3)}


def parse(lines):
    """lines = [(tekst, score, box), ...] -> dict i strukturuar"""
    texts = [( _clean(t), s, b) for t, s, b in lines if _clean(t)]
    full  = ' \n'.join(t for t, _, _ in texts)
    low   = full.lower()

    out = {
        'vendor': None, 'buyer': None, 'date': None, 'total': None,
        'subtotal': None, 'vat': None, 'vat_rate': None, 'liter': None,
        'pricePerL': None, 'plate': None, 'invoiceNo': None, 'nuis': None,
        'buyerNuis': None, 'currency': None, 'items': [], 'ocrText': full,
        'table_confidence': 0.0, 'confidence': 0.0, 'lineCount': len(texts),
        # Gjurmë e lexueshme për UI/audit: nuk mjafton që një fushë të jetë
        # jo-bosh; ruajmë nëse erdhi nga tabela, rikonsilimi financiar apo
        # një heuristikë tekstuale.
        'provenance': {}, 'fieldConfidence': {},
    }
    out['confidence'] = round(sum(s for _, s, _ in texts) / len(texts), 3) if texts else 0.0

    # --- Furnitori: rreshti i parë që duket emër firmë (jo etiketë/titull) ---
    _VENDOR_LABELS = ('shites', 'shitës', 'shitesi', 'bleresi', 'blerësi', 'seller', 'buyer')
    _VENDOR_BAD = re.compile(
        r'^(rr\.?\s|rr\.?$|rruga|adresa|str\.?\s|str\.?$|rrethi|komuna|fshati|'
        r'lagjja|zona\s|bashkia|ap\.\s*\d|p\.\s*\d|shk\.\s*\d|tiran[ëe]\b|'
        r'tel\.?[\s\d]|telefon|fax|www\.|https?://|[\w.+-]+@)'
        r'|\b(vlefta|vlera|sasia|çmimi|cmimi|njesia|njësia|pershkrimi|'
        r'data|nipt|ora|monedha|adresa|telefoni|email|web)\b')
    def _vendor_ok(t):
        tl = t.lower().strip()
        if not (bool(re.search(r'[A-Za-z]{3}', t)) and not DATE_RE.search(t)
                and not any(w in tl for w in TOTAL_WORDS + VAT_WORDS)
                and len(t) <= 60 and ':' not in t
                and 'fatur' not in tl and 'invoice' not in tl
                and tl not in _VENDOR_LABELS):
            return False
        if _VENDOR_BAD.search(tl):
            return False
        if tl in {'false', 'true', 'cash', 'eur', 'all', 'lek', 'transportuesi'}:
            return False
        if any(term in _fold_key(t) for term in (
                'llogarietransaksionit', 'pagesa ne llogari', 'payment',
                'account', 'bank', 'swift', 'iban', 'operatori', 'kodivendit')):
            return False
        # Disa template fiskale shtypin fushën bosh si "(Emer, mbiemer,
        # firme)". Ajo nuk duhet të fitojë ndaj logos/emrit të vërtetë.
        if (',' in t or '(' in t or ')' in t) and re.search(
                r'\b(?:e?mer|biemer|mbiemer|fime|firme)\b', tl):
            return False
        return True

    domain_keys = set()
    for t, _, _ in texts:
        m = re.search(r'(?:@|\bwww\.)\s*([a-z0-9][a-z0-9-]{1,40})\s*\.', t, re.I)
        if m:
            domain_keys.add(_fold_key(m.group(1)))

    def _company_name(t):
        return bool(re.search(
            r'\b(SHPK|SH\.P\.K|SH\.PK|SH\.A|LLC|L\.L\.C|LTD|PLC|DOOEL|DOO|GMBH|INC)\b',
            t, re.I))

    # Etiketë e drejtpërdrejtë: "Emri i Shitesit: VINA PACK SHPK",
    # "SHITESI: Sali Elektrik sh.p.k" ose etiketa më vete me vlerën poshtë.
    if not out['vendor']:
        for i, (t, _, _) in enumerate(texts):
            m = re.match(
                r'^\s*(?:(?:emri\s*i\s*)?shit[eë]s\w*|seller\w*)\s*:?\s*(.*)$',
                t, re.I)
            if not m:
                continue
            candidates = []
            cand = re.sub(r'\s*["“”«»]\s*', ' ', m.group(1)).strip(' :,-')
            if cand and _vendor_ok(cand):
                candidates.append(cand)
            for tt, _, _ in texts[i + 1:i + 9]:
                if _tax_id_in(tt) or tt.rstrip().endswith(':'):
                    continue
                if _vendor_ok(tt):
                    candidates.append(tt.strip())
            if candidates:
                # Domaini dhe forma ligjore janë më të forta se vlera e blerësit
                # që mund të ndodhet mes etiketës dhe emrit të shitësit.
                out['vendor'] = next(
                    (c for c in candidates if _fold_key(c) in domain_keys), None)
                if not out['vendor']:
                    out['vendor'] = next((c for c in candidates if _company_name(c)),
                                         candidates[0])
                break

    def _tax_value_at(index):
        """Lexon ID-në edhe kur OCR-i e ka ndarë etiketën NIPT nga vlera."""
        if index < 0 or index >= len(texts):
            return None
        raw = texts[index][0].strip()
        direct = _tax_id_in(raw)
        if direct:
            return direct
        compact = re.sub(r'\s+', '', raw).upper()
        m = NUIS_RE.fullmatch(compact)
        if m:
            return m.group(1)
        if index > 0 and re.search(r'(?:nipt|tax\s*id|nuis|nus|id)\s*[:./-]?\s*$',
                                  texts[index - 1][0], re.I):
            if re.fullmatch(r'[A-Z]{1,3}[A-Z0-9]{7,24}', compact) and re.search(r'\d', compact):
                return compact
        return None

    def _party_role(text):
        """Klasifikon një etiketë pale pa u varur nga renditja e rreshtave."""
        key = _fold_key(text)
        if not key:
            return None
        vendor_terms = ('shites', 'seller', 'supplier', 'vendor', 'furnitor',
                        'fournisseur', 'lieferant', 'leverancier', 'verkooper')
        buyer_terms = ('bleres', 'buyer', 'customer', 'client', 'klant', 'afnemer',
                       'consignee', 'destinatar', 'klient')
        if any(term in key for term in vendor_terms):
            return 'vendor'
        if any(term in key for term in buyer_terms):
            return 'buyer'
        return None

    def _entity_ok(text):
        """Emër pale i mundshëm; përjashton shërbimet/metadata bankare."""
        if not _vendor_ok(text):
            return False
        key = _fold_key(text)
        if key in {'false', 'true', 'none', 'null', 'cash', 'eur', 'all', 'lek',
                   'transportuesi', 'bleresi', 'shitesi', 'seller', 'buyer'}:
            return False
        if any(term in key for term in (
                'llogarietransaksionit', 'pagesa', 'payment', 'account', 'bank',
                'swift', 'iban', 'operatori', 'operator', 'kodivendit',
                'qrcode', 'fatureelektronike', 'platformaqendrore')):
            return False
        if re.fullmatch(r'[A-Z]?\d{4,}', text.strip(), re.I):
            return False
        return True

    def _party_from_geometry(role):
        """Gjen emrin dhe NIPT-in duke lidhur etiketën me qelizën përkatëse.

        Faturat Financa 5.0 shpesh renditen si: ``Emri i shitësit`` (majtas),
        vlera e shitësit (djathtas), pastaj blerësi, ndërsa ekstraktori PDF i
        rendit sipas glyph-eve. Koordinata e së njëjtës rresht është sinjali
        kryesor dhe jo rendi i tekstit.
        """
        entries = []
        for idx, (text, score, box) in enumerate(texts):
            st = _box_stats(box)
            if st:
                entries.append(dict(st, idx=idx, text=text, score=score,
                                    role=_party_role(text)))
        labels = [o for o in entries if o['role'] == role]
        if not labels:
            return None
        heights = [o['h'] for o in entries if o['h'] > 1]
        med_h = float(np.median(heights)) if heights else 12.0
        # Qeliza në të njëjtin rresht ka zakonisht baseline të përbashkët;
        # një rresht adrese poshtë nuk duhet të fitojë vetëm nga afërsia.
        same_tol = max(0.85 * med_h, 8.0)
        below_tol = max(5.5 * med_h, 65.0)
        candidates = []
        generic_labels = [o for o in entries
                          if _fold_key(o['text']).rstrip(':') in ('emri', 'emritregtar', 'name', 'companyname')]
        for label in labels:
            raw = label['text']
            inline = ''
            if ':' in raw:
                inline = raw.split(':', 1)[1].strip(' :,-')
            if inline and _entity_ok(inline):
                candidates.append((108.0, inline, label, label))
            # Vlera në të njëjtin rresht, zakonisht në të djathtë të etiketës.
            for value in entries:
                if value['idx'] == label['idx'] or value['role']:
                    continue
                if not _entity_ok(value['text']):
                    continue
                dy = abs(value['cy'] - label['cy'])
                horizontal_gap = value['x0'] - label['x1']
                if (dy <= same_tol and value['x1'] >= label['x0'] - 8.0
                        and horizontal_gap <= max(220.0, 8.0 * med_h)):
                    candidates.append((96.0 - min(20.0, abs(horizontal_gap) * 0.03),
                                       value['text'].strip(' :,-'), label, value))
            # Formati elektronik ka një bllok "Shitës -> Emri -> vlera".
            for gl in generic_labels:
                if not (label['cy'] - same_tol <= gl['cy'] <= label['cy'] + below_tol):
                    continue
                for value in entries:
                    if value['idx'] == gl['idx'] or value['role'] or not _entity_ok(value['text']):
                        continue
                    if abs(value['cy'] - gl['cy']) <= same_tol and value['x1'] >= gl['x0'] - 8.0:
                        candidates.append((86.0 - abs(gl['cy'] - label['cy']) * 0.08,
                                           value['text'].strip(' :,-'), label, value))
            # Etiketa më vete me emrin poshtë (fallback gjeometrik).
            for value in entries:
                if value['idx'] == label['idx'] or value['role'] or not _entity_ok(value['text']):
                    continue
                dy = value['cy'] - label['cy']
                if (0 < dy <= below_tol
                        and abs(value['x0'] - label['x0']) <= max(180.0, 10.0 * med_h)):
                    candidates.append((68.0 - dy * 0.05, value['text'].strip(' :,-'), label, value))
        if not candidates:
            return None
        # Emri ligjor është më i fortë se një fragment adrese/etikete me të
        # njëjtën distancë.
        candidates.sort(key=lambda x: (x[0], 1 if _company_name(x[1]) else 0, len(x[1])), reverse=True)
        best_score, name, label, value = candidates[0]
        tax = None
        tax_dist = None
        for idx, (text, _score, box) in enumerate(texts):
            tid = _tax_value_at(idx)
            st = _box_stats(box)
            if not tid or not st:
                continue
            if st['cy'] < label['cy'] - same_tol or st['cy'] - value['cy'] > below_tol * 1.5:
                continue
            dist = abs(st['cy'] - value['cy']) + 0.08 * abs(st['cx'] - value['cx'])
            if tax_dist is None or dist < tax_dist:
                tax, tax_dist = tid, dist
        return {'name': name, 'tax': tax, 'score': best_score}

    anchored_vendor = _party_from_geometry('vendor')
    anchored_buyer = _party_from_geometry('buyer')
    if anchored_vendor:
        out['vendor'] = anchored_vendor['name']
        if anchored_vendor.get('tax'):
            out['nuis'] = anchored_vendor['tax']
    if anchored_buyer:
        out['buyer'] = anchored_buyer['name']
        if anchored_buyer.get('tax'):
            buyer_tax = re.sub(r'\s+', '', str(anchored_buyer['tax'])).upper()
            if re.fullmatch(r'[A-Z]\d{8}I', buyer_tax):
                buyer_tax = buyer_tax[:-1] + '1'
            out['buyerNuis'] = buyer_tax

    def _buyer_label_match(text):
        return re.match(
            r'^\s*(?:(?:emri\s+i\s*)?bler[eë]si|buyer|customer|client|klant|'
            r'afnemer|consignee|destinatar)\w*\s*:?\s*(.*)$',
            str(text or ''), re.I)

    def _buyer_tax_normalize(value):
        # OCR-i i faturës reale e lexon shpesh shifrën e fundit "1" si "I".
        # Korrigjo vetëm këtë paqartësi të qartë në një ID me prefiks + 8 shifra.
        value = re.sub(r'\s+', '', str(value or '')).upper()
        if re.fullmatch(r'[A-Z]\d{8}I', value):
            return value[:-1] + '1'
        return value or None

    # Blloku i blerësit ruhet veçmas nga shitësi: emri me SHPK nuk është më
    # fallback për furnitorin, ndërsa NIPT-i i tij lidhet me etiketën BLERËSI.
    buyer_anchors = []
    for i, (text, _, _) in enumerate(texts):
        match = _buyer_label_match(text)
        if match:
            buyer_anchors.append((i, match.group(1).strip(' :,-')))
    for i, inline in buyer_anchors:
        if out['buyer']:
            break
        stop = min(len(texts), i + 20)
        candidates = []
        if inline and _vendor_ok(inline):
            candidates.append(inline)
        buyer_tax = None
        for j in range(i, stop):
            current = texts[j][0].strip()
            if j > i and (re.match(r'^\s*(?:shites\w*|seller\w*)\s*:', current, re.I)
                          or _buyer_label_match(current)):
                break
            tax = _tax_value_at(j)
            if tax:
                buyer_tax = _buyer_tax_normalize(tax)
                continue
            if j == i or current.rstrip().endswith(':'):
                continue
            if _vendor_ok(current):
                candidates.append(current)
        if candidates:
            out['buyer'] = next((c for c in candidates if _company_name(c)), candidates[0])
        if buyer_tax:
            out['buyerNuis'] = buyer_tax
        if out['buyer'] or out['buyerNuis']:
            break

    # Blloku i shitësit zakonisht ka emrin menjëherë para rreshtit NIPT/Id.
    # Etiketa dhe vlera mund të jenë dy kuti të ndryshme, prandaj ID-ja
    # kërkohet edhe si qelizë më vete para fallback-ut me SHPK/LLC.
    if not out['vendor']:
        for i, (_t, _, _) in enumerate(texts):
            if not _tax_value_at(i):
                continue
            for j in range(i - 1, max(-1, i - 7), -1):
                cand = texts[j][0].strip()
                if _vendor_ok(cand):
                    out['vendor'] = cand
                    break
            if out['vendor']:
                break

    # Logoja mund të jetë e ngjitur ose e ndarë gabimisht nga resplit, ndërsa
    # domain-i i email-it/web-it e jep emrin pa dykuptimësi (ARGOPA K → ARGOPAK).
    if not out['vendor']:
        domains = []
        for t, _, _ in texts:
            m = re.search(r'(?:@|\bwww\.)\s*([a-z0-9][a-z0-9-]{1,40})\s*\.', t, re.I)
            if m:
                domains.append(_fold_key(m.group(1)))
        for domain in domains:
            matches = [(len(re.findall(r'\s+', t)), i, t) for i, (t, _, _) in enumerate(texts)
                       if _vendor_ok(t) and _fold_key(t) == domain]
            if matches:
                matches.sort(key=lambda x: (x[0], x[1]))
                out['vendor'] = matches[0][2]
                break

    # Emër firmë me shërbim ligjor (SHPK etj.) — sinjali më i fortë vetëm
    # kur nuk u gjet më herët një shitës i ankoruar me NIPT/domain/etiketë.
    # Përndryshe emri i blerësit (shpesh me "SHPK") mund të mbishkruajë
    # furnitorin e gjetur në krye të dokumentit.
    if not out['vendor']:
        for t, s, b in texts[:25]:
            tl = t.lower()
            if 'bank' in tl or 'banka' in tl:
                continue
            if _vendor_ok(t) and re.search(
                    r'\b(SHPK|SH\.P\.K|SH\.PK|SH\.A|LLC|L\.L\.C|LTD|PLC|DOOEL|DOO|GMBH|INC)\b', t, re.I):
                out['vendor'] = t
                break
    if not out['vendor']:
        for t, s, b in texts[:4]:
            if _vendor_ok(t):
                out['vendor'] = t
                break
    # Emri i shitësit pasohet nga rreshti i adresës (jo etiketë me ":")
    if not out['vendor']:
        for i in range(len(texts) - 1):
            t, nxt = texts[i][0], texts[i + 1][0]
            if ':' in nxt:
                continue
            if _vendor_ok(t) and re.match(
                    r'(adresa|rruga|rr\.|rrethi|fshati|komuna|lagjja|zona|km[\s\-]|bashkia|str\.|kd\s)',
                    nxt.lower().lstrip()):
                out['vendor'] = t
                break
    # Blloku "Shitës: Emri / NIPT / Adresa" → emri 1-2 rreshta para NIPT-it
    if not out['vendor']:
        for i in range(len(texts) - 2):
            t = texts[i][0]
            if not _vendor_ok(t):
                continue
            for j in (i + 1, i + 2):
                if NUIS_RE.fullmatch(texts[j][0].strip()):
                    out['vendor'] = t
                    break
            if out['vendor']:
                break

    # --- Data: ISO (2026-11-30) pari, pastë D/M/Y ---
    m = ISO_DATE_RE.search(full)
    if m:
        y, mo, d = m.group(1), m.group(2), m.group(3)
        try:
            if 1 <= int(d) <= 31 and 1 <= int(mo) <= 12:
                out['date'] = f"{y}-{int(mo):02d}-{int(d):02d}"
        except ValueError:
            pass
    if out['date'] is None:
        # Përparësi ka etiketa e datës së faturës; "Af. Pagesës" dhe
        # "Ora e furnizimit" nuk duhet ta zëvendësojnë atë.
        date_values = []
        for i, (t, _, _) in enumerate(texts):
            key = _fold_key(t)
            if not (key in ('data', 'date', 'datum') or key.startswith('data')):
                continue
            for tt, _, _ in texts[i:i + 4]:
                m = DATE_RE.search(tt)
                if m:
                    date_values.append(m)
                    break
        candidates = date_values or [m for t, _, _ in texts if (m := DATE_RE.search(t))]
        for m in candidates:
            d, mo, y = m.group(1), m.group(2), m.group(3)
            if len(y) == 2:
                y = ('20' if int(y) < 70 else '19') + y
            try:
                if 1 <= int(d) <= 31 and 1 <= int(mo) <= 12:
                    out['date'] = f"{y}-{int(mo):02d}-{int(d):02d}"
                    break
            except ValueError:
                pass

    # --- Numri i faturës / NUIS ---
    # Etiketë "numri i faturës" → vlera në të njëjtin ose rreshtat pasardhës
    def _inv_from_label():
        for i, (t, _, _) in enumerate(texts):
            tl = t.lower()
            if not (re.search(r'num\w*\s*i\s*fatur', tl)
                    or re.match(r'^\s*nr\.?\s*(?:i\s*)?fatur\w*', tl)):   # "Nr. Fature" / "Nr i Fatures"
                continue
            for tt, _, _ in texts[i:i + 16]:
                if DATE_RE.search(tt) or ISO_DATE_RE.search(tt):
                    continue
                for w in tt.split():
                    w = w.strip('.,:;()')
                    if re.fullmatch(r'(?=[A-Z0-9/\-]*\d)[A-Z0-9/\-]{2,20}', w, re.I):
                        return w
        return None
    inv_lbl = _inv_from_label()
    if inv_lbl:
        out['invoiceNo'] = inv_lbl
    else:
        m = INV_RE.search(full)
        if m:
            out['invoiceNo'] = m.group(1).strip(':/')
    # NIPT-i kërkohet pranë emrit të shitësit; kjo mbështet edhe ID-të
    # maqedonase si MK4030008026816, jo vetëm NIPT-in shqiptar 10-shifror.
    seller_tax = None
    vendor_key = _fold_key(out.get('vendor'))
    seller_tax_anchors = []
    for i, (t, _, _) in enumerate(texts):
        folded = _fold_key(t)
        exact_vendor = bool(vendor_key and folded == vendor_key)
        nearby_vendor = bool(vendor_key and vendor_key in folded and 'bank' not in t.lower())
        is_seller_label = bool(re.match(r'^\s*(?:shites\w*|seller\w*)\s*:?', t, re.I))
        if exact_vendor:
            priority = 0
        elif nearby_vendor:
            priority = 1
        elif is_seller_label:
            priority = 2
        else:
            continue
        seller_tax_anchors.append((priority, i))
    for _, i in sorted(seller_tax_anchors):
        for j in range(i, min(i + 20, len(texts))):
            if j > i and _buyer_label_match(texts[j][0]):
                break
            seller_tax = _tax_value_at(j)
            if seller_tax:
                break
        if seller_tax:
            break
    if seller_tax and not (anchored_vendor and out.get('nuis')):
        out['nuis'] = seller_tax
    elif not out.get('nuis'):
        m = NUIS_RE.search(full.replace(' ', ''))
        if m:
            out['nuis'] = m.group(1)
        else:
            # Në mungesë të një etikete shitësi, përdor vetëm ID-në e parë
            # të etiketuar NIPT/Id; jo çdo numër identifikimi në dokument.
            for tt, _, _ in texts:
                candidate = _tax_id_in(tt)
                if candidate:
                    out['nuis'] = candidate
                    break

    # --- Totali, nëntotali, TVSH ---
    # Rregull: TOTALI = shuma më e madhe NË FUNDIN e dokumentit, ose vlera pas fjalës "TOTALI".
    # (kurrë numri i NUIS-it, datës, ose numrit të faturës)
    def _money_in(t):
        """Kthen numrin monetar në rresht: 52,740.00 / 1.234,56 / 12.50 (jo numra ID)."""
        # Përshkrimi mund të ketë përmasa me pikë dhe presje; ato nuk janë çmime.
        # Edhe datat nuk duhet të konkurrojnë me totalin (p.sh. 27.11.2026).
        t = ISO_DATE_RE.sub(' ', t)
        t = DATE_RE.sub(' ', t)
        t = re.sub(r'\d+(?:[.,]\d+)?\s*[xX×*]\s*\d+(?:[.,]\d+)?', ' ', t)
        cands = re.findall(
            r'\b\d{1,3}(?: \d{3})+[.,]\d{1,2}\b'
            r'|\b\d{1,3}(?:[.,]\d{3})+[.,]\d{1,2}\b'
            r'|\b\d{1,3}(?:[.,]\d{3})+\b'
            r'|\d+[.,]\d{2}\b', t)
        if cands:
            return _num(cands[-1])
        return None

    # Faturë elektronike: "Totali per tu paguar" → vlera më e madhe brenda 15 rreshtave
    for i, (t, _, _) in enumerate(texts):
        if 'tu paguar' in t.lower():
            cands = []
            val = _money_in(t)
            if val is not None:
                cands.append(val)
            for j in range(i + 1, min(i + 16, len(texts))):
                mv = _money_in(texts[j][0])
                if mv is not None:
                    cands.append(mv)
            if cands:
                out['total'] = max(cands)
            break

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
            # grup etiketash ("Vlera e TVSH-së" → norma, baza, vlera): vlera e fundit
            if 'vlera e tvsh' in tl:
                lastv = None
                for j in range(i + 1, min(i + 4, len(texts))):
                    mv = _money_in(texts[j][0])
                    if mv is not None:
                        lastv = mv
                if lastv is not None:
                    val = lastv
            out['vat'] = val
            mr = re.search(r'(\d{1,2})\s*%', t)
            if mr:
                out['vat_rate'] = int(mr.group(1))
        elif any(w in tl for w in TOTAL_WORDS) and out['total'] is None:
            out['total'] = val

    # Platforma Qendrore e Faturave (DPT): blloku i vlerave "X,XX ALL"
    # (neto, pa TVSH, TVSH, me TVSH, paguar, mbetur)
    if 'shuma totale me tvsh' in low:
        vals = []
        for t, _, _ in texts:
            m = re.match(r'^([\d][\d ]*[.,]\d{2})\s*ALL\s*$', t.strip(), re.I)
            if m:
                vals.append(_money_in(m.group(1)))
        if len(vals) >= 4 and all(v is not None for v in vals[:4]) and vals[3] > vals[1] >= 0:
            out['subtotal'] = vals[1]
            out['vat'] = vals[2]
            out['total'] = vals[3]

    # Rresht totalesh me 3 kolona (pa TVSH | TVSH | me TVSH),
    # p.sh. Financa 5.0: "Totali në LEK 356,750 71,350 428,100"
    if out['subtotal'] is None and out['vat'] is None:
        for i, (t, _, _) in enumerate(texts):
            if not any(w in t.lower() for w in TOTAL_WORDS):
                continue
            mons = _money_list(t)
            k = i + 1
            # vlerat mund të jenë në kuti të veçanta (skanim): "TOTALI Leke" → 3 rreshta
            while len(mons) < 6 and k < min(i + 6, len(texts)):
                mons += _money_list(texts[k][0])
                k += 1
            found = False
            for j in range(len(mons) - 3, -1, -1):
                a, b, c = mons[j], mons[j + 1], mons[j + 2]
                if c > a > 0 and abs(a + b - c) < 0.5:
                    out['subtotal'], out['vat'], out['total'] = a, b, c
                    found = True
                    break
            if found:
                break

    # Nëse s'u gjet: merr vlerën monetare më të madhe në gjysmën e poshtme të dokumentit
    if out['total'] is None:
        half = max(1, len(texts) // 2)
        tail = texts[half:] if len(texts) > 3 else texts
        cand = [v for t, _, _ in tail for v in [_money_in(t)] if v]
        if not cand:
            cand = [v for t, _, _ in texts for v in [_money_in(t)] if v]
        if cand:
            out['total'] = max(cand)

    # Nëse nëntotali mungon: totali − TVSH (edhe kur TVSH-ja është 0).
    if (out['subtotal'] is None and out['total'] is not None
            and out['vat'] is not None and 0 <= out['vat'] <= out['total']):
        out['subtotal'] = round(out['total'] - out['vat'], 2)
    # Nëse TVSH-ja nuk u lexua drejtpërdrejt: totali − nëntotali.
    if (out['vat'] is None and out['total'] is not None
            and out['subtotal'] is not None and 0 <= out['subtotal'] <= out['total']):
        out['vat'] = round(out['total'] - out['subtotal'], 2)
    if out['vat_rate'] is None:
        m = re.search(r'(\d{1,2})\s*%', full)
        if m:
            out['vat_rate'] = int(m.group(1))
        elif out['vat'] is not None and out['subtotal']:
            try:
                out['vat_rate'] = int(round(out['vat'] / out['subtotal'] * 100))
            except ZeroDivisionError:
                pass

    # Përmbledhjet e etiketuara fitojnë ndaj numrit të parë që rastisi pas
    # fjalës TVSH. Për shembull, në faturat elektronike vlera neto, TVSH-ja
    # dhe gross-i shpesh ndodhen në faqe/rreshta të ndryshëm.
    financial = _financial_reconcile(lines)
    if financial:
        for source, target in (('subtotal', 'subtotal'), ('vat', 'vat'),
                               ('total', 'total'), ('vat_rate', 'vat_rate')):
            if financial.get(source) is not None:
                out[target] = financial[source]
        out['financial_confidence'] = financial.get('financial_confidence')
    detected_currency = _document_currency(lines, financial)
    if detected_currency:
        out['currency'] = detected_currency

    # Ruaj një penalizim para se të pastrohen vlerat e pamundura më poshtë;
    # kështu confidence nuk mbetet optimist vetëm sepse një fushë u bë null.
    semantic_penalty = _semantic_penalty(out)

    # Konsistencë: TVSH duhet të jetë më e vogël se totali
    if out['vat'] and out['total'] and out['vat'] >= out['total']:
        out['vat'] = None
    if out['subtotal'] and out['total'] and out['subtotal'] > out['total']:
        out['subtotal'] = None

    # --- Litrat (për karburant) ---
    m = LITERS_RE.search(full)
    if m:
        # Në faturat e blerjes "L" shpesh është Lek, jo litër. Një "L"
        # e vetme pranohet vetëm kur dokumenti ka sinjale karburanti; "litra"
        # dhe "ltr" janë të qarta edhe pa këtë sinjal.
        fuel_hint = bool(re.search(r'karbur|fuel|diesel|benzin|gazoil|lit[eë]r|station', low, re.I))
        explicit_liter = bool(re.search(r'\b(?:lt|litra|ltr)\b', m.group(0), re.I))
        if fuel_hint or explicit_liter:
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
        # përmasat e artikullit ("15.5 X 0.80") nuk janë çmim
        if _money_in(re.sub(r'\d+(?:[.,]\d+)?\s*[xX×]\s*\d+(?:[.,]\d+)?', ' ', s)) is not None:
            return False
        return True

    # Tabela me tituj të zbulueshëm nga koordinatat ka përparësi ndaj heuristikës
    # së vjetër të rreshtave; nëse nuk ka sinjal të fortë, nuk prek asgjë.
    geometry = _table_extract(lines)
    prefer_geometry = False
    if geometry:
        if geometry.get('items'):
            out['items'] = geometry['items'][:15]

        def _geometry_financially_coherent():
            """Tabela + aritmetikë fitojnë vetëm kur japin provë të pavarur."""
            net = geometry.get('subtotal')
            vat = geometry.get('vat')
            gross = geometry.get('total')
            if net is None:
                return False
            if vat is None:
                vat = 0.0
            if gross is None:
                gross = float(net) + float(vat)
            # Një TVSH më e madhe se baza është pothuajse gjithmonë kolonë
            # e gabuar (p.sh. vlera me TVSH e marrë si TVSH), jo një normë
            # reale. Mos e lejo të zëvendësojë përmbledhjen e rikonsiluar.
            if float(net) > 0 and float(vat) > float(net) + max(0.05, 0.01 * float(net)):
                return False
            tol = max(0.05, 0.002 * max(abs(float(gross)), 1.0))
            if abs(float(net) + float(vat) - float(gross)) > tol:
                return False
            items = geometry.get('items') or []
            if not items:
                # Pa artikuj, një kolonë e përmbledhjes nuk mjafton të
                # zëvendësojë rikonsilimin financiar që ka më shumë etiketa
                # dhe vlera të lidhura.
                return not financial and bool(geometry.get('table_confidence') or 0) >= 0.65
            line_sum = sum(float(item.get('qty') or 0) * float(item.get('price') or 0)
                           for item in items
                           if isinstance(item.get('qty'), (int, float))
                           and isinstance(item.get('price'), (int, float)))
            return abs(line_sum - float(net)) <= max(0.05, 0.01 * max(abs(float(net)), 1.0))

        prefer_geometry = _geometry_financially_coherent()
        if prefer_geometry:
            # Tabela kaloi lidhjen artikull -> neto dhe rikonsilimin e gross-it;
            # mos e lër një kandidat financiar të gabuar ta ulë besimin e këtij
            # verdikti të verifikueshëm.
            out['financial_confidence'] = round(max(
                float(out.get('financial_confidence') or 0.0),
                float(geometry.get('table_confidence') or 0.0)), 3)
        for field in ('subtotal', 'vat', 'total', 'vat_rate', 'currency', 'table_confidence'):
            if geometry.get(field) is None:
                continue
            # Përmbledhja e etiketuar + bilanci matematikor është më e fortë
            # se një kolonë e inferuar që mund të ketë kapur rreshtin e
            # artikullit ose kundërvlerën. Kur tabela lidhet me artikujt dhe
            # kalon vetë kontrollin, ajo korrigjon edhe një treshe të zgjedhur
            # gabimisht nga kundërvlera e monedhës.
            if not prefer_geometry and field in ('subtotal', 'vat', 'total', 'vat_rate') \
                    and financial.get(field) is not None:
                continue
            if not prefer_geometry and field == 'currency' and detected_currency:
                continue
            out[field] = geometry[field]

        # Kur tabela jep vetëm neton e rreshtave, mos lejo një numër të
        # rastësishëm nga kolona Sasia/ID të mbetet si total. Bilanci i
        # artikujve është një kontroll i pavarur, jo thjesht më shumë fusha.
        if prefer_geometry and geometry.get('subtotal') is not None:
            geo_net = float(geometry['subtotal'])
            geo_vat = float(geometry.get('vat') or 0.0)
            geo_total = float(geometry.get('total') or (geo_net + geo_vat))
            out['subtotal'] = round(geo_net, 4)
            out['vat'] = round(geo_vat, 4)
            out['total'] = round(geo_total, 4)
            if out['subtotal']:
                out['vat_rate'] = round(out['vat'] / out['subtotal'] * 100)
        elif not financial and geometry.get('subtotal') is not None:
            geo_net = float(geometry['subtotal'])
            geo_vat = float(geometry.get('vat') or 0.0)
            geo_total = float(geometry.get('total') or (geo_net + geo_vat))
            if (out.get('total') is None or out['total'] < geo_net
                    or abs(out['total'] - geo_total) > max(0.05, 0.01 * max(geo_total, 1.0))):
                out['subtotal'] = round(geo_net, 4)
                out['vat'] = round(geo_vat, 4)
                out['total'] = round(geo_total, 4)
                if out['subtotal']:
                    out['vat_rate'] = round(out['vat'] / out['subtotal'] * 100)

    # Tabelë fature: emri -> (kod/njesi) -> sasi -> shuma e rreshtit (me TVSH)
    seq = [t for t, _, _ in texts]
    qty_re = re.compile(r'^\d{1,3}[.,]\d{2}$')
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
                name = next((b for b in block if _name_ok(b)), '')
                if name:
                    qty = _num(seq[qi].strip()) or 0
                    if qty > 0:
                        price = monies[-1] / qty
                        # çmimi i njësisë: vetëm kur sasi > 1 dhe shumë = sasi × çmim
                        if qty > 1 and monies[0] and monies[0] > 0:
                            for mv in monies[1:]:
                                if abs(mv - qty * monies[0]) < 0.05:
                                    price = monies[0]
                                    break
                        table.append({'name': name.strip(' .:-'), 'qty': qty,
                                      'price': round(price, 2)})
        qi += 1
    if table and not out['items']:
        out['items'] = table[:15]

    # Rresht i vetëm (faturë elektronike): EMRI  sasi  çmim  ... (≥5 shuma)
    if not out['items']:
        row_re = re.compile(
            r'^([A-Za-z\u00C0-\u024F][A-Za-z\u00C0-\u024F\s\.\/\-]{2,44}?)'
            r'\s+(\d+(?:[.,]\d{2}))((?:\s+\d+(?:[.,]\d{2})){4,})$')
        for t, _, _ in texts:
            m = row_re.match(t.strip())
            if m:
                nm = m.group(1).strip(' .:-')
                qy, pr = _num(m.group(2)), _num(m.group(3).split()[0])
                if _name_ok(nm) and qy and pr and qy > 0 and pr > 0:
                    out['items'].append({'name': nm, 'qty': qy, 'price': pr})

    # Platforma Qendrore e Faturave: rresht artikulli "Nr / Emri / Njësia / Sasi / Çmim"
    if not out['items'] and 'shuma totale me tvsh' in low:
        i = 0
        while i < len(texts) - 1:
            t = texts[i][0].strip()
            if re.fullmatch(r'\d{1,2}', t):
                nm = texts[i + 1][0].strip()
                if _name_ok(nm):
                    unit, j = None, i + 2
                    # kolona NJËSIA: rresht tekst pa shifra pas emrit (p.sh. "përdorim")
                    if j < len(texts):
                        w0 = texts[j][0].strip()
                        if (2 <= len(w0) <= 20 and not any(c.isdigit() for c in w0)
                                and _money_in(w0) is None
                                and re.search(r'[A-Za-zÀ-ÿ]{3}', w0)):
                            unit = w0
                            j += 1
                    qty, price = None, None
                    while j < min(i + 6, len(texts)):
                        w = texts[j][0].strip()
                        if qty is None and re.fullmatch(r'\d{1,3}', w):
                            qty = _num(w)
                        elif qty is not None:
                            mv = _money_in(w)
                            if mv is not None:
                                price = mv
                                break
                        j += 1
                    if qty and price:
                        out['items'].append({'name': nm.strip(' .:-'), 'qty': qty,
                                             'unit': unit, 'price': price})
                        i = j
                        continue
            i += 1

    # Rresht i vetëm me numër rendor: "1 Sherbime F5 1 356,750 356,750 71,350 428,100"
    # (Nr | Emri | Sasi | Çmimi | pa TVSH | TVSH | me TVSH)
    if not out['items']:
        for t, _, _ in texts:
            m = re.match(r'^\d{1,2}\s+([A-Za-z\u00C0-\u024F][A-Za-z\u00C0-\u024F\d\s\.\/\-]{2,44}?)'
                         r'\s+(\d+(?:[.,]\d{1,3})?)\s+(\d[\d\s.,]*)$', t.strip())
            if not m:
                continue
            nm, qy = m.group(1).strip(' .:-'), _num(m.group(2))
            mons = _money_list(m.group(3))
            if not (qy and qy > 0 and mons and _name_ok(nm)):
                continue
            price = mons[0]
            if qy > 1:
                found = None
                for mv in mons:
                    for ln in mons:
                        if mv != ln and abs(ln - qy * mv) < 0.05:
                            found = mv
                            break
                    if found:
                        break
                price = found or mons[0]
            out['items'].append({'name': nm, 'qty': qy, 'price': round(price, 2)})

    # Rresht tabele me kuti të veçanta (Financa 5.0 e skanuar):
    # [emri] [njësia] [sasia] [çmimi] [pa TVSH] [TVSH] [me TVSH]
    # p.sh. "FILM DORE 2.5 KG | RL | 120 | 541.6667 | 65,000 | 13,000 | 78,000"
    if not out['items']:
        def _numline(t):
            return re.fullmatch(r'[\d\s.,]+', t.strip()) is not None
        i = 0
        while i < len(texts) - 2:
            a, b, c = (_money_in(texts[i + k][0]) for k in range(3))
            if not (a and b and c and all(_numline(texts[i + k][0]) for k in range(3))
                    and c > a > 0 and abs(a + b - c) < 0.5):
                i += 1
                continue
            j, price, qty, unit = i - 1, None, None, None
            if j >= 0 and _numline(texts[j][0]):
                price = _num(texts[j][0]); j -= 1
            if j >= 0 and re.fullmatch(r'\d{1,3}(?:[.,]\d{1,3})?', texts[j][0].strip()):
                qty = _num(texts[j][0]); j -= 1
            if j >= 0:
                w = texts[j][0].strip()
                if (1 <= len(w) <= 8 and not any(c.isdigit() for c in w)
                        and re.fullmatch(r'[A-Za-zÀ-ÿ./]+', w)
                        and not any(x in w.lower() for x in TOTAL_WORDS + VAT_WORDS)):
                    unit = w; j -= 1
            name = texts[j][0].strip() if j >= 0 else ''
            if _name_ok(name):
                if qty is None and price is not None and abs(price - a) < 0.5:
                    qty = 1.0
                if qty and qty > 0:
                    if price is None or abs(qty * price - a) > 0.5:
                        price = a / qty
                    out['items'].append({'name': name.strip(' .:-'), 'qty': qty,
                                         'unit': unit, 'price': round(price, 4)})
            i += 3

    for i, (t, _, _) in enumerate([] if (table or out['items']) else texts):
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
            if _name_ok(name) and val and 0 < val < 100000:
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

    if not out.get('currency'):
        out['currency'] = _document_currency(lines, financial)

    # Geometry mund t'i zëvendësojë një kandidat të gabuar (p.sh. TOTALI ALL
    # me shumën në monedhën bazë); penalizo vetëm verdiktin përfundimtar kur
    # tabela e ka korrigjuar kandidatin, por ruaj penalizimin pa geometry.
    final_penalty = _semantic_penalty(out)
    semantic_penalty = final_penalty if geometry else max(semantic_penalty, final_penalty)
    out['confidence'] = round(max(0.0, out['confidence'] - semantic_penalty), 3)

    # Provenance e fushave: një rezultat i plotë por i nxjerrë nga një
    # heuristikë e dobët nuk duhet të paraqitet si i verifikuar. Tabela dhe
    # rikonsilimi marrin besim vetëm kur kalojnë kontrollin e tyre të pavarur.
    numeric_fields = {'subtotal', 'vat', 'vat_rate', 'total'}
    field_conf = {}
    provenance = {}
    for field in ('vendor', 'buyer', 'date', 'invoiceNo', 'nuis', 'buyerNuis',
                  'currency', 'subtotal', 'vat', 'vat_rate', 'total', 'items'):
        value = out.get(field)
        if value is None or value == '' or (field == 'items' and not value):
            continue
        source = 'text_heuristic'
        confidence = min(0.75, float(out.get('confidence') or 0.0))
        if field == 'vendor' and anchored_vendor:
            source, confidence = 'party_geometry', 0.95
        elif field == 'buyer' and anchored_buyer:
            source, confidence = 'party_geometry', 0.95
        elif field in numeric_fields:
            if prefer_geometry and geometry and geometry.get(field) is not None:
                source = 'table_geometry'
                confidence = float(geometry.get('table_confidence') or 0.0)
            elif financial.get(field) is not None:
                source = 'financial_reconcile'
                confidence = float(financial.get('financial_confidence') or 0.0)
        elif field == 'items' and geometry and geometry.get('items'):
            source = 'table_geometry'
            confidence = float(geometry.get('table_confidence') or 0.0)
        elif field == 'currency' and (detected_currency or (geometry and geometry.get('currency'))):
            source = 'document_currency_context'
            confidence = min(0.95, max(0.55, float(out.get('confidence') or 0.0)))
        if field in numeric_fields:
            confidence *= max(0.0, 1.0 - final_penalty)
        confidence = round(max(0.0, min(1.0, confidence)), 3)
        field_conf[field] = confidence
        provenance[field] = {'source': source, 'confidence': confidence}
    out['fieldConfidence'] = field_conf
    out['provenance'] = provenance

    return out


# ---------- Rikthim i hapësirave mes fjalëve (skanime) ----------
# OCR-i i skanimeve shpesh i ngjit fjalët ("FILMDORE2.5KG"). Çdo rresht pritet në
# segmente aty ku ka boshllëk boje, çdo segment njihet veçmas dhe hapësirat shtohen
# vetëm nëse shkronjat e lexuara janë të njëjta me leximin origjinal — pra ndryshohen
# vetëm hapësirat, kurrë shkronjat.
_RS_QUOTES = ('"', "'", '“', '”', '«', '»')
_RS_CLOSE  = '.,:;!?)]}%/'
_RS_KW = TOTAL_WORDS + VAT_WORDS + SUBTOTAL_W + [
    'fature', 'faturë', 'invoice', 'kupon', 'fiskal', 'shitesit', 'shitësit', 'bleresit',
    'blerësit', 'njesia', 'njësia', 'sasia', 'cmimi', 'çmimi', 'pageses', 'pagesës',
    'data', 'nr.', 'operatorit', 'transportuesit', 'identifikimit', 'adresa', 'telefoni',
    'emri', 'kodi', 'targa', 'ora', 'banke', 'furnizimit', 'kontrates', 'kontratës',
    'pershkrimi', 'përshkrimi', 'mallit', 'vlefta', 'vlera', 'pa tvsh', 'me tvsh']


def _rs_clean_crop(gray, thr=170, row_frac=0.6):
    """Fshin vijat e tabelës: rreshtat me shumë bojë dhe vijat vertikale të holla në skaj."""
    h, w = gray.shape
    dark = gray < thr
    soft = gray < 205
    kill = np.zeros(w, bool)
    x = 0                                    # nga e majta: ishull i hollë (<=3 px) me boshllëk pas
    while x < min(6, w) and not soft[:, x].any():
        x += 1
    if x <= 2:
        e = x
        while e < min(6, w) and soft[:, e].any():
            e += 1
        if e - x <= 3 and e + 1 < w and not soft[:, e:e + 2].any():
            kill[x:e] = True
    x = w - 1                                # nga e djathta
    while x >= max(0, w - 7) and not soft[:, x].any():
        x -= 1
    if x >= w - 3:
        e = x
        while e >= max(0, w - 7) and soft[:, e].any():
            e -= 1
        if x - e <= 3 and e - 1 >= 0 and not soft[:, e - 1:e + 1].any():
            kill[e + 1:x + 1] = True
    rows = dark.sum(axis=1) > row_frac * w
    if rows.any() or kill.any():
        gray = gray.copy()
        gray[rows, :] = 255
        gray[:, kill] = 255
    return gray


def _ink_gaps(gray, thr=170, row_frac=0.6):
    """Boshllëqet e brendshme (x0, gjatësia) në një rresht; rreshtat me shumë bojë (vijë) nuk numërohen."""
    dark = gray < thr
    h, w = dark.shape
    if h < 8 or w < 8:
        return []
    rows = dark.sum(axis=1)
    keep = rows <= row_frac * w
    if int(keep.sum()) < 4:
        return []
    ink = dark[keep].sum(axis=0)
    gaps, run = [], 0
    for x in range(w):
        if ink[x] == 0:
            run += 1
        elif run:
            gaps.append((x - run, run)); run = 0
    if run:
        gaps.append((w - run, run))
    return [g for g in gaps if g[0] > 0 and g[0] + g[1] < w]


def _rs_limits(inner, h, ratio=0.18, mult=2.2):
    """Kufiri i gjerësisë së boshllëkut të fjalëve dhe mediana e boshllëqeve të shkronjave."""
    lens = sorted(g[1] for g in inner)
    med = lens[len(lens) // 2]
    return max(4.0, ratio * h, mult * med), med   # boshllëk fjalësh ≫ boshllëk shkronjash


def _rs_cuts(gray, thr=170, ratio=0.18, mult=2.2, row_frac=0.6):
    """Boshllëqet e gjera (x0, gjatësia) në një rresht — ku ndahen fjalët."""
    inner = _ink_gaps(gray, thr, row_frac)
    if len(inner) < 2:
        return []
    lim, _med = _rs_limits(inner, gray.shape[0], ratio, mult)
    return [g for g in inner if g[1] >= lim]


def _rs_segments(gray):
    """Segmentet (x0, x1) të një rreshti: prerje aty ku boshllëku i bojës është i gjerë."""
    cuts = _rs_cuts(gray)
    if not cuts:
        return None
    edges = [0]
    for g0, gl in cuts:
        edges += [g0, g0 + gl]
    edges.append(gray.shape[1])
    return [(edges[i], edges[i + 1]) for i in range(0, len(edges), 2)]


# Për numërimin e boshllëqeve (rrjeta e sigurisë e emrave) hiqen vetëm rreshtat-vijë (≥95% bojë):
# një rresht me shkronja të trasha (p.sh. shufrat e H/E/B) nuk duhet të krijojë boshllëqe të rreme.
_RS_GATE_ROW = 0.95


def page_bgr(page_img, ocr=None):
    """Faqja si imazh BGR (load_img kthen RGB kur merr bytes)."""
    eng = ocr or engine()
    bgr = eng.load_img(page_img)
    if isinstance(page_img, (bytes, bytearray)) and bgr.ndim == 3 and bgr.shape[2] == 3:
        bgr = bgr[:, :, ::-1]
    return bgr


def word_gaps(page_img, box, ocr=None, bgr=None):
    """Sa boshllëqe të gjera (mes fjalëve) ka në kutinë e dhënë të faqes.
    Përdoret për të kuptuar nëse një rresht ka fjalë të ngjitura (boshllëqe pa hapësirë).
    `bgr` (opsionale) = faqja e dekoduar një herë, për të shmangur dekodimin përsëri."""
    try:
        if bgr is None:
            bgr = page_bgr(page_img, ocr)
        if bgr.ndim != 3 or not box:
            return 0
        H, W = bgr.shape[:2]
        xs = [p[0] for p in box]; ys = [p[1] for p in box]
        x0, x1 = max(0, int(min(xs))), min(W, int(max(xs)) + 1)
        y0, y1 = max(0, int(min(ys))), min(H, int(max(ys)) + 1)
        if x1 - x0 < 8 or y1 - y0 < 8:
            return 0
        gray = _rs_clean_crop(bgr[y0:y1, x0:x1].mean(axis=2).astype(np.uint8), row_frac=_RS_GATE_ROW)
        return len(_rs_cuts(gray, row_frac=_RS_GATE_ROW))
    except Exception:
        return 0


def _align_map(tl, fl):
    """Pozicioni përkatës në `fl` për çdo indeks të `tl` (të dyja pa hapësira, me shkronja të vogla)."""
    if tl == fl:
        return list(range(len(tl) + 1))
    if not tl or not fl:
        return None
    sm = difflib.SequenceMatcher(None, tl, fl, autojunk=False)
    if sm.ratio() < 0.8:
        return None
    mp = [None] * (len(tl) + 1)
    for i, j, n in sm.get_matching_blocks():
        for q in range(n):
            mp[i + q] = j + q
    mp[len(tl)] = len(fl)
    nxt = len(fl)
    for i in range(len(tl), -1, -1):
        if mp[i] is None:
            mp[i] = nxt
        else:
            nxt = mp[i]
    return mp


def name_gaps(page_img, box, line_text, name, ocr=None, bgr=None):
    """Boshllëqet e bojës brenda emrit në një rresht OCR-je.
    Kthen {'xs': [x e çdo shkronje të emrit], 'h': lartësia, 'gmin': gjerësia min. e një ndarjeje
    fjalësh, 'wide': [(k, qendra, gjerësia)], 'gaps': [(k, qendra, gjerësia)]}, ku k = sa shkronja
    të emrit ka majtas boshllëkut: 'wide' = boshllëqet e gjera (si në resplit), 'gaps' = të gjitha
    boshllëqet mjaft të gjera sa për të qenë ndarje fjalësh. Kthen None nëse pozicionet e shkronjave
    nuk mund të përcaktohen (atëherë përdoret numërimi i boshllëqeve të të gjithë rreshtit).
    `bgr` (opsionale) = faqja e dekoduar një herë (BGR)."""
    try:
        eng = ocr or engine()
        if bgr is None:
            bgr = page_bgr(page_img, ocr)
        if bgr.ndim != 3 or bgr.shape[2] != 3 or not box or not name:
            return None
        H, W = bgr.shape[:2]
        bx = [p[0] for p in box]; by = [p[1] for p in box]
        x0, x1 = max(0, int(min(bx))), min(W, int(max(bx)) + 1)
        y0, y1 = max(0, int(min(by))), min(H, int(max(by)) + 1)
        if x1 - x0 < 8 or y1 - y0 < 8:
            return None
        pos = (line_text or '').find(name)
        if pos < 0:
            return None
        crop = np.ascontiguousarray(bgr[y0:y1, x0:x1])
        rec, _ = eng.text_rec([crop], return_word_box=True)   # pozicioni i çdo shkronje
        if not rec or len(rec[0]) != 3:
            return None
        text, _conf, info = rec[0]
        ncol, _wl, wcols, _st, _cl = info
        cols = [c for wl in wcols for c in wl]
        if not text or len(cols) != len(text) or not ncol:
            return None
        # Recognizer-i kthen një kolonë për çdo shkronjë të tekstit, përfshirë hapësirat
        # (kur i lexon fjalët veç), ndërsa pozicionet indeksohen sipas tekstit pa hapësira:
        # kolonat e hapësirave hiqen, përndryshe kufijtë dalin të zhvendosur djathtas.
        cxs = sorted(c / float(ncol) * (x1 - x0)
                     for ch, c in zip(text, cols) if not ch.isspace())
        ts = re.sub(r'\s+', '', line_text)
        fs = re.sub(r'\s+', '', text)
        a = len(re.sub(r'\s+', '', line_text[:pos]))
        b = a + len(re.sub(r'\s+', '', name))
        if a >= b or b > len(ts):
            return None
        mp = _align_map(ts.lower(), fs.lower())
        if mp is None:
            return None
        a2, b2 = mp[a], mp[b - 1] + 1
        if not (0 <= a2 < b2 <= len(fs)):
            return None
        out = {'xs': cxs[a2:b2], 'h': y1 - y0, 'gmin': None, 'wide': [], 'gaps': []}
        gray = _rs_clean_crop(crop.mean(axis=2).astype(np.uint8), row_frac=_RS_GATE_ROW)
        inner = _ink_gaps(gray, row_frac=_RS_GATE_ROW)
        if len(inner) < 2:
            return out
        lim, med = _rs_limits(inner, y1 - y0)
        gmin = max(3.0, 0.12 * (y1 - y0), 1.6 * med)
        out['gmin'] = gmin
        for g0, gl in inner:
            c = g0 + gl / 2.0
            k = bisect.bisect_left(cxs, c)
            if not (a2 < k < b2):
                continue                       # boshllëku është jashtë emrit
            if gl >= lim:
                out['wide'].append((k - a2, c, gl))
            if gl >= gmin:
                out['gaps'].append((k - a2, c, gl))
        return out
    except Exception:
        return None


def _rs_merge(t, segs):
    """Teksti origjinal + segmentet -> teksti me hapësira shtesë, ose (None, arsyeja)."""
    orig = re.sub(r'\s+', '', t)
    pieces, pos = [], 0
    for s, _c in segs:
        n = len(re.sub(r'\s+', '', s))
        pieces.append(orig[pos:pos + n]); pos += n
    if pos != len(orig):
        return None, 'gjatësi'
    for p, (s, _c) in zip(pieces, segs):
        if p.lower() != re.sub(r'\s+', '', s).lower():
            return None, 'shkronja'
    n = len(pieces)
    sp = [True] * (n - 1)
    lone = 0
    for i, p in enumerate(pieces):
        if i > 0:
            q = pieces[i - 1]
            if p[:1] in _RS_CLOSE or q[-1:] in '([{' or (q[-1:].isdigit() and p[:1].isdigit()):
                sp[i - 1] = False                 # shenja ngjitet / numrat nuk ndahen
        if p in _RS_QUOTES:
            if lone % 2 == 0:                     # thonjëz hapëse → ngjitet me fjalën pas
                if i < n - 1:
                    sp[i] = False
            elif i > 0:                           # thonjëz mbyllëse → ngjitet me fjalën para
                sp[i - 1] = False
            lone += 1
    bounds, cum = set(), 0
    for i, p in enumerate(pieces[:-1]):
        cum += len(p)
        if sp[i]:
            bounds.add(cum)
    out, k, last_sp = [], 0, True
    for ch in t:
        if ch.isspace():
            if not last_sp:
                out.append(' '); last_sp = True
            continue
        out.append(ch); k += 1; last_sp = False
        if k in bounds:
            out.append(' '); last_sp = True
    return ''.join(out).strip(), None


def resplit(page_img, lines, ocr=None):
    """Shton hapësirat që mungojnë mes fjalëve të ngjitura nga OCR (skanime).
    lines = [(tekst, score, box), ...]; kthen listën e re (të njëjtat kuti e score)."""
    try:
        eng = ocr or engine()
        bgr = eng.load_img(page_img)
        if bgr.ndim != 3:
            return lines
        H, W = bgr.shape[:2]
        jobs, meta = [], []
        for idx, (t, s, b) in enumerate(lines):
            if len(jobs) > 400:
                break
            if not t or len(t.strip()) < 3 or not b:
                continue
            if not re.search(r'[A-Za-zÀ-ÿ]', t):
                continue                          # rresht vetëm me numra: s'ka ç'të ndahet
            xs = [p[0] for p in b]; ys = [p[1] for p in b]
            x0, x1 = max(0, int(min(xs))), min(W, int(max(xs)) + 1)
            y0, y1 = max(0, int(min(ys))), min(H, int(max(ys)) + 1)
            if x1 - x0 < 8 or y1 - y0 < 8:
                continue
            gray = _rs_clean_crop(bgr[y0:y1, x0:x1].mean(axis=2).astype(np.uint8))
            segs = _rs_segments(gray)
            if not segs or len(segs) < 2:
                continue
            h = y1 - y0
            px, py = max(2, int(round(0.10 * h))), max(2, int(round(0.15 * h)))
            seg_bgr = np.repeat(gray[:, :, None], 3, axis=2)[:, :, ::-1]
            for (a, c) in segs:
                if c - a < 1:
                    continue
                crop = np.full((h + 2 * py, c - a + 2 * px, 3), 255, np.uint8)
                crop[py:py + h, px:px + (c - a)] = seg_bgr[:, a:c]
                jobs.append(np.ascontiguousarray(crop))
            meta.append((idx, len(segs)))
        if not jobs:
            return lines
        rec, _ = eng.text_rec(jobs)
        out, k = list(lines), 0
        for idx, n in meta:
            segs = rec[k:k + n]; k += n
            t, s, b = lines[idx]
            if any(not x[0].strip() for x in segs):
                continue
            alnum = [float(c) for (x, c) in segs if re.search(r'[A-Za-z0-9]', x)]
            if alnum and min(alnum) < 0.60:
                continue
            new, _why = _rs_merge(t, segs)
            if not new or new == t.strip():
                continue
            lo, ln = t.lower(), new.lower()
            if any(kw in lo and kw not in ln for kw in _RS_KW):
                continue                          # mos prish fjalët kyçe të parser-it
            out[idx] = (new, s, b)
        return out
    except Exception:
        return lines


def process(image_bytes, kind='purchase'):
    """kind: 'purchase' | 'fuel'"""
    result, _ = engine()(image_bytes)
    lines = [(t, float(s), b) for b, t, s in (result or [])]
    lines = resplit(image_bytes, lines)
    data = parse(lines)
    data['kind'] = kind
    return data


if __name__ == '__main__':
    import sys
    path = sys.argv[1] if len(sys.argv) > 1 else '/tmp/fature.jpg'
    kind = sys.argv[2] if len(sys.argv) > 2 else 'purchase'
    print(json.dumps(process(path, kind), ensure_ascii=False, indent=2))
