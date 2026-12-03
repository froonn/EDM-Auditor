# Схема базы данных EDM-Auditor

Актуальный справочник всех **24 таблиц** БД на ревизии Alembic **`0015_background_jobs`**.
Исходное определение ORM-моделей: [
`backend/src/edm_auditor/database/models.py`](../backend/src/edm_auditor/database/models.py),
миграции: [`backend/migrations/versions/`](../backend/migrations/versions/).

---
## 1. СУБД и диалектные типы

Основная СУБД — **PostgreSQL 17** с расширением **`pgvector`** (драйвер `psycopg` v3,
`postgresql+psycopg://`); для быстрых изолированных юнит-тестов поддерживается **SQLite**
(`PRAGMA foreign_keys=ON`). Для совместимости обоих диалектов используются три `TypeDecorator`:

| ORM-тип        | Тип в PostgreSQL      | Тип в SQLite                       | Особенности                                                                           |
|----------------|-----------------------|------------------------------------|---------------------------------------------------------------------------------------|
| `UtcDateTime`  | `TIMESTAMPTZ`         | `DATETIME`                         | Всегда хранит и возвращает timezone-aware UTC (`datetime.now(UTC)`)                   |
| `JsonText`     | `JSONB`               | `TEXT` + `CHECK (json_valid(...))` | В Python-слое работает как JSON-строка; в PostgreSQL валидируется нативно как `JSONB` |
| `VectorColumn` | `vector` (`pgvector`) | `TEXT` (JSON-массив)               | Без жёсткой размерности в DDL (свободное переключение 768 ↔ 3072)                     |

---

## 2. ER-диаграммы

### 2.1. Пользователи, групповой RBAC и фоновые задачи

```mermaid
erDiagram
    users ||--o| groups: "personal_group (owner_user_id)"
    users }o--o{ groups: "user_groups"
    groups ||--o{ group_permissions: "permissions"
    users ||--o{ user_sessions: "sessions"
    users ||--o{ auth_audit_log: "actor_user_id"
    users ||--o{ background_jobs: "created_by_user_id"
    users ||--o{ background_jobs: "target_owner_user_id"
```

### 2.2. Типы документов, НПА, правила, аудит и RAG

```mermaid
erDiagram
    users ||--o{ documents: "owner (user_id)"
    documents ||--o{ document_paragraphs: "paragraphs"
    documents ||--o{ document_statements: "statements"
    documents ||--o{ audit_reports: "reports"
    documents }o--o{ document_types: "document_confirmed_types"
    audit_reports ||--o{ audit_findings: "findings"
    audit_reports ||--o{ audit_resolutions: "resolutions"
    users ||--o{ audit_resolutions: "author_id"
    legal_acts }o--o{ document_types: "legal_act_document_types"
    legal_acts ||--o{ audit_rules: "rules"
    legal_acts ||--o{ rule_extraction_results: "extraction_results"
    legal_acts ||--o{ audit_findings: "legal_act_id"
    legal_acts ||--o{ rag_vectors: "legal_act_id"
    audit_rules }o--o{ document_types: "rule_document_types"
    audit_rules ||--o{ audit_findings: "rule_id"
    audit_rules ||--o{ rag_vectors: "rule_id"
    documents ||--o{ document_type_suggestions: "document_id"
    legal_acts ||--o{ document_type_suggestions: "legal_act_id"
```

---

## 3. Описание таблиц по доменам

### 3.1. Пользователи, сессии и групповой RBAC (FR-6.3)

Права в системе назначаются **только через группы** (по принципу групп Linux): у каждого
пользователя автоматически есть личная группа (`kind = 'personal'`), плюс он может состоять в
любом числе кастомных групп (`kind = 'custom'`). Итоговый набор прав — объединение прав всех его
групп.

#### `users`

Учётные записи пользователей.

| Колонка                | Тип           | Null | По умолчанию / Связи | Назначение                                  |
|------------------------|---------------|------|----------------------|---------------------------------------------|
| `id`                   | `Integer`     | нет  | PK                   | Идентификатор пользователя                  |
| `username`             | `String(100)` | нет  | `UNIQUE`             | Логин (не меняется после создания)          |
| `email`                | `String(255)` | нет  | `UNIQUE`             | Электронная почта                           |
| `full_name`            | `String(255)` | нет  | `""`                 | ФИО / отображаемое имя                      |
| `hashed_password`      | `String(255)` | нет  | —                    | Хэш пароля Argon2id                         |
| `is_active`            | `Boolean`     | нет  | `true`               | Активность учётной записи                   |
| `is_super_admin`       | `Boolean`     | нет  | `false`              | Признак единственного супер-администратора  |
| `must_change_password` | `Boolean`     | нет  | `false`              | Требуется смена временного пароля при входе |
| `created_at`           | `UtcDateTime` | нет  | `utc_now`            | Дата создания                               |
| `updated_at`           | `UtcDateTime` | нет  | `utc_now`            | Дата обновления                             |
| `last_login_at`        | `UtcDateTime` | да   | `NULL`               | Время последнего успешного входа            |

- **Частичный уникальный индекс `uq_users_single_super_admin`**: `UNIQUE (is_super_admin) WHERE is_super_admin = true` —
  гарантирует на уровне СУБД существование не более одного `super-admin`.

#### `groups`

Группы прав (`system`, `custom`, `personal`).

| Колонка         | Тип           | Null | По умолчанию / Связи                            | Назначение                                                                                     |
|-----------------|---------------|------|-------------------------------------------------|------------------------------------------------------------------------------------------------|
| `id`            | `Integer`     | нет  | PK                                              | Идентификатор группы                                                                           |
| `name`          | `String(100)` | нет  | —                                               | Имя группы (`super-admin`, `employee`, `auditor`, `lawyer`, `admin`, или логин для `personal`) |
| `kind`          | `String(20)`  | нет  | `'custom'`                                      | Вид: `'system'`, `'custom'`, `'personal'`                                                      |
| `description`   | `Text`        | нет  | `""`                                            | Описание назначения группы                                                                     |
| `owner_user_id` | `Integer`     | да   | FK → `users.id` (`ON DELETE CASCADE`), `UNIQUE` | Владелец (только для `kind = 'personal'`)                                                      |
| `created_at`    | `UtcDateTime` | нет  | `utc_now`                                       | Дата создания                                                                                  |
| `updated_at`    | `UtcDateTime` | нет  | `utc_now`                                       | Дата обновления                                                                                |

- **Ограничения:** `UNIQUE (kind, name)` (`uq_groups_kind_name`), `ck_groups_kind`, `ck_groups_personal_owner`
  (`personal` ⇔ `owner_user_id IS NOT NULL`).

#### `group_permissions`

Набор атомарных прав группы (каталог из 16 прав).

| Колонка      | Тип          | Null | Связи                                      | Назначение                                           |
|--------------|--------------|------|--------------------------------------------|------------------------------------------------------|
| `group_id`   | `Integer`    | нет  | PK, FK → `groups.id` (`ON DELETE CASCADE`) | Группа                                               |
| `permission` | `String(64)` | нет  | PK                                         | Код права (например, `audit.run`, `legal_acts.edit`) |

#### `user_groups`

Связь «многие-ко-многим» пользователей и групп.

| Колонка       | Тип           | Null | Связи                                      | Назначение                           |
|---------------|---------------|------|--------------------------------------------|--------------------------------------|
| `user_id`     | `Integer`     | нет  | PK, FK → `users.id` (`ON DELETE CASCADE`)  | Пользователь                         |
| `group_id`    | `Integer`     | нет  | PK, FK → `groups.id` (`ON DELETE CASCADE`) | Группа                               |
| `assigned_at` | `UtcDateTime` | нет  | `utc_now`                                  | Когда пользователь добавлен в группу |

#### `user_sessions`

Серверные cookie-сессии (`HttpOnly; SameSite=Lax`). В БД хранится только SHA-256 хэш токена.

| Колонка      | Тип           | Null | Связи / Индексы                                | Назначение                                          |
|--------------|---------------|------|------------------------------------------------|-----------------------------------------------------|
| `id`         | `Integer`     | нет  | PK                                             | Идентификатор сессии                                |
| `user_id`    | `Integer`     | нет  | FK → `users.id` (`ON DELETE CASCADE`), `INDEX` | Пользователь                                        |
| `token_hash` | `String(64)`  | нет  | `UNIQUE`, `INDEX`                              | SHA-256 хэш cookie-токена                           |
| `created_at` | `UtcDateTime` | нет  | `utc_now`                                      | Время входа                                         |
| `expires_at` | `UtcDateTime` | нет  | `INDEX`                                        | Срок действия сессии                                |
| `revoked_at` | `UtcDateTime` | да   | `NULL`                                         | Время принудительного отзыва (выход / сброс пароля) |
| `ip_address` | `String(64)`  | да   | `NULL`                                         | IP-адрес клиента                                    |
| `user_agent` | `String(500)` | да   | `NULL`                                         | User-Agent браузера                                 |

#### `auth_audit_log`

Журнал событий безопасности и источник счётчиков для `DbLoginRateLimiter`.

| Колонка          | Тип           | Null | Связи / Индексы                                 | Назначение                                                                                       |
|------------------|---------------|------|-------------------------------------------------|--------------------------------------------------------------------------------------------------|
| `id`             | `Integer`     | нет  | PK                                              | Идентификатор записи                                                                             |
| `actor_user_id`  | `Integer`     | да   | FK → `users.id` (`ON DELETE SET NULL`), `INDEX` | Пользователь-инициатор                                                                           |
| `actor_username` | `String(100)` | нет  | `""`                                            | Снимок логина инициатора                                                                         |
| `action`         | `String(50)`  | нет  | `INDEX`                                         | Код события (`login_succeeded`, `login_failed`, `user_created`, `super_admin_transferred` и др.) |
| `target_type`    | `String(30)`  | да   | `NULL`                                          | Тип объекта (`user`, `group`, `session`)                                                         |
| `target_id`      | `String(100)` | да   | `NULL`                                          | Идентификатор объекта                                                                            |
| `details_json`   | `JsonText`    | нет  | `"{}"`                                          | Дополнительные метаданные события (`JSONB` в PG)                                                 |
| `ip_address`     | `String(64)`  | да   | `NULL`                                          | IP-адрес клиента                                                                                 |
| `created_at`     | `UtcDateTime` | нет  | `utc_now`, `INDEX`                              | Время события                                                                                    |

- **Индексы:** `ix_auth_audit_log_action_created_at (action, created_at)` — ускоряет скользящее окно проверки rate limit
  входа.

---

### 3.2. Каталог типов документов

#### `document_types`

Справочник видов документов, по которому LLM классифицирует документы и определяет применимость правил.

| Колонка       | Тип           | Null | По умолчанию | Назначение                                                                     |
|---------------|---------------|------|--------------|--------------------------------------------------------------------------------|
| `code`        | `String(100)` | нет  | PK           | Устойчивый код типа (например, `employment_contract`, `remote_work_agreement`) |
| `name`        | `String(255)` | нет  | —            | Человекочитаемое название                                                      |
| `description` | `Text`        | нет  | `""`         | Описание для промпта классификации                                             |
| `is_active`   | `Boolean`     | нет  | `true`       | Активность (отключённые типы не выбираются, но сохраняют исторические ссылки)  |
| `created_at`  | `UtcDateTime` | нет  | `utc_now`    | Дата добавления                                                                |

- **Ограничения:** `ck_document_types_code` (`code <> 'unknown'` — `'unknown'` является состоянием классификации, а не
  типом).

#### `document_type_suggestions`

Заявки на новые типы документов, предложенные LLM при встрече с незнакомым документом или нормой.

| Колонка           | Тип           | Null | Связи                                       | Назначение                                                                       |
|-------------------|---------------|------|---------------------------------------------|----------------------------------------------------------------------------------|
| `id`              | `Integer`     | нет  | PK                                          | Идентификатор заявки                                                             |
| `name`            | `String(255)` | нет  | —                                           | Предложенное название типа                                                       |
| `normalized_name` | `String(255)` | нет  | `UNIQUE`                                    | Нормализованное имя для дедупликации                                             |
| `reason`          | `Text`        | нет  | `""`                                        | Обоснование модели                                                               |
| `status`          | `String(20)`  | нет  | `'pending'`                                 | `'pending'`, `'accepted'`, `'dismissed'` (`ck_document_type_suggestions_status`) |
| `occurrences`     | `Integer`     | нет  | `1`                                         | Сколько раз модель предлагала этот тип                                           |
| `document_id`     | `Integer`     | да   | FK → `documents.id` (`ON DELETE SET NULL`)  | Документ-источник (если есть)                                                    |
| `legal_act_id`    | `Integer`     | да   | FK → `legal_acts.id` (`ON DELETE SET NULL`) | НПА-источник (если есть)                                                         |
| `accepted_code`   | `String(100)` | да   | `NULL`                                      | Код созданного типа при принятии                                                 |
| `created_at`      | `UtcDateTime` | нет  | `utc_now`                                   | Дата первого предложения                                                         |

---

### 3.3. Нормативные правовые акты (НПА) и правила аудита

#### `legal_acts`

Загруженные тексты НПА и сводное состояние их обработки моделью.

| Колонка              | Тип            | Null | По умолчанию | Назначение                                                                                 |
|----------------------|----------------|------|--------------|--------------------------------------------------------------------------------------------|
| `id`                 | `Integer`      | нет  | PK           | Идентификатор НПА                                                                          |
| `code`               | `String(100)`  | нет  | —            | Короткий код НПА (например, `TK-RB`, `ACT-REMOTE`)                                         |
| `title`              | `String(500)`  | нет  | —            | Название НПА                                                                               |
| `number`             | `String(100)`  | да   | `NULL`       | Официальный номер акта                                                                     |
| `article_text`       | `Text`         | нет  | `""`         | Нормализованный полный текст акта                                                          |
| `source_url`         | `String(1000)` | да   | `NULL`       | Ссылка на официальный источник                                                             |
| `processing_status`  | `String(20)`   | нет  | `'uploaded'` | `uploaded`, `queued`, `processing`, `completed`, `partial`, `failed`, `needs_reprocessing` |
| `processing_version` | `String(50)`   | да   | `NULL`       | Версия промпта/схемы извлечения                                                            |
| `chunks_total`       | `Integer`      | нет  | `0`          | Всего структурных фрагментов                                                               |
| `chunks_processed`   | `Integer`      | нет  | `0`          | Успешно/частично обработанных фрагментов                                                   |
| `rules_accepted`     | `Integer`      | нет  | `0`          | Опубликованных сгенерированных правил                                                      |
| `rules_rejected`     | `Integer`      | нет  | `0`          | Отклонённых при валидации/дедупликации правил                                              |

#### `legal_act_document_types`

Связь «многие-ко-многим» НПА с типами документов (переопределяет автоматическую область применимости сгенерированных
правил акта).

| Колонка              | Тип           | Null | Связи                                                 |
|----------------------|---------------|------|-------------------------------------------------------|
| `legal_act_id`       | `Integer`     | нет  | PK, FK → `legal_acts.id` (`ON DELETE CASCADE`)        |
| `document_type_code` | `String(100)` | нет  | PK, FK → `document_types.code` (`ON DELETE RESTRICT`) |

#### `audit_rules`

Проверяемые правила комплаенса (извлечённые моделью из НПА или созданные вручную).

| Колонка                    | Тип           | Null | Связи / По умолчанию                       | Назначение                                                                                      |
|----------------------------|---------------|------|--------------------------------------------|-------------------------------------------------------------------------------------------------|
| `id`                       | `Integer`     | нет  | PK                                         | Идентификатор правила                                                                           |
| `rule_code`                | `String(100)` | нет  | `UNIQUE`                                   | Уникальный код правила                                                                          |
| `subject`                  | `String(255)` | нет  | —                                          | Предмет нормы (например, «продолжительность основного отпуска»)                                 |
| `constraint_text`          | `Text`        | нет  | —                                          | Текстовая формулировка требования                                                               |
| `constraint_json`          | `JsonText`    | да   | `NULL`                                     | Необязательная машинная структура (`value`, `frequency`, `day_of_month`; `JSONB` в PG)          |
| `condition`                | `Text`        | нет  | `""`                                       | Условие применения нормы (категория работников, исключение)                                     |
| `applicability_scope`      | `String(20)`  | нет  | `'unknown'`                                | `'universal'`, `'typed'`, `'manual_only'`, `'unknown'` (`ck_rules_applicability_scope`)         |
| `applicability_confidence` | `Float`       | да   | `NULL`                                     | Уверенность модели в применимости (0..1)                                                        |
| `applicability_source`     | `String(50)`  | да   | `NULL`                                     | Источник применимости (`llm`, `manual`, `legal_act`, `migration`)                               |
| `applicability_auto`       | `Text`        | да   | `NULL`                                     | JSON исходного ответа модели + `modified_fields` для сохранения ручных правок при переобработке |
| `severity`                 | `String(20)`  | нет  | —                                          | `'low'`, `'medium'`, `'high'`, `'critical'` (`ck_rules_severity`)                               |
| `is_active`                | `Boolean`     | нет  | `true`                                     | Участвует ли правило в аудите                                                                   |
| `legal_act_id`             | `Integer`     | да   | FK → `legal_acts.id` (`ON DELETE CASCADE`) | НПА-источник (для ручных правил может быть `NULL`)                                              |
| `is_generated`             | `Boolean`     | нет  | `false`                                    | Создано моделью (`true`) или вручную (`false`)                                                  |
| `deduplication_key`        | `String(64)`  | да   | `UNIQUE`                                   | SHA-256 ключ дедупликации сгенерированного правила                                              |
| `source_quote`             | `Text`        | да   | `NULL`                                     | Дословная цитата нормы из НПА                                                                   |
| `source_location`          | `String(255)` | да   | `NULL`                                     | Структурная ссылка (например, «гл. 2, ст. 15»)                                                  |
| `source_start`             | `Integer`     | да   | `NULL`                                     | Начальное смещение цитаты в `article_text`                                                      |
| `source_end`               | `Integer`     | да   | `NULL`                                     | Конечное смещение цитаты в `article_text`                                                       |

#### `rule_document_types`

Связь «многие-ко-многим» правила с применимыми типами документов (для `applicability_scope = 'typed'`).

| Колонка              | Тип           | Null | Связи                                                 |
|----------------------|---------------|------|-------------------------------------------------------|
| `rule_id`            | `Integer`     | нет  | PK, FK → `audit_rules.id` (`ON DELETE CASCADE`)       |
| `document_type_code` | `String(100)` | нет  | PK, FK → `document_types.code` (`ON DELETE RESTRICT`) |

#### `rule_extraction_results`

Пофреймовая диагностика извлечения правил из каждого структурного фрагмента НПА.

| Колонка              | Тип           | Null | Связи / Ограничения                                 | Назначение                                          |
|----------------------|---------------|------|-----------------------------------------------------|-----------------------------------------------------|
| `id`                 | `Integer`     | нет  | PK                                                  | Идентификатор записи                                |
| `legal_act_id`       | `Integer`     | нет  | FK → `legal_acts.id` (`ON DELETE CASCADE`), `INDEX` | НПА                                                 |
| `chunk_id`           | `String(255)` | нет  | `UNIQUE (legal_act_id, chunk_id)`                   | Идентификатор фрагмента НПА                         |
| `status`             | `String(20)`  | нет  | `'pending'`, `'accepted'`, `'failed'`, `'partial'`  | Итог по фрагменту (`ck_extraction_result_status`)   |
| `error_code`         | `String(50)`  | да   | `NULL`                                              | Код первой ошибки валидации или провайдера          |
| `diagnostic_message` | `Text`        | да   | `NULL`                                              | Сообщения об отклонённых правилах и `skipped_norms` |
| `rules_total`        | `Integer`     | нет  | `0`                                                 | Всего правил, возвращённых моделью для фрагмента    |
| `rules_accepted`     | `Integer`     | нет  | `0`                                                 | Прошедших валидацию и опубликованных                |
| `rules_rejected`     | `Integer`     | нет  | `0`                                                 | Отклонённых (невалидная цитата/схема/дубликаты)     |
| `processing_version` | `String(50)`  | да   | `NULL`                                              | Версия промпта обработки                            |
| `created_at`         | `UtcDateTime` | нет  | `utc_now`                                           | Время обработки фрагмента                           |

---

### 3.4. Документы, извлечённые положения и отчёты аудита

#### `documents`

Загруженные проверяемые документы (TXT, DOCX, PDF с текстовым слоем).

| Колонка                     | Тип            | Null | Связи / По умолчанию                            | Назначение                                                                           |
|-----------------------------|----------------|------|-------------------------------------------------|--------------------------------------------------------------------------------------|
| `id`                        | `Integer`      | нет  | PK                                              | Идентификатор документа                                                              |
| `user_id`                   | `Integer`      | да   | FK → `users.id` (`ON DELETE SET NULL`), `INDEX` | Владелец (автор загрузки; для изоляции `employee`)                                   |
| `title`                     | `String(255)`  | нет  | —                                               | Название документа                                                                   |
| `file_type`                 | `String(20)`   | нет  | —                                               | Расширение (`txt`, `docx`, `pdf`)                                                    |
| `file_path`                 | `String(1000)` | нет  | —                                               | Путь к сохранённому исходному файлу в `uploads/`                                     |
| `raw_text`                  | `Text`         | нет  | `""`                                            | Нормализованный извлечённый текст (координатная база для смещений)                   |
| `classified_type`           | `String(100)`  | да   | `NULL`                                          | Основной определённый код типа (совместимость)                                       |
| `classification_confidence` | `Float`        | да   | `NULL`                                          | Уверенность модели при классификации                                                 |
| `classification_status`     | `String(20)`   | да   | `NULL`                                          | `'classified'`, `'needs_review'`, `'unknown'` (`ck_documents_classification_status`) |
| `classification_candidates` | `Text`         | да   | `NULL`                                          | JSON-список кандидатов типов с уверенностью                                          |
| `classification_source`     | `String(20)`   | да   | `NULL`                                          | `'llm'`, `'manual'`, `'legacy'`                                                      |
| `classification_auto`       | `Text`         | да   | `NULL`                                          | JSON исходного ответа классификатора                                                 |
| `statements_version`        | `String(50)`   | да   | `NULL`                                          | Версия промпта извлечения положений (кэширование `document_statements`)              |
| `status`                    | `String(20)`   | нет  | `'uploaded'`                                    | `'uploaded'`, `'processing'`, `'audited'`, `'error'` (`ck_documents_status`)         |
| `created_at`                | `UtcDateTime`  | нет  | `utc_now`                                       | Дата загрузки                                                                        |

#### `document_confirmed_types`

Подтверждённые типы документа (автоматически моделью при высокой уверенности или вручную человеком).

| Колонка              | Тип           | Null | Связи                                                 |
|----------------------|---------------|------|-------------------------------------------------------|
| `document_id`        | `Integer`     | нет  | PK, FK → `documents.id` (`ON DELETE CASCADE`)         |
| `document_type_code` | `String(100)` | нет  | PK, FK → `document_types.code` (`ON DELETE RESTRICT`) |

#### `document_paragraphs`

Абзацы документа с точными символьными смещениями и номером страницы (для PDF).

| Колонка           | Тип       | Null | Связи / Ограничения                                | Назначение                                |
|-------------------|-----------|------|----------------------------------------------------|-------------------------------------------|
| `id`              | `Integer` | нет  | PK                                                 | Идентификатор абзаца                      |
| `document_id`     | `Integer` | нет  | FK → `documents.id` (`ON DELETE CASCADE`), `INDEX` | Документ                                  |
| `paragraph_index` | `Integer` | нет  | `UNIQUE (document_id, paragraph_index)`, `>= 0`    | Порядковый номер абзаца                   |
| `text`            | `Text`    | нет  | —                                                  | Текст абзаца                              |
| `start_char`      | `Integer` | нет  | `>= 0`                                             | Начальное смещение в `documents.raw_text` |
| `end_char`        | `Integer` | нет  | `>= start_char` (`ck_range`)                       | Конечное смещение                         |
| `page_number`     | `Integer` | да   | `NULL`                                             | Номер страницы (для PDF)                  |

#### `document_statements`

Положения (условия, сроки, суммы, обязанности), извлечённые моделью из документа и кэшируемые между повторными аудитами.

| Колонка           | Тип           | Null | Связи / Ограничения                                | Назначение                                    |
|-------------------|---------------|------|----------------------------------------------------|-----------------------------------------------|
| `id`              | `Integer`     | нет  | PK                                                 | Идентификатор положения                       |
| `document_id`     | `Integer`     | нет  | FK → `documents.id` (`ON DELETE CASCADE`), `INDEX` | Документ                                      |
| `subject`         | `String(255)` | нет  | —                                                  | Предмет условия                               |
| `statement_text`  | `Text`        | нет  | —                                                  | Краткая формулировка утверждения из документа |
| `constraint_json` | `JsonText`    | да   | `NULL`                                             | Извлечённая структура значения (`JSONB` в PG) |
| `source_quote`    | `Text`        | нет  | —                                                  | Дословная цитата из документа                 |
| `start_char`      | `Integer`     | нет  | `>= 0`                                             | Начальное смещение в `raw_text`               |
| `end_char`        | `Integer`     | нет  | `>= start_char` (`ck_document_statements_range`)   | Конечное смещение                             |
| `prompt_version`  | `String(50)`  | нет  | `'1'`                                              | Версия промпта извлечения                     |
| `created_at`      | `UtcDateTime` | нет  | `utc_now`                                          | Время извлечения                              |

#### `audit_reports`

Сводка одного завершённого прогона аудита по документу.

| Колонка          | Тип           | Null | Связи / По умолчанию                               | Назначение                                                                                               |
|------------------|---------------|------|----------------------------------------------------|----------------------------------------------------------------------------------------------------------|
| `id`             | `Integer`     | нет  | PK                                                 | Идентификатор отчёта                                                                                     |
| `document_id`    | `Integer`     | нет  | FK → `documents.id` (`ON DELETE CASCADE`), `INDEX` | Проверяемый документ                                                                                     |
| `total_findings` | `Integer`     | нет  | `0`                                                | Общее число выявленных нарушений                                                                         |
| `critical_count` | `Integer`     | нет  | `0`                                                | Критических нарушений                                                                                    |
| `high_count`     | `Integer`     | нет  | `0`                                                | Высокой критичности                                                                                      |
| `medium_count`   | `Integer`     | нет  | `0`                                                | Средней критичности                                                                                      |
| `low_count`      | `Integer`     | нет  | `0`                                                | Низкой критичности                                                                                       |
| `summary`        | `Text`        | нет  | `""`                                               | JSON со сводкой: `neural`, `matching`, `selection`, `diagnostics`, `rag_contexts`, `rejected_candidates` |
| `created_at`     | `UtcDateTime` | нет  | `utc_now`                                          | Дата и время аудита                                                                                      |

#### `audit_findings`

Конкретные нарушения в составе отчёта. Содержит снимок кода/названия/цитаты правила и НПА, чтобы исторический отчёт
оставался читаемым после удаления правила или акта.

| Колонка           | Тип           | Null | Связи / Ограничения                                    | Назначение                                                       |
|-------------------|---------------|------|--------------------------------------------------------|------------------------------------------------------------------|
| `id`              | `Integer`     | нет  | PK                                                     | Идентификатор нарушения                                          |
| `report_id`       | `Integer`     | нет  | FK → `audit_reports.id` (`ON DELETE CASCADE`), `INDEX` | Отчёт аудита                                                     |
| `rule_id`         | `Integer`     | да   | FK → `audit_rules.id` (`ON DELETE SET NULL`)           | Ссылка на правило                                                |
| `legal_act_id`    | `Integer`     | да   | FK → `legal_acts.id` (`ON DELETE SET NULL`)            | Ссылка на НПА                                                    |
| `severity`        | `String(20)`  | нет  | `'low'`, `'medium'`, `'high'`, `'critical'`            | Критичность (`ck_findings_severity`)                             |
| `description`     | `Text`        | нет  | —                                                      | Описание нарушенного требования                                  |
| `start_char`      | `Integer`     | да   | `NULL` или `>= 0`                                      | Начало фрагмента в `raw_text` (`NULL` для отсутствующих условий) |
| `end_char`        | `Integer`     | да   | `NULL` или `>= start_char`                             | Конец фрагмента (`ck_finding_range`)                             |
| `quote`           | `Text`        | да   | `NULL`                                                 | Цитата из документа                                              |
| `recommendation`  | `Text`        | да   | `NULL`                                                 | Рекомендация по исправлению                                      |
| `finding_key`     | `String(255)` | да   | `NULL`                                                 | Ключ связывания с `neural.analyses`                              |
| `rule_code`       | `String(100)` | да   | `NULL`                                                 | Снимок кода правила                                              |
| `rule_name`       | `String(255)` | да   | `NULL`                                                 | Снимок предмета правила                                          |
| `legal_act_code`  | `String(100)` | да   | `NULL`                                                 | Снимок кода НПА                                                  |
| `legal_act_title` | `String(500)` | да   | `NULL`                                                 | Снимок названия НПА                                              |
| `norm_quote`      | `Text`        | да   | `NULL`                                                 | Снимок цитаты нормы                                              |
| `statement_text`  | `Text`        | да   | `NULL`                                                 | Положение документа, сопоставленное с нормой                     |
| `evaluation_mode` | `String(20)`  | да   | `NULL`                                                 | Способ оценки: `'structured'`, `'model'`, `'missing'`            |

#### `audit_resolutions`

Резолюции аудиторов по отчёту (история решений, последняя резолюция выводится на бейдже в списке документов).

| Колонка       | Тип           | Null | Связи / Ограничения                                    | Назначение                                |
|---------------|---------------|------|--------------------------------------------------------|-------------------------------------------|
| `id`          | `Integer`     | нет  | PK                                                     | Идентификатор резолюции                   |
| `report_id`   | `Integer`     | нет  | FK → `audit_reports.id` (`ON DELETE CASCADE`), `INDEX` | Отчёт аудита                              |
| `author_id`   | `Integer`     | да   | FK → `users.id` (`ON DELETE SET NULL`), `INDEX`        | Аудитор                                   |
| `author_name` | `String(255)` | нет  | —                                                      | Снимок ФИО/логина автора                  |
| `decision`    | `String(20)`  | нет  | `'approved'`, `'needs_revision'`, `'rejected'`         | Решение (`ck_audit_resolutions_decision`) |
| `comment`     | `Text`        | нет  | `""`                                                   | Комментарий аудитора                      |
| `created_at`  | `UtcDateTime` | нет  | `utc_now`                                              | Дата резолюции                            |

---

### 3.5. Векторный индекс RAG (`pgvector`)

#### `rag_index_metadata`

Служебные метаданные индекса (`embedding_model`, `dimension`, `chunking_version`).

| Колонка | Тип           | Null | Назначение                   |
|---------|---------------|------|------------------------------|
| `key`   | `String(100)` | нет  | PK, имя параметра метаданных |
| `value` | `Text`        | нет  | Значение параметра           |

#### `rag_vectors`

Фрагменты текстов НПА и правил с их плотными эмбеддингами.

| Колонка            | Тип            | Null | Связи / Индексы                                      | Назначение                                      |
|--------------------|----------------|------|------------------------------------------------------|-------------------------------------------------|
| `chunk_id`         | `String(255)`  | нет  | PK                                                   | Уникальный ID векторного чанка                  |
| `legal_act_id`     | `Integer`      | нет  | FK → `legal_acts.id` (`ON DELETE CASCADE`), `INDEX`  | НПА                                             |
| `rule_id`          | `Integer`      | да   | FK → `audit_rules.id` (`ON DELETE CASCADE`), `INDEX` | Связанное правило (если чанк описывает правило) |
| `text`             | `Text`         | нет  | —                                                    | Проиндексированный текст                        |
| `chunk_index`      | `Integer`      | нет  | —                                                    | Порядковый индекс чанка                         |
| `start_char`       | `Integer`      | нет  | —                                                    | Начальное смещение                              |
| `end_char`         | `Integer`      | нет  | —                                                    | Конечное смещение                               |
| `chunking_version` | `String(50)`   | нет  | —                                                    | Версия алгоритма нарезки (`structure-v1`)       |
| `source_hash`      | `String(64)`   | нет  | `""`                                                 | Хэш исходного текста                            |
| `embedding`        | `VectorColumn` | нет  | `vector` (`pgvector`)                                | Вектор эмбеддинга (`768` или `3072`)            |

- **Динамический HNSW-индекс `ix_rag_vectors_embedding_hnsw`** (создаётся `PgVectorStore` в PostgreSQL):
    - при `dimension <= 2000` (например, `768`): `USING hnsw ((embedding::vector(D)) vector_cosine_ops)`;
    - при `2000 < dimension <= 4000` (например, `3072` у `gemini-embedding-2`):
      `USING hnsw ((embedding::halfvec(D)) halfvec_cosine_ops)`.

---

### 3.6. Фоновые задачи и ограничитель скорости LLM

#### `background_jobs`

Персистентная очередь фоновых задач (`SELECT ... FOR UPDATE SKIP LOCKED` в PostgreSQL) с отслеживанием прогресса,
кооперативной отменой и автовосстановлением при падении воркера.

| Колонка                | Тип           | Null | Связи / По умолчанию                            | Назначение                                                                                             |
|------------------------|---------------|------|-------------------------------------------------|--------------------------------------------------------------------------------------------------------|
| `id`                   | `Integer`     | нет  | PK                                              | Идентификатор задачи                                                                                   |
| `job_type`             | `String(40)`  | нет  | —                                               | `'legal_act_extract'`, `'document_audit'`, `'document_statements_extract'` (`ck_background_jobs_type`) |
| `status`               | `String(20)`  | нет  | `'queued'`                                      | `'queued'`, `'running'`, `'completed'`, `'failed'`, `'cancelled'` (`ck_background_jobs_status`)        |
| `target_type`          | `String(30)`  | нет  | —                                               | `'legal_act'`, `'document'` (`ck_background_jobs_target_type`)                                         |
| `target_id`            | `Integer`     | нет  | —                                               | ID целевого НПА или документа                                                                          |
| `target_title`         | `String(500)` | нет  | `""`                                            | Снимок названия объекта для истории `/jobs`                                                            |
| `target_owner_user_id` | `Integer`     | да   | FK → `users.id` (`ON DELETE SET NULL`), `INDEX` | Снимок владельца документа (сохраняет RBAC-изоляцию `employee` даже после удаления документа)          |
| `created_by_user_id`   | `Integer`     | да   | FK → `users.id` (`ON DELETE SET NULL`), `INDEX` | Автор запуска задачи (RBAC отмены: не-админ отменяет только свои задачи)                               |
| `payload_json`         | `JsonText`    | нет  | `"{}"`                                          | Входные параметры запуска (`only_failed`, `chunk_id`, `selection`, `force`; `JSONB` в PG)              |
| `result_json`          | `JsonText`    | да   | `NULL`                                          | Итоговый результат (`report_id`, `total_findings`, `rules_accepted` и др.)                             |
| `progress_current`     | `Integer`     | нет  | `0`                                             | Выполнено шагов/фрагментов (`>= 0`)                                                                    |
| `progress_total`       | `Integer`     | нет  | `0`                                             | Всего шагов/фрагментов (`>= 0`, `ck_background_jobs_progress`)                                         |
| `stage`                | `String(50)`  | нет  | `'queued'`                                      | Машинный код текущего этапа (`parsing`, `extracting_chunks`, `matching_rules`, `rate_limit_wait`, ...) |
| `stage_message`        | `String(500)` | нет  | `""`                                            | Подробный статус этапа (фрагмент, пакет, таймер ожидания `429`)                                        |
| `cancel_requested`     | `Boolean`     | нет  | `false`                                         | Флаг запроса кооперативной отмены                                                                      |
| `attempt`              | `Integer`     | нет  | `0`                                             | Текущий номер попытки выполнения                                                                       |
| `max_attempts`         | `Integer`     | нет  | `3`                                             | Максимум попыток при восстановлении просроченного lease                                                |
| `next_retry_at`        | `UtcDateTime` | да   | `NULL`                                          | Время отложенного повторного запуска                                                                   |
| `error_code`           | `String(64)`  | да   | `NULL`                                          | Машинный код ошибки (`model_rate_limited`, `worker_interrupted`, ...)                                  |
| `error_message`        | `Text`        | да   | `NULL`                                          | Сообщение об ошибке                                                                                    |
| `worker_id`            | `String(100)` | да   | `NULL`                                          | Идентификатор воркера, захватившего задачу                                                             |
| `heartbeat_at`         | `UtcDateTime` | да   | `NULL`                                          | Время последнего heartbeat воркера (для lease recovery)                                                |
| `created_at`           | `UtcDateTime` | нет  | `utc_now`                                       | Время постановки в очередь                                                                             |
| `started_at`           | `UtcDateTime` | да   | `NULL`                                          | Время начала выполнения                                                                                |
| `finished_at`          | `UtcDateTime` | да   | `NULL`                                          | Время завершения                                                                                       |
| `updated_at`           | `UtcDateTime` | нет  | `utc_now`                                       | Время последнего обновления прогресса (триггер SSE-событий)                                            |

- **Индексы:**
    - `ix_background_jobs_queue (status, next_retry_at, id)` — быстрая выборка следующей задачи воркером.
    - `ix_background_jobs_target (target_type, target_id, created_at)` — поиск активной задачи на странице
      документа/НПА.
    - `ix_background_jobs_user (created_by_user_id, created_at)` — выборка задач пользователя.
    - **Частичный уникальный индекс `uq_background_jobs_active_target`**:
      `UNIQUE (job_type, target_type, target_id) WHERE status IN ('queued', 'running')` — исключает дублирование
      активной обработки одного и того же объекта.

#### `provider_rate_limits`

Межпроцессное состояние RPM-лимитера (`ProviderRateLimiter`) для координации запросов к внешним LLM-провайдерам между
воркерами.

| Колонка             | Тип           | Null | По умолчанию | Назначение                                                                    |
|---------------------|---------------|------|--------------|-------------------------------------------------------------------------------|
| `provider_key`      | `String(150)` | нет  | PK           | Ключ провайдера и модели (например, `google-ai-studio:gemini-3.5-flash-lite`) |
| `next_available_at` | `UtcDateTime` | нет  | `utc_now`    | Время следующего свободного слота (сдвигается по RPM и при `429 Retry-After`) |
| `updated_at`        | `UtcDateTime` | нет  | `utc_now`    | Время последнего обновления слота                                             |

---

## 4. История миграций Alembic (`0001`–`0015`)

| Ревизия                             | Краткое содержание                                                                                                                                   |
|-------------------------------------|------------------------------------------------------------------------------------------------------------------------------------------------------|
| `0001_initial_schema`               | Базовые таблицы документов, абзацев, НПА, правил, отчётов, нарушений и пользователей                                                                 |
| `0002_add_numeric_rule_type`        | Поддержка числовых правил (историческая)                                                                                                             |
| `0003_add_date_duration_rule_types` | Поддержка правил дат и сроков (историческая)                                                                                                         |
| `0004_legal_act_rule_cascade`       | Каскадное удаление правил при удалении НПА                                                                                                           |
| `0005_rule_publication_metadata`    | Метаданные генерации правил, цитаты и таблица `rule_extraction_results`                                                                              |
| `0006_document_classification`      | Справочник `document_types`, `document_confirmed_types` и поля классификации у `documents`                                                           |
| `0007_rule_applicability`           | `applicability_scope`, `rule_document_types` и `legal_act_document_types`                                                                            |
| `0008_llm_classification`           | Поля `applicability_auto` и таблица предложений `document_type_suggestions`                                                                          |
| `0009_finding_snapshot`             | Снимки `rule_code`, `rule_name`, `legal_act_code`, `norm_quote` в `audit_findings`                                                                   |
| `0010_stage2_rule_contract`         | Контракт правил этапа 2 (`subject`, `constraint_text`, `constraint_json`, `condition`)                                                               |
| `0011_stage3_document_statements`   | Таблица `document_statements` и `documents.statements_version`                                                                                       |
| `0012_stage4_finding_statement`     | Поля `statement_text` и `evaluation_mode` в `audit_findings`                                                                                         |
| `0013_auth_groups_rbac`             | Групповой RBAC (`groups`, `group_permissions`, `user_groups`), `user_sessions`, `audit_resolutions`, `auth_audit_log`, `uq_users_single_super_admin` |
| `0014_postgresql_pgvector`          | Расширение `vector` (`pgvector`), таблицы `rag_index_metadata`, `rag_vectors` и индекс `ix_auth_audit_log_action_created_at`                         |
| `0015_background_jobs`              | Таблицы `background_jobs` (с `uq_background_jobs_active_target`) и `provider_rate_limits`                                                            |
