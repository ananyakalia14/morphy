# P5-03 — MongoDB read-only compiler contract (v1)

Owner: ChatGPT/Codex (contract); Antigravity (compiler, isolated driver and tests).
Base: PR #35, engine/adapter-protocol. Status: approved implementation direction for a local synthetic fixture, NOT production enablement or a completed security review. No Atlas credentials required. Keep the registry marked unavailable until separate typed API/worker integration passes review.

## Security boundary and scope

The existing CompiledPlan and DatabaseAdapter are SQL-oriented. Do not serialize arbitrary MQL as SQL or invent SQL-to-MQL translation. Introduce a distinct internal MongoReadPlan and MongoReadAdapter protocol. Neither public clients nor the model provide a pipeline, policy, physical credential, MongoDB command, or compiled plan. Invariant: every result derives only from the authorized source/collection, permitted scalar fields and mandatory row rules, with bounded read-only execution.

Trusted compiler inputs: actor's current server-resolved effective permission (QUERY_ONLY or SCHEMA_EDIT), table_columns mapped to physical collections and fields, row_rules using the existing table/column/op/value shape, administrator-declared schema snapshot and immutable digest, authenticated source lease. VIEW_ONLY cannot submit free-form requests. Reject missing/invalid policy, unknown collection or fields, schema drift, stale bindings and unsupported operations. Empty rules are valid only where the effective policy explicitly grants unrestricted rows. Never infer security rules from a model or data sampling.

Schema metadata: exact server-controlled database/collection type/top-level field name/BSON type. Reflect collection metadata only for privileged setup; do not scan raw sample documents for ordinary users, embeddings, prompts, logs, or schema responses. Intersect visible schema with effective permissions. Only ordinary physical collections in v1; no views, system collections, time-series or cross-database sources. Use strict ASCII names matching ^[A-Za-z_][A-Za-z0-9_]{0,63}$ plus exact snapshot membership; no dot, dollar prefix, NUL or dynamic paths. Default _id hidden; explicit allowed scalar _id permitted only by policy. No wildcard, objects, arrays, nested documents or dotted paths.

v1 scalar BSON types: string, bool, int, long. Strict bounded UTF-8 strings, booleans and integers within declared ranges; no coercion, floats, null, missing, extended JSON, arrays, object literals, regex, dates, binary or scripts. Use simple binary collation. A snapshot is not a runtime type guarantee: exclude missing/wrong-type/array/object documents with aggregation-expression $type guards for policy fields AND every requested, filtered, sorted or grouped field BEFORE projection or aggregation. A hidden policy-only column never becomes an output or user operand.

## Typed request grammar

A strict decoder rejects duplicate JSON keys, unknown fields, excessive depth, non-scalar literals and payloads above 8 KiB. Validate collection and every reference against the visible authorized snapshot. Up to 20 unique fields, 12 AND-only filters, 3 ordered sort keys, integer limit 1–1000. No arbitrary aliases.

Example:
    {"collection":"orders","operation":"list","fields":["order_id","amount"],
     "filters":[{"field":"amount","op":"gte","value":25}],
     "sort":[{"field":"amount","direction":"desc"}],"limit":100}

Operations:
- list: nonempty fields; optional authorized filters and sort. Final projection exactly requested fields. Sort-only fields must still be permitted. Do not promise stable ordering without a deterministic key.
- count: no selected fields/group/sort; count after policy and user filters; zero matching rows produces fixed count=0.
- group_count: one permitted scalar group field; fixed group/count output, optional sort by those fixed outputs; bounded limit. No arbitrary expressions or aggregators.
- User operators: eq/ne for allowed scalar types; gt/gte/lt/lte only declared int/long. AND only; no regex, in, arbitrary boolean expressions, nested operands, or $ operators in user input. SUM/AVG, dates, joins, nested types and federation deferred.

Mandatory row rules: only existing eq semantics. Validate rule structure strictly, AND all selected-collection rules; reject unresolved field, value/type mismatch, malformed or unsupported rule rather than dropping it. Trusted policy-only fields may be used in compiler-generated equality predicates but never exposed. Use strict binary case-sensitive string comparison.

## Deterministic pipeline grammar

Build only from fixed stage and expression templates; no raw maps copied from a request:
1. First $match with compiler-owned $expr/$and. Mandatory typed row rules, then user filters, plus type guards for all visible fields being consumed. Aggregation $type returns array or missing for those values; unlike query-selector type matching it does not match array elements. Wrap every user/policy constant in $literal to prevent dollar-prefixed strings from being interpreted as a field path.
2. Positive $project to only needed visible scalar fields, _id:0 unless authorized and needed. Hidden policy fields never pass this boundary. Count with no visible projected fields uses a fixed safe constant projection (not a negative-only map).
3. list: optional fixed $sort, bounded $limit, final exact output projection including removal of sort-only fields.
4. count: fixed $count:"count"; no rows normalized to count=0.
5. group_count: fixed $group with _id referencing one validated group field and count accumulator $sum:1; optional fixed sort, bounded limit, final projection of group/count only, _id removed.

Illustrative server-created expression:
    {"$and":[
      {"$eq":[{"$type":"$tenant_id"},{"$literal":"string"}]},
      {"$eq":["$tenant_id",{"$literal":"tenant-a"}]},
      {"$eq":[{"$type":"$amount"},{"$literal":"int"}]},
      {"$gte":["$amount",{"$literal":25}]}
    ]}

Deny all other stages/operators at any depth, including $where, $function, $accumulator, $out, $merge, $lookup, $graphLookup, $unionWith, $facet, $search, $vectorSearch, $documents, $unwind, $replaceRoot, $getField, $setField, raw $expr from user, map/reduce, dynamic variables, arbitrary JS, raw commands, hints. Recursive verification of fixed grammar; no string matching blacklist. Recompile from validated AST + current policy and compare canonical pipeline bytes at execution; a digest alone is not provenance.

## Plan, lifecycle and execution

Frozen internal MongoReadPlan: database_id, dialect=mongodb, exact source_schema/database, collection, compiler version, canonical typed AST digest, schema/policy digests, lease fingerprint, canonical ordered pipeline digest, plan hash with domain morphy-mongo-plan-v1. Deterministic UTF-8 JSON: sort object keys, preserve list order; strict duplicate-key rejection. No plan bodies, raw credentials or predicates in public response. Do not reuse plan-v2 SQL binding or accept a public compiled plan. Actor/org ownership and effective permission re-resolved before execution; reauthorize exact source credential and schema, reject stale or tampered plan. Typed job envelope and API integration are separate gated work; existing SQL jobs unchanged.

Adapter calls only the selected collection's aggregate through least-privilege read-only credentials. Fixed allowDiskUse=false, maxTimeMS bounded by ExecutionLimits, simple collation, bounded batch size, client wall timeout, max 1000 result rows and 2,000,000 encoded UTF-8 bytes, sanitized output schema and type validation. Count/group can scan many documents; output limit alone does not bound work. Close cursor/client on completion, cancellation, timeout, limit or error. No partial results on failure; no general cancellation support until proven. Redacted stable AdapterError categories, never raw driver exception, URI, documents, hidden predicates or query literals in logs, metrics or errors.

## Connection and SSRF gate

V1 local CI fixture: single explicit host:port, mongodb:// only, one target database, fixed directConnection=true, allowlisted loopback fixture host/port, approved authSource, read-only account. Reject mongodb+srv, multi-seed, replica discovery, router, Unix socket, host encoding ambiguities, arbitrary URI options, proxies and external authentication callbacks. No publicly reachable endpoint or external connection in CI. No production remote enablement until separately tested verified TLS (hostname and CA), DNS pinning or equivalent process egress allowlist, source-scoped credentials and no TLS bypass/dynamic discovery. Local plaintext only on the explicit disposable loopback fixture. Never include URI in logs or failure response.

## Required acceptance matrix

Use synthetic MongoDB test service and a restricted reader role. Two tenants share a collection; include denied collection, hidden fields, case variants, documents with missing, null, arrays containing allowed tenant, nested object and wrong-type fields; string beginning with dollar. Verify actual aggregation against independently calculated truth, not just string snapshots.

- Row equality AND, binary case distinction, exact type, no array/missing/null bypass, user filters cannot widen policy. Denied/invalid rules fail closed.
- Runtime type drift cannot expose embedded objects/arrays. No denied field or implicit _id in projection, aggregation group, user filter or sort; hidden policy field never exported.
- List/count/group count correct; no unexpected columns, no cross-collection influence.
- Reject direct stage/operator input, nested unknown keys, duplicate keys, dangerous names, oversized data, unsupported objects, raw expressions and hostile literal interpretation.
- Reject stale source/schema/policy/credential, altered AST/pipeline, mismatched database, collection, dialect or lease. Reauthorization before any actual execution; get all existing SQL adapter tests green.
- Reject unsafe URI/host, TLS bypass, SRV/multi-seed, unauthorized database and unsupported options before connecting. Read role cannot write/create output collections.
- Enforce row/byte/time and batch bounds, close cursor on timeout/cancellation/error, no partial result, redact exceptions; concurrent calls cannot share cross-tenant state.
- Live CI real MongoDB service (pin tested server and driver versions in report), local-only synthetic credentials and test-only role. Registry remains unavailable pending typed API/worker integration; do not advertise MongoDB as working product until gate.

## Antigravity handoff

Deliver one draft based on engine/adapter-protocol: typed parser/compiler, MongoReadPlan, isolated read-only adapter, deterministic regression & live fixture tests. Suggested files: backend/app/engine/mongo_policy.py, backend/app/engine/adapters/mongodb.py, backend/tests/test_mongo_policy.py, backend/tests/test_mongo_adapter.py. Do not touch frontend, hosted Supabase, Vercel, SQL adapter semantics or production credentials. Do not start Federation; ChatGPT will publish typed job/envelope and federation contracts separately. Mark all unsupported surfaces explicitly. Review PR before marking available.

Official reference pages:
https://www.mongodb.com/docs/manual/reference/operator/aggregation/type/
https://www.mongodb.com/docs/manual/reference/operator/aggregation/literal/
https://www.mongodb.com/docs/manual/reference/command/aggregate/
https://www.mongodb.com/docs/manual/reference/connection-string-options/
https://www.mongodb.com/docs/manual/reference/method/db.getcollectioninfos/
