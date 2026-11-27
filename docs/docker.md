# Запуск через Docker Compose

Так система запускается на защите и при локальной работе с PostgreSQL: одна команда поднимает базу
данных PostgreSQL с `pgvector`, многопроцессный бэкенд и интерфейс. Для разработки без Docker (или с
одной БД в Docker) см. [`backend/README.md`](../backend/README.md) и
[`frontend/README.md`](../frontend/README.md).

## Состав

| Сервис     | Образ                                           | Что делает                                                                                  |
|------------|-------------------------------------------------|---------------------------------------------------------------------------------------------|
| `postgres` | `pgvector/pgvector:pg17`                        | PostgreSQL 17 + `pgvector` (основная БД, очередь задач и индекс RAG, `127.0.0.1:5432`)      |
| `backend`  | [`backend/Dockerfile`](../backend/Dockerfile)   | Применяет миграции Alembic и запускает API (`uvicorn --workers 2`, `EDM_JOB_EXECUTION_MODE=worker`) |
| `worker`   | [`backend/Dockerfile`](../backend/Dockerfile)   | Фоновый обработчик `python -m edm_auditor.jobs.worker` для извлечения правил НПА и аудитов  |
| `frontend` | [`frontend/Dockerfile`](../frontend/Dockerfile) | Nginx отдаёт интерфейс, проксирует `/api` и SSE-поток `/api/jobs/*/events` без буферизации  |

База данных и векторный индекс хранятся в томе `edm-pgdata`, а загруженные файлы (`uploads/`) и
журнал `debug.log` — в томе `edm-data`; оба тома сохраняются между перезапусками. Сервер API в
контейнере работает не от root.

## Запуск

Нужны Docker и Docker Compose v2. Файл `backend/.env` с пресетом модели, ключом API и параметрами
первого супер-администратора (`EDM_INITIAL_ADMIN_USERNAME`, `EDM_INITIAL_ADMIN_EMAIL`,
`EDM_INITIAL_ADMIN_PASSWORD`) обязателен: `cp backend/.env.example backend/.env` и заполнить его. В
образ он не попадает, Compose передаёт переменные при запуске, а `EDM_DATABASE_URL` автоматически
направляет `backend` на сервис `postgres`.

Если `EDM_INITIAL_ADMIN_*` не заданы, первого `super-admin` можно создать вручную после запуска:

```bash
docker compose exec backend python -m edm_auditor.auth.cli create-super-admin \
  --username admin --email admin@example.com --password "change-me-strong-password"
```

```bash
docker compose up --build -d
```

Интерфейс открывается на <http://localhost:8088> (вход на `/login`), документация API на
<http://localhost:8088/docs> (отключается через `EDM_EXPOSE_DOCS=false`). Параметры Compose
переопределяются переменными окружения:

- `EDM_PORT=9000 docker compose up --build -d` — внешний порт веб-интерфейса;
- `EDM_PG_PORT=5433` — локальный порт PostgreSQL на `127.0.0.1` (по умолчанию `5432`);
- `EDM_WORKERS=4` — количество воркеров Uvicorn (по умолчанию `2`);
- `EDM_WORKER_CONCURRENCY=2` — число параллельных потоков фонового обработчика `worker` (по умолчанию `1`);
- `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD` — реквизиты PostgreSQL.

При публикации за HTTPS-прокси задайте в `backend/.env`:

- `EDM_AUTH_COOKIE_SECURE=true` — флаг `Secure` на сессионной cookie;
- `EDM_TRUSTED_ORIGINS=https://your-domain.example` — доверенные источники для проверки `Origin`;
- `EDM_EXPOSE_DOCS=false` — скрыть Swagger UI / OpenAPI.

| Команда                          | Что делает                                          |
|----------------------------------|-----------------------------------------------------|
| `docker compose ps`              | Состояние сервисов; `postgres` и `backend` `healthy`|
| `docker compose up -d postgres`  | Запустить только PostgreSQL для локального `uvicorn`|
| `docker compose logs -f backend` | Журнал бэкенда                                      |
| `docker compose down`            | Остановить; данные в томах сохраняются              |
| `docker compose down -v`         | Остановить и **удалить все данные и БД**            |
| `docker compose up --build -d`   | Пересобрать после изменения кода                    |

Загрузка НПА и аудит ждут модель, поэтому nginx ждёт ответа бэкенда до 15 минут. Размер загружаемого
файла ограничен 25 МиБ в nginx и 20 МиБ в API.

## Перенос данных из SQLite в PostgreSQL

Если ранее данные хранились в локальной SQLite (`backend/data/edm_auditor.sqlite3` и
`backend/data/rag-index.sqlite3`), их можно перенести в запущенный PostgreSQL одной командой (после
применения миграций на обеих базах):

```bash
docker compose up -d
# Скопировать загруженные файлы документов в том бэкенда (если есть):
docker compose cp backend/data/uploads/. backend:/app/data/uploads/
docker compose run --rm --no-deps -u root backend chown -R edm:edm /app/data

# Перенести таблицы и (опционально) векторный индекс в PostgreSQL:
cd backend
source .venv/bin/activate
python -m edm_auditor.database.migrate_sqlite_to_pg \
  --source sqlite:///data/edm_auditor.sqlite3 \
  --target postgresql+psycopg://edm:edm@127.0.0.1:5432/edm_auditor \
  --rag-source data/rag-index.sqlite3 \
  --truncate
```

Утилита копирует все таблицы в порядке внешних ключей, конвертирует типы (`JSONB`, `TIMESTAMPTZ`,
`Boolean`), синхронизирует последовательности `SERIAL`/`IDENTITY` (`setval`) и переносит векторы в
`rag_vectors` с перестроением HNSW-индекса `pgvector`. Файлы в `backend/data/` при переносе не
меняются.

## Ограничения

- **Только пресет `google-ai-studio`.** Пресеты `lm-studio` и `openrouter` обращаются к локальному
  серверу моделей `localhost:1234`: у `openrouter` так получаются эмбеддинги. Внутри контейнера
  `localhost` означает сам контейнер. Чтобы обращаться к серверу на компьютере, нужны свой файл
  моделей с адресом `http://host.docker.internal:1234/v1`, подключённый в контейнер и указанный в
  `EDM_MODEL_CONFIG`, и строка `extra_hosts: ["host.docker.internal:host-gateway"]` у сервиса
  `backend`. Такой запуск не проверялся.
- **HTTPS для продакшена.** Контейнер `frontend` слушает HTTP (`:80`). При доступе из внешней сети
  ставьте перед ним TLS-прокси и включайте `EDM_AUTH_COOKIE_SECURE=true` и `EDM_EXPOSE_DOCS=false`.
