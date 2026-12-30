"""Exercise the owner launcher without network, API calls, or project memory."""

import errno
import json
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
        'if [[ "${TEST_OFFLINE_EXIT:-0}" != 0 ]]; then exit "$TEST_OFFLINE_EXIT"; fi\n'
        "echo '[PASS] OFFLINE LIFE TRIAL'\n",
        encoding="utf-8",
    )
    (project / "scripts" / "live_two_model_probe.sh").write_text(
        "#!/usr/bin/env bash\nset -eu\n"
        '[[ "${AION_API_KEY:-}" == synthetic && "${AION_FREE_ONLY:-}" == 1 ]]\n'
        'if [[ -n "${TEST_LIVE_MUTATION:-}" ]]; then echo changed > "$TEST_LIVE_MUTATION"; fi\n'
        'if [[ "${TEST_LIVE_EXIT:-0}" != 0 ]]; then exit "$TEST_LIVE_EXIT"; fi\n'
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
    first_reports = list(report_dir.glob("owner-acceptance-*.json"))
    assert len(first_reports) == 1
    first = json.loads(first_reports[0].read_text())
    assert first["result"] == "PASS" and first["live_two_model_trial"] == "SKIP"
    assert first["stage_exit_code"] == 0 and first["failed_stage"] is None
    assert first["primary_runtime_unchanged"] and first["truth_unchanged"]
    assert first["tracked_files_unchanged"] is True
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

    def failed_stage(test_env, expected_exit, offline, live):
        old = set(report_dir.glob("owner-acceptance-*.json"))
        result = run("scripts/owner_acceptance_test.sh", "--local-revision", "--live",
                     cwd=project, env=test_env)
        assert result.returncode == expected_exit, result.stdout
        assert "[ACCEPTANCE PASS]" not in result.stdout, result.stdout
        assert "[STAGE PASS] primary_integrity_final" in result.stdout, result.stdout
        reports = set(report_dir.glob("owner-acceptance-*.json")) - old
        assert len(reports) == 1, result.stdout
        summary = json.loads(reports.pop().read_text())
        assert summary["result"] == "FAIL", summary
        assert summary["offline_life_trial"] == offline, summary
        assert summary["live_two_model_trial"] == live, summary
        assert summary["primary_runtime_unchanged"] is True, summary
        assert summary["truth_unchanged"] is True, summary
        assert summary["stage_exit_code"] == expected_exit, summary
        assert summary["failed_stage"] == ("offline_life_trial" if offline == "FAIL" else "live_two_model_trial"), summary
        assert summary["tracked_files_unchanged"] is True, summary
        assert memory.read_bytes() == before
        assert not list(temp_root.glob("aion-owner-acceptance.*"))

    failed_stage(dict(env, AION_API_KEY="synthetic", TEST_LIVE_EXIT="4"), 4, "PASS", "FAIL")
    failed_stage(dict(env, AION_API_KEY="synthetic", TEST_OFFLINE_EXIT="27",
                      TEST_LIVE_EXIT="99"), 27, "FAIL", "SKIP")
    failed_stage(live_without_key_env, 2, "PASS", "FAIL")

    # A real modification outside the isolated sandbox must remain a failure
    # and must not be represented as a successful primary-integrity check.
    old = set(report_dir.glob("owner-acceptance-*.json"))
    changed = run("scripts/owner_acceptance_test.sh", "--local-revision", "--live",
                  cwd=project, env=dict(env, AION_API_KEY="synthetic",
                                        TEST_LIVE_EXIT="4", TEST_LIVE_MUTATION=str(memory)))
    assert changed.returncode != 0, changed.stdout
    assert "[ACCEPTANCE PASS]" not in changed.stdout
    summaries = set(report_dir.glob("owner-acceptance-*.json")) - old
    assert len(summaries) == 1, changed.stdout
    record = json.loads(summaries.pop().read_text())
    assert record["result"] == "FAIL" and record["primary_runtime_unchanged"] is False, record
    assert record["truth_unchanged"] is True, record
    assert record["stage_exit_code"] == 4, record
    assert "[STAGE FAIL] primary_integrity_final" in changed.stdout
    memory.write_bytes(before)

    primary_truth = project / "knowledge" / "truth" / "truth.json"
    truth_before = primary_truth.read_bytes()
    old = set(report_dir.glob("owner-acceptance-*.json"))
    changed_truth = run("scripts/owner_acceptance_test.sh", "--local-revision", "--live",
                        cwd=project, env=dict(env, AION_API_KEY="synthetic",
                                              TEST_LIVE_MUTATION=str(primary_truth)))
    assert changed_truth.returncode == 1, changed_truth.stdout
    assert "[ACCEPTANCE PASS]" not in changed_truth.stdout
    new = set(report_dir.glob("owner-acceptance-*.json")) - old
    assert len(new) == 1, changed_truth.stdout
    result = json.loads(new.pop().read_text())
    assert result["result"] == "FAIL" and result["truth_unchanged"] is False
    assert result["live_two_model_trial"] == "PASS" and result["stage_exit_code"] == 0
    assert result["tracked_files_unchanged"] is False
    primary_truth.write_bytes(truth_before)
    assert all(b"synthetic" not in path.read_bytes()
               for path in report_dir.glob("owner-acceptance-*"))
    assert all(path.stat().st_mode & 0o077 == 0 for path in report_dir.glob("owner-acceptance-*"))
    assert not list(temp_root.glob("aion-owner-acceptance.*"))


print("OWNER ACCEPTANCE LAUNCHER: PASS")
