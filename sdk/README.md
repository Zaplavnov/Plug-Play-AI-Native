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
| `onDataChanged` | — | Вызывается после того, как ассистент изменил данные приложения |

Когда действие требует согласия пользователя, чат показывает карточку с описанием действия, параметрами и кнопками «Подтвердить» и «Отменить».

## Обновление страницы после действий ассистента

Ассистент меняет данные через API, и страница об этом не знает, пока не перечитает их. Движок помечает результат операции, в которой приложение приняло изменяющий запрос, и виджет один раз на операцию сообщает об этом:

```jsx
<AssistantWidget endpoint="/ai/agent" onDataChanged={() => queryClient.invalidateQueries()} />
```

В `onDataChanged` приходит `{ operation }` с именем операции. То же событие отправляется в `window` под именем `pnp-ai:data-changed` (константа `DATA_CHANGED_EVENT`) для кода, который не рендерит виджет сам:

```js
window.addEventListener('pnp-ai:data-changed', () => store.reload());
```

Этап [патча](../integration/README.md) передаёт `onDataChanged`, только если в компоненте уже есть функция, которая перечитывает данные.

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
