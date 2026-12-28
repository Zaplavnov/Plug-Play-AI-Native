# Развёртывание через Docker Compose

Корневой Compose запускает отдельные контейнеры `panel` и `runtime`. Они используют общий постоянный workspace: проекты, состояния, выпуски, SQLite, документы RAG, индексы FAISS, журналы и демо. Для демо поднимаются отдельные Compose-проекты с приложением и его зависимостями; второй Runtime не создаётся. Демо получает временный отдельный `app_id`, доступный общему Runtime только пока демо активно.

## Локальный запуск

Требуется Docker Engine/Desktop с Compose v2 и Buildx. Панель использует Docker socket хоста, чтобы собирать и запускать демонстрационные приложения. Это режим только для доверенной машины и доверенных пользователей панели.

```bash
cp .env.example .env
# Заполните OPENAI_API_KEY и OPENAI_MODEL для запуска workflow.
docker compose up --build -d
```

Панель: <http://localhost:8720>. Runtime доступен контейнерам по `http://runtime:8717`, но его порт не опубликован на хост.

ChatMock необязателен. Укажите `OPENAI_BASE_URL=http://chatmock:8000/v1`, затем запустите:

```bash
docker compose --profile chatmock up --build -d
docker compose exec chatmock chatmock login --headless
```

Без ChatMock переменные ngrok не нужны. Не публикуйте порт 8717 на хост без отдельной причины.

## Сервер с ngrok

Подготовьте Linux-хост с Docker Engine, Compose v2 и Buildx. Скопируйте `.env.example` в `.env` и задайте `OPENAI_API_KEY`, `OPENAI_MODEL`, `NGROK_AUTHTOKEN`, зарезервированный постоянный `NGROK_DOMAIN` и `NGROK_ALLOWED_DOMAIN` — домен корпоративных Google аккаунтов, которым разрешён вход.

```bash
docker compose -f compose.yaml -f compose.prod.yaml up --build -d
docker compose -f compose.yaml -f compose.prod.yaml logs -f
```

ngrok защищает панель Google OAuth и ограничивает доступ указанным email-доменом. Его agent API доступен только на отдельной внутренней сети `ngrok-control`, общей у панели и агента; он не опубликован на хосте и недоступен demo-сети. Runtime остаётся во внутренней Compose-сети.

**Ограничение безопасности:** панель по-прежнему получает Docker socket хоста, потому что текущие workflow собирают и запускают код подключаемых репозиториев через Docker CLI. Docker socket фактически даёт привилегии управления хостом. Поэтому эту конфигурацию следует использовать только с доверенными операторами и проверенными репозиториями; OAuth ограничивает вход, но не изолирует исполняемый код. Для публичной мультиарендной production-среды нужен отдельный изолированный runner/daemon, которого здесь нет.

Постоянный домен делает адрес панели стабильным. Создание endpoint для каждого демо выполняется через локальный API ngrok и может упираться в лимиты аккаунта/тарифа: бесплатный план ограничивает число одновременно активных endpoints тремя. При лимите или запрете дополнительных endpoints используйте панельный HTTPS endpoint и публикуйте демо через reverse proxy с маршрутизацией по проекту; текущая конфигурация не выдаёт каждому демо постоянный URL.

## Повседневные команды

```bash
docker compose logs -f panel runtime
docker compose restart
docker compose down
docker compose up --build -d
```

Для production добавляйте `-f compose.prod.yaml` ко всем командам Compose.

## Резервное копирование и восстановление

Workspace по умолчанию находится в `./workspace` и подключён как bind mount, поэтому обычный `docker compose down` данные не удаляет. Архивируйте его при остановленных сервисах либо используйте SQLite-consistent backup для работающей системы:

```bash
tar -czf pnp-workspace-$(date +%F).tar.gz workspace
```

Для восстановления остановите Compose, сохраните текущую папку workspace, распакуйте архив в `./workspace`, затем запустите Compose. Не используйте `docker compose down -v` как способ обычной остановки. Если `PNP_WORKSPACE_PATH` изменён, резервировать и восстанавливать нужно именно эту папку.

## Диагностика

- `docker compose config --quiet` проверяет Compose YAML и обязательные переменные production.
- Если демо не запускается, проверьте `docker compose logs panel`, а затем `workspace/<app_id>/logs/launch.log`.
- Если Runtime возвращает `unknown application`, проверьте `X-PNP-App-ID`, активный marker в `workspace/demos/` для демо и `runtime_registration` для опубликованной версии.
- Если панель не может управлять Docker, проверьте Docker socket и права доступа.
- Если ngrok endpoint демо не создаётся, проверьте `docker compose logs ngrok`, домен/токен, Traffic Policy и лимит одновременных endpoints аккаунта.
- Если LLM недоступна, проверьте `OPENAI_BASE_URL`, `OPENAI_API_KEY` и `OPENAI_MODEL` в `.env`.
