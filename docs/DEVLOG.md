# Журнал разработки EDM-Auditor

Правила ведения описаны в локальном файле `AGENTS.md`, раздел Development Log.

## Текущее состояние

Курсовой проект БГУИР: аудит электронных документов на соответствие законодательству
Республики Беларусь. Обзор и запуск описаны в корневом [`README.md`](../README.md), требования в
[`TASK.md`](TASK.md), схема БД в [`DATABASE.md`](DATABASE.md), API в
[`backend/README.md`](../backend/README.md), отладка в [`DEBUG.md`](DEBUG.md).
Планы завершённых этапов лежат в [`archive/`](archive/) и не обновляются. Требования к диплому собраны в
[`DIPLOMA.md`](DIPLOMA.md).

**Работает** (бэкенд на FastAPI, SQLAlchemy 2 и PostgreSQL 17 + `pgvector`; SQLite сохранён для быстрых юнит-тестов):

- разбор документов TXT, PDF и DOCX;
- извлечение правил из НПА через LLM (схема `subject`, `constraint_text`, `constraint_json`, `condition`),
  поштучная валидация правил со сбросом несогласованной структуры в текстовое правило, частичная
  публикация и повторная обработка без потери ручных правок и ручных правил;
- каталог типов документов, определение типа документа и типов каждого правила через LLM,
  предложения новых типов с решением человека;
- выбор применимых правил: режимы `automatic`, `manual`, `combined` и подтверждённый `all`,
  предпросмотр и сохранение конфигурации в отчёте;
- разбор документа на положения (`document_statements`: предмет, утверждение, необязательная структура,
  дословная цитата и позиция в тексте) с сохранением у документа и версией запроса `statements_version`
  (повторный аудит использует сохранённые положения без новых запросов на разбор);
- аудит: правила сопоставляются с положениями документа (эмбеддинги, один запрос к модели на пакет
  правил, сравнение структур кодом, «оценка модели» для текстовых правил, «не указано» для отсутствующих
  обязательных условий), при сбое модели ответ `503` без отчёта;
- авторизация и групповая ролевая модель доступа (FR-6.3): серверные HttpOnly cookie-сессии
  (`user_sessions`), пароли Argon2id, Linux-подобные группы (`groups`, `group_permissions`, `user_groups` с
  единственным `super-admin`, автоматическими личными группами и 4 стартовыми кастомными группами
  `employee`, `auditor`, `lawyer`, `admin`), потолок прав, `must_change_password`, изоляция документов (`404`
  при IDOR), резолюции аудиторов (`audit_resolutions`), журнал безопасности (`auth_audit_log`) и безопасное
  логирование;
- фоновые задачи и прогресс-бар (`edm_auditor.jobs`): очередь на PostgreSQL (`background_jobs`,
  `FOR UPDATE SKIP LOCKED`, `heartbeat_at` и автовосстановление просроченных задач), отдельный
  сервис `worker` в Docker и встроенный режим `embedded` локально, REST API `/api/jobs*` и
  SSE-поток `/api/jobs/{id}/events`, кооперативная отмена (свои задачи — автору, любые —
  `admin`/`super-admin`), инкрементальная публикация правил НПА по чанкам с дозапуском
  незавершённых фрагментов и межпроцессный ограничитель скорости (`ProviderRateLimiter`, ретраи
  `429`/`503` с учётом `Retry-After`);
- оценка качества извлечения и аудита на размеченном наборе, см.
  [`backend/evaluation/README.md`](../backend/evaluation/README.md).

**Интерфейс** (`frontend/`, React, TypeScript, Vite, Tailwind CSS, см.
[`frontend/README.md`](../frontend/README.md)): вход `/login`, принудительная смена временного пароля,
меню пользователя, список и загрузка документов (с колонкой «Автор» и фильтром ожидания аудита для
проверяющих), подтверждение типа, настройка и предпросмотр аудита, экран аудита с подсветкой нарушений,
карточками, резолюциями аудитора и блоком извлечённых положений документа (FR-2), управление НПА, правилами и
типами документов (read-only для `auditor`), живой прогресс-бар фоновых задач (`JobProgressCard` по SSE с
отменой и повтором), индикатор активных задач в шапке и раздел `/jobs` (доступен и `employee` по своим
документам), админ-панели `/users` (с журналом безопасности и передачей `super-admin`) и `/groups` (раздельно
кастомные и личные группы), выгрузка отчёта в HTML. Swagger UI на `/docs` для работы больше не нужен.

**Запуск на защите:** `docker compose up --build -d`, интерфейс на <http://localhost:8088>, см.
[`docker.md`](docker.md).

**Не сделано:**

- экспорт отчёта в PDF и DOCX с комментариями перенесён в диплом, курсовой выгружает HTML;
- семантический аудит, извлечение фактов, готовый фрагмент для вставки, конструктор документов и ЭЦП
  остаются в плане дипломного проекта ([`DIPLOMA.md`](DIPLOMA.md)): правила `semantic` нельзя создать ни
  через модель, ни через API, а RAG показывает лишь рекомендации.

**Известные проблемы** (полный список задач в [`TODO.md`](TODO.md)):

- при проверке текстовых ограничений и обязательности условий вердикт зависит от модели (на корпусе
  оценки точность и полнота по текстовым правилам составили `0.833`);
- стабильность критичности проверена только на трёх примерах НПА;
- при перегрузке Gemini отвечает `503`, и аудит падает;
- `load_dotenv` не перезаписывает заданные переменные: если в окружении есть другой
  `GEMINI_API_KEY`, для ключа из `backend/.env` нужен `set -a; source .env; set +a`;
- проверка на 47 фрагментах упёрлась в квоту Gemini (`429`): для больших актов и документов нужна
  пауза `inter_chunk_delay_seconds`;
- порог уверенности 0.7 проверен только на нескольких примерах, а модель почти всегда ставит 0.8–1.0;
- порог RAG-рекомендаций 0.5 выбран без замеров;
- в Docker работает только пресет `google-ai-studio`: `lm-studio` и `openrouter` обращаются к `localhost`
  контейнера.

**Локальные данные** (в Git не входят): схема `backend/data/edm_auditor.sqlite3` соответствует ревизии
`0009_finding_snapshot`, но база создана сервером без Alembic и не содержит `alembic_version`. Перед
`alembic upgrade head` её нужно пометить: `alembic stamp head`. Перенос в Docker описан в
[`docker.md`](docker.md).

## Журнал

### 2026-12-09: единый двуязычный стандарт `README.md` (EN) и `README.ru.md` (RU)

- [`README.md`](../README.md) и [`README.ru.md`](../README.ru.md) приведены к единому портфолийному
  стандарту с полной симметрией разделов: бейджи (`CI`, `License: MIT`, `Python 3.11+`), переключатель
  `**English** | [Русский](README.ru.md)`, обзор интерфейса с 7 чистыми скриншотами, Mermaid-схема
  архитектуры, стек с актуальными версиями, инженерные гарантии, быстрый старт (Docker Compose и локально),
  таблица конфигурации, тесты и CI (420 `pytest` + 136 `Vitest`), структура проекта, ограничения и ссылки
  на документацию.

### 2026-12-04: английский `README.md`, русская версия `README.ru.md` и бейджи CI/MIT

- Корневой [`README.md`](../README.md) переведён на английский язык и актуализирован под текущее
  состояние проекта (PostgreSQL 17 + `pgvector`, RBAC, фоновые задачи и GitHub Actions CI); добавлены
  бейджи CI (`?branch=master`) и лицензии MIT.
- Русская версия перенесена в [`README.ru.md`](../README.ru.md) с взаимной навигацией и актуализацией
  раздела возможностей и ограничений.

### 2026-12-03: форматирование `docs/DATABASE.md`

- Выровнены Markdown-таблицы, переносы строк и ER-диаграммы Mermaid в [`DATABASE.md`](DATABASE.md).

### 2026-12-03: GitHub Actions CI (`.github/workflows/ci.yml`)

- Добавлен workflow [`.github/workflows/ci.yml`](../.github/workflows/ci.yml) с тремя параллельными
  джобами для `push` (`master`, `feature/**`), `pull_request` в `master` и ручного запуска:
  - `backend`: Python 3.13 + кэш `pip`, сервис-контейнер `pgvector/pgvector:pg17`, `alembic upgrade head`
    и `pytest -q` с `EDM_TEST_DATABASE_URL` (юнит-тесты SQLite и интеграционные тесты PostgreSQL 17);
  - `frontend`: Node.js 22 + кэш `npm`, `npm ci`, `npm run typecheck`, `npm test` (`vitest run`) и
    `npm run build`;
  - `docker`: валидация `docker compose config -q` (на базе `backend/.env.example`) и сборка образов
    `./backend` и `./frontend` через Docker Buildx без пуша с кэшированием слоёв в GHA.

### 2026-11-27: интеграционные тесты PostgreSQL 17 для `background_jobs` и проверка Docker-стека

- В `test_postgresql_integration.py` добавлен тест `test_background_jobs_skip_locked_and_pg_rate_limiter`
  (проверка `FOR UPDATE SKIP LOCKED`, частичного уникального индекса `uq_background_jobs_active_target`,
  межпроцессного `ProviderRateLimiter` и отката/наката миграции `0015_background_jobs`).
- Проверен полный стек Docker Compose (`postgres`, `backend`, `worker`, `frontend` на `:8088`),
  пройдены все тесты бэкенда (416 SQLite + 4 PostgreSQL 17), все тесты фронтенда (136/136) и
  импорт всех 89 модулей на Python 3.13.

### 2026-11-27: справочник схемы базы данных `docs/DATABASE.md`

- Создан актуальный справочник [`DATABASE.md`](DATABASE.md) с описанием всех 24 таблиц БД
  (колонки, типы PostgreSQL/SQLite, внешние ключи, `CHECK`-ограничения, частичные уникальные и
  HNSW-индексы), двумя ER-диаграммами Mermaid и сводной таблицей миграций Alembic (`0001`–`0015`);
  добавлена ссылка в [`README.md`](../README.md).

### 2026-11-27: хронологическая нумерация архивных планов в `docs/archive/`

- Все 13 архивных планов в `docs/archive/` переименованы с двухзначным хронологическим префиксом
  (`01-feature-document-parser.md` … `13-feature-postgresql-migration.md`); обновлены все ссылки в
  `docs/`, `backend/evaluation/README.md` и `frontend/README.md`.

### 2026-11-27: фронтенд фоновых задач, прогресс-бар и экран `/jobs`

- Добавлен хук `useJobStream` (SSE `/api/jobs/{id}/events` с автоматическим fallback на polling и
  живой инвалидацией диагностики НПА / отчётов документов) и компонент `JobProgressCard`
  (прогресс `N из M (%)`, этапы, ожидание `429`/`503`, кнопки «Отменить» и «Повторить»).
- Переведены на фоновый режим (`?background=true`) загрузка и переобработка НПА (`LegalActsPage`,
  `LegalActPage`) и запуск аудита (`AuditRunner`, `AuditPage`, с отображением прогресса и для
  `employee` на его документах); добавлены бейдж активных задач в шапке `AppLayout` и страница
  `/jobs` (`JobsPage`, доступна `employee` в режиме чтения по своим документам).

### 2026-11-27: сервис `worker` в Docker Compose и SSE-прокси в Nginx

- В `docker-compose.yml` добавлен отдельный сервис `worker` (`python -m edm_auditor.jobs.worker`),
  а сервису `backend` задан `EDM_JOB_EXECUTION_MODE=worker`.
- В `frontend/docker/nginx.conf` добавлен отдельный блок для `^/api/jobs/[0-9]+/events$` с
  `proxy_buffering off` и `proxy_read_timeout 3600s` для потоковой доставки SSE-прогресса;
  переменные очереди задокументированы в `backend/.env.example`.

### 2026-11-27: REST API `/api/jobs`, SSE-прогресс, `?background=true` и RBAC

- Добавлен роутер `api/jobs_routes.py`: `GET /api/jobs`, `GET /api/jobs/{id}`, SSE-поток
  `GET /api/jobs/{id}/events` (с `X-Accel-Buffering: no` и обходом буферизации в middleware),
  `POST /api/jobs/{id}/cancel` и `POST /api/jobs/{id}/retry`, с вычисляемыми флагами `can_cancel` /
  `can_retry` и защитой от IDOR (`404`).
- Подтверждена RBAC-модель: `employee` видит `/api/jobs` только по своим документам (в режиме
  чтения), `auditor`/`lawyer` могут отменять только свои задачи, а любые — только `admin`
  (`users.manage`) и `super-admin`.
- Добавлена поддержка `?background=true` (`202 Accepted` + защита от дублей `409 job_already_running`)
  на `legal-acts/upload`, `legal-acts/{id}/reprocess`, `documents/{id}/audit` и
  `documents/{id}/statements/extract`, режимы `EDM_JOB_EXECUTION_MODE` (`embedded` / `worker` /
  `inline`) и CLI-воркер `python -m edm_auditor.jobs.worker`.

### 2026-11-27: rate limiter провайдеров, ретраи `429`/`503` и прогресс-хуки в движках

- В `ModelConfig` и `models.toml` добавлены `requests_per_minute` (`14` для `google-ai-studio`) и
  `retry_max_wait_seconds` (`60` с); `model_providers.py` подключён к `ProviderRateLimiter`,
  поддерживает `Retry-After` / Google `retryDelay`, джиттер и прерываемый сон с уведомлением в
  `JobContext`.
- Логика обработки НПА вынесена в `LegalActProcessor` с пофреймовым обновлением `chunks_processed`,
  инкрементальной публикацией правил по чанкам, кооперативной отменой и дозапуском незавершённых
  фрагментов при `only_failed=true`.
- В `ChunkedStatementExtractor`, `RuleMatcher` и `AuditPersistence` добавлены пошаговый прогресс и
  корректное восстановление статуса документа при отмене аудита.

### 2026-11-27: ядро очереди фоновых задач и миграция `0015_background_jobs`

- Добавлены таблицы `background_jobs` (с частичным уникальным индексом активных задач по цели и
  снимком `target_owner_user_id` для RBAC-изоляции) и `provider_rate_limits`, миграция Alembic
  `0015_background_jobs` и пакет `edm_auditor.jobs` (`JobRepository` с `FOR UPDATE SKIP LOCKED`,
  `JobContext`, `JobWorker` с `heartbeat` и восстановлением зависших задач, `ProviderRateLimiter`).

### 2026-11-27: план реализации фоновых задач и прогресс-бара (`feature/background-jobs`)

- Создана ветка `feature/background-jobs` и добавлен поэтапный план
  [`archive/14-feature-background-jobs.md`](archive/14-feature-background-jobs.md): PostgreSQL-очередь задач
  (`FOR UPDATE SKIP LOCKED`), отдельный сервис `worker` в Docker и `embedded`-режим локально,
  прогресс в реальном времени через SSE + fallback на polling, кооперативная отмена (свои задачи —
  автору запуска, любые — `admin`/`super-admin`), доступность `/jobs` для `employee` по своим
  документам, инкрементальное сохранение правил больших НПА, управляемый rate limiter и ретраи
  при `429`/`503`.

### 2026-11-25: архивирование плана `13-feature-postgresql-migration.md` и обновление `backend/poetry.lock`

- Завершённый план [`archive/13-feature-postgresql-migration.md`](archive/13-feature-postgresql-migration.md)
  перенесён в `docs/archive/`, обновлены ссылки в [`DIPLOMA.md`](DIPLOMA.md) и
  [`DEVLOG.md`](DEVLOG.md), зафиксирован обновлённый `backend/poetry.lock`.

### 2026-11-25: этап 6 перехода на PostgreSQL — Docker Compose (`pgvector:pg17`), многопроцессный Uvicorn, PG-тесты и документация (`feature/postgresql-migration`)

- В `docker-compose.yml` добавлен сервис `postgres` (`pgvector/pgvector:pg17`, `127.0.0.1:5432`,
  том `edm-pgdata`), `backend` подключён по `EDM_DATABASE_URL=postgresql+psycopg://...`; в
  `backend/Dockerfile` включён запуск с `--workers "${EDM_WORKERS:-2}"` и `PIP_DEFAULT_TIMEOUT=60`.
- В `PgVectorStore.replace()` `DELETE` заменён на `TRUNCATE TABLE rag_vectors`, чтобы переключение
  размерности эмбеддингов (`768` → `3072`) не натыкалось на мёртвые MVCC-кортежи при пересоздании
  HNSW expression-индекса.
- Добавлены интеграционные тесты на реальном PostgreSQL + `pgvector`
  (`backend/tests/database/test_postgresql_integration.py`: полная цепочка `0001`–`0014`, `JSONB`,
  `TIMESTAMPTZ`, `768`/`3072` HNSW, SQL-фильтрация, сквозной API, `DbLoginRateLimiter` и
  `migrate_sqlite_to_pg`).
- Обновлены [`docker.md`](docker.md), [`backend/README.md`](../backend/README.md),
  [`DIPLOMA.md`](DIPLOMA.md), [`archive/13-feature-postgresql-migration.md`](archive/13-feature-postgresql-migration.md) и
  раздел «Текущее состояние» в [`DEVLOG.md`](DEVLOG.md).

### 2026-11-25: этап 5 перехода на PostgreSQL — CLI переноса данных SQLite → PostgreSQL (`feature/postgresql-migration`)

- Добавлен модуль `backend/src/edm_auditor/database/migrate_sqlite_to_pg.py`
  (`python -m edm_auditor.database.migrate_sqlite_to_pg --source ... --target ... [--truncate] [--rag-source ...]`):
  копирует все таблицы в порядке зависимостей внешних ключей с конвертацией типов (`Boolean`,
  `UtcDateTime`, `JsonText`), синхронизирует последовательности PostgreSQL через `setval(...)` и
  умеет переносить векторы из `rag-index.sqlite3` в `pgvector`.
- Добавлен тест `backend/tests/database/test_migrate_sqlite_to_pg.py`.

### 2026-11-25: этап 4 перехода на PostgreSQL — готовность к `--workers > 1` и `DbLoginRateLimiter` (`feature/postgresql-migration`)

- В `backend/src/edm_auditor/auth/rate_limit.py` добавлен `DbLoginRateLimiter`, опирающийся на
  таблицу `auth_audit_log` (общий лимит неудачных попыток входа между всеми воркерами API,
  учитывающий вход по логину и email).
- Стартовая инициализация в `create_app` (`ensure_default_document_types_in_session` и
  `ensure_initial_super_admin`) объединена в одну транзакцию с `pg_advisory_xact_lock` на
  PostgreSQL для исключения гонок при параллельном запуске нескольких воркеров.

### 2026-11-25: этап 3 перехода на PostgreSQL — `PgVectorStore` на `pgvector` и RAG (`feature/postgresql-migration`)

- Реализовано векторное хранилище `PgVectorStore` (`backend/src/edm_auditor/rag/pg_vector_store.py`)
  поверх таблицы `rag_vectors` в PostgreSQL с автоматическим HNSW-индексом (`vector_cosine_ops` до
  2000 измерений и `halfvec_cosine_ops` до 4000 измерений для `gemini-embedding-2` на 3072),
  транзакционной пересборкой `replace()` и SQL-фильтрацией по НПА, активным правилам и типам
  документов.
- Введён протокол `VectorStore`, обновлены `RAGIndexer`, `RAGSearch`, `rag/cli.py`, `api/app.py` и
  `audit_engine/persistence.py` (автовыбор `PgVectorStore` на PostgreSQL и `SQLiteVectorStore` на
  SQLite).

### 2026-11-25: этапы 1–2 перехода на PostgreSQL — драйвер, пул, модели (`JSONB`/`TIMESTAMPTZ`) и миграции (`feature/postgresql-migration`)

- В `backend/pyproject.toml` добавлены `psycopg[binary]` и `pgvector`; в `database/connection.py`,
  `database/config.py`, `api/config.py` и `migrations/env.py` добавлена поддержка `EDM_DATABASE_URL`
  для PostgreSQL (нормализация `postgresql://` → `postgresql+psycopg://`, пул соединений с
  `pool_pre_ping`, регистрация `pgvector`).
- В `database/models.py` введены диалекто-зависимые типы `JsonText` (`JSONB` в PG / `Text` в SQLite),
  `UtcDateTime` (`TIMESTAMPTZ`) и `VectorColumn` (`vector` в PG / `Text` в SQLite), добавлены модели
  `RagIndexMetadata`, `RagVector` и индекс `ix_auth_audit_log_action_created_at`.
- Исправлены миграции `0001`, `0004`, `0006`, `0007`, `0009`, `0010`, `0011`, `0013` под PostgreSQL
  и добавлена миграция `0014_postgresql_pgvector.py`.

### 2026-11-25: план перевода проекта на PostgreSQL + `pgvector` (`feature/postgresql-migration`)

- Создана ветка `feature/postgresql-migration` (после влития и пуша `feature/auth-rbac` в `master`)
  и подготовлен поэтапный план реализации в
  [`archive/13-feature-postgresql-migration.md`](archive/13-feature-postgresql-migration.md): аудит SQLite-зависимостей
  (`json_valid`, naive `DateTime`, миграции `0001`–`0013`, `alembic.ini`), перенос RAG в `pgvector`
  с поддержкой `halfvec` HNSW для 3072-мерных эмбеддингов Gemini, готовность к `--workers > 1`,
  CLI-миграция данных SQLite → PostgreSQL и обновление Docker Compose.

### 2026-11-25: архивирование плана `12-feature-auth-rbac.md`, `.gitignore` и `backend/poetry.lock`

- Завершённый план [`archive/12-feature-auth-rbac.md`](archive/12-feature-auth-rbac.md) перенесён в
  `docs/archive/`, обновлены ссылки в [`DIPLOMA.md`](DIPLOMA.md) и [`DEVLOG.md`](DEVLOG.md).
- В `.gitignore` добавлен каталог `test/`, в репозиторий добавлен `backend/poetry.lock`.

### 2026-11-25: изоляция `debug.log` и auth-переменных окружения в `pytest`

- В `backend/tests/conftest.py` добавлена автофикстура `isolate_test_log_file`, перенаправляющая
  путь по умолчанию `DEFAULT_LOG_FILE` (`data/debug.log`) в `tmp_path` с закрытием файловых
  обработчиков после теста, и расширена очистка `EDM_*` переменных окружения (`EDM_LOG_FILE`,
  `EDM_AUTH_*`, `EDM_INITIAL_ADMIN_*` и др.).
- В `backend/migrations/env.py` безусловное `Path("data").mkdir(...)` заменено на создание
  родительского каталога фактического SQLite-пути из `sqlalchemy.url`. Прогоны `pytest` из корня
  репозитория больше не создают лишний каталог `data/` и не дописывают в `backend/data/debug.log`.

### 2026-11-24: явная валидация обязательных и некорректных полей в формах авторизации, пользователей и групп

- В `FormField` (`frontend/src/components/ui/form.tsx`) добавлен проп `error` с выводом ошибки под
  полем.
- Убрано скрытое отключение кнопок отправки в формах создания пользователя и передачи `super-admin`
  (`UsersPage.tsx`), создания кастомной группы (`GroupsPage.tsx`), входа (`LoginPage.tsx`),
  принудительной и обычной смены пароля (`ForceChangePasswordPage.tsx`, `UserMenu.tsx`): пустые
  обязательные поля и ошибки формата подсвечиваются красной рамкой и текстом ошибки при потере
  фокуса (`onBlur`), вводе после касания и отправке формы.

### 2026-11-24: автогенерация временных паролей и кнопка отображения пароля

- В `frontend/src/lib/password.ts` добавлены криптостойкий генератор временных паролей
  (`crypto.getRandomValues`, 16 символов, все классы символов без визуально двусмысленных) и
  помощник копирования в буфер обмена.
- В `frontend/src/components/PasswordInput.tsx` добавлены `PasswordInput` (с кнопкой
  показать/скрыть пароль) и `TemporaryPasswordField` (только для чтения, без ручного ввода, с
  кнопками «Показать/Скрыть», «Скопировать» и «Пересоздать»).
- `CreateUserPanel` и `ResetPasswordDialog` на `/users` переведены на автогенерируемый временный
  пароль с одноразовым баннером выданного пароля после сохранения; на экранах входа, смены пароля
  и передачи `super-admin` добавлена кнопка отображения пароля.

### 2026-11-24: смена порта Docker Compose по умолчанию на 8088

- Порт по умолчанию `EDM_PORT` в `docker-compose.yml` изменён с `8080` на `8088`, чтобы не
  конфликтовать с другими локальными сервисами на `8080`. Обновлены `backend/.env.example`,
  комментарий в `frontend/docker/nginx.conf`, [`docker.md`](docker.md), [`DEBUG.md`](DEBUG.md) и
  [`README.md`](../README.md).

### 2026-11-24: удаление неиспользуемого `_merge_entities` в `audit_engine/engine.py` (Python 3.13)

- Удалена неиспользуемая функция `_merge_entities` в `backend/src/edm_auditor/audit_engine/engine.py`,
  аннотации которой ссылались на неимпортированные `ExtractedEntity` и `Any` (скрывалось PEP 649 в
  Python 3.14, но вызывало `NameError` при запуске в Docker-контейнере с Python 3.13).

### 2026-11-24: исправление миграции `0013_auth_groups_rbac` для старых БД с `ck_users_role`

- В `backend/migrations/versions/0013_auth_groups_rbac.py` добавлено снятие `CHECK`-ограничения
  `ck_users_role` перед удалением колонки `users.role` в `batch_alter_table("users")`, что устраняет
  `sqlite3.OperationalError: no such column: role` при обновлении существующей БД; регрессионный тест
  в `backend/tests/database/test_migrations.py` дополнен ограничением `ck_users_role`.

### 2026-11-24: этап 6 авторизации — Nginx, документация и завершение ветки `feature/auth-rbac`

- Обновлён `frontend/docker/nginx.conf`: добавлены заголовки безопасности (`X-Content-Type-Options`,
  `X-Frame-Options`, `Referrer-Policy`), явный проброс `Set-Cookie` и сохранение `$http_host` в
  `Host`/`X-Forwarded-Host` для корректной CSRF-проверки `Origin` в Docker Compose.
- Закрыт раздел FR-6.3 в [`DIPLOMA.md`](DIPLOMA.md), актуализированы [`DEVLOG.md`](DEVLOG.md),
  [`archive/12-feature-auth-rbac.md`](archive/12-feature-auth-rbac.md), [`docs/docker.md`](docker.md),
  [`backend/README.md`](../backend/README.md) и [`frontend/README.md`](../frontend/README.md).

### 2026-11-24: этап 5 авторизации — админ-панель пользователей и групп, журнал безопасности, read-only режим и резолюции (`feature/auth-rbac`)

- Добавлены экраны `/users` (`UsersPage.tsx`: создание/блокировка пользователей, multi-select назначение
  кастомных групп с предпросмотром итоговых прав и учётом потолка, сброс пароля, отзыв сессий, передача
  `super-admin`, вкладка «Журнал безопасности») и `/groups` (`GroupsPage.tsx`: раздельные вкладки
  «Кастомные группы» и «Личные группы пользователей», создание/удаление пустых групп, настройка матрицы прав).
- В `AuditPage.tsx` добавлен блок `ResolutionsPanel.tsx` (история резолюций и форма создания для
  `resolutions.write`); на `DocumentsPage.tsx` добавлены колонка «Автор», фильтр «Ожидают аудита», бейдж
  резолюции и статус ожидания аудитора для `employee`.
- Экраны НПА, правил и типов документов переведены на маршруты `*.read` с `<Can permission="...edit">` для
  режима только чтения (`auditor`). Добавлены тесты `rbacUi.test.tsx` (128/128 тестов Vitest и `npm run build`
  зелёные).

### 2026-11-24: этап 4 авторизации — живая сессия на фронтенде, `/login`, смена пароля и меню пользователя (`feature/auth-rbac`)

- Перегенерированы OpenAPI-типы `frontend/src/api/schema.d.ts`, расширены `types.ts`, `endpoints.ts` и
  клиент `client.ts` (глобальный перехват `401` со сбросом кэша и переводом на `/login`).
- Расширены `permissions.ts` (16 прав), `session.ts` и переписан `AuthProvider.tsx` на живой `GET /api/auth/me`
  через TanStack Query (`refetchOnWindowFocus: true`), добавлен `RequireAuth`.
- Реализованы `LoginPage`, `ForceChangePasswordPage` (при `must_change_password=true`) и `UserMenu` в шапке
  (имя, бейджи групп и `super-admin`, диалог смены пароля, выход со всех устройств); добавлены тесты
  `authFlow.test.tsx` (123 теста Vitest и `tsc -b` зелёные).

### 2026-11-24: этап 3 авторизации — серверный RBAC на всех эндпоинтах, изоляция документов и резолюции (`feature/auth-rbac`)

- Все бизнес-эндпоинты в `backend/src/edm_auditor/api/app.py` закрыты проверками прав
  (`require_permission` / `require_any_permission` / `get_auth_context`).
- В загрузке документов записывается `user_id`, в ответах документов добавлены `owner_id` и `owner_name`, в
  `GET /api/documents` добавлен фильтр `status`; для пользователей без `documents.read_all` списки
  фильтруются по владельцу, а доступ к чужим документам/отчётам (включая `user_id IS NULL`) возвращает `404`
  для защиты от IDOR.
- Добавлены эндпоинты резолюций аудитора `GET/POST /api/reports/{report_id}/resolutions` и поле
  `latest_resolution` в `ReportResponse` и `LatestReportSummary`.
- Адаптированы тестовые фикстуры и evaluation runner, добавлен сквозной матричный тест
  `backend/tests/api/test_auth_rbac.py` (все 401 тест бэкенда зелёные).

### 2026-11-24: этап 2 авторизации — API аутентификации, пользователей, групп и защита логов (`feature/auth-rbac`)

- Реализованы зависимости сессионной аутентификации в `backend/src/edm_auditor/auth/dependencies.py`
  (включая блокировку `403 password_change_required` до смены временного пароля) и роутер
  `backend/src/edm_auditor/api/auth_routes.py`: `/api/auth/{login,logout,logout-all,me,change-password,transfer-super-admin,audit-log}`,
  `/api/users*` (включая `revoke-sessions`), `/api/groups*` и `/api/permissions`.
- В `backend/src/edm_auditor/api/app.py` добавлен идемпотентный старт-сид `super-admin` из env, флаг
  `EDM_EXPOSE_DOCS`, проверка `Origin` от CSRF для мутирующих запросов и безопасное логирование
  (редакция `Cookie`/`Set-Cookie`/`Authorization`, скрытие тел чувствительных маршрутов и `EDM_TRACE_LOG_BODIES`).
- Добавлены интеграционные тесты `backend/tests/api/test_auth_api.py` (126 тестов API/auth/DB проходят).

### 2026-11-24: этап 1 авторизации — схема БД, групповая модель прав, сессии и CLI (`feature/auth-rbac`)

- Добавлена зависимость `argon2-cffi` (Argon2id) и реализована схема групповой авторизации в
  `backend/src/edm_auditor/database/models.py` и миграции `0013_auth_groups_rbac.py`: таблицы `groups`,
  `group_permissions`, `user_groups`, `user_sessions`, `audit_resolutions`, `auth_audit_log`, обновлённая
  таблица `users` с частичным уникальным индексом `uq_users_single_super_admin` и `must_change_password`.
- Создан пакет `backend/src/edm_auditor/auth/` (пароли, каталог 16 прав и 4 стартовые кастомные группы
  `employee`/`auditor`/`lawyer`/`admin` + системная `super-admin`, сервисы пользователей/групп с потолком
  прав и атомарной передачей `super-admin`, сессии с SHA-256 хэшированием, rate limiter входа, журнал
  `auth_audit_log`, CLI `python -m edm_auditor.auth.cli`), расширены `ApiSettings` и `backend/.env.example`.
- Добавлены юнит- и миграционные тесты в `backend/tests/auth/` и `backend/tests/database/`.

### 2026-11-24: план разработки авторизации и групповой модели доступа (`feature/auth-rbac`)

- Создана ветка `feature/auth-rbac` и подготовлен поэтапный план реализации FR-6.3 в
  [`archive/12-feature-auth-rbac.md`](archive/12-feature-auth-rbac.md): HttpOnly cookie-сессии в БД (`user_sessions`),
  Linux-подобная групповая модель прав (`groups`, `group_permissions`, `user_groups`) с единственным
  `super-admin` и передачей его прав, автоматическими персональными группами пользователей, 4 стартовыми
  редактируемыми кастомными группами (`employee` без запуска аудита, `auditor`, `lawyer`, `admin`),
  потолком прав против эскалации, `must_change_password`, журналом событий безопасности (`auth_audit_log`),
  изоляцией документов (`404` при IDOR), резолюциями аудиторов (`audit_resolutions`) и защитой
  `data/debug.log`.

### 2026-11-24: расширение плана диплома (предпросмотр PDF/DOCX, подсветка НПА и новые модули)

- В [`DIPLOMA.md`](DIPLOMA.md) добавлены разделы о встроенном визуальном предпросмотре PDF/DOCX с
  подсветкой нарушений, кросс-документном аудите комплектов, интерактивном исправлении документов
  (Redline / Track Changes), пакетном аудите, внешних интеграциях (импорт с `pravo.by`, webhooks СЭД) и
  регрессионном стенде оценки моделей; раздел подсветки цитат в НПА дополнен поддержкой PDF/DOCX,
  подсветкой `skipped_norms` и переходами из карточек нарушений.

### 2026-11-23: добавление гибридного поиска Dense + BM25 в план диплома

- В [`DIPLOMA.md`](DIPLOMA.md) добавлен раздел о гибридном поиске RAG (Dense Embeddings + лексический
  BM25) для повышения точности подбора норм по точным номерам статей и юридической терминологии РБ.

### 2026-11-18: добавление PostgreSQL + `pgvector` в план диплома

- В [`DIPLOMA.md`](DIPLOMA.md) добавлен раздел о переходе с SQLite (`edm_auditor.sqlite3` и
  `rag-index.sqlite3`) на PostgreSQL с расширением `pgvector` для поддержки нескольких воркеров и
  фоновых задач.

### 2026-11-18: перенос завершённых планов `feature-*` в архив

- Завершённые планы [`10-feature-rules-audit-rework.md`](archive/10-feature-rules-audit-rework.md) и
  [`11-feature-tests-rework.md`](archive/11-feature-tests-rework.md) перенесены в `docs/archive/`, ссылка в
  [`backend/evaluation/README.md`](../backend/evaluation/README.md) обновлена.

### 2026-11-18: документирование всех переменных окружения в `backend/.env.example`

- В [`backend/.env.example`](../backend/.env.example) вынесены все переменные окружения системы с кратким
  описанием и значениями по умолчанию (`EDM_MODEL_CONFIG`, `EDM_DATABASE_URL`, `EDM_DATABASE_PATH`,
  `RAG_INDEX_PATH`, `EDM_UPLOAD_DIR`, `EDM_LOG_FILE`, `EDM_MAX_UPLOAD_BYTES`, `EDM_SOURCE_LANGUAGE`,
  `EDM_PORT`), а в корневом [`README.md`](../README.md) добавлена ссылка на их список.

### 2026-11-18: расширение плана диплома — очередь задач, OCR, версионность, ПДн и аналитика

- В [`DIPLOMA.md`](DIPLOMA.md) добавлены разделы про фоновую очередь и масштабирование на большие НПА,
  OCR для сканов PDF, версионность НПА и diff версий документов, обезличивание ПДн перед облачной LLM,
  аналитический дашборд, журнал действий и Q&A по нарушениям.

### 2026-11-18: пополнение плана диплома — настройки классификации и массовые операции с правилами

- В [`DIPLOMA.md`](DIPLOMA.md) добавлены два раздела: вкладка «Настройки» (политика для
  `DocumentTypeSuggestion`, порог уверенности применимости правил и пресеты аудита с привязкой к ролям)
  и расширенная фильтрация с массовым выделением и редактированием правил.

### 2026-11-18: этапы 4–5 переработки тестов — удаление устаревшего кода и `backend/examples`

- Удалены `entity_extractor` из `AuditEngine`, `ChunkedEntityExtractor`, `entities_from_provider`,
  `_statements_from_legacy_entities`, прежняя ветка аудита (`_analyze`, `_apply_model_verdicts`) из
  `AuditPersistence`, а также флаг `EDM_AUDIT_MATCHING` и поле `enabled` из `model_config.py`/`models.toml`.
- Удалён каталог `backend/examples/`; ссылки в `README.md`, `backend/README.md`, `docs/DEBUG.md`,
  `docs/model-configuration.md` и `docs/TODO.md` обновлены на `backend/evaluation/corpus/` и единый режим
  сопоставления.
- Подтверждены `pytest` (`376 passed`), `vitest` (`118 passed`) и `vite build`; ветка готова к слиянию
  в `feature/rules-audit-rework`.

### 2026-11-18: этап 3 переработки тестов — перевод оставшихся тестов на новый режим

- `test_engine.py`, `test_dates_and_rag.py`, `test_matching.py`, `test_stage2_rule_contract.py` и
  `test_api.py` переведены с `entity_extractor`/`no_entities`/`FakeEntityProvider` на
  `statement_extractor`, `ChunkedStatementExtractor` и `RuleMatcher`.
- Удалён `test_day_of_month_from_the_model_is_not_a_period` (проверял разбор `entities_from_provider`;
  проверка `day_of_month` покрыта тестами `test_stage3_statements.py` и `test_matching.py`); тесты
  `ChunkedEntityExtractor` перенесены на `ChunkedStatementExtractor`.

### 2026-11-18: этап 2 переработки тестов — регрессионный тест на корпусе

- `test_multi_legal_act_regression.py` и `recorded_gemini_audit.json` переписаны на
  `backend/evaluation/corpus/` и режим сопоставления (правила из прогона `20261118-1446-stage4-v2`,
  положения и вердикты по `labels.toml`).
- В `test_engine.py` убрана последняя зависимость тестов от `backend/examples/`.
- Полный прогон `pytest` при `EDM_AUDIT_MATCHING=on` зелёный (`377 passed`).

### 2026-11-18: этап 1 переработки тестов — дублёры нового режима

- В `backend/tests/fakes.py` добавлены `FakeStatementProvider`, `BiasedEmbeddingProvider` и
  `patch_fake_providers`; `FakeLLMProvider` и `FailingLLMProvider` адаптированы под схему сопоставления.
- На новые дублёры переведены `test_api.py` и `test_evaluation.py`.

### 2026-11-18: этап 0 переработки тестов — инвентаризация

- Тесты прогнаны с `EDM_AUDIT_MATCHING=on`: из 31 файла упали три (`test_api.py` 18 из 93,
  `test_multi_legal_act_regression.py` 9 из 9, `test_evaluation.py` 1 из 8), все из-за того, что фейковая
  модель не отвечает на запрос сопоставления. Зависаний нет. Подробности в
  [`11-feature-tests-rework.md`](archive/11-feature-tests-rework.md).

### 2026-11-18: ветка `feature/tests-rework` и план переработки тестов

- Создана ветка `feature/tests-rework` от `feature/rules-audit-rework`; план в
  [`11-feature-tests-rework.md`](archive/11-feature-tests-rework.md): перевести тесты на новый режим аудита, отказаться от
  `backend/examples/` и затем удалить прежний режим сравнения по сущностям.
- Код пока не менялся.

### 2026-11-18: сверка документации с реализацией

- Корневой [`README.md`](../README.md): описание базы НПА, аудита и ограничений приведено к новой
  схеме правил, сопоставлению положений и частичной публикации.
- [`DEBUG.md`](DEBUG.md): исправлены допустимые операторы, единицы и периоды структуры правила по
  `rule_validation.py`, формат `chunk_id` для выборочной переобработки.

### 2026-11-18: завершён этап 6 — итоговый анализ замера и обновление документации

- Проанализирован итоговый замер [`20261118-1446-stage4-v2`](../backend/evaluation/results/20261118-1446-stage4-v2.md)
  по сравнению с [`20261113-2023-baseline`](../backend/evaluation/results/20261113-2023-baseline.md):
  полнота извлечения норм выросла с `0.75` до `1.0` (20/20), `F1` аудита с `0.474` до `0.914`
  (точность `0.941`, полнота `0.889`), чистые документы без ложных находок — `5/5` (было `0/5`).
  Отдельно: структурные правила — точность `1.000`, полнота `0.917`; текстовые — точность `0.833`,
  полнота `0.833`. Расширять виды структуры сейчас не требуется.
- Обновлена документация в [`backend/README.md`](../backend/README.md),
  [`model-configuration.md`](model-configuration.md), [`DEBUG.md`](DEBUG.md), [`TODO.md`](TODO.md) и
  [`DIPLOMA.md`](DIPLOMA.md), а также план [`10-feature-rules-audit-rework.md`](archive/10-feature-rules-audit-rework.md).
- Повторный прогон `pytest` (`375 passed`), `vitest` (`118 passed`) и `vite build` прошёл без ошибок.

### 2026-11-18: завершён этап 5 — интерфейс под новое сопоставление и правила

- Форма правила (`RuleEditPage`): сырой JSON заменён на необязательный блок структуры (вид, оператор,
  значение/единица, периодичность или день месяца со сдвигом).
- Страница НПА (`LegalActPage`): добавлены блоки «Неудачные фрагменты» (с кнопками повторной
  обработки всех сбойных фрагментов `only_failed=true` или одного `chunk_id`) и «Не проверяемые нормы».
- Экран аудита (`AuditPage`, `FindingsPanel`, `ReportExtras`): в карточке нарушения отображаются «В
  документе» (включая отдельную формулировку для `missing`) и «Норма», бейдж и фильтр «Оценка модели».
- Для положений документа отображается сопоставленное правило и выпадающий список ручной привязки к
  правилу через новый эндпоинт `PATCH /api/documents/{id}/statements/{statement_id}/link` (с
  пересчётом структурированного сравнения и обновлением нарушений в отчёте).

### 2026-11-18: этап 4 — сопоставление правил и положений документа

- Добавлен `audit_engine/matching.py` (`RuleMatcher`): кандидаты пар по косинусной близости эмбеддингов
  («предмет: текст» правила и положения, порог 0,6, до 5 кандидатов), один запрос к модели на 15 правил
  (схема `MATCHING_RESPONSE_SCHEMA`), сравнение структур кодом (`compare_structured`), вердикт модели для
  текстовых пар с пометкой `evaluation_mode = model`, «не указано» для обязательных условий без положения,
  «не проверено» и «неприменимо» для остальных. Вердикт модели не отменяет сравнение структур кодом.
- Обоснование и рекомендация из ответа сопоставления служат пояснением: отдельный запрос на пояснения в
  этом режиме не делается. Пары, непроверенные и неприменимые правила пишутся в `summary.matching`.
- Миграция `0012_stage4_finding_statement`: `audit_findings.statement_text` и `evaluation_mode`; поля
  отдаются в отчёте API.
- `LLMProvider.generate` принимает `response_schema`; эмбеддинги Google отправляются пакетами до 100
  текстов (раньше один запрос на текст).
- Настройки `[audit_matching]` в `models.toml`. Прежний режим сравнения по сущностям остаётся за
  `EDM_AUDIT_MATCHING=off` (в тестах включён по умолчанию, `tests/conftest.py`); его удаление — этап 6.
- Живой замер на корпусе этапа 0 (`backend/evaluation/results/20261118-1446-stage4-v2.md`):
  извлечение 20/20 (полнота 1,0), точность аудита 0,941, полнота 0,889, F1 0,914, чистые документы 5/5.
- Интерфейс (карточка с «в документе / норма», фильтр «оценка модели») — этап 5.

### 2026-11-18: завершён этап 3 — разбор документа на положения

- Добавлена таблица `document_statements` и поле `documents.statements_version` (миграция
  `0011_stage3_document_statements`). Каждое положение хранит предмет (`subject`), утверждение
  (`statement_text`), необязательную структуру (`constraint_json`), проверенную по тексту цитату
  (`source_quote`) и позиции (`start_char`, `end_char`); при расхождении структуры с текстом она
  сбрасывается, а положение остаётся текстовым.
- Реализован `ChunkedStatementExtractor` и запрос к модели `STATEMENT_EXTRACTION_SCHEMA` (один запрос
  на фрагмент документа). Положения сохраняются у документа с версией `statement_prompt_version` и
  переиспользуются при повторном аудите, а также отдаются через `GET /api/documents/{id}` и
  `/api/documents/{id}/statements`.
- В `rule_validation.py` вынесена общая нормализация единиц для правил и положений: перевод недель,
  месяцев и лет в дни, распознавание частоты («два раза в месяц», «15 и 30 числа каждого месяца») и
  числа месяца со сдвигом `month_offset`.
- На экране документа (`AuditPage`, `ReportExtras`) добавлен блок «Положения документа» (FR-2).

### 2026-11-18: завершён этап 2 — новая схема правила и извлечение

- Контракт извлечения и хранения правил переведён на `subject`, `constraint_text`, необязательные
  `constraint_json` (`value`, `frequency`, `day_of_month`) и `condition`; старые типы проверок удалены
  из домена, API и интерфейса. Миграция `0010_stage2_rule_contract` сбрасывает старые отчёты,
  нарушения, правила и результаты извлечения, оставляя НПА и документы (перед применением сделайте
  резервную копию `backend/data/`).
- Из схемы ответа модели убрано требование возвращать служебный `source_location` (место вычисляется
  кодом по позиции цитаты в структуре НПА), добавлен список `skipped_norms` для норм, не относящихся
  к документам (попадает в диагностику фрагмента).
- Проверка правил выполняется поштучно: если `constraint_json` некорректен или противоречит тексту
  нормы (число, оператор), структура сбрасывается, а правило остаётся текстовым.
- Реализованы частичная публикация и повторная обработка отдельных неудачных фрагментов
  (`POST /api/legal-acts/{id}/reprocess?only_failed=true` или `chunk_id=...`), а также повторная
  обработка без потерь: правила опознаются по акту, месту и цитате, ручные правила и изменённые
  человеком поля не перезаписываются.

### 2026-11-17: завершён этап структурного разбиения НПА

RAG переведён на `structure-v1`, поэтому API, индекс и JSON для ручной проверки используют один
детерминированный разбор. В план добавлены границы этапа, критерии готовности и ограничения PDF.
Старые индексы `paragraph-v1` нужно пересоздать командой `rag build`.

### 2026-11-16: просмотр структурных фрагментов НПА

- Добавлен CLI `python -m edm_auditor.legal_structure`, который разбирает TXT и PDF из
  `backend/data/legal-acts` и сохраняет в JSON исходный текст, дерево блоков, контекст и фрагменты
  с позициями. Служебные сведения, оглавление и PDF-колонтитулы помечаются как метаданные и не
  попадают в чанки для модели; исправлено распознавание дат как пунктов. Результат проверен на
  четырёх актах, подключение нового разбиения к остальным потребителям пока не завершено.

### 2026-11-13: набор для оценки качества и базовый замер

- Этап 0 плана [`10-feature-rules-audit-rework.md`](archive/10-feature-rules-audit-rework.md): в
  `backend/evaluation/corpus/` 4 синтетических НПА и 11 документов с разметкой норм и нарушений, команда
  `python -m edm_auditor.evaluation` проверяет разметку, прогоняет набор через API во временной базе с
  настоящими моделями и считает метрики. Описание в
  [`backend/evaluation/README.md`](../backend/evaluation/README.md).
- Базовый замер на `gemini-3.5-flash-lite`: правила для 15 из 20 норм, точность аудита 0,45, полнота 0,50;
  выводы записаны в плане. Прогон тратит около 50 запросов из 500 в день.

### 2026-11-13: модель Gemini 3.5 Flash-Lite

- Профили `llm` и `extractor` пресета `google-ai-studio` переведены с `gemini-3.1-flash-lite` на
  `gemini-3.5-flash-lite` с теми же лимитами бесплатного тарифа: 15 запросов в минуту, 500 в день. На новой
  модели извлечение правил из акта о дистанционной работе из набора оценки падает с `quote_not_found`,
  см. базовый замер в [`10-feature-rules-audit-rework.md`](archive/10-feature-rules-audit-rework.md).

### 2026-11-13: старые типы проверок удаляются в плане переработки

- По [`10-feature-rules-audit-rework.md`](archive/10-feature-rules-audit-rework.md) старые типы проверок не сохраняются:
  они удаляются вместе с извлечением сущностей и `requires_confirmation`. Отчёты, нарушения и правила
  удаляются миграцией, НПА и документы остаются и обрабатываются заново. Замер текущей версии нужно
  сделать до этого.

### 2026-11-13: разбиение НПА в плане переработки

- Этап 1 [`10-feature-rules-audit-rework.md`](archive/10-feature-rules-audit-rework.md) расписан подробно: склейка
  строк в абзацы, дерево статей и пунктов, упаковка целыми единицами, блок контекста вместо перекрытия и
  место нормы, вычисленное кодом. Исправлено описание текущего разбиения: оно идёт по строкам, а не по
  символам.

### 2026-11-13: план провайдера Claude Code

- Добавлен план [`CLAUDE_CODE_PROVIDER.md`](CLAUDE_CODE_PROVIDER.md): вызов моделей через `claude -p` с
  подпиской Claude, отдельный профиль для извлечения правил и фоновая обработка НПА. Флаги CLI нужно
  сверить с установленной версией перед реализацией.

### 2026-11-13: план переработки извлечения правил и аудита

- В ветке `feat/rules-audit-rework` начат план [`10-feature-rules-audit-rework.md`](archive/10-feature-rules-audit-rework.md):
  у правила есть предмет и ограничение текстом, а для числовых норм ещё и структура. Модель находит в
  документе факт; со структурой его сравнивает код, без неё ограничение оценивает модель с пометкой
  «оценка модели». План закрывает частоту выплат, день месяца, частичную публикацию правил и повторную
  обработку без потери правок.
- В план добавлен разбор документа на положения той же формы, что и правила: аудит сопоставляет правила
  НПА с положениями документа, а положения сохраняются у документа и закрывают часть FR-2.

### 2026-11-06: способы задания правил и работа с нарушениями в требованиях к диплому

- В [`DIPLOMA.md`](DIPLOMA.md) описаны три способа создания правил: автоматический, полуавтоматический и
  ручной. Полуавтоматический, создание правила моделью по выделенному фрагменту НПА, нужно реализовать в
  дипломе.
- Там же описана работа с нарушениями как с тикетами: отметка «решено», редактирование и три способа
  создания. Полуавтоматический способ подсказывает правила, которые фрагмент вероятнее всего нарушает.

### 2026-11-06: провайдеры моделей в README

- В разделе «Запуск» корневого `README.md` перечислены пресеты всех провайдеров со ссылкой на
  [`model-configuration.md`](model-configuration.md) и оговорка, что в Docker без доработок работает только
  `google-ai-studio`.

### 2026-11-06: скриншоты в README

- В `docs/screenshots/` добавлены восемь экранов: аудит, документы, настройка аудита, НПА, правила, правило и
  две части HTML-отчёта. В `README.md` каждый скриншот показан на всю ширину с подписью.

### 2026-11-06: документация приведена к завершённому курсовому

- Добавлен корневой [`README.md`](../README.md): назначение, возможности, запуск в Docker и без него, места для
  скриншотов в `docs/screenshots/`.
- План интерфейса перенесён в [`archive/09-feature-frontend.md`](archive/09-feature-frontend.md): все его ветки
  готовы. Ссылки на него обновлены. Туда же на диске перенесён `remove-copilot-from-history.md`; он
  по-прежнему не входит в Git, путь в `.gitignore` обновлён.
- `TASK.md`: стек интерфейса и развёртывание через Docker Compose. `DIPLOMA.md`: подсветка цитат правил в
  тексте НПА. `TODO.md`: проверка частоты выплат и срока «не позднее N числа» по примеру
  `legal_act_payments.txt`.
- Исправлены устаревшие места в остальных файлах `docs/` и README, см. ниже записи о Docker.

### 2026-11-06: запуск через Docker Compose

- `docker-compose.yml` в корне поднимает два сервиса. `backend` применяет миграции и запускает API не от root,
  данные лежат в томе `edm-data`. `frontend` собирает интерфейс, а nginx отдаёт его и передаёт `/api`, `/docs`
  и `/health` бэкенду, ожидая ответа модели до 15 минут. Ключи берутся из `backend/.env` и в образ не попадают.
- Проверено через Gemini на пустом томе: загрузка `legal_act_remote_work.txt` (3 правила), документ, аудит
  с двумя нарушениями и пояснениями на русском, выгрузка HTML, сохранение данных после перезапуска. Перенос
  рабочей базы проверен на отдельном томе.
- Рабочая база создана сервером без Alembic, и в ней нет `alembic_version`, поэтому при переносе в контейнер
  её нужно пометить версией. Команды описаны в [`docker.md`](docker.md), сам файл в `backend/data/` не
  меняется.
- В контейнере работает только пресет `google-ai-studio`: `lm-studio` и эмбеддинги `openrouter` обращаются к
  `localhost`, то есть к самому контейнеру.

### 2026-11-06: «Критичность» вместо «Важности»

- В интерфейсе и в выгруженном HTML-отчёте поле `severity` называется «Критичность», а уровни согласованы с
  ним: «Критическая», «Высокая», «Средняя», «Низкая». Это устоявшийся термин для нарушений, найденных при
  проверке. Коды уровней в API и базе не изменились.
- Термин заменён и в документации, кроме старых записей журнала.

### 2026-11-06: запрос одного правила и правил НПА

- `GET /api/rules/{id}` отдаёт одно правило, для удалённого `404 rule_not_found`. У `GET /api/rules` есть
  фильтр `legal_act_id`.
- Страница правила читает только своё правило, а не весь список. Карточка правила без нарушений на экране
  аудита запрашивает правило, когда её раскрывают; удалённое правило объясняется, как раньше.
- Страница НПА запрашивает только правила своего акта. Загрузка всего списка правил в интерфейсе больше не
  используется, и `api.rules.all` удалён.
- В клиенте API появилась проверка `hasErrorCode`.

### 2026-11-06: выгрузка отчёта в HTML (FR-4.4)

- `GET /api/reports/{id}/export?format=html&timezone=...` отдаёт отчёт одним HTML-файлом со стилями: сводка,
  текст документа с пронумерованной подсветкой, карточки нарушений с нормой и рекомендацией, правила без
  нарушений, отклонённые кандидаты и непроверенные правила. Файл открывается без сети, браузер может его
  распечатать или сохранить в PDF. Даты пишутся в часовом поясе браузера. Описание в
  [`backend/README.md`](../backend/README.md).
- Форматы подключаются в `backend/src/edm_auditor/report_export/`, а тексты файла лежат в отдельном словаре.
  PDF, DOCX с комментариями и язык отчёта перенесены в диплом, см. [`DIPLOMA.md`](DIPLOMA.md).
- В зависимости бэкенда добавлен `tzdata`, чтобы часовые пояса работали без системной базы, например в
  Docker. После обновления ветки нужен `pip install -e ".[test]"`.
- Интерфейс: кнопка «Скачать HTML» у выбора отчёта и право `reports.export`. Файл скачивается через клиент
  API, поэтому ошибка показывается как обычно, а будущая авторизация не потребует отдельной доработки.
- Проверено на копии базы: отчёты с двумя нарушениями и без нарушений.
- В `TASK.md` отмечены этап 5 и требования, закрытые веткой интерфейса: FR-1.1, FR-4.1–4.3, FR-5.1–5.2.

### 2026-11-06: управление НПА, правилами и типами документов

- Экран НПА: загрузка TXT с полями и типами через ту же область перетаскивания, что и у документов, поиск,
  страница НПА с изменением, диагностикой фрагментов и правилами акта. Повторная обработка и удаление только
  после предупреждения. При изменении НПА отправляются только изменённые поля.
- Экран правил: фильтры, включение и выключение, создание и изменение с параметрами по типу проверки,
  отдельная форма применимости с выбором модели. Ошибку параметров сервер объясняет рядом с формой.
- Экран типов документов: каталог с отключёнными типами, изменение, отключение и включение, решения по
  предложениям модели.
- Страницы НПА, правила, типов документов и настройки аудита разложены на две колонки и занимают всю ширину.
- Бэкенд: правило, все типы которого отключены, нельзя включить (`409 rule_document_types_inactive`). Иначе
  проверку при отключении типа можно было обойти: выключить правила, отключить тип и включить их снова.
- Отключённые типы подписаны в списках, а в форме применимости видны, чтобы с них можно было снять отметку.
  Переключатель правила блокируется, пока сервер не ответит и список не обновится: сервер пересобирает
  индекс перед ответом. Можно переключать несколько правил сразу, ошибки показываются по каждому правилу.
- Текст НПА в редакторе показывается по абзацу на строку, а при сохранении строки снова становятся абзацами.
  Неизменённый текст не отправляется, поэтому правила не помечаются устаревшими.
- Страница правила загружает весь список правил: у API нет запроса одного правила, задача в `TODO.md`.
- Через прокси на Gemini загружен `legal_act_payments.txt` на копии базы: 2 правила. Весь сценарий из
  `backend/examples/README.md` в браузере ещё не проходили.

### 2026-11-05: экран аудита в интерфейсе

- Добавлены список и загрузка документов, подтверждение типа, настройка и предпросмотр аудита, экран аудита:
  текст с подсветкой, список нарушений с фильтром, карточка с пояснением, нормой и рекомендацией, история
  отчётов, отклонённые кандидаты и использованный набор правил.
- Позиции нарушений переводятся из символов Python в UTF-16, поэтому эмодзи в тексте не сдвигают подсветку.
- Парсер соединяет абзацы через пустую строку, а у TXT абзацем становится каждая строка. Интерфейс показывает
  разрыв абзаца обычным переносом строки, текст и позиции нарушений не меняются.
- По кнопке показываются применённые правила без нарушений. Их подробности берутся из текущих правил: отчёт
  хранит только название и код. Фрагмент текста, подтверждающий выполнение правила, отчёт тоже не хранит: это
  перенесено в [`DIPLOMA.md`](DIPLOMA.md).
- Цитата нормы показывается одной строкой: она точно копирует НПА вместе с переносами строк посреди фразы.
- Документ в статусе `processing` проверяется каждые 5 секунд, а повторный запуск требует подтверждения.
- Бэкенд: фильтр `document_id` в `GET /api/reports` и сводка `latest_report` у документа.
- На Gemini проверено на копии базы: `remote_work_agreement.txt` дал 2 нарушения с верными позициями,
  `compliant_remote_work_agreement.txt` 0 нарушений. Внешний вид в браузере ещё не проверялся.

### 2026-11-05: основа интерфейса

- Создан `frontend/`: клиент API с разбором ошибок и `X-Total-Count`, макет и меню из списка маршрутов,
  `AuthProvider` и `<Can>` с локальной сессией со всеми правами, словарь текстов, цвета темы и важности через
  переменные CSS, общие компоненты. Типы API генерируются из OpenAPI командой `npm run api:types`.
- Даты API приходят без часового пояса, поэтому интерфейс читает их как UTC.
- Выбраны React Router 8 и TypeScript 5: `openapi-typescript` пока не поддерживает TypeScript 7.
- Интерфейс проверен вручную в браузере вместе с бэкендом.
- В `backend/README.md` выровнены таблицы, текст не менялся.

### 2026-11-05: план интерфейса и требования к диплому

- Добавлен [`09-feature-frontend.md`](archive/09-feature-frontend.md): экраны, ветки, подготовка к авторизации и ролям.
- Добавлен [`DIPLOMA.md`](DIPLOMA.md). В диплом перенесены также FR-6.1 и FR-6.2, `TASK.md` и `TODO.md` обновлены.
- Карточка замечания (FR-4.3) показывает только рекомендацию модели, документ пользователь исправляет сам.
  Готовый фрагмент для вставки перенесён в дипломный проект.
- Таблица прав по ролям будет определена в начале работы над дипломом.
- Решено: интерфейс только для компьютера, светлый, на русском. Тексты и цвета вынесены так, чтобы в дипломе
  добавить смену языка и темы. На защите проект запускается через Docker Compose, его добавим отдельной
  веткой после интерфейса.

### 2026-11-05: документация приведена в соответствие с кодом

- Файлы `feature-*.md` перенесены в `docs/archive/`, `debug.md` переименован в `DEBUG.md`,
  `remove-copilot-from-history.md` убран из Git и добавлен в `.gitignore`, файл остался на диске.
- `backend/README.md`, `backend/examples/README.md`, `DEBUG.md` и `model-configuration.md` переписаны по коду.
- В `TASK.md` указаны текущий стек, схема базы и статус требований. FR-2, FR-3.2 и FR-6.3 отмечены как
  перенесённые в дипломный проект. FR-6.1 и FR-6.2 пока не входят в план работ.
- Найдено, что `max_prompt_chars`, `max_response_tokens` и `max_rules_per_chunk` нигде не применяются,
  это записано в `model-configuration.md`. Код не менялся.

### 2026-11-05: API для фронта, запрет `semantic`, стабильная важность

- `GET /api/documents/{id}` отдаёт текст документа, а нарушения содержат `finding_key` и копию данных
  правила, акта и нормы. Миграция `0009_finding_snapshot` заполняет эти поля и для старых отчётов,
  насколько правила ещё существуют. **Нужно вручную выполнить `alembic upgrade head`.**
- Новые эндпоинты: `PATCH /api/rules/{id}`, `DELETE /api/documents/{id}`, `GET /api/reports/{id}`,
  `PATCH /api/document-types/{code}`. Списки отдают `X-Total-Count`, правила фильтруются по области.
- Модель и API больше не создают правила `semantic`: они всё равно не выполняются.
- Важность выбирается по заданным критериям, температура извлечения на Gemini равна 0. На трёх
  примерах НПА три запуска дали одинаковую важность. Прогон на настоящем Gemini прошёл на отдельной базе.
- Экспорт отчёта отложен до фронта. Ручные правки правил теряются при повторной обработке НПА.

### 2026-11-05: исправлены ошибки API

- Запрещено очищать `code`, `title` и `article_text` у НПА, код НПА теперь уникален на уровне API.
  Ограничения в базе нет: миграция упала бы на уже существующих повторах.
- После смены текста НПА статус `needs_reprocessing`, пока не выполнен `reprocess`.
- `POST /api/rules` проверяет параметры (`422 invalid_rule_parameters`), пустые файлы дают
  `400 empty_document`, `title` документа читается из формы.
- Файлы НПА не хранятся: текст лежит в базе. Старые файлы в `data/uploads` остались, их никто не читает.
- Все ошибки отдаются как `{"error": {"code", "message"}}`, без путей сервера.

### 2026-11-05: аудит не блокирует запись в базу

- Транзакция была открыта на все вызовы моделей, поэтому параллельная запись падала с `500`. Теперь
  статус сохраняется до вызовов, а отчёт после них. Статус `processing` виден во время аудита.

### 2026-11-05: подтверждение нарушений через LLM

- Правила срока и числа сравнивают все значения документа, поэтому модель теперь подтверждает каждое
  нарушение по норме и окружающему тексту. Новых запросов нет: вердикт приходит вместе с пояснением.
  Отклонённые кандидаты лежат в `summary.rejected_candidates`, а нет вердикта у кандидата: `503`.
- Ссылки на НПА формирует сервер, пояснения пишутся на языке документа, дата больше не принимается
  за срок. Исправлен пример `compliant_remote_work_agreement.txt`.
- Регрессионные тесты работают на сохранённых ответах Gemini. Новые отчёты получают поле
  `rejected_candidates`, старые остаются читаемыми.
- Семантический аудит и извлечение фактов перенесены в дипломный проект.

### 2026-11-05: удалены неиспользуемые примеры

- Удалены `examples/api_check.py` и `examples/audit_document.py`: их заменяют `examples/README.md` и
  `/docs`. `audit_document.py` не запускался с перехода на LLM-классификацию, а `api_check.py`
  загружал акт без правил, поэтому получал `409`.
- Удалены и `examples/contract.txt` с `examples/legal_act.txt`: их использовал только `api_check.py`.

### 2026-11-05: проверка API и новые задачи

- Проверка всех эндпоинтов и примеров на настоящем Gemini выявила ошибки. Они записаны в `TODO.md`.

### 2026-11-05: удалён тестовый интерфейс

- Удалены `api/web.py` и маршрут `GET /`: интерфейс будет на отдельном фронтенде. До него API
  проверяется через `/docs`. Старый интерфейс остаётся в истории Git как образец сценариев.

### 2026-11-05: загрузка НПА не блокирует сервер

- Извлечение правил и перестроение индекса при загрузке НПА вынесены в пул потоков. Это один долгий
  запрос без прогресса, поэтому фронту нужен индикатор загрузки.

### 2026-11-05: таймаут и отдельные ошибки моделей

- Google-клиент получает `request_timeout_seconds` из профиля.
- Лимит запросов к модели теперь даёт `429 model_rate_limited`, таймаут `504 model_timeout`, вместо
  общего `503`. Извлечение правил останавливается на первой такой ошибке и не тратит лимит.

### 2026-11-05: новый план работ

- Удалён `roadmap.md`: он дублировал `TODO.md` и `DEVLOG.md` и устарел.
- `TODO.md` переписан: прежний разбор ошибок аудита устарел, его проблемы уже исправлены. Теперь там
  план: доработка бэкенда, обновление документации, фронтенд.
- Авторизация и роли перенесены в дипломный проект.

### 2026-11-05: `AGENTS.md` убран из Git

- Файл уже был в `.gitignore`, но отслеживался. Теперь он только локальный и остаётся в истории.

### 2026-11-05: типы через LLM и полные запросы к моделям

- Тип документа определяет только LLM по каталогу, признаки и `classifier_profile` удалены. При
  сбое модели документ сохраняется как `pending`, а аудит отвечает `503`, пока тип не получен.
- Типы получает каждое правило при извлечении, модель может объявить его универсальным. Ответ ниже
  порога 0.7 не применяется автоматически: правило `unknown`, документ `needs_review`.
- Новые типы модель только предлагает: `/api/document-type-suggestions` и блок в интерфейсе.
- Сущности извлекаются из всего документа частями, предел `entity_max_chunks` даёт `413`. Все
  нарушения объясняются пакетами; `max_tokens` экстрактора Google поднят до 8192.
- Нужно: миграция `0008_llm_classification` (см. выше). Правила из старых НПА сохраняют типы с
  источником `migration`; новые типы они получат после `reprocess`. Он пересоздаёт правила, поэтому
  нарушения в старых отчётах теряют `rule_id`. См. [`model-configuration.md`](model-configuration.md).

### 2026-11-05: журнал перенесён в `docs/`

- `DEVLOG.md` перенесён из корня в `docs/`, ссылка в `AGENTS.md` обновлена.

### 2026-11-05: журнал разработки и новая локальная база

- Добавлены `DEVLOG.md` и требование вести его в `AGENTS.md`.
- Локальная база пересоздана вместо миграции: в ней был только один пример НПА.

### 2026-11-04: этап 2, выбор применимых правил

- Добавлены каталог типов, классификатор, области применимости правил, resolver, предпросмотр и
  настройка аудита в интерфейсе; конфигурация выбора сохраняется в отчёте. См.
  [`archive/08-feature-audit-configuration-stage-2.md`](archive/08-feature-audit-configuration-stage-2.md).
- Поле правила `document_type` заменено на `applicability_scope` и связь `document_types`. Старые
  базы обновляются миграцией, см. [`DEBUG.md`](DEBUG.md).
- Исправлена цепочка миграций, падавшая на пустой базе; API-тесты больше не трогают настоящую базу.

### 2026-11-04: отказ от заглушек моделей

- Удалены заглушки, пресет `offline` и режимы без LLM. Без `EDM_MODEL_PRESET` API не запускается.
- Исправлены повторные запросы к Google при ошибках 429, 500 и 503: раньше они не срабатывали.
