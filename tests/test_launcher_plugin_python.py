"""Guards for plugin-service interpreter resolution and bundle env leakage.

Reported from a Linux desktop (v0.9.0) running only Python 3.13:

1. Plugin services never started — nothing on :9001, no ``<id>_service.log``.
   The frozen bundle ships no Agent Python (the Windows setup wizard's
   embeddable runtime has no Linux counterpart), the launcher accepted only a
   literal ``python3.11``, and its fallback handed the service script to the
   bundle binary — which ignores unknown arguments and starts a *gateway*
   instead of Python.  Every probe/install/spawn therefore looked like a second
   gateway, and the real failure never reached a log or the UI.
2. With a shim interpreter, every HTTPS call failed with
   ``CERTIFICATE_VERIFY_FAILED`` because PyInstaller's Linux bootloader exports
   ``LD_LIBRARY_PATH`` pointing at ``_internal`` (old libssl/libcrypto) and the
   launcher passed the parent environment through to children unchanged.  The
   same leak broke the user's system ``curl``/``pacman``.
"""

from __future__ import annotations

import os
import sys
from types import SimpleNamespace

import pytest


def _pm():
    from opensquad.launcher import process_manager as pm

    return pm


@pytest.fixture(autouse=True)
def _reset_python_cache():
    pm = _pm()
    pm._reset_plugin_python_cache()
    yield
    pm._reset_plugin_python_cache()


class _StubSysCfg:
    def get_builtin_root(self):
        return os.path.join(os.sep, "opt", "OpenSquad", "resources", "backend-linux", "run")

    def get_workspace(self):
        return os.path.join(os.sep, "home", "deck", ".config", "OpenSquad")


# ── LD_LIBRARY_PATH must not leak out of the bundle ────────────────────


class TestBundleLibraryPathLeak:
    def test_internal_dir_is_dropped_and_system_dirs_kept(self, monkeypatch):
        pm = _pm()
        bundle = os.path.join(os.sep, "opt", "OpenSquad", "resources", "backend-linux", "run", "_internal")
        monkeypatch.setattr(pm, "syscfg", _StubSysCfg())
        monkeypatch.setenv("LD_LIBRARY_PATH", os.pathsep.join([bundle, "/usr/lib"]))

        env = pm._build_child_process_env()

        assert env["LD_LIBRARY_PATH"] == "/usr/lib"

    def test_variable_is_removed_when_only_bundle_entries_remain(self, monkeypatch):
        pm = _pm()
        bundle = os.path.join(os.sep, "opt", "OpenSquad", "resources", "backend-linux", "run", "_internal")
        monkeypatch.setattr(pm, "syscfg", _StubSysCfg())
        monkeypatch.setenv("LD_LIBRARY_PATH", bundle)

        env = pm._build_child_process_env()

        assert "LD_LIBRARY_PATH" not in env

    def test_a_system_only_path_is_untouched(self, monkeypatch):
        pm = _pm()
        monkeypatch.setattr(pm, "syscfg", _StubSysCfg())
        monkeypatch.setenv("LD_LIBRARY_PATH", os.pathsep.join(["/usr/lib", "/usr/local/lib"]))

        env = pm._build_child_process_env()

        assert env["LD_LIBRARY_PATH"] == os.pathsep.join(["/usr/lib", "/usr/local/lib"])

    def test_agent_shell_env_drops_bundle_entries(self, monkeypatch):
        from opensquad.tools.system import _noninteractive_shell_env

        bundle = os.path.join(os.sep, "opt", "OpenSquad", "resources", "backend-linux", "run", "_internal")
        monkeypatch.setenv("LD_LIBRARY_PATH", os.pathsep.join([bundle, "/usr/lib"]))

        env = _noninteractive_shell_env()

        assert env["LD_LIBRARY_PATH"] == "/usr/lib"


# ── interpreter version gate ───────────────────────────────────────────


class TestPluginInterpreterSelection:
    def test_linux_accepts_a_newer_minor(self, monkeypatch):
        pm = _pm()
        monkeypatch.setattr(sys, "platform", "linux")
        monkeypatch.setattr(pm, "_python_version", lambda _exe: (3, 13))

        assert pm._plugin_python_ok("/usr/bin/python3.13")

    def test_linux_rejects_below_the_floor(self, monkeypatch):
        pm = _pm()
        monkeypatch.setattr(sys, "platform", "linux")
        monkeypatch.setattr(pm, "_python_version", lambda _exe: (3, 10))

        assert not pm._plugin_python_ok("/usr/bin/python3.10")

    def test_windows_stays_on_311(self, monkeypatch):
        pm = _pm()
        monkeypatch.setattr(sys, "platform", "win32")
        monkeypatch.setattr(pm, "_python_version", lambda _exe: (3, 13))

        assert not pm._plugin_python_ok(r"C:\Python313\python.exe")

        monkeypatch.setattr(pm, "_python_version", lambda _exe: (3, 11))
        assert pm._plugin_python_ok(r"C:\Python311\python.exe")

    def test_an_unrunnable_candidate_is_rejected(self, monkeypatch):
        pm = _pm()
        monkeypatch.setattr(sys, "platform", "linux")
        monkeypatch.setattr(pm, "_python_version", lambda _exe: None)

        assert not pm._plugin_python_ok("/usr/bin/python3")

    def test_real_probe_reads_the_current_interpreter(self):
        pm = _pm()

        assert pm._python_version(sys.executable) == sys.version_info[:2]

    def test_find_system_python_skips_old_candidates(self, monkeypatch):
        pm = _pm()
        monkeypatch.setattr(sys, "platform", "linux")
        found = {name: f"/usr/bin/{name}" for name in pm._PLUGIN_SYSTEM_PYTHON_NAMES}
        versions = {
            "/usr/bin/python3": (3, 9),
            "/usr/bin/python3.13": (3, 13),
        }
        monkeypatch.setattr(pm.shutil, "which", lambda name: found.get(name))
        monkeypatch.setattr(pm, "_python_version", lambda exe: versions.get(exe))

        assert pm._find_system_python() == "/usr/bin/python3.13"

    def test_find_system_python_ignores_bundle_paths(self, monkeypatch):
        pm = _pm()
        monkeypatch.setattr(sys, "platform", "linux")
        bundle_py = os.path.join(
            os.sep, "opt", "OpenSquad", "resources", "backend-linux", "run", "_internal", "python3"
        )
        monkeypatch.setattr(pm.shutil, "which", lambda _name: bundle_py)
        monkeypatch.setattr(pm, "_python_version", lambda _exe: (3, 13))

        assert pm._find_system_python() is None

    def test_a_python311_named_shim_is_rejected_on_windows(self, monkeypatch):
        """Windows only tolerates 3.11 — the bundle's .pyd files are 3.11-built."""
        pm = _pm()
        from opensquad import agent_runtime

        monkeypatch.delenv("OPENSQUAD_PYTHON", raising=False)
        monkeypatch.delenv("OPENSQUAD_AGENT_PYTHON", raising=False)
        monkeypatch.setattr(agent_runtime, "resolve_bundled_agent_python", lambda: None)
        monkeypatch.setattr(sys, "platform", "win32")
        monkeypatch.setattr(
            pm.shutil, "which", lambda name: f"C:/Python/{name}/python.exe" if name == "python3.11" else None
        )
        monkeypatch.setattr(pm, "_python_version", lambda _exe: (3, 13))

        assert pm._resolve_packaged_python_executable() is None

    def test_linux_accepts_a_newer_interpreter_under_the_311_name(self, monkeypatch):
        pm = _pm()
        from opensquad import agent_runtime

        monkeypatch.delenv("OPENSQUAD_PYTHON", raising=False)
        monkeypatch.delenv("OPENSQUAD_AGENT_PYTHON", raising=False)
        monkeypatch.setattr(agent_runtime, "resolve_bundled_agent_python", lambda: None)
        monkeypatch.setattr(sys, "platform", "linux")
        monkeypatch.setattr(pm.shutil, "which", lambda name: f"/usr/bin/{name}" if name == "python3.11" else None)
        monkeypatch.setattr(pm, "_python_version", lambda _exe: (3, 13))

        assert pm._resolve_packaged_python_executable() == "/usr/bin/python3.11"


# ── workspace venv ─────────────────────────────────────────────────────


class TestPluginVenv:
    def test_creates_the_venv_from_the_system_python(self, monkeypatch, tmp_path):
        pm = _pm()
        venv_dir = tmp_path / "plugin-python"
        exe = pm._plugin_venv_python_path(str(venv_dir))
        calls: list[list[str]] = []

        def _fake_run(args, **kwargs):
            calls.append(list(args))
            os.makedirs(os.path.dirname(exe), exist_ok=True)
            with open(exe, "w", encoding="utf-8"):
                pass
            return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

        monkeypatch.setattr(pm, "syscfg", _StubSysCfg())
        monkeypatch.setattr(pm, "_plugin_venv_dir", lambda: str(venv_dir))
        monkeypatch.setattr(pm, "_find_system_python", lambda: "/usr/bin/python3.13")
        monkeypatch.setattr(pm, "_plugin_python_ok", lambda _exe: True)
        monkeypatch.setattr(pm.subprocess, "run", _fake_run)

        assert pm._plugin_venv_python() == exe
        assert calls == [["/usr/bin/python3.13", "-m", "venv", str(venv_dir)]]

        # Second call must reuse the venv instead of re-creating it.
        assert pm._plugin_venv_python() == exe
        assert len(calls) == 1

    def test_an_existing_usable_venv_is_reused(self, monkeypatch, tmp_path):
        pm = _pm()
        venv_dir = tmp_path / "plugin-python"
        exe = pm._plugin_venv_python_path(str(venv_dir))
        os.makedirs(os.path.dirname(exe), exist_ok=True)
        with open(exe, "w", encoding="utf-8"):
            pass

        monkeypatch.setattr(pm, "_plugin_venv_dir", lambda: str(venv_dir))
        monkeypatch.setattr(pm, "_plugin_python_ok", lambda _exe: True)
        monkeypatch.setattr(pm, "_find_system_python", lambda: pytest.fail("must not look for a system Python"))

        assert pm._plugin_venv_python() == exe

    def test_falls_back_to_the_system_python_when_creation_fails(self, monkeypatch, tmp_path):
        pm = _pm()
        venv_dir = tmp_path / "plugin-python"

        monkeypatch.setattr(pm, "syscfg", _StubSysCfg())
        monkeypatch.setattr(pm, "_plugin_venv_dir", lambda: str(venv_dir))
        monkeypatch.setattr(pm, "_find_system_python", lambda: "/usr/bin/python3.13")
        monkeypatch.setattr(
            pm.subprocess,
            "run",
            lambda *a, **k: SimpleNamespace(returncode=1, stdout=b"", stderr=b"no venv module"),
        )

        assert pm._plugin_venv_python() == "/usr/bin/python3.13"

    def test_no_system_python_returns_none(self, monkeypatch, tmp_path):
        pm = _pm()
        monkeypatch.setattr(pm, "_plugin_venv_dir", lambda: str(tmp_path / "plugin-python"))
        monkeypatch.setattr(pm, "_find_system_python", lambda: None)

        assert pm._plugin_venv_python() is None


# ── never hand a service script to the bundle binary ───────────────────


class TestFrozenFallbackGuard:
    def _as_frozen_bundle(self, monkeypatch, tmp_path):
        fake_run = tmp_path / "run"
        fake_run.write_text("", encoding="utf-8")
        monkeypatch.setattr(sys, "frozen", True, raising=False)
        monkeypatch.setattr(sys, "executable", str(fake_run))
        return str(fake_run)

    def test_bundle_binary_as_plugin_python_is_reported(self, monkeypatch, tmp_path):
        pm = _pm()
        fake_run = self._as_frozen_bundle(monkeypatch, tmp_path)
        monkeypatch.setattr(pm, "_plugin_python_executable", lambda: fake_run)

        reason = pm._plugin_python_failure_reason()

        assert "python3" in reason.lower()
        assert "opensquad_python" in reason.lower().replace(" ", "_")

    def test_a_real_interpreter_passes(self, monkeypatch, tmp_path):
        pm = _pm()
        self._as_frozen_bundle(monkeypatch, tmp_path)
        monkeypatch.setattr(pm, "_plugin_python_executable", lambda: "/usr/bin/python3.13")

        assert pm._plugin_python_failure_reason() == ""

    def test_non_frozen_launchers_never_report(self, monkeypatch, tmp_path):
        pm = _pm()
        fake_run = tmp_path / "run"
        fake_run.write_text("", encoding="utf-8")
        monkeypatch.setattr(sys, "executable", str(fake_run))
        monkeypatch.setattr(pm, "_plugin_python_executable", lambda: str(fake_run))

        assert pm._plugin_python_failure_reason() == ""

    def test_batch_install_short_circuits_without_an_interpreter(self, monkeypatch):
        pm = _pm()
        pm._plugin_deps_ready.clear()
        monkeypatch.setattr(pm, "_plugin_python_failure_reason", lambda: "no interpreter")
        monkeypatch.setattr(pm, "_ensure_pip_and_install", lambda *a, **k: pytest.fail("must not install"))

        pm._install_builtin_plugin_deps(
            [
                {
                    "plugin_id": "websearch",
                    "plugin_enabled": True,
                    "service_cfg": {},
                    "dependencies": {"pip": ["requests"]},
                }
            ]
        )

        assert pm._plugin_deps_ready.is_set()


class TestStartRefusesTheBundleBinary:
    def test_start_fails_fast_and_leaves_a_log(self, monkeypatch, tmp_path):
        pm = _pm()
        plugin_dir = tmp_path / "websearch"
        (plugin_dir / "service").mkdir(parents=True)
        (plugin_dir / "service" / "main.py").write_text("", encoding="utf-8")

        class _Cfg(_StubSysCfg):
            def workspace_data_dir(self, *subpaths):
                return os.path.join(str(tmp_path), "data", *subpaths)

        monkeypatch.setattr(pm, "syscfg", _Cfg())
        monkeypatch.setattr(pm, "_plugin_python_failure_reason", lambda: "no interpreter for plugins")

        proc = pm.PluginServiceProcess(
            "websearch",
            str(plugin_dir),
            {"entry": "service/main.py", "auto_start": True},
        )

        assert proc.start() is False
        assert proc.state == "error"
        log_path = tmp_path / "data" / "logs" / "websearch_service.log"
        assert log_path.is_file()
        assert "no interpreter for plugins" in log_path.read_text(encoding="utf-8")
