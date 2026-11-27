# План реализации фоновых задач и прогресс-бара (`feature/background-jobs`)

Ветка: `feature/background-jobs` (ответвлена от `master` на `855c8aa`).
Основание: раздел «Фоновые задачи и масштабирование на большие НПА» в [`DIPLOMA.md`](../DIPLOMA.md).

---

## 1. Цель и мотивация

Вынести долгие LLM-операции (обработка больших НПА уровня кодексов РБ, переобработка фрагментов,
аудит документов и извлечение положений) из синхронных HTTP-запросов в надёжную **очередь фоновых
задач на базе PostgreSQL**:

- освободить воркеры Uvicorn от многоминутного ожидания ответов моделей и убрать риск обрыва по
  таймауту браузера или nginx;
- показывать пользователю **живой прогресс** (`N из M фрагментов`, текущий этап, ожидание при
  `429`/`503`) в реальном времени (SSE с fallback на polling) и разрешить уходить на другие страницы
  во время выполнения;
- дать возможность **отменять** долгие задачи и **продолжать** частично обработанные НПА без потери
  уже извлечённых правил;
- добавить **управляемый ограничитель скорости (rate limiter)** и устойчивые повторы при `429`/`503`
  с учётом `Retry-After`, экспоненциального backoff с джиттером и прерываемого ожидания при отмене;
- автоматически восстанавливать «зависшие» задачи при перезапуске контейнера или падении воркера
  (heartbeat + lease timeout), устранив вечный статус `processing` у документов и НПА;
- заложить единую подсистему фоновых задач (`edm_auditor.jobs`), на которой позже будут строиться
  пакетный аудит, OCR и версионность НПА.

---

## 2. Результаты аудита текущего кода

Перед проектированием проанализированы `api/app.py`, `audit_engine/persistence.py`,
`audit_engine/extractors.py`, `audit_engine/matching.py`, `model_providers.py`, `model_config.py`,
`docker-compose.yml`, `frontend/docker/nginx.conf` и экранные компоненты React:

1. **Синхронные долгие эндпоинты:**
   - `POST /api/legal-acts/upload` и `POST /api/legal-acts/{id}/reprocess` выполняют цикл по всем
     фрагментам НПА и пересборку RAG-индекса синхронно до ответа HTTP.
   - `POST /api/documents/{id}/audit` и `POST /api/documents/{id}/statements/extract` выполняют
     чанкованное извлечение положений, эмбеддинги и пакетное сопоставление правил синхронно.
2. **Нет инкрементального прогресса и контрольных точек при обработке НПА:**
   - `process_legal_act()` записывает `RuleExtractionResult` после каждого фрагмента, но обновляет
     `legal_act.chunks_processed` и публикует `validated_rules` только **в самом конце** (после
     завершения всех фрагментов). При сбое или рестарте в середине кодекса все извлечённые в памяти
     правила теряются.
   - Флаг `only_failed=True` повторно обрабатывает только фрагменты со статусом `failed`/`partial`,
     но пропускает фрагменты, до которых прошлый запуск вообще не дошёл (нет записи в
     `rule_extraction_results`).
3. **Слабая устойчивость к лимитам (`429`) и перегрузкам (`503`):**
   - В `model_providers.py` сейчас 3 повтора с задержкой `1s → 2s → 4s` (итого 7 с), чего
     недостаточно для скользящего минутного окна Gemini Free Tier (15 RPM).
   - Не читается заголовок `Retry-After` / задержка из ошибки Google API, нет джиттера, нет общего
     ограничителя RPM между чанками и параллельными задачами, а `time.sleep(...)` нельзя прервать при
     отмене задачи.
4. **Интерфейс:**
   - `LongOperation.tsx` рисует только неопределённый (indeterminate) индикатор со счётчиком секунд и
     предупреждением «Не закрывайте вкладку».
   - Нет глобального индикатора активных задач в шапке и отдельного экрана истории/управления
     задачами.

---

## 3. Архитектурные решения

| Область                      | Решение                                                                                                                       | Обоснование                                                                                                                                   |
|------------------------------|-------------------------------------------------------------------------------------------------------------------------------|-----------------------------------------------------------------------------------------------------------------------------------------------|
| Брокер очереди               | **PostgreSQL-очередь** (`background_jobs` + `SELECT ... FOR UPDATE SKIP LOCKED`)                                              | Не требует Redis/RabbitMQ, транзакционно согласована с основной БД, работает в Docker Compose без лишних сервисов                             |
| Исполнение воркера           | 3 режима через `EDM_JOB_EXECUTION_MODE`: `worker` (Docker), `embedded` (локальный `uvicorn`), `inline` (тесты)                | В Docker — отдельный сервис `worker` на том же образе `backend`; локально — встроенный поток в `lifespan` без ручного запуска второго процесса |
| Совместимость API            | Параметр `?background=true` на `upload`, `reprocess`, `audit`, `statements/extract` (возврат `202 Accepted` + `JobResponse`)  | Сохраняет 100% обратную совместимость существующих синхронных вызовов и 406 бэкенд-тестов; UI переходит на `background=true`                  |
| Защита от дублей             | Частичный уникальный индекс на `(job_type, target_type, target_id)` при `status IN ('queued', 'running')`                     | Не даёт поставить два одновременных аудита одного документа или две одновременные обработки одного НПА (`409 job_already_running` + `job_id`) |
| Доставка прогресса в UI      | **SSE** (`GET /api/jobs/{id}/events`) + автоматический fallback на polling `GET /api/jobs/{id}` (раз в 2 с)                   | Мгновенное обновление прогресс-бара без лишней нагрузки; в `nginx.conf` для `/events` включается `proxy_buffering off`                        |
| Отказоустойчивость (lease)   | Поле `heartbeat_at` + фоновое продление каждые 15 с + восстановление просроченных задач (`lease_timeout = 120s`)              | При перезапуске контейнера зависшие задачи переводятся в `failed` (или повторно ставятся в очередь), а статусы документа/НПА корректно снимаются |
| Отмена задачи                | Кооперативная отмена (`cancel_requested = true`) с проверкой между шагами/чанками и прерываемым сном (шаг 0.5 с)              | Задача останавливается за < 1 с даже во время ожидания backoff `429`; для НПА сохраняются уже извлечённые правила и статус `partial`          |
| Инкрементальность для НПА    | Промежуточная публикация правил (чекпоинт по чанкам/пакетам) + обновление `chunks_processed` после каждого чанка              | Даже при отмене/сбое на 40-м фрагменте из 150 первые 40 фрагментов сохранены; «Продолжить незавершённые» добирает оставшиеся                  |
| Rate limiter и ретраи        | Общий `ProviderRateLimiter` (RPM-слоты в БД для PG / в памяти для SQLite) + уважение `Retry-After` + backoff с джиттером      | Управляемое соблюдение квот провайдера (например, 14 RPM для Gemini Free) без каскадных `429` и с отображением таймера ожидания в прогрессе   |
| Права доступа (RBAC / IDOR)  | Проверка прав и владения на `GET /api/jobs`, `GET /api/jobs/{id}`, `events`, `cancel`, `retry`; вычисляемые `can_cancel`/`can_retry` | `employee` видит `/jobs` (только свои документы, без отмены/повтора); `auditor`/`lawyer` отменяют только свои задачи; любые задачи могут отменять только `admin` (`users.manage`) и `super-admin` |

---

## 4. Модель данных и миграция (`0015_background_jobs.py`)

### 4.1. Таблица `background_jobs`

| Колонка               | Тип (SQLAlchemy / PG)               | Описание                                                                              |
|-----------------------|-------------------------------------|---------------------------------------------------------------------------------------|
| `id`                  | `Integer` PK                        | Идентификатор задачи                                                                  |
| `job_type`            | `String(40)` NOT NULL               | `legal_act_extract`, `document_audit`, `document_statements_extract`                  |
| `status`              | `String(20)` NOT NULL               | `queued`, `running`, `completed`, `failed`, `cancelled`                               |
| `target_type`         | `String(30)` NOT NULL               | `legal_act`, `document`                                                               |
| `target_id`           | `Integer` NOT NULL                  | ID целевого НПА или документа                                                         |
| `target_title`        | `String(500)` NOT NULL              | Снимок названия (читаемость списка задач даже после удаления объекта)                 |
| `target_owner_user_id`| `ForeignKey(users.id, SET NULL)`    | Снимок владельца документа (для сохранения изоляции `employee` даже после удаления)   |
| `created_by_user_id`  | `ForeignKey(users.id, SET NULL)`    | Инициатор задачи (для RBAC отмены и отображения автора в `/jobs`)                     |
| `payload_json`        | `JsonText` (`JSONB` / `TEXT`)       | Параметры запуска (`only_failed`, `chunk_id`, `selection`, `force`, `resume`)         |
| `result_json`         | `JsonText` nullable                 | Итог (`report_id`, `total_findings`, `rules_accepted`, `rules_rejected`, `status`)    |
| `progress_current`    | `Integer` default `0`               | Выполнено шагов/фрагментов                                                            |
| `progress_total`      | `Integer` default `0`               | Всего шагов/фрагментов (0 — пока не вычислено)                                        |
| `stage`               | `String(50)` default `'queued'`     | Код этапа (`parsing`, `extracting_chunks`, `rebuilding_rag`, `matching_rules`, ...)   |
| `stage_message`       | `String(500)` default `''`          | Деталь этапа (ID чанка, пакет `2/5`, ожидание `429: повтор через 15 с`)               |
| `cancel_requested`    | `Boolean` default `False`           | Флаг запроса отмены пользователем                                                     |
| `attempt`             | `Integer` default `0`               | Текущий номер попытки выполнения задачи                                               |
| `max_attempts`        | `Integer` default `3`               | Максимум автоматических попыток при восстановлении                                    |
| `next_retry_at`       | `UtcDateTime` nullable              | Время следующего запуска (для отложенного ретрая)                                     |
| `error_code`          | `String(64)` nullable               | Машинный код ошибки (`model_rate_limited`, `worker_interrupted`, ...)                 |
| `error_message`       | `Text` nullable                     | Человекочитаемое описание ошибки                                                      |
| `worker_id`           | `String(100)` nullable              | Идентификатор воркера, взявшего задачу                                                |
| `heartbeat_at`        | `UtcDateTime` nullable              | Последнее подтверждение активности воркера                                            |
| `created_at`          | `UtcDateTime` NOT NULL              | Время постановки в очередь                                                            |
| `started_at`          | `UtcDateTime` nullable              | Время начала выполнения                                                               |
| `finished_at`         | `UtcDateTime` nullable              | Время завершения (`completed` / `failed` / `cancelled`)                               |
| `updated_at`          | `UtcDateTime` NOT NULL              | Время последнего обновления прогресса (используется SSE для отслеживания изменений)   |

**Индексы и ограничения:**
- `ck_background_jobs_status`: `status IN ('queued', 'running', 'completed', 'failed', 'cancelled')`.
- `ck_background_jobs_type`: `job_type IN ('legal_act_extract', 'document_audit', 'document_statements_extract')`.
- `ck_background_jobs_progress`: `progress_current >= 0 AND progress_total >= 0`.
- `ix_background_jobs_queue` на `(status, next_retry_at, id)`.
- `ix_background_jobs_target` на `(target_type, target_id, created_at)`.
- `ix_background_jobs_user` на `(created_by_user_id, created_at)`.
- `uq_background_jobs_active_target` (частичный уникальный индекс) на `(job_type, target_type, target_id)`
  при `status IN ('queued', 'running')` (как `sqlite_where`, так и `postgresql_where`).

### 4.2. Таблица `provider_rate_limits` (межпроцессный RPM-лимитер)

Компактная таблица для координации частоты запросов к внешним LLM-провайдерам между всеми воркерами:
- `provider_key` (`String(100)` PK, например `google-ai-studio:gemini-3.5-flash-lite`)
- `next_available_at` (`UtcDateTime` NOT NULL) — время следующего разрешённого запроса (leaky-bucket
  интервал `60 / requests_per_minute`, плюс сдвиг вперёд при получении `429 Retry-After`)
- `updated_at` (`UtcDateTime` NOT NULL)

Бронирование слота выполняется короткой транзакцией (`SELECT ... FOR UPDATE` на PostgreSQL),
после чего воркер **вне транзакции** выполняет прерываемый сон до выданного времени слота.

### 4.3. Уточнение статусов НПА

- Добавить значение `queued` в допустимые `LegalAct.processing_status` (если есть ограничение — в
  `LegalAct` сейчас строковая колонка без `CHECK`, в UI добавить бейдж для `queued` и `cancelled`).

---

## 5. Поэтапный план реализации

### Этап 1. Модель данных, миграция и ядро очереди задач (`edm_auditor.jobs`)

- Добавить `JobStatus`, `JobType`, `JobTargetType` в [`database/enums.py`](../../backend/src/edm_auditor/database/enums.py).
- Добавить ORM-модели `BackgroundJob` и `ProviderRateLimit` в [`database/models.py`](../../backend/src/edm_auditor/database/models.py).
- Создать Alembic-миграцию `backend/migrations/versions/0015_background_jobs.py` (совместимую с
  PostgreSQL и SQLite) и обновить `_require_current_schema` в `api/app.py`.
- Создать пакет `backend/src/edm_auditor/jobs/`:
  - `repository.py` — `JobRepository`: `enqueue(...)` (с защитой от дублей), `claim_next(worker_id)`
    (`FOR UPDATE SKIP LOCKED` на PostgreSQL, безопасный fallback на SQLite), `update_progress(...)`,
    `heartbeat(...)`, `request_cancel(...)`, `is_cancel_requested(...)`, `complete(...)`, `fail(...)`,
    `cancel(...)`, `retry(...)`, `recover_stale_jobs(lease_timeout_seconds)`.
  - `context.py` — `JobContext` и `JobCancelledError`: обёртка для обработчиков задач с методами
    `report_progress(current, total, stage, message)`, `check_cancelled()`, `sleep(seconds)`.
  - `rate_limiter.py` — `ProviderRateLimiter` (DB-backed для PostgreSQL и thread-safe in-memory для
    SQLite): `acquire(provider_key, rpm, context)` и `penalize(provider_key, wait_seconds)` при `429`.
  - `worker.py` — `JobWorker` (цикл опроса, фоновый поток `heartbeat`, graceful shutdown по
    `SIGTERM`/`SIGINT`, запуск `python -m edm_auditor.jobs.worker`, а также `run_once()` для тестов).
- Написать юнит-тесты для `JobRepository`, `ProviderRateLimiter`, отмены и восстановления просроченных
  задач (`backend/tests/jobs/test_queue.py`, `backend/tests/jobs/test_rate_limiter.py`).

### Этап 2. Управляемый Rate Limiter, устойчивые ретраи `429`/`503` и прогресс в движках

- Расширить `ModelConfig` в [`model_config.py`](../../backend/src/edm_auditor/model_config.py) и
  [`backend/config/models.toml`](../../backend/config/models.toml) полями:
  - `requests_per_minute: float = 0.0` (0 = без ограничения; для `google-ai-studio` задать безопасное
    значение по умолчанию, например `14.0`, переопределяемое в `models.toml`);
  - `retry_max_wait_seconds: float = 60.0` (потолок задержки ретрая);
  - `retry_attempts` (для `google-ai-studio` увеличить по умолчанию до `5` с экспоненциальным backoff).
- Обновить [`model_providers.py`](../../backend/src/edm_auditor/model_providers.py):
  - подключить опциональный `rate_limiter` и контекст текущей задачи (`contextvars` — без ломки
    сигнатур протоколов провайдеров!);
  - извлекать `Retry-After` (OpenAI-compatible `HTTPError.headers`) и задержку ретрая из Google API
    ошибки;
  - добавить джиттер, ограничение `retry_max_wait_seconds`, уведомление `JobContext` о паузе
    (`stage="rate_limit_wait"`, `stage_message="Превышен лимит модели (429), повтор через N с..."`) и
    прерываемый сон при отмене задачи.
- Вынести `process_legal_act` из замыкания `create_app` в отдельный переиспользуемый сервис
  (`backend/src/edm_auditor/jobs/handlers.py` или `legal_act_processor.py`), чтобы его одинаково
  вызывали и API (sync-режим), и `JobWorker`:
  - обновлять `legal_act.chunks_processed` и `JobContext.report_progress(...)` после **каждого**
    фрагмента;
  - сохранять правила инкрементально (чекпоинт по мере обработки чанков и обязательно перед выходом
    по отмене или ошибке `429`), чтобы прогресс по большим кодексам никогда не пропадал;
  - в режиме `only_failed=True` (или `resume=True`) обрабатывать и `failed`/`partial`, и ещё **не
    обработанные** фрагменты;
  - при отмене корректно переводить `legal_act.processing_status` в `partial` (если есть обработанные
    чанки) или `uploaded` (если 0), и пересобирать RAG-индекс по уже опубликованным правилам.
- Обновить [`extractors.py`](../../backend/src/edm_auditor/audit_engine/extractors.py),
  [`matching.py`](../../backend/src/edm_auditor/audit_engine/matching.py) и
  [`persistence.py`](../../backend/src/edm_auditor/audit_engine/persistence.py):
  - добавить опциональные `progress_callback` и `cancel_check` в `ChunkedStatementExtractor`,
    `RuleMatcher.match` и `AuditPersistence.audit_document` / `extract_document_statements`;
  - при отмене аудита восстанавливать `Document.status` (в `audited`, если есть прошлый отчёт, иначе
    в `uploaded`), не оставляя документ в `error` или вечном `processing`.
- Написать тесты на ретраи `429`/`503` с `Retry-After`, прерывание при отмене, инкрементальное
  сохранение НПА и прогресс аудита.

### Этап 3. REST API `/api/jobs`, SSE-поток, интеграция с эндпоинтами и RBAC

- Добавить настройки в [`api/config.py`](../../backend/src/edm_auditor/api/config.py):
  - `EDM_JOB_EXECUTION_MODE` (`embedded` по умолчанию локально, `worker` в Docker `backend`, `inline`
    для синхронной отладки);
  - `EDM_JOB_POLL_INTERVAL_SECONDS` (по умолчанию `1.0`);
  - `EDM_JOB_LEASE_TIMEOUT_SECONDS` (по умолчанию `120`);
  - `EDM_WORKER_CONCURRENCY` (по умолчанию `1`).
- В `create_app` (`lifespan`) при `job_execution_mode == "embedded"` запускать и корректно останавливать
  встроенный `JobWorker`.
- Создать роутер `backend/src/edm_auditor/api/jobs_routes.py` и Pydantic-схемы в `api/schemas.py`:
  - `GET /api/jobs` (фильтры `status`, `active_only`, `job_type`, `target_type`, `target_id`,
    пагинация `limit`/`offset` + `X-Total-Count`, строгая фильтрация по RBAC и доступу к документам);
  - `GET /api/jobs/{job_id}` (с проверкой доступа; чужой документ → `404`);
  - `GET /api/jobs/{job_id}/events` (SSE `StreamingResponse` с `Content-Type: text/event-stream`,
    `Cache-Control: no-cache`, `X-Accel-Buffering: no`, отправляет `job` при изменении
    `updated_at`/`status` и keep-alive комментарий раз в 15 с, закрывается на терминальном статусе);
  - `POST /api/jobs/{job_id}/cancel` — кооперативная отмена:
    - требует права на операцию (`audit.run` + доступ к документу для задач документа, `legal_acts.edit`
      для задач НПА);
    - обычный пользователь (`auditor`, `lawyer` и др.) может отменить **только свою** задачу
      (`created_by_user_id == auth.user.id`); при попытке отменить чужую — `403 forbidden`;
    - отменять **любые** доступные задачи (включая чужие) могут только администраторы
      (`Permission.USERS_MANAGE` или `is_super_admin`, т.е. `admin` и `super-admin`).
  - `POST /api/jobs/{job_id}/retry` (создаёт новую задачу с теми же параметрами или `only_failed=true`
    для `legal_act_extract`; требует права на запуск операции: `audit.run` + доступ к документу для
    документа, `legal_acts.edit` для НПА).
  - В `JobResponse` возвращаются `created_by_username`, `can_cancel` и `can_retry`, чтобы интерфейс
    отображал кнопки действий строго в соответствии с серверными правами.
- Добавить поддержку `?background=true` в существующие эндпоинты:
  - `POST /api/legal-acts/upload?background=true` → парсит TXT, сохраняет `LegalAct` (`processing_status="queued"`),
    ставит задачу `legal_act_extract`, возвращает `202 Accepted` с `LegalActEnqueueResponse`
    (`legal_act` + `job`);
  - `POST /api/legal-acts/{id}/reprocess?background=true` → ставит `legal_act_extract` (`only_failed`,
    `chunk_id`), возвращает `202 Accepted` с `JobResponse`;
  - `POST /api/documents/{id}/audit?background=true` → проверяет доступ, классификацию и применимость
    правил синхронно (чтобы `409 audit_configuration_required` срабатывал мгновенно), проверяет лимит
    размера документа, ставит `document_audit`, возвращает `202 Accepted` с `JobResponse`;
  - `POST /api/documents/{id}/statements/extract?background=true` → ставит `document_statements_extract`,
    возвращает `202 Accepted` с `JobResponse`.
- При попытке поставить дубликат активной задачи возвращать `409 job_already_running` (или
  возвращать активную задачу, см. контракт в `errors.py`).
- Написать API-тесты на жизненный цикл задач, SSE, отмену, повтор, дубликаты и RBAC-изоляцию
  (`backend/tests/api/test_jobs_api.py`).

### Этап 4. Docker Compose и Nginx (поддержка воркера и SSE)

- В [`docker-compose.yml`](../../docker-compose.yml):
  - добавить сервис `worker` (на том же `./backend`, `command: ["python", "-m", "edm_auditor.jobs.worker"]`,
    `depends_on: postgres: service_healthy`, общий том `edm-data` и `backend/.env`);
  - для сервиса `backend` задать `EDM_JOB_EXECUTION_MODE: worker`.
- В [`frontend/docker/nginx.conf`](../../frontend/docker/nginx.conf):
  - добавить отдельный `location ~ ^/api/jobs/[0-9]+/events$` с `proxy_buffering off`,
    `proxy_cache off`, `proxy_http_version 1.1`, `proxy_set_header Connection ""`,
    `proxy_read_timeout 3600s` (чтобы SSE-события не буферизовались и не обрывались).
- Проверить совместимость `backend/src/edm_auditor/database/migrate_sqlite_to_pg.py` (если нужно —
  игнорировать/переносить новые таблицы).

### Этап 5. Фронтенд: прогресс-бар, SSE, отмена и экран «Задачи»

- Обновить типы и клиент API:
  - [`frontend/src/api/types.ts`](../../frontend/src/api/types.ts), [`endpoints.ts`](../../frontend/src/api/endpoints.ts):
    методы `api.jobs.list`, `get`, `cancel`, `retry`, `eventsUrl`, а также `background: true` для
    `legalActs.upload`, `legalActs.reprocess`, `documents.audit`.
  - [`frontend/src/features/queries.ts`](../../frontend/src/features/queries.ts): ключи `jobs`,
    `activeJobs`, хук `useJobStream(jobId)` (SSE `EventSource` с fallback на polling при ошибке или
    отсутствии `EventSource` в jsdom-тестах) и автоматической инвалидацией кеша каталога/документа
    при завершении задачи.
- Компоненты прогресса:
  - Новый компонент `frontend/src/components/JobProgressCard.tsx` (детерминированный прогресс-бар
    `0–100%`, счётчик `N из M`, перевод этапа, `stage_message`, прошедшее время, кнопка «Отменить»,
    кнопка «Повторить» при ошибке/отмене, ссылка на результат после завершения).
  - Сохранить `LongOperation.tsx` для коротких синхронных операций (например, классификация/превью).
- Интеграция в существующие экраны:
  - [`LegalActsPage.tsx`](../../frontend/src/features/legalActs/LegalActsPage.tsx): загрузка НПА через
    `background=true`, отображение `JobProgressCard` сразу после постановки в очередь, живое
    отображение прогресса в строке таблицы для НПА в статусах `queued`/`processing`.
  - [`LegalActPage.tsx`](../../frontend/src/features/legalActs/LegalActPage.tsx): подхват активной
    задачи при открытии/перезагрузке страницы, фоновая переобработка (всего акта, сбойных/незавершённых
    фрагментов, одного фрагмента), живое обновление таблицы диагностики по мере обработки чанков,
    кнопка «Отменить обработку».
  - [`AuditRunner.tsx`](../../frontend/src/features/audit/AuditRunner.tsx), `AuditConfigPage.tsx`,
    `AuditPage.tsx`: запуск аудита в фоне, показ `JobProgressCard` с этапами («Извлечение положений
    2/5» → «Проверка правил 3/4») и кнопкой «Отменить», автоматический переход на готовый отчёт после
    завершения (и подхват активной задачи после перезагрузки страницы).
  - [`DocumentsPage.tsx`](../../frontend/src/features/documents/DocumentsPage.tsx): отображение
    прогресса для документов в `processing` и автообновление списка по завершении.
- Глобальный трекер и страница `/jobs`:
  - Добавить пункт меню и маршрут `/jobs` («Задачи») в [`routes.tsx`](../../frontend/src/app/routes.tsx)
    (доступен всем пользователям с `reports.read`, включая `employee`: сотрудники видят в нём только
    задачи по своим документам в режиме чтения) и компактный индикатор активных задач (бейдж со
    спиннером и счётчиком) в [`AppLayout.tsx`](../../frontend/src/app/AppLayout.tsx).
  - Реализовать `frontend/src/features/jobs/JobsPage.tsx`: список всех доступных пользователю задач,
    фильтры по статусу и типу, автор запуска, прогресс-бары, ссылки на НПА/документ/отчёт, действия
    «Отменить» (по `can_cancel`) и «Повторить» (по `can_retry`).
  - Добавить все строки интерфейса в [`frontend/src/i18n/ru.ts`](../../frontend/src/i18n/ru.ts) и статус
    `queued`/`cancelled` в [`badges.tsx`](../../frontend/src/components/badges.tsx).
- Написать/обновить тесты Vitest (`jobs.test.tsx`, `legalActs.test.tsx`, `auditPage.test.tsx`,
  `configPage.test.tsx`).

### Этап 6. Интеграционная проверка и документация

- Прогнать полный набор тестов бэкенда на SQLite и на реальном PostgreSQL 17 (включая `FOR UPDATE
  SKIP LOCKED`, конкурентный claim двумя воркерами, SSE, отмену, восстановление stale lease и
  миграцию `0001`–`0015`).
- Прогнать `npm run typecheck && npm run test && npm run build` на фронтенде.
- Пересобрать и поднять полный стек Docker Compose (`postgres` + `backend` + `worker` + `frontend`),
  проверить в реальном контуре:
  - загрузку многофрагментного НПА с отображением прогресса `N/M` через nginx SSE;
  - отмену задачи в процессе и дозапуск незавершённых фрагментов;
  - фоновый аудит документа и автоматическое открытие отчёта;
  - проверку Python 3.13 импортов всех модулей в контейнере.
- Обновить [`DIPLOMA.md`](../DIPLOMA.md), [`docker.md`](../docker.md), [`backend/README.md`](../../backend/README.md),
  [`DEVLOG.md`](../DEVLOG.md) и `backend/poetry.lock` (при изменении зависимостей — новых внешних
  зависимостей не требуется).

---

## 6. Критерии готовности (Definition of Done)

- [ ] Загрузка большого НПА и аудит документа не блокируют HTTP-запрос (`202 Accepted`) и
      продолжают выполняться после перехода на другую страницу или перезагрузки вкладки.
- [ ] В интерфейсе отображается реальный прогресс (`progress_current / progress_total`, процент,
      текущий этап, пауза при `429`/`503`) через SSE с автоматическим fallback на polling.
- [ ] Любую активную задачу можно отменить за < 1–2 с; при отмене обработки НПА уже обработанные
      фрагменты и правила сохраняются, а незавершённые можно дообработать кнопкой повтора.
- [ ] Ограничитель скорости (`requests_per_minute`) и повторы при `429`/`503` с учётом `Retry-After`
      работают и не срывают обработку многофрагментного акта.
- [ ] При аварийной остановке воркера зависшие задачи автоматически восстанавливаются по истечении
      `lease_timeout`, не оставляя документы в вечном `processing`.
- [ ] Права доступа (RBAC) и изоляция документов (IDOR → `404`) соблюдаются на всех маршрутах
      `/api/jobs*` и SSE.
- [ ] Все тесты бэкенда (SQLite + PostgreSQL), фронтенда (`typecheck`, Vitest, `build`) и проверка в
      Docker Compose проходят без ошибок.
