"""The production image installs `requirements.txt` and nothing else; test, lint, audit,
evaluation and load-test tools live in `requirements-dev.txt`.

These tests hold that line from three sides: the files, the Dockerfile, and the code the
image ships (which must not import a package only the dev file installs)."""
from __future__ import annotations

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# Distribution name -> the module names it is imported as.
DEV_ONLY = {
    "ragas": {"ragas"},
    "openai": {"openai"},
    "matplotlib": {"matplotlib"},
    "pytest": {"pytest", "_pytest"},
    "httpx": {"httpx"},
    "moto": {"moto"},
    "pyyaml": {"yaml"},
    "ruff": {"ruff"},
    "pip-audit": {"pip_audit"},
    "bandit": {"bandit"},
    "locust": {"locust"},
}


def _pins(path: Path) -> dict[str, str]:
    pins = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        match = re.match(r"^([A-Za-z0-9_.\-]+)(?:\[[^\]]+\])?==([^\s#]+)", line.strip())
        if match:
            pins[match.group(1).lower().replace("_", "-")] = match.group(2)
    return pins


def _shipped_python_files() -> list[Path]:
    """Every Python file a `COPY` line of the Dockerfile puts into the image."""
    files: list[Path] = []
    text = (ROOT / "Dockerfile").read_text(encoding="utf-8").replace("\\\n", " ")
    for line in text.splitlines():
        parts = line.split()
        if not parts or parts[0] != "COPY" or any(part.startswith("--from") for part in parts):
            continue
        for source in parts[1:-1]:
            path = ROOT / source
            if path.is_dir():
                files.extend(sorted(path.rglob("*.py")))
            elif path.suffix == ".py":
                files.append(path)
    return files


def _imported_modules(path: Path) -> set[str]:
    modules = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"), filename=str(path))):
        if isinstance(node, ast.Import):
            modules.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            modules.add(node.module.split(".")[0])
    return modules


def test_dev_file_includes_the_runtime_file_and_no_package_is_pinned_twice():
    dev_text = (ROOT / "requirements-dev.txt").read_text(encoding="utf-8")
    assert "-r requirements.txt" in dev_text.splitlines()
    runtime, dev = _pins(ROOT / "requirements.txt"), _pins(ROOT / "requirements-dev.txt")
    assert runtime and dev
    assert not set(runtime) & set(dev), "a package pinned in both files can drift between them"


def test_runtime_file_holds_no_development_tool():
    runtime = _pins(ROOT / "requirements.txt")
    assert not set(runtime) & set(DEV_ONLY), "a development tool is back in the production image"
    assert set(DEV_ONLY) <= set(_pins(ROOT / "requirements-dev.txt"))


def test_dockerfile_installs_only_the_runtime_file():
    instructions = [line for line in (ROOT / "Dockerfile").read_text(encoding="utf-8").splitlines()
                    if line.strip() and not line.lstrip().startswith("#")]
    assert "RUN pip install -r requirements.txt" in instructions
    assert not [line for line in instructions if "requirements-dev" in line], "the dev file is copied or installed"


def test_nothing_the_image_ships_imports_a_development_package():
    shipped = _shipped_python_files()
    assert len(shipped) > 20, "the Dockerfile's COPY lines were not understood"
    dev_modules = {module for modules in DEV_ONLY.values() for module in modules}
    offenders = {str(path.relative_to(ROOT)): sorted(_imported_modules(path) & dev_modules)
                 for path in shipped if _imported_modules(path) & dev_modules}
    assert not offenders, f"shipped code imports packages the image does not install: {offenders}"


def test_the_stack_scripts_run_inside_the_image_import_no_development_package():
    """deploy/stack/init_aws.py and e2e.py are mounted into the application image by the
    Compose stack, so they have only the runtime packages."""
    dev_modules = {module for modules in DEV_ONLY.values() for module in modules}
    for name in ("init_aws.py", "e2e.py"):
        assert not _imported_modules(ROOT / "deploy" / "stack" / name) & dev_modules, name
