import { useState } from "react";
import { engine } from "./LiveEngine";
import type { Source } from "./client";

type JobStatus = {
  id: string;
  state: string;
  cancel_requested?: boolean;
  attempt?: number;
  max_attempts?: number;
  error_code?: string | null;
};

type PrepResponse = {
  approval_id?: string;
  status?: string;
  plan_hash?: string;
};

export function GovernancePanel({ org, sources, admin }: { org: string; sources: Source[]; admin: boolean }) {
  const [jobId, setJobId] = useState("");
  const [job, setJob] = useState<JobStatus | null>(null);
  const [exportFmt, setExportFmt] = useState<"csv" | "parquet">("csv");
  const [approvalId, setApprovalId] = useState("");
  const [leftId, setLeftId] = useState(sources[0]?.id || "");
  const [rightId, setRightId] = useState(sources[1]?.id || "");
  const [leftTable, setLeftTable] = useState("");
  const [rightTable, setRightTable] = useState("");
  const [joinKey, setJoinKey] = useState("id");
  const [prepResult, setPrepResult] = useState<PrepResponse | null>(null);
  const [reviewInfo, setReviewInfo] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  async function lookupJob(e: React.FormEvent) {
    e.preventDefault();
    setBusy(true);
    setError("");
    setNotice("");
    setJob(null);
    try {
      const res = await engine<JobStatus>("", "", undefined, "GET", `/v2/jobs/${jobId.trim()}?org_id=${org}`);
      setJob(res);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  }

  async function cancelJob() {
    if (!job) return;
    setBusy(true);
    setError("");
    try {
      const res = await engine<JobStatus>("", "", {}, "POST", `/v2/jobs/${job.id}/cancel?org_id=${org}`);
      setJob(res);
      setNotice("Cancellation requested.");
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  }

  async function requestExport() {
    if (!job) return;
    setBusy(true);
    setError("");
    try {
      const res = await engine<{ id: string; format: string }>(
        "",
        "",
        { org_id: org, job_id: job.id, format: exportFmt },
        "POST",
        "/v2/exports",
      );
      setNotice(`Export prepared (${res.format}): ${res.id}`);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  }

  async function checkReview() {
    if (!jobId.trim()) return;
    setBusy(true);
    setError("");
    setReviewInfo("");
    try {
      const res = await engine<{ status?: string; revision?: number }>(
        "",
        "",
        undefined,
        "GET",
        `/v2/jobs/${jobId.trim()}/release-review?org_id=${org}`,
      );
      setReviewInfo(`Review status: ${res.status || "none"} (rev ${res.revision ?? 0}).`);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  }

  async function revokeReview() {
    if (!jobId.trim() || !confirm("Revoke active release review proposal?")) return;
    setBusy(true);
    setError("");
    try {
      await engine("", "", {}, "POST", `/v2/jobs/${jobId.trim()}/release-review/revoke?org_id=${org}`);
      setReviewInfo("Release review revoked.");
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  }

  async function prepareFederation(e: React.FormEvent) {
    e.preventDefault();
    setBusy(true);
    setError("");
    setNotice("");
    setPrepResult(null);
    try {
      const plan = {
        version: 1,
        left: { database_id: leftId, table: leftTable.trim() },
        right: { database_id: rightId, table: rightTable.trim() },
        join: { left_column: joinKey.trim(), right_column: joinKey.trim(), key_type: "integer" },
        outputs: [
          { side: "left", column: joinKey.trim(), alias: "left_key" },
          { side: "right", column: joinKey.trim(), alias: "right_key" },
        ],
        limits: {
          input_rows_per_source: 500,
          input_bytes_total: 262144,
          output_rows: 500,
          output_bytes: 262144,
          timeout_seconds: 15,
        },
      };
      const res = await engine<PrepResponse>("", "", { org_id: org, plan }, "POST", "/v2/federation/preparations");
      setPrepResult(res);
      if (res.approval_id) setApprovalId(res.approval_id);
      setNotice("Federation plan prepared. Explicit human approval is required before submission.");
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  }

  async function approveFederation() {
    if (!approvalId.trim()) return;
    if (!confirm("Approve this exact sealed federation plan for staging execution?")) return;
    setBusy(true);
    setError("");
    try {
      const res = await engine<PrepResponse>(
        "",
        "",
        { org_id: org, confirm: true },
        "POST",
        `/v2/federation/preparations/${approvalId.trim()}/approve`,
      );
      setPrepResult(res);
      setNotice("Human approval recorded. Plan may now be submitted.");
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="columns">
      <section className="panel" aria-label="Async jobs and human approvals">
        <h2>Async Jobs &amp; Human Approvals</h2>
        <p>
          Check durable job status, cancel running work, prepare exports, and inspect or revoke
          privacy release review proposals. Sensitive releases always require authorized human
          decisions.
        </p>

        <form onSubmit={(e) => void lookupJob(e)}>
          <label>
            Job ID (UUID)
            <input
              required
              value={jobId}
              onChange={(e) => setJobId(e.target.value)}
              placeholder="00000000-0000-4000-8000-000000000000"
              disabled={busy}
            />
          </label>
          <div className="wizard-actions">
            <button className="primary" type="submit" disabled={busy || !jobId.trim()}>
              Check job status
            </button>
            {admin && (
              <>
                <button type="button" disabled={busy || !jobId.trim()} onClick={() => void checkReview()}>
                  Inspect review
                </button>
                <button type="button" disabled={busy || !jobId.trim()} onClick={() => void revokeReview()}>
                  Revoke review
                </button>
              </>
            )}
          </div>
        </form>

        {job && (
          <div className="compiled">
            <span className="badge">{job.state}</span>
            <p>
              Job <code>{job.id}</code> · Attempt {job.attempt ?? 1}/{job.max_attempts ?? 1}
              {job.cancel_requested ? " · Cancel requested" : ""}
              {job.error_code ? ` · Error: ${job.error_code}` : ""}
            </p>
            <div className="wizard-actions">
              <button type="button" disabled={busy} onClick={() => void cancelJob()}>
                Cancel job
              </button>
              <select
                aria-label="Export format"
                value={exportFmt}
                onChange={(e) => setExportFmt(e.target.value as "csv" | "parquet")}
                disabled={busy}
              >
                <option value="csv">CSV</option>
                <option value="parquet">Parquet</option>
              </select>
              <button type="button" disabled={busy || job.state !== "SUCCEEDED"} onClick={() => void requestExport()}>
                Create export
              </button>
            </div>
          </div>
        )}

        {reviewInfo && <p role="status">{reviewInfo}</p>}
      </section>

      <section className="panel" aria-label="Federation planner">
        <h2>Federation Planner (Staging)</h2>
        <p>
          Verified staging bridge: <b>PostgreSQL + SQLite</b> (<code>MORPHY_FEDERATION_STAGING=1</code>
          ). Other connector pairs remain fail-closed until end-to-end verified.
        </p>

        {sources.length < 2 ? (
          <p role="status">Register at least two authorized sources (e.g., PostgreSQL and SQLite) to prepare a federation plan.</p>
        ) : (
          <form onSubmit={(e) => void prepareFederation(e)}>
            <label>
              Left source
              <select value={leftId} onChange={(e) => setLeftId(e.target.value)} disabled={busy}>
                {sources.map((s) => (
                  <option key={s.id} value={s.id}>
                    {s.name} ({s.dialect})
                  </option>
                ))}
              </select>
            </label>
            <label>
              Left table
              <input required value={leftTable} onChange={(e) => setLeftTable(e.target.value)} placeholder="orders" disabled={busy} />
            </label>
            <label>
              Right source
              <select value={rightId} onChange={(e) => setRightId(e.target.value)} disabled={busy}>
                {sources.map((s) => (
                  <option key={s.id} value={s.id}>
                    {s.name} ({s.dialect})
                  </option>
                ))}
              </select>
            </label>
            <label>
              Right table
              <input required value={rightTable} onChange={(e) => setRightTable(e.target.value)} placeholder="customers" disabled={busy} />
            </label>
            <label>
              Shared join key (integer)
              <input required value={joinKey} onChange={(e) => setJoinKey(e.target.value)} placeholder="customer_id" disabled={busy} />
            </label>
            <div className="wizard-actions">
              <button className="primary" type="submit" disabled={busy || !leftTable.trim() || !rightTable.trim()}>
                Prepare sealed plan
              </button>
              {approvalId && (
                <button type="button" disabled={busy} onClick={() => void approveFederation()}>
                  Approve plan (human decision)
                </button>
              )}
            </div>
          </form>
        )}

        {prepResult && (
          <div className="compiled">
            <span className="badge">{prepResult.status || "prepared"}</span>
            {prepResult.approval_id && (
              <p>
                Approval ID: <code>{prepResult.approval_id}</code>
              </p>
            )}
          </div>
        )}
      </section>

      {error && (
        <div role="alert" className="query-error" style={{ gridColumn: "1 / -1" }}>
          <p>{error}</p>
        </div>
      )}
      {notice && (
        <p role="status" style={{ gridColumn: "1 / -1" }}>
          {notice}
        </p>
      )}
    </div>
  );
}
