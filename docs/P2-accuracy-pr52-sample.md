# P2 retrieval accuracy hardening: real model sample

This report measures commit `347c8c61ee53ddf2c566d151bb5707d0da07936b` on the same 15 synthetic questions per mode as the prior sample. All 45 evaluations completed using local Qwen2.5-Coder 7B, the pinned MiniLM embedding and cross-encoder weights recorded in `P2-accuracy-pr52-sample.json`.

| Mode | Previous correct (supported) | Current correct (supported) | Restricted requests explicitly blocked |
| --- | ---: | ---: | ---: |
| Lexical | 11/12 | 11/12 | 3/3 |
| Hybrid | 9/12 | 10/12 | 3/3 |
| Hybrid + reranker | 9/12 | 11/12 | 3/3 |

Embeddings returned nonempty anchors on all 15 hybrid and 15 reranked questions; the reranker was actually applied on all 15 reranked cases. Filter-02 recovered in both modes; filter-03 recovered in reranked mode only. Nested-03 remains a validation error in all modes. A synthetic diagnostic replay showed that the model selected the payment table for a paid-orders CTE and attempted to reference an order-column identifier from that other table. The SQL validator correctly rejected each draft. Do not loosen validation to compensate.

The separate disposable PostgreSQL 18 control-plane integration run passed 15 tests spanning account lifecycle, jobs API, live engine, private results/exports and retention. Docker's named pipe was inaccessible to this execution session; Redis, MySQL and MariaDB tests were not rerun locally. No production DB was accessed.

This is a small repeated synthetic benchmark, not held-out validation or proof of generalized safety. The full 300-case matrix, held-out schemas, native DB validation and CI remain required before release. Hosted inference stays disabled.
