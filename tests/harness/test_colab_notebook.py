"""Exercise the shipped cell offline, including a reload and a bad pin."""

from contextlib import redirect_stdout
import io
import json
import re
from pathlib import Path
import shutil
import subprocess
import sys
from types import ModuleType
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]
doc = json.loads((ROOT / "AION.ipynb").read_text(encoding="utf-8"))
cells = [c for c in doc["cells"] if c["cell_type"] == "code"]
assert len(cells) == 1 and cells[0]["outputs"] == [] and cells[0]["execution_count"] is None
cell = "".join(cells[0]["source"])
assert "# @param" in cell and cells[0]["metadata"]["cellView"] == "form"
pin = re.search(r'revision = "([a-f0-9]{40})"', cell).group(1)
count = 0
correct = False


def git(cmd, *, cwd, **kw):
    global count
    assert cmd[0] == "git" and kw["timeout"] <= 60 and kw["check"]
    if cmd[1] == "fetch":
        assert cmd[2:] == ["-q", "--depth=1", "https://github.com/belnik1981-stack/AION.git", pin]
        count += 1
    elif cmd[1] == "checkout":
        assert cmd[2:] == ["-q", "--detach", pin]
        for name in ("providers", "core", "storage", "security", "memory", "verification",
                     "tools", "knowledge/truth"):
            shutil.copytree(ROOT / name, cwd / name, ignore=shutil.ignore_patterns("__pycache__"))
    elif cmd[1] == "rev-parse":
        return subprocess.CompletedProcess(cmd, 0, stdout=pin if correct else "0" * 40)
    else:
        assert cmd[1] == "init"
    return subprocess.CompletedProcess(cmd, 0, stdout="")


def execute(namespace):
    buffer = io.StringIO()
    with redirect_stdout(buffer):
        exec(compile(cell, "AION.ipynb", "exec"), namespace)
    return buffer.getvalue()


api = ModuleType("google.colab")
api.ai = Mock()
with patch.dict(sys.modules, {"google.colab": api}), patch("subprocess.run", side_effect=git):
    assert "недоступен" in execute({})
    api.ai.generate_text.assert_not_called()
    correct = True
    scope = {}
    api.ai.generate_text.return_value = "Уточнение проверено"
    assert "Уточнение проверено" in execute(scope)
    assert "Уточнение проверено" in execute(scope)
    assert "Уточнение проверено" in api.ai.generate_text.call_args.args[0]
    assert count == 2 and api.ai.generate_text.call_count == 2
    scope["work"].cleanup()
print("COLAB NOTEBOOK PIN AND SESSION: PASS (offline)")
