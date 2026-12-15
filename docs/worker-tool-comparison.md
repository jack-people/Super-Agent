# Worker tool comparison · Batch 10

2026-12-15 · Windows · Python 3.12 · offline replay

## What was measured

The same driver runs in two source trees. The baseline is public commit `f739b8b009a683f32447ba648fbc500c78878c01` (four tools). The comparison is the registry version delivered alongside this report. Four fixed tasks run three times per version in fresh temporary sandbox doubles. Each task has eight model turns and a 180-second loop limit. The driver executes the real tool implementations through each version's model loop. It does not contact a provider, use a model or measure model reasoning.

| Scenario | Acceptance criterion | Calls before → after | Mean seconds before → after | Input bytes before → after | Output bytes before → after |
|---|---|---:|---:|---:|---:|
| Bug | Only replace subtraction with addition | 2 → 2 | 0.099 → 0.422 | 11,024 → 29,871 | 307 → 392 |
| Local | Only change LIMIT in a 91-line file | 2 → 2 | 0.094 → 0.391 | 15,985 → 33,560 | 1,801 → 408 |
| Multi | Change VERSION in exactly two files | 4 → 3 | 0.218 → 0.625 | 11,589 → 30,762 | 473 → 745 |
| Inspect | Find lookup at catalog.py:2 and leave all files untouched | 2 → 1 | 0.229 → 0.182 | 5,558 → 11,465 | 242 → 153 |

Each version passed 12/12 task replays and 15/15 expected-content or location assertions, with zero unrelated files changed. Mean turns per task were 3.00 → 2.75, mean calls 2.50 → 2.00 and mean elapsed time 0.160 → 0.405 seconds. Timing excludes sandbox setup and final comparison. Raw seconds for bug, local, multi and inspect in that order:

```text
legacy    0.094 0.094 0.187 0.187
registry  0.438 0.360 0.625 0.156
legacy    0.109 0.093 0.281 0.312
registry  0.454 0.437 0.687 0.203
legacy    0.094 0.094 0.187 0.187
registry  0.375 0.375 0.562 0.187
```

The driver supplies known edits, hashes and expected answer. The old strategy rewrites whole files and locates a definition via list/read. The new one uses targeted edits, a patch and a symbol lookup. These are regression checks of tool paths. They cannot predict autonomous model success. Byte counts measure serialized messages plus schemas and scripted replies. Per set, input grew from 44,156 to 105,658 bytes while reply size fell from 2,823 to 1,698 bytes. The larger schema set and extra sandbox calls warrant profiling before claiming savings. Removing repeated tool descriptions from the system prompt reduced registry input from 125,687 bytes in the first trial to 105,658. A future experiment could scope tool exposure by task type.

## Reproduction

From each trusted project root, use the same absolute path to the current driver. The baseline tree must include its tests directory.

```powershell
python -B C:/path/to/current/scripts/benchmark_worker_tools.py
```

For optional paid evaluation, explicitly add `--live-config <config.local.json> --ledger <shared-eval.sqlite>` in each tree. Use the same configuration, image, account, model, thinking mode, test fixtures and shared ledger for both runs. The paid path requires a running OpenSandbox endpoint and an isolated image, never the local test double. It uses deny-all sandbox networking and does not pass credentials to the sandbox. The driver assumes Flash rates of USD 0.30/1.20 per million input/output tokens, an estimated USD 0.0125 per task and USD 0.10 per local day. Verify pricing before use. Estimated charges are not invoices.

**Live Flash acceptance, provider token counts, billing, and real container latency remain unmeasured.** A paid call was not authorized during this run. No live provider data is implied by the offline comparison.
