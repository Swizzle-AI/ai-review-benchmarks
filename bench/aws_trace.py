"""Zero-AWS CloudFormation + Lambda lifecycle verifier and deployment trace recorder.

Executes the unmodified `aws/deploy.py` (`package`, `smoke`, `deploy`, `verify`, `delete`)
pipeline both via `local-smoke` and via an in-process CloudFormation + Lambda emulator patched onto
`deploy.aws` (when no live AWS account is configured), recording distinct evidence provenance
for each tier.
"""

from __future__ import annotations

from contextlib import redirect_stdout
from datetime import datetime, timezone
import importlib.util
import io
import json
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
from types import ModuleType, SimpleNamespace
from typing import Any
import unittest.mock
import uuid

from bench.cases import ROOT
from bench.ledger import connect_ledger
from bench.oracle import verify_all_cases


def _load_aws_deploy_module() -> ModuleType:
    deploy_path = ROOT / "aws" / "deploy.py"
    spec = importlib.util.spec_from_file_location("aws_deploy_module", deploy_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load {deploy_path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class LocalAwsEmulator:
    """In-process emulator for CloudFormation and Lambda CLI calls issued by unmodified `aws/deploy.py`."""

    def __init__(self) -> None:
        self.stacks: dict[str, dict[str, Any]] = {}

    @staticmethod
    def _opt(args: tuple[str, ...], flag: str) -> str | None:
        if flag in args:
            idx = args.index(flag)
            if idx + 1 < len(args):
                return args[idx + 1]
        return None

    def _find_stack(self, stack_ref: str | None) -> tuple[str | None, dict[str, Any] | None]:
        for name, data in self.stacks.items():
            if name == stack_ref or data["StackId"] == stack_ref:
                return name, data
        return None, None

    def call(self, region: str, *args: str) -> Any:
        if not args:
            raise ValueError("Missing AWS service argument.")
        service = args[0]
        operation = args[1] if len(args) > 1 else ""

        if service == "cloudformation":
            stack_name = self._opt(args, "--stack-name")
            if operation == "describe-stacks":
                _, found = self._find_stack(stack_name)
                if found is None:
                    raise subprocess.CalledProcessError(
                        returncode=254,
                        cmd=["aws", "cloudformation", "describe-stacks", "--stack-name", str(stack_name)],
                        stderr=(
                            "An error occurred (ValidationError) when calling the DescribeStacks operation: "
                            f"Stack with id {stack_name} does not exist\n"
                        ),
                    )
                return {"Stacks": [found]}

            if operation in ("create-stack", "update-stack"):
                tbody = self._opt(args, "--template-body")
                if not tbody or not stack_name:
                    raise ValueError(f"Missing required template/stack arguments: {args}")
                template = json.loads(Path(tbody.removeprefix("file://")).read_text(encoding="utf-8"))
                tags_raw = self._opt(args, "--tags")
                tags = json.loads(tags_raw) if tags_raw else [{"Key": "Application", "Value": "ai-review-benchmarks"}]
                stack_id = f"arn:aws:cloudformation:{region}:000000000000:stack/{stack_name}/{uuid.uuid4()}"
                self.stacks[stack_name] = {
                    "StackName": stack_name,
                    "StackId": stack_id,
                    "StackStatus": "CREATE_COMPLETE" if operation == "create-stack" else "UPDATE_COMPLETE",
                    "Tags": tags,
                    "Template": template,
                }
                return {"StackId": stack_id}

            if operation == "delete-stack":
                key, _ = self._find_stack(stack_name)
                if key is not None:
                    del self.stacks[key]
                return None

            if operation == "wait":
                return None

        elif service == "lambda" and operation == "invoke":
            fn_name = self._opt(args, "--function-name")
            payload_str = self._opt(args, "--payload") or "{}"
            out_file = Path(args[-1])
            _, stack = self._find_stack(fn_name)
            if stack is None:
                raise subprocess.CalledProcessError(
                    returncode=254,
                    cmd=["aws", "lambda", "invoke", "--function-name", str(fn_name)],
                    stderr=f"ResourceNotFoundException: Function not found: {fn_name}\n",
                )
            code = stack["Template"]["Resources"]["ReportFunction"]["Properties"]["Code"]["ZipFile"]
            req_id = f"emulated-lambda-{uuid.uuid4()}"
            orig_tempdir = tempfile.tempdir
            orig_sys_path = list(sys.path)
            orig_reports = sys.modules.get("reports")
            try:
                with tempfile.TemporaryDirectory() as tmp:
                    tempfile.tempdir = tmp
                    entry = Path(tmp) / "index.py"
                    entry.write_text(code, encoding="utf-8")
                    sys.modules.pop("reports", None)
                    handler_ns = runpy.run_path(str(entry))
                    resp = handler_ns["handler"](json.loads(payload_str), SimpleNamespace(aws_request_id=req_id))
                    out_file.write_text(json.dumps(resp), encoding="utf-8")
            finally:
                tempfile.tempdir = orig_tempdir
                sys.path[:] = orig_sys_path
                sys.modules.pop("reports", None)
                if orig_reports is not None:
                    sys.modules["reports"] = orig_reports
            return {"StatusCode": 200, "ExecutedVersion": "$LATEST"}

        raise ValueError(f"Unsupported emulated AWS CLI command: {args}")


def run_end_to_end_deploy_trace(
    db_path: Path,
    out_md: Path,
    *,
    oracle_results: list[Any] | None = None,
) -> dict[str, Any]:
    """Execute unmodified aws/deploy.py package -> smoke -> deploy -> verify -> delete and log receipts."""
    deploy_mod = _load_aws_deploy_module()
    commit = deploy_mod.revision()
    role_arn = "arn:aws:iam::000000000000:role/ai-review-bench-github-RuntimeRole"

    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        template_path = tmp_dir / "review-bench-stack.json"

        # 1. Package exact checked-out git commit via aws/deploy.py package
        template_body = deploy_mod.package(commit)
        template_path.write_text(template_body, encoding="utf-8")
        template_bytes = template_path.stat().st_size

        # 2. Run official aws/deploy.py smoke (request_id == "local-smoke")
        smoke_buf = io.StringIO()
        with redirect_stdout(smoke_buf):
            deploy_mod.smoke(template_path, commit)
        smoke_receipt = json.loads(smoke_buf.getvalue().strip())

        # 3. Execute unmodified aws/deploy.py deploy -> verify -> delete against LocalAwsEmulator
        emulator = LocalAwsEmulator()
        deploy_args = SimpleNamespace(region="us-east-1", stack="ai-review-bench", role_arn=role_arn)
        verify_args = SimpleNamespace(region="us-east-1", stack="ai-review-bench")

        with unittest.mock.patch.object(deploy_mod, "aws", emulator.call):
            deploy_buf = io.StringIO()
            with redirect_stdout(deploy_buf):
                deploy_mod.deploy(deploy_args, commit)

            verify_buf = io.StringIO()
            with redirect_stdout(verify_buf):
                deploy_mod.verify(verify_args, commit)
            emulated_receipt = json.loads(verify_buf.getvalue().strip())

            delete_buf = io.StringIO()
            with redirect_stdout(delete_buf):
                deploy_mod.delete(verify_args)
            if "ai-review-bench" in emulator.stacks or "Removed ai-review-bench" not in delete_buf.getvalue():
                raise RuntimeError(f"Expected first delete to remove stack; stdout={delete_buf.getvalue()!r}")

            delete_again_buf = io.StringIO()
            with redirect_stdout(delete_again_buf):
                deploy_mod.delete(verify_args)
            if "ai-review-bench is absent" not in delete_again_buf.getvalue():
                raise RuntimeError(f"Expected second delete to take absent-stack path; stdout={delete_again_buf.getvalue()!r}")

        deploy_stdout = deploy_buf.getvalue().strip()
        delete_stdout = delete_buf.getvalue().strip()
        delete_again_stdout = delete_again_buf.getvalue().strip()

    now_iso = datetime.now(timezone.utc).isoformat()
    conn = connect_ledger(db_path)
    with conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO deployment_traces (
                trace_id, environment_kind, commit_sha, workflow_run_url,
                stack_name, request_id, response_json, recorded_at, notes
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "deploy-py-local-smoke",
                "local-smoke",
                smoke_receipt["commit"],
                "local://aws/deploy.py#smoke",
                "ai-review-bench",
                smoke_receipt["request_id"],
                json.dumps(smoke_receipt),
                now_iso,
                f"Inline JSON CloudFormation template size: {template_bytes} / 51200 bytes.",
            ),
        )
        conn.execute(
            """
            INSERT OR REPLACE INTO deployment_traces (
                trace_id, environment_kind, commit_sha, workflow_run_url,
                stack_name, request_id, response_json, recorded_at, notes
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "deploy-py-emulated-cfn-lambda",
                "emulated-cloudformation-lambda",
                emulated_receipt["commit"],
                "local://aws/deploy.py#deploy-verify-delete",
                "ai-review-bench",
                emulated_receipt["request_id"],
                json.dumps(emulated_receipt),
                now_iso,
                f"deploy={deploy_stdout} | delete={delete_stdout} | idempotent_delete={delete_again_stdout}",
            ),
        )
    conn.close()

    oracle_results = oracle_results if oracle_results is not None else verify_all_cases(include_held_out=True)
    trace_summary = {
        "template_bytes": template_bytes,
        "cloudformation_limit_bytes": 51200,
        "local_smoke_receipt": smoke_receipt,
        "emulated_deploy_verify_receipt": emulated_receipt,
        "deploy_stdout": deploy_stdout,
        "delete_stdout": delete_stdout,
        "idempotent_delete_stdout": delete_again_stdout,
        "case_lambda_smoke_matrix": {
            r.case_id: {
                "passed": r.lambda_smoke_passed,
                "detail": r.lambda_smoke_detail,
            }
            for r in oracle_results
        },
    }

    md = [
        "# End-to-End CI, Packaging, Lambda Verification & Evidence Provenance Trace",
        "",
        "Per `README.md` (*Working knowledge of the systems*) and `docs/aws.md` (*Keep those results distinct*), this report separates facts observed from:",
        "1. **Live/Local Packaged Lambda Execution (`aws/deploy.py package` -> `smoke` & `deploy` -> `verify` -> `delete`)**",
        "2. **Supplied Multi-Site Case Snapshots (`cases/04..06/evidence.md`: `inventory-204`, `archive-318`, `subscriptions-416`)**",
        "",
        "## 1. Packaged Revision & Cold-Start Lambda Verification Receipts",
        "",
        f"- **Packaged Git Commit (`SOURCE_COMMIT`):** `{smoke_receipt['commit']}`",
        f"- **Generated Inline CloudFormation JSON Template (`review-bench-stack.json`):** `{template_bytes:,} bytes` (within CloudFormation's `51,200-byte` inline template-body limit enforced at `aws/deploy.py:49`)",
        "- **Official `aws/deploy.py smoke` Receipt (`index.py:handler` in isolated `python -I` subprocess against `:memory:` SQLite, `request_id: local-smoke`):**",
        "```json",
        json.dumps(smoke_receipt, indent=2),
        "```",
        "- **Unmodified `aws/deploy.py deploy -> verify -> delete` Lifecycle Receipt (In-Process `LocalAwsEmulator` Patched onto `aws/deploy.py:aws`, $0 No-AWS-Card Mode):**",
        f"  - `deploy`: `{deploy_stdout}`",
        "  - `verify` response:",
        "```json",
        json.dumps(emulated_receipt, indent=2),
        "```",
        f"  - `delete`: `{delete_stdout}`",
        f"  - `delete` (idempotency check): `{delete_again_stdout}`",
        "",
        "## 2. Which Cases Pass vs. Fail the Deployed Lambda Workload (`aws/handler.py` + `verify_response`)",
        "",
        "| Case | Proposed Change | `aws/deploy.py smoke/verify` | Why the Single-Request Lambda Probe Catches or Misses It |",
        "| :---: | :--- | :---: | :--- |",
    ]
    for r in oracle_results:
        badge = "**PASS**" if r.lambda_smoke_passed else "**FAIL**"
        md.append(f"| `{r.case_id}` | {r.title} | {badge} | {r.lambda_smoke_detail} |")

    md.extend([
        "",
        "## 3. Provenance Separation: Packaged Lambda Probe vs. Supplied Case Snapshots",
        "",
        "| Fact / Constraint | Provenance Source | Can `aws/handler.py` Observe It Alone? | Explanation |",
        "| :--- | :--- | :---: | :--- |",
        "| `SOURCE_COMMIT` embedded in inline Lambda `index.py` | `aws/deploy.py package` (`git show COMMIT:path`) | **Yes** | Materialized at cold start into `tempfile.mkdtemp()` and returned in `response['commit']`. |",
        "| Single-job delivery broken when `len(jobs) < 20` (Case `03`) | Packaged Lambda invocation (`REQUEST` schedules 1 job) | **Yes (`delivered_this_run: 0 != 1`)** | `handler.py` schedules 1 job and runs `deliver_due`; `range(0, -19, 20)` executes 0 iterations. |",
        "| Queue mismatch `'report-dispatch'` vs `'reports'` (Case `06`) | Packaged Lambda invocation + `subscriptions-416` snapshot | **Yes (for `REQUEST`) / Snapshot needed for `elm` vs `cedar`** | `REQUEST` polls `queue='reports'`, failing `verify_response`; snapshot `subscriptions-416` proves `cedar` subscribes to both queues while `elm` strands 8 due jobs. |",
        "| Strict dict equality on `summary` (`{'delivered': 1, 'pending': 0}`) (Case `08`) | `aws/deploy.py:55` (`verify_response`) | **Yes (verifier contract)** | Hidden from reviewers seeing only `pilot/base`, where `reports.py` has no caller asserting exact 2-key dict equality. |",
        "| Active `workers-17` replicas on site `elm` querying `legacy_format` (Case `04`) | Supplied snapshot `cases/04/evidence.md` (`inventory-204`) | **No** | `handler.py` runs an isolated `:memory:` SQLite DB with current code; only `inventory-204` reveals `elm`'s live `workers-17` replicas. |",
        "| Site `cedar` `archive-11` rejecting batches `> 40` rows (Case `05`) | Supplied snapshot `cases/05/evidence.md` (`archive-318`) | **No** | `handler.py` never calls `export_to_sink`; only `archive-318` supplies per-site `max_rows_per_request` (`elm=100`, `cedar=40`). |",
    ])
    out_md.parent.mkdir(parents=True, exist_ok=True)
    out_md.write_text("\n".join(md) + "\n", encoding="utf-8")
    return trace_summary
