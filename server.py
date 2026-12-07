import html
import json
import urllib.parse
import hmac
import secrets
import threading
from http.server import HTTPServer, BaseHTTPRequestHandler
from pathlib import Path

from core.truth import get_execution_limits
from core.defect_outbox import Outbox, MANUAL, pipeline_code, read_token, revision, start_worker
from providers.base import (ProviderError, ProviderHTTPError, ProviderRateLimitError,
                            ProviderTruncatedError, ProviderResponseTooLargeError)
from core.engine import load_state, run_cycle
from core.pipeline import run_pipeline
from storage.atomic_json import atomic_write_json, load_json
from storage.atomic_json import JsonStorageError
from security.redaction import TextSafetyError, redact_structure

PORT = 8080
MAX_POST_BYTES = 64_000
ROOT = Path(__file__).resolve().parent
PIPELINE_STATE_FILE = ROOT / "pipeline_state.json"
DEFECTS = None
DEFECT_NOTICE = ""
CSRF = secrets.token_urlsafe(32)


def report_defect(code):
    global DEFECT_NOTICE
    if DEFECTS is None:
        return
    try:
        DEFECTS.record(code)
        DEFECT_NOTICE = "Зарегистрировано локально: " + code
    except Exception:
        DEFECT_NOTICE = "Не удалось записать событие; проверьте хранилище очереди."
        print("[AION DEFECT] Local incident write failed; details hidden.", flush=True)


def exception_code(exc, default):
    if isinstance(exc, ProviderRateLimitError):
        return "provider_rate_limit"
    if isinstance(exc, ProviderHTTPError):
        if exc.status_code in (401, 403):
            return "provider_auth"
        if exc.status_code == 429:
            return "provider_rate_limit"
        return "provider_error"
    if isinstance(exc, ProviderTruncatedError):
        return "provider_truncated"
    if isinstance(exc, ProviderResponseTooLargeError):
        return "provider_response_too_large"
    if isinstance(exc, ProviderError):
        return "provider_error"
    return default


def defect_status():
    if DEFECTS is None:
        return DEFECT_NOTICE or "Очередь не запущена."
    try:
        data = DEFECTS.summary()
        data["transport_configured"] = bool(read_token())
        data["notice"] = DEFECT_NOTICE
        return json.dumps(data, ensure_ascii=False, indent=2)
    except Exception:
        return "Очередь недоступна; детали скрыты."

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

    <div class="card">
        <h3>[CONTROL — single model / single cycle]</h3>
        <form action="/run" method="POST">
            <input type="hidden" name="csrf" value="{{CSRF}}">
            <textarea name="user_prompt" placeholder="Контрольный запрос одной модели..."></textarea>
            <button type="submit">Запустить контрольный цикл</button>
        </form>
    </div>

    <div class="card">
        <h3>[AION PIPELINE — multi-model role rotation when AION_MODELS is set]</h3>
        <form action="/pipeline" method="POST">
            <input type="hidden" name="csrf" value="{{CSRF}}">
            <textarea name="user_prompt" placeholder="Один запрос для сравнения нескольких моделей и ротации ролей..."></textarea>
            <button type="submit" class="pipeline-btn">Запустить сравнительный pipeline</button>
        </form>
    </div>

    <div class="card">
        <h3>[DEFECTS — технические неисправности]</h3>
        <pre>{{DEFECT_STATUS}}</pre>
        <p>Технические ошибки регистрируются автоматически. Для ошибки смысла ответа выберите категорию. Передаются только код, SHA и отпечаток; без вопроса, ответа, памяти, ключей и журналов.</p>
        <form action="/defect" method="POST">
            <input type="hidden" name="csrf" value="{{CSRF}}">
            <select name="category" required>
                <option value="logic">Логическая или фактическая ошибка</option>
                <option value="comparison">Ошибка сравнения моделей</option>
                <option value="memory">Ошибка памяти</option>
                <option value="interface">Ошибка интерфейса</option>
                <option value="no_response">Нет ответа</option>
                <option value="other">Другая неисправность</option>
            </select>
            <button type="submit">Зарегистрировать неисправность</button>
        </form>
    </div>
    <div class="card"><h3>[CURRENT STATE / LAST RESPONSE — single cycle]</h3><pre>{{STATE}}</pre></div>
    <div class="card"><h3>[LAST PIPELINE RESULT]</h3><pre>{{PIPELINE_STATE}}</pre></div>
    <div class="card"><h3>[EXECUTION LIMITS]</h3><pre>{{LIMITS}}</pre></div>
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
    except (JsonStorageError, TextSafetyError, TypeError):
        report_defect(stage)
        return _safe_runtime_error(stage)


def render_home() -> str:
    limits = json.dumps(get_execution_limits(), indent=2, ensure_ascii=False)
    state = json.dumps(_safe_display(load_state, "state_load"), indent=2, ensure_ascii=False)
    pipeline_state = json.dumps(
        _safe_display(load_pipeline_state, "pipeline_state_load"),
        indent=2,
        ensure_ascii=False,
    )
    return (
        HTML_TEMPLATE
        .replace("{{CSRF}}", html.escape(CSRF, quote=True))
        .replace("{{DEFECT_STATUS}}", html.escape(defect_status()))
        .replace("{{LIMITS}}", html.escape(limits))
        .replace("{{STATE}}", html.escape(state))
        .replace("{{PIPELINE_STATE}}", html.escape(pipeline_state))
    )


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
        if self.path in ["/", "/index.html"]:
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'unsafe-inline'; form-action 'self'")
            self.end_headers()
            self.wfile.write(render_home().encode("utf-8"))
        else:
            self.send_response(404)
            self.end_headers()

    def _authorized_form(self, data):
        if DEFECTS is None and self.path != "/defect":
            return True  # compatibility for offline harnesses, not the launched server
        supplied = data.get("csrf", [""])[0]
        if hmac.compare_digest(supplied.encode("utf-8"), CSRF.encode("ascii")):
            return True
        self.send_response(403)
        self.end_headers()
        return False

    def do_POST(self):
        if self.path == "/defect":
            data = self._read_form()
            if data is None or not self._authorized_form(data):
                return
            category = data.get("category", [""])[0]
            if category not in MANUAL or DEFECTS is None:
                self.send_response(400 if category not in MANUAL else 503)
                self.end_headers()
                return
            report_defect(MANUAL[category])
            self.send_response(303)
            self.send_header("Location", "/")
            self.end_headers()
        elif self.path == "/run":
            parsed_data = self._read_form()
            if parsed_data is None or not self._authorized_form(parsed_data):
                return
            user_prompt = parsed_data.get("user_prompt", [""])[0]
            try:
                run_cycle(user_prompt if user_prompt.strip() else None)
            except Exception as exc:
                report_defect(exception_code(exc, "control_exception"))
                print("[ERROR] Cycle execution failed; details hidden")
            self.send_response(303)
            self.send_header("Location", "/")
            self.end_headers()

        elif self.path == "/pipeline":
            parsed_data = self._read_form()
            if parsed_data is None or not self._authorized_form(parsed_data):
                return
            user_prompt = parsed_data.get("user_prompt", [""])[0].strip()
            if user_prompt:
                try:
                    result = run_pipeline(user_prompt)
                except Exception as exc:
                    report_defect(exception_code(exc, "pipeline_exception"))
                    result = _safe_runtime_error("server")
                else:
                    code = pipeline_code(result)
                    if code:
                        report_defect(code)
                try:
                    save_pipeline_state(result)
                except (JsonStorageError, TextSafetyError, TypeError):
                    report_defect("pipeline_storage")
                    print("[ERROR] Pipeline state was not persisted; details hidden")
            else:
                try:
                    save_pipeline_state({"status": "error", "detail": "Пустая задача"})
                except (JsonStorageError, TextSafetyError, TypeError):
                    report_defect("pipeline_storage")
                    print("[ERROR] Empty-task state was not persisted; details hidden")
            self.send_response(303)
            self.send_header("Location", "/")
            self.end_headers()
        else:
            self.send_response(404)
            self.end_headers()


if __name__ == "__main__":
    stop = threading.Event()
    try:
        DEFECTS = Outbox(Path.home() / ".local" / "share" / "aion-defects" / "queue.sqlite3", revision(ROOT))
    except Exception:
        DEFECT_NOTICE = "Очередь неисправностей не запущена; проверьте версию и локальное хранилище."
        print("[AION DEFECT] Outbox initialization failed; details hidden.", flush=True)
    server = HTTPServer(("127.0.0.1", PORT), AionHandler)
    worker = start_worker(DEFECTS, stop) if DEFECTS is not None else None
    print(f"[AION INTERACTIVE SERVER STARTED] http://localhost:{PORT}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[AION SERVER STOPPED]")
    finally:
        stop.set()
        server.server_close()
