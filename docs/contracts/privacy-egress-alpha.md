# Privacy egress alpha (synthetic hosted benchmark only)

The hosted benchmark transport now calls a local egress gate before opening
a request. The gate scans the system and user messages for email addresses,
phone/long numeric identifiers, PAN-like values and selected credential
patterns, including common Unicode format variants. A positive finding blocks
the entire call rather than silently changing SQL filter semantics. The pure
inspection function accepts known sensitive values from future classification
policy; the current benchmark has no real classification source.

The transport serializes the envelope once and sends those exact bytes. Each
benchmark JSON checkpoint includes privacy_events, with a random receipt ID,
policy version, status, categories, byte length and SHA-256 of the attempted
body. Blocked events include no body digest. Dispatch attempted means the HTTP
client was about to start the call, not proof that a provider received it;
http_response_received means response headers arrived. A provider error does
not undo the dispatch. No raw messages, authorization headers or response
contents are stored in the receipt. An in-memory PreparedEgress carries the
exact body. For the built-in synthetic fixture only, pass
`--include-synthetic-payload` to the hosted evaluator to include the exact
outgoing JSON body linked by receipt ID. Default reports omit previews;
blocked calls never produce a preview. The flag does not confer authorization
to export real data. Future authorized live previews must use this boundary,
never the model's explanation.

This is deliberately not a privacy guarantee: heuristics miss names,
addresses, other identifiers and obfuscated content. No live /generate
route, Ollama, MCP query execution or workspace provider setting is changed.
No external inference is permitted for actual workspace data. Schema
classification, explicit egress consent, literal tokenization/restoration,
result masking, retained tenant-scoped receipts and authorization are future
gates. Antigravity's classification module can supply known-sensitive values
without editing the provider transport. Do not persist raw values or call a
hosted model to classify them.
