# План перехода EDM-Auditor на PostgreSQL + pgvector (`feature/postgresql-migration`)

Ветка: `feature/postgresql-migration` (ответвлена от `master` на `98ea714`).
Основание: раздел «Переход на PostgreSQL + pgvector» в [`DIPLOMA.md`](DIPLOMA.md).

---

## 1. Цель и мотивация

Заменить локальные файлы SQLite (`edm_auditor.sqlite3` и `rag-index.sqlite3`) на единую
клиент-серверную СУБД **PostgreSQL 17** с расширением **`pgvector`**:

- снять ограничение SQLite «один одновременный писатель» и включить многопроцессный запуск Uvicorn (`--workers > 1`) для
  многопользовательской работы (FR-6.3) и будущей фоновой очереди задач;
- объединить реляционную базу и векторный индекс RAG в одной транзакционной СУБД с индексированным
  поиском (`HNSW`) и SQL-фильтрацией по НПА, активным правилам и типам документов;
- устранить известное ограничение `alembic.ini` (жёсткий путь к SQLite без чтения
  `EDM_DATABASE_URL`);
- сохранить быстрый прогон юнит-тестов на SQLite `:memory:` (или SQLite в `tmp_path`) и добавить
  интеграционные тесты на реальном PostgreSQL с `pgvector`.

---

## 2. Результаты аудита кодовой базы (найденные несовместимости с PostgreSQL)

Перед проектированием выполнен полный аудит `backend/src/`, `backend/migrations/`, `Dockerfile` и
`docker-compose.yml`. Выявлены следующие критические места:

### 2.1. SQLite-специфичные функции и типы в моделях и миграциях

1. **`json_valid(...)` в `CheckConstraint` — отсутствует в PostgreSQL**:
    - [`models.py`](../backend/src/edm_auditor/database/models.py): `AuthAuditLog.details_json`,
      `DocumentStatement.constraint_json`, `AuditRule.constraint_json`.
    - Миграции `0010_stage2_rule_contract.py`, `0011_stage3_document_statements.py`,
      `0013_auth_groups_rbac.py`.
    - В PostgreSQL вызов `json_valid(...)` завершается ошибкой `UndefinedFunction`.
    - **Решение:** диалекто-зависимый тип/ограничение — в PostgreSQL использовать нативный тип **`JSONB`** (валидирует
      JSON на уровне СУБД без `CHECK` и открывает путь к GIN-индексам), а в
      SQLite сохранять `Text` с `json_valid(...)` (либо прозрачный `TypeDecorator`, который в ORM
      возвращает/принимает прежнюю JSON-строку, чтобы не ломать существующий бизнес-код и API-схемы,
      храня в PostgreSQL настоящий `JSONB`).
2. **`DateTime` без `timezone=True` (`TIMESTAMP WITHOUT TIME ZONE`)**:
    - В коде повсеместно используется `utc_now()` → `datetime.now(UTC)` (timezone-aware).
    - В PostgreSQL `DateTime` без `timezone=True` возвращает naive `datetime`, что вызывает `TypeError`
      при сравнениях вида `session.expires_at <= utc_now()`.
    - **Решение:** перевести все временные колонки на `DateTime(timezone=True)` (`TIMESTAMPTZ` в PG) и
      добавить мягкую нормализацию UTC при чтении для обратной совместимости с SQLite.
3. **Несовместимый SQL в исторических миграциях Alembic (`0001`–`0013`)**:
    - `0001_initial` + `0010_stage2_rule_contract`: `0001` создаёт актуальную схему (включая
      `audit_resolutions` с FK на `audit_reports`), затем `0010` пытается сделать
      `op.drop_table("audit_reports")` → в PostgreSQL падает с `DependentObjectsStillExist`.
    - `0004_legal_act_rule_cascade.py`: прямые `PRAGMA foreign_keys=OFF` и
      `PRAGMA legacy_alter_table=ON`.
    - `0006_document_classification.py`, `0007_rule_applicability.py`, `0013_auth_groups_rbac.py`:
      `INSERT OR IGNORE` (в PostgreSQL требуется `INSERT ... ON CONFLICT DO NOTHING`), а также
      булевы сравнения `is_generated = 0` / `= 1` (в PostgreSQL нужны `FALSE` / `TRUE`).
    - `0013_auth_groups_rbac.py`: `sqlite_where=sa.text("is_super_admin = 1")` — добавить
      `postgresql_where=sa.text("is_super_admin = true")` во всех `op.create_index(...)`; заменить
      строковый `server_default=now_iso` на `sa.func.current_timestamp()`.
4. **Конфигурация Alembic (`backend/alembic.ini`, `backend/migrations/env.py`)**:
    - `alembic.ini` жёстко указывает `sqlite:///data/edm_auditor.sqlite3` и не читает
      `EDM_DATABASE_URL` из окружения или `backend/.env`.

### 2.2. Векторный индекс RAG и размерность `3072` у Gemini

1. Текущая реализация [`SQLiteVectorStore`](../backend/src/edm_auditor/rag/vector_store.py) хранит
   векторы JSON-строками в отдельном файле `rag-index.sqlite3`, перебирает все строки в Python за
   `O(N)` и пересобирает индекс через временный файл + `os.replace`.
2. **Критическая деталь `pgvector`:**
    - в [`backend/config/models.toml`](../backend/config/models.toml) профиль `local-multilingual`
      имеет размерность **`768`**, а `google-ai-studio` (`gemini-embedding-2`) — **`3072`**;
    - HNSW-индекс `pgvector` для `vector` (float32) поддерживает максимум **2000 измерений**, а для **`halfvec`**
      (float16, доступно в `pgvector >= 0.7`, образ `pgvector/pgvector:pg17`) — до **4000 измерений**!
    - **Решение:** хранить в таблице `rag_vectors` колонку `embedding vector` без жёстко зашитой
      размерности (чтобы можно было свободно переключать пресеты моделей `768` ↔ `3072` и прогонять
      тесты с `dim=3` без смены DDL), а при инициализации/пересборке индекса динамически создавать
      HNSW expression-индекс:
        - при `dimension <= 2000`: `USING hnsw ((embedding::vector(D)) vector_cosine_ops)`;
        - при `2000 < dimension <= 4000` (включая `3072` для Gemini):
          `USING hnsw ((embedding::halfvec(D)) halfvec_cosine_ops)` с расчётом точного косинусного
          сходства по `embedding` в выборке.

### 2.3. Многопроцессная работа (`uvicorn --workers > 1`)

1. **`LoginRateLimiter`** ([`auth/rate_limit.py`](../backend/src/edm_auditor/auth/rate_limit.py))
   сейчас хранит счётчики неудачных попыток в памяти одного процесса. При `--workers 2+` каждый
   воркер считает попытки отдельно, ослабляя защиту от подбора пароля.
    - **Решение:** перевести rate-limiting на общую БД (подсчёт записей `login_failed` в
      `auth_audit_log` за скользящее окно или компактная таблица `login_rate_limits`), оставив
      in-memory вариант только при явном использовании в модульных юнит-тестах.
2. **Параллельный старт воркеров**:
    - `alembic upgrade head` выполняется **один раз** в entrypoint/CMD до `exec uvicorn --workers ...`.
    - Инициализаторы при старте `create_app` (`ensure_default_document_types`,
      `ensure_default_groups`, `ensure_initial_super_admin`) при одновременном запуске нескольких
      воркеров могут столкнуться с гонкой (`IntegrityError`).
    - **Решение:** сделать стартовые сиды конкурентно-безопасными (PostgreSQL advisory lock
      `pg_advisory_xact_lock` на время сидирования + идемпотентные проверки).
3. **Пул соединений и устойчивость**:
    - В `create_engine_for` для не-SQLite URL включить `pool_pre_ping=True`, `pool_size`,
      `max_overflow` и `pool_recycle` (с настройкой через `EDM_DB_POOL_SIZE`, `EDM_DB_MAX_OVERFLOW`).

---

## 3. Архитектурные решения

| Область                  | Решение                                                                                                                | Обоснование                                                                                                                                                      |
|--------------------------|------------------------------------------------------------------------------------------------------------------------|------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| Драйвер PostgreSQL       | `psycopg[binary]>=3.2,<4.0` (psycopg3)                                                                                 | Современный стандарт для SQLAlchemy 2 (`postgresql+psycopg://`), не требует системного `libpq-dev` при сборке образа                                             |
| Расширение векторов      | `pgvector>=0.3,<1.0` (Python) + образ `pgvector/pgvector:pg17`                                                         | Нативная поддержка `vector`, `halfvec` (до 4000 измерений для Gemini `3072`), HNSW-индексы                                                                       |
| Хранение JSON-полей      | `JSONB` в PostgreSQL / `Text` в SQLite через общий `TypeDecorator` (`JsonText`)                                        | Сохраняет строковый контракт в существующем коде и API, одновременно давая валидацию и `JSONB` в PostgreSQL без SQLite-only `json_valid()`                       |
| Временные метки          | `DateTime(timezone=True)` (`TIMESTAMPTZ`)                                                                              | Устраняет конфликты naive/aware `datetime` в PostgreSQL                                                                                                          |
| Векторное хранилище      | Протокол `VectorStore` + `PgVectorStore` (для PostgreSQL) + сохранение `SQLiteVectorStore` (для SQLite/тестов)         | Чистая абстракция; выбор реализации автоматически по диалекту `engine` (или конфигу); RAG-поиск в PG поддерживает SQL-фильтры по активным НПА и типам документов |
| Атомарная пересборка RAG | В `PgVectorStore.replace(...)` — одна SQL-транзакция (`DELETE` + bulk `INSERT` + обновление метаданных и HNSW-индекса) | Нет временных файлов и `os.replace`, читатели во время пересборки видят консистентный старый снимок (MVCC)                                                       |
| Перенос старых данных    | CLI `python -m edm_auditor.database.migrate_sqlite_to_pg`                                                              | Безопасный одноразовый перенос из `edm_auditor.sqlite3` в PostgreSQL с восстановлением `SEQUENCE` (`setval`)                                                     |
| Воркеры Uvicorn          | `EDM_WORKERS` (по умолчанию `2` в Docker, `1` при SQLite)                                                              | Снимает ограничение одного процесса и позволяет настраивать масштаб через env                                                                                    |

---

## 4. Поэтапный план реализации

### Этап 1. Зависимости, конфигурация подключения и Alembic

- [x] Добавить `psycopg[binary]>=3.2,<4.0` и `pgvector>=0.3,<1.0` в
  [`backend/pyproject.toml`](../backend/pyproject.toml).
- [x] Обновить [`backend/src/edm_auditor/database/connection.py`](../backend/src/edm_auditor/database/connection.py):
    - поддержка `postgresql+psycopg://...` (авто-нормализация `postgresql://` → `postgresql+psycopg://`
      при необходимости);
    - для PostgreSQL: `pool_pre_ping=True`, `pool_size`, `max_overflow`, `pool_recycle`;
    - для SQLite: сохранение `check_same_thread=False` и `PRAGMA foreign_keys=ON`.
- [x] Обновить [`backend/src/edm_auditor/api/config.py`](../backend/src/edm_auditor/api/config.py) и
  [`backend/src/edm_auditor/database/config.py`](../backend/src/edm_auditor/database/config.py):
    - добавить параметры пула (`EDM_DB_POOL_SIZE`, `EDM_DB_MAX_OVERFLOW`);
    - в `DatabaseSettings.from_env()` читать `EDM_DATABASE_URL` с fallback на `EDM_DATABASE_PATH`.
- [x] Обновить [`backend/migrations/env.py`](../backend/migrations/env.py) и
  [`backend/alembic.ini`](../backend/alembic.ini):
    - загружать `backend/.env` (если существует) и брать `EDM_DATABASE_URL` из окружения с приоритетом
      над `sqlalchemy.url` из `alembic.ini` (не перезаписывая явный `sqlalchemy.url`, переданный
      программно в тестах);
    - обновить `backend/.env.example` (пример `EDM_DATABASE_URL=postgresql+psycopg://...`, параметры
      пула и `EDM_WORKERS`).

### Этап 2. Совместимость ORM-моделей и миграций Alembic с PostgreSQL

- [x] В [`backend/src/edm_auditor/database/models.py`](../backend/src/edm_auditor/database/models.py):
    - ввести `TypeDecorator` `JsonText` (в PostgreSQL — `JSONB`, в SQLite — `Text`) для колонок
      `AuditRule.constraint_json`, `DocumentStatement.constraint_json`, `AuthAuditLog.details_json`
      (и при необходимости `classification_candidates`, `classification_auto`, `applicability_auto`);
    - убрать SQLite-only `CheckConstraint("...json_valid(...)")` (либо оставить валидацию на уровне
      `JsonText` / `JSONB`, где и PostgreSQL, и Python гарантируют валидный JSON);
    - перевести `DateTime`-колонки моделей на `DateTime(timezone=True)`.
- [x] Сделать исторические миграции `0001`–`0013` полностью совместимыми с чистой базой PostgreSQL **и** с существующими
  базами SQLite:
    - `0004`: выполнять `PRAGMA`-блок только на SQLite (`if bind.dialect.name == "sqlite"`), на PG —
      обычный `drop_constraint` / `create_foreign_key`;
    - `0006`, `0007`, `0013`: заменить `INSERT OR IGNORE` на диалекто-безопасный helper (`ON CONFLICT DO NOTHING` для
      PG / `INSERT OR IGNORE` для SQLite), а `= 0` / `= 1` на
      `FALSE` / `TRUE` (или `sa.false()` / `sa.true()`);
    - `0010`: при пересоздании таблиц на свежей БД проверять, создана ли уже новая схема (`subject` в
      `audit_rules` без `check_type`), и пропускать разрушительный `drop_table` на уже актуальной
      схеме (решает ошибку `DependentObjectsStillExist` с `audit_resolutions` на чистом PG!);
    - `0010`, `0011`, `0013`: убрать SQLite-only `json_valid(...)` на PostgreSQL, добавить
      `postgresql_where=sa.text("is_super_admin = true")` в `0013`, использовать `TIMESTAMPTZ` и
      `sa.func.current_timestamp()`.
- [x] Добавить миграцию **`0014_postgresql_pgvector.py`**:
    - на PostgreSQL: `CREATE EXTENSION IF NOT EXISTS vector`;
    - создать таблицы **`rag_index_metadata`** (`key TEXT PRIMARY KEY`, `value TEXT NOT NULL`) и **`rag_vectors`**
      (`chunk_id TEXT PRIMARY KEY`, `legal_act_id INTEGER NOT NULL REFERENCES legal_acts(id) ON DELETE CASCADE`,
      `rule_id INTEGER NULL REFERENCES audit_rules(id) ON DELETE CASCADE`, `text TEXT NOT NULL`,
      `chunk_index INTEGER NOT NULL`, `start_char INTEGER NOT NULL`, `end_char INTEGER NOT NULL`,
      `chunking_version VARCHAR(50) NOT NULL`, `source_hash VARCHAR(64) NOT NULL`,
      `embedding vector NOT NULL` на PG / `Text` на SQLite) + B-tree индексы на `legal_act_id` и
      `rule_id`;
    - добавить ORM-модели `RagIndexMetadata` и `RagVector` в `models.py` (с проверкой соответствия в
      `test_migrations.py` и `test_schema.py`).
- [x] Проверить `alembic upgrade head` и `alembic check` на **чистой PostgreSQL** и на **SQLite**
  (включая регрессионный апгрейд со старых ревизий).

### Этап 3. Векторное хранилище `PgVectorStore` на `pgvector` и обновление RAG

- [x] Ввести общий протокол `VectorStore` (`count`, `clear`, `delete_legal_act`, `upsert`, `replace`,
  `search`, `supports_atomic_file_swap` / единый `rebuild`) в
  `backend/src/edm_auditor/rag/vector_store.py`.
- [x] Реализовать **`PgVectorStore`** (`backend/src/edm_auditor/rag/pg_vector_store.py`):
    - работает поверх существующего `session_factory` / `Engine` основной PostgreSQL БД;
    - валидация и сохранение `rag_index_metadata` (`embedding_model`, `dimension`, `chunking_version`);
    - автоматическое управление HNSW-индексом по `embedding`:
        - `dimension <= 2000` → `CREATE INDEX ... USING hnsw ((embedding::vector(D)) vector_cosine_ops)`;
        - `2000 < dimension <= 4000` (Gemini `3072`) →
          `CREATE INDEX ... USING hnsw ((embedding::halfvec(D)) halfvec_cosine_ops)`;
        - при смене размерности/модели во время `replace()` — пересоздание индекса в рамках пересборки;
    - `replace(entries)` выполняется атомарно в одной транзакции (`DELETE FROM rag_vectors` +
      пакетная вставка + обновление `rag_index_metadata`);
    -
    `search(query_vector, k, threshold, legal_act_id=None, rule_id=None, document_types=None, active_rules_only=False)`:
        - косинусный поиск средствами `pgvector` (`<=>`), объединённый с SQL `JOIN`/`WHERE` фильтрацией
          по активным правилам (`audit_rules.is_active = TRUE`) и типам документов (`legal_act_document_types`,
          `rule_document_types`).
- [x] Обновить [`RAGIndexer`](../backend/src/edm_auditor/rag/indexer.py),
  [`RAGSearch`](../backend/src/edm_auditor/rag/search.py),
  [`rag/cli.py`](../backend/src/edm_auditor/rag/cli.py),
  [`api/app.py`](../backend/src/edm_auditor/api/app.py) и
  [`audit_engine/persistence.py`](../backend/src/edm_auditor/audit_engine/persistence.py):
    - фабрика `create_vector_store(engine, session_factory, rag_index_path, ...)` выбирает
      `PgVectorStore` для PostgreSQL и `SQLiteVectorStore` для SQLite;
    - в `persistence.py` ловить `SQLAlchemyError` наряду с `RAGError` и `sqlite3.Error`;
    - в `rag/cli.py` перевести подключение БД на `EDM_DATABASE_URL` (через `DatabaseSettings.from_env()`).

### Этап 4. Готовность к нескольким воркерам (`--workers > 1`)

- [x] Сделать стартовую инициализацию в `create_app` безопасной при параллельном запуске нескольких
  воркеров:
    - на PostgreSQL захватывать транзакционный advisory lock (`pg_advisory_xact_lock`) на время
      `ensure_default_document_types`, `ensure_default_groups` и `ensure_initial_super_admin`;
    - проверить идемпотентность при одновременных запросах.
- [x] Перевести `LoginRateLimiter` на разделяемое хранилище в БД (`DbLoginRateLimiter`, опирающийся на
  `auth_audit_log` по `action = 'login_failed'` + `ip_address` / `actor_username` за окно времени,
  с индексом `(action, created_at)`):
    - лимит входа работает одинаково при `--workers 2+` и переживает перезапуск контейнера;
    - сохранить in-memory `LoginRateLimiter` для изолированных юнит-тестов.
- [x] Проверить конкурентный доступ к сессиям (`user_sessions`), передаче `super-admin` и
  обновлению НПА/правил в нескольких соединениях PostgreSQL.

### Этап 5. CLI-миграция данных из SQLite в PostgreSQL

- [x] Добавить модуль `backend/src/edm_auditor/database/migrate_sqlite_to_pg.py`:
    - команда:
      `python -m edm_auditor.database.migrate_sqlite_to_pg --source sqlite:///data/edm_auditor.sqlite3 --target postgresql+psycopg://... [--truncate] [--rebuild-rag]`;
    - проверяет, что на целевой PostgreSQL применена актуальная схема Alembic (`alembic upgrade head`);
    - переносит данные всех таблиц в топологическом порядке зависимостей внешних ключей (в одной
      транзакции, с конвертацией типов `bool`, `TIMESTAMPTZ`, `JSONB`);
    - синхронизирует все последовательности `SERIAL`/`IDENTITY` через `setval(pg_get_serial_sequence(...), MAX(id))`,
      чтобы последующие `INSERT` не падали с `UniqueViolation` на `id`;
    - опционально переносит существующие векторы из `rag-index.sqlite3` (если передан `--rag-source`)
      или пересобирает индекс RAG;
    - печатает сводку по количеству перенесённых строк в каждой таблице.
- [x] Покрыть утилиту тестом (перенос заполненной тестовой SQLite-БД в PostgreSQL с проверкой всех
  таблиц и последующей вставкой новых записей).

### Этап 6. Docker Compose, тесты на PostgreSQL и документация

- [x] Обновить [`docker-compose.yml`](../docker-compose.yml):
    - добавить сервис `postgres` на образе `pgvector/pgvector:pg17` с переменными `POSTGRES_DB`,
      `POSTGRES_USER`, `POSTGRES_PASSWORD`, именованным томом `edm-pgdata` и `healthcheck`
      (`pg_isready`);
    - подключить `backend` к `postgres` (`depends_on: postgres: condition: service_healthy`), передать
      `EDM_DATABASE_URL=postgresql+psycopg://...`;
    - том `edm-data` у `backend` остаётся для загруженных файлов (`uploads/`) и `debug.log`.
- [x] Обновить [`backend/Dockerfile`](../backend/Dockerfile):
    - снять ограничение одного воркера: `uvicorn ... --workers "${EDM_WORKERS:-2}"` (после
      однократного `alembic upgrade head`).
- [x] Добавить интеграционный набор тестов на реальном PostgreSQL (активируется при заданной
  `EDM_TEST_DATABASE_URL` или через локальный/Docker PostgreSQL):
    - полная цепочка `alembic upgrade head` на чистом PostgreSQL + `pgvector`;
    - CRUD + RBAC + `super-admin` partial unique index + `TIMESTAMPTZ` сессии + `DbLoginRateLimiter`;
    - `PgVectorStore` с размерностью `3`, `768` и **`3072`** (`halfvec` HNSW-индекс!), SQL-фильтрация
      по НПА/активным правилам/типам документов и атомарный `replace`;
    - тест переноса `migrate_sqlite_to_pg`;
    - smoke-проверка живого `docker compose up --build -d` с `postgres` + `backend` (`--workers 2`) +
      `frontend` на `http://localhost:8088`.
- [x] Обновить документацию:
    - [`docs/docker.md`](docker.md) — новая схема сервисов (`postgres`, `backend`, `frontend`), перенос
      данных из SQLite через `migrate_sqlite_to_pg`, настройка `EDM_WORKERS`;
    - [`backend/README.md`](../backend/README.md), [`README.md`](../README.md),
      [`backend/.env.example`](../backend/.env.example);
    - отметить выполненный раздел в [`docs/DIPLOMA.md`](DIPLOMA.md) и обновить [`docs/DEVLOG.md`](DEVLOG.md)
      (убрать известные проблемы про `alembic.ini` и один процесс SQLite).

---

## 5. Критерии готовности (Definition of Done)

- [x] `docker compose up --build -d` поднимает `postgres` (`pgvector/pgvector:pg17`), `backend`
  (`--workers 2`, `healthy`) и `frontend` (`http://localhost:8088`) без ручных шагов.
- [x] `alembic upgrade head` читает `EDM_DATABASE_URL` и без ошибок накатывает всю цепочку
  `0001`–`0014` на чистую PostgreSQL и на SQLite.
- [x] Векторный индекс RAG хранится в PostgreSQL (`rag_vectors`, `pgvector`), поддерживает размерности
  `768` (`vector` HNSW) и `3072` (`halfvec` HNSW), а также SQL-фильтрацию по активным правилам и
  типам документов; файл `rag-index.sqlite3` в режиме PostgreSQL не создаётся.
- [x] При `--workers 2+` корректно работают старт приложения (сиды без гонок), серверные сессии и
  общий `LoginRateLimiter`.
- [x] Утилита `migrate_sqlite_to_pg` переносит существующую БД SQLite в PostgreSQL с корректными
  `SEQUENCE`.
- [x] Все тесты бэкенда (SQLite + интеграционные на PostgreSQL) и фронтенда проходят без ошибок.
