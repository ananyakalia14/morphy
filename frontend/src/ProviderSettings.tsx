import { useCallback, useEffect, useState } from "react";
import { engine } from "./LiveEngine";

type HostedProvider = "groq" | "cloudflare" | "openrouter" | "gemini" | "nvidia";

type ProviderResponse = {
  configured: boolean;
  provider?: HostedProvider;
  model?: string;
  revision?: number;
  updated_at?: string;
  status?: string;
  inference_enabled: boolean;
};

type EvaluationRow = {
  id?: string;
  provider?: string;
  model?: string;
  status?: string;
  created_at?: string;
};

const PROVIDER_MODELS: Record<HostedProvider, string[]> = {
  groq: ["openai/gpt-oss-20b", "openai/gpt-oss-120b", "qwen/qwen3.6-27b"],
  cloudflare: ["@cf/google/gemma-4-26b-a4b-it", "@cf/zai-org/glm-4.7-flash"],
  openrouter: ["openrouter/auto"],
  gemini: ["gemini-2.5-flash-lite"],
  nvidia: ["nvidia/nemotron-3.5-lightning-30b-a3b"],
};

export function ProviderSettings({ org }: { org: string }) {
  const [loading, setLoading] = useState(true);
  const [disabled, setDisabled] = useState(false);
  const [config, setConfig] = useState<ProviderResponse | null>(null);
  const [evals, setEvals] = useState<EvaluationRow[]>([]);
  const [provider, setProvider] = useState<HostedProvider>("groq");
  const [model, setModel] = useState(PROVIDER_MODELS.groq[0]!);
  const [accountId, setAccountId] = useState("");
  const [apiKey, setApiKey] = useState("");
  const [freeConfirmed, setFreeConfirmed] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  const load = useCallback(async () => {
    setLoading(true);
    setError("");
    setDisabled(false);
    try {
      const res = await engine<ProviderResponse>(
        "",
        "",
        undefined,
        "GET",
        `/v2/ai/workspaces/${org}/provider`,
      );
      setConfig(res);
      if (res.provider) {
        setProvider(res.provider);
        setModel(res.model || PROVIDER_MODELS[res.provider][0]!);
      }
      try {
        const ev = await engine<{ evaluations?: EvaluationRow[] }>(
          "",
          "",
          undefined,
          "GET",
          `/v2/ai/workspaces/${org}/provider/evaluations`,
        );
        setEvals(ev.evaluations ?? []);
      } catch {
        setEvals([]);
      }
    } catch (e) {
      const msg = e instanceof Error ? e.message : String(e);
      if (msg.includes("unavailable") || msg.includes("disabled") || msg.includes("503")) {
        setDisabled(true);
      } else {
        setError(msg);
      }
    } finally {
      setLoading(false);
    }
  }, [org]);

  useEffect(() => {
    void load();
  }, [load]);

  function onProviderChange(next: HostedProvider) {
    setProvider(next);
    setModel(PROVIDER_MODELS[next][0]!);
    if (next !== "cloudflare") setAccountId("");
  }

  async function save(e: React.FormEvent) {
    e.preventDefault();
    setError("");
    setNotice("");
    if (!freeConfirmed) {
      setError("Explicit free-account confirmation is required before storing a key.");
      return;
    }
    setBusy(true);
    try {
      const payload: Record<string, unknown> = {
        provider,
        model,
        api_key: apiKey,
        free_account_confirmed: true,
      };
      if (provider === "cloudflare" && accountId.trim()) {
        payload.account_id = accountId.trim();
      }
      const res = await engine<ProviderResponse>(
        "",
        "",
        payload,
        "PUT",
        `/v2/ai/workspaces/${org}/provider`,
      );
      setApiKey("");
      setConfig(res);
      setNotice("Encrypted provider configuration stored. Live customer-data inference remains disabled until approved.");
    } catch (err) {
      setApiKey("");
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  }

  async function probe() {
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const res = await engine<{ status?: string }>(
        "",
        "",
        {},
        "POST",
        `/v2/ai/workspaces/${org}/provider/probe`,
      );
      setNotice(`Synthetic probe completed: ${res.status || "ok"}.`);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  }

  async function remove() {
    if (!confirm("Remove stored AI provider key for this workspace?")) return;
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const res = await engine<ProviderResponse>(
        "",
        "",
        undefined,
        "DELETE",
        `/v2/ai/workspaces/${org}/provider`,
      );
      setConfig(res);
      setNotice("Stored provider configuration removed.");
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <section className="panel" aria-label="AI provider configuration">
      <h2>AI Provider &amp; BYOK Settings</h2>
      <p>
        Configure an explicit hosted free-tier provider for synthetic evaluation. No automatic
        cross-provider fallback or paid inference is allowed. Local Ollama remains available for
        private development.
      </p>

      {loading ? (
        <p role="status">Loading provider configuration…</p>
      ) : disabled ? (
        <div className="compiled" role="status">
          <span className="badge warn">Feature disabled</span>
          <p>
            Workspace BYOK provider configuration is currently disabled on this engine
            (<code>MORPHY_PROVIDER_CONFIG_STAGING=0</code>). Keys are never sent to browser storage.
          </p>
        </div>
      ) : (
        <>
          {config?.configured ? (
            <div className="compiled">
              <span className="badge">Configured · {config.status || "STORED_UNVERIFIED"}</span>
              <p>
                Provider: <b>{config.provider}</b> · Model: <code>{config.model}</code> · Rev{" "}
                {config.revision ?? 1}
              </p>
              <small>
                Live workspace inference enabled: <b>{String(config.inference_enabled)}</b>
              </small>
            </div>
          ) : (
            <p role="status">No external BYOK provider configured for this workspace yet.</p>
          )}

          <form onSubmit={(e) => void save(e)}>
            <label>
              Provider
              <select
                value={provider}
                onChange={(e) => onProviderChange(e.target.value as HostedProvider)}
                disabled={busy}
              >
                <option value="groq">Groq (free tier confirmed required)</option>
                <option value="cloudflare">Cloudflare Workers AI (free tier confirmed required)</option>
                <option value="openrouter">OpenRouter (free tier confirmed required)</option>
                <option value="gemini">Google Gemini (free tier confirmed required)</option>
                <option value="nvidia">NVIDIA (free tier confirmed required)</option>
              </select>
            </label>

            <label>
              Model
              <input
                list="morphy-provider-models"
                required
                maxLength={200}
                value={model}
                onChange={(e) => setModel(e.target.value)}
                disabled={busy}
              />
              <datalist id="morphy-provider-models">
                {PROVIDER_MODELS[provider].map((m) => (
                  <option key={m} value={m} />
                ))}
              </datalist>
            </label>

            {provider === "cloudflare" && (
              <label>
                Cloudflare Account ID
                <input
                  required
                  maxLength={32}
                  autoComplete="off"
                  value={accountId}
                  onChange={(e) => setAccountId(e.target.value)}
                  placeholder="Explicit account ID (required for Cloudflare)"
                  disabled={busy}
                />
              </label>
            )}

            <label>
              API key (sent once, encrypted server-side)
              <input
                type="password"
                required
                autoComplete="off"
                value={apiKey}
                onChange={(e) => setApiKey(e.target.value)}
                placeholder="Never stored in browser memory or logs"
                disabled={busy}
              />
            </label>

            <label>
              <input
                type="checkbox"
                checked={freeConfirmed}
                onChange={(e) => setFreeConfirmed(e.target.checked)}
                disabled={busy}
              />{" "}
              I confirm this key belongs to an authorized free-tier account (no paid inference).
            </label>

            <div className="wizard-actions">
              <button className="primary" type="submit" disabled={busy || !apiKey || !freeConfirmed}>
                {busy ? "Saving…" : "Save encrypted configuration"}
              </button>
              {config?.configured && (
                <>
                  <button type="button" disabled={busy} onClick={() => void probe()}>
                    Run synthetic probe
                  </button>
                  <button type="button" disabled={busy} onClick={() => void remove()}>
                    Remove key
                  </button>
                </>
              )}
            </div>
          </form>

          {error && (
            <div role="alert" className="query-error">
              <p>{error}</p>
            </div>
          )}
          {notice && <p role="status">{notice}</p>}

          {evals.length > 0 && (
            <div className="compiled">
              <h3>Recent synthetic evaluations</h3>
              <ul>
                {evals.map((ev, idx) => (
                  <li key={ev.id || idx}>
                    <b>{ev.provider}</b> / <code>{ev.model}</code> · {ev.status || "recorded"}
                  </li>
                ))}
              </ul>
            </div>
          )}
        </>
      )}
    </section>
  );
}
