import unittest

from ocr_engine import _table_extract, _table_number, parse


def box(x0, y0, x1, y1):
    return [[x0, y0], [x1, y0], [x1, y1], [x0, y1]]


def line(text, x0, y0, x1, y1=None):
    return (text, 0.99, box(x0, y0, x1, y1 if y1 is not None else y0 + 20))


class TabelaFatureTest(unittest.TestCase):
    def test_argopak_zbulon_kolonat_dhe_data_e_fatures(self):
        """Rasti i skanuar ARGOPAK pa e futur faturën në repo."""
        lines = [
            line('FATURE TATIMORE', 80, 75, 291),
            line('Data:', 770, 67, 822),
            line('10/12/2026', 896, 70, 991),
            line('Nri Fatures:', 772, 94, 877),
            line('1168', 894, 93, 943),
            line('ARGOPAK', 79, 190, 214),
            line('info@argopak.al', 220, 344, 366),
            line('NIPT', 78, 397, 128),
            line('M01718020B', 221, 397, 339),
            line('Nr.Pershkrimi I MallitoseSherbimit', 67, 676, 367),
            line('Njesia e', 79, 701, 153),
            line('Cmimi pernjesi', 267, 698, 399),
            line('Sasia', 192, 711, 244, 736),
            line('Vlefta pa TVSH', 405, 710, 536, 737),
            line('Vlefta e TVSH', 552, 710, 675, 735),
            line('Vlefta me Tvsh', 975, 711, 1099, 734),
            line('Matjes', 83, 722, 146, 746),
            line('PET 15.5*0.70 (1750m)', 102, 746, 294, 772),
            line('R', 107, 772, 124, 791),
            line('10.00', 222, 772, 272, 793),
            line('5,583', 349, 772, 399, 793),
            line('55,833', 484, 771, 545, 794),
            line('11,167', 625, 771, 685, 794),
            line('67,000', 1072, 769, 1134, 793),
            line('Shuma', 253, 795, 316, 819),
            line('55,833', 484, 796, 545, 820),
            line('11,167', 625, 796, 685, 820),
            line('67,000', 1071, 796, 1133, 820),
        ]

        result = parse(lines)

        self.assertEqual(result['vendor'], 'ARGOPAK')
        self.assertEqual(result['date'], '2026-12-10')
        self.assertEqual(result['invoiceNo'], '1168')
        self.assertEqual(result['nuis'], 'M01718020B')
        self.assertEqual(result['subtotal'], 55833.0)
        self.assertEqual(result['vat'], 11167.0)
        self.assertEqual(result['vat_rate'], 20)
        self.assertEqual(result['total'], 67000.0)
        self.assertEqual(result['items'], [{
            'name': 'PET 15.5*0.70 (1750m)',
            'qty': 10.0,
            'unit': 'R',
            'price': 5583.0,
        }])
        self.assertIsNone(result['liter'])

    def test_tituj_anglisht_dhe_njesi_dalin_nga_pozicioni(self):
        lines = [
            line('Acme Tools SHPK', 20, 20, 180),
            line('Description', 20, 100, 140),
            line('Unit', 330, 100, 370),
            line('Qty', 410, 100, 445),
            line('Unit price', 480, 100, 560),
            line('Net amount', 590, 100, 680),
            line('VAT', 700, 100, 735),
            line('Total', 780, 100, 830),
            line('Steel bolt', 20, 135, 140),
            line('pcs', 330, 135, 365),
            line('2', 420, 135, 435),
            line('10.00', 500, 135, 550),
            line('20.00', 610, 135, 665),
            line('4.00', 710, 135, 750),
            line('24.00', 790, 135, 840),
            line('Subtotal', 590, 170, 670),
            line('20.00', 610, 170, 665),
            line('4.00', 710, 170, 750),
            line('Total', 780, 170, 830),
            line('24.00', 790, 170, 840),
        ]

        result = parse(lines)

        self.assertEqual(result['vendor'], 'Acme Tools SHPK')
        self.assertEqual(result['items'], [{
            'name': 'Steel bolt', 'qty': 2.0, 'unit': 'pcs', 'price': 10.0,
        }])
        self.assertEqual(result['subtotal'], 20.0)
        self.assertEqual(result['vat'], 4.0)
        self.assertEqual(result['total'], 24.0)
        self.assertEqual(result['vat_rate'], 20)

    def test_shume_rreshta_ruajne_lidhjen_me_sasine(self):
        lines = [
            line('Description', 20, 100, 140),
            line('Unit', 330, 100, 370),
            line('Qty', 410, 100, 445),
            line('Unit price', 480, 100, 560),
            line('Net amount', 590, 100, 680),
            line('Total', 780, 100, 830),
            line('Steel bolt', 20, 135, 140),
            line('pcs', 330, 135, 365),
            line('2', 420, 135, 435),
            line('10.00', 500, 135, 550),
            line('20.00', 610, 135, 665),
            line('Steel nut', 20, 185, 140),
            line('pcs', 330, 185, 365),
            line('3', 420, 185, 435),
            line('4.00', 500, 185, 550),
            line('12.00', 610, 185, 665),
        ]

        result = parse(lines)

        self.assertEqual(result['items'], [
            {'name': 'Steel bolt', 'qty': 2.0, 'unit': 'pcs', 'price': 10.0},
            {'name': 'Steel nut', 'qty': 3.0, 'unit': 'pcs', 'price': 4.0},
        ])
        self.assertEqual(result['subtotal'], 32.0)

    def test_permasat_nuk_lexohen_si_qelize_cmimi(self):
        self.assertIsNone(_table_number('PET 15.5*0.70 (1750m)'))
        self.assertEqual(_table_number('55,833 L'), 55833.0)
        self.assertEqual(_table_number('10.00'), 10.0)


if __name__ == '__main__':
    unittest.main()
