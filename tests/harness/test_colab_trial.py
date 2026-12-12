"""Real AION single cycles with only the hosted Colab service replaced."""

import contextlib
import io
import os
from pathlib import Path
import signal
import sys
import tempfile
import time
from types import ModuleType
from unittest.mock import Mock, patch

from tools.colab_trial import ask

root = Path(__file__).resolve().parents[2]
truth = {p: p.read_bytes() for p in (root / "knowledge/truth").iterdir() if p.is_file()}
api = ModuleType("google.colab")
api.ai = Mock()
generate = api.ai.generate_text
marker = "sk-" + "k" * 24


def run(question):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        ask(question, folder)
    output = buf.getvalue()
    assert marker not in output and "private detail" not in output
    assert os.environ["AION_PROVIDER"] == "original"
    assert os.environ["AION_DATA_DIR"] == "unrelated"
    return output


with tempfile.TemporaryDirectory() as tmp, patch.dict(
    os.environ, AION_PROVIDER="original", AION_DATA_DIR="unrelated",
    AION_API_KEY=marker, AION_MAX_LLM_CALLS="19",
), patch.dict(sys.modules, {"google.colab": api}), patch(
    "urllib.request.urlopen", side_effect=AssertionError("Unexpected network")
):
    folder = Path(tmp).resolve()
    assert "Введите" in run(" ") and "Введите" in run("a" * 2001)
    assert "отменён" in run(marker)
    generate.assert_not_called()

    original_alarm = signal.getsignal(signal.SIGALRM)
    generate.return_value = "Результат 42 " + marker
    output = run("Сколько будет 6 × 7?")
    assert "Контрольный пример пройден" in output and "Результат 42 [REDACTED_SECRET]" in output
    assert generate.call_count == 1 and marker not in generate.call_args.args[0]
    generate.return_value = "Теперь 43"
    assert "Теперь 43" in run("Прибавь единицу.")
    assert "Результат 42" in generate.call_args.args[0] and marker not in generate.call_args.args[0]

    from core.runtime_budget import ExecutionBudget, RuntimeLimitError, use_budget
    from memory.session import snapshot
    from providers.base import ProviderError
    from providers.registry import create_provider
    from providers.colab import ColabProvider

    class Restricted(Exception):
        status_code = 429

    for effect, expected in (
        (Restricted("private detail"), "Лимит"),
        (ValueError("private detail"), "не вернул"),
        (ImportError("private detail"), "стандартной среде"),
        (KeyboardInterrupt(), "остановлен"),
        (lambda _: " ", "пустой"),
        (lambda _: "я" * 33000, "64 КиБ"),
    ):
        count = generate.call_count
        generate.side_effect = effect
        output = run("Проба")
        assert expected in output and "Ответ модели через AION" not in output, output
        assert generate.call_count == count + 1
        assert snapshot()["tasks"][0]["status"] == "error"
    assert marker not in str(snapshot()) and "private detail" not in str(snapshot())
    assert snapshot()["tasks"][-1]["result"]["runtime_budget"]["calls_used"] == 1
    assert signal.getsignal(signal.SIGALRM) == original_alarm

    generate.side_effect = lambda _: time.sleep(3)
    provider = ColabProvider(timeout=0.05, model=None)
    started = time.monotonic()
    with use_budget(ExecutionBudget(1, 1)) as budget:
        budget.reserve_call()
        try:
            provider.ask("short")
        except RuntimeLimitError:
            assert time.monotonic() - started < 1
        else:
            raise AssertionError("Deadline missed")
    assert signal.getsignal(signal.SIGALRM) == original_alarm
    assert not any(signal.getitimer(signal.ITIMER_REAL))
    count = generate.call_count
    for action in (lambda: provider.ask("unbounded"),
                   lambda: ColabProvider(timeout=1, model="other"),
                   lambda: provider.ask("role", max_tokens=100)):
        try:
            action()
        except ProviderError:
            pass
        else:
            raise AssertionError("Unsupported Colab mode allowed")
    assert count == generate.call_count
    os.environ.pop("AION_PROVIDER")
    assert create_provider().name == "openai_compatible"

assert all(p.read_bytes() == previous for p, previous in truth.items())
print("COLAB SINGLE-CYCLE AND ERROR BOUNDARIES: PASS (mock Colab AI)")
