# Request-scoped literal tokenization (synthetic alpha)

Stacked on the privacy egress/receipt boundary. The built-in hosted evaluator
accepts `--mask-synthetic-names`, optionally with
`--include-synthetic-payload`. It uses only the four fictional customer
names already in the built-in commerce fixture. Normal hosted benchmarks
and the live API retain their existing behavior.

The draft pipeline selects schema locally using the original question.
Exact classified text values are replaced with random request-scoped opaque
tokens exclusively in the model-visible question. All outbound messages are
checked against known sensitive values and existing heuristic detectors.
Case/Unicode variants not exactly matched, unmatched detected identifiers,
and credential-like data are rejected rather than silently changed.

The model must use each token exactly once as a quoted string on the right
side of a column equality under WHERE (conjunctions allowed). Missing,
duplicate, unknown, cross-request, projection, identifier, partial, LIKE,
OR/NOT and expression tokens are rejected. The raw draft and parsed tree are
both checked. The value is restored using a SQL AST literal, not string
interpolation; the existing SQL policy compiler still runs after restoration.
This does not establish that a model chose the correct column or that the
semantic answer is correct. The benchmark compares governed execution to
gold SQL.

The ephemeral map is not logged, persisted, returned, or sent to the
provider. Successful synthetic cases record only the number of masked
literals; request receipts remain transport-bound. Local SQL necessarily
contains the restored literal and must never be included in a hosted preview.
The existing synthetic-only preview is opt-in. No API flag, production
provider, database migration or workspace behavior is changed.

Real-world arbitrary names, numeric identifiers, fuzzy matching, result
masking, per-field classification and workspace-scoped receipt storage are
not provided by this increment. Future live routing requires a trusted
classification source, authorization, consent, explicit policies and
additional adversarial testing.
