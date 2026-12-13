"""Exercise the owner launcher without network, API calls, or project memory."""

import errno
import os
from pathlib import Path
import pty
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import time


ROOT = Path(__file__).resolve().parents[2]
LAUNCHER = ROOT / "scripts" / "owner_acceptance_test.sh"


def run(*args: str, cwd: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", *args],
        cwd=cwd,
        env=env,
        # Noninteractive cases must not inherit the owner's Termux terminal.
        # The separate PTY test below covers interactive credential entry.
        stdin=subprocess.DEVNULL,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=30,
        check=False,
    )


def run_with_terminal(*args: str, cwd: Path, env: dict[str, str]):
    """Exercise the terminal prompt without a provider or a real credential."""
    pid, master = pty.fork()
    if pid == 0:
        os.chdir(cwd)
        os.execvpe("bash", ["bash", *args], env)
    output = bytearray()
    sent = False
    deadline = time.monotonic() + 30
    timed_out = False
    try:
        while time.monotonic() < deadline:
            ready, _, _ = select.select(
                [master], [], [], max(0, min(0.5, deadline - time.monotonic()))
            )
            if not ready:
                continue
            try:
                chunk = os.read(master, 4096)
            except OSError as error:
                if error.errno == errno.EIO:
                    break
                raise
            if not chunk:
                break
            output.extend(chunk)
            if not sent and b"OpenRouter API key:" in output:
                os.write(master, b"synthetic\n")
                sent = True
        else:
            timed_out = True
            os.kill(pid, signal.SIGKILL)
    finally:
        os.close(master)
        _, status = os.waitpid(pid, 0)
    assert not timed_out, output.decode("utf-8", "replace")
    return os.waitstatus_to_exitcode(status), output.decode("utf-8", "replace"), sent


syntax = subprocess.run(
    ["bash", "-n", str(LAUNCHER)],
    text=True,
    stdout=subprocess.PIPE,
    stderr=subprocess.STDOUT,
    check=False,
)
assert syntax.returncode == 0, syntax.stdout

help_result = run(str(LAUNCHER), "--help", cwd=ROOT, env=os.environ.copy())
assert help_result.returncode == 0, help_result.stdout
assert "--local-revision" in help_result.stdout
assert "--live" in help_result.stdout

with tempfile.TemporaryDirectory() as temp_dir:
    base = Path(temp_dir)
    project = base / "project"
    (project / "scripts").mkdir(parents=True)
    (project / "knowledge" / "truth").mkdir(parents=True)
    (project / "knowledge" / "episodic").mkdir(parents=True)
    shutil.copy2(LAUNCHER, project / "scripts" / LAUNCHER.name)
    (project / "scripts" / "cloud_check.sh").write_text(
        "#!/usr/bin/env bash\nset -eu\n"
        "if printenv AION_EXPECTED_SHA >/dev/null; then exit 99; fi\n"
        "if printenv AION_API_KEY >/dev/null; then exit 98; fi\n"
        "echo '[PASS] OFFLINE LIFE TRIAL'\n",
        encoding="utf-8",
    )
    (project / "scripts" / "live_two_model_probe.sh").write_text(
        "#!/usr/bin/env bash\nset -eu\n"
        '[[ "${AION_API_KEY:-}" == synthetic && "${AION_FREE_ONLY:-}" == 1 ]]\n'
        "echo '[PASS] LIVE STUB'\n",
        encoding="utf-8",
    )
    (project / "knowledge" / "truth" / "truth.json").write_text(
        '{"principles": ["test-only"]}\n', encoding="utf-8"
    )
    (project / "knowledge" / "truth" / "system.yaml").write_text(
        "limits:\n  max_iterations: 1\n", encoding="utf-8"
    )
    memory = project / "knowledge" / "episodic" / "history.json"
    memory.write_text('[{"user": "kept", "ai": "kept"}]\n', encoding="utf-8")
    subprocess.run(["git", "init", "-q", "-b", "test-branch"], cwd=project, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.invalid"], cwd=project, check=True)
    subprocess.run(["git", "config", "user.name", "AION Test"], cwd=project, check=True)
    subprocess.run(["git", "add", "."], cwd=project, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "fixture"], cwd=project, check=True)
    fixture_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=project, text=True).strip()

    report_dir = base / "reports"
    temp_root = base / "temporary"
    temp_root.mkdir()
    env = os.environ.copy()
    env.update(
        {
            "AION_TEST_REPORT_DIR": str(report_dir),
            "AION_ACCEPTANCE_VENV_DIR": str(base / "venv-outside-project"),
            "TMPDIR": str(temp_root),
            "AION_EXPECTED_SHA": fixture_sha,
        }
    )
    before = memory.read_bytes()
    accepted = run(
        "scripts/owner_acceptance_test.sh",
        "--local-revision",
        cwd=project,
        env=env,
    )
    assert accepted.returncode == 0, accepted.stdout
    assert "[ACCEPTANCE PASS]" in accepted.stdout
    assert "live=SKIP" in accepted.stdout
    assert "Primary runtime and memory unchanged" in accepted.stdout
    assert memory.read_bytes() == before
    assert list(report_dir.glob("owner-acceptance-*.json"))
    assert not list(temp_root.glob("aion-owner-acceptance.*"))

    protected_report_env = dict(env)
    protected_report_env["AION_TEST_REPORT_DIR"] = str(
        project / "knowledge" / "episodic" / "reports"
    )
    protected_report = run(
        "scripts/owner_acceptance_test.sh",
        "--local-revision",
        cwd=project,
        env=protected_report_env,
    )
    assert protected_report.returncode != 0
    assert "Report directory overlaps protected project data" in protected_report.stdout
    assert memory.read_bytes() == before

    protected_tmp_env = dict(env)
    protected_tmp_env["TMPDIR"] = str(project / "temporary")
    protected_tmp = run(
        "scripts/owner_acceptance_test.sh",
        "--local-revision",
        cwd=project,
        env=protected_tmp_env,
    )
    assert protected_tmp.returncode != 0
    assert "TMPDIR must be outside the repository" in protected_tmp.stdout
    assert memory.read_bytes() == before

    release_wrong_branch = run(
        "scripts/owner_acceptance_test.sh",
        cwd=project,
        env=env,
    )
    assert release_wrong_branch.returncode != 0
    assert "Release acceptance requires branch master" in release_wrong_branch.stdout
    assert memory.read_bytes() == before

    live_without_key_env = dict(env)
    live_without_key_env.pop("AION_API_KEY", None)
    live_without_key = run(
        "scripts/owner_acceptance_test.sh",
        "--local-revision",
        "--live",
        cwd=project,
        env=live_without_key_env,
    )
    assert live_without_key.returncode != 0
    assert "needs an interactive terminal" in live_without_key.stdout
    assert memory.read_bytes() == before
    assert not list(temp_root.glob("aion-owner-acceptance.*"))

    (base / "venv-outside-project" / "bin").mkdir(parents=True)
    (base / "venv-outside-project" / "bin" / "python").symlink_to(sys.executable)
    prompted_status, prompted_output, prompted = run_with_terminal(
        "scripts/owner_acceptance_test.sh",
        "--local-revision",
        "--live",
        cwd=project,
        env=live_without_key_env,
    )
    assert prompted and prompted_status == 0, prompted_output
    assert "live=PASS" in prompted_output, prompted_output
    assert "synthetic" not in prompted_output, prompted_output
    assert memory.read_bytes() == before
    assert all(b"synthetic" not in path.read_bytes()
               for path in report_dir.glob("owner-acceptance-*"))
    assert not list(temp_root.glob("aion-owner-acceptance.*"))


print("OWNER ACCEPTANCE LAUNCHER: PASS")
