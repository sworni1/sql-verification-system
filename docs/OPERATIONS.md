# Эксплуатация VCSQL

## Чистая установка из GitHub

Нужны Git, Python 3.11+ и запущенный Docker с Compose v2. После `git clone` перейдите
в каталог репозитория и выполните `python start.py` (`python3 start.py` в Linux/macOS).
Скрипт не требует pip на хосте. Он создаёт `.env` с уникальными паролями, загружает
Northwind, собирает образы, импортирует данные и инициализирует сайт.
Откройте http://127.0.0.1:8001; данные входа — `VCSQL_ADMIN_EMAIL` и
`VCSQL_ADMIN_PASSWORD` в `.env`. Выберите `Northwind PostgreSQL`.

Для второго независимого стенда можно задать другие имя проекта и порты:

```powershell
python start.py --project-name vcsql-other --web-port 18001 --db-port 15433
```

Второй стенд запускайте из отдельной копии репозитория, чтобы `.env` и `.docker-state`
не использовались совместно. При дальнейших ручных командах передавайте Compose
то же `-p vcsql-other`; нестандартные порты задайте переменными `VCSQL_WEB_PORT`
и `NORTHWIND_PORT`. Обычная установка использует порты 8001 и 5433.

Повторный запуск сохраняет настройки и пароли. Он не сбрасывает пароль администратора,
не перезаписывает непустую Northwind и не синхронизирует существующий профиль модели с `.env`.
Если первый запуск прерван, выполните ту же команду повторно.

Имя проекта для новой копии вычисляется из пути папки и сохраняется в `.env`
как `COMPOSE_PROJECT_NAME`. Другие копии получают другие Docker-тома. У уже
инициализированных старых установок сохраняется прежнее имя `vcsql-northwind`.
Не меняйте сохранённое имя в существующей установке.

Ошибка `password authentication failed for user northwind_owner` означает, что
пароль из `.env` не совпадает с паролем роли в подключённом PostgreSQL-томе.
Пересоздание контейнера не меняет пароль внутри тома. Сохраните данные: используйте
исходный `.env` для этого тома либо отдельный Docker-проект для новой копии.
Не удаляйте том для устранения этой ошибки.

## Northwind в Docker: повторный запуск

Этот стенд уже настроен. Для повторного запуска нужны существующие `.env`,
`.docker-state/service.db`, `northwind.db` и Docker-том с Northwind.
Они не входят в репозиторий и создаются через `start.py`. Сам `up` не создаёт пользователей.
Не заменяйте существующий `.env` шаблоном `.env.example`.

```powershell
cd E:\AIP\forum_4.1\prototype
docker compose -f compose.northwind.yaml up -d --build
```

Сайт: http://127.0.0.1:8001. Логин и пароль прежние, из `.env`.
В рабочей области выберите источник `Northwind PostgreSQL`. Данные перенесены
в отдельный контейнер `northwind-db` (PostgreSQL 15). Сайт подключается к
`northwind-db:5432/northwind` через `env:NORTHWIND_DSN` от имени
`northwind_reader`, которому разрешён только SELECT. Данные сохраняются в Docker-томе
`northwind-postgres`. Исходная SQLite-база сохранена как отдельный источник `Northwind`.
В PostgreSQL имена приведены к нижнему регистру, `Order Details` переименована
в `order_details`; столбцы, например, `OrderID` → `orderid`.

Для подключения из DBeaver: сервер `127.0.0.1`, порт `5433`, база `northwind`,
пользователь `northwind_reader`, пароль — `NORTHWIND_READER_PASSWORD` из `.env`.
Административная роль `northwind_owner` использует `NORTHWIND_DB_PASSWORD`.
Хранилище сайта (пользователи, настройки, история) остаётся в `.docker-state/service.db`;
это отдельная копия локального хранилища, дальнейшие изменения между ними не синхронизируются.

Ключ DeepSeek задаётся в `.env` как `DEEPSEEK_API_KEY`. После изменения ключа:

```powershell
docker compose -f compose.northwind.yaml up -d --force-recreate app
```

Название модели и URL меняются в настройках модели на сайте Docker-версии.
Остановка: `docker compose -f compose.northwind.yaml stop`.

Для первичного импорта в новую пустую PostgreSQL используется
`docker compose -f compose.northwind.yaml run --rm northwind-import`.
Импортёр сохраняет типы, первичные и внешние ключи. Для существующей базы он сверяет
набор таблиц и число строк; при совпадении пропускает импорт, иначе останавливается.
Повторный запуск сайта не требует импорта.

Перенесённая на этом стенде версия: 13 таблиц, 16 282 заказа (`orders`),
609 283 позиции (`order_details`). Это объём конкретного скачанного файла,
а не гарантия для любой версии Northwind. Пример запроса без модели:

```sql
SELECT COUNT(*) AS order_count FROM orders;
```

### Журналы и резервная копия Northwind

```powershell
docker compose -f compose.northwind.yaml ps
docker compose -f compose.northwind.yaml logs --tail 100 app northwind-db
docker compose -f compose.northwind.yaml exec -T northwind-db pg_dump -U northwind_owner -d northwind -Fc -f /tmp/northwind.dump
docker compose -f compose.northwind.yaml cp northwind-db:/tmp/northwind.dump ./.docker-state/northwind.dump
```

Дамп создаётся внутри контейнера, затем копируется как файл; бинарный поток не проходит
через перенаправление PowerShell. Храните дамп вне Git. Отдельно копируйте
`.docker-state/service.db` при остановленном сайте и защищённо сохраняйте `.env`.
Удаление тома PostgreSQL удалит импортированные данные.

## Настроенный локальный сайт

Для подготовленной локальной конфигурации на этой машине:

```powershell
cd E:\AIP\forum_4.1\prototype
.\.venv\Scripts\python.exe run_site.py
```

Откройте http://127.0.0.1:8000. Логин и первоначальный случайный пароль находятся
в `.env`: `VCSQL_ADMIN_EMAIL` и `VCSQL_ADMIN_PASSWORD`. Изменение строки пароля
в файле не меняет пароль в базе.

Вставьте ключ в `DEEPSEEK_API_KEY=` в `.env` и перезапустите сервер.
`DEEPSEEK_BASE_URL` и `DEEPSEEK_MODEL` задают адрес API и название модели;
при запуске `run_site.py` они синхронизируются с профилем DeepSeek.
Файл `.env` автоматически загружается этим скриптом, но не командой `vcsql serve`.
Не публикуйте `.env`: в нём находятся ключ и данные входа.

`local-service.db` хранит пользователей, настройки и историю, а
`local-warehouse.db` — демонстрационные продажи. Сайт открывает продажи только
для чтения. Демо содержит данные за 2024 год. При повторном запуске базы не пересоздаются.
Для общей командной установки используйте отдельную PostgreSQL по инструкции ниже.

## Установка

Python 3.12 или 3.13. Служебная PostgreSQL должна быть отдельной от целевых баз.

Linux:

```bash
cd prototype
python3.12 -m venv .venv
. .venv/bin/activate
pip install -e '.[dev]'
export VCSQL_SERVICE_URL='postgresql+psycopg://user:password@localhost/vcsql'
vcsql init
vcsql users admin@example.org --role admin
vcsql doctor
vcsql serve
```

Windows PowerShell:

```powershell
cd prototype
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e '.[dev]'
$env:VCSQL_SERVICE_URL='postgresql+psycopg://user:password@localhost/vcsql'
vcsql init
vcsql users admin@example.org --role admin
vcsql doctor
vcsql serve
```

`init` явно создаёт служебную схему версии 1. При старте сервер таблицы не создаёт.
Команды никогда не мигрируют целевые базы. Пароль первого администратора вводится
скрыто дважды; минимальная длина — 12 символов. Стандартных паролей нет.

Откройте http://127.0.0.1:8000 в браузере и войдите в созданную учётную запись.
В «Настройках» добавьте подключение и модель. Форма подключения назначает доступ
текущему администратору на явно перечисленные таблицы. В рабочей области выберите
источник и нажмите «Показать схему» для проверки подключения. Для проверки готового
SQL модель не требуется. Расширенные права назначаются в «Настройки → Расширенные настройки».
Нажмите «Показать объекты» и выберите объект для редактирования.
Для создания оставьте ID пустым; для обновления укажите ID и полное JSON-тело.
Роли и права проверяет сервер. Настройки модели и соединения создаёт администратор.

## Настройка

ID пользователей доступны администратору в расширенных настройках раздела «Пользователи».
Подключение SQLite:

```json
{
  "name": "warehouse",
  "dialect": "sqlite",
  "target": "/srv/data/warehouse.db",
  "grants": {"USER_ID": {"sales": ["region_id", "revenue", "cost"]}},
  "sensitive_columns": ["password_hash", "email"],
  "mask_columns": [],
  "model_id": null,
  "policy_id": null
}
```

SQLite открывается `mode=ro`; файл должен уже существовать. Демо его не изменяет.
Таблицы, отсутствующие в grants пользователя, закрыты. `"*"` разрешает все колонки
таблицы, кроме чувствительных. Чувствительные поля задаются администратором;
автоматического обнаружения PII нет. Маскирование требует явного `mask_columns`.

Для PostgreSQL задайте `"dialect": "postgres"`, `"target": "env:WAREHOUSE_DSN"`.
В окружении сервера `WAREHOUSE_DSN` содержит DSN рабочего пользователя.
Ссылки `file:/run/secrets/warehouse_dsn` тоже поддерживаются. Секреты через API
не возвращаются. Docker secrets монтируются отдельно оператором.

Рабочая роль PostgreSQL должна иметь SELECT только на утверждённые объекты `public`,
USAGE на public и не иметь CREATE на схему/базу, superuser, CREATEDB, CREATEROLE,
BYPASSRLS. Отзовите CREATE на public у PUBLIC. Не предоставляйте членство в пишущих
ролях. Администратор отвечает за утверждение представлений и функций, включая
перегрузки разрешённых имён. Фиксированный search_path — `pg_catalog, public`.
Транзакция чтения — дополнительный барьер, а не замена правам БД.

Модель, раздел «Модели»:

```json
{"name":"model","base_url":"https://api.example.org/v1","model":"model-name","secret_ref":"env:LLM_API_KEY"}
```

Укажите полученный ID как model_id подключения. Переменная должна существовать
в окружении серверного процесса. Вызов модели ограничен 30 секундами.
Модель получает вопрос, разрешённую схему и выбранные определения метрик.
Результаты и необработанные ошибки БД в промпт не включаются.

Метрика:

```json
{
  "name":"profit",
  "connection_id":"CONNECTION_ID",
  "output_alias":"profit",
  "expression":"SUM(sales.revenue - sales.cost)",
  "dimensions":["sales.region_id"],
  "constraints":{"nullable":false,"min_value":0}
}
```

Каноническая формула использует физические имена таблиц. Проверка структурная:
математически равные, но структурно разные формулы могут быть отклонены.
Поддерживаются min_value, max_value, nullable, min_rows, max_rows. Неизвестные
ограничения отправляют результат рецензенту. Произвольные соединения не доказываются.
Без выбранных метрик Б4 имеет покрытие `no_metrics_selected`.

Политика: `{"name":"default","max_rows":1000,"required_checks":["B1","B2","B3","B4","B5"]}`.
Неизвестная обязательная проверка блокирует исполнение и требует рецензирования.
Клиент отключать барьеры не может. Режим verify пропускает Б5.

## API и результаты

Интерактивная спецификация: `/docs`. Login принимает form-urlencoded username/password.
Остальные запросы используют `Authorization: Bearer TOKEN`. Сессия живёт восемь часов,
logout отзывает её немедленно. Саморегистрации нет.

```json
{"connection_id":"ID","sql":"SELECT SUM(revenue - cost) AS profit FROM sales","mode":"execute","metric_ids":["METRIC_ID"]}
```

POST /v1/queries возвращает 202 и ID. Вместо sql можно передать question.
Idempotency-Key действует в пределах пользователя; другое тело с тем же ключом — 409.
GET /v1/queries/{id} возвращает трассу и версии; /result возвращает данные владельцу.
В памяти доступны до пяти минут, общий бюджет 128 MiB. Истечение/вытеснение — 410,
повторного SQL нет. Лимиты: 1000 строк, 2 MiB данных, 10 секунд SQL, 120 секунд задания.
Четыре исполнителя, двадцать ожидающих, два незавершённых задания пользователя.

При усечении результат отправляется рецензенту и целиком проверенным не считается.
Закрытие рецензии не принимает исходный запрос. Исправление создаёт дочерний запуск
с пересечением прав автора и рецензента. Права повторно проверяются перед исполнением,
публикацией и чтением. Изменение версии настроек запрещает чтение старого результата.

## Альтернативная командная установка: compose.yaml

Задайте VCSQL_DB_PASSWORD (для DSN используйте пароль из URL-безопасных символов).
В Linux: `export VCSQL_DB_PASSWORD=...`; в PowerShell: `$env:VCSQL_DB_PASSWORD='...'`.

```text
docker compose build app
docker compose up -d db
docker compose run --rm app init
docker compose run --rm app users admin@example.org --role admin
docker compose up -d app
docker compose exec app vcsql doctor
```

Для автономного SQLite-демо: `docker compose --profile demo run --rm demo-init`.
В настройках сайта создайте SQLite-подключение к `/demo/warehouse.db`. Демо пишет только собственный
именованный том demo-data. На существующем файле инициализация пропускается.
Семь сценариев отдельно: `vcsql bench --json` без сети и без сервера.

Запускайте один серверный процесс. Блокировка служебной PostgreSQL препятствует
случайному старту второго сервера. После перезапуска незавершённые задания имеют
ошибку server_restarted; автоматических повторов нет.

## TLS и резервные копии

Compose публикует HTTP только на 127.0.0.1:8000. Для удалённого TUI установите Caddy
или nginx с сертификатом и reverse_proxy на этот адрес. Например Caddyfile:

```text
vcsql.example.org {
    reverse_proxy 127.0.0.1:8000
}
```

На клиенте используйте HTTPS; не отключайте проверку сертификатов. Запретите запись
Authorization и тел запросов в журналы reverse proxy.

Резервная копия служебной БД (Linux; на Windows бинарный дамп копируйте через docker cp):

```bash
docker compose exec -T db pg_dump -U vcsql -d vcsql -Fc > service.dump
```

Восстанавливайте только в новую выделенную служебную БД:

```bash
docker compose exec -T db createdb -U vcsql vcsql_restored
docker compose exec -T db pg_restore -U vcsql -d vcsql_restored < service.dump
```

Перед запуском укажите восстановленную БД в VCSQL_SERVICE_URL. Результатов в дампе
нет; там есть пользователи, хеши паролей, сессии, запросы, трассы, настройки и аудит.
Защищайте дамп и храните secrets отдельно. Health: /health; readiness: /ready;
защищённые агрегаты: /v1/telemetry (admin). Аудит записывается транзакционно перед
исполнением и публикацией. Его сбой блокирует публикацию результата.

## Проверки и незавершённая приёмка

```text
python -m ruff check src tests
python -m mypy
python -m pytest
python -m build --wheel
```

Для настоящего PostgreSQL задайте VCSQL_TEST_POSTGRES с DSN специально созданной
роли только чтения и тестовой таблицей regions(id, name) с тремя строками.
Этот набор не создаёт и не изменяет целевые объекты.

Границы реализации:

- Расширенное администрирование использует JSON-формы; мастер покрывает первое подключение и модель.
- PostgreSQL ограничен утверждёнными объектами схемы public.
- Коррелированные/неоднозначные происхождения полей могут консервативно отклоняться.
- Формулы сравниваются структурно; корректность всех соединений не доказывается.
- Для усечённого результата Б5 по отдельным строкам и полному набору явно имеет
  покрытие not_run; такой результат не публикуется как принятый.
- Нужна операторская проверка реального LLM endpoint и полного первого запуска с
  рабочими сертификатами, секретами и правами конкретной организации.
