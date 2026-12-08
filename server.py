import html
import hashlib
import json
import re
import urllib.parse
from http.server import HTTPServer, BaseHTTPRequestHandler
from pathlib import Path

from core.truth import get_execution_limits
from core.engine import load_state, run_cycle
from core.runtime_budget import RuntimeLimitError
from core.pipeline import run_pipeline
from storage.atomic_json import atomic_write_json, load_json
from storage.atomic_json import JsonStorageError
from storage.runtime_paths import runtime_root
from security.redaction import TextSafetyError, redact_structure
from memory.session import (
    SessionStorageError, recover_interrupted, snapshot as session_snapshot,
)
from providers.base import ProviderHTTPError, ProviderRateLimitError, ProviderTruncatedError

PORT = 8080
MAX_POST_BYTES = 64_000
ROOT = Path(__file__).resolve().parent
INSTANCE_ID = hashlib.sha256(str(ROOT.resolve()).encode("utf-8")).hexdigest()[:16]
DATA_ID = hashlib.sha256(str(runtime_root(ROOT).resolve()).encode("utf-8")).hexdigest()[:16]
PIPELINE_STATE_FILE = runtime_root(ROOT) / "pipeline_state.json"
# The loopback HTTPServer serializes requests. Keep only the latest redacted receipt.
LAST_CYCLE_RECEIPT = None

HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="ru">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>AION Interactive Control</title>
    <style>
        body { font-family: monospace; background: #121212; color: #00ff66; padding: 15px; margin: 0; }
        h2 { color: #ffffff; border-bottom: 1px solid #00ff66; padding-bottom: 5px; }
        .card { background: #1e1e1e; border: 1px solid #333; padding: 12px; margin-bottom: 15px; border-radius: 6px; }
        pre { white-space: pre-wrap; word-wrap: break-word; color: #cccccc; font-size: 13px; }
        textarea { width: 100%; height: 80px; background: #0d0d0d; color: #00ff66; border: 1px solid #00ff66; border-radius: 4px; padding: 8px; box-sizing: border-box; font-family: monospace; margin-bottom: 10px; }
        button { background: #00ff66; color: #000; border: none; padding: 12px 20px; font-weight: bold; cursor: pointer; border-radius: 4px; width: 100%; font-size: 14px; }
        button:hover { background: #00cc55; }
        .pipeline-btn { background: #ffaa00; }
        .pipeline-btn:hover { background: #cc8800; }
    </style>
</head>
<body>
    <h2>AION Control Panel</h2>
    <p id="wait-status" role="status" hidden>Выполняется запрос…</p>
    <script src="/ui.js" defer></script>
    {{RUN_STATUS}}

    <div class="card">
        <h3>Вопрос</h3>
        <form action="/run" method="POST">
            <textarea name="user_prompt" placeholder="Напишите вопрос для AION...">{{RETRY_PROMPT}}</textarea>
            <button type="submit">Задать вопрос</button>
        </form>
    </div>
    {{LAST_ANSWER}}

    <details class="card"{{PIPELINE_OPEN}}>
        <summary>Сравнение моделей (pipeline)</summary>
        <form action="/pipeline" method="POST">
            <textarea name="user_prompt" placeholder="Один запрос для сравнения нескольких моделей и ротации ролей..."></textarea>
            <button type="submit" class="pipeline-btn">Запустить сравнительный pipeline</button>
        </form>
        {{PIPELINE_ANSWER}}
    </details>

    <details class="card"><summary>Техническая диагностика и история</summary>
    <div class="card"><h3>[CURRENT STATE / LAST RESPONSE — single cycle]</h3><pre>{{STATE}}</pre></div>
    <div class="card"><h3>[OPERATIONAL MEMORY]</h3><pre>{{SESSION_STATE}}</pre></div>
    <div class="card"><h3>[LAST PIPELINE RESULT]</h3><pre>{{PIPELINE_STATE}}</pre></div>
    <div class="card"><h3>[EXECUTION LIMITS]</h3><pre>{{LIMITS}}</pre></div>
    </details>
</body>
</html>
"""


def load_pipeline_state() -> dict:
    return load_json(PIPELINE_STATE_FILE, default_factory=dict, expected_type=dict)


def save_pipeline_state(result: dict) -> None:
    safe_result, _ = redact_structure(result)
    atomic_write_json(PIPELINE_STATE_FILE, safe_result, expected_type=dict)


def _safe_runtime_error(stage: str) -> dict:
    return {
        "status": "error",
        "stage": stage,
        "detail": "Операция безопасно остановлена; недоверенные детали скрыты.",
    }


def _safe_display(loader, stage: str) -> dict:
    try:
        value = loader()
        safe, _ = redact_structure(value)
        return safe
    except (JsonStorageError, SessionStorageError, TextSafetyError, TypeError):
        return _safe_runtime_error(stage)


UI_JS = """document.querySelectorAll('form').forEach(form => {
  form.addEventListener('submit', () => {
    document.getElementById('wait-status').hidden = false;
    const button = form.querySelector('button[type=submit]');
    if (button) button.disabled = true;
  });
});
window.addEventListener('pageshow', () => {
  document.getElementById('wait-status').hidden = true;
  document.querySelectorAll('button[type=submit]').forEach(button => button.disabled = false);
});
"""


def _cycle_receipt(prompt: str, result=None, error: str = "") -> dict:
    safe = _safe_display(lambda: {"prompt": prompt, "result": result or {}}, "receipt")
    if safe.get("status") == "error":
        return {"prompt": "", "error": "Не удалось безопасно показать результат."}
    value = safe.get("result", {})
    answer = value.get("last_answer") if isinstance(value, dict) else None
    if not error and (not isinstance(answer, str) or not answer.strip()
                      or value.get("status") not in {"idle", "ok"}):
        error = "Ответ отсутствует или не завершён."
    return {"prompt": safe.get("prompt", ""), "answer": answer if not error else "",
            "error": error}


def render_home(run_status: str = "", *, pipeline_open: bool = False) -> str:
    limits = json.dumps(get_execution_limits(), indent=2, ensure_ascii=False)
    state_data = _safe_display(load_state, "state_load")
    state = json.dumps(state_data, indent=2, ensure_ascii=False)
    pipeline_data = _safe_display(load_pipeline_state, "pipeline_state_load")
    pipeline_state = json.dumps(pipeline_data, indent=2, ensure_ascii=False)
    pipeline_answer = ""
    if pipeline_data:
        answer = pipeline_data.get("final_answer")
        if pipeline_data.get("status") == "ok" and isinstance(answer, str) and answer.strip():
            pipeline_answer = "<h3>Результат сравнения</h3><pre>" + html.escape(answer) + "</pre>"
        else:
            pipeline_answer = "<p role=\"alert\">Сравнение не завершено. Подробности в диагностике.</p>"
    session_data = _safe_display(lambda: session_snapshot(limit=5), "session_load")
    session_state = json.dumps(session_data, indent=2, ensure_ascii=False)
    last_answer = ""
    retry_prompt = ""
    tasks = session_data.get("tasks", []) if isinstance(session_data, dict) else []
    latest = next((task for task in tasks if task.get("kind") == "cycle"), None)
    receipt = LAST_CYCLE_RECEIPT
    task_id = ""
    if receipt is None and latest:
        task_id = str(latest.get("id", ""))
        result = latest.get("result") or {}
        error = "" if latest.get("status") == "completed" else (
            "Запрос не завершён. Повторите при необходимости.")
        receipt = _cycle_receipt(str(latest.get("prompt", "")), result, error)
    elif receipt is None and state_data.get("last_answer"):
        receipt = _cycle_receipt(str(state_data.get("last_user_prompt", "")), state_data)
    elif receipt and latest and latest.get("prompt") == receipt.get("prompt"):
        result = latest.get("result") or {}
        if receipt.get("answer") and result.get("last_answer") == receipt["answer"]:
            task_id = str(latest.get("id", ""))
    if receipt:
        prompt = str(receipt.get("prompt", ""))
        error = receipt.get("error", "")
        if error:
            retry_prompt = prompt
        last_answer = (
            '<div class="card"><h3>Результат последнего запроса</h3>'
            '<p>Вопрос:</p><pre>' + html.escape(prompt) + '</pre>'
            + ('<p role="alert">' + html.escape(error) + '</p>' if error else
               '<p>Ответ:</p><pre>' + html.escape(receipt.get("answer", "")) + '</pre>')
            + ('<p>ID записи памяти: ' + html.escape(task_id) + '</p>' if task_id else '')
            + '</div>'
        )
    notice = (
        '<div class="card" role="status">' + html.escape(run_status) + '</div>'
        if run_status else ""
    )
    values = {
        "RUN_STATUS": notice, "LAST_ANSWER": last_answer,
        "RETRY_PROMPT": html.escape(retry_prompt), "LIMITS": html.escape(limits),
        "STATE": html.escape(state), "PIPELINE_STATE": html.escape(pipeline_state),
        "SESSION_STATE": html.escape(session_state),
        "PIPELINE_ANSWER": pipeline_answer, "PIPELINE_OPEN": " open" if pipeline_open else "",
    }
    # One pass: untrusted text containing a template marker stays literal.
    return re.sub(r"\{\{([A-Z_]+)\}\}", lambda m: values.get(m[1], m[0]), HTML_TEMPLATE)



class AionHandler(BaseHTTPRequestHandler):
    def _read_form(self) -> dict[str, list[str]] | None:
        try:
            content_length = int(self.headers.get("Content-Length", 0))
        except ValueError:
            content_length = 0
        if content_length < 0 or content_length > MAX_POST_BYTES:
            self.send_response(413)
            self.end_headers()
            return None
        post_data = self.rfile.read(content_length).decode("utf-8", errors="replace")
        return urllib.parse.parse_qs(post_data)

    def do_GET(self):
        if self.path == "/ui.js":
            self.send_response(200)
            self.send_header("Content-Type", "application/javascript; charset=utf-8")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(UI_JS.encode("utf-8"))
            return
        if self.path in ["/", "/index.html", "/?cycle_ok=1", "/?cycle_error=1",
                         "/?cycle_error=401", "/?cycle_error=429",
                         "/?cycle_error=truncated", "/?pipeline_done=1"]:
            notice = ""
            if self.path == "/?cycle_ok=1":
                notice = "Запрос завершён. Проверьте ответ и новую запись памяти ниже."
            elif self.path == "/?cycle_error=1":
                notice = "Запрос завершился ошибкой. Проверьте причину и повторите сохранённый вопрос."
            elif self.path == "/?cycle_error=401":
                notice = "HTTP 401: ключ отклонён. Проверьте настройки доступа."
            elif self.path == "/?cycle_error=429":
                notice = "HTTP 429: лимит запросов. Не повторяйте вопрос сразу. Вопрос сохранён для повторной отправки."
            elif self.path == "/?cycle_error=truncated":
                notice = "Ответ модели усечён и не сохранён как успешный."
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-AION-Instance", INSTANCE_ID)
            self.send_header("X-AION-Data", DATA_ID)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'unsafe-inline'; form-action 'self'")
            self.end_headers()
            self.wfile.write(render_home(notice, pipeline_open=self.path == "/?pipeline_done=1").encode("utf-8"))
        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self):
        global LAST_CYCLE_RECEIPT
        if self.path == "/run":
            parsed_data = self._read_form()
            if parsed_data is None:
                return
            user_prompt = parsed_data.get("user_prompt", [""])[0]
            result = None
            error = ""
            try:
                result = run_cycle(user_prompt if user_prompt.strip() else None)
                location = "/?cycle_ok=1"
            except ProviderRateLimitError:
                error = "HTTP 429: лимит запросов провайдера."
                location = "/?cycle_error=429"
            except ProviderHTTPError as exc:
                error = "HTTP 401: ключ отклонён." if exc.status_code == 401 else "Ошибка HTTP провайдера."
                location = "/?cycle_error=401" if exc.status_code == 401 else "/?cycle_error=1"
            except ProviderTruncatedError:
                error = "Ответ модели усечён."
                location = "/?cycle_error=truncated"
            except RuntimeLimitError:
                error = "Достигнут лимит времени или числа вызовов."
                location = "/?cycle_error=1"
            except Exception:
                print("[ERROR] Cycle execution failed; details hidden")
                error = "Запрос завершился ошибкой. Технические детали скрыты."
                location = "/?cycle_error=1"
            LAST_CYCLE_RECEIPT = _cycle_receipt(user_prompt or "Продолжить предыдущий контекст", result, error)
            if LAST_CYCLE_RECEIPT.get("error") and location == "/?cycle_ok=1":
                location = "/?cycle_error=1"
            self.send_response(303)
            self.send_header("Location", location)
            self.end_headers()

        elif self.path == "/pipeline":
            parsed_data = self._read_form()
            if parsed_data is None:
                return
            user_prompt = parsed_data.get("user_prompt", [""])[0].strip()
            if user_prompt:
                try:
                    result = run_pipeline(user_prompt)
                except Exception:
                    result = _safe_runtime_error("server")
                try:
                    save_pipeline_state(result)
                except (JsonStorageError, TextSafetyError, TypeError):
                    print("[ERROR] Pipeline state was not persisted; details hidden")
            else:
                try:
                    save_pipeline_state({"status": "error", "detail": "Пустая задача"})
                except (JsonStorageError, TextSafetyError, TypeError):
                    print("[ERROR] Empty-task state was not persisted; details hidden")
            self.send_response(303)
            self.send_header("Location", "/?pipeline_done=1")
            self.end_headers()
        else:
            self.send_response(404)
            self.end_headers()


if __name__ == "__main__":
    recover_interrupted()
    server = HTTPServer(("127.0.0.1", PORT), AionHandler)
    print(f"[AION INTERACTIVE SERVER STARTED] http://localhost:{PORT}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[AION SERVER STOPPED]")
