import assert from "node:assert/strict";
import test from "node:test";
import { MorphyAPIError, MorphySDKClient } from "../dist/index.js";

test("TypeScript SDK enforces HTTPS outside loopback and hides tokens", () => {
  assert.throws(() => new MorphySDKClient({ baseUrl: "http://remote.example.com" }));
  assert.throws(() => new MorphySDKClient({ baseUrl: "https://user:pw@remote.example.com" }));
  assert.throws(() => new MorphySDKClient({ baseUrl: "https://api.example.com?token=secret" }));
  const client = new MorphySDKClient({ baseUrl: "https://api.example.com", token: "secret-tok" });
  assert.ok(client);
});

test("TypeScript SDK covers v1, v2 jobs, providers, privacy, federation, and MCP validation", async () => {
  const orgId = "11111111-1111-4111-8111-111111111111";
  const dbId = "22222222-2222-4222-8222-222222222222";
  const jobId = "33333333-3333-4333-8333-333333333333";
  const approvalId = "44444444-4444-4444-8444-444444444444";
  const receiptId = "55555555-5555-4555-8555-555555555555";
  const seen = [];

  const mockFetch = async (url, init) => {
    seen.push({ url: String(url), method: init?.method });
    if (String(url).endsWith("/api/health/live")) {
      return new Response(JSON.stringify({ status: "alive", service: "morphy-engine" }), { status: 200 });
    }
    if (String(url).includes("/missing")) {
      return new Response(JSON.stringify({ detail: "Not found" }), { status: 404 });
    }
    return new Response(JSON.stringify({ ok: true, id: jobId }), { status: 200 });
  };

  const client = new MorphySDKClient({
    baseUrl: "http://127.0.0.1:8000",
    token: "synth-bearer",
    fetchImpl: mockFetch,
  });

  const live = await client.healthLive();
  assert.equal(live.status, "alive");
  await client.getSchema(dbId);
  await client.submitJob(orgId, dbId, "SELECT 1", "idem-key-12345");
  await client.putProviderSettings(orgId, {
    provider: "gemini",
    model: "gemini-2.5-flash-lite",
    api_key: "fake-key",
    free_account_confirmed: true,
  });
  await client.probeProvider(orgId);
  await client.getPrivacyPreview(jobId, orgId);
  await client.getPrivacyReceipt(jobId, receiptId, orgId);
  await client.getSanitizedReceipt(receiptId, orgId);
  await client.prepareFederation(orgId, { version: 1 });
  await client.approveFederation(approvalId, orgId, true);
  await client.submitFederation(approvalId, orgId, "fed-key-12345");
  await client.getFederationJob(jobId, orgId);
  await client.cancelFederationJob(jobId, orgId);
  await client.validateMcpQuery(orgId, dbId, "SELECT 1");

  assert.throws(() => client.approveFederation(approvalId, orgId, false));
  assert.ok(seen.length >= 14);
  await assert.rejects(
    async () => {
      const c2 = new MorphySDKClient({
        baseUrl: "http://127.0.0.1:8000",
        token: "synth-bearer",
        fetchImpl: async () => new Response(JSON.stringify({ detail: "denied" }), { status: 403 }),
      });
      await c2.getJob(jobId, orgId);
    },
    (err) => err instanceof MorphyAPIError && err.statusCode === 403,
  );
});
