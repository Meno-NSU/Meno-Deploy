# Рабочий профиль RAGU на 16 декабря 2026 года

Шлюз Менона слушает порт 9006, рабочий стенд RAGU — 9007, веб-клиент — 9012.
В реестре шлюза запись стенда содержит `id=ragu`, `url=http://127.0.0.1:9007`,
`arena=true` и `arena_answer_model=true`. Для обычного диалога RAGU использует
Gemma 4 26B на H100 для переписывания вопроса, LLM-реранжирования и ответа.
Gemma 4 12B на A6000 доступна для арены и на случай отказа основного сервера.

Проверенные версии исходников

| Служба | Git |
| --- | --- |
| RAGU с индексом сокращений | [6116742](https://github.com/Meno-NSU/Meno-RAGU-Core/commit/6116742d0681686c1881e7b6a46b1fed5d8223e2) |
| Шлюз, снимок рабочей версии | [9dfb6a1](https://github.com/Meno-NSU/Meno-Stand-RAG-Core/commit/9dfb6a16597ab328bc2462eaf66105c2b384dc25) |
| Веб-клиент | [ba37527](https://github.com/Meno-NSU/Meno-Web/commit/ba375271cb11536c29f346dedc8c19ab66e1f1f0) |

## Зависимости

Профиль `compose.ragu-production.yaml` дополняет `compose.backend.yaml` на
Linux. Он задаёт настройки RAGU и запускает прокси для BGE. Шлюз, веб-клиент,
Qdrant с готовой коллекцией, модельные серверы и соединения с GPU обслуживаются
отдельно. Адреса серверов, ключи, корпус, базы и бинарный индекс остаются на хосте.

Прокси Gemma из `docker/models/model_relay.py` принимает запросы внутри
доверенной сети. На узле прокси укажите корневые URL без `/v1` в
`MENO_H100_URL` и `MENO_A6000_URL`. В файле по пути `MENO_AUDIT_PROXY_CONTROL`
(по умолчанию `/etc/meno/proxy-control.json`) задайте `{"backend":"h100"}`.
Для локальной установки из `docker/models` с Python-зависимостями RAGU запустите
`python -m uvicorn model_relay:app --host 127.0.0.1 --port 9022`.
В запросах с заголовком `X-Meno-Exact-Model: 1` прокси сохраняет запрошенную
модель. При отказе выбор резервной модели остаётся за RAGU.

Сервис `pooling` слушает 127.0.0.1 на порту 18001. Для BGE-M3 и первого
ранжирования BGE нужны локальные подключения к H100 на 18037 и 18038,
к резерву на 8001 и 8002 и к дополнительному профилю ранжирования на 19482.
При внешнем запуске прокси укажите `RAGU_EMBEDDER_URL` и
`RAGU_ENGINE_RERANKER_URL` и запускайте только `core`.

## Сборка с готовым корпусом

1. Выполните `./scripts/backend.sh init`. В закрытом `.env.backend` укажите
   `CORE_SOURCE_DIR=../Meno-RAGU-Core`, абсолютный `KNOWLEDGE_DIR` с корпусом
   и графом и `RAGU_PRIMARY_URL=http://127.0.0.1:9022` для локального прокси
   или адрес действующего прокси. Основной адрес должен быть один.
   `VLLM_FALLBACK_ENDPOINTS` по умолчанию равен `http://127.0.0.1:9020`,
   `QDRANT_URL` — `http://127.0.0.1:6433`. Сохраните действующие секреты
   при обновлении существующей установки.
2. Соберите образ и индекс. Команды выполняются из корня Meno-Deploy.

```bash
compose_ragu() {
  docker compose --env-file .env.backend -f compose.backend.yaml -f compose.ragu-production.yaml "$@"
}
compose_ragu build core
compose_ragu run --no-deps --rm core /app/.venv/bin/python scripts/build_abbreviation_index.py /app/var/abbr-v1-20261216.bin --workers 8
compose_ragu up -d pooling core
```

3. Дождитесь успешного ответа `curl -fsS http://127.0.0.1:9007/readyz`.
   Проверьте событие `abbreviation_index_loaded` в журнале `core`,
   доступность моделей в шлюзе и маршрут тестового запроса.

Каталог `/app/data` подключён только для чтения. Индекс хранится в именованном
томе `/app/var`. После изменения корпуса, ключей словаря или токенизации
повторите сборку индекса и перезапустите `core`, чтобы открыть новый файл.
При недоступном индексе RAGU вычисляет совпадения в момент запроса.

Проверка профилей выполняется командой `python3 -m unittest discover -s tests -v`.
Тесты двух прокси запускаются командой `python -m pytest -q` из `docker/models`
в окружении RAGU с установленным pytest.
