# Запуск

## 1. Бот в Discord (discord.com/developers/applications)
- New Application → Bot → Reset Token (это DISCORD_TOKEN, никому не показывайте). Privileged Intents не нужны.
- OAuth2 → URL Generator: scopes `bot`, `applications.commands`; права: View Channels, Send Messages, Attach Files,
  Read Message History, Send Polls, Mention Everyone (чтобы пинговать любую роль).
- Добавьте бота по ссылке на все 6 серверов.

## 2. Шестой сервер
Создайте два приватных канала: «управление» и «хранилище». Дайте боту в них доступ.
В хранилище ничего не удаляйте: там лежит config.json.
Включите режим разработчика в Discord и скопируйте ID (ПКМ → Копировать ID).

## 3. Render
Залейте bot.py и requirements.txt в GitHub → New → Web Service.
- Build Command: `pip install -r requirements.txt`
- Start Command: `python bot.py`
- Environment: DISCORD_TOKEN, CONTROL_GUILD_ID (ID 6-го сервера), CONTROL_CHANNEL_ID, STORAGE_CHANNEL_ID,
  ADMIN_IDS (ваш ID; несколько через запятую), PYTHON_VERSION=3.12.8

Бесплатный тариф: настройте на uptimerobot.com (или аналоге) запрос адреса сервиса каждые 5 минут.

## 4. Команды (в канале управления)
- /настроить сервер канал роль — для каждого из 5 серверов
- /текст [сервер] — редактировать текст и опрос
- /общий_текст сервер — убрать отдельный текст
- /расписание — время, часовой пояс, длительность опроса
- /включить сервер — вкл/выкл субботнюю рассылку
- /предпросмотр, /статус
- /отправить [сервер] — принудительная рассылка с подтверждением
