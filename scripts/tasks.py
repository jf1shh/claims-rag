"""One-command tasks for the steps that used to be typed by hand.

Run it through the wrappers at the repository root, from any shell:

    ./run check              # Linux/macOS (bash, fish, zsh): what CI's pytest job runs
    ./run check --postgres   # plus CI's postgres job, in a throwaway pgvector container
    ./run eval               # golden eval: answers, separate judge, scores
    ./run release v2.2.0     # checks, then `gh release create` on origin/main

    .\\run.ps1 check         # Windows PowerShell
    run.bat check            # Windows cmd

Standard library only, so `release` works before a virtual environment exists.
Every command prints what it runs; nothing here needs shell syntax from the caller.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EVAL_ENV_FILE = ROOT / ".eval.env"
RELEASE_NOTES_DIR = ROOT / "docs" / "releases"
PG_IMAGE = "pgvector/pgvector:pg16"
OK_CONCLUSIONS = {"success", "skipped", "neutral"}


# ---------------------------------------------------------------- helpers

def say(message: str) -> None:
    print(f"\n==> {message}", flush=True)


def fail(message: str, code: int = 2) -> int:
    print(f"error: {message}", file=sys.stderr)
    return code


def run(cmd: list[str], *, env: dict | None = None, check: bool = False, capture: bool = False):
    print("   $ " + shlex.join(cmd), flush=True)
    return subprocess.run(cmd, cwd=ROOT, env=env, check=check, text=True,
                          capture_output=capture)


def in_venv() -> bool:
    return sys.prefix != getattr(sys, "base_prefix", sys.prefix)


def require_venv() -> int | None:
    if in_venv():
        return None
    return fail("no project virtual environment found (.venv). Create it first, as in CONTRIBUTING.md.")


def load_env_file(path: Path, environ: dict) -> list[str]:
    """Add KEY=VALUE lines from `path` to `environ` without overriding what is already set.

    Shell-agnostic on purpose: fish, bash and PowerShell all disagree on `export`.
    Returns the names that were set (never the values, which can be keys).
    """
    if not path.is_file():
        return []
    added = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        key, sep, value = line.partition("=")
        key = key.strip()
        if not sep or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key not in environ:
            environ[key] = value
            added.append(key)
    return added


def free_path(directory: Path, stem: str, suffix: str = ".json") -> Path:
    """`stem.json`, or `stem-2.json`, `stem-3.json`... so a second run never overwrites the first."""
    candidate = directory / f"{stem}{suffix}"
    n = 2
    while candidate.exists():
        candidate = directory / f"{stem}-{n}{suffix}"
        n += 1
    return candidate


def http_ok(url: str, timeout: float = 3.0) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:  # noqa: S310 - local URLs only
            return 200 <= response.status < 300
    except (urllib.error.URLError, OSError, ValueError):
        return False


# ---------------------------------------------------------------- check

class Steps:
    def __init__(self) -> None:
        self.results: list[tuple[str, bool, float]] = []

    def step(self, name: str, cmd: list[str], env: dict) -> bool:
        say(name)
        start = time.time()
        ok = run(cmd, env=env).returncode == 0
        self.results.append((name, ok, time.time() - start))
        return ok

    def report(self) -> int:
        print("\n" + "=" * 60)
        for name, ok, seconds in self.results:
            print(f"  {'PASS' if ok else 'FAIL'}  {seconds:7.1f}s  {name}")
        failed = [name for name, ok, _ in self.results if not ok]
        print("=" * 60)
        print("All checks passed." if not failed else f"{len(failed)} check(s) failed.")
        return 1 if failed else 0


def ci_env(empty_model_cache: bool) -> tuple[dict, tempfile.TemporaryDirectory | None]:
    env = dict(os.environ)
    env["HF_HUB_OFFLINE"] = "1"
    env["TRANSFORMERS_OFFLINE"] = "1"
    cache = None
    if empty_model_cache:
        cache = tempfile.TemporaryDirectory(prefix="claimsrag-hf-")
        env["HF_HOME"] = cache.name
    return env, cache


def start_postgres(name: str, port: int) -> str | None:
    if not shutil.which("docker"):
        return None
    run(["docker", "rm", "-f", name], capture=True)
    for attempt in range(3):
        if run(["docker", "pull", PG_IMAGE]).returncode == 0:
            break
        time.sleep(10 * (attempt + 1))
    else:
        return None
    started = run(["docker", "run", "-d", "--name", name, "-p", f"127.0.0.1:{port}:5432",
                   "-e", "POSTGRES_USER=postgres", "-e", "POSTGRES_PASSWORD=postgres",
                   "-e", "POSTGRES_DB=rag", PG_IMAGE])
    if started.returncode != 0:
        return None
    for _ in range(30):
        ready = subprocess.run(["docker", "exec", name, "pg_isready", "-U", "postgres", "-h", "localhost"],
                               capture_output=True)
        if ready.returncode == 0:
            return f"postgresql://postgres:postgres@127.0.0.1:{port}/rag"
        time.sleep(2)
    return None


def cmd_check(args) -> int:
    if (missing := require_venv()) is not None:
        return missing
    py = sys.executable
    env, cache = ci_env(args.empty_model_cache)
    steps = Steps()
    try:
        steps.step("Lint (ruff)", [py, "-m", "ruff", "check", "."], env)
        if args.quick:
            steps.step("Unit tests (stop at first failure)", [py, "-m", "pytest", "tests/", "-q", "-x"], env)
            return steps.report()
        steps.step("Foundation gates", [py, "scripts/run_foundation_gates.py", "--mode", "gate"], env)
        steps.step("Unit tests", [py, "-m", "pytest", "tests/", "-q"], env)
        steps.step("Retrieval parity self-check", [py, "eval/parity_runner.py"], env)
        if args.postgres:
            run_postgres_job(steps, py, env, args.pg_port)
        return steps.report()
    finally:
        if cache is not None:
            cache.cleanup()


def run_postgres_job(steps: Steps, py: str, env: dict, port: int) -> None:
    name = f"claimsrag-pg-check-{os.getpid()}"
    say(f"Start Postgres ({PG_IMAGE}) on port {port}")
    dsn = start_postgres(name, port)
    try:
        if dsn is None:
            steps.results.append(("Start Postgres (needs Docker)", False, 0.0))
            return
        pg_env = dict(env)
        pg_env["POSTGRES_DSN"] = dsn
        # The drill needs the server's own major version of pg_dump/pg_restore (see tests.yml).
        pg_env["PG_DUMP_COMMAND"] = f"docker exec -i -e PGPASSWORD {name} pg_dump"
        pg_env["PG_RESTORE_COMMAND"] = f"docker exec -i -e PGPASSWORD {name} pg_restore"
        steps.step("Postgres: full test suite", [py, "-m", "pytest", "tests/", "-q"], pg_env)
        steps.step("Postgres: parity vs SQLite",
                   [py, "eval/parity_runner.py", "--backend-b", "postgres", "--tolerance", "0.9"], pg_env)
        hnsw = [py, "scripts/measure_hnsw_recall.py", "--postgres-dsn", dsn, "--count", "20000",
                "--tenants", "8", "--clusters", "100", "--queries", "25", "--measure-tenants", "4"]
        steps.step("Postgres: HNSW recall, shared table",
                   hnsw[:4] + ["--seed"] + hnsw[4:] + ["--min-recall", "0.9", "--max-fallback-share", "0.05",
                                                       "--require-index"], pg_env)
        steps.step("Postgres: HNSW with retired documents",
                   hnsw + ["--retire-share", "0.3", "--min-related-recall", "0.9",
                           "--max-fallback-share", "0.05"], pg_env)
        steps.step("Postgres: HNSW index forced, retired documents",
                   hnsw + ["--retire-share", "0.3", "--force-index", "--require-index",
                           "--min-related-recall", "0.9", "--max-fallback-share", "0.05"], pg_env)
    finally:
        run(["docker", "rm", "-f", name], capture=True)


# ---------------------------------------------------------------- eval

def judge_problems(environ: dict) -> list[str]:
    """What is missing for a scored run with a judge on another endpoint. Empty when ready."""
    problems = []
    base_url = environ.get("EVAL_JUDGE_BASE_URL", "")
    if not base_url:
        return problems
    if not environ.get("EVAL_JUDGE_MODEL"):
        problems.append("EVAL_JUDGE_MODEL is not set (the judge's model id).")
    local = re.match(r"https?://(127\.0\.0\.1|localhost|\[::1\])(:|/|$)", base_url) is not None
    if not local:
        if not environ.get("EVAL_JUDGE_API_KEY"):
            problems.append("EVAL_JUDGE_API_KEY is not set (the judge endpoint's key).")
        if not base_url.startswith("https://"):
            problems.append("EVAL_JUDGE_BASE_URL must be https:// for a judge on another machine.")
        if environ.get("EVAL_JUDGE_ALLOW_REMOTE") != "synthetic-corpus-only":
            problems.append("EVAL_JUDGE_ALLOW_REMOTE=synthetic-corpus-only is not set. A remote judge is sent "
                            "the questions, passages and answers: set it only when the app serves the "
                            "synthetic corpus.")
    return problems


def start_app(port: int, log_path: Path) -> subprocess.Popen:
    cmd = [sys.executable, "-m", "uvicorn", "backend.app:app", "--port", str(port)]
    # The child gets its own copy of the log handle, so the parent can close its one.
    with open(log_path, "w", encoding="utf-8") as log:
        print("   $ " + shlex.join(cmd) + f"  (log: {log_path})")
        return subprocess.Popen(cmd, cwd=ROOT, stdout=log, stderr=subprocess.STDOUT)


def cmd_eval(args) -> int:
    if (missing := require_venv()) is not None:
        return missing
    environ = dict(os.environ)
    added = load_env_file(Path(args.env_file), environ)
    if added:
        print(f"Loaded from {args.env_file}: {', '.join(sorted(added))}")
    if args.repeats:
        environ["EVAL_JUDGE_REPEATS"] = str(args.repeats)

    sys.path.insert(0, str(ROOT / "eval"))
    import run_eval  # noqa: E402 - needs the venv's requests and ragas

    say("Preflight")
    try:
        generator = run_eval.get_loaded_model()
    except Exception as exc:  # noqa: BLE001 - any failure here means "fix Lemonade first"
        return fail(f"Lemonade at {run_eval.LM_STUDIO_URL} is not ready: {exc}")
    print(f"   generator model loaded: {generator}")

    remote_judge = bool(environ.get("EVAL_JUDGE_BASE_URL"))
    problems = judge_problems(environ)
    if problems:
        print("\nThe judge is not configured:")
        for p in problems:
            print(f"  - {p}")
        print(f"\nPut the settings in {EVAL_ENV_FILE.name} (gitignored; copy .eval.env.example).")
        return 2
    if remote_judge:
        print(f"   judge: {environ['EVAL_JUDGE_MODEL']} at {environ['EVAL_JUDGE_BASE_URL']}")
    else:
        print("   judge: the local server, after you swap models between the two stages")
        if not sys.stdin.isatty():
            return fail("a local judge needs a model swap mid-run; run this from a terminal, or set "
                        f"EVAL_JUDGE_BASE_URL in {EVAL_ENV_FILE.name}.")

    app_url = run_eval.APP_URL.rstrip("/")
    app = None
    if http_ok(f"{app_url}/health/live"):
        print(f"   app: already running at {app_url}")
    elif args.no_start_app:
        return fail(f"the app is not running at {app_url} (and --no-start-app was given).")
    else:
        port = urllib.parse.urlsplit(app_url).port or 8000
        say(f"Starting the app on port {port}")
        app = start_app(port, ROOT / "eval" / "app-eval.log")
        for _ in range(180):
            if http_ok(f"{app_url}/health/live"):
                break
            if app.poll() is not None:
                return fail("the app exited during startup; see eval/app-eval.log.")
            time.sleep(1)
        else:
            app.terminate()
            return fail("the app did not answer /health/live within 3 minutes; see eval/app-eval.log.")
        print(f"   app: up at {app_url}")

    stamp = date.today().isoformat() + ("" if args.group == "golden" else f"-{args.group}")
    answers = free_path(ROOT / "eval", f"answers-{stamp}")
    results = free_path(ROOT / "eval", f"results-{stamp}")
    scope = ["--group", args.group] + (["--ids", args.ids] if args.ids else [])
    py = sys.executable
    try:
        say("Stage 1: answers (generator)")
        if run([py, "eval/run_eval.py", "--stage", "answers", "--answers", str(answers), *scope],
               env=environ).returncode != 0:
            return fail("stage 1 failed; nothing was judged.", 1)
    finally:
        if app is not None:
            say("Stopping the app started for this run")
            app.terminate()
            try:
                app.wait(timeout=20)
            except subprocess.TimeoutExpired:
                app.kill()

    if not remote_judge:
        input(f"\nLoad the JUDGE model in Lemonade now (not {generator}), then press Enter... ")
        judge_model = run_eval.get_loaded_model()
        if judge_model == generator:
            return fail(f"{generator} is still loaded. Re-run the judge stage after swapping:\n"
                        f"  ./run eval --judge-only {answers.relative_to(ROOT)}")

    return judge_stage(py, environ, answers, results, args.compare)


def judge_stage(py: str, environ: dict, answers: Path, results: Path, compare: str | None) -> int:
    say("Stage 2: judge (must not be the generator)")
    if run([py, "eval/run_eval.py", "--stage", "judge", "--answers", str(answers), "--out", str(results),
            "--require-separate-judge"], env=environ).returncode != 0:
        return fail(f"stage 2 failed. The answers are kept; retry with: ./run eval --judge-only {answers}", 1)
    code = judging_failures(json.loads(results.read_text(encoding="utf-8")).get("summary", {}))
    if compare and code == 0:
        say(f"Compare with {compare}")
        md = results.with_suffix(".compare.md")
        code = run([py, "eval/compare_runs.py", compare, str(results), "--md", str(md)], env=environ).returncode
        print(f"   comparison written to {md.relative_to(ROOT)}")
    print(f"\nAnswers: {answers.relative_to(ROOT)}\nResults: {results.relative_to(ROOT)}")
    return code


def judging_failures(summary: dict) -> int:
    """Print failed judgings. 1 when a metric has no score at all (a dead judge looks like a run)."""
    samples = summary.get("metric_samples") or {}
    failed = {k: v for k, v in samples.items() if v.get("failed")}
    if not failed:
        return 0
    print("\nJudgings that failed (left out of the averages, not counted as zero):")
    for key, v in failed.items():
        print(f"  {key}: {v['failed']} failed, {v['scored']} scored")
    if any(not v.get("scored") for v in samples.values()):
        print("A metric has no score at all: check the judge endpoint and key, then retry with --judge-only.")
        return 1
    return 0


def cmd_eval_entry(args) -> int:
    if args.judge_only:
        if (missing := require_venv()) is not None:
            return missing
        environ = dict(os.environ)
        load_env_file(Path(args.env_file), environ)
        if args.repeats:
            environ["EVAL_JUDGE_REPEATS"] = str(args.repeats)
        if problems := judge_problems(environ):
            return fail("the judge is not configured:\n  - " + "\n  - ".join(problems))
        answers = Path(args.judge_only).resolve()
        stem = answers.stem.replace("answers-", "results-", 1)
        return judge_stage(sys.executable, environ, answers, free_path(ROOT / "eval", stem), args.compare)
    return cmd_eval(args)


# ---------------------------------------------------------------- release

SEMVER_BODY = r"[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"


def normalise_version(raw: str) -> str | None:
    match = re.fullmatch(rf"v?({SEMVER_BODY})", raw.strip(), re.ASCII)
    version = f"v{match.group(1)}" if match else None
    return version if version and len(version) <= 128 else None  # the version is also an image tag


def unfinished_checks(check_runs: list[dict]) -> list[str]:
    """Names of check runs that are not finished green. Empty means the commit is releasable."""
    bad = []
    for check in check_runs:
        if check.get("status") != "completed":
            bad.append(f"{check.get('name')}: {check.get('status')}")
        elif check.get("conclusion") not in OK_CONCLUSIONS:
            bad.append(f"{check.get('name')}: {check.get('conclusion')}")
    return bad


def gh_json(path: str):
    """GET a GitHub API path with gh. Returns (status_ok, parsed_json_or_text)."""
    result = subprocess.run(["gh", "api", path], cwd=ROOT, capture_output=True, text=True)
    if result.returncode != 0:
        return False, (result.stderr or result.stdout).strip()
    return True, json.loads(result.stdout) if result.stdout.strip() else None


def repo_slug() -> str | None:
    url = subprocess.run(["git", "remote", "get-url", "origin"], cwd=ROOT,
                         capture_output=True, text=True).stdout.strip()
    match = re.search(r"github\.com[:/]([^/]+/[^/]+?)(?:\.git)?$", url)
    return match.group(1) if match else None


def release_doc_errors(version, metadata, files):
    """Check the current release markers, not historical mentions of older versions."""
    errors = []
    if metadata.get("version") != version or not str(metadata.get("title", "")).startswith(f"ClaimsRAG {version} "):
        errors.append(f"Update the version and title in docs/release.json for {version}.")
    topics = metadata.get("topics")
    if (not isinstance(topics, list) or not 1 <= len(topics) <= 20
            or not all(isinstance(t, str) and re.fullmatch(r"[a-z0-9][a-z0-9-]{0,49}", t) for t in topics)
            or len(set(topics)) != len(topics)):
        errors.append("Set 1 to 20 distinct GitHub topics in docs/release.json.")
    for key in ("description", "homepage"):
        if not isinstance(metadata.get(key), str) or not metadata[key].strip():
            errors.append(f"Set {key} in docs/release.json.")
    for path in ("README.md", "docs/current-state.md", f"docs/releases/{version}.md"):
        text = files.get(path, "")
        marker = re.search(rf"\bv{SEMVER_BODY}(?![0-9A-Za-z_-]|\.\.)", text, re.ASCII)
        if not marker or marker.group() != version:
            errors.append(f"Make {version} the first release mentioned in {path}.")
    releases = re.findall(r"^## Release (v\S+)", files.get("docs/build-history.md", ""), re.MULTILINE)
    if not releases or releases[-1] != version:
        errors.append(f"Append a '## Release {version}' entry to docs/build-history.md.")
    return errors


def github_doc_errors(metadata, live):
    errors = [f"GitHub {key} differs from docs/release.json."
              for key in ("description", "homepage") if metadata[key] != live.get(key)]
    if sorted(metadata["topics"]) != sorted(live.get("topics") or []):
        errors.append("GitHub topics differ from docs/release.json.")
    return errors


def check_release_docs(version):
    paths = ["README.md", "docs/current-state.md", "docs/build-history.md",
             f"docs/releases/{version}.md"]
    try:
        metadata = json.loads((ROOT / "docs/release.json").read_text(encoding="utf-8"))
        if not isinstance(metadata, dict):
            raise ValueError("docs/release.json must contain an object")
        files = {p: (ROOT / p).read_text(encoding="utf-8") for p in paths}
    except (OSError, ValueError) as exc:
        return {}, [str(exc)]
    errors = release_doc_errors(version, metadata, files)
    tracked = run(["git", "ls-files", "-z"], capture=True, check=True).stdout.split("\0")
    links = re.findall(r"\]\(([^)\s]+)\)", files["README.md"])
    for link in links:
        url = urllib.parse.urlsplit(link)
        if url.scheme or not url.path:
            continue
        path = urllib.parse.unquote(url.path).removeprefix("./")
        if path not in tracked or not (ROOT / path).is_file():
            errors.append(f"Missing tracked README link target: {path}")
    print(f"   {sum(p.endswith('.md') for p in tracked)} Markdown files. "
          "Review changed features against docs/release-checklist.md.")
    return metadata, errors


def cmd_release(args) -> int:
    version = normalise_version(args.version)
    if version is None:
        return fail(f"{args.version!r} is not a version like v2.2.0.")
    if not shutil.which("git"):
        return fail("Git is required to check tracked documentation.")
    metadata, problems = check_release_docs(version)
    if problems:
        return fail("Release documentation needs attention:\n  - " + "\n  - ".join(problems))
    if args.docs_only:
        print(f"Local release documentation checks passed for {version}. GitHub was not contacted.")
        return 0
    if not shutil.which("gh"):
        return fail("needs git and the GitHub CLI (gh), signed in with `gh auth login`.")
    repo = repo_slug()
    if repo is None:
        return fail("origin is not a GitHub remote.")

    notes = Path(args.notes) if args.notes else RELEASE_NOTES_DIR / f"{version}.md"
    if not notes.is_file() or not notes.read_text(encoding="utf-8").strip():
        return fail(f"release notes not found or empty: {notes}\n"
                    f"Write them to docs/releases/{version}.md, or pass --notes FILE.")

    say(f"Checking {repo} for {version}")
    if run(["git", "fetch", "--quiet", "origin", args.target]).returncode != 0:
        return fail(f"could not fetch origin/{args.target}.")
    sha = run(["git", "rev-parse", "FETCH_HEAD"], capture=True).stdout.strip()
    subject = run(["git", "log", "-1", "--format=%s", sha], capture=True).stdout.strip()
    print(f"   target: origin/{args.target} = {sha[:7]} {subject}")

    # Check what will ship, even when invoked from another branch or with --yes.
    if run(["git", "diff", "--quiet", sha, "--", "*.md", "docs/release.json", "assets/"]).returncode:
        return fail("Local documentation or images differ from the target. Check out the reviewed revision.")
    ok, remote = gh_json(f"repos/{repo}")
    if not ok or not isinstance(remote, dict):
        return fail("Could not verify GitHub repository details.")
    if problems := github_doc_errors(metadata, remote):
        return fail("\n".join(problems))

    exists, _ = gh_json(f"repos/{repo}/git/ref/tags/{version}")
    if exists:
        return fail(f"tag {version} already exists on GitHub. Pick the next version.")
    has_release, _ = gh_json(f"repos/{repo}/releases/tags/{version}")
    if has_release:
        return fail(f"a release named {version} already exists.")
    print(f"   {version}: no tag or release yet")

    if args.skip_ci_check:
        print("   CI check skipped (--skip-ci-check)")
    else:
        ok, data = gh_json(f"repos/{repo}/commits/{sha}/check-runs?per_page=100")
        if not ok:
            return fail(f"could not read CI results for {sha[:7]}: {data}")
        runs = data.get("check_runs", [])
        if not runs:
            return fail(f"no CI results on {sha[:7]} yet. Wait for CI, or pass --skip-ci-check.")
        if bad := unfinished_checks(runs):
            return fail(f"CI on {sha[:7]} is not green:\n  - " + "\n  - ".join(bad))
        print(f"   CI: {len(runs)} check runs green on {sha[:7]}")

    title = args.title or metadata["title"]
    cmd = ["gh", "release", "create", version, "--repo", repo, "--target", sha,
           "--title", title, "--notes-file", str(notes)]
    if args.draft:
        cmd.append("--draft")
    if args.dry_run:
        print("\nDry run. Would run:\n   $ " + shlex.join(cmd))
        return 0
    if not args.yes:
        answer = input(f"\nPublish {title} at {sha[:7]} with notes from {notes}? [y/N] ")
        if answer.strip().lower() not in {"y", "yes"}:
            print("Not published.")
            return 1
    say("Publishing")
    if run(cmd).returncode != 0:
        return fail("gh release create failed; nothing else was changed.", 1)
    ok, data = gh_json(f"repos/{repo}/releases/tags/{version}")
    if ok:
        print(f"\nPublished: {data.get('html_url')}")
        if not args.draft:
            print("The signed container image follows in about 15 minutes: "
                  f"https://github.com/{repo}/actions/workflows/release-image.yml")
    return 0


def cmd_mcp(args) -> int:
    """Run the read-only stdio MCP server or print client setup snippets."""
    if args.action == "setup":
        cmd = [sys.executable, "-m", "backend.mcp_server", "setup", "--client", args.client]
        return subprocess.run(cmd, cwd=ROOT, check=False).returncode
    if err := require_venv():
        return err
    cmd = [sys.executable, "-m", "backend.mcp_server"]
    if args.role is not None:
        cmd.extend(["--role", args.role])
    if args.subject is not None:
        cmd.extend(["--subject", args.subject])
    return subprocess.run(cmd, cwd=ROOT, check=False).returncode


# ---------------------------------------------------------------- main

def cmd_feedback(args):
    if (missing := require_venv()) is not None:
        return missing
    sys.path.insert(0, str(ROOT))
    from scripts import focus, lean_score, progress
    try:
        return {"focus": focus, "score": lean_score, "progress": progress}[args.command].main(args)
    except (OSError, ValueError, RuntimeError, KeyError) as exc:
        return fail(str(exc)[:350])


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="run", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)

    focus = sub.add_parser("focus", help="offline tests selected by edits and local history")
    focus.add_argument("--plan", action="store_true", help="show selection without running")
    focus.add_argument("--all", action="store_true", help="force all test files and refresh timing history")
    focus.set_defaults(func=cmd_feedback)

    progress = sub.add_parser("progress", help="rank recurring weak cases across saved independent runs")
    progress.add_argument("--limit", type=int, choices=range(1, 21), default=5)
    progress.set_defaults(func=cmd_feedback)

    score = sub.add_parser("score", help="incremental development scoring with a separate local judge")
    score.add_argument("answers", type=Path, help="saved eval answers JSON")
    score.add_argument("--ids", help="comma-separated question IDs")
    score.add_argument("--fresh", action="store_true", help="ignore cached scores and refresh selected rows")
    score.add_argument("--revision", default="default", help="cache namespace for local model or runtime changes")
    score.set_defaults(func=cmd_feedback)

    check = sub.add_parser("check", help="lint, gates, tests and parity, as CI runs them")
    check.add_argument("--quick", action="store_true", help="lint and tests only, stop at the first failing test")
    check.add_argument("--postgres", action="store_true",
                       help="also run CI's postgres job in a throwaway pgvector container (needs Docker)")
    check.add_argument("--pg-port", type=int, default=55432, help="host port for that container (default 55432)")
    check.add_argument("--empty-model-cache", action="store_true",
                       help="point HF_HOME at an empty folder, as on a fresh CI runner")
    check.set_defaults(func=cmd_check)

    ev = sub.add_parser("eval", help="golden eval: answers, then a separate judge, then scores")
    ev.add_argument("--group", choices=("golden", "hard", "all"), default="golden")
    ev.add_argument("--ids", default="", help="comma-separated question ids, to run a few")
    ev.add_argument("--repeats", type=int, default=0, help="judge each answer N times (sets EVAL_JUDGE_REPEATS)")
    ev.add_argument("--compare", metavar="RESULTS", help="earlier results file to compare with (compare_runs.py)")
    ev.add_argument("--judge-only", metavar="ANSWERS", help="skip stage 1 and judge an existing answers file")
    ev.add_argument("--no-start-app", action="store_true", help="fail instead of starting the app on port 8000")
    ev.add_argument("--env-file", default=str(EVAL_ENV_FILE), help="KEY=VALUE settings file (default .eval.env)")
    ev.set_defaults(func=cmd_eval_entry)

    rel = sub.add_parser("release", help="publish a GitHub release of origin/main, after checks")
    rel.add_argument("version", help="e.g. v2.2.0")
    rel.add_argument("--docs-only", action="store_true", help="check local release documentation and exit offline")
    rel.add_argument("--notes", help="notes file (default docs/releases/<version>.md)")
    rel.add_argument("--target", default="main", help="branch to release (default main)")
    rel.add_argument("--title", help="release title (default from docs/release.json)")
    rel.add_argument("--draft", action="store_true", help="create it as a draft")
    rel.add_argument("--dry-run", action="store_true", help="run every check, print the command, publish nothing")
    rel.add_argument("--yes", action="store_true", help="do not ask before publishing")
    rel.add_argument("--skip-ci-check", action="store_true", help="publish even if CI on the target is not green")
    rel.set_defaults(func=cmd_release)

    mcp = sub.add_parser("mcp", help="run the read-only stdio MCP server or print client configs")
    mcp.add_argument("action", nargs="?", choices=("serve", "setup"), default="serve")
    mcp.add_argument("--client", choices=("all", "claude-desktop", "claude-code", "cursor", "vscode", "antigravity"),
                     default="all", help="client format for `mcp setup`")
    mcp.add_argument("--role", choices=("siu", "adjuster"), default=None, help="read-only RBAC role")
    mcp.add_argument("--subject", default=None, help="principal subject for audit logs")
    mcp.set_defaults(func=cmd_mcp)
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except KeyboardInterrupt:
        print("\nInterrupted.")
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
