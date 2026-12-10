import unittest

from app import _merge_page_results, _ocr_quality, _preprocess_page, _score


class RrjedhaEAppTest(unittest.TestCase):
    def test_bashkimi_i_faqeve_ruan_artikujt_dhe_totalin_e_fundit(self):
        first = {
            'vendor': 'SHITËSI SHPK', 'date': '2026-12-01', 'invoiceNo': '10',
            'nuis': 'K12345678A', 'total': None, 'subtotal': None, 'vat': None,
            'vat_rate': None, 'items': [{'name': 'Vida', 'qty': 2, 'unit': 'COP', 'price': 10}],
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
        self.assertEqual(result['invoiceNo'], '10')
        self.assertEqual(result['total'], 24)
        self.assertEqual(result['subtotal'], 20)
        self.assertEqual(result['vat'], 4)
        self.assertEqual(result['items'], first['items'] + second['items'])
        self.assertEqual(result['lineCount'], 9)
        self.assertEqual(result['ocrText'], 'faqja e parë\nfaqja e dytë')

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
