# Запуск frontend «Раньше»

Frontend работает на Vite + React + TypeScript и проксирует запросы к двум сервисам backend:
- `/service/*` → сервис «Раньше» (`RANSHE_URL`, по умолчанию `http://127.0.0.1:8000`)
- `/journal-api/*` → эмулятор YCLIENTS (`JOURNAL_URL`, по умолчанию `http://127.0.0.1:8001`)

---

## 1. Быстрый старт с локальным backend

### Шаг 1. Запустите backend (если ещё не запущен)
В корне репозитория установите зависимости Python и запустите оба сервиса в отдельных терминалах:

```bash
# Терминал 1: сервис «Раньше» (порт 8000)
python3 -m ranshe
```

```bash
# Терминал 2: эмулятор YCLIENTS (порт 8001)
python3 -m ranshe.yclients_emulator
```

Проверьте, что сервисы отвечают:
```bash
curl http://127.0.0.1:8000/health
# {"status":"ok"}
```

### Шаг 2. Установите зависимости и запустите frontend
```bash
npm install
npm run dev -- --port 5173
```

После запуска откройте в браузере:
- **Админ-панель:** http://127.0.0.1:5173/admin
- **Эмулятор YCLIENTS:** http://127.0.0.1:5173/yclients/?company_id=88001&date=2026-12-05

---

## 2. Подключение к другому адресу backend

Если backend запущен на других портах или на удалённом сервере, передайте адреса через переменные окружения `RANSHE_URL` и `JOURNAL_URL`:

```bash
RANSHE_URL=http://127.0.0.1:8000 JOURNAL_URL=http://127.0.0.1:8001 npm run dev -- --port 5173
```

---

## 3. Production-сборка

```bash
npm run build
```

Готовые статические файлы собираются в директорию `dist/`. Для корректной работы в production веб-сервер (например, nginx) должен:
1. Проксировать `/service/` на адрес сервиса «Раньше» (с удалением префикса `/service`).
2. Проксировать `/journal-api/` на адрес эмулятора YCLIENTS (с удалением префикса `/journal-api`).
3. Отдавать `index.html` для SPA-маршрутов `/admin`, `/admin/cases/*` и `/yclients/`.
