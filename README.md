# OCR i vërtetë — si funksionon

## Çfarë ndryshoi

Më parë OCR-i ishte **i simuluar** (kthente të dhëna shembull). Tani **lexon vërtet foton** dhe nxjerr të dhënat e faturës.

## Motori

**RapidOCR** (ONNX Runtime) — rrjet nervor OCR që punon **offline**, pa internet, pa shërbime të paguara.
- Zbulon tekstin + vendndodhjen e çdo rreshti në foto
- Punon me shqip, holandisht, anglisht, italisht
- ~0.5–1.5 sekonda për faturë

## Arkitektura

```
Telefon/Kompjuter                     Serveri
┌──────────────────┐    POST         ┌─────────────────────┐
│ Foto e kuponit   │  /api/ocr       │ RapidOCR (ONNX)     │
│      ↓           │ ─────────────>  │      ↓              │
│ FormData(image)  │                 │ Parser heuristik    │
│      ↓           │  <───────────── │      ↓              │
│ Fushat e plotuara│     JSON        │ vendor, date, total │
└──────────────────┘                 │ items, TVSH, targa  │
                                     └─────────────────────┘
```

## Skedarët

| Skedari | Roli |
|---|---|
| `/home/user/ocr/ocr_engine.py` | Motori OCR + parseri që kthen tekst → të dhëna |
| `/home/user/ocr/server.py` | Serveri: shërben app-in + API `/api/ocr` |

## API-ja

```bash
curl -X POST "http://localhost:8080/api/ocr?kind=purchase" -F "image=@fatura.jpg"
```

Përgjigjja:
```json
{
  "ok": true,
  "vendor": "GAMA SH.P.K",
  "date": "2026-12-05",
  "total": 52.03,
  "subtotal": 43.36,
  "vat": 8.67,
  "vat_rate": 20,
  "invoiceNo": "2026/4471",
  "nuis": "L12345678A",
  "liter": null,
  "pricePerL": null,
  "plate": null,
  "items": [
    {"name": "Doreza sigurie", "qty": 1, "price": 12.95},
    {"name": "Shirit ngjites", "qty": 1, "price": 3.49}
  ],
  "ocrText": "GAMA SH.P.K \nRr. Industriale 12...",
  "confidence": 0.822,
  "lineCount": 17
}
```

`kind=fuel` shton: `liter`, `pricePerL`, `plate`.

## Si e gjen secilin fushë

| Fusha | Metoda |
|---|---|
| **Furnitori** | Rreshti i parë me tekst që s'është datë/total |
| **Data** | Regex `DD.MM.YYYY`, `DD/MM/YYYY`, `DD-MM-YY` |
| **Totali** | Fjalë kyçe: `TOTALI, TOTAAL, TOTAL, TE BETALEN, SHUMA, GJITHSEJ` → merr numrin monetar të atij rreshti. Nëse s'gjendet, merr vlerën më të madhe në fundin e dokumentit |
| **Nëntotali** | `NENTOTALI, SUBTOTAAL, SUBTOTAL, NETO, EXCL` |
| **TVSH** | `TVSH, BTW, VAT, TAX` + përqindja (`20%`, `21%`) |
| **Litrat** | Regex `41.20 L / 41,20 lt / 41.20 litra` |
| **Çmimi/L** | `1.885 €/L` ose llogaritet `total ÷ litra` |
| **Targa** | Regex targash: `AB-123-CD`, `NL-123-AB` |
| **NUIS** | `L12345678A` (format shqiptar) |
| **Nr. faturës** | Pas `FATURE NR / INVOICE / BON NR / FACTUUR` |
| **Artikujt** | Rresht me emër + çmim, ose emër në një rresht + çmim në rreshtin tjetër |

## Testet e kryera

| Dokumenti | Totali pritur | Totali i nxjerrë | Rezultati |
|---|---|---|---|
| Faturë shqip (Gama) | 52.03 | **52.03** | ✅ |
| Faturë holandeze (Bouwmarkt) | 140.42 | **140.42** | ✅ |
| Foto reale me zhurmë/kënd/blur (Alba Market) | 202.32 | **202.32** | ✅ |
| Kupon naftë (Shell, 41.2 L) | 77.66 | **77.66** | ✅ |

Gjithashtu nxori saktë: **NUIS** `L12345678A`, **nr. fature** `2026/4471`, **TVSH** 8.67 (20%), **targën** `AB-123-CD`.

## Sjellja kur fotoja nuk lexohet

- **Foto bosh / e errët** → mesazh i qartë: *"Nuk u lexua asnjë tekst në foto. Provoni një foto më të ndritshme, më të drejtë dhe pa hije."* + butoni **"Provo përsëri"**
- **Totali s'u gjet** → paralajmërim i verdhë: *"Totali nuk u gjet automatikisht — plotësojeni me dorë"*
- **Saktësia e ulët** → shfaqet përqindja reale, jo një numër i rremë

## Në prodhim (Supabase)

Ky motor do të vendoset në një **Edge Function** ose një shërbim të vogël Python/Node, i thirrur nga app-i. Alternativa e menaxhuar: **Google Cloud Vision** ose **AWS Textract** (saktësi më e lartë për fatura komplekse, ~1.50 € / 1000 faqe).

## Nisja e serverit

```bash
python3 -u /home/user/ocr/server.py
# -> SOM + OCR live në 0.0.0.0:8080
```
