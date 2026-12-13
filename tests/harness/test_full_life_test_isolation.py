"""Full-life launcher must isolate offline tests and retain live configuration."""
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[2]
BASH = shutil.which("bash")
assert BASH

with TemporaryDirectory() as temporary:
    directory = Path(temporary)
    fake = directory / "python"
    fake.write_text("#!" + BASH + "\n" + r"""
set -eu
case "$*" in
    --version) exit 0 ;;
    "-m tools.live_free_pipeline_trial")
        [[ "$AION_API_KEY" == synthetic && -z "${AION_MODELS+x}" && "$AION_FREE_ONLY" == 1 ]]
        echo single >> "$FULL_LIFE_TEST_TRACE"
        ;;
    "-m tools.live_free_multi_model_trial")
        [[ "$AION_API_KEY" == synthetic && "$AION_MODELS" == "a/test:free,b/test:free" && "$AION_FREE_ONLY" == 1 ]]
        echo multi >> "$FULL_LIFE_TEST_TRACE"
        ;;
    *)
        for name in "${!AION_@}"; do
            echo "Unexpected offline setting: $name" >&2
            exit 9
        done
        [[ -z "${OPENROUTER_API_KEY+x}" && -z "${OPENAI_API_KEY+x}" ]]
        echo offline >> "$FULL_LIFE_TEST_TRACE"
        ;;
esac
""", encoding="utf-8")
    fake.chmod(0o700)
    trace = directory / "trace"
    env = dict(os.environ, PATH=str(directory) + os.pathsep + os.environ["PATH"],
               AION_API_KEY="synthetic", OPENROUTER_API_KEY="synthetic",
               OPENAI_API_KEY="synthetic", AION_MODELS="a/test:free,b/test:free",
               AION_LIVE_TEST="1", AION_FREE_ONLY="0",
               AION_TEST_REPORT_DIR=str(directory / "reports"),
               FULL_LIFE_TEST_TRACE=str(trace))
    result = subprocess.run([BASH, str(ROOT / "scripts/full_life_test.sh")],
                            cwd=ROOT, env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    calls = trace.read_text().splitlines()
    assert calls[:-2] and set(calls[:-2]) == {"offline"}, calls
    assert calls[-2:] == ["single", "multi"], calls
    assert "[PASS] FULL LIFE TRIAL" in result.stdout

print("FULL LIFE TEST ISOLATION: PASS")
