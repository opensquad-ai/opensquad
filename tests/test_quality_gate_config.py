"""Regression checks for CI audit inputs and type-check discovery boundaries."""

import json
import re
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest
import tomllib
import yaml
from mypy.find_sources import create_source_list
from mypy.options import Options
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

ROOT = Path(__file__).resolve().parents[1]
FRONTEND = "src/opensquad/gateway/nexuschat-pro"


def _workflow(name):
    return yaml.safe_load((ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8"))


def _commands(job):
    return [shlex.split(step["run"], comments=True) for step in job["steps"] if "run" in step]


@pytest.mark.parametrize("workflow,job_name", [("ci-fast.yml", "dep-audit"), ("ci.yml", "sca")])
def test_audit_consumes_frozen_export_and_fails_closed(workflow, job_name):
    config = _workflow(workflow)
    job = config["jobs"][job_name]
    assert not job.get("continue-on-error", False)
    assert "if" not in job
    for scope in (config, job):
        assert scope.get("defaults", {}).get("run", {}).get("working-directory", ".") == "."
    for step in job["steps"]:
        assert not step.get("continue-on-error", False)
        assert "if" not in step
        assert step.get("working-directory", ".") == "."

    install, export, audit = _commands(job)
    assert install == ["pip", "install", "pip-audit"]
    assert export == [
        "uv",
        "export",
        "--frozen",
        "--no-dev",
        "--no-emit-project",
        "--format",
        "requirements-txt",
        "--output-file",
        "requirements-audit.txt",
    ]
    # Exact arguments also reject bare environment scans, vulnerability ignores,
    # dependency pruning, and shell constructs that swallow nonzero exit codes.
    assert audit == [
        "pip-audit",
        "-r",
        export[-1],
        "--no-deps",
        "--require-hashes",
        "--strict",
        "--progress-spinner=off",
        "--desc",
        "on",
    ]
    export_index = next(i for i, step in enumerate(job["steps"]) if step.get("run", "").startswith("uv export"))
    assert any(step.get("uses", "").startswith("astral-sh/setup-uv@") for step in job["steps"][:export_index])


def test_export_contains_locked_runtime_pins_and_hashes():
    uv = shutil.which("uv")
    if uv is None:
        pytest.skip("uv is required for the offline export check (installed in both CI test jobs)")
    export = _commands(_workflow("ci-fast.yml")["jobs"]["dep-audit"])[1]
    assert export[-2:] == ["--output-file", "requirements-audit.txt"]
    lock_path = ROOT / "uv.lock"
    before = lock_path.read_bytes()
    # Capture stdout instead of creating the CI artifact; never sync/install or use the network.
    result = subprocess.run(
        [uv, *export[1:-2], "--offline", "--no-python-downloads"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
        timeout=60,
    )
    assert lock_path.read_bytes() == before
    lock = tomllib.loads(before.decode("utf-8"))
    locked = {(canonicalize_name(p["name"]), p["version"]): p for p in lock["package"]}
    names = set()
    for line in result.stdout.replace("\\\n", " ").splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        requirement = Requirement(line.split(" --hash=", 1)[0].strip())
        pins = list(requirement.specifier)
        assert len(pins) == 1 and pins[0].operator == "==" and "*" not in pins[0].version
        name = canonicalize_name(requirement.name)
        package = locked[(name, pins[0].version)]
        hashes = set(re.findall(r"--hash=(sha256:[0-9a-f]{64})", line))
        artifacts = [*package.get("wheels", []), package.get("sdist", {})]
        assert hashes and hashes <= {artifact.get("hash") for artifact in artifacts}
        assert requirement.url is None
        names.add(name)
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert {canonicalize_name(Requirement(dep).name) for dep in project["dependencies"]} <= names
    assert {"anyio", "cryptography"} <= names  # Transitive runtime dependencies, not just direct ones.
    assert not names & {"opensquad", "pip-audit", "pytest", "mypy", "ruff"}


def test_frontend_typecheck_is_blocking_and_identical_in_both_gates():
    for workflow in ("ci-fast.yml", "ci.yml"):
        job = _workflow(workflow)["jobs"]["frontend-smoke"]
        assert not job.get("continue-on-error", False)
        assert "if" not in job
        checks = [step for step in job["steps"] if "tsc" in shlex.split(step.get("run", ""))]
        assert len(checks) == 1
        check = checks[0]
        assert shlex.split(check["run"]) == ["npx", "tsc", "--noEmit"]
        assert check["working-directory"] == FRONTEND
        assert not check.get("continue-on-error", False)
        assert "if" not in check


def test_typescript_preserves_source_discovery_and_strictness():
    config = json.loads((ROOT / FRONTEND / "tsconfig.json").read_text(encoding="utf-8"))
    # Preserve TS's default dependency exclusions when adding generated directories.
    assert set(config["exclude"]) == {
        "node_modules",
        "bower_components",
        "jspm_packages",
        "dist",
        "dist-electron",
        "resources",
    }
    assert "include" not in config and "files" not in config
    for option in ("allowJs", "strict", "noImplicitAny", "noEmit"):
        assert config["compilerOptions"][option] is True


@pytest.mark.parametrize("absolute", [False, True])
def test_mypy_discovers_real_sources_but_not_frozen_runtime(tmp_path, monkeypatch, absolute):
    config = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["mypy"]
    options = Options()
    options.exclude = config["exclude"]
    kept = {
        "src/opensquad/runner.py",
        "src/opensquad/tools/system.py",
        "src/opensquad/gateway/backend/app/main.py",
        f"{FRONTEND}/scripts/build.py",
        f"{FRONTEND}/resources_extra/keep.py",
        f"{FRONTEND}/components/resources/local.py",
    }
    excluded = {
        f"{FRONTEND}/resources/frozen.py",
        f"{FRONTEND}/resources/backend-win/run/_internal/third_party/module.py",
    }
    for relative in kept | excluded:
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("value: int = 1\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    source = str(tmp_path / "src/opensquad") if absolute else "src/opensquad"
    discovered = create_source_list([source], options)
    assert {Path(item.path).resolve().relative_to(tmp_path).as_posix() for item in discovered} == kept
