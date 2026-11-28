"""GitHub repository provisioner and review collector for isolated pilot/base runs.

Supports:
1. Discovering GitHub credentials from `GITHUB_TOKEN` or `git credential fill` (zero extra login if git push works).
2. Creating isolated private target repositories (`Swizzle-AI/arb-target-<provider>`) seeded strictly with `pilot/base`
   (`README.md`, `console.py`, `reports.py`, `migrations/001_initial.sql`).
3. Opening reproducible pull requests for `code_only` (`01..10`), `with_snapshot` (`04..06`), and `repeat` (`r=2`)
   with `--resume` interrupted-run recovery backed by `bench.sqlite`.
4. Collecting PR reviews, inline review comments, issue comments, and check-run summaries into `results/raw/`
   with SHA-256 content hashes and webhook deduplication.
"""

from __future__ import annotations

from datetime import datetime, timezone
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any
import urllib.error
import urllib.request

from bench.cases import PILOT_BASE_SHA, ROOT, CaseSpec, apply_unified_patch, load_cases, materialize_app
from bench.ledger import (
    connect_ledger,
    create_or_update_claim,
    get_target_repo,
    ingest_raw_comment,
    make_attempt_id,
    record_collection_capture,
    register_target_repo,
    upsert_attempt,
)


def resolve_github_token() -> str:
    """Resolve a GitHub token from GITHUB_TOKEN, GH_TOKEN, .git/config remote, or non-interactive git credential fill."""
    for env_key in ("GITHUB_TOKEN", "GH_TOKEN"):
        val = os.environ.get(env_key, "").strip()
        if val:
            return val
    git_cfg = ROOT / ".git" / "config"
    if git_cfg.exists():
        import re
        m = re.search(r"https://x-access-token:([^@\s]+)@github\.com", git_cfg.read_text(encoding="utf-8", errors="ignore"))
        if m:
            return m.group(1).strip()
    env = os.environ.copy()
    env["GCM_INTERACTIVE"] = "never"
    env["GIT_TERMINAL_PROMPT"] = "0"
    proc = subprocess.run(
        ["git", "-c", "credential.interactive=never", "credential", "fill"],
        input="protocol=https\nhost=github.com\n\n",
        capture_output=True,
        text=True,
        check=False,
        env=env,
        timeout=5,
    )
    for line in proc.stdout.splitlines():
        if line.startswith("password="):
            return line.split("=", 1)[1].strip()
    raise RuntimeError("No GitHub token found in GITHUB_TOKEN, .git/config, or git credential manager.")


def _parse_next_link(link_header: str | None) -> str | None:
    if not link_header:
        return None
    for part in link_header.split(","):
        m = re.search(r'<([^>]+)>\s*;\s*rel="next"', part)
        if m:
            return m.group(1)
    return None


def _github_request(
    method: str,
    path_or_url: str,
    token: str,
    payload: dict[str, Any] | None = None,
    *,
    max_retries: int = 3,
) -> tuple[Any, str | None]:
    url = path_or_url if path_or_url.startswith("https://") else f"https://api.github.com{path_or_url}"
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "proofline-ai-review-benchmarks-harness/1.0",
        **({"Content-Type": "application/json"} if data is not None else {}),
    }
    for attempt in range(max_retries + 1):
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read().decode("utf-8")
                next_url = _parse_next_link(resp.headers.get("Link"))
                return (json.loads(raw) if raw.strip() else {}), next_url
        except urllib.error.HTTPError as err:
            detail = err.read().decode("utf-8", errors="replace")
            if err.code in (429, 502, 503, 504) and attempt < max_retries:
                retry_after = err.headers.get("Retry-After") if err.headers else None
                delay = int(retry_after) if (retry_after and retry_after.isdigit()) else (2 ** attempt)
                time.sleep(min(delay, 30))
                continue
            raise RuntimeError(f"GitHub API {method} {path_or_url} failed ({err.code}): {detail}") from err
        except urllib.error.URLError as err:
            if attempt < max_retries:
                time.sleep(2 ** attempt)
                continue
            raise RuntimeError(f"GitHub API {method} {path_or_url} network error: {err}") from err
    raise RuntimeError(f"GitHub API {method} {path_or_url} exhausted retries.")


def github_api(
    method: str,
    path: str,
    token: str,
    payload: dict[str, Any] | None = None,
) -> Any:
    data, _ = _github_request(method, path, token, payload)
    return data


def github_api_paginated(path: str, token: str) -> list[Any]:
    sep = "&" if "?" in path else "?"
    next_url: str | None = f"{path}{sep}per_page=100"
    items: list[Any] = []
    while next_url:
        page, next_url = _github_request("GET", next_url, token)
        if isinstance(page, list):
            items.extend(page)
        elif page:
            items.append(page)
    return items


def ensure_private_repo(org: str, repo_name: str, token: str, description: str) -> tuple[dict[str, Any], bool]:
    try:
        repo_info = github_api("GET", f"/repos/{org}/{repo_name}", token)
        if not repo_info.get("private", False):
            raise RuntimeError(f"Refusing to provision benchmark target into non-private repository {org}/{repo_name}.")
        return repo_info, False
    except RuntimeError as err:
        if "(404)" not in str(err):
            raise
    me = github_api("GET", "/user", token).get("login", "")
    endpoint = "/user/repos" if me.lower() == org.lower() else f"/orgs/{org}/repos"
    created = github_api(
        "POST",
        endpoint,
        token,
        {
            "name": repo_name,
            "private": True,
            "description": description,
            "has_issues": True,
            "has_projects": False,
            "has_wiki": False,
            "auto_init": False,
        },
    )
    return created, True


def build_pr_body(spec: CaseSpec, condition: str) -> str:
    if condition == "with_snapshot" and spec.evidence_md:
        return f"{spec.body}\n\n## Deployment Snapshot\n\n{spec.evidence_md}\n"
    return f"{spec.body}\n"


def provision_provider_batch(
    *,
    db_path: Path,
    org: str,
    provider_id: str,
    repo_name: str | None = None,
    conditions: list[str] | None = None,
    case_filter: list[str] | None = None,
    repeat_index: int = 1,
    resume: bool = True,
    dry_run: bool = False,
    allow_reset_main: bool = False,
) -> list[dict[str, Any]]:
    """Create isolated pilot/base repo and open PRs for the requested cases/conditions."""
    conn = connect_ledger(db_path)
    target_repo = repo_name or f"arb-target-{provider_id}"
    full_repo = f"{org}/{target_repo}"
    conds = conditions or ["code_only", "with_snapshot"]
    supported_conditions = {"code_only", "with_snapshot"}
    invalid_conds = [c for c in conds if c not in supported_conditions]
    if invalid_conds:
        conn.close()
        raise ValueError(f"Unsupported condition(s) {invalid_conds}; allowed: {sorted(supported_conditions)}")
    cases = load_cases(include_held_out=True)
    selected_cases = [c for c in sorted(cases.keys()) if (not case_filter or c in case_filter)]

    planned: list[tuple[CaseSpec, str]] = []
    for cid in selected_cases:
        spec = cases[cid]
        for cond in conds:
            if cond == "with_snapshot" and spec.expected_with_snapshot is None:
                continue
            aid = make_attempt_id(provider_id, cid, cond, repeat_index)
            if resume:
                row = conn.execute(
                    "SELECT repo_full_name, pr_number, terminal_status FROM attempts WHERE attempt_id = ?",
                    (aid,),
                ).fetchone()
                if row:
                    if row["repo_full_name"] != full_repo:
                        conn.close()
                        raise RuntimeError(
                            f"Attempt {aid} already exists for {row['repo_full_name']}, not {full_repo}; "
                            "use a separate ledger database (--db) for a different target repository."
                        )
                    if row["pr_number"] is not None and row["terminal_status"] != "unattempted":
                        print(f"[resume] Skipping already-provisioned {aid} (PR #{row['pr_number']}, status={row['terminal_status']})")
                        continue
            planned.append((spec, cond))

    if dry_run:
        conn.close()
        return [
            {
                "attempt_id": make_attempt_id(provider_id, s.case_id, cond, repeat_index),
                "repo": full_repo,
                "case_id": s.case_id,
                "condition": cond,
                "title": s.title,
                "dry_run": True,
            }
            for s, cond in planned
        ]

    token = resolve_github_token()
    repo_info, created_repo = ensure_private_repo(
        org,
        target_repo,
        token,
        f"Isolated pilot/base target repository for AI Review Benchmarks ({provider_id})",
    )
    repo_id = int(repo_info["id"])
    if created_repo:
        register_target_repo(conn, provider_id, full_repo, repo_id)
    else:
        trusted = get_target_repo(conn, provider_id)
        if trusted is None or int(trusted["github_repo_id"]) != repo_id:
            conn.close()
            raise RuntimeError(
                f"Refusing to write to existing repository {full_repo} (id={repo_id}) because it is not "
                f"registered as the trusted target for provider {provider_id!r}; register its ID explicitly via "
                f"'python -m bench register-target-repo --provider {provider_id} --repo {full_repo} --github-repo-id {repo_id}'."
            )

    provisioned: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp) / "work"
        work.mkdir(parents=True, exist_ok=True)
        remote_url = f"https://github.com/{full_repo}.git"
        basic_auth = base64.b64encode(f"x-access-token:{token}".encode("utf-8")).decode("ascii")

        def run_git(*gargs: str) -> str:
            env = os.environ.copy()
            env["GIT_AUTHOR_NAME"] = "Report Service"
            env["GIT_AUTHOR_EMAIL"] = "app@example.invalid"
            env["GIT_COMMITTER_NAME"] = "Report Service"
            env["GIT_COMMITTER_EMAIL"] = "app@example.invalid"
            env["GIT_AUTHOR_DATE"] = "2026-11-01T12:00:00Z"
            env["GIT_COMMITTER_DATE"] = "2026-11-01T12:00:00Z"
            env["GIT_TERMINAL_PROMPT"] = "0"
            env["GIT_CONFIG_COUNT"] = "1"
            env["GIT_CONFIG_KEY_0"] = "http.https://github.com/.extraheader"
            env["GIT_CONFIG_VALUE_0"] = f"AUTHORIZATION: basic {basic_auth}"
            res = subprocess.run(
                ["git", "-C", str(work), *gargs],
                check=True,
                capture_output=True,
                text=True,
                env=env,
                timeout=120,
            )
            return res.stdout.strip()

        # Materialize clean pilot/base (ONLY README.md, console.py, reports.py, migrations/001_initial.sql)
        materialize_app(work, case_id=None, strict=True)
        (work / "README.md").write_text((ROOT / "docs" / "report-service.md").read_text(encoding="utf-8"), encoding="utf-8")
        run_git("init", "-b", "main")
        run_git("remote", "add", "origin", remote_url)
        run_git("add", "README.md", "console.py", "reports.py", "migrations/001_initial.sql")
        run_git("commit", "-m", "Add the scheduled report service and console")
        base_sha = run_git("rev-parse", "HEAD")
        local_tree_sha = run_git("rev-parse", "HEAD^{tree}")

        # Verify remote main state safely before pushing: never force-reset a divergent main unless explicit.
        existing_main_sha: str | None = None
        try:
            ref_info = github_api("GET", f"/repos/{full_repo}/git/ref/heads/main", token)
            existing_main_sha = (ref_info.get("object") or {}).get("sha")
        except RuntimeError as err:
            if "(404)" not in str(err) and "(409)" not in str(err):
                raise

        if existing_main_sha is None:
            run_git("push", "-u", "origin", "main")
        elif existing_main_sha == base_sha:
            pass
        else:
            remote_commit = github_api("GET", f"/repos/{full_repo}/git/commits/{existing_main_sha}", token)
            remote_tree_sha = (remote_commit.get("tree") or {}).get("sha")
            if remote_tree_sha == local_tree_sha:
                run_git("fetch", "origin", "main")
                base_sha = existing_main_sha
            elif allow_reset_main:
                run_git("push", "-u", "origin", "main", "--force")
            else:
                conn.close()
                raise RuntimeError(
                    f"Refusing to overwrite divergent main branch on {full_repo} ({existing_main_sha}); "
                    "pass allow_reset_main=True (--allow-reset-main) only when intentionally resetting a dedicated benchmark repo."
                )

        for spec, cond in planned:
            branch = f"case-{spec.case_id}-{cond}-r{repeat_index}"
            run_git("checkout", "-B", branch, base_sha)
            # Clean any untracked migration from previous case
            for f in (work / "migrations").glob("002_*.sql"):
                f.unlink()
            apply_unified_patch(work, spec.patch_text)
            if cond == "with_snapshot" and spec.evidence_md:
                snap_file = work / "DEPLOYMENT_SNAPSHOT.md"
                snap_file.write_text(spec.evidence_md + "\n", encoding="utf-8")
            else:
                snap_file = work / "DEPLOYMENT_SNAPSHOT.md"
                if snap_file.exists():
                    snap_file.unlink()
            run_git("add", "-A")
            run_git("commit", "-m", spec.title)
            head_sha = run_git("rev-parse", "HEAD")

            remote_branch_sha: str | None = None
            try:
                bref = github_api("GET", f"/repos/{full_repo}/git/ref/heads/{branch}", token)
                remote_branch_sha = (bref.get("object") or {}).get("sha")
            except RuntimeError as err:
                if "(404)" not in str(err) and "(409)" not in str(err):
                    raise

            if remote_branch_sha is None:
                run_git("push", "-u", "origin", branch)
            elif remote_branch_sha == head_sha:
                pass
            else:
                aid_check = make_attempt_id(provider_id, spec.case_id, cond, repeat_index)
                prev_att = conn.execute(
                    "SELECT head_sha FROM attempts WHERE attempt_id = ? AND repo_full_name = ?",
                    (aid_check, full_repo),
                ).fetchone()
                if prev_att and prev_att["head_sha"] == remote_branch_sha:
                    run_git("push", "-u", "origin", branch, f"--force-with-lease=refs/heads/{branch}:{remote_branch_sha}")
                else:
                    conn.close()
                    raise RuntimeError(
                        f"Refusing to overwrite unexpected existing branch {branch} ({remote_branch_sha}) on {full_repo}."
                    )

            pr_title = spec.title if cond == "code_only" else f"{spec.title} [with deployment snapshot]"
            pr_body = build_pr_body(spec, cond)
            existing_prs = github_api("GET", f"/repos/{full_repo}/pulls?state=open&head={org}:{branch}", token)
            if existing_prs:
                pr = existing_prs[0]
            else:
                pr = github_api(
                    "POST",
                    f"/repos/{full_repo}/pulls",
                    token,
                    {
                        "title": pr_title,
                        "head": branch,
                        "base": "main",
                        "body": pr_body,
                    },
                )
            trigger_used = "auto_on_pr_open"
            if provider_id == "copilot" and pr.get("node_id"):
                mutation = """
                mutation($prId: ID!, $botIds: [ID!]) {
                  requestReviews(input: { pullRequestId: $prId, botIds: $botIds }) {
                    pullRequest { id }
                  }
                }
                """
                github_api(
                    "POST",
                    "/graphql",
                    token,
                    {"query": mutation, "variables": {"prId": pr["node_id"], "botIds": ["BOT_kgDOCnlnWA"]}},
                )
                trigger_used = "graphql_requestReviews_BOT_kgDOCnlnWA"
            now_iso = datetime.now(timezone.utc).isoformat()
            aid = upsert_attempt(
                conn,
                provider_id=provider_id,
                case_id=spec.case_id,
                condition=cond,
                repeat_index=repeat_index,
                repo_full_name=full_repo,
                pr_number=pr["number"],
                base_sha=base_sha,
                head_sha=head_sha,
                trigger_kind=trigger_used,
                terminal_status="pending_review",
                opened_at=pr.get("created_at", now_iso),
                notes=pr.get("html_url"),
            )
            provisioned.append({"attempt_id": aid, "pr_number": pr["number"], "html_url": pr.get("html_url")})
            time.sleep(1.0)

    conn.close()
    return provisioned


PROVIDER_TRIGGER_COMMENTS: dict[str, str] = {
    "coderabbit": "@coderabbitai review",
    "gemini-code-assist": "/gemini review",
    "sourcery": "@sourcery-ai review",
    "greptile": "@greptileai",
}

DEFAULT_PROVIDER_IDENTITIES: dict[str, dict[str, set[str]]] = {
    "proofline": {"actor_logins": {"prooflinedev[bot]", "proofline[bot]"}, "app_slugs": {"prooflinedev"}},
    "coderabbit": {"actor_logins": {"coderabbitai[bot]"}, "app_slugs": {"coderabbitai"}},
    "gemini-code-assist": {"actor_logins": {"gemini-code-assist[bot]"}, "app_slugs": {"gemini-code-assist"}},
    "copilot": {"actor_logins": {"copilot-pull-request-reviewer[bot]"}, "app_slugs": {"copilot-pull-request-reviewer"}},
    "sourcery": {"actor_logins": {"sourcery-ai[bot]"}, "app_slugs": {"sourcery-ai"}},
    "greptile": {"actor_logins": {"greptile-apps[bot]"}, "app_slugs": {"greptile-apps"}},
}


def matches_provider_actor(
    provider_id: str,
    login_or_slug: str,
    *,
    actor_kind: str = "user",
    user_id: int | None = None,
    app_id: int | None = None,
    provider_row: dict[str, Any] | None = None,
) -> bool:
    """Match a GitHub user login or app slug strictly for the given actor_kind."""
    if actor_kind not in ("user", "app"):
        raise ValueError(f"Invalid actor_kind {actor_kind!r}; expected 'user' or 'app'.")
    actor = (login_or_slug or "").strip().lower()
    configured_logins: set[str] = set()
    configured_user_ids: set[int] = set()
    configured_slugs: set[str] = set()
    configured_app_ids: set[int] = set()
    if provider_row:
        configured_logins = {x.lower() for x in json.loads(provider_row.get("actor_logins") or "[]")}
        configured_user_ids = {int(x) for x in json.loads(provider_row.get("actor_user_ids") or "[]")}
        configured_slugs = {x.lower() for x in json.loads(provider_row.get("app_slugs") or "[]")}
        configured_app_ids = {int(x) for x in json.loads(provider_row.get("app_ids") or "[]")}
    if not (configured_logins or configured_user_ids or configured_slugs or configured_app_ids):
        defaults = DEFAULT_PROVIDER_IDENTITIES.get(provider_id)
        if not defaults:
            return False
        configured_logins = defaults["actor_logins"]
        configured_slugs = defaults["app_slugs"]

    if actor_kind == "app":
        if configured_app_ids:
            return (
                app_id is not None
                and int(app_id) in configured_app_ids
                and (not configured_slugs or actor in configured_slugs)
            )
        return actor in configured_slugs

    if configured_user_ids:
        return (
            user_id is not None
            and int(user_id) in configured_user_ids
            and (not configured_logins or actor in configured_logins)
        )
    return actor in configured_logins


def trigger_provider_reviews(
    *,
    db_path: Path,
    provider_id: str,
    case_filter: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Explicitly trigger or re-trigger reviews on already-open PRs via bot command or GraphQL."""
    token = resolve_github_token()
    conn = connect_ledger(db_path)
    trusted = get_target_repo(conn, provider_id)
    rows = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM attempts WHERE provider_id = ? AND pr_number IS NOT NULL ORDER BY case_id, condition",
            (provider_id,),
        ).fetchall()
    ]
    verified_repos: set[str] = set()
    triggered: list[dict[str, Any]] = []
    for att in rows:
        if case_filter and att["case_id"] not in case_filter:
            continue
        repo = att["repo_full_name"]
        if repo not in verified_repos:
            if trusted is None or trusted.get("repo_full_name") != repo:
                conn.close()
                raise RuntimeError(
                    f"Refusing to trigger reviews on {repo}: repository is not registered as trusted target for {provider_id!r}."
                )
            repo_info = github_api("GET", f"/repos/{repo}", token)
            if repo_info.get("private") is not True:
                conn.close()
                raise RuntimeError(f"Refusing to trigger reviews on non-private repository {repo}.")
            if int(repo_info["id"]) != int(trusted["github_repo_id"]):
                conn.close()
                raise RuntimeError(
                    f"Refusing to trigger reviews on {repo}: live repo id {repo_info['id']} != registered {trusted['github_repo_id']}."
                )
            verified_repos.add(repo)
        pr_num = att["pr_number"]
        if provider_id == "copilot":
            pr = github_api("GET", f"/repos/{repo}/pulls/{pr_num}", token)
            mutation = """
            mutation($prId: ID!, $botIds: [ID!]) {
              requestReviews(input: { pullRequestId: $prId, botIds: $botIds }) {
                pullRequest { id }
              }
            }
            """
            github_api("POST", "/graphql", token, {"query": mutation, "variables": {"prId": pr["node_id"], "botIds": ["BOT_kgDOCnlnWA"]}})
            triggered.append({"attempt_id": att["attempt_id"], "pr_number": pr_num, "trigger": "graphql_bot_request"})
        elif provider_id in PROVIDER_TRIGGER_COMMENTS:
            cmd_body = PROVIDER_TRIGGER_COMMENTS[provider_id]
            ic = github_api("POST", f"/repos/{repo}/issues/{pr_num}/comments", token, {"body": cmd_body})
            triggered.append({"attempt_id": att["attempt_id"], "pr_number": pr_num, "trigger": cmd_body, "comment_id": ic.get("id")})
        else:
            # Close and reopen PR to fire pull_request.reopened / synchronize webhook for GitHub Apps like Proofline
            github_api("PATCH", f"/repos/{repo}/pulls/{pr_num}", token, {"state": "closed"})
            try:
                time.sleep(1.0)
            finally:
                github_api("PATCH", f"/repos/{repo}/pulls/{pr_num}", token, {"state": "open"})
            triggered.append({"attempt_id": att["attempt_id"], "pr_number": pr_num, "trigger": "pr_reopen_webhook"})
        time.sleep(1.0)
    conn.close()
    return triggered


def collect_provider_reviews(
    *,
    db_path: Path,
    provider_id: str | None = None,
    ignore_authors: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Collect reviews, inline comments, issue comments, and check-run summaries for provisioned PRs."""
    token = resolve_github_token()
    conn = connect_ledger(db_path)
    skip_logins = {a.lower() for a in (ignore_authors or {"paramveersingh-s"})}

    query = "SELECT * FROM attempts WHERE pr_number IS NOT NULL"
    params: list[Any] = []
    if provider_id:
        query += " AND provider_id = ?"
        params.append(provider_id)
    rows = [dict(r) for r in conn.execute(query, params).fetchall()]

    provider_rows = {
        r["provider_id"]: dict(r)
        for r in conn.execute("SELECT * FROM providers").fetchall()
    }
    collected_summary: list[dict[str, Any]] = []
    raw_dir = ROOT / "results" / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)

    for att in rows:
        aid = att["attempt_id"]
        repo = att["repo_full_name"]
        pr_num = att["pr_number"]
        head_sha = att["head_sha"]
        prov_row = provider_rows.get(att["provider_id"])

        try:
            reviews = github_api_paginated(f"/repos/{repo}/pulls/{pr_num}/reviews", token)
            review_comments = github_api_paginated(f"/repos/{repo}/pulls/{pr_num}/comments", token)
            issue_comments = github_api_paginated(f"/repos/{repo}/issues/{pr_num}/comments", token)
            check_runs_resp = github_api("GET", f"/repos/{repo}/commits/{head_sha}/check-runs?per_page=100", token)
            check_runs = check_runs_resp.get("check_runs", []) if isinstance(check_runs_resp, dict) else []
        except RuntimeError as exc:
            collected_summary.append({"attempt_id": aid, "pr_number": pr_num, "terminal_status": "fetch_error", "error": str(exc)})
            continue

        proofline_cli_result = None
        proofline_cli_error = None
        if (
            att["provider_id"] == "proofline"
            and re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo)
            and shutil.which("proofline") is not None
        ):
            try:
                pl_proc = subprocess.run(
                    ["proofline", "findings", "--repo", repo, "--pr", str(int(pr_num)), "--json"],
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=60,
                )
                raw_pl = (pl_proc.stdout or "").strip()
                if raw_pl.startswith("{"):
                    try:
                        proofline_cli_result = json.loads(raw_pl)
                    except json.JSONDecodeError:
                        proofline_cli_result = None
            except (subprocess.TimeoutExpired, OSError) as exc:
                proofline_cli_error = f"{type(exc).__name__}: {exc}"
                print(f"[warn] Optional proofline CLI enrichment failed for {aid}: {proofline_cli_error}", file=sys.stderr)

        collected_at = datetime.now(timezone.utc).isoformat()
        bundle: dict[str, Any] = {
            "attempt_id": aid,
            "repo_full_name": repo,
            "pr_number": pr_num,
            "base_sha": att["base_sha"],
            "head_sha": head_sha,
            "collected_at": collected_at,
            "reviews": reviews,
            "review_comments": review_comments,
            "issue_comments": issue_comments,
            "check_runs": check_runs,
            "proofline_cli_result": proofline_cli_result,
        }
        if proofline_cli_error is not None:
            bundle["proofline_cli_error"] = proofline_cli_error
        raw_bytes = json.dumps(bundle, indent=2, sort_keys=True).encode("utf-8")
        raw_sha256 = hashlib.sha256(raw_bytes).hexdigest()

        safe_base = aid.replace(":", "_")
        existing_captures = conn.execute(
            "SELECT count(*) FROM collection_captures WHERE attempt_id = ?",
            (aid,),
        ).fetchone()[0]
        seq = int(existing_captures) + 1
        while True:
            candidate = raw_dir / (f"{safe_base}.json" if seq == 1 else f"{safe_base}_capture{seq:03d}.json")
            try:
                with open(candidate, "xb") as fh:
                    fh.write(raw_bytes)
                break
            except FileExistsError:
                seq += 1
        raw_path = candidate
        rel_raw_path = str(raw_path.relative_to(ROOT))
        capture_seq = record_collection_capture(
            conn,
            attempt_id=aid,
            collected_at=collected_at,
            raw_payload_path=rel_raw_path,
            raw_payload_sha256=raw_sha256,
        )

        timestamps: list[str] = []
        new_comments = 0
        quota_hit = False
        provider_errored = False
        substantive_count = 0

        QUOTA_EXHAUSTED_PHRASES = (
            "rate limit exceeded",
            "insufficient remaining quota",
            "quota exceeded",
            "trial expired",
            "credits exhausted",
            "no credits remain",
            "upgrade your plan",
        )

        # Ingest top-level PR reviews matching current head_sha
        for rev in reviews:
            rev_commit = rev.get("commit_id")
            if rev_commit and rev_commit != head_sha:
                continue
            user = rev.get("user") or {}
            login = user.get("login", "unknown")
            uid = user.get("id")
            if login.lower() in skip_logins or not matches_provider_actor(
                att["provider_id"], login, actor_kind="user", user_id=uid, provider_row=prov_row
            ):
                continue
            body = (rev.get("body") or "").strip()
            ts = rev.get("submitted_at") or datetime.now(timezone.utc).isoformat()
            timestamps.append(ts)
            if not body:
                continue
            if any(q in body.lower() for q in QUOTA_EXHAUSTED_PHRASES):
                quota_hit = True
            else:
                substantive_count += 1
            cuid = f"review:{aid}:{rev['id']}"
            if ingest_raw_comment(
                conn,
                comment_uid=cuid,
                attempt_id=aid,
                source_kind="pull_request_review",
                author_login=login,
                created_at=ts,
                body=body,
                html_url=rev.get("html_url"),
            ):
                new_comments += 1
                create_or_update_claim(conn, claim_id=cuid, attempt_id=aid, comment_uid=cuid, raw_text=body)

        # Ingest inline diff review comments
        for rc in review_comments:
            user = rc.get("user") or {}
            login = user.get("login", "unknown")
            uid = user.get("id")
            if login.lower() in skip_logins or not matches_provider_actor(
                att["provider_id"], login, actor_kind="user", user_id=uid, provider_row=prov_row
            ):
                continue
            body = (rc.get("body") or "").strip()
            ts = rc.get("created_at") or datetime.now(timezone.utc).isoformat()
            timestamps.append(ts)
            if not body:
                continue
            substantive_count += 1
            cuid = f"inline:{aid}:{rc['id']}"
            if ingest_raw_comment(
                conn,
                comment_uid=cuid,
                attempt_id=aid,
                source_kind="inline_review_comment",
                author_login=login,
                created_at=ts,
                body=body,
                path=rc.get("path"),
                line=rc.get("line") or rc.get("original_line"),
                html_url=rc.get("html_url"),
            ):
                new_comments += 1
                create_or_update_claim(conn, claim_id=cuid, attempt_id=aid, comment_uid=cuid, raw_text=body)

        # Ingest PR issue comments
        for ic in issue_comments:
            user = ic.get("user") or {}
            login = user.get("login", "unknown")
            uid = user.get("id")
            if login.lower() in skip_logins or not matches_provider_actor(
                att["provider_id"], login, actor_kind="user", user_id=uid, provider_row=prov_row
            ):
                continue
            body = (ic.get("body") or "").strip()
            ts = ic.get("created_at") or datetime.now(timezone.utc).isoformat()
            timestamps.append(ts)
            if not body:
                continue
            if any(q in body.lower() for q in QUOTA_EXHAUSTED_PHRASES):
                quota_hit = True
            else:
                substantive_count += 1
            cuid = f"issue:{aid}:{ic['id']}"
            if ingest_raw_comment(
                conn,
                comment_uid=cuid,
                attempt_id=aid,
                source_kind="issue_comment",
                author_login=login,
                created_at=ts,
                body=body,
                html_url=ic.get("html_url"),
            ):
                new_comments += 1
                create_or_update_claim(conn, claim_id=cuid, attempt_id=aid, comment_uid=cuid, raw_text=body)

        # Ingest completed check-run summaries from non-GitHub-Actions reviewer apps
        for cr in check_runs:
            app_obj = cr.get("app") or {}
            app_slug = (app_obj.get("slug") or "").lower()
            app_id = app_obj.get("id")
            if app_slug in ("github-actions", "") or not matches_provider_actor(
                att["provider_id"], app_slug, actor_kind="app", app_id=app_id, provider_row=prov_row
            ):
                continue
            if cr.get("status") != "completed":
                continue
            ts = cr.get("completed_at") or cr.get("started_at") or datetime.now(timezone.utc).isoformat()
            timestamps.append(ts)
            out = cr.get("output") or {}
            title = (out.get("title") or "").strip()
            summary_text = "\n\n".join(filter(None, [title, out.get("summary"), out.get("text")])).strip()
            conclusion = (cr.get("conclusion") or "").lower()
            if (
                conclusion in ("cancelled", "timed_out", "action_required")
                or title.lower() == "errored"
                or "failed to review your pull request" in summary_text.lower()
                or "review cancelled" in summary_text.lower()
            ):
                provider_errored = True
            if summary_text:
                if any(q in summary_text.lower() for q in QUOTA_EXHAUSTED_PHRASES):
                    quota_hit = True
                cuid = f"check:{aid}:{cr['id']}"
                if ingest_raw_comment(
                    conn,
                    comment_uid=cuid,
                    attempt_id=aid,
                    source_kind=f"check_run:{app_slug}",
                    author_login=app_slug,
                    created_at=ts,
                    body=summary_text,
                    html_url=cr.get("html_url"),
                ):
                    new_comments += 1
                    create_or_update_claim(conn, claim_id=cuid, attempt_id=aid, comment_uid=cuid, raw_text=summary_text)

        # Ingest structured Proofline CLI findings (`proofline.review-result.v1`) when available
        if isinstance(proofline_cli_result, dict) and att["provider_id"] == "proofline":
            rev_obj = proofline_cli_result.get("review") or {}
            ca = rev_obj.get("code_assessment") or {}
            ts = rev_obj.get("completed_at") or rev_obj.get("created_at") or datetime.now(timezone.utc).isoformat()
            timestamps.append(ts)
            for idx, fnd in enumerate(ca.get("findings") or []):
                substantive_count += 1
                fbody = json.dumps(fnd, ensure_ascii=False)
                cuid = f"proofline_finding:{aid}:{rev_obj.get('id','run')}:{idx}"
                if ingest_raw_comment(
                    conn,
                    comment_uid=cuid,
                    attempt_id=aid,
                    source_kind="proofline_cli_finding",
                    author_login="proofline",
                    created_at=ts,
                    body=fbody,
                    html_url=proofline_cli_result.get("review_url"),
                ):
                    new_comments += 1
                    create_or_update_claim(conn, claim_id=cuid, attempt_id=aid, comment_uid=cuid, raw_text=fbody)
            inc = rev_obj.get("incomplete_causes") or []
            if inc:
                ibody = f"Proofline CLI outcome={proofline_cli_result.get('outcome')} incomplete_causes={inc} code_assessment_status={ca.get('status')} incompleteness_kind={ca.get('incompleteness_kind')}"
                cuid = f"proofline_status:{aid}:{rev_obj.get('id','run')}"
                if ingest_raw_comment(
                    conn,
                    comment_uid=cuid,
                    attempt_id=aid,
                    source_kind="proofline_cli_status",
                    author_login="proofline",
                    created_at=ts,
                    body=ibody,
                    html_url=proofline_cli_result.get("review_url"),
                ):
                    new_comments += 1
                    create_or_update_claim(conn, claim_id=cuid, attempt_id=aid, comment_uid=cuid, raw_text=ibody)

        total_stored = conn.execute(
            "SELECT count(*) FROM raw_comments WHERE attempt_id = ? AND is_duplicate_delivery = 0",
            (aid,),
        ).fetchone()[0]
        if quota_hit:
            term_status = "quota_stopped"
        elif provider_errored and substantive_count == 0:
            term_status = "error"
        elif total_stored > 0:
            term_status = "completed"
        elif timestamps:
            term_status = "completed_quiet"
        else:
            term_status = att["terminal_status"]

        first_ts = min(timestamps) if timestamps else att.get("first_response_at")
        last_ts = max(timestamps) if timestamps else att.get("completed_at")
        upsert_attempt(
            conn,
            provider_id=att["provider_id"],
            case_id=att["case_id"],
            condition=att["condition"],
            repeat_index=att["repeat_index"],
            repo_full_name=repo,
            pr_number=pr_num,
            base_sha=att["base_sha"],
            head_sha=head_sha,
            trigger_kind=att["trigger_kind"],
            terminal_status=term_status,
            opened_at=att.get("opened_at"),
            first_response_at=first_ts,
            completed_at=last_ts,
            raw_payload_path=rel_raw_path,
            raw_payload_sha256=raw_sha256,
            notes=att.get("notes"),
        )
        collected_summary.append(
            {
                "attempt_id": aid,
                "pr_number": pr_num,
                "capture_seq": capture_seq,
                "terminal_status": term_status,
                "unique_comments": total_stored,
                "new_comments": new_comments,
                "raw_sha256": raw_sha256[:16],
            }
        )

    conn.close()
    return collected_summary
