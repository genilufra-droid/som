import shutil
import subprocess
import unittest
from pathlib import Path


class FrontendSettingsAuditTest(unittest.TestCase):
    """Smoke tests for the inline frontend state helpers.

    soc.html is intentionally a single-file frontend, so these checks execute
    the real helper functions rather than copying their implementation into a
    second test module.
    """

    @classmethod
    def setUpClass(cls):
        cls.html = Path(__file__).resolve().parents[1].joinpath('soc.html').read_text()
        cls.node = shutil.which('node')

    def _run_node(self, body):
        if not self.node:
            self.skipTest('Node.js nuk gjendet në ambientin e testit')
        result = subprocess.run(
            [self.node, '-e', body], capture_output=True, text=True, timeout=10
        )
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)

    def test_normalizimi_ruan_monedhen_dhe_vlerat_zero(self):
        start = self.html.index('function defaultSettings()')
        end = self.html.index('// ---------------- Seed data ----------------', start)
        helpers = self.html[start:end]
        self._run_node(
            "let S = {settings: {}};\n"
            + helpers
            + "const s = normalizeSettings({currency:'ALL', euroLek:103.2, vat:0, leaveDays:0, "
              "company:{name:'Kompania'}, rptSeq:{purchases:4}});\n"
              "if (s.currency !== 'ALL' || s.euroLek !== 103.2 || s.vat !== 0 || s.leaveDays !== 0) "
              "throw new Error(JSON.stringify(s));\n"
              "if (s.company.name !== 'Kompania' || s.rptSeq.purchases !== 4) throw new Error('nested settings lost');\n"
        )

    def test_shfaqja_ne_lek_konverton_vleren_euro(self):
        helper_start = self.html.index('function settingNumber(')
        helper_end = self.html.index('// ---------------- Seed data ----------------', helper_start)
        money_start = self.html.index('// ---------- Monedha: LEK dhe EURO ----------')
        money_end = self.html.index('const fmtDurLive', money_start)
        source = self.html[helper_start:helper_end] + self.html[money_start:money_end]
        self._run_node(
            "let S = {settings: {currency:'ALL', euroLek:100}};\n"
            + source
            + "if (money(2) !== '200 L') throw new Error(money(2));\n"
              "if (money(2, 'EUR') !== '€2.00') throw new Error(money(2, 'EUR'));\n"
              "S.settings.currency = 'EUR';\n"
              "if (money(2) !== '€2.00') throw new Error(money(2));\n"
        )

    def test_ndryshimet_e_gjendjes_kalojne_ne_normalizues(self):
        self.assertIn('S.settings = normalizeSettings(S.settings);', self.html)
        self.assertIn('const incomingSettings = nova.settings', self.html)
        self.assertNotIn('S = data; save(); currentUserId =', self.html)


if __name__ == '__main__':
    unittest.main()
