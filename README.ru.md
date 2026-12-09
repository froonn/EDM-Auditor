# EDM-Auditor

[![CI](https://github.com/froonn/EDM-Auditor/actions/workflows/ci.yml/badge.svg?branch=master)](https://github.com/froonn/EDM-Auditor/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB.svg)](backend/pyproject.toml)

[English](README.md) | **Русский**

**EDM-Auditor** — автономная веб-платформа для автоматизированного аудита электронных документов на соответствие нормативно-правовым актам Республики Беларусь. Пользователь загружает НПА, языковая модель извлекает структурированные проверяемые правила с дословными цитатами норм, а гибридный движок (`PostgreSQL 17` + `pgvector` HNSW + детерминированные проверки в коде + оценка LLM) проверяет документы (`TXT`, `DOCX`, `PDF`), подсвечивая нарушения прямо в исходном тексте вместе с нормой, пояснением модели, рекомендацией по исправлению, резолюциями аудитора и выгрузкой автономного HTML-отчёта.

![Экран аудита EDM-Auditor](docs/screenshots/audit.png)

> **Примечание:** результат аудита является автоматической технической проверкой и не заменяет юридическую экспертизу.

## Основные возможности

- **Загрузка и классификация документов:** загрузка файлов `TXT`, `DOCX` и `PDF` с текстовым слоем перетаскиванием (до `20 МиБ`). LLM определяет тип документа по управляемому каталогу; неуверенные классификации (`< 0.7`) и предложения новых типов отправляются на подтверждение человеку.
- **Извлечение правил из НПА и точечный дозапуск:** структурная разбивка НПА на фрагменты (`4 000` символов) и извлечение правил с дословной цитатой нормы, предметом (`subject`), текстом ограничения (`constraint_text`), необязательным условием (`condition`), структурированными параметрами (`value`, `frequency`, `day_of_month`), критичностью и применимыми типами документов. Удачные фрагменты публикуются инкрементально, а сбойные переобрабатываются отдельно без потери ручных правок.
- **Гибридный движок аудита и RAG (`pgvector`):** однократный разбор документа на положения (`document_statements`) с точными символьными смещениями и сопоставление с правилами по косинусному сходству (HNSW-индекс `pgvector`). Структурированные ограничения проверяются детерминированно в коде, текстовые оценивает модель, отсутствующие обязательные условия помечаются «не указано», поддерживаются резолюции аудитора и ручное исправление привязки положения к правилу.
- **Авторизация и групповой RBAC:** серверные `HttpOnly` cookie-сессии (`user_sessions`), хэширование паролей Argon2id, Linux-подобные группы (`super-admin`, `admin`, `auditor`, `lawyer`, `employee` и автоматические личные группы), потолок прав, изоляция документов от IDOR (`404`), принудительная смена временного пароля и журнал безопасности (`auth_audit_log`).
- **Персистентная очередь задач и живой прогресс-бар (SSE):** очередь на PostgreSQL (`background_jobs` с `SELECT ... FOR UPDATE SKIP LOCKED`), heartbeat-продление аренды и автовосстановление зависших задач, отдельный контейнер `worker` в Docker (или встроенный поток локально), стриминг прогресса по SSE (`/api/jobs/{id}/events`) с кооперативной отменой и межпроцессный ограничитель скорости обращений к LLM (`ProviderRateLimiter`) с ретраями `429`/`503`.
- **Автономные HTML-отчёты:** генерация одного самодостаточного HTML-файла со сводкой аудита, пронумерованной подсветкой в тексте документа, карточками нарушений и выполненными правилами — открывается без сети, печатается и сохраняется в PDF из любого браузера.

## Обзор интерфейса

### Список документов и сводка аудита
Загрузка документов `TXT`, `DOCX` и `PDF` перетаскиванием и просмотр итогов последнего аудита по уровням критичности.

![Список документов](docs/screenshots/documents.png)

### Страница НПА и извлечённые правила
Просмотр полного текста загруженного нормативного акта рядом со списком извлечённых правил, дозапуск сбойных фрагментов и правка правил.

![Страница НПА и извлечённые правила](docs/screenshots/legal-act.png)

### Каталог правил и редактор правила
Фильтрация активных правил по НПА, критичности и типам документов, включение и отключение правил, редактирование структурированных параметров, цитат норм и применимости.

![Каталог правил](docs/screenshots/rules.png)

![Редактор правила](docs/screenshots/rule-edit.png)

### Автономный HTML-отчёт
Выгрузка одного офлайн-файла со сводкой аудита, текстом документа с пронумерованной подсветкой, карточками нарушений и списком пройденных правил.

![HTML-отчёт: сводка и текст с подсветкой](docs/screenshots/report-html-summary.png)

![HTML-отчёт: карточки нарушений и пройденные правила](docs/screenshots/report-html-findings.png)

## Архитектура

```mermaid
flowchart LR
    UI["Web UI<br/>(React 19 + Vite + Nginx)"] <-->|REST + SSE| API["FastAPI Backend<br/>(Uvicorn + RBAC)"]
    API --> PARSER["Парсеры документов<br/>(TXT / DOCX / PDF)"]
    API <--> DB[("PostgreSQL 17 + pgvector<br/>(24 таблицы, HNSW, SKIP LOCKED)")]
    DB <-->|Захват задач + Heartbeat| WORKER["Фоновый воркер<br/>(edm_auditor.jobs.worker)"]
    WORKER --> EXTRACT["Извлечение правил и положений"]
    WORKER --> AUDIT["Гибридный движок аудита<br/>(Код + RAG + LLM)"]
    EXTRACT <-->|Rate-Limited API| LLM["Провайдеры LLM и эмбеддингов<br/>(Gemini / OpenRouter / LM Studio)"]
    AUDIT <-->|Rate-Limited API| LLM
    API --> REPORT["Экспорт автономного HTML"]
```

Провайдеры моделей задаются пресетами в [`backend/config/models.toml`](backend/config/models.toml). Основной пресет `google-ai-studio` использует Google Gemini (`gemini-3.5-flash-lite` + `gemini-embedding-2`) и работает с бесплатным ключом Google AI Studio; также доступны пресеты `openrouter` и `lm-studio` (подробнее в [`docs/model-configuration.md`](docs/model-configuration.md)).

## Технологический стек

| Слой | Технологии |
| --- | --- |
| **Backend** | Python 3.11+ (`3.13` в Docker и CI), FastAPI, Uvicorn, SQLAlchemy 2, Alembic (15 миграций), Pydantic v2, Argon2id (`argon2-cffi`), `python-docx`, `pypdf` |
| **БД и векторный поиск** | PostgreSQL 17, `pgvector` (косинусный индекс HNSW), `psycopg` v3, SQLite (быстрые изолированные юнит-тесты) |
| **LLM и эмбеддинги** | Google Gemini (`google-genai`), OpenRouter, LM Studio (любой OpenAI-совместимый API) |
| **Frontend** | React 19, TypeScript 5.9, Vite 8, Tailwind CSS v4, TanStack Query v5, React Router v8, Radix UI, Vitest 5 |
| **Инфраструктура и CI** | Docker Compose (`postgres`, `backend`, `worker`, `frontend`/Nginx), GitHub Actions (backend, frontend, Docker Buildx) |

## Инженерные гарантии

1. **Сначала детерминированная проверка, затем LLM:** правила со структурированными параметрами (числовые пороги, частота выплат, срок «не позднее N числа») вычисляются детерминированно в Python; языковая модель подключается для текстовых ограничений и объяснений нарушений.
2. **Устойчивое инкрементальное извлечение:** крупные НПА обрабатываются по чанкам с поштучной валидацией правил; валидные фрагменты публикуются сразу, несогласованная структура безопасно деградирует в текстовое правило, а сбойные чанки можно перезапустить без потери ручных правок.
3. **Отказоустойчивая фоновая очередь:** воркеры атомарно захватывают задачи через `SELECT ... FOR UPDATE SKIP LOCKED`, продлевают аренду по heartbeat и автоматически возвращают зависшие задачи, а `ProviderRateLimiter` соблюдает межпроцессные квоты RPM и заголовки `Retry-After`.
4. **Эшелонированный контроль доступа:** серверные `HttpOnly`-сессии, Argon2id, потолок прав при управлении группами, выборка документов с привязкой к владельцу (`404` при попытке IDOR), отключаемое логирование тел запросов и журнал событий безопасности (`auth_audit_log`).
5. **Безопасный отказ и переносимые отчёты:** при сбое LLM в ходе аудита сервер возвращает `503` и не сохраняет неполный отчёт; завершённые отчёты выгружаются в автономный HTML-файл с точными подсветками в тексте документа.

## Быстрый старт

### Вариант A: Docker Compose (рекомендуется)

Требуются Docker с Docker Compose v2 и настройки провайдера в `backend/.env`:

| Пресет | Провайдер | Что нужно |
| --- | --- | --- |
| `google-ai-studio` | Google Gemini (подходит бесплатный ключ) | `GEMINI_API_KEY` |
| `openrouter` | OpenRouter и локальный сервер эмбеддингов | `OPENROUTER_API_KEY` и локальный сервер моделей |
| `lm-studio` | Локальные модели в LM Studio | Запущенный сервер LM Studio |

```bash
git clone https://github.com/froonn/EDM-Auditor.git
cd EDM-Auditor

cp backend/.env.example backend/.env
# Укажите EDM_MODEL_PRESET=google-ai-studio и GEMINI_API_KEY в backend/.env
# При желании задайте EDM_INITIAL_ADMIN_USERNAME / EMAIL / PASSWORD для стартового super-admin

docker compose up --build -d
```

Веб-интерфейс откроется на <http://localhost:8088>, документация API — на <http://localhost:8088/docs>. База PostgreSQL (`edm-pgdata`) и загруженные файлы (`edm-data`) сохраняются в томах Docker между перезапусками. Остановка стека: `docker compose down`.

> **Примечание:** в Docker без дополнительных настроек работает `google-ai-studio`; пресеты `lm-studio` и `openrouter` обращаются к локальному серверу эмбеддингов на `localhost` (обходные варианты описаны в [`docs/docker.md`](docs/docker.md#ограничения)). При локальном запуске без Docker подходят все пресеты.

### Вариант B: Локальная разработка (без Docker)

**Требования:** Python `3.11+` (рекомендуется `3.13`) и Node.js `22.22+`.

```bash
# 1. API-сервер (встроенный фоновый поток включён по умолчанию)
cd backend
python3 -m venv .venv && source .venv/bin/activate
python -m pip install -e ".[test]"
cp .env.example .env    # задайте пресет, ключ API и EDM_DATABASE_URL (PostgreSQL или SQLite)
alembic upgrade head
uvicorn edm_auditor.api.app:create_app --factory --reload
```

```bash
# 2. Dev-сервер фронтенда (проксирует /api на http://127.0.0.1:8000)
cd frontend
npm install
npm run dev             # http://localhost:5173
```

### Первый аудит

В [`backend/evaluation/corpus/`](backend/evaluation/corpus/) лежат синтетические НПА (`acts/`) и примеры документов (`documents/` — с нарушениями и без):

1. На странице **НПА** загрузите `acts/remote_work.txt` и проверьте извлечённые правила.
2. На странице **Документы** загрузите `documents/remote_violating.txt`.
3. Запустите аудит — система обнаружит нарушения срока уведомления, размера компенсации за интернет и отсутствие режима работы.
4. Нажмите **Скачать HTML**, чтобы получить автономный отчёт.

> На бесплатном тарифе Gemini (15 запросов в минуту) встроенный межпроцессный ограничитель скорости (`requests_per_minute = 14`) автоматически распределяет запросы в фоне.

## Конфигурация

Основные параметры задаются в `backend/.env` (полный список в [`backend/.env.example`](backend/.env.example), [`backend/README.md`](backend/README.md#configuration) и [`docs/model-configuration.md`](docs/model-configuration.md)):

| Переменная | По умолчанию | Описание |
| --- | --- | --- |
| `EDM_MODEL_PRESET` | `google-ai-studio` | Активный пресет моделей из `backend/config/models.toml` |
| `GEMINI_API_KEY` | — | API-ключ для пресета `google-ai-studio` |
| `OPENROUTER_API_KEY` | — | API-ключ для пресета `openrouter` |
| `EDM_DATABASE_URL` | `sqlite:///data/edm_auditor.sqlite3` | URL БД SQLAlchemy (в Docker Compose задаётся PostgreSQL 17 `postgresql+psycopg://...`) |
| `EDM_JOB_EXECUTION_MODE` | `embedded` (`worker` в Docker) | Режим выполнения фоновых задач: `embedded`, `worker` или `inline` |
| `EDM_MAX_UPLOAD_BYTES` | `20971520` (`20 МиБ`) | Максимальный размер загружаемого документа в байтах |
| `EDM_AUTH_COOKIE_SECURE` | `false` | Установите `true` за HTTPS, чтобы cookie сессии получала флаг `Secure` |
| `EDM_INITIAL_ADMIN_*` | — | Опциональные `USERNAME` / `EMAIL` / `PASSWORD` для идемпотентного создания стартового `super-admin` |
| `EDM_PORT` | `8088` | Внешний HTTP-порт сервиса `frontend` в Docker Compose |

## Тесты и проверки

Тестам не нужны доступ в сеть, API-ключи и внешние языковые модели:

```bash
# Юнит- и API-тесты бэкенда на SQLite (416 тестов; 4 PostgreSQL-теста пропускаются без URL)
cd backend && pytest -q

# Полный прогон бэкенда с интеграционными тестами PostgreSQL 17 + pgvector + SKIP LOCKED (420 тестов)
cd backend && EDM_TEST_DATABASE_URL="postgresql+psycopg://edm:edm@127.0.0.1:5432/edm_auditor_test" pytest -q

# Проверка типов, юнит-тесты (136 тестов Vitest) и продакшн-сборка фронтенда
cd frontend && npm run typecheck && npm test && npm run build
```

В GitHub Actions ([`.github/workflows/ci.yml`](.github/workflows/ci.yml)) на каждый push и pull request запускаются три параллельных джоба:
- **`backend`** — Python 3.13, сервис-контейнер `pgvector/pgvector:pg17`, `alembic upgrade head` и все тесты `pytest`;
- **`frontend`** — Node.js 22, `npm ci`, `npm run typecheck`, `npm test` и `npm run build`;
- **`docker`** — валидация `docker compose config -q` и сборка образов `backend` и `frontend` через Docker Buildx.

## Структура проекта

```text
EDM-Auditor/
├── backend/
│   ├── src/edm_auditor/
│   │   ├── api/              # Маршруты FastAPI, схемы, middleware auth/CSRF, SSE-эндпоинты
│   │   ├── audit_engine/     # Гибридный оркестратор аудита, кодовые и LLM-оценщики
│   │   ├── applicability/    # Применимость к типам документов и режимы выбора правил
│   │   ├── auth/             # Argon2id, сессии, групповой RBAC, журнал безопасности
│   │   ├── classification/   # LLM-классификатор документов и предложения новых типов
│   │   ├── database/         # ORM SQLAlchemy 2 (24 таблицы), TypeDecorator для PostgreSQL/SQLite
│   │   ├── document_parser/  # Парсеры TXT, DOCX, PDF с точным отслеживанием смещений
│   │   ├── jobs/             # Очередь PostgreSQL SKIP LOCKED, воркер, heartbeat, rate limiter
│   │   ├── rag/              # Векторный индекс pgvector HNSW / SQLite и семантический поиск
│   │   ├── report_export/    # Генератор автономного HTML-отчёта
│   │   └── evaluation/       # Оценка качества на размеченном корпусе
│   ├── config/models.toml    # Профили LLM/эмбеддингов, пресеты, чанкинг и лимиты RPM
│   ├── migrations/           # 15 миграций Alembic (0001–0015_background_jobs)
│   ├── evaluation/corpus/    # Синтетические НПА, тестовые документы и эталонная разметка
│   └── tests/                # 420 тестов pytest (юнит-, API- и интеграционные тесты PostgreSQL 17)
├── frontend/
│   ├── src/                  # SPA на React 19 + TypeScript, TanStack Query, Tailwind CSS v4 (136 тестов Vitest)
│   └── docker/               # Конфигурация Nginx reverse-proxy для продакшн-контейнера
├── docs/                     # Схема БД, ТЗ, гайды по Docker и моделям, скриншоты, журнал разработки
├── .github/workflows/ci.yml  # Пайплайн GitHub Actions CI
└── docker-compose.yml        # Стек из 4 сервисов (postgres, backend, worker, frontend)
```

## Ограничения

- **Крупные НПА на бесплатных тарифах LLM:** обработка очень больших актов (например, всего Трудового кодекса) занимает больше времени из-за квот RPM/RPD, но фоновая обработка по чанкам и точечный дозапуск сбойных фрагментов позволяют довести загрузку до конца.
- **Точность текстовых правил:** текстовые (неструктурированные) требования оценивает модель; на размеченном наборе точность и полнота по таким правилам составили `0.83`. Открытые улучшения ведутся в [`docs/TODO.md`](docs/TODO.md).
- **Планируемые расширения:** семантический аудит, извлечение фактов, конструктор документов, ЭЦП и выгрузка в PDF и DOCX с комментариями описаны в плане дипломного этапа ([`docs/DIPLOMA.md`](docs/DIPLOMA.md)).

## Документация и лицензия

- [English documentation (README.md)](README.md)
- [Архитектура бэкенда и справочник API (EN)](backend/README.md)
- [Архитектура фронтенда и соглашения (EN)](frontend/README.md)
- [Корпус оценки качества и метрики (EN)](backend/evaluation/README.md)
- [Схема БД — 24 таблицы и ER-диаграммы](docs/DATABASE.md)
- [Запуск в Docker и перенос данных](docs/docker.md)
- [Настройка моделей, пресетов и лимитов](docs/model-configuration.md)
- [Отладка и работа с API через `curl`](docs/DEBUG.md)
- [Техническое задание и статус требований](docs/TASK.md)
- [Журнал разработки](docs/DEVLOG.md)
- [Открытые задачи](docs/TODO.md) и [План дипломного этапа](docs/DIPLOMA.md)
- Распространяется под лицензией [MIT](LICENSE).
