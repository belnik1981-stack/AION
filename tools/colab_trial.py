"""Entry point for the single Colab cell. Run in a dedicated temporary checkout."""

from contextlib import contextmanager
import os
from pathlib import Path
import sys


ROOT = Path(__file__).resolve().parents[1]


@contextmanager
def _session(folder: Path):
    # Module-level state paths must never point at a different checkout.
    for name in ("core", "providers", "memory", "storage", "security", "verification"):
        if name in sys.modules:
            origin = getattr(sys.modules[name], "__file__", None)
            if not origin or Path(origin).resolve().parent != ROOT / name:
                raise RuntimeError("Incompatible notebook imports")
    settings = {"AION_DATA_DIR": str(folder),
                "AION_PROVIDER": "colab", "AION_MAX_LLM_CALLS": "1",
                "AION_MODEL": "colab/default", "AION_MODELS": ""}
    before = {k: os.environ.get(k) for k in settings}
    sys.path.insert(0, str(ROOT))
    os.environ.update(settings)
    try:
        yield
    finally:
        sys.path.remove(str(ROOT))
        for k, value in before.items():
            if value is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = value


def ask(question: str, folder: Path) -> None:
    if not isinstance(question, str) or not 1 <= len(question.strip()) <= 2000:
        print("Введите вопрос от 1 до 2000 символов.")
        return
    with _session(folder):
        from core.engine import STATE_FILE, run_cycle
        from core.runtime_budget import RuntimeLimitError
        from core.truth import get_execution_limits
        from memory.session import DB_FILE
        from providers.base import ProviderError
        from security.redaction import redact_sensitive
        from verification import EvidenceItem, evaluate_claim

        if not all(p.is_relative_to(folder) for p in (STATE_FILE, DB_FILE)):
            raise RuntimeError("Wrong AION session")
        if redact_sensitive(question).count:
            print("Обнаружен возможный секрет. Удалите его из вопроса. Запрос отменён.")
            return
        # Real, deterministic AION result, even when the Colab AI quota is zero.
        result = evaluate_claim("Учебный пример", [
            EvidenceItem("news-a", "reference", "supports", 0.9, "original"),
            EvidenceItem("news-b", "reference", "supports", 0.9, "original"),
        ])
        if (result.decision != "needs_more_evidence"
                or result.independent_support_groups != 1):
            raise RuntimeError("Evidence control failed")
        print("AION запущен. Контрольный пример пройден.")
        print("У двух публикаций один первоисточник. Для подтверждения нужны ещё данные.")
        seconds = get_execution_limits()["timeout_seconds"]
        print(f"Жду ответ Colab AI до {seconds} с…", flush=True)
        try:
            state = run_cycle(question.strip())
        except RuntimeLimitError:
            print("Время ожидания истекло. Ответа нет.")
        except ProviderError as exc:
            print(str(exc))
        else:
            print("\nОтвет модели через AION\n")
            print(state["last_answer"])
