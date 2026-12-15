import { createClient } from "npm:@supabase/supabase-js@2";

const corsHeaders = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Headers": "authorization, apikey, content-type, stripe-signature",
  "Access-Control-Allow-Methods": "POST, OPTIONS",
};

const supabaseUrl = Deno.env.get("SUPABASE_URL") ?? "";
const serviceRoleKey = Deno.env.get("SUPABASE_SERVICE_ROLE_KEY") ?? "";
const stripeSecret = Deno.env.get("STRIPE_SECRET_KEY") ?? "";
const webhookSecret = Deno.env.get("STRIPE_WEBHOOK_SECRET") ?? "";
const appOrigin = (Deno.env.get("APP_ORIGIN") ?? "https://som-ocr.vercel.app").replace(/\/$/, "");
const supabase = createClient(supabaseUrl, serviceRoleKey, {
  auth: { persistSession: false, autoRefreshToken: false },
});

function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { ...corsHeaders, "Content-Type": "application/json" },
  });
}

function bearer(req: Request) {
  const value = req.headers.get("authorization") ?? "";
  return value.replace(/^Bearer\s+/i, "").trim();
}

async function stripePost(path: string, form: URLSearchParams) {
  if (!stripeSecret) throw new Error("STRIPE_SECRET_KEY nuk është konfiguruar");
  const response = await fetch(`https://api.stripe.com/v1/${path}`, {
    method: "POST",
    headers: {
      Authorization: `Bearer ${stripeSecret}`,
      "Content-Type": "application/x-www-form-urlencoded",
    },
    body: form,
  });
  const payload = await response.json().catch(() => ({}));
  if (!response.ok) {
    const message = payload?.error?.message || `Stripe HTTP ${response.status}`;
    throw new Error(message);
  }
  return payload;
}

function appUrl(path: string) {
  return `${appOrigin}${path.startsWith("/") ? path : `/${path}`}`;
}

async function authenticatedUser(req: Request) {
  const token = bearer(req);
  if (!token) return null;
  const { data, error } = await supabase.auth.getUser(token);
  if (error || !data.user) return null;
  return data.user;
}

async function tenantForUser(userId: string) {
  const { data: membership, error: membershipError } = await supabase
    .from("som_tenant_memberships")
    .select("tenant_id,role,status")
    .eq("user_id", userId)
    .eq("status", "active")
    .maybeSingle();
  if (membershipError) throw membershipError;
  if (!membership || !["owner", "admin", "coordinator"].includes(membership.role)) return null;

  const [{ data: tenant, error: tenantError }, { data: subscription, error: subscriptionError }] = await Promise.all([
    supabase.from("som_tenants").select("id,slug,name,status").eq("id", membership.tenant_id).maybeSingle(),
    supabase.from("som_subscriptions").select("*").eq("tenant_id", membership.tenant_id).maybeSingle(),
  ]);
  if (tenantError) throw tenantError;
  if (subscriptionError) throw subscriptionError;
  if (!tenant || tenant.status !== "active" || !subscription) return null;
  return { membership, tenant, subscription };
}

async function checkout(req: Request, body: Record<string, unknown>) {
  const user = await authenticatedUser(req);
  if (!user) return json({ error: "Kërkohet hyrja në llogari" }, 401);
  const account = await tenantForUser(user.id);
  if (!account) return json({ error: "Vetëm administratori i kompanisë mund të menaxhojë pagesën" }, 403);

  const action = body.action === "portal" ? "portal" : "checkout";
  if (action === "portal") {
    const customer = account.subscription.provider_customer_id;
    if (!customer) return json({ error: "Kompania nuk ka ende klient Stripe. Hap checkout-in e planit fillimisht." }, 409);
    const session = await stripePost("billing_portal/sessions", new URLSearchParams({
      customer,
      return_url: appUrl("/?billing=returned"),
    }));
    return json({ url: session.url, action: "portal" });
  }

  const planCode = String(body.plan_code ?? "").trim().toLowerCase();
  if (!planCode || planCode === "free") return json({ error: "Zgjidh një plan me pagesë" }, 400);
  const { data: plan, error: planError } = await supabase
    .from("som_plans")
    .select("code,name,price_monthly_cents,provider_price_id,active")
    .eq("code", planCode)
    .eq("active", true)
    .maybeSingle();
  if (planError) throw planError;
  if (!plan) return json({ error: "Plani nuk ekziston" }, 404);
  if (!plan.provider_price_id) {
    return json({ error: "Ky plan nuk ka ende Stripe Price ID. Plotëso provider_price_id në katalogun e planeve." }, 503);
  }

  const form = new URLSearchParams({
    mode: "subscription",
    "line_items[0][price]": plan.provider_price_id,
    "line_items[0][quantity]": "1",
    success_url: appUrl("/?billing=success"),
    cancel_url: appUrl("/?billing=cancelled"),
    client_reference_id: account.tenant.id,
    "metadata[tenant_id]": account.tenant.id,
    "metadata[plan_code]": plan.code,
    "subscription_data[metadata][tenant_id]": account.tenant.id,
    "subscription_data[metadata][plan_code]": plan.code,
    allow_promotion_codes: "true",
  });
  const customer = account.subscription.provider_customer_id;
  if (customer) form.set("customer", customer);
  else if (user.email) form.set("customer_email", user.email);

  const session = await stripePost("checkout/sessions", form);
  return json({ url: session.url, session_id: session.id, action: "checkout" });
}

function hex(bytes: Uint8Array) {
  return Array.from(bytes).map((byte) => byte.toString(16).padStart(2, "0")).join("");
}

function equalBytes(a: Uint8Array, b: Uint8Array) {
  if (a.length !== b.length) return false;
  let diff = 0;
  for (let i = 0; i < a.length; i++) diff |= a[i] ^ b[i];
  return diff === 0;
}

async function validStripeSignature(raw: string, header: string | null) {
  if (!webhookSecret || !header) return false;
  const parts = header.split(",");
  const timestamp = parts.find((part) => part.startsWith("t="))?.slice(2);
  const signatures = parts.filter((part) => part.startsWith("v1=")).map((part) => part.slice(3));
  if (!timestamp || !/^\d+$/.test(timestamp) || signatures.length === 0) return false;
  if (Math.abs(Date.now() / 1000 - Number(timestamp)) > 300) return false;
  const key = await crypto.subtle.importKey(
    "raw",
    new TextEncoder().encode(webhookSecret),
    { name: "HMAC", hash: "SHA-256" },
    false,
    ["sign"],
  );
  const digest = new Uint8Array(await crypto.subtle.sign("HMAC", key, new TextEncoder().encode(`${timestamp}.${raw}`)));
  return signatures.some((signature) => {
    if (!/^[0-9a-f]+$/i.test(signature)) return false;
    const bytes = new Uint8Array(signature.match(/.{1,2}/g)!.map((pair) => parseInt(pair, 16)));
    return equalBytes(digest, bytes);
  });
}

async function webhook(req: Request) {
  const raw = await req.text();
  if (!(await validStripeSignature(raw, req.headers.get("stripe-signature")))) {
    return json({ error: "Stripe signature e pavlefshme" }, 400);
  }
  let event: Record<string, unknown>;
  try {
    event = JSON.parse(raw);
  } catch {
    return json({ error: "Payload JSON i pavlefshëm" }, 400);
  }
  const { data, error } = await supabase.rpc("som_apply_billing_event", {
    p_provider: "stripe",
    p_provider_event_id: String(event.id ?? ""),
    p_event_type: String(event.type ?? ""),
    p_payload: event,
  });
  if (error) {
    console.error("billing rpc", error);
    return json({ error: "Reconciliation dështoi" }, 500);
  }
  if (data?.retryable) return json({ error: "Tenant-i nuk u gjet ende; Stripe duhet ta provojë përsëri" }, 500);
  return json({ received: true, result: data });
}

Deno.serve(async (req) => {
  if (req.method === "OPTIONS") return new Response("ok", { headers: corsHeaders });
  if (req.method !== "POST") return json({ error: "Metoda nuk lejohet" }, 405);
  try {
    const path = new URL(req.url).pathname;
    if (path.endsWith("/webhook")) return await webhook(req);
    if (!supabaseUrl || !serviceRoleKey) return json({ error: "Supabase secrets mungojnë" }, 503);
    if (!stripeSecret) return json({ error: "Stripe nuk është aktivizuar ende në këtë instalim" }, 503);
    const body = await req.json().catch(() => ({}));
    return await checkout(req, body);
  } catch (error) {
    console.error("billing", error);
    return json({ error: error instanceof Error ? error.message : "Billing dështoi" }, 500);
  }
});
