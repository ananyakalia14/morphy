"""Public, synthetic-only Render demo surface.

This is a separate ASGI app, not the private control-plane app. It registers
only the existing in-memory sample operations, with no live data connectors,
MCP, jobs, provider inference or credentials. Never host private data here.
"""
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from . import main as sample

app = FastAPI(title="MORPHY synthetic preview", version=sample.app.version,
              docs_url=None, redoc_url=None, openapi_url=None)

@app.middleware("http")
async def privacy_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Robots-Tag"] = "noindex, nofollow"
    return response

@app.exception_handler(RequestValidationError)
async def redact_validation(request: Request, error: RequestValidationError):
    # Do not echo submitted SQL or arbitrary request content on malformed input.
    return JSONResponse(status_code=422, content={"detail": "Invalid sample request."})

@app.get("/api/health")
@app.get("/api/health/live")
def preview_health():
    return {"status": "ready", "service": "synthetic-preview",
            "version": app.version, "live_engine": False, "hosted_inference": False}

@app.get("/api/sample/schema")
def preview_schema():
    result = sample.schema()
    # Explicitly override regardless of inference environment variables.
    return {**result, "freeform_available": False}

app.add_api_route("/api/sample/generate", sample.generate, methods=["POST"])
app.add_api_route("/api/sample/query", sample.query, methods=["POST"])
