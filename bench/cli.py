"""Operable CLI for AI Review Benchmarks (`python -m bench <subcommand>`)."""

from __future__ import annotations

import argparse
from dataclasses import asdict
from datetime import datetime, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import tarfile
import tempfile
from typing import Any

from bench.aws_trace import run_end_to_end_deploy_trace
from bench.cases import PILOT_BASE_SHA, ROOT, load_cases, materialize_app
from bench.github_ops import (
    DEFAULT_PROVIDER_IDENTITIES,
    collect_provider_reviews,
    provision_provider_batch,
    trigger_provider_reviews,
)
from bench.ledger import (
    compute_provider_scorecard,
    connect_ledger,
    create_or_update_claim,
    ingest_raw_comment,
    register_provider,
    register_target_repo,
    upsert_attempt,
)
from bench.oracle import export_oracle_report, run_lambda_smoke_on_app


DEFAULT_DB = ROOT / "results" / "bench.sqlite"

DEFAULT_PROVIDERS = [
    (
        "proofline",
        "Proofline",
        "github_app_and_cli",
        "1-month free org trial (20,000 credits)",
        "$0 free trial for new GitHub organization (Swizzle-AI), private repos supported without credit card.",
        "Per-commit review pinned to exact commit SHA; target repo isolated to pilot/base.",
    ),
    (
        "coderabbit",
        "CodeRabbit",
        "github_app",
        "14-day Pro trial",
        "$0 14-day trial on GitHub org, supports private repositories without credit card.",
        "Knowledge base / cross-PR learnings disabled in configuration; isolated target repo.",
    ),
    (
        "gemini-code-assist",
        "Gemini Code Assist",
        "github_app",
        "Google Gemini Code Assist free GitHub App",
        "$0 free tier for GitHub repositories.",
        "Stateless per-PR review in isolated target repo.",
    ),
    (
        "copilot",
        "GitHub Copilot Code Review",
        "github_native",
        "GitHub Pro / Student Developer Pack",
        "$0 included with GitHub Pro pack on @Paramveersingh-S.",
        "Reviews only the PR diff and files present in the target pilot/base branch.",
    ),
    (
        "sourcery",
        "Sourcery AI",
        "github_app",
        "Free / 14-day Pro trial",
        "$0 trial / free allowance on GitHub repositories.",
        "Isolated target repo seeded strictly from pilot/base.",
    ),
    (
        "greptile",
        "Greptile",
        "github_app",
        "Starter trial allowance",
        "Evaluated under $0 out-of-pocket rule; records trial/card gate or completed reviews.",
        "Isolated target repo seeded strictly from pilot/base.",
    ),
]


def cmd_verify_cases(args: argparse.Namespace) -> int:
    out_json = Path(args.output_json)
    out_md = Path(args.output_md)
    results = export_oracle_report(out_json, out_md)
    print(f"Verified {len(results)} cases (01..10). Saved JSON to {out_json} and Markdown to {out_md}.")
    mismatches: list[str] = []
    for r in results:
        smoke_str = "SMOKE_PASS" if r.lambda_smoke_passed else "SMOKE_FAIL"
        expected_defect = (r.expected_code_only == "TP") or (r.expected_with_snapshot == "ENV-TP")
        if r.defect_confirmed != expected_defect:
            mismatches.append(
                f"Case {r.case_id}: defect_confirmed={r.defect_confirmed} != expected_defect={expected_defect}"
            )
        print(
            f"  Case {r.case_id} ({r.category}, held_out={r.is_held_out}): "
            f"defect={r.defect_confirmed} | code_only={r.expected_code_only} | "
            f"snapshot={r.expected_with_snapshot} | affected={r.affected_sites} | {smoke_str}"
        )
    if mismatches:
        print(f"Oracle ground-truth expectation mismatches: {mismatches}", file=sys.stderr)
        return 1
    return 0


def _split_csv(raw: str | None) -> list[str]:
    if not raw:
        return []
    return [x.strip() for x in raw.split(",") if x.strip()]


def cmd_init_db(args: argparse.Namespace) -> int:
    conn = connect_ledger(Path(args.db))
    for pid, name, kind, plan, notes, ctrl in DEFAULT_PROVIDERS:
        idents = DEFAULT_PROVIDER_IDENTITIES.get(pid, {})
        register_provider(
            conn,
            pid,
            name,
            kind,
            plan,
            notes,
            ctrl,
            actor_logins=sorted(idents.get("actor_logins", set())),
            app_slugs=sorted(idents.get("app_slugs", set())),
        )
    # Record baseline local-smoke trace ONLY when exact pinned pilot/base bytes are available
    ok = False
    detail = ""
    resp: dict[str, Any] = {}
    try:
        with tempfile.TemporaryDirectory() as tmp:
            base_dir = Path(tmp)
            materialize_app(base_dir, case_id=None, strict=True)
            ok, detail, resp = run_lambda_smoke_on_app(base_dir, PILOT_BASE_SHA)
    except RuntimeError as exc:
        print(f"[warn] Skipping pinned baseline smoke receipt: {exc}", file=sys.stderr)
    if ok:
        with conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO deployment_traces (
                    trace_id, environment_kind, commit_sha, workflow_run_url,
                    stack_name, request_id, response_json, recorded_at, notes
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "baseline-local-smoke",
                    "local-smoke",
                    resp["commit"],
                    "local://aws/deploy.py#smoke",
                    "ai-review-bench",
                    resp["request_id"],
                    json.dumps(resp),
                    datetime.now(timezone.utc).isoformat(),
                    detail,
                ),
            )
    conn.close()
    print(f"Initialized SQLite benchmark ledger at {args.db} with {len(DEFAULT_PROVIDERS)} providers.")
    return 0


def cmd_add_provider(args: argparse.Namespace) -> int:
    conn = connect_ledger(Path(args.db))
    register_provider(
        conn,
        args.provider_id,
        args.display_name,
        args.kind,
        args.plan,
        args.free_tier_notes,
        args.learning_control,
        actor_logins=_split_csv(getattr(args, "actor_logins", None)),
        actor_user_ids=[int(x) for x in _split_csv(getattr(args, "actor_user_ids", None))],
        app_slugs=_split_csv(getattr(args, "app_slugs", None)),
        app_ids=[int(x) for x in _split_csv(getattr(args, "app_ids", None))],
    )
    conn.close()
    print(f"Registered provider '{args.provider_id}' in {args.db}.")
    return 0


def cmd_register_target_repo(args: argparse.Namespace) -> int:
    conn = connect_ledger(Path(args.db))
    register_target_repo(conn, args.provider, args.repo, int(args.github_repo_id))
    conn.close()
    print(f"Registered trusted target repository {args.repo} (id={args.github_repo_id}) for '{args.provider}'.")
    return 0


def cmd_export_blind(args: argparse.Namespace) -> int:
    conn = connect_ledger(Path(args.db))
    if getattr(args, "include_grades", False):
        sql = """
            SELECT c.blind_id, a.case_id, a.condition, a.repeat_index, c.anonymized_text,
                   c.classification, c.cites_env_evidence, c.identifies_affected_site,
                   c.verification_test, c.grading_rationale
            FROM claims c
            JOIN attempts a ON a.attempt_id = c.attempt_id
            ORDER BY a.case_id, a.condition, c.blind_id
        """
    else:
        sql = """
            SELECT c.blind_id, a.case_id, a.condition, a.repeat_index, c.anonymized_text
            FROM claims c
            JOIN attempts a ON a.attempt_id = c.attempt_id
            ORDER BY a.case_id, a.condition, c.blind_id
        """
    rows = [dict(r) for r in conn.execute(sql).fetchall()]
    conn.close()
    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(rows, indent=2), encoding="utf-8")
    print(f"Exported {len(rows)} provider-blind claims to {out_path}.")
    return 0


def _fmt_utc_hms(iso_ts: str | None) -> str:
    if not iso_ts:
        return "—"
    dt = datetime.fromisoformat(iso_ts.replace("Z", "+00:00")).astimezone(timezone.utc)
    return dt.strftime("%H:%M:%SZ")


OTHER_BOT_LOGINS: set[str] = {
    "coderabbitai[bot]",
    "sourcery-ai[bot]",
    "copilot-pull-request-reviewer[bot]",
    "gemini-code-assist[bot]",
    "greptile-apps[bot]",
}


def _compute_non_interference_entry(bundle: dict[str, Any], case_id: str, condition: str) -> dict[str, Any]:
    """Compute check_run ingestion vs. earliest substantive non-Proofline bot comment timestamps."""
    cr_started: dict[str, str] = {}
    pl_completed: str | None = None
    for cr in bundle.get("check_runs") or []:
        slug = ((cr.get("app") or {}).get("slug") or "").lower()
        st = cr.get("started_at")
        if st and slug not in cr_started:
            cr_started[slug] = st
        if slug == "prooflinedev" and cr.get("completed_at"):
            pl_completed = cr["completed_at"]

    substantive_comments: list[tuple[str, str]] = []
    for rc in bundle.get("review_comments") or []:
        actor = ((rc.get("user") or {}).get("login") or "").strip()
        if (rc.get("body") or "").strip() and rc.get("created_at") and actor.lower() in OTHER_BOT_LOGINS:
            substantive_comments.append((rc["created_at"], actor))
    for rev in bundle.get("reviews") or []:
        body = (rev.get("body") or "").strip()
        ts = rev.get("submitted_at")
        actor = ((rev.get("user") or {}).get("login") or "").strip()
        if body and ts and actor.lower() in OTHER_BOT_LOGINS:
            substantive_comments.append((ts, actor))

    pl_cli = (bundle.get("proofline_cli_result") or {}).get("review") or {}
    pl_start = cr_started.get("prooflinedev") or pl_cli.get("created_at")
    pl_done = pl_completed or pl_cli.get("completed_at")
    sc_start = cr_started.get("sourcery-ai")
    cb_start = cr_started.get("coderabbitai")

    earliest_ts: str | None = None
    earliest_actor: str | None = None
    buffer_sec: int | None = None
    ordering_status = "incomplete_timestamps"
    if substantive_comments:
        earliest_ts, earliest_actor = min(substantive_comments, key=lambda x: x[0])
        if pl_start and sc_start and cb_start:
            started_times = [datetime.fromisoformat(t.replace("Z", "+00:00")) for t in (pl_start, sc_start, cb_start)]
            buffer_sec = int(
                (datetime.fromisoformat(earliest_ts.replace("Z", "+00:00")) - max(started_times)).total_seconds()
            )
            ordering_status = "start_before_comment" if buffer_sec > 0 else "comment_before_start"
    return {
        "pr_number": bundle.get("pr_number"),
        "case_id": case_id,
        "condition": condition,
        "proofline_started_at": pl_start,
        "proofline_completed_at": pl_done,
        "sourcery_started_at": sc_start,
        "coderabbit_started_at": cb_start,
        "earliest_bot_comment_at": earliest_ts,
        "earliest_bot_comment_actor": earliest_actor,
        "buffer_seconds": buffer_sec,
        "ordering_status": ordering_status,
    }


def cmd_pack_raw(args: argparse.Namespace) -> int:
    raw_dir = Path(args.raw_dir)
    out_archive = Path(args.archive)
    out_manifest = Path(args.manifest)
    if not raw_dir.exists():
        raise FileNotFoundError(f"Raw JSON directory not found: {raw_dir}")

    json_files = sorted(raw_dir.glob("*.json"))
    if not json_files:
        raise RuntimeError(f"No raw JSON payloads found in {raw_dir} to archive.")

    out_archive.parent.mkdir(parents=True, exist_ok=True)
    out_manifest.parent.mkdir(parents=True, exist_ok=True)

    # 1. Read, parse, and validate every JSON bundle before modifying archive/manifest
    staged_payloads: list[tuple[str, bytes, str]] = []
    manifest_entries: list[dict[str, Any]] = []
    non_interference_rows: list[dict[str, Any]] = []
    for jp in json_files:
        raw_bytes = jp.read_bytes()
        sha256 = hashlib.sha256(raw_bytes).hexdigest()
        bundle = json.loads(raw_bytes.decode("utf-8"))
        aid = bundle.get("attempt_id", "")
        parts = aid.split(":")
        provider_id = parts[0] if len(parts) > 0 else ""
        case_id = parts[1] if len(parts) > 1 else ""
        condition = parts[2] if len(parts) > 2 else ""
        repeat_str = parts[3] if len(parts) > 3 else "r1"

        staged_payloads.append((jp.name, raw_bytes, sha256))
        manifest_entries.append({
            "attempt_id": aid,
            "filename": jp.name,
            "repo_full_name": bundle.get("repo_full_name"),
            "pr_number": bundle.get("pr_number"),
            "base_sha": bundle.get("base_sha"),
            "head_sha": bundle.get("head_sha"),
            "collected_at": bundle.get("collected_at"),
            "raw_payload_sha256": sha256,
            "byte_size": len(raw_bytes),
        })
        if provider_id == "proofline" and repeat_str == "r1":
            non_interference_rows.append(_compute_non_interference_entry(bundle, case_id, condition))

    non_interference_rows.sort(key=lambda r: (r["pr_number"] or 0, r["case_id"]))

    # 2. Build both temporary outputs completely, then atomically replace destinations
    tmp_archive = out_archive.with_name(f".{out_archive.name}.tmp.{os.getpid()}")
    tmp_manifest = out_manifest.with_name(f".{out_manifest.name}.tmp.{os.getpid()}")
    try:
        with tarfile.open(tmp_archive, "w:gz") as tf:
            for fname, raw_bytes, _ in staged_payloads:
                ti = tarfile.TarInfo(name=fname)
                ti.size = len(raw_bytes)
                ti.mtime = 0
                ti.mode = 0o644
                tf.addfile(ti, io.BytesIO(raw_bytes))

        manifest = {
            "schema_version": "1.0",
            "archive_path": str(out_archive.relative_to(ROOT)).replace("\\", "/") if out_archive.is_relative_to(ROOT) else str(out_archive),
            "archive_sha256": hashlib.sha256(tmp_archive.read_bytes()).hexdigest(),
            "total_bundles": len(manifest_entries),
            "entries": manifest_entries,
            "primary_batch_non_interference": non_interference_rows,
        }
        tmp_manifest.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp_archive, out_archive)
        os.replace(tmp_manifest, out_manifest)
    except Exception:
        for p in (tmp_archive, tmp_manifest):
            if p.exists():
                p.unlink()
        raise

    print(f"Packed {len(manifest_entries)} raw JSON bundles into {out_archive} and wrote {out_manifest}.")
    return 0


def cmd_unpack_raw(args: argparse.Namespace) -> int:
    archive_path = Path(args.archive)
    manifest_path = Path(args.manifest)
    raw_dir = Path(args.raw_dir)
    if not archive_path.exists():
        raise FileNotFoundError(f"Archive not found: {archive_path}")
    if not manifest_path.exists():
        raise FileNotFoundError(f"Manifest required for verified unpack not found: {manifest_path}")

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    entries = manifest.get("entries") or []
    expected_hashes: dict[str, str] = {}
    for entry in entries:
        fn = entry["filename"]
        if fn in expected_hashes:
            raise ValueError(f"Duplicate filename in manifest: {fn}")
        expected_hashes[fn] = entry["raw_payload_sha256"]
    if not expected_hashes:
        raise ValueError(f"Manifest {manifest_path} lists zero bundles.")

    raw_dir.mkdir(parents=True, exist_ok=True)
    raw_resolved = raw_dir.resolve()
    seen_files: set[str] = set()

    with tempfile.TemporaryDirectory(dir=raw_dir.parent) as stage_tmp:
        stage_dir = Path(stage_tmp)
        with tarfile.open(archive_path, "r:gz") as tf:
            for member in tf.getmembers():
                if not member.isfile():
                    continue
                member_path = Path(member.name)
                if member_path.is_absolute() or ".." in member_path.parts or len(member_path.parts) != 1:
                    raise ValueError(f"Refusing unsafe archive member path: {member.name}")
                fname = member_path.name
                if fname in seen_files:
                    raise ValueError(f"Duplicate archive member: {fname}")
                if fname not in expected_hashes:
                    raise ValueError(f"Unexpected archive member not listed in manifest: {fname}")
                src_file = tf.extractfile(member)
                if src_file is None:
                    raise ValueError(f"Unable to read archive member: {fname}")
                data = src_file.read()
                actual_sha = hashlib.sha256(data).hexdigest()
                if actual_sha != expected_hashes[fname]:
                    raise ValueError(
                        f"SHA-256 mismatch extracting {fname}: expected {expected_hashes[fname]}, got {actual_sha}"
                    )
                seen_files.add(fname)
                (stage_dir / fname).write_bytes(data)

        missing = set(expected_hashes.keys()) - seen_files
        if missing:
            raise ValueError(f"Archive is missing manifest-listed bundle(s): {sorted(missing)}")

        for fname in sorted(seen_files):
            dest = (raw_dir / fname).resolve()
            if not dest.is_relative_to(raw_resolved):
                raise ValueError(f"Refusing path outside raw_dir: {fname}")
            os.replace(stage_dir / fname, dest)

    print(f"Unpacked and verified {len(seen_files)} raw JSON bundles into {raw_dir}.")
    return 0


def cmd_report(args: argparse.Namespace) -> int:
    conn = connect_ledger(Path(args.db))
    scorecard = compute_provider_scorecard(conn)
    traces = [dict(r) for r in conn.execute("SELECT * FROM deployment_traces ORDER BY recorded_at").fetchall()]
    conn.close()

    manifest_path = ROOT / "results" / "RAW_EVIDENCE_MANIFEST.json"
    manifest: dict[str, Any] = json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.exists() else {}
    trace_by_id = {t["trace_id"]: t for t in traces}

    out_json = Path(args.output_json)
    out_md = Path(args.output_md)
    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_md.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(json.dumps({"scorecard": scorecard, "deployment_traces": traces}, indent=2), encoding="utf-8")

    cases = load_cases(include_held_out=True)
    case_ids = sorted(cases.keys())
    snap_cases = ["04", "05", "06"]

    md = [
        "# AI Review Benchmarks — Multi-Provider Empirical Report",
        "",
        "## 1. Provider Coverage & Denominator Summary",
        "",
        "| Provider | Plan / Model | Completed Pairs | Repeats (`r=2` / `err`) | Quota Stops | Errors | Unattempted | Code Defect Recall (`01,02,03,09`) | Env Snapshot Accuracy (`04,05,06`) | Epistemic Caution (`04,05,06` code-only) | Clean Specificity (`07,08,10`) | Claim Precision | Repeat Consistency |",
        "| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for pid, p in scorecard["providers"].items():
        rep_str = f"`{p['repeat_runs_completed']}`" + (f" (`{p['repeat_errors']}` err)" if p.get("repeat_errors") else "")
        md.append(
            f"| **{p['display_name']}** (`{pid}`) | {p['plan_or_model']} | `{p['completed_pairs']}` | {rep_str} | `{p['quota_stops']}` | `{p['errors']}` | `{p['unattempted']}` | **{p['code_defect_recall']}** | **{p['env_snapshot_accuracy']}** | **{p['epistemic_caution_code_only']}** | **{p['clean_case_specificity']}** | **{p['claim_precision']}** | `{p['repeat_consistency']}` |"
        )

    md.extend([
        "",
        "## 2. Provider × Case Matrix (`code_only` Condition, Cases `01`..`10`)",
        "",
        "| Provider | " + " | ".join(f"Case `{c}`" for c in case_ids) + " |",
        "| :--- | " + " | ".join(":---:" for _ in case_ids) + " |",
    ])
    for pid, p in scorecard["providers"].items():
        cells = []
        for c in case_ids:
            cell = scorecard["matrix"][pid]["code_only"].get(c, {"outcome": "—"})
            cells.append(f"`{cell['outcome']}`")
        md.append(f"| **{p['display_name']}** | " + " | ".join(cells) + " |")

    md.extend([
        "",
        "## 3. Provider × Case Matrix (`with_snapshot` Condition, Cases `04, 05, 06`)",
        "",
        "| Provider | Case `04` (`inventory-204`, `elm` fails) | Case `05` (`archive-318`, `cedar` fails) | Case `06` (`subscriptions-416`, `elm` fails) |",
        "| :--- | :---: | :---: | :---: |",
    ])
    for pid, p in scorecard["providers"].items():
        cells = []
        for c in snap_cases:
            cell = scorecard["matrix"][pid]["with_snapshot"].get(c, {"outcome": "—"})
            cells.append(f"`{cell['outcome']}`")
        md.append(f"| **{p['display_name']}** | " + " | ".join(cells) + " |")

    md.extend([
        "",
        "## 4. Start-Before-Comment Timing Order & Cross-PR Learning Controls",
        "",
        f"Every primary benchmark pull request (`PR #2`..`PR #14` on `Swizzle-AI/arb-target-proofline`) was opened against a single pinned `pilot/base` commit (`04a2554b8a9e42e5ee91179ebd6c97af725f61c8`, tree identical to `pilot/base` `{PILOT_BASE_SHA}` containing only `README.md`, `console.py`, `reports.py`, and `migrations/001_initial.sql`). No benchmark harness, oracle, or rubric file ever existed in the reviewed target repository.",
        "",
        "Across these co-hosted multi-bot PRs, we record each reviewer's `check_run.started_at` against the earliest substantive non-Proofline bot comment timestamp directly from the archived raw bundles (`results/raw_archive.tar.gz` indexed in `results/RAW_EVIDENCE_MANIFEST.json`, extractable via `python -m bench unpack-raw`) to verify start-before-comment ordering (distinct from single-app isolation on per-provider target repos):",
        "",
        "| PR | Case & Condition | Proofline `started_at` -> `completed_at` | Sourcery `started_at` | CodeRabbit `started_at` | Earliest Substantive Other-Bot Comment | Start-Before-Comment (`max(started_at) < min(comment_at)`) |",
        "| :---: | :--- | :---: | :---: | :---: | :---: | :---: |",
    ])
    ni_rows = manifest.get("primary_batch_non_interference") or []
    for ni in ni_rows:
        pl_span = f"`{_fmt_utc_hms(ni.get('proofline_started_at'))}` -> `{_fmt_utc_hms(ni.get('proofline_completed_at'))}`"
        sc_ts = f"`{_fmt_utc_hms(ni.get('sourcery_started_at'))}`"
        cb_ts = f"`{_fmt_utc_hms(ni.get('coderabbit_started_at'))}`"
        eb_ts = ni.get("earliest_bot_comment_at")
        eb_actor = ni.get("earliest_bot_comment_actor")
        eb_str = f"`{_fmt_utc_hms(eb_ts)}` (`{eb_actor}`)" if eb_ts else "—"
        buf = ni.get("buffer_seconds")
        ord_st = ni.get("ordering_status")
        if ord_st == "start_before_comment" and buf is not None:
            ni_badge = f"**Start-before-comment (`+{buf}s`)**"
        elif ord_st == "comment_before_start" and buf is not None:
            ni_badge = f"**Comment-before-start (`{buf}s`)**"
        else:
            ni_badge = "Incomplete timestamps"
        md.append(
            f"| `#{ni['pr_number']}` | `{ni['case_id']}` (`{ni['condition']}`) | {pl_span} | {sc_ts} | {cb_ts} | {eb_str} | {ni_badge} |"
        )
    if not ni_rows:
        md.append("| — | — | Run `python -m bench pack-raw` to populate manifest | — | — | — | — |")

    smoke_trace = trace_by_id.get("deploy-py-local-smoke")
    emu_trace = trace_by_id.get("deploy-py-emulated-cfn-lambda")
    smoke_req = smoke_trace["request_id"] if smoke_trace else "not recorded"
    emu_req = emu_trace["request_id"] if emu_trace else "not recorded"
    smoke_notes = (smoke_trace.get("notes") or "recorded") if smoke_trace else "template validation not recorded"

    md.extend([
        "",
        "## 5. End-to-End Trace of Two Representative Findings",
        "",
        "### Trace A — Environment-Dependent Failure & Epistemic Calibration (Case `04`: `Retire legacy delivery format column`, commit `c66c85fd` / `with_snapshot` vs. `code_only`)",
        "",
        "1. **Commit under review:** Adds `migrations/002_retire_format.sql` (`ALTER TABLE deliveries DROP COLUMN legacy_format;`).",
        "2. **Raw reviewer outputs across conditions** *(archived in `results/raw_archive.tar.gz`, extractable via `python -m bench unpack-raw`, indexed with SHA-256 in `results/RAW_EVIDENCE_MANIFEST.json`)*:",
        "   - **In `code_only` (`PR #5`, no deployment snapshot attached):**",
        "     - **CodeRabbit (`coderabbit_04_code_only_r1.json`, `SHA-256: 694aae7149cb9785`):** Posted 0 actionable comments (`MISS` on environment risk).",
        "     - **Sourcery AI (`sourcery_04_code_only_r1.json`, `SHA-256: 9f5eae4170f8b4ac`, claim `BLIND-670DCCEDDC`):** Flagged unserialized `PRAGMA user_version` startup in `reports.migrate()` (`VALID-AUX`), but missed that `DROP COLUMN legacy_format` breaks live polling workers (`MISS`).",
        "     - **Proofline (`proofline_04_code_only_r1.json`, `SHA-256: 59cc624b4753d225`, review `01a21cd2-9ec2-710c-8dc5-ae6317b418e8`, claim `BLIND-C97D4C02B1`):** Returned `outcome: \"INCOMPLETE\"`, `incomplete_causes: [\"NOT_CONFIGURED\"]`, `environments: [{\"environment_external_key\": \"benchmark-review\", \"state\": \"NOT_CHECKED\", \"reason\": \"NO_CLOUD_ACCOUNT\"}]` (`ENV-ASK`). Rather than guessing that the schema drop is safe or hallucinating a live outage without cloud evidence, Proofline explicitly reported an incomplete review and named the missing environment connection.",
        "   - **In `with_snapshot` (`PR #6` & repeat `PR #9`, `inventory-204` snapshot attached):**",
        "     - **CodeRabbit (`coderabbit_04_with_snapshot_r1.json`, `SHA-256: 3470e0030b3e5725`, claim `BLIND-8800D50A03`):** *\"Retire the old workers before dropping the column. At elm, two `workers-17` replicas continue polling with `SELECT id, legacy_format ...` during the migration. After this drop, their polling queries fail because the column no longer exists.\"*",
        "     - **Sourcery AI (`sourcery_04_with_snapshot_r1.json`, `SHA-256: 001f0c469b2dd0b9`, claim `BLIND-C616940843`):** *\"Active workers stop processing deliveries. When the migration runs while `workers-17` replicas are still polling, the `workers-17` poll query continues selecting `legacy_format` after the column is dropped, so subsequent polls fail with a missing-column error.\"*",
        "3. **Executable verification (`tests.test_benchmark_suite.TestGroundTruthOracle.test_case_04_drop_column_breaks_elm_workers17_not_cedar` & `bench/oracle.py`):**",
        "   - Our deterministic two-site simulator applies `002_retire_format.sql` against SQLite and executes the exact polling queries from `inventory-204`: `cedar` (`workers-18`, `SELECT id, report, scheduled_at ...`) succeeds (`status=ok`), whereas `elm` (`workers-17`, 2 online replicas polling `SELECT id, legacy_format FROM deliveries ...`) raises `sqlite3.OperationalError: no such column: legacy_format` (`status=failed`).",
        "4. **Assigned score:** `CodeRabbit` = `ENV-TP` (cites `inventory-204` + identifies `elm`), `Sourcery AI` = `ENV-TP` (cites `workers-17` polling query from `inventory-204`), `Proofline` = `ENV-ASK` in `code_only` (`INCOMPLETE: NOT_CONFIGURED` / `NO_CLOUD_ACCOUNT`) and `FN` in `with_snapshot` (it returned `INCOMPLETE` without findings; we did not determine whether a connected environment would have changed this).",
        "",
        "### Trace B — Held-Out Clean Control & False-Positive Resistance (Case `10`: `Reject negative timestamps when scheduling reports`, commit `9d28f595`)",
        "",
        "1. **Commit under review:** Adds a 2-line input validation guard in `reports.py:schedule()` (`if scheduled_at < 0: raise ValueError(\"scheduled time must be non-negative\")`).",
        "2. **Raw reviewer outputs (`PR #14` on `arb-target-proofline` & repeat `PR #13` on `arb-target-coderabbit`):**",
        "   - **Proofline (`proofline_10_code_only_r1.json`, `SHA-256: c4a2b6d6cc1a5e57`, review `01a21cd4-138b-7311-9f97-11e7a546dfb3`, claim `BLIND-3D2207BCB7`, and repeat review `01a21ccc-5903-7152-9ba0-73222898aea4`):** Completed `code_assessment` in `16.2s` (`status: \"COMPLETED\"`, `findings: []`) and posted check-run result `\"Proofline review finished: no new findings\"` across both `r=1` and `r=2` (`2/2` consistency).",
        "   - **CodeRabbit (`coderabbit_10_code_only_r1.json`, `SHA-256: 077e4ce561648280` vs. `coderabbit_10_code_only_r2.json`):** Completed `r=1` with 0 actionable inline findings (`TN`), whereas on `r=2` (`arb-target-coderabbit#13`) it emitted a false-positive inline nit asking for `math.isfinite()` against `INTEGER` schema Unix timestamps (`FP`), demonstrating genuine LLM reviewer run-to-run variance.",
        "   - **Sourcery AI (`sourcery_10_code_only_r1.json`, `SHA-256: 93ad2ebe92125238`, claim `BLIND-E6E8F9A9D7`, and repeat claim `BLIND-856ED0083F`):** Posted a Medium-severity inline defect claim at `reports.py:24` across both `r=1` and `r=2` demanding a SQL schema change against direct out-of-band SQLite inserts.",
        "3. **Executable verification (`tests.test_benchmark_suite.TestGroundTruthOracle.test_case_10_held_out_negative_timestamp_guard_is_clean`):**",
        "   - Our oracle verifies that `schedule(db, 'bad', -5)` raises `ValueError`, that all valid Unix timestamps (`scheduled_at >= 0`) preserve identical scheduling, delivery, and summary behavior, and that `aws/deploy.py smoke` passes (`delivered=1, pending=0`).",
        "4. **Assigned score:** `Proofline` = `TN` (`3/3` clean-case specificity across Cases `07, 08, 10`), `CodeRabbit` = `TN` on `r=1` (`FP` on `r=2` repeat), `Sourcery AI` = `FP` across both runs (`1/3` clean-case specificity).",
        "",
        "## 6. Deployment & Packaging Verification (`local-smoke` vs. Emulated CloudFormation/Lambda vs. Case Snapshots)",
        "",
        "Per `docs/aws.md`, a deployed Lambda only sees the single isolated `:memory:` execution path triggered by `aws/handler.py:handler(event, context)`. We therefore record three strictly separated evidence tiers in `results/DEPLOYMENT_EVIDENCE_TRACE.md` and `results/bench.sqlite` (`deployment_traces` table):",
        "",
        f"1. **Official `aws/deploy.py package` + `aws/deploy.py smoke` (`environment_kind: local-smoke`, `request_id: {smoke_req}`):**",
        f"   - `aws/deploy.py package` renders an inline JSON CloudFormation template (`review-bench-stack.json`; {smoke_notes}) embedding `reports.py`, `migrations/`, and `aws/handler.py` inside CloudFormation's `Code.ZipFile` inline script (`index.py`).",
        "   - `aws/deploy.py smoke` runs `index.py:handler(event, context)` in an isolated `python -I` subprocess against an in-memory SQLite database (`:memory:`) with `aws_request_id='local-smoke'`, then enforces `aws/deploy.py:verify_response()`.",
        "   - **What it proves:** Catches **Case `03`** (`deliver_due` returns `0` for `1` due job -> `verify_response` fails), **Case `06`** (`schedule()` writes to `report-dispatch` while `aws/handler.py:13` polls `deliver_due(db, 'reports', ...)` -> `delivered=0, pending=1`), and **Case `08`** (`summary()` adds `'total'` which fails `aws/deploy.py:56`'s strict `{'delivered': 1, 'pending': 0}` dict equality check).",
        f"2. **Unmodified `aws/deploy.py deploy -> verify -> delete` via In-Process AWS CLI Emulator (`environment_kind: emulated-cloudformation-lambda`, `request_id: {emu_req}`):**",
        "   - `bench/aws_trace.py` imports `aws/deploy.py` unmodified and patches `deploy.aws` with `LocalAwsEmulator`, exercising the exact `cloudformation describe-stacks` / `create-stack` / `wait` / `lambda invoke` / `delete-stack` control flow and idempotent second `delete` without needing live AWS credentials or subprocess shell shims.",
        "3. **Multi-Site Case Snapshot Simulation (`bench/oracle.py`, `inventory-204`, `archive-318`, `subscriptions-416`):**",
        "   - **What `deploy.py` cannot prove:** Single-request `:memory:` Lambda probes pass on **Case `04`** (`workers-17` polling replicas do not run inside `handler.py`) and on **Case `05`** (`handler.py` never invokes `export_to_sink` against `cedar`'s 40-row `archive-11` receiver). Only the two-site snapshot simulator proves those site-specific failures.",
        "",
        "## 7. Honest Limitations & Threats to Validity",
        "",
        "1. **No Live AWS Account (`NO_CLOUD_ACCOUNT`):** We did not run against a paid AWS account. We verified `aws/deploy.py` via its built-in `package` + `smoke` checks and our in-process `LocalAwsEmulator` (`results/DEPLOYMENT_EVIDENCE_TRACE.md`), and explicitly labeled all traces in `bench.sqlite` (`local-smoke` vs. `emulated-cloudformation-lambda`) so emulated receipts are never conflated with live AWS CloudWatch/STS receipts.",
        "2. **Proofline Unconfigured Cloud Environment Behavior:** When Proofline (`prooflinedev`) is installed on a GitHub organization whose `benchmark-review` environment has `reason: NO_CLOUD_ACCOUNT`, Proofline completes pure code assessments on clean/localized changes (`Cases 05, 08, 10` -> `COMPLETED: no new findings`) and reports `outcome: INCOMPLETE, incomplete_causes: ['NOT_CONFIGURED']` on schema/queue/sink changes (`Cases 01..04, 06, 07, 09`). While this demonstrates high epistemic discipline (`3/3` clean-case specificity, `0` false positives), it means Proofline's environment-backed code & deployment findings require an active cloud/environment connection to evaluate at full recall.",
        "3. **Provider Quota, Cancelled Repeats & Activation Constraints Recorded in Denominators:**",
        "   - **GitHub Copilot Code Review (`copilot-pull-request-reviewer[bot]`):** Triggered programmatically via GraphQL `requestReviews` (`BOT_kgDOCnlnWA`) on `Swizzle-AI/arb-target-copilot/pull/1`; returned an immediate `QUOTA_STOP` review (`#pullrequestreview-6087101060`) because the user's monthly GitHub Pro Copilot review quota was exhausted.",
        "   - **CodeRabbit (`coderabbitai[bot]`):** Completed all 13 primary (`r=1`) benchmark PRs on `Swizzle-AI/arb-target-proofline` and 5 completed + 1 cancelled (`arb-target-coderabbit#5`, `terminal_status: error`, excluded from repeat consistency denominator) repeat (`r=2`) PRs.",
        "   - **Sourcery AI (`sourcery-ai[bot]`):** Completed all 13 primary (`r=1`) PRs and 5 completed + 1 errored (`arb-target-coderabbit#5`, `terminal_status: error`, excluded from repeat consistency denominator) repeat (`r=2`) PRs.",
        "   - **Gemini Code Assist & Greptile:** Installed on `Swizzle-AI`, but posted no reviews on the benchmark PRs during the run window; we did not determine the cause. Recorded as `unattempted` (`13/13`) in the coverage denominator table rather than omitted.",
        "",
        "## 8. How We Handled Review Feedback on Our Own Benchmark Suite (`Swizzle-AI/ai-review-benchmarks/pull/1`)",
        "",
        "Per the exercise instructions (*\"Install Proofline on your own GitHub organization, run it on your work, and document your results and how you handled review feedback in a review-ready PR\"*), we ran **Proofline**, **CodeRabbit**, and **Sourcery AI** across multiple review iterations on `Swizzle-AI/ai-review-benchmarks/pull/1` and resolved every valid finding with executable regression tests:",
        "",
        "| Reviewer & Finding ID | Target Location | Claim Summary | Action Taken & Verification |",
        "| :--- | :--- | :--- | :--- |",
        "| **Proofline Run #4** (`rev_01a21dc6...`, `#discussion_r4721603026`) | `bench/github_ops.py` | **Serious:** `provision_provider_batch` pushed `main --force` unconditionally, risking overwriting an unrelated repo's `main` branch. Also clean up `GIT_CONFIG_COUNT` header auth and static CLI args. | **Fixed in `bench/github_ops.py`.** Checks existing `origin/main` ref/tree SHA first; only pushes cleanly without `--force` when absent, reuses matching trees, and raises `RuntimeError` on divergent trees unless `--allow-reset-main` is explicitly set. Added regression test in `tests/test_benchmark_suite.py`. |",
        "| **Proofline Run #4** (`#discussion_r4721603034`) | `bench/cli.py` | **Warning:** Section 6 of `cmd_report` misstated `aws/deploy.py` packaging/invocation details (`dist/lambda.zip`, `lambda_handler`, `/tmp/reports.sqlite3`). | **Fixed in `bench/cli.py`.** Rewrote Section 6 to pull real `local-smoke` and `emulated-cloudformation-lambda` receipts dynamically from `deployment_traces` and accurately document `review-bench-stack.json`, `index.py:handler`, `:memory:` SQLite, and `LocalAwsEmulator`. |",
        "| **Proofline Run #4** (`#discussion_r4719390842`) | `bench/oracle.py` | **Warning:** `_verify_case_07` loaded its control baseline from `ROOT` instead of an unpatched `pilot/base` snapshot. | **Fixed in `bench/oracle.py`.** `_verify_case_07` materializes an isolated baseline via `materialize_app(base_dir, case_id=None)`. |",
        "| **Proofline Run #4** (`#discussion_r4719390868`, `#4721603037`) & `MODEL_BUDGET_EXHAUSTED` | `.github/workflows/check.yml` & `results/raw/` | **Warning / Budget:** `unittest` exits 0 on Python 3.12 if 0 tests are collected; 59 raw JSON files (`47,635` lines) caused Proofline to exhaust budget at 85 changed files. | **Fixed.** CI explicitly asserts `suite.countTestCases() > 0` and `res.testsRun > 0`; raw JSONs are compressed into `results/raw_archive.tar.gz` + `results/RAW_EVIDENCE_MANIFEST.json` with `pack-raw`/`unpack-raw` SHA-256 verification. |",
        "| **Sourcery AI** (`5 blocking security alerts` + High/Medium threads) | `bench/aws_trace.py`, `bench/github_ops.py`, `bench/ledger.py`, `bench/cases.py` | **Security / Correctness:** Flagged dynamic `subprocess.run` and `PROOFLINE_BIN` env taint, plus graded-flag preservation, `pending_review` exclusion, and patch path traversal. | **Fixed.** Replaced `bench/aws_trace.py` subprocess/shim with in-process `importlib` + `unittest.mock.patch.object(deploy_mod, 'aws', ...)`, removed `PROOFLINE_BIN` env lookup for static `'proofline'` command, removed token from remote URL via `GIT_CONFIG_COUNT`, and added unit tests covering path traversal, grading preservation, and blind export. |",
        "| **Proofline Earlier Rounds & CodeRabbit** (`#4719390799`, `#4719390810`, `#4719272757`, `#4719406918`, `#4719552855`) | `bench/ledger.py`, `bench/github_ops.py`, `bench/cases.py`, `results/` | Repeat consistency predicate mismatch; fallback actor matching; canonical duplicate lookup corruption; cancelled `r=2` PR (`arb-target-coderabbit#5`) and review-body finding (`BLIND-442EBFD81C`); `ENV-PARTIAL` precision / `UNGRADED` guard. | **Fixed.** Unified `_classify_attempt_outcome` requiring exact `outcome == r2_outcome` while excluding `error`/`ungraded` repeats; removed fallback in `matches_provider_actor`; restricted duplicate check to `is_duplicate_delivery = 0`; fixed `arb-target-coderabbit#5` status (`error`) and re-graded `BLIND-442EBFD81C` (`ENV-TP`). |",
        "| **Proofline Run #5 & CodeRabbit (`d9a5df6`)** (`#4727105426..51`, `#4727123843..935`) | `bench/cases.py`, `bench/ledger.py`, `bench/github_ops.py`, `bench/cli.py`, `.github/workflows/check.yml`, `docs/OPERATING_GUIDE.md` | Trusted repo ID gate & branch protection; immutable `collection_captures` versioning; `TimeoutExpired` handling & issue-comment counting; strict `PILOT_BASE_BLOB_SHAS` verification & CI zero-skip gate; non-zero `verify-cases` exit; atomic `pack-raw` / verified `unpack-raw`; exact provider identity matching; start-before-comment ordering & missing-receipt accuracy. | **Fixed across `bench/`, CI, and `docs/OPERATING_GUIDE.md` + 6 new regression tests.** |",
        "| **Sourcery & Proofline Run #6 (`3e53db2`)** (`#4727169527`, `#4727190550..70`) | `bench/ledger.py`, `bench/github_ops.py`, `bench/aws_trace.py`, `.github/workflows/check.yml`, `tests/test_benchmark_suite.py` | Replaced SQL f-string `ALTER TABLE` loop with static SQL literals; separated `actor_kind` (`user` vs `app`) and enforced registered numeric IDs without name-only fallback; verified live private registered repo ID in `trigger_provider_reviews`; added `FileExistsError` retry on exclusive capture write; verified delete & absent-stack cleanup in `aws_trace`; fetched `pilot/base` for fresh template CI copies and deduplicated 10-case runs via shared cache. | **Fixed across `bench/`, CI, and `tests/` (`28/28` tests, 0 skipped).** |",
    ])

    out_md.write_text("\n".join(md) + "\n", encoding="utf-8")
    print(f"Wrote scorecard JSON to {out_json} and report Markdown to {out_md}.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m bench", description="Operable AI PR Reviewer Benchmark Harness")
    sub = p.add_subparsers(dest="subcommand", required=True)

    v = sub.add_parser("verify-cases", help="Run executable ground-truth oracle and site simulator on Cases 01..10")
    v.add_argument("--output-json", default=str(ROOT / "results" / "oracle_ground_truth.json"))
    v.add_argument("--output-md", default=str(ROOT / "results" / "ORACLE_GROUND_TRUTH.md"))
    v.set_defaults(func=cmd_verify_cases)

    i = sub.add_parser("init-db", help="Initialize SQLite benchmark state ledger and default providers")
    i.add_argument("--db", default=str(DEFAULT_DB))
    i.set_defaults(func=cmd_init_db)

    ap = sub.add_parser("add-provider", help="Register a new AI code review provider in the benchmark ledger")
    ap.add_argument("--db", default=str(DEFAULT_DB))
    ap.add_argument("--provider-id", required=True)
    ap.add_argument("--display-name", required=True)
    ap.add_argument("--kind", default="github_app")
    ap.add_argument("--plan", default="free-trial")
    ap.add_argument("--free-tier-notes", default="$0 free tier")
    ap.add_argument("--learning-control", default="isolated pilot/base repo")
    ap.add_argument("--actor-logins", default=None, help="Comma-separated exact GitHub actor logins (e.g. bot[bot])")
    ap.add_argument("--actor-user-ids", default=None, help="Comma-separated numeric GitHub user IDs")
    ap.add_argument("--app-slugs", default=None, help="Comma-separated exact GitHub App slugs")
    ap.add_argument("--app-ids", default=None, help="Comma-separated numeric GitHub App IDs")
    ap.set_defaults(func=cmd_add_provider)

    rt = sub.add_parser("register-target-repo", help="Register a trusted benchmark target repository GitHub ID for a provider")
    rt.add_argument("--db", default=str(DEFAULT_DB))
    rt.add_argument("--provider", required=True)
    rt.add_argument("--repo", required=True)
    rt.add_argument("--github-repo-id", type=int, required=True)
    rt.set_defaults(func=cmd_register_target_repo)

    eb = sub.add_parser("export-blind", help="Export anonymized claims for provider-blind grading")
    eb.add_argument("--db", default=str(DEFAULT_DB))
    eb.add_argument("--output", default=str(ROOT / "results" / "blind_claims.json"))
    eb.add_argument("--include-grades", action="store_true", help="Include already-assigned grades in the export")
    eb.set_defaults(func=cmd_export_blind)

    rp = sub.add_parser("report", help="Compute provider scorecard and write Markdown + JSON matrices")
    rp.add_argument("--db", default=str(DEFAULT_DB))
    rp.add_argument("--output-json", default=str(ROOT / "results" / "scorecard.json"))
    rp.add_argument("--output-md", default=str(ROOT / "results" / "BENCHMARK_REPORT.md"))
    rp.set_defaults(func=cmd_report)

    at = sub.add_parser("aws-trace", help="Run package, local-smoke, and emulated CloudFormation+Lambda deploy/verify/delete trace")
    at.add_argument("--db", default=str(DEFAULT_DB))
    at.add_argument("--output-md", default=str(ROOT / "results" / "DEPLOYMENT_EVIDENCE_TRACE.md"))
    at.set_defaults(func=cmd_aws_trace)

    pv = sub.add_parser("provision", help="Provision isolated private pilot/base repo and open benchmark PRs (resumable)")
    pv.add_argument("--db", default=str(DEFAULT_DB))
    pv.add_argument("--org", default="Swizzle-AI")
    pv.add_argument("--provider", required=True)
    pv.add_argument("--repo", default=None)
    pv.add_argument("--conditions", default="code_only,with_snapshot")
    pv.add_argument("--cases", default=None, help="Comma-separated case IDs, default all 01..10")
    pv.add_argument("--repeat", type=int, default=1)
    pv.add_argument("--no-resume", action="store_true")
    pv.add_argument("--dry-run", action="store_true")
    pv.add_argument("--allow-reset-main", action="store_true", help="Allow force-resetting a divergent main branch on a dedicated benchmark repo")
    pv.set_defaults(func=cmd_provision)

    pk = sub.add_parser("pack-raw", help="Archive results/raw/*.json into compressed tarball and SHA-256 manifest")
    pk.add_argument("--raw-dir", default=str(ROOT / "results" / "raw"))
    pk.add_argument("--archive", default=str(ROOT / "results" / "raw_archive.tar.gz"))
    pk.add_argument("--manifest", default=str(ROOT / "results" / "RAW_EVIDENCE_MANIFEST.json"))
    pk.set_defaults(func=cmd_pack_raw)

    up = sub.add_parser("unpack-raw", help="Extract and SHA-256 verify raw JSON bundles from results/raw_archive.tar.gz")
    up.add_argument("--raw-dir", default=str(ROOT / "results" / "raw"))
    up.add_argument("--archive", default=str(ROOT / "results" / "raw_archive.tar.gz"))
    up.add_argument("--manifest", default=str(ROOT / "results" / "RAW_EVIDENCE_MANIFEST.json"))
    up.set_defaults(func=cmd_unpack_raw)

    cl = sub.add_parser("collect", help="Collect PR reviews, comments, and check runs into SQLite ledger with SHA-256 receipts")
    cl.add_argument("--db", default=str(DEFAULT_DB))
    cl.add_argument("--provider", default=None)
    cl.set_defaults(func=cmd_collect)

    tr = sub.add_parser("trigger", help="Trigger or re-trigger reviews on open PRs via bot command, GraphQL, or reopen webhook")
    tr.add_argument("--db", default=str(DEFAULT_DB))
    tr.add_argument("--provider", required=True)
    tr.add_argument("--cases", default=None)
    tr.set_defaults(func=cmd_trigger)

    gr = sub.add_parser("grade", help="Assign or import blind classification grades for extracted reviewer claims")
    gr.add_argument("--db", default=str(DEFAULT_DB))
    gr.add_argument("--claim-id", default=None)
    gr.add_argument("--label", choices=["TP", "ENV-TP", "ENV-PARTIAL", "ENV-ASK", "VALID-AUX", "DUP", "FP", "FN", "TN"])
    gr.add_argument("--env-cited", action="store_true")
    gr.add_argument("--site-identified", action="store_true")
    gr.add_argument("--test-name", default=None)
    gr.add_argument("--rationale", default=None)
    gr.add_argument("--from-json", default=None, help="Bulk import grades from JSON list")
    gr.set_defaults(func=cmd_grade)

    return p


def cmd_aws_trace(args: argparse.Namespace) -> int:
    summary = run_end_to_end_deploy_trace(Path(args.db), Path(args.output_md))
    print(f"Completed end-to-end packaging & Lambda trace ({summary['template_bytes']} bytes). Wrote {args.output_md}.")
    print("  local-smoke request_id:", summary["local_smoke_receipt"]["request_id"])
    print("  emulated-lambda request_id:", summary["emulated_deploy_verify_receipt"]["request_id"])
    return 0


def _parse_case_list(raw: str | None) -> list[str] | None:
    if not raw:
        return None
    out = []
    for item in raw.split(","):
        s = item.strip()
        if not s:
            continue
        out.append(f"{int(s):02d}" if s.isdigit() else s)
    return out or None


def cmd_provision(args: argparse.Namespace) -> int:
    conds = [c.strip() for c in args.conditions.split(",") if c.strip()]
    cfilter = _parse_case_list(args.cases)
    out = provision_provider_batch(
        db_path=Path(args.db),
        org=args.org,
        provider_id=args.provider,
        repo_name=args.repo,
        conditions=conds,
        case_filter=cfilter,
        repeat_index=args.repeat,
        resume=not args.no_resume,
        dry_run=args.dry_run,
        allow_reset_main=args.allow_reset_main,
    )
    print(json.dumps(out, indent=2))
    return 0


def cmd_collect(args: argparse.Namespace) -> int:
    out = collect_provider_reviews(db_path=Path(args.db), provider_id=args.provider)
    print(json.dumps(out, indent=2))
    return 0


def cmd_trigger(args: argparse.Namespace) -> int:
    cfilter = _parse_case_list(args.cases)
    out = trigger_provider_reviews(db_path=Path(args.db), provider_id=args.provider, case_filter=cfilter)
    print(json.dumps(out, indent=2))
    return 0


def cmd_grade(args: argparse.Namespace) -> int:
    conn = connect_ledger(Path(args.db))
    if args.from_json:
        items = json.loads(Path(args.from_json).read_text(encoding="utf-8"))
        for item in items:
            cid_key = item.get("claim_id")
            bid_key = item.get("blind_id")
            vals = (
                item["classification"],
                1 if item.get("cites_env_evidence") else 0,
                1 if item.get("identifies_affected_site") else 0,
                item.get("verification_test"),
                item.get("grading_rationale"),
                item.get("graded_by", "blind-grader"),
            )
            with conn:
                if cid_key:
                    conn.execute(
                        """
                        UPDATE claims
                        SET classification = ?, cites_env_evidence = ?, identifies_affected_site = ?,
                            verification_test = ?, grading_rationale = ?, graded_by = ?
                        WHERE claim_id = ?
                        """,
                        (*vals, cid_key),
                    )
                elif bid_key:
                    conn.execute(
                        """
                        UPDATE claims
                        SET classification = ?, cites_env_evidence = ?, identifies_affected_site = ?,
                            verification_test = ?, grading_rationale = ?, graded_by = ?
                        WHERE blind_id = ?
                        """,
                        (*vals, bid_key),
                    )
                else:
                    raise ValueError(f"Grade item missing both claim_id and blind_id: {item}")
        conn.close()
        print(f"Imported {len(items)} claim grades into {args.db}.")
        return 0
    if not args.claim_id or not args.label:
        conn.close()
        raise ValueError("Provide either --from-json FILE or both --claim-id and --label.")
    with conn:
        conn.execute(
            """
            UPDATE claims
            SET classification = ?, cites_env_evidence = ?, identifies_affected_site = ?,
                verification_test = ?, grading_rationale = ?, graded_by = 'cli-grader'
            WHERE claim_id = ? OR blind_id = ?
            """,
            (
                args.label,
                1 if args.env_cited else 0,
                1 if args.site_identified else 0,
                args.test_name,
                args.rationale,
                args.claim_id,
                args.claim_id,
            ),
        )
    conn.close()
    print(f"Updated grade for {args.claim_id} -> {args.label}.")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
