import io
import unittest

from app import _merge_page_results, _ocr_quality, _pdf_text_lines, _preprocess_page, _score
from ocr_engine import parse


class RrjedhaEAppTest(unittest.TestCase):
    def test_bashkimi_i_faqeve_ruan_artikujt_dhe_totalin_e_fundit(self):
        first = {
            'vendor': 'SHITËSI SHPK', 'date': '2026-12-01', 'invoiceNo': '10',
            'nuis': 'K12345678A', 'currency': 'EUR', 'total': None,
            'subtotal': None, 'vat': None, 'vat_rate': None,
            'items': [{'name': 'Vida', 'qty': 2, 'unit': 'COP', 'price': 10}],
            'ocrText': 'faqja e parë', 'confidence': 0.90, 'lineCount': 5,
        }
        second = {
            'vendor': None, 'date': None, 'invoiceNo': None, 'nuis': None,
            'total': 24, 'subtotal': 20, 'vat': 4, 'vat_rate': 20,
            'items': [{'name': 'Dado', 'qty': 1, 'unit': 'COP', 'price': 4}],
            'ocrText': 'faqja e dytë', 'confidence': 0.95, 'lineCount': 4,
        }

        result = _merge_page_results([first, second])

        self.assertEqual(result['vendor'], 'SHITËSI SHPK')
        self.assertEqual(result['currency'], 'EUR')
        self.assertEqual(result['invoiceNo'], '10')
        self.assertEqual(result['total'], 24)
        self.assertEqual(result['subtotal'], 20)
        self.assertEqual(result['vat'], 4)
        self.assertEqual(result['items'], first['items'] + second['items'])
        self.assertEqual(result['lineCount'], 9)
        self.assertEqual(result['ocrText'], 'faqja e parë\nfaqja e dytë')

    def test_pdf_me_tekst_ruan_koordinatat_dhe_moneden(self):
        """PDF-i me tekst të brendshëm duhet të kalojë qelizat reale te parser-i."""
        try:
            import pypdfium2  # noqa: F401
            from reportlab.lib.pagesizes import A4
            from reportlab.pdfgen import canvas
        except ImportError:
            self.skipTest('pypdfium2/reportlab nuk janë instaluar')

        pdf = io.BytesIO()
        document = canvas.Canvas(pdf, pagesize=A4)
        y = 800
        rows = [
            ('GO SHIPPING ALBANIA', 50, y),
            ('NIPT: L52118502V', 50, y - 18),
            ('BLERESI: Biobes Shpk', 320, y - 18),
            ('NIPT: L43904401I', 320, y - 36),
            ('Data: 14-12-2026', 50, y - 54),
            ('Numri: 3615/2026', 320, y - 54),
            ('Artikulli', 50, y - 100),
            ('Njesia', 180, y - 100),
            ('Sasia', 250, y - 100),
            ('Cmimi per njesi', 320, y - 100),
            ('Vlefta pa TVSH', 430, y - 100),
            ('TVSH', 520, y - 100),
            ('Vlefta me TVSH', 570, y - 100),
            ('FREIGHT CNTR', 50, y - 125),
            ('Cope', 180, y - 125),
            ('1.00', 250, y - 125),
            ('2195.00', 320, y - 125),
            ('2195.00', 430, y - 125),
            ('0.00', 520, y - 125),
            ('2195.00', 570, y - 125),
            ('Total pa TVSH 2,195.00 EUR', 400, y - 180),
            ('TVSH 0.00 EUR', 400, y - 198),
            ('Total me TVSH 2,195.00 EUR', 400, y - 216),
            ('Total pa TVSH 196,298.85 LEK', 400, y - 252),
            ('TVSH 0.00 LEK', 400, y - 270),
            ('Total me TVSH 196,298.85 LEK', 400, y - 288),
            ('This invoice includes freight service and payment information. Currency is EUR.',
             50, y - 340),
        ]
        for text, x, yy in rows:
            document.drawString(x, yy, text)
        document.save()

        lines = _pdf_text_lines(pdf.getvalue())
        self.assertIsNotNone(lines)
        self.assertGreater(len(lines), 20)
        boxes = [box for _, _, box in lines]
        self.assertGreater(max(p[0] for box in boxes for p in box)
                           - min(p[0] for box in boxes for p in box), 100)

        result = parse(lines)

        self.assertEqual(result['vendor'], 'GO SHIPPING ALBANIA')
        self.assertEqual(result['nuis'], 'L52118502V')
        self.assertEqual(result['buyer'], 'Biobes Shpk')
        self.assertEqual(result['buyerNuis'], 'L439044011')
        self.assertEqual(result['total'], 2195.0)
        self.assertEqual(result['subtotal'], 2195.0)
        self.assertEqual(result['vat'], 0.0)
        self.assertEqual(result['currency'], 'EUR')
        self.assertEqual(result['items'], [{
            'name': 'FREIGHT CNTR', 'qty': 1.0, 'unit': 'Cope', 'price': 2195.0,
        }])

    def test_preprocessing_kthen_png_per_tjeter_lexim(self):
        import cv2
        import numpy as np

        image = np.full((80, 160, 3), 245, dtype=np.uint8)
        cv2.putText(image, 'FATURE 123', (8, 45), cv2.FONT_HERSHEY_SIMPLEX,
                    0.8, (20, 20, 20), 2, cv2.LINE_AA)
        ok, encoded = cv2.imencode('.png', image)
        self.assertTrue(ok)

        enhanced = _preprocess_page(encoded.tobytes())

        self.assertIsNotNone(enhanced)
        decoded = cv2.imdecode(np.frombuffer(enhanced, dtype=np.uint8), cv2.IMREAD_GRAYSCALE)
        self.assertEqual(decoded.shape, (80, 160))

    def test_cilesia_e_vlereson_boshin_me_keq(self):
        empty = _ocr_quality([])
        full = _ocr_quality([('FATURE 123', 0.95, None)])
        self.assertEqual(empty, 0.0)
        self.assertGreater(full, empty)

    def test_score_numuron_tvsh_zero_si_vlere_te_plote(self):
        data = {
            'vendor': 'SIMS TRANSPORT DOOEL', 'date': '2026-12-02',
            'invoiceNo': '949/2026', 'total': 3500, 'subtotal': 3500,
            'vat': 0, 'items': [{'name': 'Transport'}],
        }
        self.assertEqual(_score(data), 9)


if __name__ == '__main__':
    unittest.main()
