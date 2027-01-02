import { useState } from "react";
import { engine } from "./LiveEngine";

type BlockedOperation = {
  operation: string;
  reason_code: string;
};

type PermissionDecision = {
  decision: string;
  policy_version: string;
  scope: string;
  expires_at?: string | null;
};

type ApprovalDecision = {
  approval_id: string;
  status: string;
  reviewer_role: string;
  attested_at?: string | null;
};

type SanitizedReceipt = {
  receipt_id: string;
  timestamp_utc: string;
  policy_version: string;
  provider?: string;
  model?: string;
  sanitized_question?: string;
  sanitized_outbound_content?: string;
  masked_categories?: string[];
  blocked_operations?: BlockedOperation[];
  permission_decisions?: PermissionDecision[];
  approval_decisions?: ApprovalDecision[];
  payload_sha256?: string | null;
  dispatch_status?: string;
  disposition?: string;
  prepared_at?: string;
  disclaimer?: string;
};

export function PrivacyReceiptPanel({ org }: { org: string }) {
  const [receiptId, setReceiptId] = useState("");
  const [jobId, setJobId] = useState("");
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const [receipt, setReceipt] = useState<SanitizedReceipt | null>(null);
  const [previewState, setPreviewState] = useState("");

  async function loadReceipt(e: React.FormEvent) {
    e.preventDefault();
    setLoading(true);
    setError("");
    setReceipt(null);
    try {
      const path = jobId.trim()
        ? `/v2/jobs/${jobId.trim()}/privacy-receipts/${receiptId.trim()}?org_id=${org}`
        : `/v2/privacy/receipts/${receiptId.trim()}?org_id=${org}`;
      const res = await engine<SanitizedReceipt>("", "", undefined, "GET", path);
      setReceipt(res);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setLoading(false);
    }
  }

  async function checkPreview() {
    if (!jobId.trim()) return;
    setLoading(true);
    setError("");
    setPreviewState("");
    try {
      const res = await engine<{ status?: string; columns?: string[]; rows?: unknown[][] }>(
        "",
        "",
        undefined,
        "GET",
        `/v2/jobs/${jobId.trim()}/privacy-preview?org_id=${org}`,
      );
      setPreviewState(
        `Preview disposition: ${res.status || "withheld"} (${res.rows?.length ?? 0} projected rows).`,
      );
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setLoading(false);
    }
  }

  return (
    <section className="panel" aria-label="Privacy receipt viewer">
      <h2>Privacy Receipt &amp; Sensitivity Viewer</h2>
      <p>
        Inspect sanitized outbound payloads, masked categories, blocked operations, and approval
        decisions. Raw secrets, sensitive values, and other tenants&apos; metadata are never exposed.
      </p>

      <div className="compiled">
        <span className="badge warn">Conservative latch active</span>
        <p>
          Heuristic masking is defense-in-depth — not formal differential privacy or a guarantee of
          complete PII detection.
        </p>
      </div>

      <form onSubmit={(e) => void loadReceipt(e)}>
        <label>
          Receipt ID (UUID)
          <input
            required
            value={receiptId}
            onChange={(e) => setReceiptId(e.target.value)}
            placeholder="00000000-0000-4000-8000-000000000000"
            disabled={loading}
          />
        </label>
        <label>
          Job ID (optional, for job-scoped receipt / preview check)
          <input
            value={jobId}
            onChange={(e) => setJobId(e.target.value)}
            placeholder="Optional UUID"
            disabled={loading}
          />
        </label>
        <div className="wizard-actions">
          <button className="primary" type="submit" disabled={loading || !receiptId.trim()}>
            {loading ? "Loading…" : "Load sanitized receipt"}
          </button>
          <button type="button" disabled={loading || !jobId.trim()} onClick={() => void checkPreview()}>
            Check privacy preview
          </button>
        </div>
      </form>

      {error && (
        <div role="alert" className="query-error">
          <p>{error}</p>
        </div>
      )}
      {previewState && <p role="status">{previewState}</p>}

      {receipt && (
        <div className="compiled" aria-live="polite">
          <div style={{ display: "flex", gap: "0.5rem", flexWrap: "wrap", alignItems: "center" }}>
            <span className="badge">
              {receipt.dispatch_status || receipt.disposition || "recorded"}
            </span>
            <small>
              Receipt <code>{receipt.receipt_id}</code> · {receipt.timestamp_utc || receipt.prepared_at}
            </small>
          </div>
          <p>
            Policy: <code>{receipt.policy_version}</code>
            {receipt.provider ? (
              <>
                {" "}
                · Provider: <b>{receipt.provider}</b> / <code>{receipt.model}</code>
              </>
            ) : null}
          </p>
          {receipt.payload_sha256 && (
            <p>
              Payload SHA-256: <code>{receipt.payload_sha256}</code>
            </p>
          )}
          <h3>Sensitivity &amp; Masked Categories</h3>
          {receipt.masked_categories && receipt.masked_categories.length > 0 ? (
            <div style={{ display: "flex", gap: "0.4rem", flexWrap: "wrap" }}>
              {receipt.masked_categories.map((cat) => (
                <span className="badge warn" key={cat}>
                  {cat}
                </span>
              ))}
            </div>
          ) : (
            <p>No sensitive categories triggered heuristic masking.</p>
          )}

          {(receipt.sanitized_question || receipt.sanitized_outbound_content) && (
            <>
              <h3>Sanitized Outbound Content</h3>
              <pre>{receipt.sanitized_outbound_content || receipt.sanitized_question}</pre>
            </>
          )}

          {receipt.blocked_operations && receipt.blocked_operations.length > 0 && (
            <>
              <h3>Blocked Operations</h3>
              <ul>
                {receipt.blocked_operations.map((op, i) => (
                  <li key={i}>
                    <b>{op.operation}</b> — <code>{op.reason_code}</code>
                  </li>
                ))}
              </ul>
            </>
          )}

          {receipt.approval_decisions && receipt.approval_decisions.length > 0 && (
            <>
              <h3>Approval Decisions</h3>
              <ul>
                {receipt.approval_decisions.map((a) => (
                  <li key={a.approval_id}>
                    <code>{a.approval_id}</code> · {a.status} ({a.reviewer_role})
                  </li>
                ))}
              </ul>
            </>
          )}

          {receipt.disclaimer && <small>{receipt.disclaimer}</small>}
        </div>
      )}
    </section>
  );
}
