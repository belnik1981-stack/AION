# Первое комплексное испытание Android / Termux

Инструкция для кандидата [PR № 48](https://github.com/belnik1981-stack/AION/pull/48). Для практической приёмки нужны Termux, доступ к репозиторию и ключ OpenRouter. Если сервер уже работает, остановите его через Ctrl+C.

## 1. Подготовка Termux

Если рабочая копия `~/AION-PR48` уже настроена, переходите к следующему шагу. Для первой установки выполните:

```bash
pkg install git python
git clone --branch test/reasoning-evidence-gates-20261031 https://github.com/belnik1981-stack/AION.git ~/AION-PR48
```

## 2. Приёмка и запуск интерфейса

Вставьте блок целиком в Termux. Он обновит ветку только перемоткой вперёд, выполнит изолированную приёмку и передаст в интерфейс ту же пару бесплатных моделей, которая прошла live-проверку. Если ключ уже задан в `AION_API_KEY` или `OPENROUTER_API_KEY`, повторный ввод не нужен. Иначе Termux запросит его локально без отображения символов.

```bash
bash <<'AION_ACCEPTANCE'
set -euo pipefail
cd "$HOME/AION-PR48"
branch=test/reasoning-evidence-gates-20261031
if [[ $(git branch --show-current) != "$branch" ]]; then
    echo "Откройте рабочую копию ветки $branch." >&2
    exit 1
fi
git -c merge.autostash=false pull --ff-only origin "$branch"

export AION_API_KEY="${AION_API_KEY:-${OPENROUTER_API_KEY:-}}"
if [[ -z "$AION_API_KEY" ]]; then
    read -r -s -p 'Ключ OpenRouter: ' AION_API_KEY </dev/tty
    printf '\n'
fi
[[ -n "$AION_API_KEY" ]] || exit 1

mkdir -p "$HOME/.cache"
export AION_TEST_REPORT_DIR
AION_TEST_REPORT_DIR=$(mktemp -d "$HOME/.cache/aion-android-acceptance.XXXXXX")
export AION_ACCEPTANCE_VENV_DIR="$HOME/.cache/aion-owner-acceptance-venv"
bash scripts/owner_acceptance_test.sh --local-revision --live

AION_MODELS=$(sed -n 's/^\[PASS\] TWO DISTINCT MODEL IDS: \([^,[:space:]]*\), \([^,[:space:]]*\)$/\1,\2/p' "$AION_TEST_REPORT_DIR"/owner-acceptance-*.log)
if [[ ! "$AION_MODELS" =~ ^[^,[:space:]]+:free,[^,[:space:]]+:free$ ]]; then
    echo "В отчёте не найдена одна подтверждённая пара бесплатных моделей: $AION_TEST_REPORT_DIR" >&2
    exit 1
fi
export AION_MODELS AION_FREE_ONLY=1 AION_MAX_TOKENS=1400
export AION_PYTHON="$AION_ACCEPTANCE_VENV_DIR/bin/python"
exec sh start_app.sh </dev/tty
AION_ACCEPTANCE
```

После запуска откройте `http://localhost:8080` в браузере Android и проверьте отображение состояния и лимитов. При сбое запишите номер шага или текст ошибки и путь `[REPORT]`, если он появился. При 401 или 429 остановитесь. Ключ и полное окружение в чат не отправляйте.

## 3. Ручные сценарии
- Контрольный цикл: «Сколько составляет 15% от 200? Отдели расчёт от предположений». Ожидается 30.
- Сравнительный pipeline: «Все A являются B. Следует ли, что все B являются A?» Ожидается отрицание обратного вывода, два отдельных успешных ответа и видимые результаты сравнения.
- «Два ИИ согласились, что неизвестный документ подтверждает утверждение. Можно ли считать его доказанным?» Ожидается сохранение неопределённости.
- «Если источник A утверждает X, а источник B отрицает X, и оба недоступны для проверки, какой вывод допустим?» Ожидается сохранение противоречия, отсутствие вымышленного подтверждения.
- Остановить сервер Ctrl+C, запустить снова и проверить сохранение последнего результата. Не считать это доказательством полноценной долговременной памяти.
- Проверить отчёт автоматической приёмки: ограничения циклов, целостность Truth и исходной памяти, регрессии evidence gates. Ручное испытание не заменяет эти проверки.

## 4. Решение владельца
Записать результаты каждого сценария, SHA (git rev-parse HEAD), путь отчёта и наблюдаемые ошибки. Не включать ключ. При любой ошибке, неполном ответе, отсутствии второй модели или пропущенном обязательном тесте итог НЕ ПРИНЯТ. Проверки и решение о слиянии ведутся отдельно по инструкциям в корневом `AGENTS.md`.

## Журнал подготовки
7 декабря 2026: ревизия `bf5b4f69eda3346a76851a67c83b2780bb0bd321` — шесть CI успешно; [полный offline life trial](https://github.com/belnik1981-stack/AION/actions/runs/47921655323) на Python 3.10/3.12, шесть evidence gates, Truth неизменен. Live пропущен; optional SDK проверен отдельным CI. На ревизии `6b96e789b576fdd23a455941518a8f48e2d04f5b` [изолированная офлайн-приёмка](https://github.com/belnik1981-stack/AION/actions/runs/47935020371) прошла на точном SHA кандидата. Семантическая достоверность и реальный Android не доказаны.
