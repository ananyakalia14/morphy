/**
 * Thin, typed TypeScript SDK interface matching MORPHY's confirmed HTTP contracts.
 * Zero runtime dependencies (uses native fetch). Never stores credentials.
 */

export type ExportFormat = "csv" | "parquet";
export type ProviderName = "groq" | "cloudflare" | "openrouter" | "gemini" | "nvidia";

export interface HealthResponse {
  status: string;
  service?: string;
  version?: string;
}

export interface SchemaResponse {
  dialect: string;
  tables: Record<string, Record<string, string>>;
}

export interface GenerateResponse {
  sql: string;
  requires_execution: boolean;
  provider?: string;
}

export interface QueryResponse {
  columns: string[];
  rows: unknown[][];
  sql: string;
  row_count: number;
  elapsed_ms?: number;
}

export interface JobStatusResponse {
  id: string;
  org_id: string;
  database_id: string;
  state: "QUEUED" | "RUNNING" | "SUCCEEDED" | "FAILED" | "CANCELLED";
  attempt: number;
  max_attempts: number;
  cancel_requested: boolean;
  error_code: string | null;
  created_at: string;
  updated_at: string;
  finished_at: string | null;
}

export interface ExportHandleResponse {
  id: string;
  job_id: string;
  format: ExportFormat;
  expires_at: string;
  status: "AVAILABLE_ON_DEMAND";
}

export interface ProviderSettingsResponse {
  configured: boolean;
  provider?: ProviderName;
  model?: string;
  revision?: number;
  updated_at?: string;
  status?: "STORED_UNVERIFIED";
  inference_enabled: false;
}

export class MorphyAPIError extends Error {
  readonly statusCode: number;
  constructor(statusCode: number, message: string) {
    super(`HTTP ${statusCode}: ${message}`);
    this.name = "MorphyAPIError";
    this.statusCode = statusCode;
  }
}

export interface MorphyClientOptions {
  baseUrl: string;
  token?: string;
  fetchImpl?: typeof fetch;
}

const LOOPBACK_HOSTS = new Set(["localhost", "127.0.0.1", "[::1]"]);
const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

function validateBaseUrl(raw: string): string {
  const clean = raw.replace(/\/+$/, "");
  const parsed = new URL(clean);
  if (parsed.username || parsed.password) {
    throw new Error("Base URL must not contain embedded credentials.");
  }
  if (parsed.protocol !== "https:" && parsed.protocol !== "http:") {
    throw new Error("Base URL must use http or https.");
  }
  if (parsed.protocol !== "https:" && !LOOPBACK_HOSTS.has(parsed.hostname.toLowerCase())) {
    throw new Error("HTTPS is required for non-loopback MORPHY endpoints.");
  }
  if (parsed.search || parsed.hash) {
    throw new Error("Base URL must not contain a query string or fragment.");
  }
  return clean;
}

function assertUuid(value: string, label: string): string {
  if (!UUID_RE.test(value)) {
    throw new Error(`${label} must be a valid UUID.`);
  }
  return value.toLowerCase();
}

export class MorphySDKClient {
  readonly baseUrl: string;
  private readonly token?: string;
  private readonly fetchFn: typeof fetch;

  constructor(options: MorphyClientOptions) {
    this.baseUrl = validateBaseUrl(options.baseUrl);
    this.token = options.token;
    this.fetchFn = options.fetchImpl ?? fetch;
  }

  private headers(requireAuth: boolean, extra?: Record<string, string>): HeadersInit {
    const out: Record<string, string> = { Accept: "application/json", ...extra };
    if (this.token) {
      out.Authorization = `Bearer ${this.token}`;
    } else if (requireAuth) {
      throw new Error("Bearer token is required for this MORPHY endpoint.");
    }
    return out;
  }

  private async requestJson<T>(
    method: string,
    path: string,
    opts: { query?: Record<string, string | number>; body?: unknown; headers?: Record<string, string>; requireAuth?: boolean } = {},
  ): Promise<T> {
    const url = new URL(`${this.baseUrl}${path}`);
    if (opts.query) {
      for (const [k, v] of Object.entries(opts.query)) {
        url.searchParams.set(k, String(v));
      }
    }
    const headers = this.headers(Boolean(opts.requireAuth), {
      ...(opts.body !== undefined ? { "Content-Type": "application/json" } : {}),
      ...opts.headers,
    });
    const resp = await this.fetchFn(url.toString(), {
      method,
      headers,
      redirect: "manual",
      body: opts.body !== undefined ? JSON.stringify(opts.body) : undefined,
    });
    if (!resp.ok) {
      let msg = `Request failed (${resp.status}).`;
      try {
        const data = (await resp.json()) as { detail?: unknown };
        if (typeof data.detail === "string") msg = data.detail;
      } catch {
        // Keep opaque fallback message.
      }
      throw new MorphyAPIError(resp.status, msg);
    }
    return (await resp.json()) as T;
  }

  health(): Promise<HealthResponse> {
    return this.requestJson("GET", "/api/health");
  }

  healthLive(): Promise<{ status: string; service: string }> {
    return this.requestJson("GET", "/api/health/live");
  }

  healthReady(): Promise<Record<string, unknown>> {
    return this.requestJson("GET", "/api/health/ready");
  }

  getSchema(databaseId: string): Promise<SchemaResponse> {
    return this.requestJson("GET", `/api/engine/databases/${assertUuid(databaseId, "databaseId")}/schema`, {
      requireAuth: true,
    });
  }

  generateQuery(databaseId: string, question: string): Promise<GenerateResponse> {
    return this.requestJson("POST", `/api/engine/databases/${assertUuid(databaseId, "databaseId")}/generate`, {
      body: { question },
      requireAuth: true,
    });
  }

  executeQuery(databaseId: string, sql: string): Promise<QueryResponse> {
    return this.requestJson("POST", `/api/engine/databases/${assertUuid(databaseId, "databaseId")}/query`, {
      body: { sql },
      requireAuth: true,
    });
  }

  submitJob(
    orgId: string,
    databaseId: string,
    sql: string,
    idempotencyKey: string,
    maxResultBytes?: number,
  ): Promise<JobStatusResponse> {
    const body: Record<string, unknown> = {
      org_id: assertUuid(orgId, "orgId"),
      database_id: assertUuid(databaseId, "databaseId"),
      sql,
    };
    if (maxResultBytes !== undefined) body.max_result_bytes = maxResultBytes;
    return this.requestJson("POST", "/api/v2/jobs", {
      body,
      headers: { "Idempotency-Key": idempotencyKey },
      requireAuth: true,
    });
  }

  listJobs(orgId: string, limit = 50, offset = 0): Promise<{ jobs: JobStatusResponse[] }> {
    return this.requestJson("GET", "/api/v2/jobs", {
      query: { org_id: assertUuid(orgId, "orgId"), limit, offset },
      requireAuth: true,
    });
  }

  getJob(jobId: string, orgId: string): Promise<JobStatusResponse> {
    return this.requestJson("GET", `/api/v2/jobs/${assertUuid(jobId, "jobId")}`, {
      query: { org_id: assertUuid(orgId, "orgId") },
      requireAuth: true,
    });
  }

  cancelJob(jobId: string, orgId: string): Promise<JobStatusResponse> {
    return this.requestJson("POST", `/api/v2/jobs/${assertUuid(jobId, "jobId")}/cancel`, {
      query: { org_id: assertUuid(orgId, "orgId") },
      requireAuth: true,
    });
  }

  createExport(orgId: string, jobId: string, format: ExportFormat): Promise<ExportHandleResponse> {
    return this.requestJson("POST", "/api/v2/exports", {
      body: { org_id: assertUuid(orgId, "orgId"), job_id: assertUuid(jobId, "jobId"), format },
      requireAuth: true,
    });
  }

  getProviderSettings(orgId: string): Promise<ProviderSettingsResponse> {
    return this.requestJson("GET", `/api/v2/ai/workspaces/${assertUuid(orgId, "orgId")}/provider`, {
      requireAuth: true,
    });
  }

  deleteProviderSettings(orgId: string): Promise<ProviderSettingsResponse> {
    return this.requestJson("DELETE", `/api/v2/ai/workspaces/${assertUuid(orgId, "orgId")}/provider`, {
      requireAuth: true,
    });
  }

  putProviderSettings(
    orgId: string,
    payload: {
      provider: ProviderName;
      model: string;
      api_key: string;
      free_account_confirmed: true;
      account_id?: string;
    },
  ): Promise<ProviderSettingsResponse> {
    if (payload.free_account_confirmed !== true) {
      throw new Error("free_account_confirmed must be explicitly true.");
    }
    return this.requestJson("PUT", `/api/v2/ai/workspaces/${assertUuid(orgId, "orgId")}/provider`, {
      body: payload,
      requireAuth: true,
    });
  }

  probeProvider(orgId: string): Promise<Record<string, unknown>> {
    return this.requestJson("POST", `/api/v2/ai/workspaces/${assertUuid(orgId, "orgId")}/provider/probe`, {
      requireAuth: true,
    });
  }

  getPrivacyPreview(jobId: string, orgId: string): Promise<Record<string, unknown>> {
    return this.requestJson("GET", `/api/v2/jobs/${assertUuid(jobId, "jobId")}/privacy-preview`, {
      query: { org_id: assertUuid(orgId, "orgId") },
      requireAuth: true,
    });
  }

  getPrivacyReceipt(jobId: string, receiptId: string, orgId: string): Promise<Record<string, unknown>> {
    return this.requestJson(
      "GET",
      `/api/v2/jobs/${assertUuid(jobId, "jobId")}/privacy-receipts/${assertUuid(receiptId, "receiptId")}`,
      {
        query: { org_id: assertUuid(orgId, "orgId") },
        requireAuth: true,
      },
    );
  }

  getSanitizedReceipt(receiptId: string, orgId: string): Promise<Record<string, unknown>> {
    return this.requestJson("GET", `/api/v2/privacy/receipts/${assertUuid(receiptId, "receiptId")}`, {
      query: { org_id: assertUuid(orgId, "orgId") },
      requireAuth: true,
    });
  }

  prepareFederation(orgId: string, plan: Record<string, unknown>): Promise<Record<string, unknown>> {
    return this.requestJson("POST", "/api/v2/federation/preparations", {
      body: { org_id: assertUuid(orgId, "orgId"), plan },
      requireAuth: true,
    });
  }

  approveFederation(approvalId: string, orgId: string, confirm: true): Promise<Record<string, unknown>> {
    if (confirm !== true) throw new Error("Explicit confirm=true is required.");
    return this.requestJson(
      "POST",
      `/api/v2/federation/preparations/${assertUuid(approvalId, "approvalId")}/approve`,
      {
        body: { org_id: assertUuid(orgId, "orgId"), confirm: true },
        requireAuth: true,
      },
    );
  }

  submitFederation(
    approvalId: string,
    orgId: string,
    idempotencyKey: string,
  ): Promise<Record<string, unknown>> {
    return this.requestJson(
      "POST",
      `/api/v2/federation/preparations/${assertUuid(approvalId, "approvalId")}/submit`,
      {
        body: { org_id: assertUuid(orgId, "orgId") },
        headers: { "Idempotency-Key": idempotencyKey },
        requireAuth: true,
      },
    );
  }

  getFederationJob(jobId: string, orgId: string): Promise<Record<string, unknown>> {
    return this.requestJson("GET", `/api/v2/federation/jobs/${assertUuid(jobId, "jobId")}`, {
      query: { org_id: assertUuid(orgId, "orgId") },
      requireAuth: true,
    });
  }

  cancelFederationJob(jobId: string, orgId: string): Promise<Record<string, unknown>> {
    return this.requestJson("POST", `/api/v2/federation/jobs/${assertUuid(jobId, "jobId")}/cancel`, {
      query: { org_id: assertUuid(orgId, "orgId") },
      requireAuth: true,
    });
  }

  validateMcpQuery(orgId: string, databaseId: string, sql: string): Promise<Record<string, unknown>> {
    return this.requestJson("POST", "/api/v2/mcp/validate-query", {
      body: {
        org_id: assertUuid(orgId, "orgId"),
        database_id: assertUuid(databaseId, "databaseId"),
        sql,
      },
      requireAuth: true,
    });
  }
}
