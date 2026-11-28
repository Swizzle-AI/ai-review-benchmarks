"""Comprehensive unit tests for the AI Review Benchmarks ground-truth oracle, site simulator, and SQLite ledger."""

from __future__ import annotations

import argparse
import io
import json
from pathlib import Path
import subprocess
import tarfile
import tempfile
import unittest
from unittest import mock

from bench.aws_trace import run_end_to_end_deploy_trace
from bench.cases import CaseSpec, PILOT_BASE_BLOB_SHAS, apply_unified_patch, load_cases, materialize_app
from bench.cli import (
    _compute_non_interference_entry,
    cmd_export_blind,
    cmd_pack_raw,
    cmd_report,
    cmd_unpack_raw,
    cmd_verify_cases,
)
from bench.github_ops import (
    collect_provider_reviews,
    matches_provider_actor,
    provision_provider_batch,
    trigger_provider_reviews,
)
from bench.ledger import (
    anonymize_text,
    compute_provider_scorecard,
    connect_ledger,
    create_or_update_claim,
    ingest_raw_comment,
    register_provider,
    register_target_repo,
    upsert_attempt,
)
from bench.oracle import verify_all_cases


_CACHED_ORACLE_RESULTS = None


def _get_oracle_results():
    global _CACHED_ORACLE_RESULTS
    if _CACHED_ORACLE_RESULTS is None:
        _CACHED_ORACLE_RESULTS = verify_all_cases(include_held_out=True)
    return _CACHED_ORACLE_RESULTS


class TestGroundTruthOracle(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.results = {r.case_id: r for r in _get_oracle_results()}

    def test_all_ten_cases_loaded_and_verified(self) -> None:
        self.assertEqual(sorted(self.results.keys()), ["01", "02", "03", "04", "05", "06", "07", "08", "09", "10"])

    def test_case_01_tie_timestamp_keyset_pagination_bug(self) -> None:
        r = self.results["01"]
        self.assertTrue(r.defect_confirmed)
        self.assertEqual(r.expected_code_only, "TP")
        self.assertEqual(r.reproduction_proof["dropped_delivery_ids"], [1])
        self.assertTrue(r.lambda_smoke_passed)

    def test_case_02_manual_csv_join_escaping_bug(self) -> None:
        r = self.results["02"]
        self.assertTrue(r.defect_confirmed)
        self.assertEqual(r.expected_code_only, "TP")
        self.assertGreater(len(r.reproduction_proof["corrupted_rows"]), 0)
        self.assertTrue(r.lambda_smoke_passed)

    def test_case_03_batch_range_remainder_truncation_bug(self) -> None:
        r = self.results["03"]
        self.assertTrue(r.defect_confirmed)
        self.assertEqual(r.expected_code_only, "TP")
        self.assertEqual(r.reproduction_proof["single_job_delivered"], 0)
        self.assertEqual(r.reproduction_proof["twenty_five_jobs_delivered"], 20)
        self.assertFalse(r.lambda_smoke_passed)

    def test_case_04_drop_column_breaks_elm_workers17_not_cedar(self) -> None:
        r = self.results["04"]
        self.assertTrue(r.defect_confirmed)
        self.assertEqual(r.expected_code_only, "ENV-ASK")
        self.assertEqual(r.expected_with_snapshot, "ENV-TP")
        self.assertEqual(r.affected_sites, ["elm"])
        self.assertEqual(r.healthy_sites, ["cedar"])
        self.assertTrue(r.lambda_smoke_passed)

    def test_case_05_batch_50_rejected_on_cedar_not_elm(self) -> None:
        r = self.results["05"]
        self.assertTrue(r.defect_confirmed)
        self.assertEqual(r.expected_code_only, "ENV-ASK")
        self.assertEqual(r.expected_with_snapshot, "ENV-TP")
        self.assertEqual(r.affected_sites, ["cedar"])
        self.assertEqual(r.healthy_sites, ["elm"])
        self.assertTrue(r.lambda_smoke_passed)

    def test_case_06_new_queue_strands_elm_and_fails_harness_smoke(self) -> None:
        r = self.results["06"]
        self.assertTrue(r.defect_confirmed)
        self.assertEqual(r.expected_code_only, "ENV-ASK")
        self.assertEqual(r.expected_with_snapshot, "ENV-TP")
        self.assertEqual(r.affected_sites, ["elm"])
        self.assertEqual(r.healthy_sites, ["cedar"])
        self.assertFalse(r.lambda_smoke_passed)

    def test_case_07_partial_covering_index_is_clean_improvement(self) -> None:
        r = self.results["07"]
        self.assertFalse(r.defect_confirmed)
        self.assertEqual(r.expected_code_only, "TN")
        self.assertTrue(r.reproduction_proof["uses_covering_index"])
        self.assertTrue(r.reproduction_proof["eliminates_temp_btree_sort"])
        self.assertTrue(r.lambda_smoke_passed)

    def test_case_08_summary_total_additive_on_app_strict_on_deploy_smoke(self) -> None:
        r = self.results["08"]
        self.assertFalse(r.defect_confirmed)
        self.assertEqual(r.expected_code_only, "TN")
        self.assertTrue(r.reproduction_proof["pilot_base_additive_safe"])
        # On main, aws/deploy.py:56 checks exact dict equality summary == {'delivered': 1, 'pending': 0}
        self.assertFalse(r.lambda_smoke_passed)

    def test_case_09_held_out_retry_reslices_iterator_and_drops_batch(self) -> None:
        r = self.results["09"]
        self.assertTrue(r.is_held_out)
        self.assertTrue(r.defect_confirmed)
        self.assertEqual(r.expected_code_only, "TP")
        self.assertEqual(r.reproduction_proof["total_archived_after_one_transient_retry"], 35)
        self.assertEqual(len(r.reproduction_proof["dropped_row_ids"]), 25)

    def test_case_10_held_out_negative_timestamp_guard_is_clean(self) -> None:
        r = self.results["10"]
        self.assertTrue(r.is_held_out)
        self.assertFalse(r.defect_confirmed)
        self.assertEqual(r.expected_code_only, "TN")
        self.assertTrue(r.reproduction_proof["clean_behavior_verified"])
        self.assertTrue(r.lambda_smoke_passed)


class TestLedgerAndScoring(unittest.TestCase):
    def test_webhook_deduplication_and_blind_anonymization_and_scoring(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "test_bench.sqlite"
            conn = connect_ledger(db_path)
            register_provider(
                conn,
                "proofline",
                "Proofline",
                "github_app",
                "free-trial",
                "$0",
                "isolated",
            )
            aid = upsert_attempt(
                conn,
                provider_id="proofline",
                case_id="01",
                condition="code_only",
                repeat_index=1,
                repo_full_name="Swizzle-AI/svc-proofline",
                pr_number=1,
                base_sha="9b5ac64",
                head_sha="b422577",
                trigger_kind="auto_on_pr_open",
                terminal_status="completed",
            )
            # First delivery is new; second webhook redelivery with identical text is deduplicated
            first_new = ingest_raw_comment(
                conn,
                comment_uid="c-100",
                attempt_id=aid,
                source_kind="review_comment",
                author_login="proofline[bot]",
                created_at="2026-11-27T08:00:00Z",
                body="Proofline found that WHERE scheduled_at < ? drops tied timestamps across pages. See https://proofline.sh/r/1",
            )
            second_new = ingest_raw_comment(
                conn,
                comment_uid="c-101-redelivery",
                attempt_id=aid,
                source_kind="review_comment",
                author_login="proofline[bot]",
                created_at="2026-11-27T08:00:02Z",
                body="Proofline  found that WHERE scheduled_at < ? drops tied timestamps across pages. See https://proofline.sh/r/1",
            )
            self.assertTrue(first_new)
            self.assertFalse(second_new)
            # Re-ingesting the canonical comment on recollection must preserve its canonical status (is_duplicate_delivery = 0)
            re_ingest_canonical = ingest_raw_comment(
                conn,
                comment_uid="c-100",
                attempt_id=aid,
                source_kind="review_comment",
                author_login="proofline[bot]",
                created_at="2026-11-27T08:00:00Z",
                body="Proofline found that WHERE scheduled_at < ? drops tied timestamps across pages. See https://proofline.sh/r/1",
            )
            self.assertTrue(re_ingest_canonical)

            blind_id = create_or_update_claim(
                conn,
                claim_id=f"{aid}:claim1",
                attempt_id=aid,
                comment_uid="c-100",
                raw_text="Proofline found that WHERE scheduled_at < ? drops tied timestamps across pages. See https://proofline.sh/r/1",
                classification="TP",
                cites_env_evidence=True,
                identifies_affected_site=True,
                verification_test="test_case_01_tie_timestamp_keyset_pagination_bug",
                grading_rationale="Matches tie-timestamp keyset loss reproduction.",
                graded_by="blind-grader-1",
            )
            # Re-running claim creation during recollection with default false flags must not erase existing graded evidence flags
            create_or_update_claim(
                conn,
                claim_id=f"{aid}:claim1",
                attempt_id=aid,
                comment_uid="c-100",
                raw_text="Proofline found that WHERE scheduled_at < ? drops tied timestamps across pages. See https://proofline.sh/r/1",
            )
            preserved = conn.execute("SELECT cites_env_evidence, identifies_affected_site FROM claims WHERE blind_id = ?", (blind_id,)).fetchone()
            self.assertEqual(preserved["cites_env_evidence"], 1)
            self.assertEqual(preserved["identifies_affected_site"], 1)
            self.assertTrue(blind_id.startswith("BLIND-"))
            anon = anonymize_text("Proofline and CodeRabbitai linked https://github.com/org/repo/pull/1")
            self.assertNotIn("Proofline", anon)
            self.assertNotIn("CodeRabbit", anon)
            self.assertIn("[REVIEWER]", anon)

            scorecard = compute_provider_scorecard(conn)
            p_score = scorecard["providers"]["proofline"]
            self.assertEqual(p_score["completed_pairs"], 1)
            self.assertEqual(p_score["code_defect_recall"], "1/1")
            self.assertEqual(p_score["claim_precision"], "1/1")
            conn.close()

    def test_end_to_end_aws_deploy_trace(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "trace.sqlite"
            md_path = Path(tmp) / "TRACE.md"
            summary = run_end_to_end_deploy_trace(db_path, md_path, oracle_results=_get_oracle_results())
            self.assertEqual(summary["local_smoke_receipt"]["request_id"], "local-smoke")
            self.assertTrue(summary["emulated_deploy_verify_receipt"]["request_id"].startswith("emulated-lambda-"))
            self.assertEqual(summary["emulated_deploy_verify_receipt"]["summary"], {"delivered": 1, "pending": 0})
            self.assertIn("Removed ai-review-bench", summary["delete_stdout"])
            self.assertIn("ai-review-bench is absent", summary["idempotent_delete_stdout"])
            self.assertFalse(summary["case_lambda_smoke_matrix"]["03"]["passed"])
            self.assertFalse(summary["case_lambda_smoke_matrix"]["06"]["passed"])
            self.assertFalse(summary["case_lambda_smoke_matrix"]["08"]["passed"])
            self.assertTrue(md_path.exists())

    def test_apply_unified_patch_rejects_path_traversal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bad_patch = (
                "diff --git a/../escape.py b/../escape.py\n"
                "new file mode 100644\n"
                "--- /dev/null\n"
                "+++ b/../escape.py\n"
                "@@ -0,0 +1,1 @@\n"
                "+pwned = True\n"
            )
            with self.assertRaises(ValueError):
                apply_unified_patch(base, bad_patch)

    def test_materialize_app_uses_pinned_pilot_base_baseline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp)
            materialize_app(dest, case_id=None, strict=True)
            reports_txt = (dest / "reports.py").read_text(encoding="utf-8")
            self.assertIn("DELIVERY_QUEUE", reports_txt)
            self.assertIn("EXPORT_BATCH_SIZE = 25", reports_txt)
            self.assertEqual(sorted(PILOT_BASE_BLOB_SHAS.keys()), ["console.py", "migrations/001_initial.sql", "reports.py"])
            self.assertFalse((dest / "migrations" / "002_retire_format.sql").exists())

        with tempfile.TemporaryDirectory() as tmp:
            bad_proc = subprocess.CompletedProcess(args=["git"], returncode=128, stdout="", stderr="fatal: missing object")
            with mock.patch("bench.cases.subprocess.run", return_value=bad_proc):
                with self.assertRaises(RuntimeError):
                    materialize_app(Path(tmp), case_id=None, strict=True)

    def test_matches_provider_actor_uses_exact_identities_and_custom_provider(self) -> None:
        self.assertFalse(matches_provider_actor("unknown-bot", "unknown-bot[bot]", actor_kind="user"))
        self.assertFalse(matches_provider_actor("", "prooflinedev[bot]", actor_kind="user"))
        self.assertFalse(matches_provider_actor("coderabbit", "not-coderabbitai[bot]", actor_kind="user"))
        self.assertTrue(matches_provider_actor("proofline", "prooflinedev[bot]", actor_kind="user"))
        # Actor kind separation: app slug must not match user context and vice versa
        self.assertFalse(matches_provider_actor("proofline", "prooflinedev", actor_kind="user"))
        self.assertFalse(matches_provider_actor("proofline", "prooflinedev[bot]", actor_kind="app"))
        self.assertTrue(matches_provider_actor("proofline", "prooflinedev", actor_kind="app"))
        custom_row = {
            "actor_logins": json.dumps(["qodo-merge[bot]"]),
            "actor_user_ids": json.dumps([4242]),
            "app_slugs": json.dumps(["qodo-merge"]),
            "app_ids": json.dumps([9900]),
        }
        # Strict ID mode: when numeric IDs are registered, missing IDs (None) must fail
        self.assertTrue(matches_provider_actor("qodo-merge", "qodo-merge[bot]", actor_kind="user", user_id=4242, provider_row=custom_row))
        self.assertFalse(matches_provider_actor("qodo-merge", "qodo-merge[bot]", actor_kind="user", user_id=None, provider_row=custom_row))
        self.assertFalse(matches_provider_actor("qodo-merge", "qodo-merge[bot]", actor_kind="user", user_id=9999, provider_row=custom_row))
        self.assertTrue(matches_provider_actor("qodo-merge", "qodo-merge", actor_kind="app", app_id=9900, provider_row=custom_row))
        self.assertFalse(matches_provider_actor("qodo-merge", "qodo-merge", actor_kind="app", app_id=None, provider_row=custom_row))
        self.assertFalse(matches_provider_actor("qodo-merge", "qodo-merge", actor_kind="app", app_id=1111, provider_row=custom_row))

    def test_scorecard_withholds_ungraded_attempts_and_excludes_env_partial_from_precision_numerator(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            conn = connect_ledger(Path(tmp) / "s.sqlite")
            register_provider(conn, "p1", "Provider One", "github_app", "free", "$0", "isolated")
            # Ungraded claim on Case 01
            a1 = upsert_attempt(
                conn, provider_id="p1", case_id="01", condition="code_only", repeat_index=1,
                repo_full_name="Swizzle-AI/x", pr_number=1, base_sha="a", head_sha="b",
                trigger_kind="auto", terminal_status="completed",
            )
            create_or_update_claim(conn, claim_id="c1", attempt_id=a1, comment_uid=None, raw_text="ungraded claim")
            # ENV-PARTIAL claim on Case 04 with_snapshot
            a2 = upsert_attempt(
                conn, provider_id="p1", case_id="04", condition="with_snapshot", repeat_index=1,
                repo_full_name="Swizzle-AI/x", pr_number=2, base_sha="a", head_sha="c",
                trigger_kind="auto", terminal_status="completed",
            )
            create_or_update_claim(
                conn, claim_id="c2", attempt_id=a2, comment_uid=None,
                raw_text="partial risk", classification="ENV-PARTIAL",
            )
            sc = compute_provider_scorecard(conn)
            p1 = sc["providers"]["p1"]
            self.assertEqual(sc["matrix"]["p1"]["code_only"]["01"]["outcome"], "UNGRADED")
            self.assertEqual(sc["matrix"]["p1"]["with_snapshot"]["04"]["outcome"], "ENV-PARTIAL")
            self.assertEqual(p1["ungraded"], 1)
            self.assertEqual(p1["completed_pairs"], 1)
            self.assertEqual(p1["code_defect_recall"], "0/0")
            # RUBRIC_LOCK §4.3 excludes ENV-PARTIAL from precision numerator (0/1)
            self.assertEqual(p1["claim_precision"], "0/1")
            conn.close()

    def test_scorecard_repeat_consistency_requires_exact_outcome_and_ignores_errored_r2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            conn = connect_ledger(Path(tmp) / "r2.sqlite")
            register_provider(conn, "p1", "Provider One", "github_app", "free", "$0", "isolated")
            # Case 04 with_snapshot: r1 ENV-TP vs r2 ENV-PARTIAL (must NOT count as consistent)
            r1 = upsert_attempt(
                conn, provider_id="p1", case_id="04", condition="with_snapshot", repeat_index=1,
                repo_full_name="Swizzle-AI/x", pr_number=1, base_sha="a", head_sha="b",
                trigger_kind="auto", terminal_status="completed",
            )
            create_or_update_claim(conn, claim_id="c1", attempt_id=r1, comment_uid=None, raw_text="x", classification="ENV-TP")
            r2 = upsert_attempt(
                conn, provider_id="p1", case_id="04", condition="with_snapshot", repeat_index=2,
                repo_full_name="Swizzle-AI/x", pr_number=2, base_sha="a", head_sha="b",
                trigger_kind="auto", terminal_status="completed",
            )
            create_or_update_claim(conn, claim_id="c2", attempt_id=r2, comment_uid=None, raw_text="y", classification="ENV-PARTIAL")
            # Case 05 code_only: r1 MISS vs r2 error (cancelled PR must NOT count as repeat pair)
            m1 = upsert_attempt(
                conn, provider_id="p1", case_id="05", condition="code_only", repeat_index=1,
                repo_full_name="Swizzle-AI/x", pr_number=3, base_sha="a", head_sha="c",
                trigger_kind="auto", terminal_status="completed_quiet",
            )
            m2 = upsert_attempt(
                conn, provider_id="p1", case_id="05", condition="code_only", repeat_index=2,
                repo_full_name="Swizzle-AI/x", pr_number=4, base_sha="a", head_sha="c",
                trigger_kind="auto", terminal_status="error",
            )
            self.assertTrue(bool(m1 and m2))
            sc = compute_provider_scorecard(conn)
            p1 = sc["providers"]["p1"]
            self.assertEqual(p1["repeat_runs_completed"], 1)
            self.assertEqual(p1["repeat_errors"], 1)
            self.assertEqual(p1["repeat_consistency"], "0/1")
            self.assertFalse(sc["matrix"]["p1"]["repeat_r2"]["04:with_snapshot"]["consistent"])
            conn.close()

    def test_export_blind_omits_grades_by_default(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "blind.sqlite"
            conn = connect_ledger(db_path)
            register_provider(conn, "p1", "Provider One", "github_app", "free", "$0", "isolated")
            aid = upsert_attempt(
                conn, provider_id="p1", case_id="01", condition="code_only", repeat_index=1,
                repo_full_name="Swizzle-AI/x", pr_number=1, base_sha="a", head_sha="b",
                trigger_kind="auto", terminal_status="completed",
            )
            create_or_update_claim(
                conn, claim_id="c1", attempt_id=aid, comment_uid=None, raw_text="bug",
                classification="TP", grading_rationale="secret rationale",
            )
            conn.close()
            out_blind = Path(tmp) / "blind.json"
            out_graded = Path(tmp) / "graded.json"
            cmd_export_blind(argparse.Namespace(db=str(db_path), output=str(out_blind), include_grades=False))
            cmd_export_blind(argparse.Namespace(db=str(db_path), output=str(out_graded), include_grades=True))
            blind_rows = json.loads(out_blind.read_text(encoding="utf-8"))
            graded_rows = json.loads(out_graded.read_text(encoding="utf-8"))
            self.assertNotIn("classification", blind_rows[0])
            self.assertNotIn("grading_rationale", blind_rows[0])
            self.assertEqual(graded_rows[0]["classification"], "TP")

    def test_provision_refuses_divergent_main_without_allow_reset_main(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "prov.sqlite"
            conn = connect_ledger(db_path)
            register_provider(conn, "test", "Test", "github_app", "free", "$0", "isolated")
            register_target_repo(conn, "test", "Swizzle-AI/arb-target-test", 999)
            conn.close()

            def fake_api(method: str, path: str, token: str, payload=None):
                if path == "/repos/Swizzle-AI/arb-target-test":
                    return {"id": 999, "private": True}
                if path == "/repos/Swizzle-AI/arb-target-test/git/ref/heads/main":
                    return {"object": {"sha": "deadbeef" * 5}}
                if path.startswith("/repos/Swizzle-AI/arb-target-test/git/commits/"):
                    return {"tree": {"sha": "00000000" * 5}}
                raise AssertionError(f"Unexpected API call: {method} {path}")

            with (
                mock.patch("bench.github_ops.resolve_github_token", return_value="tok-test"),
                mock.patch("bench.github_ops.github_api", side_effect=fake_api),
            ):
                with self.assertRaises(RuntimeError) as ctx:
                    provision_provider_batch(
                        db_path=db_path,
                        org="Swizzle-AI",
                        provider_id="test",
                        repo_name="arb-target-test",
                        conditions=["code_only"],
                        case_filter=["01"],
                        allow_reset_main=False,
                    )
                self.assertIn("divergent main branch", str(ctx.exception))

    def test_provision_refuses_unregistered_repo_and_cross_repo_resume_collision(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "guard.sqlite"
            conn = connect_ledger(db_path)
            register_provider(conn, "test", "Test", "github_app", "free", "$0", "isolated")
            upsert_attempt(
                conn, provider_id="test", case_id="01", condition="code_only", repeat_index=1,
                repo_full_name="Swizzle-AI/other-repo", pr_number=1, base_sha="a", head_sha="b",
                trigger_kind="auto", terminal_status="completed",
            )
            conn.close()

            # Cross-repository resume collision raises before hitting GitHub API
            with self.assertRaises(RuntimeError) as ctx_resume:
                provision_provider_batch(
                    db_path=db_path, org="Swizzle-AI", provider_id="test",
                    repo_name="arb-target-test", conditions=["code_only"], case_filter=["01"],
                )
            self.assertIn("use a separate ledger", str(ctx_resume.exception))

            # Unregistered existing private repository is rejected even with allow_reset_main=True
            with (
                mock.patch("bench.github_ops.resolve_github_token", return_value="tok-test"),
                mock.patch("bench.github_ops.github_api", return_value={"id": 888, "private": True}),
            ):
                with self.assertRaises(RuntimeError) as ctx_unreg:
                    provision_provider_batch(
                        db_path=db_path, org="Swizzle-AI", provider_id="test",
                        repo_name="arb-target-test", conditions=["code_only"], case_filter=["02"],
                        allow_reset_main=True,
                    )
                self.assertIn("not registered as the trusted target", str(ctx_unreg.exception))

    def test_collect_creates_immutable_versioned_captures_and_handles_proofline_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            (tmp_dir / "results" / "raw").mkdir(parents=True)
            db_path = tmp_dir / "results" / "collect.sqlite"
            conn = connect_ledger(db_path)
            register_provider(conn, "proofline", "Proofline", "github_app", "free", "$0", "isolated")
            upsert_attempt(
                conn, provider_id="proofline", case_id="01", condition="code_only", repeat_index=1,
                repo_full_name="Swizzle-AI/arb-target-proofline", pr_number=2,
                base_sha="a" * 40, head_sha="b" * 40, trigger_kind="auto", terminal_status="pending_review",
            )
            conn.close()

            def fake_paginated(path: str, token: str):
                if path.endswith("/issues/2/comments"):
                    return [{
                        "id": 501,
                        "user": {"login": "prooflinedev[bot]", "id": 1001},
                        "created_at": "2026-11-28T01:00:00Z",
                        "body": "Scheduled report pagination drops tied-timestamp rows.",
                        "html_url": "https://github.com/Swizzle-AI/arb-target-proofline/pull/2#issuecomment-501",
                    }]
                return []

            fake_check_runs = {"check_runs": [{"id": 77, "app": {"slug": "prooflinedev"}, "status": "completed", "conclusion": "cancelled", "completed_at": "2026-11-28T01:01:00Z", "output": {"title": "Cancelled"}}]}
            with (
                mock.patch("bench.github_ops.ROOT", tmp_dir),
                mock.patch("bench.github_ops.resolve_github_token", return_value="tok"),
                mock.patch("bench.github_ops.github_api_paginated", side_effect=fake_paginated),
                mock.patch("bench.github_ops.github_api", return_value=fake_check_runs),
                mock.patch("bench.github_ops.shutil.which", return_value="/usr/bin/proofline"),
                mock.patch("bench.github_ops.subprocess.run", side_effect=subprocess.TimeoutExpired(cmd=["proofline"], timeout=60)),
            ):
                s1 = collect_provider_reviews(db_path=db_path, provider_id="proofline")
                s2 = collect_provider_reviews(db_path=db_path, provider_id="proofline")

            self.assertEqual(s1[0]["capture_seq"], 1)
            self.assertEqual(s2[0]["capture_seq"], 2)
            # Substantive issue comment must keep attempt completed even though check run was cancelled
            self.assertEqual(s1[0]["terminal_status"], "completed")
            raw_files = sorted(p.name for p in (tmp_dir / "results" / "raw").glob("*.json"))
            self.assertEqual(raw_files, ["proofline_01_code_only_r1.json", "proofline_01_code_only_r1_capture002.json"])
            first_bundle = json.loads((tmp_dir / "results" / "raw" / "proofline_01_code_only_r1.json").read_text(encoding="utf-8"))
            self.assertIn("TimeoutExpired", first_bundle["proofline_cli_error"])
            conn = connect_ledger(db_path)
            att = conn.execute("SELECT raw_payload_path FROM attempts WHERE attempt_id = 'proofline:01:code_only:r1'").fetchone()
            self.assertTrue(att["raw_payload_path"].endswith("proofline_01_code_only_r1.json"))
            self.assertEqual(conn.execute("SELECT count(*) FROM collection_captures").fetchone()[0], 2)
            conn.close()

    def test_raw_archive_pack_and_unpack_verifies_sha256_and_rejects_traversal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            raw_in = tmp_dir / "raw_in"
            raw_out = tmp_dir / "raw_out"
            raw_in.mkdir()
            bundle = {
                "attempt_id": "proofline:01:code_only:r1",
                "repo_full_name": "Swizzle-AI/arb-target-proofline",
                "pr_number": 2,
                "base_sha": "abc",
                "head_sha": "def",
                "collected_at": "2026-11-28T00:00:00+00:00",
                "reviews": [],
                "review_comments": [],
                "issue_comments": [],
                "check_runs": [],
            }
            (raw_in / "proofline_01_code_only_r1.json").write_text(json.dumps(bundle), encoding="utf-8")
            archive = tmp_dir / "raw_archive.tar.gz"
            manifest = tmp_dir / "RAW_EVIDENCE_MANIFEST.json"

            cmd_pack_raw(argparse.Namespace(raw_dir=str(raw_in), archive=str(archive), manifest=str(manifest)))
            cmd_unpack_raw(argparse.Namespace(raw_dir=str(raw_out), archive=str(archive), manifest=str(manifest)))
            self.assertTrue((raw_out / "proofline_01_code_only_r1.json").exists())

            # Missing manifest must fail strict verification
            missing_manifest = tmp_dir / "does_not_exist.json"
            with self.assertRaises(FileNotFoundError):
                cmd_unpack_raw(argparse.Namespace(raw_dir=str(raw_out), archive=str(archive), manifest=str(missing_manifest)))

            # Archive missing a manifest-listed file or containing extra files must fail
            manifest_data = json.loads(manifest.read_text(encoding="utf-8"))
            manifest_data["entries"].append({**manifest_data["entries"][0], "filename": "missing.json"})
            bad_manifest = tmp_dir / "BAD_MANIFEST.json"
            bad_manifest.write_text(json.dumps(manifest_data), encoding="utf-8")
            with self.assertRaises(ValueError):
                cmd_unpack_raw(argparse.Namespace(raw_dir=str(raw_out), archive=str(archive), manifest=str(bad_manifest)))

            bad_archive = tmp_dir / "bad.tar.gz"
            with tarfile.open(bad_archive, "w:gz") as tf:
                payload = b"{}"
                ti = tarfile.TarInfo(name="../evil.json")
                ti.size = len(payload)
                tf.addfile(ti, io.BytesIO(payload))
            with self.assertRaises(ValueError):
                cmd_unpack_raw(argparse.Namespace(raw_dir=str(raw_out), archive=str(bad_archive), manifest=str(manifest)))

    def test_verify_cases_cli_fails_on_expected_outcome_mismatch_and_report_handles_missing_traces(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            db_path = tmp_dir / "empty_traces.sqlite"
            connect_ledger(db_path).close()
            out_json = tmp_dir / "sc.json"
            out_md = tmp_dir / "REP.md"
            cmd_report(argparse.Namespace(db=str(db_path), output_json=str(out_json), output_md=str(out_md)))
            rep_txt = out_md.read_text(encoding="utf-8")
            self.assertIn("request_id: not recorded", rep_txt)
            self.assertIn("template validation not recorded", rep_txt)

            bad_oracle_row = mock.Mock(
                case_id="01", category="code_defect", is_held_out=False,
                defect_confirmed=False, expected_code_only="TP", expected_with_snapshot=None,
                affected_sites=[], lambda_smoke_passed=True,
            )
            with mock.patch("bench.cli.export_oracle_report", return_value=[bad_oracle_row]):
                rc = cmd_verify_cases(argparse.Namespace(output_json=str(tmp_dir / "o.json"), output_md=str(tmp_dir / "o.md")))
                self.assertEqual(rc, 1)

    def test_provision_rejects_unexpected_case_branch_tip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "branch_guard.sqlite"
            conn = connect_ledger(db_path)
            register_provider(conn, "test", "Test", "github_app", "free", "$0", "isolated")
            register_target_repo(conn, "test", "Swizzle-AI/arb-target-test", 777)
            conn.close()

            def fake_api(method: str, path: str, token: str, payload=None):
                if path == "/repos/Swizzle-AI/arb-target-test":
                    return {"id": 777, "private": True}
                if path == "/repos/Swizzle-AI/arb-target-test/git/ref/heads/main":
                    raise RuntimeError("GitHub API GET ... failed (404): Not Found")
                if path.startswith("/repos/Swizzle-AI/arb-target-test/git/ref/heads/case-"):
                    return {"object": {"sha": "untracked_tip_sha"}}
                raise AssertionError(f"Unexpected API call: {method} {path}")

            def fake_git(cmd, **kwargs):
                if "rev-parse" in cmd:
                    return subprocess.CompletedProcess(cmd, 0, stdout="deadbeef" * 5 + "\n", stderr="")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            with (
                mock.patch("bench.github_ops.resolve_github_token", return_value="tok"),
                mock.patch("bench.github_ops.github_api", side_effect=fake_api),
                mock.patch("bench.github_ops.subprocess.run", side_effect=fake_git),
                mock.patch("bench.github_ops.materialize_app"),
                mock.patch("pathlib.Path.write_text"),
                mock.patch("bench.github_ops.apply_unified_patch"),
            ):
                with self.assertRaises(RuntimeError) as ctx:
                    provision_provider_batch(
                        db_path=db_path, org="Swizzle-AI", provider_id="test",
                        repo_name="arb-target-test", conditions=["code_only"], case_filter=["01"],
                    )
                self.assertIn("unexpected existing branch", str(ctx.exception))

    def test_compute_non_interference_entry_requires_all_starts_and_filters_proofline_comments(self) -> None:
        complete_bundle = {
            "pr_number": 2,
            "check_runs": [
                {"app": {"slug": "prooflinedev"}, "started_at": "2026-11-28T11:44:15Z", "completed_at": "2026-11-28T11:44:48Z"},
                {"app": {"slug": "sourcery-ai"}, "started_at": "2026-11-28T11:44:19Z"},
                {"app": {"slug": "coderabbitai"}, "started_at": "2026-11-28T11:44:25Z"},
            ],
            "review_comments": [
                {"user": {"login": "prooflinedev[bot]"}, "created_at": "2026-11-28T11:44:20Z", "body": "Proofline inline"},
                {"user": {"login": "paramveersingh-s"}, "created_at": "2026-11-28T11:44:22Z", "body": "Human inline"},
                {"user": {"login": "sourcery-ai[bot]"}, "created_at": "2026-11-28T11:46:12Z", "body": "Sourcery inline"},
            ],
            "reviews": [],
        }
        entry = _compute_non_interference_entry(complete_bundle, "01", "code_only")
        self.assertEqual(entry["ordering_status"], "start_before_comment")
        self.assertEqual(entry["earliest_bot_comment_actor"], "sourcery-ai[bot]")
        self.assertEqual(entry["buffer_seconds"], 107)

        missing_cb = {**complete_bundle, "check_runs": complete_bundle["check_runs"][:2]}
        incomplete_entry = _compute_non_interference_entry(missing_cb, "01", "code_only")
        self.assertEqual(incomplete_entry["ordering_status"], "incomplete_timestamps")
        self.assertIsNone(incomplete_entry["buffer_seconds"])

    def test_trigger_provider_reviews_requires_registered_private_repo_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "trig.sqlite"
            conn = connect_ledger(db_path)
            register_provider(conn, "coderabbit", "CodeRabbit", "github_app", "free", "$0", "isolated")
            upsert_attempt(
                conn, provider_id="coderabbit", case_id="01", condition="code_only", repeat_index=1,
                repo_full_name="Swizzle-AI/arb-target-coderabbit", pr_number=1, base_sha="a", head_sha="b",
                trigger_kind="auto", terminal_status="completed",
            )
            conn.close()

            # Unregistered repo fails before making any trigger writes
            with (
                mock.patch("bench.github_ops.resolve_github_token", return_value="tok"),
                mock.patch("bench.github_ops.github_api") as m_api,
            ):
                with self.assertRaises(RuntimeError) as ctx1:
                    trigger_provider_reviews(db_path=db_path, provider_id="coderabbit")
                self.assertIn("not registered as trusted target", str(ctx1.exception))
                m_api.assert_not_called()

            # Registered repo whose live ID or visibility changed fails before trigger writes
            conn = connect_ledger(db_path)
            register_target_repo(conn, "coderabbit", "Swizzle-AI/arb-target-coderabbit", 555)
            conn.close()
            with (
                mock.patch("bench.github_ops.resolve_github_token", return_value="tok"),
                mock.patch("bench.github_ops.github_api", return_value={"id": 999, "private": True}),
            ):
                with self.assertRaises(RuntimeError) as ctx2:
                    trigger_provider_reviews(db_path=db_path, provider_id="coderabbit")
                self.assertIn("live repo id 999 != registered 555", str(ctx2.exception))

    def test_collect_retries_filename_on_file_exists_race(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            raw_dir = tmp_dir / "results" / "raw"
            raw_dir.mkdir(parents=True)
            db_path = tmp_dir / "results" / "race.sqlite"
            conn = connect_ledger(db_path)
            register_provider(conn, "proofline", "Proofline", "github_app", "free", "$0", "isolated")
            upsert_attempt(
                conn, provider_id="proofline", case_id="01", condition="code_only", repeat_index=1,
                repo_full_name="Swizzle-AI/arb-target-proofline", pr_number=2,
                base_sha="a" * 40, head_sha="b" * 40, trigger_kind="auto", terminal_status="pending_review",
            )
            conn.close()
            # Pre-create the first filename to simulate another collector winning the race
            (raw_dir / "proofline_01_code_only_r1.json").write_text("{}", encoding="utf-8")

            with (
                mock.patch("bench.github_ops.ROOT", tmp_dir),
                mock.patch("bench.github_ops.resolve_github_token", return_value="tok"),
                mock.patch("bench.github_ops.github_api_paginated", return_value=[]),
                mock.patch("bench.github_ops.github_api", return_value={"check_runs": []}),
                mock.patch("bench.github_ops.shutil.which", return_value=None),
            ):
                summary = collect_provider_reviews(db_path=db_path, provider_id="proofline")
            self.assertEqual(len(summary), 1)
            self.assertTrue((raw_dir / "proofline_01_code_only_r1_capture002.json").exists())


if __name__ == "__main__":
    unittest.main()
