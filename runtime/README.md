# Runtime — движок агента

Принимает готовый [integration package](../docs/integration.md) и запускает агента, который работает с приложением через его HTTP API. Сам пакет через LLM повторно не прогоняется: каждая операция становится инструментом, а её `steps` выполняет общий детерминированный исполнитель.

## Как устроено

| Модуль | Назначение |
|---|---|
| `pnp_runtime/package.py` | Контракт пакета (`schema_version: 1`), повторяет [`integration/manifest.py`](../integration/manifest.py) workflow интеграции |
| `pnp_runtime/executor.py` | Исполнитель: подставляет входы, поля предыдущих ответов, проверяет условия, шлёт HTTP-запросы |
| `pnp_runtime/tools.py` | Делает из операций инструменты: имя — `capability_id`, параметры — `inputSchema` |
| `pnp_runtime/agent.py` | Агентный цикл (LangChain `create_agent` на LangGraph) с подтверждениями через interrupt |
| `pnp_runtime/server.py` | HTTP API: эндпоинт `POST /agent` с потоком событий [AG-UI](https://docs.ag-ui.com) |
| `pnp_runtime/cli.py` | Консольный чат для проверки |

Учётные данные пользователя движок не хранит. Они приходят вместе с `httpx.Client`, через который исполнитель обращается к API приложения (заголовки `Cookie` и `Authorization` входящего запроса).

### Подтверждения

Нужно ли подтверждение, определяет пакет: необязательное поле операции `confirmation` со значением `required` или `none`. Его заполняет этап согласования. Пока поля нет, движок запрашивает подтверждение для любой операции, в которой есть шаг, отличный от `GET`.

### Границы и ошибки

- За один ход пользователя агент делает не больше 12 обращений к модели и 20 вызовов инструментов, затем останавливается и сообщает об этом.
- Ошибки инструментов типизированы: `INVALID_ARGUMENT`, `NOT_FOUND`, `FORBIDDEN`, `CONFLICT`, `TEMPORARY_FAILURE`. По типу модель решает, исправлять аргументы, уточнять у пользователя или повторять.
- Каждый запрос движка к API приложения несёт заголовок `X-PNP-Agent: assistant`, чтобы в логах приложения действия ассистента отличались от действий пользователя.

## Запуск

Нужны Python 3.11+ и `uv`.

```bash
uv sync
uv run pytest
```

Консольный чат с запущенным приложением. Модель подключается через OpenAI-совместимый API: задайте `OPENAI_API_KEY`, при необходимости `OPENAI_BASE_URL`.

```bash
uv run pnp-chat ../integration/tasktracker-integration.json \
  --base-url http://127.0.0.1:1717 --model YOUR_MODEL \
  --app-name "Task Tracker" --app-description "Локальная доска задач с проектами, колонками и тегами."
```

Подойдёт любой OpenAI-совместимый сервер с поддержкой вызова функций, например локальный [ChatMock](https://github.com/RayBytes/ChatMock), см. [ниже](#модель-через-chatmock). Движок обращается к Chat Completions API.

Вызовы инструментов и их ответы печатаются в stderr. Перед изменяющей операцией чат спрашивает подтверждение.

## HTTP API

```bash
PNP_PACKAGE=../integration/tasktracker-integration.json \
PNP_APP_BASE_URL=http://127.0.0.1:1717 OPENAI_MODEL=YOUR_MODEL \
PNP_APP_NAME="Task Tracker" uv run pnp-serve
```

Сервер слушает `127.0.0.1:8717` (`PNP_HOST`, `PNP_PORT`). `POST /agent` принимает `RunAgentInput` протокола AG-UI и отвечает потоком событий (SSE). `GET /health` показывает список инструментов.

Приложение проксирует на этот сервер путь своего домена, например `/ai/`. Тогда браузер сам присылает куки пользователя, а движок пересылает `Cookie` и `Authorization` в API приложения. Прокси не должен буферизовать ответ (для nginx — `proxy_buffering off`).

Когда операция требует подтверждения, запуск завершается событием `RUN_FINISHED` с `outcome.type = "interrupt"`. Клиент продолжает его новым запросом с полем `resume`: `payload` равен `{"decisions": [{"type": "approve"}]}` или `{"type": "reject"}`.

Ограничения прототипа: диалоги хранятся в памяти процесса, а доступ к диалогу определяется только знанием `threadId`.

Чат-виджет для приложения — [React SDK](../sdk/README.md).

Тесты и примеры используют пакет [`integration/tasktracker-integration.json`](../integration/tasktracker-integration.json), полученный workflow интеграции на Task Tracker.

## Модель через ChatMock

ChatMock даёт OpenAI-совместимый API поверх личной подписки ChatGPT. В `compose.yaml` он описан как сервис на `127.0.0.1:8000`. Каждый входит под своей учётной записью, данные входа хранятся в локальном томе Docker и в репозиторий не попадают.

```bash
docker compose up -d --build chatmock
docker compose exec chatmock chatmock login --headless   # один раз
```

Переменные для движка: `OPENAI_BASE_URL=http://127.0.0.1:8000/v1`, `OPENAI_API_KEY=chatmock` (любая непустая строка), `OPENAI_MODEL` — одна из моделей `curl http://127.0.0.1:8000/v1/models`.
