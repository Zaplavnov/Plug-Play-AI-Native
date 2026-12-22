# pnp-ai-react — чат-виджет

React-компонент, который добавляет в приложение чат с ИИ-ассистентом. Построен на [assistant-ui](https://www.assistant-ui.com) и протоколе [AG-UI](https://docs.ag-ui.com), обе библиотеки под лицензией MIT. Серверная часть — [runtime](../runtime/README.md).

## Подключение к приложению

Эти два шага делает за разработчика этап [`integration/patch.py`](../integration/README.md): он выдаёт патч для `git apply`. Вручную это выглядит так.

1. Установить пакет и добавить компонент в корень приложения:

   ```jsx
   import { AssistantWidget } from 'pnp-ai-react';

   <AssistantWidget endpoint="/ai/agent" />
   ```

2. Проксировать путь `/ai/` своего сервера на runtime. Тогда запросы чата идут на домен приложения, и браузер сам передаёт сессию пользователя. Пример для Fastify:

   ```js
   import httpProxy from '@fastify/http-proxy';

   await app.register(httpProxy, { upstream: process.env.AI_RUNTIME_URL, prefix: '/ai' });
   ```

Стили подключаются сами. React берётся из приложения (18 или 19).

## Параметры

| Параметр | По умолчанию | Назначение |
|---|---|---|
| `endpoint` | `/ai/agent` | Адрес эндпоинта runtime |
| `headers` | — | Дополнительные заголовки, если приложение авторизует по токену |
| `title` | `Ассистент` | Заголовок окна |
| `placeholder`, `greeting` | — | Тексты поля ввода и пустого чата |
| `defaultOpen` | `false` | Открыть чат сразу |

Когда действие требует согласия пользователя, чат показывает карточку с описанием действия, параметрами и кнопками «Подтвердить» и «Отменить».

## Сборка

```bash
npm install
npm run build   # проверка типов и dist/index.js
npm pack        # pnp-ai-react-0.1.0.tgz для установки в приложение
```

Пакет пока не опубликован в npm. В приложение он ставится из архива в папке `vendor/`. Собрать пакет и обновить его в приложении одной командой:

```bash
./vendor.sh /path/to/application
```
