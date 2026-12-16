import json
from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]


class MultiTenantSaaSAuditTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = (ROOT / "soc.html").read_text()
        cls.sql = (ROOT / "supabase_multitenant.sql").read_text()
        cls.billing = (ROOT / "supabase/functions/billing/index.ts").read_text()

    def test_frontend_has_onboarding_context_invites_and_billing_hooks(self):
        for marker in (
            "/rest/v1/rpc/som_get_context",
            "som_tenant_memberships?select=user_id,role,status,tenant_id",
            "membersById",
            "membershipStatus",

            "/rest/v1/rpc/som_create_tenant",
            "/rest/v1/rpc/som_accept_invite",
            "/rest/v1/rpc/som_create_invite",
            "/rest/v1/rpc/som_update_member",
            "/functions/v1/billing/checkout",
            "_tenantContext",
            "provider_price_id",
        ):
            self.assertIn(marker, self.html)

    def test_new_storage_uploads_are_not_public_or_global(self):
        self.assertIn("return 'som://kupona/' + objectName", self.html)
        self.assertIn("tenantId + '/' + s.user.id + '/' + emri", self.html)
        self.assertNotIn("/storage/v1/object/public/kupona/", self.html)
        self.assertIn("somHydrateStorage", self.html)

    def test_vercel_serves_frontend_and_api_from_one_project(self):
        ignore = (ROOT / ".vercelignore").read_text()
        self.assertNotIn("soc.html", ignore)
        self.assertNotIn("index.html", ignore)
        config = json.loads((ROOT / "vercel.json").read_text())
        self.assertEqual(config["routes"][0]["dest"], "/app.py")
        self.assertEqual(config["routes"][1]["dest"], "/soc.html")

    def test_chat_boot_request_lookup_qualifies_returns_table_columns(self):
        start = self.sql.index("create or replace function public.som_chat_boot_create")
        end = self.sql.index("revoke all on function public.som_save_settings", start)
        function_sql = self.sql[start:end]
        self.assertIn("select r.actor_id,r.kind,r.object_id,r.order_id,r.notification_id,r.owner_id", function_sql)
        self.assertIn("from som_chat_boot_requests r", function_sql)
        self.assertNotIn("select actor_id,kind,object_id,order_id,notification_id,owner_id", function_sql)

    def test_sql_draft_documents_tenant_and_billing_contract(self):
        for marker in (
            "som_tenants",
            "som_tenant_memberships",
            "som_subscriptions",
            "som_billing_events",
            "som_current_tenant_id",
            "som_chat_boot_tick",
            "som_handle_new_user",
        ):
            self.assertIn(marker, self.sql)
        self.assertIn("som_apply_billing_event", self.billing)
        self.assertIn("STRIPE_WEBHOOK_SECRET", self.billing)
        self.assertIn("provider_price_id", self.billing)


if __name__ == "__main__":
    unittest.main()
