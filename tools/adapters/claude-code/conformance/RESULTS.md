# omp-eval conformance results for the Obsidian vault store

Run on 2026-12-14 with `omp-eval` from the sprint branch `sprint/EconoBen/ben/mussel` at `f7f871c`, against `VaultStore` through `omp_eval_vault.py`. Command: `python run_omp_eval.py <path to tools/omp-eval>`. Raw output: `omp-eval-results.json`.

The wrapper declares `remember`, `recall`, `lookup` and `forget`, with `system_fields: ignore`. The store has no import or export bundles, and no `observe` or `decorate`.

| Check | Result | Why |
|---|---|---|
| AUD-02 accountable human | pass | |
| RT-01 receipts | fail | The vault refuses a second head. A revise naming an earlier `rev` is `rejected: stale`, never `branched`. Everything before the branch step passes. |
| RT-02 idempotency per principal | pass | |
| RT-03 trust boundary, `ignore` | pass | |
| RT-04 trust boundary, `reject` | not applicable | The store declares `ignore`. |
| RT-05 credential guard | pass | |
| RT-06 withheld fields | pass | |
| RT-07 recall filters | fail | The check gives memories caller-chosen paths and filters on `path_prefix`. The vault names files itself under `memories/`, so those paths never match. |
| RT-08 lookup | fail | The check creates two heads; see RT-01. |
| RT-09 forget | pass | |
| MIN-01 to MIN-11, AUD-01, AUD-03, AUD-04 | not applicable | Need inline or bundle import. |
| MD-01 to MD-05 | not applicable | The wrapper does not expose `scan_filesystem`. These checks import memories with caller-chosen paths, which the vault does not take. |
| PAS-01 to PAS-03 | not applicable | No `observe` or `decorate`. |

Fuzz suite (seed 1337, 250 bundles): FUZZ-04 and FUZZ-06 report pass because they skip stores without bundle exchange. The other four call `import_inline`, which the store does not have, and fail with `AttributeError`.
