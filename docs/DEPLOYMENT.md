# Локальный Docker и последующий VPS

Сначала разворачиваем JobRadar локально. GitHub и VPS — следующие этапы; никакой удалённый репозиторий этой инструкцией автоматически не создаётся. Фактически выполненные проверки и состояние live-интеграций записаны в [VERIFICATION.md](VERIFICATION.md).

## 1. Подготовка локальной среды

Установите Docker Desktop, включите Linux containers и запустите Engine. Нужны Docker Compose и Python 3.12+ на host для управляющих скриптов. Для настройки чтения истории Telegram дополнительно используется [uv](https://docs.astral.sh/uv/getting-started/installation/).

Все команды ниже запускаются из папки проекта:

```powershell
docker info
docker compose version
python scripts/bootstrap_env.py
```

`bootstrap_env.py` создаёт `.env` с независимыми случайными паролем PostgreSQL и `ADMIN_API_KEY`, пустым `BOT_TOKEN` и `ADMIN_TELEGRAM_ID=0`. Скрипт не показывает секреты и никогда не перезаписывает существующий файл. Если `.env` уже есть, проверьте наличие новых переменных по `.env.example`, сохранив действительные credentials.

Для текущей локальной установки выбран **`API_PORT=8088`**: 8000 может быть занят другим проектом. Измените эту строку в `.env`, если требуется другой свободный порт. Default шаблона — 8000. API всегда публикуется на `127.0.0.1`, PostgreSQL не публикует порт на host.

Не копируйте полный `.env` в чат, GitHub или логи. Реальные token/ID вставляйте непосредственно в локальный файл. Пароль внутри `DATABASE_URL` должен совпадать с `POSTGRES_PASSWORD`; bootstrap уже делает это. Для Docker имя БД/пользователя — `jobradar`, адрес — `db:5432`.

## 2. Развернуть БД и API без токена

```powershell
python scripts/deploy.py
docker compose ps
```

Управляющий скрипт проверяет конфигурацию и placeholders, собирает image, ждёт готовность `db`, применяет миграции отдельным `migrate`, затем запускает API и ждёт health check. При ошибке останавливает последовательность, не выдаёт успешный деплой. Без `--with-worker` бот и расписание не запускаются.

Проверка текущего порта:

```powershell
Invoke-RestMethod http://127.0.0.1:8088/health
Invoke-RestMethod http://127.0.0.1:8088/ready
```

OpenAPI: [http://127.0.0.1:8088/docs](http://127.0.0.1:8088/docs). `/ready` проверяет соединение и Alembic revision; отсутствие миграций даёт 503. Создания таблиц на старте API/worker нет.

## 3. Подключить своего Telegram-бота

1. В официальном [@BotFather](https://t.me/BotFather) выполните `/newbot` и внесите полученный `BOT_TOKEN` в `.env`.
2. Внесите свой положительный числовой `ADMIN_TELEGRAM_ID`. Username не подходит.
3. Откройте своего бота, нажмите Start; после запуска worker повторно отправьте `/start`.

Если числовой ID неизвестен, отправьте своему боту уникальную фразу и выполните helper при **остановленном worker**:

```powershell
docker compose stop worker
docker compose run --rm --no-deps api python scripts/telegram_identity.py --marker YOUR_UNIQUE_PHRASE
```

Helper обращается только к вашему боту и печатает подходящий `ADMIN_TELEGRAM_ID=...`; перенесите число в `.env`. Он читает последние pending updates. Не используйте один bot token для другого polling-процесса. Для бота с ранее настроенным webhook сначала удалите webhook штатным `deleteWebhook`.

После заполнения token/ID:

```powershell
python scripts/deploy.py --with-worker --skip-build
docker compose ps
docker compose logs --tail=100 worker
```

`--skip-build` допустим, когда image уже собран и код не менялся. `/status` должен показать свежий heartbeat. Первая коллекция запускается при старте, затем раз в настроенный интервал; отсутствие вакансий или неготовые источники не заменяются mock-данными.

## 4. Настроить источники

### HeadHunter

В `.env` задайте `HH_USER_AGENT` с реальным контактным адресом и, когда требуется, действительный `HH_ACCESS_TOKEN`. Регистрация приложения и доступ: [dev.hh.ru](https://dev.hh.ru/), [официальная документация](https://api.hh.ru/openapi/redoc).

Автоматического обновления OAuth-токена нет: следите за сроком действия и правами. 403/CAPTCHA не обходятся. Отключить HH можно через `headhunter_enabled=false` в `config/sources.json`; остальные настроенные источники работают независимо.

### Telegram: новые посты через Bot API

Начальные разрешённые каналы: `workitkz`, `ml_jobs_kz`, `devkz_jobs`, `it_jobs_kz`, `remote_job_it_geeklink`, `python_django_job`. Они уже записаны в `config/sources.json`.

Для получения новых постов бота нужно добавить в соответствующий канал с необходимыми правами. Одного имени в JSON недостаточно. Если вы не управляете каналом и не можете добавить бота, используйте следующий способ чтения истории.

Посты принимаются только от настроенных каналов. `/sources` показывает список, `/addchannel @name` и `/removechannel @name` меняют его в БД. После первого изменения **БД имеет приоритет над JSON**; список сохраняется при перезапуске. Эти команды не присоединяют бота или ваш аккаунт к каналу.

### Telegram: плановое чтение истории через свой аккаунт

Это отдельный доступ, не Telegram bot token. Получите собственные API credentials через [my.telegram.org → API development tools](https://core.telegram.org/api/obtaining_api_id) и внесите в локальный `.env`:

```dotenv
TELEGRAM_API_ID=YOUR_NUMERIC_API_ID
TELEGRAM_API_HASH=YOUR_API_HASH
TELEGRAM_SESSION=
```

В локальном терминале host выполните:

```powershell
uv sync --extra telegram-source
uv run python scripts/telegram_session.py
```

Введите номер, код Telegram и, если включена, 2FA **только в этот локальный терминал**, не в чат. Скрипт сохранит `TELEGRAM_SESSION` прямо в `.env` и не распечатает её. StringSession даёт доступ к вашему аккаунту: храните её как секрет, не публикуйте и не передавайте другим. Для отзыва сессии используйте настройки активных устройств Telegram.

Фоновый reader использует уже авторизованную сессию, читает только настроенные каналы и не вступает в новые. Для private channel ID нужен существующий доступ аккаунта; разрешённые private ID не открывают чужие каналы. Удалённый/недоступный канал отмечается ошибкой, остальные продолжают читаться. FloodWait сохраняет полную паузу на весь reader.

После изменения `.env` пересоздайте процессы:

```powershell
python scripts/deploy.py --with-worker --update --skip-build
```

Docker image уже содержит optional Telegram reader. На host extra нужен для интерактивного setup; `.env` не включается в image.

### Карьерные доски компаний

В `company_boards` в `config/sources.json` подключены проверенные Greenhouse-доски Canonical, Binance и Xometry Europe. Поддерживаются официальные публичные APIs Greenhouse, Lever и Ashby. Добавляйте только известные board IDs из действительных карьерных страниц компаний. Текущая проверенная конфигурация и ограничения: [SOURCES.md](SOURCES.md).

Форма записи, **не включённый пример компании**:

```json
{
  "kind": "ashby",
  "board": "YOUR_REAL_BOARD_ID",
  "company": "Реальное название компании"
}
```

`kind` принимает `greenhouse`, `lever` или `ashby`; `board` — идентификатор, не URL. Компания в этой записи задаётся владельцем конфигурации и отображается как указанная вами компания. Проверяйте, что board ей действительно принадлежит. Новая конфигурация подхватится при следующем сборе; можно вызвать защищённый `/api/v1/collect`.

### LinkedIn через поисковый индекс

Добавьте `BRAVE_SEARCH_API_KEY` в `.env`, затем в `config/sources.json` установите `linkedin_search_enabled=true` и проверьте `linkedin_queries`. В текущей конфигурации флаг включён; без ключа источник не создаётся. Для ключа нужен аккаунт [Brave Search API](https://api-dashboard.search.brave.com/documentation/services/web-search).

```dotenv
BRAVE_SEARCH_API_KEY=YOUR_BRAVE_SEARCH_API_KEY
BRAVE_REQUEST_LIMIT=800
BRAVE_COLLECTION_INTERVAL_HOURS=24
BRAVE_SEARCH_MAX_PAGES=1
```

Сервис обращается к официальному поисковому API, а не скачивает LinkedIn. Он видит только публичные индексируемые ссылки/snippets, без гарантии полноты и актуальности вакансии. Даже повторно найденная ссылка может вести на закрытую позицию. Дата индекса не становится датой публикации.

После изменения `.env` пересоздайте API/worker через штатное обновление. Обычный `docker compose restart` не перечитывает переменные окружения. Расход и время следующего LinkedIn-сбора доступны в защищённом `/api/v1/sources`; краткий счётчик — в `/sources` бота. Сбор остальных источников остаётся ежечасным. Лимит Brave общий для всех экземпляров с этой БД; дополнительные базы и другие приложения с тем же ключом в этот счётчик не входят. Не удаляйте `application_settings.brave_request_budget` и не заменяйте рабочую БД пустой для сброса лимита.

После добавления ключа пересоздайте api/worker, как для изменения любой переменной `.env`. В `/sources` и `/api/v1/sources` проверяйте, что настройка действительно включена и ключ распознан.

### Неизвестные даты публикации

HH/Telegram и другие источники с настоящей датой сохраняют её. Если API компании/поисковый результат не сообщает публикацию, `published_at=null`; `updated_at` источника не подменяет публикацию. Возраст такой записи считается от первого обнаружения, которое upsert не сбрасывает. Это не гарантирует, что сама вакансия новая. Источник и неопределённость видны при выдаче.

## 5. Проверить сбор и доставку

Через `/sources`, `/stats`, `/status` и `/api/v1/collections` проверьте подключение, результаты и свежесть. Все `/api/v1/*` требуют заголовок `X-Admin-API-Key`; ключ не помещайте в URL.

В Swagger `/docs` ключ вводится в поле соответствующего заголовка защищённого запроса. Порядок ручной проверки:

1. `GET /api/v1/sources` — источники и статус credentials без значений секретов.
2. `POST /api/v1/collect` — реальный сбор; `already_running` означает, что другой сбор ещё выполняется.
3. `GET /api/v1/collections` и `GET /api/v1/vacancies?sort=best&limit=5` — история и результаты.
4. `POST /api/v1/notifications/test` — **действительно отправляет** тестовое сообщение вашему Telegram-аккаунту.
5. Бот: `/random`, `/latest`, `/best`, `/pause`, `/resume`; затем ближайшее настроенное окно.

Test endpoint не зависит от паузы автоуведомлений. Не настраивайте низкий порог лишь для получения любых сообщений: пустой пул при строгих условиях — корректное состояние.

## 6. Тесты и эксплуатация

Полный набор с отдельным временным PostgreSQL, без использования рабочей БД и без реальных внешних отправок:

```powershell
docker compose --profile test run --rm --build tests
docker compose --profile test stop test-db
```

`test-db` — отдельный Compose-сервис с tmpfs, тестовой БД `jobradar_test` и тестовыми credentials. Никогда не направляйте тесты на рабочую `db`. Фактический результат последнего прогона — в [VERIFICATION.md](VERIFICATION.md), без необходимости полагаться на устаревшее число в инструкции.

Обычные операции:

```powershell
docker compose ps
docker compose logs --tail=100 api worker
docker compose exec worker python -m jobradar.worker_health
docker compose stop worker
docker compose start worker
```

Контейнерные логи ограничены `10m × 3` файла на сервис. `restart: unless-stopped` восстанавливает завершившиеся процессы при работающем Engine. Статус `unhealthy` сам по себе не перезапускает контейнер. При SIGTERM worker прекращает новую работу, ждёт активные операции до 40 секунд и отменяет оставшиеся до закрытия клиентов; Compose даёт 60 секунд.

После **изменения кода**:

```powershell
python scripts/deploy.py --with-worker --update
```

Сборка выполняется до остановки текущих процессов. Затем обновление останавливает только api/worker этого проекта, применяет миграции и запускает сервисы с проверками. При работающем боте сохраняйте `--with-worker`; обновление без него оставит worker остановленным. `--skip-build` используйте только при неизменившемся image, например после редактирования `.env`.

`docker compose restart` не перечитывает container environment; используйте deployment/update для новых секретов. Не масштабируйте worker и не запускайте тот же bot token в другой независимой установке.

При TelegramForbiddenError проверьте ID, блокировку и `/start`. При 403 от HH проверьте разрешения токена и доступность API. История источников и безопасные типы ошибок доступны через API/логи. Не переводите `sent` обратно в `queued`: это отправит дубль. `failed` означает необходимость проверки оператором.

## 7. Backup

Для обычного обновления не нужен `docker compose down -v`: флаг `-v` удаляет рабочий volume с БД. Храните защищённый backup отдельно от компьютера и регулярно проверяйте восстановление.

Custom-format dump безопасно записать внутри контейнера и скопировать как файл — это работает и в PowerShell без бинарного shell redirect:

```powershell
New-Item -ItemType Directory -Force backups | Out-Null
docker compose exec -T db pg_dump -U jobradar -d jobradar -Fc -f /tmp/jobradar.dump
docker compose cp db:/tmp/jobradar.dump backups/jobradar.dump
docker compose exec -T db rm /tmp/jobradar.dump
```

Архив содержит вакансии, настройки и историю доставок. Делайте версионные копии, не перезаписывая единственный backup. `.env` сохраняйте отдельно с ограниченным доступом. Не копируйте работающий PGDATA как обычные файлы. [Документация PostgreSQL](https://www.postgresql.org/docs/17/backup-dump.html).

Проверка dump в отдельной пустой БД:

```powershell
docker compose cp backups/jobradar.dump db:/tmp/jobradar-restore.dump
docker compose exec db createdb -U jobradar jobradar_restore_check
docker compose exec db pg_restore -U jobradar -d jobradar_restore_check --no-owner /tmp/jobradar-restore.dump
docker compose exec db psql -U jobradar -d jobradar_restore_check -c "SELECT count(*) FROM vacancies;"
docker compose exec db rm /tmp/jobradar-restore.dump
```

Восстановление рабочей установки выполняйте с остановленными api/worker в новую пустую БД, затем согласованно обновите `DATABASE_URL` и конфигурацию deployment. Не восстанавливайте поверх активной рабочей БД. Старый backup может не содержать последних отправок, поэтому после disaster recovery возможны повторы.

## 8. Будущий VPS

Локальный Docker не продолжает поиск после выключения компьютера. Чтобы работать постоянно, позднее перенесите проект на Linux VPS с постоянным диском, Docker Engine/Compose, исходящим HTTPS к провайдерам, доступом Telegram MTProto при включённом reader, DNS и синхронизацией часов. Входящий webhook-порт не нужен: bot использует polling. Размер сервера выбирайте по фактической нагрузке и объёму БД.

Установка Docker на поддерживаемую Ubuntu: [официальная инструкция](https://docs.docker.com/engine/install/ubuntu/). Включите автозапуск Engine (`sudo systemctl enable --now docker`), разрешите нужный SSH-доступ и не публикуйте PostgreSQL или административный API наружу.

Перенесите исходники в `/opt/jobradar` через SFTP/архив либо будущий GitHub-репозиторий. Исключите `.env`, `.venv`, caches, dumps и Telegram session-файлы. Создайте отдельный серверный `.env` через bootstrap, перенесите необходимые секреты защищённым способом, затем выполните:

```bash
cd /opt/jobradar
python3 scripts/bootstrap_env.py
# Заполнить серверный .env и проверить config/*.json.
python3 scripts/deploy.py --with-worker
docker compose ps
```

Для переезда с сохранением истории восстановите проверенный dump в серверную БД до запуска worker. Остановите локальный worker прежде, чем включать серверный: один bot token не должен опрашиваться двумя установками.

API остаётся на localhost VPS. Для доступа используйте SSH tunnel, например `ssh -L 8088:127.0.0.1:8088 user@VPS`, с портом, соответствующим серверному `API_PORT`. После проверки сервисы работают detached и переживают выход из SSH, пока VPS/Engine доступны.

GitHub будет отдельным этапом после локального запуска. Коммитить можно исходники, миграции и конфигурацию без секретов; `.env`, session, backup и runtime-данные в репозиторий не добавляются.
