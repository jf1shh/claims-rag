"""Offline developer feedback. The full check command remains authoritative."""
import ast
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
CACHE = ROOT / ".cache" / "feedback"


def snapshot(root):
    paths = list(root.glob("*.py")) + list(root.glob("requirements*.txt")) + list(root.glob("*.md"))
    paths += [root / name for name in ("pytest.ini", "pyproject.toml", "run", "run.ps1", "run.bat",
                                       "Dockerfile", "docker-compose.yml", ".dockerignore", ".env.example", "alembic.ini")]
    # Tests read deployment files, documentation and workflows as text, whatever the suffix.
    for area in ("deploy", "docs", ".github"):
        paths.extend((root / area).rglob("*"))
    for area in ("backend", "tests", "scripts", "eval", "alembic", "frontend"):
        paths.extend(p for p in (root / area).rglob("*") if p.suffix in {
            ".py", ".js", ".html", ".css", ".yaml", ".yml", ".json", ".sql", ".toml"
        } and not p.name.startswith(("results-", "answers-")))
    return {p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in paths if p.is_file() and not p.is_symlink()}


def module(path):
    return path[:-3].replace("/", ".").removesuffix(".__init__")


def imports(path):
    tree = ast.parse(path.read_bytes())
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            yield from (n.name for n in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            yield base
            for name in node.names:
                yield f"{base}.{name.name}".strip(".")


def record(stats, name, seconds, failed):
    stat = stats.setdefault(name, {"runs": 0, "failures": 0, "seconds": seconds})
    stat["runs"] += 1
    stat["failures"] += int(failed)
    stat["seconds"] = round((stat["seconds"] + seconds) / 2, 4)


def priority(name, stats, failed):
    s = stats.get(name, {})
    return (name not in failed, -s.get("failures", 0) / max(1, s.get("runs", 0)), s.get("seconds", 0), name)


def changes(files, previous):
    return {p for p in files.keys() | previous.keys() if files.get(p) != previous.get(p)}


def select(root, files, state, full):
    tests = {p for p in files if p.startswith("tests/") and Path(p).match("test_*.py")}
    previous = state.get("snapshot", {})
    changed = changes(files, previous)
    failed = state.get("failed", [])
    chosen = tests.intersection(failed)
    if full or not previous or any(p not in files or not p.endswith(".py") or "/" not in p
                                   or Path(p).name in ("conftest.py", "__init__.py") for p in changed):
        chosen = tests
    elif changed:
        # Unmapped edits (including dynamic imports) must not produce an empty green run.
        try:
            reverse = {}
            for path in files:
                if path.endswith(".py"):
                    for dep in imports(root / path):
                        reverse.setdefault(dep, set()).add(path)
            for path in changed:
                chosen.update(tests.intersection(state.get("links", {}).get(path, [])))
                impacted, todo = set(), [path]
                while todo:
                    source = todo.pop()
                    if source not in impacted:
                        impacted.add(source)
                        todo.extend(reverse.get(module(source), ()))
                # Some CLI tests load the script by file path via importlib.
                matching = {f"tests/test_{Path(path).stem}.py"} if path.startswith("scripts/") else set()
                chosen.update((tests & (impacted | matching)) or tests)
        except (SyntaxError, OSError, ValueError):
            chosen = tests
    return sorted(chosen, key=lambda name: priority(name, state.get("stats", {}), failed))


def pytest_report_teststatus(report):
    if report.skipped and not hasattr(report, "wasxfail"):
        return "skipped", "", "SKIPPED"
    if report.when == "call" and report.passed and not hasattr(report, "wasxfail"):
        return "passed", "", "PASSED"
    return None


def pytest_runtest_logreport(report):
    name = report.nodeid.split("::")[0]
    times, failures = _run
    times[name] = times.get(name, 0) + report.duration
    if report.failed:
        failures.add(name)


_run = ({}, set())


def main(args):
    cache = CACHE / "tests.json"
    try:
        state = json.loads(cache.read_text(encoding="utf-8"))
        if not isinstance(state, dict) or state.get("python") != sys.version:
            state = {}
    except (OSError, ValueError):
        state = {}
    stats = state.get("stats", {})
    files = snapshot(ROOT)
    selected = select(ROOT, files, state, args.all)
    count = sum(p.startswith("tests/") and Path(p).match("test_*.py") for p in files)
    print(f"Focus | {len(selected)}/{count} test files | {len(state.get('failed', []))} last failed | "
          f"{len(stats)} timed | {count - len(selected)} omitted")
    if selected:
        print("First:", ", ".join(Path(p).stem for p in selected[:6]))
    if args.plan:
        return 0
    if not count:
        print("No test files found.")
        return 2
    if not selected:
        print("No changed inputs detected. No tests run. Use --all to force a run.")
        return 0
    if subprocess.run([sys.executable, "-m", "ruff", "check", ".", "--output-format", "concise"],
                      cwd=ROOT, check=False).returncode:
        return 1
    os.environ.update(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1")
    import pytest
    start = time.monotonic()
    options = ["-q", "--tb=short", "--disable-warnings", "-o", "console_output_style=classic"]
    options += ["--no-header", "--maxfail=5"]
    code = pytest.main([*options, *selected], plugins=[sys.modules[__name__]])
    times, failures = _run
    for name, seconds in times.items():
        record(stats, name, seconds, name in failures)
    if code in (0, 1):
        # Never mark an interrupted, failed or concurrently edited snapshot clean.
        if not code and files == snapshot(ROOT):
            state["snapshot"] = files
        # A failure after a small edit is a hint for future selection, never
        # a reason to suppress other tests or to accept a failing result.
        edits = changes(files, state.get("snapshot", {}))
        if failures and len(edits) <= 5:
            links = state.setdefault("links", {})
            for path in edits:
                links[path] = sorted(set(links.get(path, [])) | failures)
        if code and not failures:
            state.pop("snapshot", None)
        if code:
            failures.update(name for name in state.get("failed", []) if name not in times and name in files)
        state.update(python=sys.version, stats=stats, failed=sorted(failures))
        CACHE.mkdir(parents=True, exist_ok=True)
        temp = cache.with_suffix(f".{os.getpid()}.tmp")
        temp.write_text(json.dumps(state), encoding="utf-8")
        temp.replace(cache)
    print(f"Focus | {time.monotonic()-start:.1f}s | failures remembered: {len(failures)} | "
          "full gates and parity: ./run check")
    return int(code)
