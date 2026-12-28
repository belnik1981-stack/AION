"""
AION Agent Roles (TMAO-style pipeline agents)

Каждая роль строит собственный prompt, получает единый read-only
Governance-контекст и может быть запущена на явно выбранной модели.
"""

import os
from time import sleep

from core.llm import ask_llm
from providers.base import (
    ProviderError,
    ProviderHTTPError,
    ProviderRateLimitError,
    ProviderResponseTooLargeError,
    ProviderTruncatedError,
)
from core.runtime_budget import RuntimeLimitError, current_budget
from core.truth import get_principles, get_execution_limits


ROLE_INSTRUCTIONS = {
    "planner": (
        "Ты — Planner. Составь краткий рабочий план проверки. "
        "Максимум 3 коротких пункта, до 80 слов. "
        "Не описывай планируемые шаги как уже фактически выполненные."
    ),
    "analyst": (
        "Ты — Analyst. Проведи содержательный анализ по плану. "
        "Максимум 6 кратких предложений. Выдели аргументы, неопределённости и проверяемые выводы. "
        "Не утверждай, что pipeline выполнил конкретное число итераций или внешних действий, "
        "если такая телеметрия явно не передана во входном материале."
    ),
    "critic": (
        "Ты — Critic. Найди только реальные ошибки, противоречия, пропуски и обрывы. "
        "Если существенных дефектов нет — ответь ровно 'OK'. "
        "Если есть — максимум 3 коротких пункта, не более 60 слов."
    ),
    "verifier": (
        "Ты — Final Verifier. Верни строго ОДНУ строку и ничего больше. "
        "Разрешены только два формата: 'OK' или "
        "'FAIL: причина 1; причина 2; причина 3'. Не более 60 слов."
    ),
    "synthesizer": (
        "Ты — Synthesizer. Сформируй завершённый финальный ответ. "
        "Исправь замечания Critic. Не копируй промежуточные тексты целиком. "
        "Ответ должен иметь явный итоговый вывод, 4–8 коротких предложений и не обрываться."
    ),
}


def _ceiling() -> int:
    # A hard per-role cap prevents accidentally unbounded response budgets.
    ceiling = int(os.getenv("AION_ROLE_TOKEN_CEILING", "4096"))
    if ceiling < 128 or ceiling > 8192:
        raise ValueError("AION_ROLE_TOKEN_CEILING должен быть в диапазоне 128..8192")
    return ceiling


def _budget(name: str, default: int) -> int:
    requested = int(os.getenv(name, str(default)))
    if requested <= 0:
        raise ValueError(f"{name} должен быть положительным")
    return min(max(64, requested), _ceiling())


ROLE_BUDGETS = {
    # A live free reasoning model exhausted 512 and the single 1024-token
    # retry before producing Planner content.  The catalog gate already
    # requires >=3200 completion tokens, so start at 1600 and retain one
    # bounded retry up to the immutable per-role ceiling.
    "planner": lambda: _budget("AION_PLANNER_TOKENS", 1600),
    "analyst": lambda: _budget("AION_ANALYST_TOKENS", 900),
    "critic": lambda: _budget("AION_CRITIC_TOKENS", 1600),
    "verifier": lambda: _budget("AION_FINAL_CRITIC_TOKENS", 1200),
    "synthesizer": lambda: _budget("AION_SYNTHESIZER_TOKENS", 1400),
}


def governance_context() -> str:
    principles = get_principles()
    limits = get_execution_limits()
    principle_lines = "\n".join(f"- {item}" for item in principles)
    return (
        "ОБЯЗАТЕЛЬНЫЙ GOVERNANCE-КОНТЕКСТ AION (read-only):\n"
        f"{principle_lines}\n\n"
        "ОГРАНИЧЕНИЯ ВЫПОЛНЕНИЯ:\n"
        f"- max_iterations: {limits['max_iterations']}\n"
        f"- timeout_seconds: {limits['timeout_seconds']}\n"
        f"- multi_model_timeout_seconds: {limits['multi_model_timeout_seconds']}\n\n"
        "Не изменяй эти принципы и не выдавай неподтверждённое за установленный факт."
    )


def _wait_for_upstream_retry(role: str, exc: ProviderRateLimitError) -> bool:
    # No retry without explicit upstream evidence, an advertised delay and
    # an active execution budget. The gateway independently reserves the call.
    execution = current_budget()
    delay = exc.retry_after_seconds
    if (exc.scope != "upstream_provider" or type(delay) is not int or delay <= 0
            or execution is None or execution.calls_used >= execution.max_calls):
        return False
    if execution.provider_timeout() <= delay:
        return False
    sleep(delay)
    execution.provider_timeout()
    if execution.calls_used >= execution.max_calls:
        return False
    execution.role_rate_limit_retries.append({"role": role, "retry_after_seconds": delay})
    return True


def _upstream_alternate(role: str, model: str | None, exc: ProviderRateLimitError) -> str | None:
    """One catalog-selected alternate per trial, in the existing retry slot."""
    execution = current_budget()
    if (exc.scope != "upstream_provider" or execution is None
            or not execution.role_fallback_model or execution.role_model_fallbacks
            or not model or model == execution.role_fallback_model
            or execution.calls_used >= execution.max_calls):
        return None
    execution.provider_timeout()
    alternate = execution.role_fallback_model
    execution.role_model_fallbacks.append({
        "role": role, "from_model": model, "to_model": alternate,
    })
    return alternate


def _ask(role: str, content: str, model: str | None = None) -> str:
    prompt = (
        f"{governance_context()}\n\n"
        f"РОЛЬ:\n{ROLE_INSTRUCTIONS[role]}\n\n"
        f"РАБОЧИЙ МАТЕРИАЛ:\n{content}"
    )
    try:
        budget = ROLE_BUDGETS[role]()
        try:
            result = ask_llm(prompt, max_tokens=budget, model=model)
        except ProviderTruncatedError:
            # Exactly one bounded retry for a truncated answer. A subsequent
            # failure is not retried, even if its category changes.
            enabled = os.getenv("AION_TRUNCATION_RETRY", "1").strip().lower() in ("1", "true", "yes", "on")
            next_budget = min(_ceiling(), max(budget + 256, budget * 2))
            if not enabled or next_budget <= budget:
                raise
            result = ask_llm(prompt, max_tokens=next_budget, model=model)
        except ProviderRateLimitError as exc:
            # Only the failed role is repeated with the same prompt. A
            # catalog-selected alternate replaces (never adds to) the retry.
            # Unknown/platform limits and any second failure stop immediately.
            alternate = _upstream_alternate(role, model, exc)
            if alternate is None and not _wait_for_upstream_retry(role, exc):
                raise
            result = ask_llm(prompt, max_tokens=budget, model=alternate or model)
        if not isinstance(result, str) or not result.strip():
            raise ValueError("LLM вернула пустой ответ")
        return result.strip()
    except RuntimeLimitError as exc:
        return f"[ОШИБКА:{role}] {exc.code}"
    except ProviderRateLimitError as exc:
        detail = f"[ОШИБКА:{role}] provider_rate_limited"
        if exc.scope != "unknown" or exc.retry_after_seconds is not None:
            detail += f" scope={exc.scope}"
            if exc.retry_after_seconds is not None:
                detail += f" retry_after_seconds={exc.retry_after_seconds}"
        return detail
    except ProviderResponseTooLargeError:
        return f"[ОШИБКА:{role}] provider_response_too_large"
    except ProviderTruncatedError:
        return f"[ОШИБКА:{role}] provider_response_truncated"
    except ProviderHTTPError as exc:
        # Only expose a valid numeric status, never arbitrary exception fields.
        status = exc.status_code
        safe_status = status if type(status) is int and 100 <= status <= 599 else "unknown"
        return f"[ОШИБКА:{role}] provider_http_{safe_status}"
    except ProviderError:
        return f"[ОШИБКА:{role}] provider_failure"
    except Exception:
        # Provider exception text may contain API credentials, prompts or account data.
        # Never echo untrusted exception messages to the user or persisted reports.
        return f"[ОШИБКА:{role}] role_execution_failed"


def planner(task: str, model: str | None = None) -> str:
    return _ask("planner", f"Задача пользователя:\n{task}", model=model)


def analyst(task: str, plan: str, model: str | None = None) -> str:
    content = f"Исходная задача:\n{task}\n\nКраткий план:\n{plan}\n\nДай анализ без повторного переписывания плана."
    return _ask("analyst", content, model=model)


def critic(task: str, plan: str, analysis: str, model: str | None = None) -> str:
    content = (
        f"Исходная задача:\n{task}\n\nПлан:\n{plan}\n\nАнализ:\n{analysis}\n\n"
        "Укажи только существенные дефекты, которые нужно исправить в финальном ответе."
    )
    return _ask("critic", content, model=model)


def synthesizer(task: str, plan: str, analysis: str, criticism: str, model: str | None = None) -> str:
    content = (
        f"Исходная задача:\n{task}\n\nПлан:\n{plan}\n\nАнализ:\n{analysis}\n\n"
        f"Замечания Critic:\n{criticism}\n\nСформируй самостоятельный завершённый ответ."
    )
    return _ask("synthesizer", content, model=model)


def final_critic_check(task: str, final_answer: str, model: str | None = None) -> tuple:
    content = (
        f"Задача пользователя:\n{task}\n\nФинальный ответ:\n{final_answer}\n\n"
        "Проверь только существенные дефекты: незавершённость, несоответствие задаче, "
        "критическую логическую ошибку или потерю существенной неопределённости."
    )
    verdict = _ask("verifier", content, model=model)
    if verdict.startswith("[ОШИБКА"):
        return False, verdict
    normalized = verdict.strip()
    upper = normalized.upper()
    if upper == "OK":
        return True, "OK"
    if upper.startswith("FAIL:") or upper == "FAIL":
        return False, normalized
    return False, f"FAIL: Final Verifier нарушил формат: {normalized[:240]}"
