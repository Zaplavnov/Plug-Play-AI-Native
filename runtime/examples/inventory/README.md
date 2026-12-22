# Inventory Management System

Набор оценки для [Inventory Management System](https://github.com/Manikandeswaran-C/inventory-management-system) (коммит `410186d`): склад на FastAPI, SQLite и React, без учётных записей.

Workflow прошёл на нём без правок под приложение: 5 действий из 5 маршрутов API, 5 возможностей, 5 инструментов. Результат на `gpt-6.1-sol`, 3 попытки на задачу: 30 из 30, `pass_k` 1,0.

Приложение хранит базу в текущем каталоге, поэтому набор запускает его в пустой временной папке (`app.cwd`).

У репозитория нет лицензии, поэтому результаты разведки, каталог и пакет здесь не хранятся: в них попадают фрагменты его кода. Они получаются командами из [`integration/README.md`](../../../integration/README.md), после чего:

```bash
uv run pnp-eval $OUT/pnp.yaml examples/inventory/evals.yaml \
  --app-dir /path/to/inventory-management-system/backend --trials 3
```
