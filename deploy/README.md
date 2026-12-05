# Стенд «Раньше»

Публичное имя — `yokassahack.xkarasb.space`. Порт 80 отвечает проверке сертификата и перенаправляет всё остальное на HTTPS. Порт 443 спрашивает базовый пароль команды и проксирует приложение. Сертификат выпущен Certbot (`certbot --nginx`) и лежит в `/etc/letsencrypt/live/yokassahack.xkarasb.space/`. Продление делает уже включённый таймер `ranshe-cert-renew.timer`.

nginx передаёт приложению `Host: yokassahack.xkarasb.space` и `X-Forwarded-Proto: https`. Ссылки на веб-чат собираются из `request.base_url`, поэтому они начинаются с `https://yokassahack.xkarasb.space`. Ссылка на оплату приходит от ЮKassa, отдельного return URL у этого среза нет.

| Адрес | Куда |
| --- | --- |
| `https://yokassahack.xkarasb.space/` | редирект на `/admin` |
| `https://yokassahack.xkarasb.space/admin` | панель приложения, `127.0.0.1:8000` |
| `https://yokassahack.xkarasb.space/chat/…`, `/payments/…`, `/yclients/webhook`, `/yclients/appointments` | то же приложение |
| `https://yokassahack.xkarasb.space/yclients/` | журнал эмулятора, `127.0.0.1:8001` |
| `https://yokassahack.xkarasb.space/health` | без пароля |

Приложение ходит в эмулятор по `YCLIENTS_BASE_URL=http://127.0.0.1:8001`. Эмулятор шлёт вебхук на `http://127.0.0.1:8000/yclients/webhook`. Снаружи API эмулятора не публикуется: наружу выведены страница, форма отмены и опрос журнала запросов.

Секреты лежат в `~/.config/ranshe/server.env` (режим 600). В git их нет. `deploy.sh` дописывает недостающие ключи из `deploy/.env.example` и не затирает уже заданные значения. Пустые `YOOKASSA_*` и `TELEGRAM_*` оставляют сухой прогон.

Обновление из корня репозитория на сервере:

```sh
sh deploy/deploy.sh
```
