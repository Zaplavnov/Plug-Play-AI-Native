# Daylist

Набор оценки для [Daylist](https://github.com/lestivi10/foci-todo) (коммит `4c248f2`): список дел на React, FastAPI и SQLite, без учётных записей.

Workflow прошёл на нём без правок под приложение: 5 действий из 5 маршрутов API, 11 возможностей, 11 инструментов. Результат на `gpt-6.1-sol`, 3 попытки на задачу: 33 из 33, `pass_k` 1,0.

У репозитория нет лицензии, поэтому результаты разведки, каталог и пакет здесь не хранятся: в них попадают фрагменты его кода. Они получаются командами из [`integration/README.md`](../../../integration/README.md), после чего:

```bash
uv run pnp-eval $OUT/pnp.yaml examples/daylist/evals.yaml --app-dir /path/to/foci-todo/backend --trials 3
```
