import unittest

from ocr_engine import _table_extract, _table_number, parse


def box(x0, y0, x1, y1):
    return [[x0, y0], [x1, y0], [x1, y1], [x0, y1]]


def line(text, x0, y0, x1, y1=None):
    return (text, 0.99, box(x0, y0, x1, y1 if y1 is not None else y0 + 20))


class TabelaFatureTest(unittest.TestCase):
    def test_go_shipping_nuk_zevendesohen_me_bleresin_shpk(self):
        """Fatura 3615/2026: blerësi me SHPK nuk duhet të mbishkruajë shitësin."""
        extracted_text = '''
GO SHIPPING ALBANIA
NIPT: L52118502V
Rr. Themistokli Germenji, ZK 8270 (pallati LID),
Apartamenti nr 4, Kati i dyte, Nr pasurie 2/119, vol 12, Tirane
Adresa :
,
Tirane
FATURË
BLERËSI:
Biobes Shpk
Adresa: Sopez 53 Gradisht, Divjake, 9021
Qyteti: LUSHNJE
Shteti: ALB
NIPT: L43904401I
Data: 14-12-2026 10:13:54
Numri: 3615/2026
Operatori: os501uk838
jo958az408
Vendi i ushtrimit të veprimtarisë :
Afati i pagesës: 14-12-2026
Mënyra e pagesës: Transaksion nga
llogaria
Kursi i këmbimit : EUR 1x89.43
Data e furnizimit : 14-12-2026
Transport detar Bl 281810940/
CAAU4803782
Shënime:
Lloji i faturës: Faturë tatimore
Artikulli/ Shërbimi Kodi Njësia Sasia Çmimi pa TVSH Vlefta pa TVSH TVSH Vlefta me TVSH
FREIGHT CNTR FRD Cope 1.00 2,195.00 2,195.00 0.00 2,195.00
Nivelet e TVSH
TVSH Vlera pa TVSH Vlera e TVSH
0% 2195 0
Total pa TVSH 2,195.00 EUR
TVSH 0.00 EUR
Total me TVSH 2,195.00 EUR
Total pa TVSH 196,298.85 LEK
TVSH 0.00 LEK
Total me TVSH 196,298.85 LEK
Llogaritë
Banka SWIFT IBAN Monedha
Raiffeisen Bank sh.a SGSBALTX AL05202110370000000021332830 EUR
NSLF: 6AC6434773BF5FFA94B89B3B7691AC90
NIVF: c024cc36-9a7f-4d8d-b54b-6351dc8a7750
'''.strip()
        lines = [
            (text, 1.0, box(0, index * 20, 1000, index * 20 + 18))
            for index, text in enumerate(extracted_text.splitlines())
        ]

        result = parse(lines)

        self.assertEqual(result['vendor'], 'GO SHIPPING ALBANIA')
        self.assertNotEqual(result['vendor'], 'Biobes Shpk')
        self.assertEqual(result['nuis'], 'L52118502V')
        self.assertEqual(result['buyer'], 'Biobes Shpk')
        self.assertEqual(result['buyerNuis'], 'L439044011')

    def test_etiketa_nipt_e_ndare_nuk_zgjedh_bleresin(self):
        lines = [
            line('GO SHIPPING ALBANIA', 20, 20, 180),
            line('NIPT:', 20, 45, 60),
            line('L52118502V', 80, 45, 150),
            line('BLERËSI:', 20, 90, 80),
            line('Biobes Shpk', 20, 115, 120),
            line('NIPT:', 20, 140, 60),
            line('L43904401I', 80, 140, 150),
        ]

        result = parse(lines)

        self.assertEqual(result['vendor'], 'GO SHIPPING ALBANIA')
        self.assertEqual(result['nuis'], 'L52118502V')
        self.assertEqual(result['buyer'], 'Biobes Shpk')
        self.assertEqual(result['buyerNuis'], 'L439044011')

    def test_inferon_kolonat_edhe_kur_titujt_nuk_njihen(self):
        """Sasia, njësia dhe çmimi gjenden nga koordinatat/arithmetic, jo nga emri i titullit."""
        lines = []
        # Titujt nuk japin kuptim dhe kolonat janë në renditje jo standarde:
        # përshkrimi | vlera | çmimi | njësia | sasia.
        for text, x in [
            ('Column A', 20), ('Column B', 120), ('Column C', 220),
            ('Column D', 320), ('Column E', 400),
        ]:
            lines.append(line(text, x, 100, x + 70))
        for y, name, qty, price, total in [
            (135, 'Widget', '2', '12.00', '24.00'),
            (170, 'Gadget', '3', '4.00', '12.00'),
        ]:
            for text, x, width in [
                (name, 20, 70), (total, 120, 50), (price, 220, 45),
                ('pcs', 320, 35), (qty, 400, 25),
            ]:
                lines.append(line(text, x, y, x + width))

        result = parse(lines)

        self.assertEqual(result['items'], [
            {'name': 'Widget', 'qty': 2.0, 'unit': 'pcs', 'price': 12.0},
            {'name': 'Gadget', 'qty': 3.0, 'unit': 'pcs', 'price': 4.0},
        ])
        self.assertEqual(result['subtotal'], 36.0)
        self.assertEqual(result['total'], 36.0)
        self.assertEqual(result['table_confidence'], 0.65)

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

    def test_aliaset_e_kolonave_dhe_roli_i_shitesit_me_id_te_huaj(self):
        """Titujt e shkurtër nuk duhet të ngatërrojnë neton, TVSH-në dhe totalin."""
        lines = [
            line('SHITESI', 20, 20, 90),
            line('Nipt/Id: L439044011', 20, 45, 160),
            line('SIMS TRANSPORT DOOEL', 20, 70, 190),
            line('Nipt/Id: MK4030008026816', 20, 95, 180),
            line('BLERESI', 400, 20, 80),
            line('Pershkrimi', 20, 140, 90),
            line('Nj.M', 180, 140, 45),
            line('Sasia', 250, 140, 45),
            line('Cmimi', 320, 140, 80),
            line('Total pa TVSH', 430, 140, 105),
            line('TVSH', 570, 140, 45),
            line('Total me TVSH', 680, 140, 110),
            line('Transport', 20, 175, 85),
            line('cope', 180, 175, 40),
            line('1', 255, 175, 15),
            line('3500', 330, 175, 45),
            line('3500', 450, 175, 45),
            line('0', 580, 175, 15),
            line('3500', 700, 175, 45),
            line('Total pa TVSH', 430, 210, 105),
            line('3500', 450, 210, 45),
            line('Total TVSH', 500, 235, 75),
            line('0', 580, 235, 15),
            line('Total me TVSH', 680, 260, 110),
            line('3500', 700, 260, 45),
        ]

        result = parse(lines)

        self.assertEqual(result['vendor'], 'SIMS TRANSPORT DOOEL')
        self.assertEqual(result['nuis'], 'MK4030008026816')
        self.assertEqual(result['items'], [{
            'name': 'Transport', 'qty': 1.0, 'unit': 'cope', 'price': 3500.0,
        }])
        self.assertEqual(result['subtotal'], 3500.0)
        self.assertEqual(result['vat'], 0.0)
        self.assertEqual(result['vat_rate'], 0)
        self.assertEqual(result['total'], 3500.0)

    def test_monedia_baze_fiton_kundervleren_e_konvertuar(self):
        lines = [
            line('Description', 20, 100, 140),
            line('Unit', 180, 100, 220),
            line('Qty', 250, 100, 285),
            line('Unit price', 320, 100, 400),
            line('Net amount', 420, 100, 510),
            line('VAT', 530, 100, 565),
            line('Total', 600, 100, 650),
            line('Freight', 20, 135, 80),
            line('pcs', 180, 135, 215),
            line('1', 250, 135, 265),
            line('2195.00', 320, 135, 385),
            line('2195.00', 420, 135, 485),
            line('0.00', 530, 135, 565),
            line('2195.00', 600, 135, 665),
            line('Total pa TVSH', 420, 170, 510),
            line('2,195.00 EUR', 560, 170, 650),
            line('TVSH', 530, 188, 565),
            line('0.00 EUR', 560, 188, 650),
            line('Total me TVSH', 600, 206, 680),
            line('2,195.00 EUR', 560, 206, 650),
            # Kundërvlera në lekë nuk duhet të zëvendësojë EUR-in.
            line('Total pa TVSH', 420, 240, 510),
            line('196,298.85 LEK', 550, 240, 680),
            line('TVSH', 530, 258, 565),
            line('0.00 LEK', 560, 258, 650),
            line('Total me TVSH', 600, 276, 680),
            line('196,298.85 LEK', 550, 276, 680),
        ]

        result = parse(lines)

        self.assertEqual(result['total'], 2195.0)
        self.assertEqual(result['subtotal'], 2195.0)
        self.assertEqual(result['vat'], 0.0)
        self.assertEqual(result['currency'], 'EUR')
        self.assertEqual(result['items'], [{
            'name': 'Freight', 'qty': 1.0, 'unit': 'pcs', 'price': 2195.0,
        }])

    def test_titujt_holandisht_zbulohen_sipas_kuptimit(self):
        lines = [
            line('Dutch Services BV', 20, 20, 160),
            line('Omschrijving', 20, 100, 140),
            line('Eenheid', 180, 100, 230),
            line('Aantal', 250, 100, 300),
            line('Eenheidsprijs', 320, 100, 420),
            line('Bedrag excl. btw', 440, 100, 560),
            line('Btw', 580, 100, 615),
            line('Bedrag incl. btw', 640, 100, 770),
            line('Dienst', 20, 135, 80),
            line('uur', 180, 135, 220),
            line('2', 250, 135, 270),
            line('12.50', 320, 135, 375),
            line('25.00', 440, 135, 495),
            line('5.00', 580, 135, 620),
            line('30.00', 640, 135, 695),
            line('Subtotaal', 440, 170, 520),
            line('25.00 EUR', 640, 170, 730),
            line('Btw', 580, 188, 615),
            line('5.00 EUR', 640, 188, 730),
            line('Totaal', 640, 206, 700),
            line('30.00 EUR', 640, 206, 730),
        ]

        result = parse(lines)

        self.assertEqual(result['vendor'], 'Dutch Services BV')
        self.assertEqual(result['items'], [{
            'name': 'Dienst', 'qty': 2.0, 'unit': 'uur', 'price': 12.5,
        }])
        self.assertEqual(result['subtotal'], 25.0)
        self.assertEqual(result['vat'], 5.0)
        self.assertEqual(result['total'], 30.0)
        self.assertEqual(result['currency'], 'EUR')

    def test_renditja_e_kolonave_mund_te_ndryshoje(self):
        lines = [
            line('Acme Logistics', 20, 20, 160),
            line('Description', 20, 100, 140),
            line('Total incl VAT', 170, 100, 270),
            line('Unit price', 300, 100, 380),
            line('Unit', 410, 100, 450),
            line('Quantity', 480, 100, 550),
            line('VAT', 580, 100, 615),
            line('Net amount', 650, 100, 740),
            line('Service', 20, 135, 80),
            line('hour', 410, 135, 450),
            line('2', 480, 135, 500),
            line('12.50', 300, 135, 355),
            line('5.00', 580, 135, 620),
            line('30.00', 170, 135, 225),
            line('25.00', 650, 135, 705),
            line('Subtotal', 650, 170, 720),
            line('25.00 EUR', 170, 170, 250),
            line('VAT', 580, 188, 615),
            line('5.00 EUR', 170, 188, 250),
            line('Grand total', 170, 206, 250),
            line('30.00 EUR', 170, 206, 250),
        ]

        result = parse(lines)

        self.assertEqual(result['vendor'], 'Acme Logistics')
        self.assertEqual(result['items'], [{
            'name': 'Service', 'qty': 2.0, 'unit': 'hour', 'price': 12.5,
        }])
        self.assertEqual(result['subtotal'], 25.0)
        self.assertEqual(result['vat'], 5.0)
        self.assertEqual(result['total'], 30.0)
        self.assertEqual(result['currency'], 'EUR')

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

    def test_confidence_penalizon_bilancin_e_pamundur(self):
        lines = [
            line('Nentotali', 20, 100, 90),
            line('20.00', 130, 100, 180),
            line('TVSH', 20, 130, 50),
            line('7.00', 130, 130, 180),
            line('Totali', 20, 160, 55),
            line('24.00', 130, 160, 180),
        ]

        result = parse(lines)

        self.assertEqual(result['subtotal'], 20.0)
        self.assertEqual(result['vat'], 7.0)
        self.assertEqual(result['total'], 24.0)
        self.assertLess(result['confidence'], 0.80)


if __name__ == '__main__':
    unittest.main()
