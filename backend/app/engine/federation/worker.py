"""Explicit staging-only federation worker using the existing fenced lifecycle."""
from __future__ import annotations

from types import SimpleNamespace

import asyncpg
from fastapi import HTTPException

from ..jobs.worker import JobWorker,JobRecord,ReauthorizationError
from .attempt import execute_claimed_attempt,verify_fenced_snapshot
from .authorization import FederationAuthorizationDenied,_staging_guard
from .codec import FederationCancelled,FederationError,FederationLimitExceeded,FederationTimeout
from .envelope import JOB_KIND,KEY_VERSION


class FederationJobWorker(JobWorker):
    """No production/daemon registration. Instantiate only for disposable staging."""

    def __init__(self, config, storage, **kwargs):
        _staging_guard()
        super().__init__(config.control_dsn,storage,**kwargs)
        self.config=config

    async def _claim_one(self):
        _staging_guard()
        conn=await self._connector(self.control_dsn)
        try:
            row=await conn.fetchrow("SELECT * FROM morphy_private.claim_federation_job($1)",self.worker_id)
            return JobRecord.from_row(row) if row is not None else None
        finally:
            await self._close_quietly(conn)

    def _supports_typed_job(self, job):
        _staging_guard()
        return job.job_kind==JOB_KIND and job.key_version==KEY_VERSION

    async def _execute_typed_job(self,job,cancel_token):
        try:
            finished=await execute_claimed_attempt(self.config,job.id,job.org_id,self.worker_id,
                                                   job.lease_epoch,cancel=cancel_token)
        except FederationCancelled:
            # Existing worker maps adapter-compatible cancellation code.
            from ..adapters.base import AdapterCancelled
            raise AdapterCancelled("Federation cancelled.") from None
        except (FederationLimitExceeded,FederationTimeout,TimeoutError):
            raise TimeoutError("Federation budget exceeded.") from None
        except HTTPException as exc:
            # A quota denial fails closed without retry storm; service outages retry.
            raise ReauthorizationError("ADAPTER_UNAVAILABLE" if exc.status_code==503 else "POLICY_DENIED") from None
        except (asyncpg.PostgresError,asyncpg.InterfaceError,OSError):
            raise ReauthorizationError("ADAPTER_UNAVAILABLE") from None
        except (FederationAuthorizationDenied,FederationError,ValueError,TypeError):
            raise ReauthorizationError("POLICY_DENIED") from None
        result=finished.result
        return SimpleNamespace(columns=result.columns,column_types=result.column_types,rows=result.rows,
                               row_count=result.row_count,truncated=False,elapsed_ms=result.elapsed_ms),finished.deadline

    async def _verify_typed_publication(self,conn,job):
        try:
            await verify_fenced_snapshot(conn,self.config,job.id,job.org_id,self.worker_id,job.lease_epoch)
        except (asyncpg.PostgresError,asyncpg.InterfaceError,OSError):
            raise ReauthorizationError("ADAPTER_UNAVAILABLE") from None
        except (FederationAuthorizationDenied,ValueError,TypeError,HTTPException):
            raise ReauthorizationError("POLICY_DENIED") from None
