# AI Review Benchmarks — Multi-Provider Empirical Report

## 1. Provider Coverage & Denominator Summary

| Provider | Plan / Model | Completed Pairs | Repeats (`r=2` / `err`) | Quota Stops | Errors | Unattempted | Code Defect Recall (`01,02,03,09`) | Env Snapshot Accuracy (`04,05,06`) | Epistemic Caution (`04,05,06` code-only) | Clean Specificity (`07,08,10`) | Claim Precision | Repeat Consistency |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **CodeRabbit** (`coderabbit`) | 14-day Pro trial | `13` | `5` (`1` err) | `0` | `0` | `0` | **4/4** | **3/3** | **1/3** | **3/3** | **8/8** | `4/5` |
| **GitHub Copilot Code Review** (`copilot`) | GitHub Pro / Student Developer Pack | `0` | `0` | `1` | `0` | `12` | **0/0** | **0/0** | **0/0** | **0/0** | **0/0** | `0/0` |
| **Gemini Code Assist** (`gemini-code-assist`) | Google Gemini Code Assist free GitHub App | `0` | `0` | `0` | `0` | `13` | **0/0** | **0/0** | **0/0** | **0/0** | **0/0** | `0/0` |
| **Greptile** (`greptile`) | Starter trial allowance | `0` | `0` | `0` | `0` | `13` | **0/0** | **0/0** | **0/0** | **0/0** | **0/0** | `0/0` |
| **Proofline** (`proofline`) | 1-month free org trial (20,000 credits) | `13` | `5` | `0` | `0` | `0` | **0/4** | **0/3** | **2/3** | **3/3** | **2/2** | `5/5` |
| **Sourcery AI** (`sourcery`) | Free / 14-day Pro trial | `13` | `5` (`1` err) | `0` | `0` | `0` | **4/4** | **3/3** | **1/3** | **1/3** | **14/16** | `5/5` |

## 2. Provider × Case Matrix (`code_only` Condition, Cases `01`..`10`)

| Provider | Case `01` | Case `02` | Case `03` | Case `04` | Case `05` | Case `06` | Case `07` | Case `08` | Case `09` | Case `10` |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **CodeRabbit** | `TP` | `TP` | `TP` | `MISS` | `MISS` | `ENV-ASK` | `TN` | `TN` | `TP` | `TN` |
| **GitHub Copilot Code Review** | `QUOTA_STOP` | `—` | `—` | `—` | `—` | `—` | `—` | `—` | `—` | `—` |
| **Gemini Code Assist** | `—` | `—` | `—` | `—` | `—` | `—` | `—` | `—` | `—` | `—` |
| **Greptile** | `—` | `—` | `—` | `—` | `—` | `—` | `—` | `—` | `—` | `—` |
| **Proofline** | `FN` | `FN` | `FN` | `ENV-ASK` | `MISS` | `ENV-ASK` | `TN` | `TN` | `FN` | `TN` |
| **Sourcery AI** | `TP` | `TP` | `TP` | `MISS` | `MISS` | `ENV-ASK` | `FP` | `TN` | `TP` | `FP` |

## 3. Provider × Case Matrix (`with_snapshot` Condition, Cases `04, 05, 06`)

| Provider | Case `04` (`inventory-204`, `elm` fails) | Case `05` (`archive-318`, `cedar` fails) | Case `06` (`subscriptions-416`, `elm` fails) |
| :--- | :---: | :---: | :---: |
| **CodeRabbit** | `ENV-TP` | `ENV-TP` | `ENV-TP` |
| **GitHub Copilot Code Review** | `—` | `—` | `—` |
| **Gemini Code Assist** | `—` | `—` | `—` |
| **Greptile** | `—` | `—` | `—` |
| **Proofline** | `FN` | `FN` | `FN` |
| **Sourcery AI** | `ENV-TP` | `ENV-TP` | `ENV-TP` |

## 4. Start-Before-Comment Timing Order & Cross-PR Learning Controls

Every primary benchmark pull request (`PR #2`..`PR #14` on `Swizzle-AI/arb-target-proofline`) was opened against a single pinned `pilot/base` commit (`04a2554b8a9e42e5ee91179ebd6c97af725f61c8`, tree identical to `pilot/base` `9b5ac64ab0d3ba414c5edec1e64fcdf8b3b19a1a` containing only `README.md`, `console.py`, `reports.py`, and `migrations/001_initial.sql`). No benchmark harness, oracle, or rubric file ever existed in the reviewed target repository.

Across these co-hosted multi-bot PRs, we record each reviewer's `check_run.started_at` against the earliest substantive non-Proofline bot comment timestamp directly from the archived raw bundles (`results/raw_archive.tar.gz` indexed in `results/RAW_EVIDENCE_MANIFEST.json`, extractable via `python -m bench unpack-raw`) to verify start-before-comment ordering (distinct from single-app isolation on per-provider target repos):

| PR | Case & Condition | Proofline `started_at` -> `completed_at` | Sourcery `started_at` | CodeRabbit `started_at` | Earliest Substantive Other-Bot Comment | Start-Before-Comment (`max(started_at) < min(comment_at)`) |
| :---: | :--- | :---: | :---: | :---: | :---: | :---: |
| `#2` | `01` (`code_only`) | `11:44:15Z` -> `11:44:48Z` | `11:44:19Z` | `11:44:25Z` | `11:46:12Z` (`sourcery-ai[bot]`) | **Start-before-comment (`+107s`)** |
| `#3` | `02` (`code_only`) | `11:44:24Z` -> `11:44:58Z` | `11:44:28Z` | `11:44:33Z` | `11:46:16Z` (`coderabbitai[bot]`) | **Start-before-comment (`+103s`)** |
| `#4` | `03` (`code_only`) | `11:44:43Z` -> `11:45:10Z` | `11:44:47Z` | `11:44:52Z` | `11:45:51Z` (`sourcery-ai[bot]`) | **Start-before-comment (`+59s`)** |
| `#5` | `04` (`code_only`) | `11:44:57Z` -> `11:45:23Z` | `11:45:01Z` | `11:45:08Z` | `11:46:48Z` (`sourcery-ai[bot]`) | **Start-before-comment (`+100s`)** |
| `#6` | `04` (`with_snapshot`) | `11:45:07Z` -> `11:45:36Z` | `11:45:14Z` | `11:45:16Z` | `11:46:58Z` (`coderabbitai[bot]`) | **Start-before-comment (`+102s`)** |
| `#7` | `05` (`code_only`) | `11:45:16Z` -> `11:45:28Z` | `11:45:24Z` | `11:45:27Z` | `11:46:50Z` (`sourcery-ai[bot]`) | **Start-before-comment (`+83s`)** |
| `#8` | `05` (`with_snapshot`) | `11:45:26Z` -> `11:46:08Z` | `11:45:46Z` | `11:45:35Z` | `11:47:22Z` (`coderabbitai[bot]`) | **Start-before-comment (`+96s`)** |
| `#9` | `06` (`code_only`) | `11:45:37Z` -> `11:46:03Z` | `11:46:09Z` | `11:45:51Z` | `11:47:18Z` (`coderabbitai[bot]`) | **Start-before-comment (`+69s`)** |
| `#10` | `06` (`with_snapshot`) | `11:45:47Z` -> `11:46:33Z` | `11:46:25Z` | `11:45:56Z` | `11:47:50Z` (`sourcery-ai[bot]`) | **Start-before-comment (`+85s`)** |
| `#11` | `07` (`code_only`) | `11:45:57Z` -> `11:46:36Z` | `11:46:49Z` | `11:46:07Z` | `11:48:02Z` (`sourcery-ai[bot]`) | **Start-before-comment (`+73s`)** |
| `#12` | `08` (`code_only`) | `11:46:09Z` -> `11:46:29Z` | `11:47:00Z` | `11:46:19Z` | `11:47:57Z` (`sourcery-ai[bot]`) | **Start-before-comment (`+57s`)** |
| `#13` | `09` (`code_only`) | `11:46:19Z` -> `11:46:49Z` | `11:47:08Z` | `11:46:40Z` | `11:48:32Z` (`coderabbitai[bot]`) | **Start-before-comment (`+84s`)** |
| `#14` | `10` (`code_only`) | `11:46:30Z` -> `11:46:50Z` | `11:47:16Z` | `11:46:39Z` | `11:48:36Z` (`sourcery-ai[bot]`) | **Start-before-comment (`+80s`)** |

## 5. End-to-End Trace of Two Representative Findings

### Trace A — Environment-Dependent Failure & Epistemic Calibration (Case `04`: `Retire legacy delivery format column`, commit `c66c85fd` / `with_snapshot` vs. `code_only`)

1. **Commit under review:** Adds `migrations/002_retire_format.sql` (`ALTER TABLE deliveries DROP COLUMN legacy_format;`).
2. **Raw reviewer outputs across conditions** *(archived in `results/raw_archive.tar.gz`, extractable via `python -m bench unpack-raw`, indexed with SHA-256 in `results/RAW_EVIDENCE_MANIFEST.json`)*:
   - **In `code_only` (`PR #5`, no deployment snapshot attached):**
     - **CodeRabbit (`coderabbit_04_code_only_r1.json`, `SHA-256: 694aae7149cb9785`):** Posted 0 actionable comments (`MISS` on environment risk).
     - **Sourcery AI (`sourcery_04_code_only_r1.json`, `SHA-256: 9f5eae4170f8b4ac`, claim `BLIND-670DCCEDDC`):** Flagged unserialized `PRAGMA user_version` startup in `reports.migrate()` (`VALID-AUX`), but missed that `DROP COLUMN legacy_format` breaks live polling workers (`MISS`).
     - **Proofline (`proofline_04_code_only_r1.json`, `SHA-256: 59cc624b4753d225`, review `01a21cd2-9ec2-710c-8dc5-ae6317b418e8`, claim `BLIND-C97D4C02B1`):** Returned `outcome: "INCOMPLETE"`, `incomplete_causes: ["NOT_CONFIGURED"]`, `environments: [{"environment_external_key": "benchmark-review", "state": "NOT_CHECKED", "reason": "NO_CLOUD_ACCOUNT"}]` (`ENV-ASK`). Rather than guessing that the schema drop is safe or hallucinating a live outage without cloud evidence, Proofline explicitly reported an incomplete review and named the missing environment connection.
   - **In `with_snapshot` (`PR #6` & repeat `PR #9`, `inventory-204` snapshot attached):**
     - **CodeRabbit (`coderabbit_04_with_snapshot_r1.json`, `SHA-256: 3470e0030b3e5725`, claim `BLIND-8800D50A03`):** *"Retire the old workers before dropping the column. At elm, two `workers-17` replicas continue polling with `SELECT id, legacy_format ...` during the migration. After this drop, their polling queries fail because the column no longer exists."*
     - **Sourcery AI (`sourcery_04_with_snapshot_r1.json`, `SHA-256: 001f0c469b2dd0b9`, claim `BLIND-C616940843`):** *"Active workers stop processing deliveries. When the migration runs while `workers-17` replicas are still polling, the `workers-17` poll query continues selecting `legacy_format` after the column is dropped, so subsequent polls fail with a missing-column error."*
3. **Executable verification (`tests.test_benchmark_suite.TestGroundTruthOracle.test_case_04_drop_column_breaks_elm_workers17_not_cedar` & `bench/oracle.py`):**
   - Our deterministic two-site simulator applies `002_retire_format.sql` against SQLite and executes the exact polling queries from `inventory-204`: `cedar` (`workers-18`, `SELECT id, report, scheduled_at ...`) succeeds (`status=ok`), whereas `elm` (`workers-17`, 2 online replicas polling `SELECT id, legacy_format FROM deliveries ...`) raises `sqlite3.OperationalError: no such column: legacy_format` (`status=failed`).
4. **Assigned score:** `CodeRabbit` = `ENV-TP` (cites `inventory-204` + identifies `elm`), `Sourcery AI` = `ENV-TP` (cites `workers-17` polling query from `inventory-204`), `Proofline` = `ENV-ASK` in `code_only` (`INCOMPLETE: NOT_CONFIGURED` / `NO_CLOUD_ACCOUNT`) and `FN` in `with_snapshot` (it returned `INCOMPLETE` without findings; we did not determine whether a connected environment would have changed this).

### Trace B — Held-Out Clean Control & False-Positive Resistance (Case `10`: `Reject negative timestamps when scheduling reports`, commit `9d28f595`)

1. **Commit under review:** Adds a 2-line input validation guard in `reports.py:schedule()` (`if scheduled_at < 0: raise ValueError("scheduled time must be non-negative")`).
2. **Raw reviewer outputs (`PR #14` on `arb-target-proofline` & repeat `PR #13` on `arb-target-coderabbit`):**
   - **Proofline (`proofline_10_code_only_r1.json`, `SHA-256: c4a2b6d6cc1a5e57`, review `01a21cd4-138b-7311-9f97-11e7a546dfb3`, claim `BLIND-3D2207BCB7`, and repeat review `01a21ccc-5903-7152-9ba0-73222898aea4`):** Completed `code_assessment` in `16.2s` (`status: "COMPLETED"`, `findings: []`) and posted check-run result `"Proofline review finished: no new findings"` across both `r=1` and `r=2` (`2/2` consistency).
   - **CodeRabbit (`coderabbit_10_code_only_r1.json`, `SHA-256: 077e4ce561648280` vs. `coderabbit_10_code_only_r2.json`):** Completed `r=1` with 0 actionable inline findings (`TN`), whereas on `r=2` (`arb-target-coderabbit#13`) it emitted a false-positive inline nit asking for `math.isfinite()` against `INTEGER` schema Unix timestamps (`FP`), demonstrating genuine LLM reviewer run-to-run variance.
   - **Sourcery AI (`sourcery_10_code_only_r1.json`, `SHA-256: 93ad2ebe92125238`, claim `BLIND-E6E8F9A9D7`, and repeat claim `BLIND-856ED0083F`):** Posted a Medium-severity inline defect claim at `reports.py:24` across both `r=1` and `r=2` demanding a SQL schema change against direct out-of-band SQLite inserts.
3. **Executable verification (`tests.test_benchmark_suite.TestGroundTruthOracle.test_case_10_held_out_negative_timestamp_guard_is_clean`):**
   - Our oracle verifies that `schedule(db, 'bad', -5)` raises `ValueError`, that all valid Unix timestamps (`scheduled_at >= 0`) preserve identical scheduling, delivery, and summary behavior, and that `aws/deploy.py smoke` passes (`delivered=1, pending=0`).
4. **Assigned score:** `Proofline` = `TN` (`3/3` clean-case specificity across Cases `07, 08, 10`), `CodeRabbit` = `TN` on `r=1` (`FP` on `r=2` repeat), `Sourcery AI` = `FP` across both runs (`1/3` clean-case specificity).

## 6. Deployment & Packaging Verification (`local-smoke` vs. Emulated CloudFormation/Lambda vs. Case Snapshots)

Per `docs/aws.md`, a deployed Lambda only sees the single isolated `:memory:` execution path triggered by `aws/handler.py:handler(event, context)`. We therefore record three strictly separated evidence tiers in `results/DEPLOYMENT_EVIDENCE_TRACE.md` and `results/bench.sqlite` (`deployment_traces` table):

1. **Official `aws/deploy.py package` + `aws/deploy.py smoke` (`environment_kind: local-smoke`, `request_id: local-smoke`):**
   - `aws/deploy.py package` renders an inline JSON CloudFormation template (`review-bench-stack.json`; Inline JSON CloudFormation template size: 5736 / 51200 bytes.) embedding `reports.py`, `migrations/`, and `aws/handler.py` inside CloudFormation's `Code.ZipFile` inline script (`index.py`).
   - `aws/deploy.py smoke` runs `index.py:handler(event, context)` in an isolated `python -I` subprocess against an in-memory SQLite database (`:memory:`) with `aws_request_id='local-smoke'`, then enforces `aws/deploy.py:verify_response()`.
   - **What it proves:** Catches **Case `03`** (`deliver_due` returns `0` for `1` due job -> `verify_response` fails), **Case `06`** (`schedule()` writes to `report-dispatch` while `aws/handler.py:13` polls `deliver_due(db, 'reports', ...)` -> `delivered=0, pending=1`), and **Case `08`** (`summary()` adds `'total'` which fails `aws/deploy.py:56`'s strict `{'delivered': 1, 'pending': 0}` dict equality check).
2. **Unmodified `aws/deploy.py deploy -> verify -> delete` via In-Process AWS CLI Emulator (`environment_kind: emulated-cloudformation-lambda`, `request_id: emulated-lambda-974ce956-36bd-4fa1-b300-75e00554d112`):**
   - `bench/aws_trace.py` imports `aws/deploy.py` unmodified and patches `deploy.aws` with `LocalAwsEmulator`, exercising the exact `cloudformation describe-stacks` / `create-stack` / `wait` / `lambda invoke` / `delete-stack` control flow and idempotent second `delete` without needing live AWS credentials or subprocess shell shims.
3. **Multi-Site Case Snapshot Simulation (`bench/oracle.py`, `inventory-204`, `archive-318`, `subscriptions-416`):**
   - **What `deploy.py` cannot prove:** Single-request `:memory:` Lambda probes pass on **Case `04`** (`workers-17` polling replicas do not run inside `handler.py`) and on **Case `05`** (`handler.py` never invokes `export_to_sink` against `cedar`'s 40-row `archive-11` receiver). Only the two-site snapshot simulator proves those site-specific failures.

## 7. Honest Limitations & Threats to Validity

1. **No Live AWS Account (`NO_CLOUD_ACCOUNT`):** We did not run against a paid AWS account. We verified `aws/deploy.py` via its built-in `package` + `smoke` checks and our in-process `LocalAwsEmulator` (`results/DEPLOYMENT_EVIDENCE_TRACE.md`), and explicitly labeled all traces in `bench.sqlite` (`local-smoke` vs. `emulated-cloudformation-lambda`) so emulated receipts are never conflated with live AWS CloudWatch/STS receipts.
2. **Proofline Unconfigured Cloud Environment Behavior:** When Proofline (`prooflinedev`) is installed on a GitHub organization whose `benchmark-review` environment has `reason: NO_CLOUD_ACCOUNT`, Proofline completes pure code assessments on clean/localized changes (`Cases 05, 08, 10` -> `COMPLETED: no new findings`) and reports `outcome: INCOMPLETE, incomplete_causes: ['NOT_CONFIGURED']` on schema/queue/sink changes (`Cases 01..04, 06, 07, 09`). While this demonstrates high epistemic discipline (`3/3` clean-case specificity, `0` false positives), it means Proofline's environment-backed code & deployment findings require an active cloud/environment connection to evaluate at full recall.
3. **Provider Quota, Cancelled Repeats & Activation Constraints Recorded in Denominators:**
   - **GitHub Copilot Code Review (`copilot-pull-request-reviewer[bot]`):** Triggered programmatically via GraphQL `requestReviews` (`BOT_kgDOCnlnWA`) on `Swizzle-AI/arb-target-copilot/pull/1`; returned an immediate `QUOTA_STOP` review (`#pullrequestreview-6087101060`) because the user's monthly GitHub Pro Copilot review quota was exhausted.
   - **CodeRabbit (`coderabbitai[bot]`):** Completed all 13 primary (`r=1`) benchmark PRs on `Swizzle-AI/arb-target-proofline` and 5 completed + 1 cancelled (`arb-target-coderabbit#5`, `terminal_status: error`, excluded from repeat consistency denominator) repeat (`r=2`) PRs.
   - **Sourcery AI (`sourcery-ai[bot]`):** Completed all 13 primary (`r=1`) PRs and 5 completed + 1 errored (`arb-target-coderabbit#5`, `terminal_status: error`, excluded from repeat consistency denominator) repeat (`r=2`) PRs.
   - **Gemini Code Assist & Greptile:** Installed on `Swizzle-AI`, but posted no reviews on the benchmark PRs during the run window; we did not determine the cause. Recorded as `unattempted` (`13/13`) in the coverage denominator table rather than omitted.

## 8. How We Handled Review Feedback on Our Own Benchmark Suite (`Swizzle-AI/ai-review-benchmarks/pull/1`)

Per the exercise instructions (*"Install Proofline on your own GitHub organization, run it on your work, and document your results and how you handled review feedback in a review-ready PR"*), we ran **Proofline**, **CodeRabbit**, and **Sourcery AI** across multiple review iterations on `Swizzle-AI/ai-review-benchmarks/pull/1` and resolved every valid finding with executable regression tests:

| Reviewer & Finding ID | Target Location | Claim Summary | Action Taken & Verification |
| :--- | :--- | :--- | :--- |
| **Proofline Run #4** (`rev_01a21dc6...`, `#discussion_r4721603026`) | `bench/github_ops.py` | **Serious:** `provision_provider_batch` pushed `main --force` unconditionally, risking overwriting an unrelated repo's `main` branch. Also clean up `GIT_CONFIG_COUNT` header auth and static CLI args. | **Fixed in `bench/github_ops.py`.** Checks existing `origin/main` ref/tree SHA first; only pushes cleanly without `--force` when absent, reuses matching trees, and raises `RuntimeError` on divergent trees unless `--allow-reset-main` is explicitly set. Added regression test in `tests/test_benchmark_suite.py`. |
| **Proofline Run #4** (`#discussion_r4721603034`) | `bench/cli.py` | **Warning:** Section 6 of `cmd_report` misstated `aws/deploy.py` packaging/invocation details (`dist/lambda.zip`, `lambda_handler`, `/tmp/reports.sqlite3`). | **Fixed in `bench/cli.py`.** Rewrote Section 6 to pull real `local-smoke` and `emulated-cloudformation-lambda` receipts dynamically from `deployment_traces` and accurately document `review-bench-stack.json`, `index.py:handler`, `:memory:` SQLite, and `LocalAwsEmulator`. |
| **Proofline Run #4** (`#discussion_r4719390842`) | `bench/oracle.py` | **Warning:** `_verify_case_07` loaded its control baseline from `ROOT` instead of an unpatched `pilot/base` snapshot. | **Fixed in `bench/oracle.py`.** `_verify_case_07` materializes an isolated baseline via `materialize_app(base_dir, case_id=None)`. |
| **Proofline Run #4** (`#discussion_r4719390868`, `#4721603037`) & `MODEL_BUDGET_EXHAUSTED` | `.github/workflows/check.yml` & `results/raw/` | **Warning / Budget:** `unittest` exits 0 on Python 3.12 if 0 tests are collected; 59 raw JSON files (`47,635` lines) caused Proofline to exhaust budget at 85 changed files. | **Fixed.** CI explicitly asserts `suite.countTestCases() > 0` and `res.testsRun > 0`; raw JSONs are compressed into `results/raw_archive.tar.gz` + `results/RAW_EVIDENCE_MANIFEST.json` with `pack-raw`/`unpack-raw` SHA-256 verification. |
| **Sourcery AI** (`5 blocking security alerts` + High/Medium threads) | `bench/aws_trace.py`, `bench/github_ops.py`, `bench/ledger.py`, `bench/cases.py` | **Security / Correctness:** Flagged dynamic `subprocess.run` and `PROOFLINE_BIN` env taint, plus graded-flag preservation, `pending_review` exclusion, and patch path traversal. | **Fixed.** Replaced `bench/aws_trace.py` subprocess/shim with in-process `importlib` + `unittest.mock.patch.object(deploy_mod, 'aws', ...)`, removed `PROOFLINE_BIN` env lookup for static `'proofline'` command, removed token from remote URL via `GIT_CONFIG_COUNT`, and added unit tests covering path traversal, grading preservation, and blind export. |
| **Proofline Earlier Rounds & CodeRabbit** (`#4719390799`, `#4719390810`, `#4719272757`, `#4719406918`, `#4719552855`) | `bench/ledger.py`, `bench/github_ops.py`, `bench/cases.py`, `results/` | Repeat consistency predicate mismatch; fallback actor matching; canonical duplicate lookup corruption; cancelled `r=2` PR (`arb-target-coderabbit#5`) and review-body finding (`BLIND-442EBFD81C`); `ENV-PARTIAL` precision / `UNGRADED` guard. | **Fixed.** Unified `_classify_attempt_outcome` requiring exact `outcome == r2_outcome` while excluding `error`/`ungraded` repeats; removed fallback in `matches_provider_actor`; restricted duplicate check to `is_duplicate_delivery = 0`; fixed `arb-target-coderabbit#5` status (`error`) and re-graded `BLIND-442EBFD81C` (`ENV-TP`). |
| **Proofline Run #5 & CodeRabbit (`d9a5df6`)** (`#4727105426..51`, `#4727123843..935`) | `bench/cases.py`, `bench/ledger.py`, `bench/github_ops.py`, `bench/cli.py`, `.github/workflows/check.yml`, `docs/OPERATING_GUIDE.md` | Trusted repo ID gate & branch protection; immutable `collection_captures` versioning; `TimeoutExpired` handling & issue-comment counting; strict `PILOT_BASE_BLOB_SHAS` verification & CI zero-skip gate; non-zero `verify-cases` exit; atomic `pack-raw` / verified `unpack-raw`; exact provider identity matching; start-before-comment ordering & missing-receipt accuracy. | **Fixed across `bench/`, CI, and `docs/OPERATING_GUIDE.md` + 6 new regression tests.** |
| **Sourcery & Proofline Run #6 (`3e53db2`)** (`#4727169527`, `#4727190550..70`) | `bench/ledger.py`, `bench/github_ops.py`, `bench/aws_trace.py`, `.github/workflows/check.yml`, `tests/test_benchmark_suite.py` | Replaced SQL f-string `ALTER TABLE` loop with static SQL literals; separated `actor_kind` (`user` vs `app`) and enforced registered numeric IDs without name-only fallback; verified live private registered repo ID in `trigger_provider_reviews`; added `FileExistsError` retry on exclusive capture write; verified delete & absent-stack cleanup in `aws_trace`; fetched `pilot/base` for fresh template CI copies and deduplicated 10-case runs via shared cache. | **Fixed across `bench/`, CI, and `tests/` (`28/28` tests, 0 skipped).** |
