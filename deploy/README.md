# Стенд «Раньше»

Публичное имя — `yokassahack.xkarasb.space`. Порт 80 отвечает проверке сертификата и перенаправляет всё остальное на HTTPS. Порт 443 спрашивает базовый пароль команды и проксирует приложение. Сертификат выпущен Certbot (`certbot --nginx`) и лежит в `/etc/letsencrypt/live/yokassahack.xkarasb.space/`. Продление делает уже включённый таймер `ranshe-cert-renew.timer`.

nginx передаёт приложению `Host: yokassahack.xkarasb.space` и `X-Forwarded-Proto: https`. Ссылки на веб-чат собираются из `request.base_url`, поэтому они начинаются с `https://yokassahack.xkarasb.space`. Ссылка на оплату приходит от ЮKassa, отдельного return URL у этого среза нет.

| Адрес | Куда |
| --- | --- |
| `https://yokassahack.xkarasb.space/` | редирект на `/studio` |
| `https://yokassahack.xkarasb.space/admin`, `/admin/cases/…`, `/yclients/` | собранная React-панель из `dist/` |
| `https://yokassahack.xkarasb.space/service/…` | приложение, префикс `/service` снимается |
| `https://yokassahack.xkarasb.space/journal-api/…` | эмулятор, префикс `/journal-api` снимается |
| `https://yokassahack.xkarasb.space/chat/…`, `/payments/…`, `/yclients/webhook`, `/yclients/appointments`, `/studio` | приложение напрямую |
| `https://yokassahack.xkarasb.space/health` | без пароля |

Сборка панели: `sh deploy/build-spa.sh` из корня репозитория. Готовые файлы копируются в `/var/www/ranshe-admin` (nginx не читает домашний каталог). `dist/` не коммитится.

Приложение ходит в эмулятор по `YCLIENTS_BASE_URL=http://127.0.0.1:8001`. Эмулятор шлёт вебхук на `http://127.0.0.1:8000/yclients/webhook`. Снаружи API эмулятора не публикуется: наружу выведены страница, форма отмены и опрос журнала запросов.

Секреты лежат в `~/.config/ranshe/server.env` (режим 600). В git их нет. `deploy.sh` дописывает недостающие ключи из `deploy/.env.example` и не затирает уже заданные значения. Пустые `YOOKASSA_*` и `TELEGRAM_*` оставляют сухой прогон.

Обновление из корня репозитория на сервере:

```sh
sh deploy/deploy.sh
```

# Публичный стенд «Раньше»

Журнал открывается по адресу [https://153.51.170.177/admin](https://153.51.170.177/admin). nginx принимает HTTPS и запрашивает логин и пароль команды. Проверка `/health` открыта. FastAPI слушает `127.0.0.1:8000`, SQLite хранится в `/home/egorka/.local/share/ranshe/ranshe.sqlite`.

## Обновление работающего стенда

Войдите на ВМ по SSH под пользователем `egorka`. Из чистой рабочей копии обновите ветку и проверьте приложение перед перезапуском. Для ранее развёрнутой версии используются те же база и файл окружения.

```sh
set -e
cd ~/ranshe
git switch feature/gigachat-chat
git pull --ff-only origin feature/gigachat-chat
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m unittest discover -s tests
sudo systemctl restart ranshe
curl -fsS --retry 10 --retry-connrefused --retry-delay 1 https://153.51.170.177/health
```

Чтобы проверить живую генерацию отдельно, выполните в каталоге приложения:

```sh
(set -a; . ~/.config/ranshe/server.env; .venv/bin/python -m ranshe.check_gigachat)
```

## Развёртывание на чистой Ubuntu

Конфигурации в этом каталоге соответствуют пользователю `egorka` и IP `153.51.170.177`. При переносе измените адрес и пути в конфигурациях и запросите сертификат для нового IP. Для внешних клиентов и проверки сертификата нужны входящие TCP 80 и 443.

1. Установите `git`, `python3-venv`, `nginx` и `apache2-utils`. Склонируйте нужную ветку в `~/ranshe`, создайте окружение через `python3 -m venv .venv` и установите зависимости из `requirements.txt`. Следующие команды выполняются из корня репозитория.
2. Создайте серверный файл окружения и каталог базы. Укажите в файле `LLM_PROVIDER=gigachat` и `GIGACHAT_CREDENTIALS` либо пару `GIGACHAT_CLIENT_ID` и `GIGACHAT_CLIENT_SECRET`. По умолчанию используются `GigaChat-2` и `GIGACHAT_API_PERS`.

   ```sh
   install -d -m 700 ~/.config/ranshe ~/.local/share/ranshe
   (umask 077; touch ~/.config/ranshe/server.env)
   chmod 600 ~/.config/ranshe/server.env
   nano ~/.config/ranshe/server.env
   sudo install -m 644 deploy/systemd/ranshe.service /etc/systemd/system/
   sudo systemctl daemon-reload
   sudo systemctl enable --now ranshe.service
   ```

3. Задайте отдельный пароль веб-интерфейса, включите HTTP для проверки владения IP и установите Certbot с поддержкой IP-сертификатов.

   ```sh
   sudo touch /etc/nginx/ranshe.htpasswd
   sudo chown root:www-data /etc/nginx/ranshe.htpasswd
   sudo chmod 640 /etc/nginx/ranshe.htpasswd
   sudo htpasswd -B /etc/nginx/ranshe.htpasswd egorka
   sudo install -d -m 755 /var/www/ranshe-acme/.well-known/acme-challenge
   sudo install -m 644 deploy/nginx/ranshe-http /etc/nginx/sites-available/
   sudo ln -sfn /etc/nginx/sites-available/ranshe-http /etc/nginx/sites-enabled/ranshe-http
   sudo nginx -t && sudo systemctl reload nginx
   sudo python3 -m venv /opt/ranshe-certbot
   sudo /opt/ranshe-certbot/bin/pip install 'certbot>=5.4,<7'
   sudo /opt/ranshe-certbot/bin/certbot certonly --preferred-profile shortlived \
     --webroot -w /var/www/ranshe-acme --ip-address 153.51.170.177 --cert-name ranshe-public
   ```

4. Включите HTTPS и таймер обновления. После успешного продления сертификата Certbot проверит конфигурацию и перезагрузит nginx.

   ```sh
   sudo install -m 644 deploy/nginx/ranshe-origin.conf /etc/nginx/conf.d/
   sudo install -m 644 deploy/nginx/ranshe-https /etc/nginx/sites-available/
   sudo ln -sfn /etc/nginx/sites-available/ranshe-https /etc/nginx/sites-enabled/ranshe-https
   sudo nginx -t && sudo systemctl reload nginx
   sudo install -D -m 755 deploy/reload-nginx.sh /etc/letsencrypt/renewal-hooks/deploy/ranshe-nginx
   sudo install -m 644 deploy/systemd/ranshe-cert-renew.* /etc/systemd/system/
   sudo systemctl daemon-reload
   sudo systemctl enable --now ranshe-cert-renew.timer
   sudo /opt/ranshe-certbot/bin/certbot renew --cert-name ranshe-public --dry-run --run-deploy-hooks
   ```

Проверьте адрес с другого компьютера. Для `/health` ожидается HTTP 200, для `/admin` без входа — 401. После входа в журнал откройте диалог демо-записи и отправьте «Сегодня у меня другие планы, пожалуйста, сохраните прежнюю дату». В журнале должен появиться отказ.
