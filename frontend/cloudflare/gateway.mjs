// Cloudflare edge transport only. The Python engine remains the authorization boundary.
const REQUEST_HEADERS = ["accept","authorization","content-type","idempotency-key","range"];
const RESPONSE_HEADERS = ["content-type","content-disposition","content-range","accept-ranges","retry-after","www-authenticate"];
const METHODS = new Set(["GET","HEAD","POST","PUT","PATCH","DELETE"]);
// API responses are never indexable or embeddable, including failure paths.
const API_SECURITY_HEADERS = {
  "X-Content-Type-Options":"nosniff", "X-Frame-Options":"DENY",
  "Referrer-Policy":"no-referrer", "X-Robots-Tag":"noindex, nofollow"
};
function failure(status, detail) {
  return Response.json({detail}, {status, headers:{"Cache-Control":"no-store",...API_SECURITY_HEADERS}});
}
function originFor(env) {
  if (typeof env.MORPHY_ENGINE_ORIGIN !== "string" || !env.MORPHY_ENGINE_ORIGIN) return null;
  try {
    const u = new URL(env.MORPHY_ENGINE_ORIGIN);
    if (u.protocol !== "https:" || u.username || u.password || u.pathname !== "/" || u.search || u.hash || u.port) return null;
    return u.origin;
  } catch { return null; }
}
export async function handle(request, env, transport = fetch) {
  const url = new URL(request.url);
  if (url.pathname !== "/api" && !url.pathname.startsWith("/api/")) return env.ASSETS.fetch(request);
  if (!METHODS.has(request.method)) return failure(405,"Method not allowed.");
  if (/%(?:2f|5c|2e|00)/i.test(url.pathname)) return failure(400,"Invalid API path.");
  const browserOrigin = request.headers.get("Origin");
  if (browserOrigin && browserOrigin !== url.origin) return failure(403,"Cross-origin API requests are not permitted.");
  const origin = originFor(env);
  if (!origin || origin === url.origin) return failure(503,"Engine is not configured for this deployment.");
  const target = new URL(origin);
  target.pathname = url.pathname; target.search = url.search;
  const headers = new Headers();
  for (const name of REQUEST_HEADERS) {
    const value = request.headers.get(name);
    if (value !== null) headers.set(name,value);
  }
  const init = {method:request.method,headers,redirect:"manual",cache:"no-store"};
  if (request.method !== "GET" && request.method !== "HEAD" && request.body !== null) {
    init.body = request.body; init.duplex = "half";
  }
  try {
    const result = await transport(target.toString(),init);
    if (result.status >= 300 && result.status < 400) {
      if (result.body) await result.body.cancel();
      return failure(502,"Engine redirect rejected.");
    }
    const contentType = (result.headers.get("content-type") || "").split(";")[0].trim().toLowerCase();
    const allowedTypes = ["application/json","application/problem+json","text/plain","text/csv","application/octet-stream","application/vnd.apache.parquet"];
    if (result.body && !allowedTypes.includes(contentType)) {
      await result.body.cancel();
      return failure(502,"Unexpected engine response.");
    }
    const out = new Headers({"Cache-Control":"private, no-store",...API_SECURITY_HEADERS});
    for (const name of RESPONSE_HEADERS) {
      const value = result.headers.get(name);
      if (value !== null) out.set(name,value);
    }
    return new Response(request.method === "HEAD" ? null : result.body,{status:result.status,headers:out});
  } catch { return failure(502,"Engine unavailable."); }
}
export default {fetch(request,env){return handle(request,env);}};
