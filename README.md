# «Раньше» — precheck

Один сервис на FastAPI и SQLite. Расписание — синтетический YCLIENTS: клиника и барбершоп, один и тот же код. Фикстура только заполняет базу. Слот освобождается через два часа. В пул попадают клиенты с той же услугой, записанные не раньше чем через семь дней. Приглашения уходят всем сразу. Первый в этом прогоне отказывается в диалоге, второй соглашается и платит аванс бизнеса. Остальным агент пишет, что время занято.

Аванс читается из настройки бизнеса в SQLite. В демо это 5% цены услуги: у клиники 340.00 RUB от 6800.00, у барбершопа 120.00 RUB от 2400.00.

Канал — интерфейс. Если у клиента есть Telegram, реплики идут туда. Иначе одно SMS или письмо содержит ссылку на веб-чат этого же приложения, и дальнейший разговор остаётся на странице чата.

## Запуск

Из корня репозитория, после `python3 -m pip install -r requirements.txt`:

```bash
python3 -m ranshe
```

Команда поднимает приложение на временной базе SQLite, сама отменяет оба слота, проводит диалоги и учебную оплату через HTTP и печатает, кого спросили, сумму аванса и ссылку. `python3 -m ranshe clinic` или `python3 -m ranshe barbershop` прогоняет один бизнес.

Сервер для ручного просмотра:

```bash
python3 -m uvicorn ranshe.asgi:app --host 127.0.0.1 --port 8000
```

Проверка:

```bash
python3 -m unittest discover -s tests
```

## Эндпоинты

- `POST /yclients/appointments/{appointment_id}/cancel` — отмена записи в синтетическом YCLIENTS. Создаёт дело и сразу пишет всем из пула.
- `GET /chat/{dialogue_id}` — веб-чат для клиента без Telegram. Та же страница показывает переписку.
- `POST /chat/{dialogue_id}/messages` — реплика клиента, форма или JSON `{"text": "..."}`.
- `POST /payments/{payment_id}/confirm` — подтверждение оплаты. В сухом прогоне это учебная отметка, не статус ЮKassa `succeeded`. С живым токеном слот занимает только ответ `get_payment` со статусом `succeeded` и той же суммой.
- `GET /admin` — журнал дел и кнопки отмены слотов.
- `GET /admin/cases/{case_id}` — одно дело: пул, исключения, оплата, события.
- `GET /cases/{case_id}` — то же дело в JSON.
- `GET /yclients/appointments` — записи из SQLite.

На странице `/admin` кнопка «Отменить запись» вызывает отмену. В чате клиента, который согласился, кнопка «Подтвердить учебную оплату» вызывает callback.

## Сухой прогон, пока нет токенов

Без `YOOKASSA_MCP_TOKEN` платёж в ЮKassa не создаётся. В диалоге сумма аванса и ссылка на `dry-run.invalid` с пометкой `FAKE-NOT-A-CHARGE`. Списания нет. Страница оплаты не открывается.

Без `TELEGRAM_BOT_TOKEN` или `TELEGRAM_CHAT_ID` реплики Telegram остаются в журнале и не отправляются. SMS и почта в этом срезе тоже сухие: в первом сообщении есть ссылка на веб-чат приложения.

Если задать `YOOKASSA_MCP_TOKEN`, сервис вызывает MCP `create_payment` и сверяет сумму через `get_payment`, прежде чем ссылка попадёт в диалог. Тестовый магазин не умеет счета, поэтому инструменты счетов не вызываются. Учебное подтверждение без живой оплаты не называет статус `succeeded`.

`OPENAI_API_KEY` или `LLM_API_KEY` нужен только для неясной фразы клиента. «Не смогу» и «беру» разбираются без модели.

## Эмулятор YCLIENTS

Живой кабинет разработчика для этого среза не нужен. Эмулятор говорит на тех же путях, что `https://api.yclients.ru`: компания, услуги, сотрудники, клиенты, записи, `book_dates`, `book_times` и `hooks_settings`. Внутри SQLite с клиникой и барбершопом из фикстуры. Отмена записи шлёт вебхук `resource=record`, который уже принимает приложение.

Из корня репозитория, в отдельном процессе:

```bash
python -m ranshe.yclients_emulator
```

Журнал: `http://127.0.0.1:8001/`. Кнопка «Отменить запись» снимает слот и пишет событие в лог на этой же странице. Лог обновляется сам: метод, путь, заголовки с замаскированными токенами, тело запроса и исходящий вебхук.

Приложение смотрит на эмулятор, если заданы переменные. Диалог по-прежнему разбирает GigaChat или локальные фразы. Через API уходят только чтение расписания и запись переноса.

```bash
YCLIENTS_BASE_URL=http://127.0.0.1:8001 \
YCLIENTS_PARTNER_TOKEN=emulator-partner \
YCLIENTS_USER_TOKEN=emulator-user \
YCLIENTS_COMPANIES=clinic-svetlaya=997441,barbershop-ugol=88001 \
python -m uvicorn ranshe.asgi:app --host 127.0.0.1 --port 8000
```

Без этих переменных расписание остаётся в SQLite приложения, как в precheck. Для боевого YCLIENTS меняется только базовый адрес и токены: `YCLIENTS_BASE_URL=https://api.yclients.ru`. Партнёрский токен и пользовательский токен в репозиторий не кладутся. У эмулятора без переменных окружения локальные значения `emulator-partner`, `emulator-user` и логин `demo@ranshe.invalid`. Порт эмулятора — `YCLIENTS_EMULATOR_PORT` (по умолчанию 8001). Куда слать вебхук — `YCLIENTS_EMULATOR_WEBHOOK` (по умолчанию `http://127.0.0.1:8000/yclients/webhook`).

Процесс эмулятора всегда слушает корень (`/` и `/api/v1/…`), поэтому `YCLIENTS_BASE_URL` не содержит префикс. Если nginx публикует журнал под `/yclients/`, он снимает этот префикс и передаёт `X-Forwarded-Prefix: /yclients`. Тот же префикс можно задать `YCLIENTS_EMULATOR_ROOT_PATH=/yclients`. Ссылки филиалов, форма даты, кнопка «Отменить запись», редирект и опрос `/journal/feed` тогда остаются под префиксом. Стенд описан в `deploy/README.md`.

Проверка, включая контракт клиента и сквозной путь через эмулятор:

```bash
python -m unittest discover -s tests
```

## GigaChat для ответов клиентов

Скопируйте `.env.example` в `.env` в корне проекта. Заполните `GIGACHAT_CLIENT_ID` и `GIGACHAT_CLIENT_SECRET` из кабинета Сбера или передайте готовый Authorization Key через `GIGACHAT_CREDENTIALS`. Системное окружение имеет приоритет над одноимёнными значениями файла. Для общего стенда задайте ключ в закрытых секретах серверного процесса. Локальный `.env` исключён из Git.

Для команды в GitHub Codespaces администратор репозитория добавляет Authorization Key под именем `GIGACHAT_CREDENTIALS` в [Settings → Secrets and variables → Codespaces](https://github.com/xKARASb/YoMoneyVibeHack/settings/secrets/codespaces). Создайте codespace из ветки `feature/gigachat-chat` или остановите и снова запустите уже созданный для этой ветки. Сервер прочитает ключ из окружения.

По умолчанию используются `GigaChat-2` и `GIGACHAT_API_PERS`. Тип проекта можно изменить через `GIGACHAT_SCOPE`, модель через `GIGACHAT_MODEL`. OAuth-токен кешируется. Клиент проверяет TLS и использует публичный [корневой сертификат НУЦ](https://developers.sber.ru/docs/ru/gigachat/certificates). Дополнительный PEM задаётся в `GIGACHAT_CA_BUNDLE`.

Из корня проекта в PowerShell или Bash:

```sh
python -m pip install -r requirements.txt
python -m unittest discover -s tests
python -m ranshe.check_gigachat
python -m uvicorn ranshe.asgi:app --host 127.0.0.1 --port 8000
```

Команда `ranshe.check_gigachat` отправляет одну синтетическую фразу через тот же обработчик модели, что используется чатом. При корректном ответе выводится `decline`. После запуска сервера откройте `http://127.0.0.1:8000/admin`. В Codespaces откройте порт `8000` во вкладке **Ports** и добавьте `/admin` к адресу. Чтобы проверить полный сценарий, отмените демо-запись и откройте диалог клиента.

Без явного выбора провайдера ключ GigaChat имеет приоритет, затем используются настройки OpenAI, затем локальные правила. `LLM_PROVIDER=openai` и `LLM_PROVIDER=demo` позволяют выбрать режим явно. Даже при подключённом GigaChat однозначные фразы обрабатываются локально. Чтобы проверить именно вызов модели в веб-чате, отправьте «Сегодня у меня другие планы, пожалуйста, сохраните прежнюю дату». Журнал читает сохранённое решение из SQLite и не расходует токены на повторную классификацию.

[Выбор модели](https://developers.sber.ru/docs/ru/gigachat/guides/selecting-a-model) · [OAuth](https://developers.sber.ru/docs/ru/gigachat/api/reference/rest/gigachat-api) · [Структурированный ответ](https://developers.sber.ru/docs/ru/gigachat/guides/structured-output)
