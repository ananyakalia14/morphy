"""Staging BYOK configuration only, with no outgoing inference calls."""
from __future__ import annotations

import os
import re
from uuid import UUID

import asyncpg
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi import APIRouter,Depends,HTTPException,Response
from pydantic import BaseModel,ConfigDict,Field,SecretStr,StrictBool
from typing import Literal

from . import api,job_auth
from .hosted_benchmark_provider import _CF_MODELS,_GROQ_MODELS
from .result_api import HEADERS

router=APIRouter(prefix="/api/v2/ai",tags=["Staging AI provider configuration"],route_class=api.EngineRoute)
KEY_VERSION="workspace-provider-aesgcm-v1"


def enabled():
    if os.getenv("MORPHY_PROVIDER_CONFIG_STAGING")!="1" or os.getenv("VERCEL"):
        raise HTTPException(503,"Workspace AI provider configuration disabled.")


class ProviderSettings(BaseModel):
    model_config=ConfigDict(extra="forbid")
    provider:Literal["groq","cloudflare","openrouter"]
    model:str=Field(min_length=1,max_length=200)
    account_id:str|None=Field(default=None,max_length=32)
    api_key:SecretStr=Field(min_length=1,max_length=4096)
    free_account_confirmed:StrictBool


def validate_settings(body):
    if body.free_account_confirmed is not True:
        raise HTTPException(422,"Free-account confirmation required.")
    valid=(body.provider=="groq" and body.model in _GROQ_MODELS and body.account_id is None or
           body.provider=="cloudflare" and body.model in _CF_MODELS and
           isinstance(body.account_id,str) and re.fullmatch(r"[a-fA-F0-9]{32}",body.account_id) or
           body.provider=="openrouter" and body.account_id is None and
           re.fullmatch(r"[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+:free",body.model))
    key=body.api_key.get_secret_value()
    if not valid or not key or not key.isascii() or any(ord(c)<=32 or ord(c)>126 for c in key):
        raise HTTPException(422,"Invalid or unsupported free-provider configuration.")
    return key


def _aad(org,provider,model,account):
    return job_auth.canonical([KEY_VERSION,str(org),provider,model,account])


def seal_key(master,org,provider,model,account,key):
    nonce=os.urandom(12)
    return nonce+AESGCM(job_auth.key_for(master,b"workspace-provider-secret")).encrypt(
        nonce,key.encode("ascii"),_aad(org,provider,model,account))


def open_key(master,org,provider,model,account,ciphertext,key_version):
    """Future trusted worker use only. Never attach to an HTTP response."""
    if key_version!=KEY_VERSION or not 29<=len(ciphertext)<=4124:
        raise ValueError("Invalid provider secret.")
    try:
        return AESGCM(job_auth.key_for(master,b"workspace-provider-secret")).decrypt(
            ciphertext[:12],ciphertext[12:],_aad(org,provider,model,account)).decode("ascii")
    except (InvalidTag,ValueError,UnicodeError):
        raise ValueError("Invalid provider secret.") from None


async def _admin(conn,org,actor):
    await conn.execute("SELECT set_config('request.jwt.claim.sub',$1,true)",str(actor))
    try:
        await conn.execute("SELECT morphy_private.require_admin($1)",org)
    except asyncpg.InsufficientPrivilegeError:
        raise HTTPException(404,"Workspace unavailable.") from None


def _public(row):
    if not row:
        return {"configured":False,"inference_enabled":False}
    return {"configured":True,"provider":row["provider"],"model":row["model"],
            "revision":row["revision"],"updated_at":row["updated_at"],
            "status":"STORED_UNVERIFIED","inference_enabled":False}


@router.get("/workspaces/{org_id}/provider")
async def get_config(org_id:UUID,response:Response,_=Depends(enabled),actor=Depends(api.identity),config=Depends(api.settings)):
    response.headers.update(HEADERS)
    conn=await api.control(config)
    try:
        async with conn.transaction():
            await _admin(conn,org_id,actor)
            return _public(await conn.fetchrow(
                "SELECT provider,model,revision,updated_at FROM morphy_private.workspace_ai_provider WHERE org_id=$1",org_id))
    finally:
        await conn.close()


@router.put("/workspaces/{org_id}/provider")
async def put_config(org_id:UUID,body:ProviderSettings,response:Response,_=Depends(enabled),actor=Depends(api.identity),config=Depends(api.settings)):
    response.headers.update(HEADERS)
    conn=await api.control(config)
    try:
        async with conn.transaction():
            await _admin(conn,org_id,actor)
            key=validate_settings(body)
            encrypted=seal_key(config.encryption_key,org_id,body.provider,body.model,body.account_id,key)
            row=await conn.fetchrow(
                """INSERT INTO morphy_private.workspace_ai_provider AS p
                   (org_id,provider,model,account_id,encrypted_key,key_version)
                   VALUES($1,$2,$3,$4,$5,$6)
                   ON CONFLICT(org_id) DO UPDATE SET provider=excluded.provider,model=excluded.model,
                   account_id=excluded.account_id,encrypted_key=excluded.encrypted_key,
                   key_version=excluded.key_version,revision=p.revision+1,updated_at=clock_timestamp()
                   RETURNING provider,model,revision,updated_at""",
                org_id,body.provider,body.model,body.account_id,encrypted,KEY_VERSION)
            await conn.execute("SELECT morphy_private.log($1,'ai.provider_configured',$1)",org_id)
            return _public(row)
    finally:
        await conn.close()


@router.delete("/workspaces/{org_id}/provider")
async def delete_config(org_id:UUID,response:Response,_=Depends(enabled),actor=Depends(api.identity),config=Depends(api.settings)):
    response.headers.update(HEADERS)
    conn=await api.control(config)
    try:
        async with conn.transaction():
            await _admin(conn,org_id,actor)
            removed=await conn.fetchval("DELETE FROM morphy_private.workspace_ai_provider WHERE org_id=$1 RETURNING org_id",org_id)
            if removed:
                await conn.execute("SELECT morphy_private.log($1,'ai.provider_removed',$1)",org_id)
            return _public(None)
    finally:
        await conn.close()
