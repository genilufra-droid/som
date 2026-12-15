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
        body = 'global.window = globalThis;\n' + body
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
              "S.settings.currency = 'ALL';\n"
              "if (toBaseAmount(100, 'ALL') !== 1) throw new Error('invoice conversion failed');\n"
        )

    def test_merge_i_cilësimeve_nuk_humb_fushat_dhe_bllokon_mbishkrimin(self):
        start = self.html.index('function defaultSettings()')
        end = self.html.index('// ---------------- Seed data ----------------', start)
        helpers = self.html[start:end]
        self._run_node(
            "let S = {settings: {}};\n"
            + helpers
            + "const m = __somMergeSettings("
              "{currency:'EUR', vat:20, company:{name:'A', nui:'1'}, future:{keep:'base'}},"
              "{currency:'ALL', vat:0, company:{name:'A', nui:'2'}, future:{keep:'local'}},"
              "{currency:'EUR', vat:20, company:{name:'B', nui:'1'}, remoteOnly:true, future:{keep:'remote'}},"
              "false);\n"
              "if (m.settings.currency !== 'ALL' || m.settings.vat !== 0) throw new Error('local changes lost');\n"
              "if (m.settings.company.name !== 'B' || m.settings.company.nui !== '2') throw new Error('nested merge failed');\n"
              "if (m.settings.remoteOnly !== true) throw new Error('new fields lost');\n"
              "if (!m.conflicts.includes('future.keep')) throw new Error('conflict not recorded');\n"
              "if (m.settings.future.keep !== 'remote') throw new Error('remote conflict policy failed');\n"
        )

    def test_ndryshimet_e_gjendjes_kalojne_ne_normalizues(self):
        self.assertIn('S.settings = normalizeSettings(S.settings);', self.html)
        self.assertIn('const incomingSettings = nova.settings', self.html)
        self.assertNotIn('S = data; save(); currentUserId =', self.html)
        self.assertIn('sinkronizimNePritje = true', self.html)
        self.assertIn('function retrySettingsSync()', self.html)

    def test_konfigurimi_cloud_dhe_monedha_e_fatures_jane_te_versionuara(self):
        self.assertIn('settingsState', self.html)
        self.assertIn('/rest/v1/som_settings?', self.html)
        self.assertIn('/rest/v1/rpc/som_save_settings', self.html)
        self.assertIn('invoiceCurrency()', self.html)
        self.assertIn('id="cf-currency"', self.html)
        self.assertIn("const currency = $('#cf-currency').value === 'ALL' ? 'ALL' : 'EUR';", self.html)
        self.assertNotIn('id="cur-select"', self.html)
        self.assertNotIn("total, currency: 'EUR', status: 'pending_review'", self.html)
        schema = Path(__file__).resolve().parents[1].joinpath('supabase_setup.sql').read_text()
        self.assertIn('create table if not exists public.som_settings', schema)
        self.assertIn('create or replace function public.som_save_settings', schema)
        self.assertIn('update public.som_settings as s', schema)
        self.assertIn('where s.scope = p_scope', schema)
        self.assertIn('som_settings_conflicts', schema)
        self.assertIn('som_is_manager_or_admin', schema)
        self.assertIn('drop policy if exists "som_purchases_all"', schema)
        self.assertIn('drop policy if exists "som_fuel_all"', schema)
        self.assertNotIn('create policy "som_purchases_all"', schema)
        self.assertNotIn('create policy "som_fuel_all"', schema)
        self.assertIn('set search_path = pg_catalog, public', schema)
        self.assertIn('som_purchases_delete', schema)
        self.assertIn('som_fuel_delete', schema)
        self.assertIn('grant select, insert, update, delete on public.purchases', schema)


if __name__ == '__main__':
    unittest.main()
