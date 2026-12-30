"""Optional, local-only cross-encoder for already-permitted schema candidates."""

import asyncio
from functools import lru_cache
import logging
import math
import os
import re
import threading

MODEL_ID = "cross-encoder/ms-marco-MiniLM-L6-v2"
CANDIDATE_LIMIT = 32
QUESTION_LIMIT = 1000
DESCRIPTION_LIMIT = 1000
TOKEN_LIMIT = 256
WAIT_SECONDS = 5
_lock = threading.Lock()
log = logging.getLogger("morphy")


def active_revision():
    if os.getenv("MORPHY_RERANKER_ENABLED") != "1":
        return None
    revision = os.getenv("MORPHY_RERANKER_REVISION", "").lower()
    return revision if re.fullmatch(r"[0-9a-f]{40}", revision) else None


@lru_cache(maxsize=2)
def local_reranker(revision):
    from sentence_transformers import CrossEncoder
    return CrossEncoder(
        MODEL_ID, revision=revision, device="cpu", local_files_only=True,
        trust_remote_code=False, max_length=TOKEN_LIMIT,
    )


def score_candidates(question, descriptions, revision):
    # A timed-out native inference may still finish; do not start another
    # concurrent model call while it holds the lock.
    if not _lock.acquire(blocking=False):
        return None
    try:
        model = local_reranker(revision)
        pairs = [(question[:QUESTION_LIMIT], text[:DESCRIPTION_LIMIT]) for text in descriptions]
        scores = model.predict(pairs, batch_size=8, show_progress_bar=False)
        values = [float(value) for value in scores]
        if len(values) != len(pairs) or not all(math.isfinite(v) for v in values):
            return None
        return values
    finally:
        _lock.release()


async def rerank(question, candidates, descriptions):
    """Returns a permutation of the given candidates, or None for fallback.

    Callers must supply only descriptions from the effective permitted schema.
    No scoring cache or remote service is used. Raw logits are not probabilities.
    """
    revision = active_revision()
    if revision is None or len(candidates) < 2:
        return None
    names = list(dict.fromkeys(candidates))[:CANDIDATE_LIMIT]
    if len(names) < 2 or any(name not in descriptions for name in names):
        return None
    try:
        async with asyncio.timeout(WAIT_SECONDS):
            values = await asyncio.to_thread(
                score_candidates, question, [descriptions[n] for n in names], revision
            )
        if values is None:
            return None
        # Stable ties preserve the first-stage candidate order.
        return [names[i] for i in sorted(range(len(names)), key=lambda i: (-values[i], i))]
    except (TimeoutError, ImportError, OSError, RuntimeError, ValueError, TypeError, AttributeError, IndexError) as error:
        log.info("Schema reranker fell back to retrieval: %s", type(error).__name__)
        return None
