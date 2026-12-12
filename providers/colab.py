"""One opt-in text generation in a hosted Colab notebook, with no user API key."""

import math
import signal
import threading
import time

from providers.base import (
    BaseProvider, ProviderError, ProviderRateLimitError, ProviderResponseTooLargeError,
)
from core.runtime_budget import RuntimeLimitError, current_budget


class _Deadline(BaseException):
    """Interrupt even when the underlying client catches Exception to retry."""


def _expire(*_):
    raise _Deadline()


class ColabProvider(BaseProvider):
    name = "colab"

    def __init__(self, *, timeout: float | None, model: str | None):
        if model is not None:
            raise ProviderError("Colab допускает только стандартную модель одного цикла.")
        self.timeout = timeout

    def health(self):
        return {"provider": self.name, "status": "unverified", "connection_verified": False}

    def ask(self, prompt: str, max_tokens: int | None = None) -> str:
        # The notebook API offers no role token cap. Never silently drop one.
        budget = current_budget()
        if (max_tokens is not None or budget is None or budget.max_calls != 1
                or budget.calls_used != 1 or self.timeout is None
                or not math.isfinite(self.timeout) or self.timeout <= 0):
            raise ProviderError("Colab доступен только для одного ограниченного запроса.")
        if (threading.current_thread() is not threading.main_thread()
                or not hasattr(signal, "setitimer") or any(signal.getitimer(signal.ITIMER_REAL))):
            raise ProviderError("Невозможно установить таймер для Colab.")

        limit = min(self.timeout, budget.provider_timeout())
        deadline = time.monotonic() + limit
        previous = signal.signal(signal.SIGALRM, _expire)
        try:
            signal.setitimer(signal.ITIMER_REAL, limit)
            from google.colab import ai
            answer = ai.generate_text(prompt)
            if time.monotonic() >= deadline:
                raise _Deadline()
        except _Deadline:
            raise RuntimeLimitError("runtime_deadline_exceeded") from None
        except KeyboardInterrupt:
            raise ProviderError("Запрос остановлен пользователем.") from None
        except ImportError:
            raise ProviderError("Откройте блокнот в стандартной среде Google Colab.") from None
        except Exception as exc:
            if getattr(exc, "status_code", None) == 429:
                raise ProviderRateLimitError("Лимит Colab AI исчерпан. Повтора нет.") from None
            raise ProviderError("Colab AI не вернул ответ. Проверьте доступ к ИИ в Colab.") from None
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, previous)

        if not isinstance(answer, str) or not answer.strip():
            raise ProviderError("Модель Colab вернула пустой ответ.")
        if len(answer.encode("utf-8")) > 64 * 1024:
            raise ProviderResponseTooLargeError("Ответ Colab больше 64 КиБ.")
        return answer.strip()
