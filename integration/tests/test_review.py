import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from review import failed_attempts, review  # noqa: E402
from test_stages import Script  # noqa: E402

REPORT = {"results": {
    "list": [{"passed": True, "tools": ["list_items"], "answer": "Молоко", "failures": []}],
    "contacts": [{"passed": True, "tools": [], "answer": "", "failures": []},
                 {"passed": False, "tools": ["list_contacts"], "answer": "Имён в списке нет",
                  "failures": ["answer lacks 'Анна'"]}],
}}
SUITE = {"tasks": [{"id": "list", "prompt": "Покажи товары", "capability": "list_items"},
                   {"id": "contacts", "prompt": "Покажи контакты с именами", "capability": "list_contacts",
                    "answer_contains": ["Анна"]}]}
CATALOG = {"capabilities": [{"id": "list_contacts", "title": "Контакты", "effect": "read", "behavior": "Показать контакты.",
                             "inputs": {}, "bindings": [{"method": "GET", "path": "/contacts"}]}]}
SURVEY = {"actions": [{"method": "GET", "path": "/contacts", "returns": "Список contactUserId без имён."}]}


def test_only_the_tasks_that_failed_are_reviewed_and_the_model_sees_what_the_capability_returns():
    assert list(failed_attempts(REPORT)) == ["contacts"]
    model = Script({"cause": "nobody", "explanation": "?"},
                   {"cause": "task", "explanation": "Задача ждёт имя контакта, а запрос возвращает только идентификаторы."})
    verdicts = review(model, "m", SUITE, REPORT, CATALOG, SURVEY)
    assert verdicts == {"contacts": {"cause": "task",
                                     "explanation": "Задача ждёт имя контакта, а запрос возвращает только идентификаторы."}}
    asked = model.requests[0][1]["content"]
    assert "Список contactUserId без имён." in asked and "answer lacks 'Анна'" in asked and "Имён в списке нет" in asked
    assert len(model.requests) == 2  # an answer outside the three causes is sent back for correction
