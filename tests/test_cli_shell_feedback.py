"""Run local commands through the persistent shell used by the agent."""

import os
import shutil
import sys
from concurrent.futures import ThreadPoolExecutor

import pytest

from opensquad.tools import system


@pytest.mark.parametrize("shell", ["cmd", "powershell"] if os.name == "nt" else ["sh", "bash"])
def test_persistent_shell_output_and_exit_status(shell, tmp_path, monkeypatch):
    if not shutil.which(shell):
        pytest.skip(f"{shell} unavailable")
    reports = []
    monkeypatch.setattr(system, "emit_job_event", lambda kind, data: reports.append((kind, data)))
    session = system.ShellSession("cli-test", shell_type=shell, working_directory=str(tmp_path))
    token = system.set_tool_call_context(sid="chat", call_id="demo", tool_name="run_session_job")
    try:
        python = ("& " if shell == "powershell" else "") + f'"{sys.executable}"'
        failed = session.execute(f'''{python} -c "import sys;print('failed');sys.exit(7)"''', timeout=12)
        assert failed["status"] == "error"
        assert failed["data"] == "failed"
        assert failed["return_code"] == 7
        ok = session.execute("echo 中文输入", timeout=8)
        assert ok["status"] == "success" and ok["return_code"] == 0
        assert ok["data"] == "中文输入"
        assert [
            (d["state"], d.get("return_code"))
            for kind, d in reports
            if kind == "job_status" and d["state"] != "running"
        ] == [("failed", 7), ("done", 0)]
        assert "END_OF_COMMAND" not in str(reports)
        assert all(d["call_id"] == "demo" for kind, d in reports)
        # A full buffer used to hide every subsequent completion marker.
        session._max_buffer_size = 20
        session.output_buffer.extend(["old\n"] * session._max_buffer_size)
        result = session.execute(f'''{python} -c "import sys;sys.stdout.write('last')"''', timeout=8)
        assert result["data"] == "last"
        reports.clear()
        result = session.execute(
            f'''{python} -u -c "import time; [(print('row'+str(i)),time.sleep(.03)) for i in range(28)]"''',
            timeout=10,
        )
        streamed = "".join(d["chunk"] for kind, d in reports if kind == "job_stdout")
        assert streamed.strip().splitlines() == [f"row{i}" for i in range(28)]
        assert result["truncated"] and result["data"].endswith("row27")
        assert "END_OF_COMMAND" not in streamed
        # Two callers may share an explicit shell id. The stdin and stdout
        # for an entire command must stay together.
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(session.execute, ("echo first", "echo second")))
        assert [item["data"] for item in results] == ["first", "second"]
    finally:
        system.reset_tool_call_context(token)
        session.close()


def test_temporary_batch_is_closed_and_removed_even_on_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(system.ShellSession, "_start_process", lambda self: None)
    session = system.ShellSession("cli-test", working_directory=str(tmp_path))
    session._cmd = True
    monkeypatch.setattr(system.tempfile, "tempdir", str(tmp_path))
    with pytest.raises(RuntimeError, match="broken pipe"), session._command_input("echo 中文") as line:
        scripts = list(tmp_path.glob("*.cmd"))
        assert len(scripts) == 1
        assert scripts[0].read_text(encoding="utf-8").strip() == "echo 中文"
        assert line.isascii()
        raise RuntimeError("broken pipe")
    assert not list(tmp_path.glob("*.cmd"))
