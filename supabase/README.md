# SOM Supabase deployment notes

The production project is the shared database `hxqojwvegkdrhhvpyhlc`.

Applied migrations (in order) include:

- `multi_tenant_saas_schema_v3`
- `multi_tenant_onboarding_rpc_v1`
- `multi_tenant_saas_chat_billing_rpc`
- `multi_tenant_saas_rls`
- `multi_tenant_saas_supervisor`
- `multi_tenant_auth_onboarding`
- `multi_tenant_saas_security_v2`
- `multi_tenant_saas_admin_v2`
- `multi_tenant_saas_storage_v2`
- `multi_tenant_saas_billing_v2`
- `chat_boot_qualify_request_lookup` — fixes the transactional Chat Boot RPC by
  qualifying request-table columns that otherwise collide with `RETURNS TABLE`
  output names such as `kind` and `owner_id`.

`supabase_multitenant.sql` is retained as a design/replay draft from the earlier
single-file work; it is not a verbatim dump of the inline migrations above.
Use the live migration history as the source of truth.

## Billing function

`functions/billing/index.ts` is deployed as the `billing` Supabase Edge Function.
It exposes:

- `POST /functions/v1/billing/checkout` for authenticated tenant admins;
- `POST /functions/v1/billing/webhook` for Stripe's signed webhook events.

The function is deliberately fail-closed until the following project secrets are
configured with real Stripe values:

- `STRIPE_SECRET_KEY`
- `STRIPE_WEBHOOK_SECRET`

Set `provider_price_id` on the corresponding active `som_plans` rows. Then point
Stripe's webhook endpoint to:

`https://hxqojwvegkdrhhvpyhlc.supabase.co/functions/v1/billing/webhook`

The webhook handler is idempotent through `som_billing_events` and applies plan,
period, cancellation, and payment-failure state transitions through the
service-role-only `som_apply_billing_event` RPC.
