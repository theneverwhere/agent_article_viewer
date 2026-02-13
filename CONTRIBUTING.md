# Contributing

## Быстрый цикл разработки

1. Создайте ветку от `main`.
2. Внесите изменения небольшими логическими коммитами.
3. Перед PR запустите:
   - `python -m py_compile fetcher-service/app.py`
   - `python -m py_compile analyzer-service/app.py`
   - `python -m py_compile streamlit-app/app.py`
   - `python -m pytest -q`
4. Оформите Pull Request по шаблону `.github/pull_request_template.md`.

## Код-стиль

- сохраняйте type hints
- добавляйте короткие поясняющие комментарии в сложных местах
- не коммитьте секреты (`.env`, API keys)

## Тесты

- добавляйте/обновляйте тесты при изменении логики парсинга и LLM-валидации
- для сетевых сценариев prefer mock/stub в unit-тестах
