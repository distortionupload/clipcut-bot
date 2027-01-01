# ✂️ ClipCut — Telegram-бот

Скачивает видео и звук по ссылке прямо в Telegram: YouTube, VK, RuTube, TikTok, Instagram, X и [ещё тысячи сайтов](https://github.com/yt-dlp/yt-dlp/blob/master/supportedsites.md). Управление — в чате или в Mini App.

- видео в нужном качестве или mp3;
- целиком, отрезком по времени (`1:20-2:45`) или по главам YouTube;
- несколько отрезков через запятую (`1:20-2:45, 5:00-6:10`) склеивает в один файл;
- отрезки и главы YouTube качаются на полной скорости;
- отмена на любом этапе: скачивание, перевод, вырезание рекламы, нарезка, отправка;
- до 10 ссылок в одном сообщении;
- вырезает вшитую рекламу на YouTube по разметке [SponsorBlock](https://sponsor.ajay.app);
- если YouTube временно не пускает бота, сам повторяет попытку примерно через 10, 30 и 60 минут;
- по ссылке YouTube Music вместо клипа по возможности находит трек с обложкой;
- переводит на русский: закадровая озвучка Яндекса через [vot-cli](https://github.com/FOSWLY/vot-cli), обычные или живые голоса;
- файлы до 2000 МБ; то, что больше, — ссылкой или частями.

Веб-версия для домашней сети: [clipcut-web](https://github.com/distortionupload/clipcut-web).

## Установка

Нужен Linux-сервер с Docker, токен от [@BotFather](https://t.me/BotFather) и ключи `api_id` / `api_hash` с [my.telegram.org](https://my.telegram.org).

```bash
git clone https://github.com/distortionupload/clipcut-bot.git && cd clipcut-bot
cp .env.example .env && cp tg-bot-api.env.example tg-bot-api.env
chmod 600 .env tg-bot-api.env
nano .env             # BOT_TOKEN и остальное
nano tg-bot-api.env   # TELEGRAM_API_ID и TELEGRAM_API_HASH
docker compose up -d --build
```

Если бот раньше работал через обычный api.telegram.org, один раз вызовите для него метод [logOut](https://core.telegram.org/bots/api#logout), иначе локальный сервер не будет получать сообщения.

**Mini App.** Страница слушает `127.0.0.1:8090`. Поставьте перед ней HTTPS-прокси (Caddy, nginx) и укажите адрес в `WEBAPP_URL`. Без этого работает только чат.

**Доступ.** Впишите свой Telegram ID в `ALLOWED_USERS`: с пустым значением ботом сможет пользоваться любой.

Остальные настройки описаны в `.env.example`.

## Обслуживание

```bash
docker compose logs -f clipcut
# обновить yt-dlp, когда сайты перестают качаться
docker compose exec -u root clipcut pip install -U "yt-dlp[default]" deno && docker compose restart clipcut
```

## Важно

- Для перевода ссылка на видео, а иногда и его звук отправляются Яндексу. Доступ к переводу неофициальный и может перестать работать.
- `.env` и `tg-bot-api.env` содержат секреты, в репозиторий они не попадают.
- Скачивайте только то, на что у вас есть права.
