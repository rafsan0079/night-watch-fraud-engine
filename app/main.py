"""Night Watch HTTP service: GET /health and POST /decide."""
from __future__ import annotations

import json
import logging
import os

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .compiler import Compiler
from .session import Session
from .validation import (Invalid, validate_accounts, validate_envelope,
                         validate_type_fields)

logging.basicConfig(level=os.environ.get("NW_LOG", "INFO"),
                    format="%(asctime)s %(levelname)s %(name)s %(message)s")

app = FastAPI(title="Night Watch")
compiler = Compiler()
if not (os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN")):
    logging.getLogger("nightwatch").warning(
        "No Anthropic credentials: only cached rule texts will compile; "
        "other rulesets fall back to their default decision.")
sessions: dict[str, Session] = {}


@app.get("/health")
async def health():
    return {"status": "ok"}


def _err(status: int, code: str):
    return JSONResponse({"error": code}, status_code=status)


@app.post("/decide")
async def decide(request: Request):
    raw = await request.body()
    try:
        ev = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return _err(400, "MALFORMED_JSON")
    try:
        validate_envelope(ev)
        sess = sessions.get(ev["session_id"])
        if ev["type"] == "SESSION_START":
            validate_type_fields(ev)
            if sess is None:
                sessions[ev["session_id"]] = Session(ev, compiler)
                return JSONResponse(sessions[ev["session_id"]].results[ev["seq"]][1])
        elif sess is None:
            raise Invalid(400, "UNKNOWN_SESSION")
        else:
            validate_type_fields(ev)
            validate_accounts(ev, sess.accounts)
        status, body = await sess.submit(ev)
        return JSONResponse(body, status_code=status)
    except Invalid as e:
        return _err(e.status, e.code)
