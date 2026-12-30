"""Bounded schema retrieval; all inputs originate from effective permissions."""

import asyncio
from collections import deque
from functools import lru_cache
import hashlib
import json
import logging
import math
import os
import re
import threading

from . import vector_search, reranker

log = logging.getLogger("morphy")
MODEL_ID = "sentence-transformers/all-MiniLM-L6-v2"
TABLE_LIMIT = 12
ANCHOR_LIMIT = 8
CANDIDATE_LIMIT = 32
EMBED_LIMIT = 128
DESCRIPTION_LIMIT = 2000
_encode_lock = threading.Lock()
STOP = {"a", "an", "the", "of", "for", "by", "to", "in", "and", "or", "what",
        "which", "show", "list", "find", "get", "how", "many", "all", "is", "are",
        "id", "total", "number", "count", "sum", "average", "top", "bottom"}
SYNONYMS = {"client": "customer", "cust": "customer", "qty": "quantity",
            "wage": "salary", "pay": "salary", "earning": "salary",
            "revenue": "income", "rev": "income", "expense": "cost"}


def permitted_schema(reflected, policy, edges):
    """Intersect with reflection; never expose policy predicates or denied FK endpoints."""
    tables = {
        t: {c: reflected[t][c] for c in cols if c in reflected[t]}
        for t, cols in policy["table_columns"].items() if t in reflected
    }
    tables = {t: cols for t, cols in tables.items() if cols}
    joins = [
        (a, ac, b, bc) for a, ac, b, bc in edges
        if ac in tables.get(a, {}) and bc in tables.get(b, {})
    ]
    return tables, joins


def tokens(value):
    value = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", value)
    result = set()
    for word in re.findall(r"[^\W_]+", value.lower()):
        if word.endswith("ies") and len(word) > 4:
            word = word[:-3] + "y"
        elif word.endswith("s") and not word.endswith(("ss", "us", "is")) and len(word) > 3:
            word = word[:-1]
        if word not in STOP:
            result.add(SYNONYMS.get(word, word))
    return result


def explicit_tables(question, tables):
    """Match complete table-name phrases, not arbitrary token overlap."""
    def words(value):
        value = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", value)
        return re.findall(r"[^\W_]+", value.lower())

    query = words(question)
    matches = []
    for table in tables:
        name = words(table)
        if not name or not tokens(table):
            continue
        # Reuse lexical singularization, but preserve token positions and stopwords.
        normalized = [tokens(word) or {word} for word in name]
        if any(all((tokens(word) or {word}) == expected
                   for word, expected in zip(query[i:i + len(name)], normalized))
               for i in range(len(query) - len(name) + 1)):
            matches.append(table)
    scores = lexical_scores(question, tables)
    return sorted(matches, key=lambda t: (-len(words(t)), -scores[t], t))


def lexical_scores(question, tables):
    query = tokens(question)
    return {
        t: 4 * len(query & tokens(t)) + len(query & tokens(" ".join(cols)))
        for t, cols in tables.items()
    }


def rank_candidates(question, tables, semantic=()):
    scores = lexical_scores(question, tables)
    lexical = sorted((t for t in tables if scores[t]), key=lambda t: (-scores[t], t))
    semantic = list(dict.fromkeys(t for t in semantic if t in tables))[:vector_search.ANCHOR_LIMIT]
    # Reciprocal rank fusion: both channels contribute, lexical gets slight priority.
    fusion = {}
    for ranking, weight in ((lexical[:CANDIDATE_LIMIT], 1.25), (semantic, 1.0)):
        for rank, table in enumerate(ranking, 1):
            fusion[table] = fusion.get(table, 0) + weight / (10 + rank)
    return sorted(fusion, key=lambda t: (-fusion[t], t))[:CANDIDATE_LIMIT]


def select_context(question, tables, edges, semantic=(), *, ranked=None):
    if len(tables) <= TABLE_LIMIT:
        return {t: tables[t] for t in sorted(tables)}
    candidates = rank_candidates(question, tables, semantic)
    # Accept only an exact permutation of first-stage permitted candidates.
    if ranked is not None and len(ranked) == len(candidates) and set(ranked) == set(candidates):
        candidates = ranked
    # Exact permitted table references survive model reordering and candidate truncation.
    # Semantic-only candidates still help ambiguous queries; with explicit references,
    # bound their noise without dropping lexically supported implicit joins.
    explicit = explicit_tables(question, tables)
    scores = lexical_scores(question, tables)
    ordered = list(dict.fromkeys(explicit + list(candidates)))
    anchors = []
    semantic_only = 0
    for table in ordered:
        if explicit and not scores[table]:
            if semantic_only >= 2:
                continue
            semantic_only += 1
        anchors.append(table)
        if len(anchors) >= ANCHOR_LIMIT:
            break
    if not anchors:
        return {}  # Large ambiguous schemas must not become unbounded prompts.
    graph = {t: set() for t in tables}
    for a, ac, b, bc in edges:
        if ac in tables.get(a, {}) and bc in tables.get(b, {}):
            graph[a].add(b)
            graph[b].add(a)
    selected = set(anchors)
    connected = {anchors[0]}
    for anchor in anchors[1:]:
        # Only add a complete permitted shortest path within the remaining budget.
        queue = deque([(anchor, [anchor])])
        seen = {anchor}
        while queue:
            node, path = queue.popleft()
            if node in connected:
                if len(selected.union(path)) <= TABLE_LIMIT:
                    selected.update(path)
                    connected.update(path)
                break
            if len(path) >= TABLE_LIMIT:
                continue
            for neighbor in sorted(graph[node] - seen):
                seen.add(neighbor)
                queue.append((neighbor, path + [neighbor]))
    return {t: tables[t] for t in sorted(selected)}


def policy_scope(org_id, database_id, tables, edges, policy):
    if org_id is None or database_id is None:
        return None
    payload = [str(org_id), str(database_id), tables, sorted(edges), policy]
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def model_revision():
    # Only a verified immutable commit is accepted for persisted vectors.
    revision = os.getenv("MORPHY_EMBEDDING_REVISION", "").lower()
    return revision if re.fullmatch(r"[0-9a-f]{40}", revision) else None


@lru_cache(maxsize=2)
def local_encoder(revision=None):
    try:
        from sentence_transformers import SentenceTransformer
        return SentenceTransformer(
            MODEL_ID, revision=revision, device="cpu",
            local_files_only=True, trust_remote_code=False,
        )
    except (ImportError, OSError, RuntimeError, ValueError) as error:
        log.info("Offline vector retrieval unavailable: %s", type(error).__name__)
        return None


@lru_cache(maxsize=16)
def schema_vectors(scope, revision, descriptions):
    # Cache only a permission-scoped, immutable model/revision pair.
    return local_encoder(revision).encode(
        list(descriptions), normalize_embeddings=True, show_progress_bar=False
    )


def describe(name, columns):
    return (name + ": " + ", ".join(f"{c} {columns[c]}" for c in sorted(columns))).replace("_", " ")[:DESCRIPTION_LIMIT]


def encode_context(question, tables, scope=None, revision=None):
    if len(tables) <= TABLE_LIMIT or os.getenv("MORPHY_EMBEDDINGS", "auto") == "off":
        return None
    if len(tables) > EMBED_LIMIT:
        # Bound model work. Lexical retrieval still ranks the whole allowed schema.
        scores = lexical_scores(question, tables)
        names = sorted(sorted(tables, key=lambda t: (-scores[t], t))[:EMBED_LIMIT])
    else:
        names = sorted(tables)
    encoder = local_encoder(revision)
    if encoder is None:
        return None
    descriptions = tuple(describe(name, tables[name]) for name in names)
    vectors = (schema_vectors(scope, revision, descriptions) if scope and revision
               else encoder.encode(list(descriptions), normalize_embeddings=True, show_progress_bar=False))
    vector = encoder.encode(question[:4000], normalize_embeddings=True, show_progress_bar=False)
    # Check shape and finiteness before ranking or storage.
    if len(vectors) != len(names) or len(vector) != vector_search.DIMENSIONS:
        return None
    if not all(math.isfinite(float(x)) for x in vector):
        return None
    if any(len(row) != vector_search.DIMENSIONS or
           not all(math.isfinite(float(x)) for x in row) for row in vectors):
        return None
    return names, vectors, vector


def bounded_encode(question, tables, scope, revision):
    if not _encode_lock.acquire(blocking=False):
        return None
    try:
        return encode_context(question, tables, scope, revision)
    finally:
        _encode_lock.release()


async def semantic_anchors(question, tables, *, database_id=None, scope=None):
    revision = model_revision()
    try:
        # Keep blocking CPU inference off the event loop. Model work is bounded per
        # call; a timeout abandons the result, not the underlying native thread.
        async with asyncio.timeout(5):
            context = await asyncio.to_thread(bounded_encode, question, tables, scope, revision)
        if context is None:
            return []
        names, embeddings, vector = context
        subset = {name: tables[name] for name in names}
        if database_id is not None and scope and revision:
            anchors = await vector_search.search(database_id, subset, embeddings, vector,
                                                 scope=scope, revision=revision)
            if anchors is not None:
                return list(dict.fromkeys(t for t in anchors if t in subset))[:vector_search.ANCHOR_LIMIT]
        scores = embeddings @ vector
        ranked = sorted(range(len(names)), key=lambda i: (-float(scores[i]), names[i]))
        return [names[i] for i in ranked[:vector_search.ANCHOR_LIMIT]
                if math.isfinite(float(scores[i])) and scores[i] >= vector_search.MIN_SIMILARITY]
    except (TimeoutError, ImportError, OSError, RuntimeError, ValueError, TypeError, AttributeError, IndexError) as error:
        log.info("Schema embeddings fell back to lexical: %s", type(error).__name__)
        return []


async def retrieve_context(question, reflected, policy, edges, *, database_id=None, org_id=None):
    tables, joins = permitted_schema(reflected, policy, edges)
    scope = policy_scope(org_id, database_id, tables, joins, policy)
    semantic = await semantic_anchors(question, tables, database_id=database_id, scope=scope)
    ranked = None
    if len(tables) > TABLE_LIMIT and reranker.active_revision() is not None:
        candidates = rank_candidates(question, tables, semantic)
        descriptions = {t: describe(t, tables[t]) for t in candidates}
        ranked = await reranker.rerank(question, candidates, descriptions)
    context = select_context(question, tables, joins, semantic, ranked=ranked)
    return context, [e for e in joins if e[0] in context and e[2] in context]
