import asyncio, io, json, os
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import discord
from aiohttp import web
from discord import app_commands
from discord.ext import tasks

TOKEN = os.environ["DISCORD_TOKEN"]
CONTROL_GUILD_ID = int(os.environ["CONTROL_GUILD_ID"])
CONTROL_CHANNEL_ID = int(os.environ["CONTROL_CHANNEL_ID"])
STORAGE_CHANNEL_ID = int(os.environ["STORAGE_CHANNEL_ID"])
ADMIN_IDS = {int(x) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip()}
CONTROL = discord.Object(id=CONTROL_GUILD_ID)
NO_PING = discord.AllowedMentions.none()

DEFAULTS = {
    "time": "18:00", "tz": "Europe/Moscow", "hours": 24,
    "texts": {
        "message": "{роль} **Опрос на 24 часа. Выберите один вариант ниже.**\n"
                   "**Ответ:** `✅ Требуется` = Заготовленный вопрос",
        "question": "Требуется ли вашей фракции собрание с кураторами на этой неделе?",
        "yes": "Требуется",
        "no": "Не требуется",
    },
    "user": 0,     # кого отмечать в итогах, если у сервера не задан свой
    "guilds": {},  # id -> {channel, role, enabled, texts, last_auto, thread, user}
    "polls": {},   # id сообщения -> {guild, channel, ends}: опросы, ждущие итогов
    "mail": {},    # номер -> {day, time, guild, channel, text, last}: сообщения по расписанию
    "mail_id": 0,
}
DAYS = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]


def allowed(i: discord.Interaction) -> bool:
    if i.guild_id != CONTROL_GUILD_ID or i.channel_id != CONTROL_CHANNEL_ID:
        return False
    return i.user.id in ADMIN_IDS if ADMIN_IDS else i.permissions.administrator


class Tree(app_commands.CommandTree):
    async def interaction_check(self, i):
        if allowed(i):
            return True
        await i.response.send_message("Нет доступа: команды работают только в канале управления.", ephemeral=True)
        return False


class Bot(discord.Client):
    def __init__(self):
        super().__init__(intents=discord.Intents.default())
        self.tree = Tree(self)
        self.cfg = json.loads(json.dumps(DEFAULTS))
        self.lock = asyncio.Lock()

    async def setup_hook(self):
        app = web.Application()
        app.router.add_get("/", lambda r: web.Response(text="OK"))
        runner = web.AppRunner(app)
        await runner.setup()
        await web.TCPSite(runner, "0.0.0.0", int(os.getenv("PORT", 10000))).start()
        await self.load()
        await self.tree.sync(guild=CONTROL)
        self.scheduler.start()
        self.results.start()
        self.mailer.start()

    # ---------- настройки хранятся файлом в канале Discord ----------
    async def stored(self):
        channel = await self.fetch_channel(STORAGE_CHANNEL_ID)
        found = [m async for m in channel.history(limit=50)
                 if m.author.id == self.user.id and m.attachments
                 and m.attachments[0].filename == "config.json"]
        return channel, found

    async def load(self):
        # любая ошибка здесь остановит запуск, чтобы не затереть настройки пустыми
        _, found = await self.stored()
        if found:
            self.cfg.update(json.loads(await found[0].attachments[0].read()))

    async def save(self):
        async with self.lock:
            channel, old = await self.stored()
            data = json.dumps(self.cfg, ensure_ascii=False, indent=2).encode()
            await channel.send(file=discord.File(io.BytesIO(data), "config.json"))
            for m in old:
                await m.delete()

    # ---------- отправка ----------
    def entry(self, gid):
        return self.cfg["guilds"].setdefault(
            str(gid), {"channel": 0, "role": 0, "enabled": True, "texts": None, "last_auto": ""})

    def build(self, gid):
        e = self.cfg["guilds"].get(str(gid), {}) if gid else {}
        t = e.get("texts") or self.cfg["texts"]
        mention = f"<@&{e['role']}>" if e.get("role") else ""
        poll = discord.Poll(question=t["question"], duration=timedelta(hours=self.cfg["hours"]))
        poll.add_answer(text=t["yes"], emoji="✅")
        poll.add_answer(text=t["no"], emoji="❌")
        return t["message"].replace("{роль}", mention).strip(), poll

    async def deliver(self, gid) -> str:
        """Отправляет в один сервер и возвращает строку отчёта."""
        guild = self.get_guild(int(gid))
        if not guild:
            return f"❌ `{gid}`: бота нет на этом сервере"
        e = self.entry(gid)
        channel = guild.get_channel(e["channel"])
        if not channel:
            return f"❌ {guild.name}: канал не настроен"
        p = channel.permissions_for(guild.me)
        if not (p.view_channel and p.send_messages and p.send_polls):
            return f"❌ {guild.name}: нет прав (видеть канал, писать, создавать опросы)"
        note = ""
        if e["role"]:
            role = guild.get_role(e["role"])
            if not role:
                note = " (⚠️ роль не найдена)"
            elif not (role.mentionable or p.mention_everyone):
                note = " (⚠️ роль не получит уведомление: нет права упоминать)"
        try:
            content, poll = self.build(gid)
            msg = await channel.send(content, poll=poll,
                                     allowed_mentions=discord.AllowedMentions(roles=True, everyone=False))
        except discord.HTTPException as ex:
            return f"❌ {guild.name}: {ex.text}"
        self.track(gid, msg)
        try:
            await self.save()
        except discord.HTTPException as ex:
            note += f" (⚠️ не удалось сохранить опрос для итогов: {ex.text})"
        if not e.get("thread"):
            note += " (⚠️ ветка для итогов не задана)"
        return f"✅ {guild.name} → #{channel.name}{note}"

    def active(self):
        return [g for g, e in self.cfg["guilds"].items() if e["enabled"] and e["channel"]]

    # ---------- сообщения по расписанию ----------
    async def post(self, gid, mail) -> str:
        guild = self.get_guild(int(gid))
        if not guild:
            return f"❌ `{gid}`: бота нет на этом сервере"
        e = self.entry(gid)
        channel = guild.get_channel(mail["channel"] or e["channel"])
        if not channel:
            return f"❌ {guild.name}: канал не настроен"
        mention = f"<@&{e['role']}>" if e["role"] else ""
        try:
            await channel.send(mail["text"].replace("{роль}", mention),
                               allowed_mentions=discord.AllowedMentions(roles=True, everyone=False))
        except discord.HTTPException as ex:
            return f"❌ {guild.name}: {ex.text}"
        return f"✅ {guild.name} → #{channel.name}"

    @tasks.loop(seconds=30)
    async def mailer(self):
        try:
            now = datetime.now(ZoneInfo(self.cfg["tz"]))
            today = now.date().isoformat()
            for num, mail in list(self.cfg["mail"].items()):
                h, m = map(int, mail["time"].split(":"))
                start = now.replace(hour=h, minute=m, second=0, microsecond=0)
                if (num not in self.cfg["mail"] or mail["day"] != now.weekday() or mail["last"] == today
                        or not start <= now < start + timedelta(hours=3)):
                    continue
                mail["last"] = today
                await self.save()  # отметка до отправки защищает от дублей
                targets = [mail["guild"]] if mail["guild"] else self.active()
                report = [await self.post(g, mail) for g in targets]
                control = await self.fetch_channel(CONTROL_CHANNEL_ID)
                await control.send((f"Сообщение №{num}:\n" + "\n".join(report or ["нет настроенных серверов"]))[:2000])
        except Exception as ex:
            print("mailer error:", repr(ex))

    @mailer.before_loop
    async def before_mailer(self):
        await self.wait_until_ready()

    # ---------- итоги опросов ----------
    def track(self, gid, msg):
        ends = msg.poll.expires_at or discord.utils.utcnow() + msg.poll.duration
        self.cfg["polls"][str(msg.id)] = {
            "guild": str(gid), "channel": msg.channel.id, "ends": ends.timestamp()}

    async def adopt(self):
        """Берёт на учёт ещё идущие опросы, отправленные до обновления бота."""
        added = 0
        for gid, e in list(self.cfg["guilds"].items()):
            guild = self.get_guild(int(gid))
            channel = guild and guild.get_channel(e["channel"])
            if not channel:
                continue
            try:
                async for m in channel.history(limit=200):
                    if (m.author.id == self.user.id and m.poll and m.poll.expires_at
                            and m.poll.expires_at > discord.utils.utcnow()
                            and str(m.id) not in self.cfg["polls"]):
                        self.track(gid, m)
                        added += 1
            except discord.HTTPException as ex:
                print("adopt error:", gid, repr(ex))
        if added:
            await self.save()

    def summary(self, gid, poll, user_id):
        guild = self.get_guild(int(gid))
        answers = poll.answers
        best = max((a.vote_count for a in answers), default=0)
        leaders = [a.text for a in answers if a.vote_count == best]
        if not best:
            verdict = "никто не проголосовал"
        elif len(leaders) > 1:
            verdict = "ничья"
        else:
            verdict = leaders[0]
        lines = [f"<@{user_id}>"] if user_id else []
        lines.append(f"📊 **Итоги опроса: {guild.name if guild else gid}**")
        lines.append(f"> {poll.question}")
        lines += [f"{a.emoji or '•'} {a.text}: **{a.vote_count}**" for a in answers]
        lines.append(f"Итог: **{verdict}**")
        return "\n".join(lines)

    async def warn_once(self, info, text):
        if info.get("warned") == text:
            return
        control = await self.fetch_channel(CONTROL_CHANNEL_ID)
        await control.send(f"⚠️ {text}", allowed_mentions=NO_PING)
        info["warned"] = text
        await self.save()

    async def report_poll(self, mid, info):
        now = discord.utils.utcnow().timestamp()
        gid = info["guild"]
        guild = self.get_guild(int(gid))
        name = guild.name if guild else gid
        try:
            channel = await self.fetch_channel(info["channel"])
            msg = await channel.fetch_message(int(mid))
        except discord.NotFound:
            await self.warn_once(info, f"{name}: сообщение с опросом удалено, итогов не будет")
            self.cfg["polls"].pop(mid, None)
            return await self.save()
        except discord.Forbidden:
            return await self.warn_once(info, f"{name}: нет доступа к опросу, не могу получить итоги")
        if not msg.poll:
            return
        # ждём, пока Discord окончательно подсчитает голоса (но не дольше 10 минут)
        ends = msg.poll.expires_at.timestamp() if msg.poll.expires_at else info["ends"]
        if not msg.poll.is_finalised() and now < ends + 600:
            return

        e = self.entry(gid)
        if not e.get("thread"):
            return await self.warn_once(info, f"{name}: опрос завершён, но ветка для итогов не задана "
                                              "(/настроить). Отправлю, как только зададите")
        user_id = e.get("user") or self.cfg["user"]
        try:
            thread = await self.fetch_channel(e["thread"])
            if not isinstance(thread, discord.Thread) or thread.guild.id != CONTROL_GUILD_ID:
                return await self.warn_once(info, f"{name}: указанный ID не является веткой этого сервера")
            await thread.send(self.summary(gid, msg.poll, user_id), allowed_mentions=discord.AllowedMentions(
                everyone=False, roles=False, users=[discord.Object(id=user_id)] if user_id else False))
        except discord.HTTPException as ex:
            return await self.warn_once(info, f"{name}: не смог отправить итоги в ветку: {ex.text}")
        self.cfg["polls"].pop(mid, None)
        await self.save()

    @tasks.loop(seconds=30)
    async def results(self):
        now = discord.utils.utcnow().timestamp()
        for mid, info in list(self.cfg["polls"].items()):
            if info["ends"] > now:
                continue
            try:
                await self.report_poll(mid, info)
            except Exception as ex:
                print("results error:", mid, repr(ex))

    @results.before_loop
    async def before_results(self):
        await self.wait_until_ready()
        try:
            await self.adopt()
        except Exception as ex:
            print("adopt error:", repr(ex))

    @tasks.loop(seconds=30)
    async def scheduler(self):
        try:
            now = datetime.now(ZoneInfo(self.cfg["tz"]))
            h, m = map(int, self.cfg["time"].split(":"))
            start = now.replace(hour=h, minute=m, second=0, microsecond=0)
            # окно 3 часа: если хостинг перезапускался, бот догонит отправку
            if now.weekday() != 5 or not start <= now < start + timedelta(hours=3):
                return
            today = now.date().isoformat()
            due = [g for g in self.active() if self.entry(g)["last_auto"] != today]
            if not due:
                return
            report = []
            for g in due:
                self.entry(g)["last_auto"] = today
                await self.save()  # отметка до отправки защищает от дублей
                report.append(await self.deliver(g))
            control = await self.fetch_channel(CONTROL_CHANNEL_ID)
            await control.send("Субботняя рассылка:\n" + "\n".join(report))
        except Exception as ex:
            print("scheduler error:", repr(ex))

    @scheduler.before_loop
    async def before(self):
        await self.wait_until_ready()


bot = Bot()


def command(name, description):
    return bot.tree.command(name=name, description=description, guild=CONTROL)


def pick(pairs, current):
    c = current.lower()
    return [app_commands.Choice(name=n[:100], value=str(v)) for n, v in pairs
            if c in n.lower() or c in str(v)][:25]


async def ac_guild(i, current: str):
    if not allowed(i):
        return []
    return pick([(g.name, g.id) for g in bot.guilds if g.id != CONTROL_GUILD_ID], current)


def chosen_guild(i):
    value = str(getattr(i.namespace, "сервер", ""))
    return bot.get_guild(int(value)) if value.isdigit() else None


async def ac_channel(i, current: str):
    g = chosen_guild(i)
    if not (allowed(i) and g):
        return []
    return pick([(f"#{c.name}", c.id) for c in g.text_channels], current)


async def ac_role(i, current: str):
    g = chosen_guild(i)
    if not (allowed(i) and g):
        return []
    return pick([("без упоминания", 0)] + [(r.name, r.id) for r in g.roles[1:]], current)


async def ac_thread(i, current: str):
    if not allowed(i):
        return []
    return pick([("не отправлять", 0)] + [(f"{t.parent.name if t.parent else '?'} → {t.name}", t.id)
                                          for t in i.guild.threads], current)


async def find_thread(value):
    """Ветка управляющего сервера по ID (в том числе архивная) или None."""
    try:
        t = await bot.fetch_channel(int(value))
    except (ValueError, discord.HTTPException, discord.InvalidData):
        return None
    return t if isinstance(t, discord.Thread) and t.guild.id == CONTROL_GUILD_ID else None


def parse_user(value):
    """ID или упоминание пользователя -> число; 0 — сбросить; None — ошибка."""
    value = value.strip().removeprefix("<@").removeprefix("!").removesuffix(">")
    if value == "0":
        return 0
    return int(value) if value.isdigit() and 17 <= len(value) <= 20 else None


async def valid_guild(i, value):
    if value.isdigit() and int(value) != CONTROL_GUILD_ID and bot.get_guild(int(value)):
        return bot.get_guild(int(value))
    await i.response.send_message("Выберите сервер из списка.", ephemeral=True)


@command("настроить", "Канал, роль, ветка итогов и отмечаемый пользователь для сервера")
@app_commands.describe(сервер="Целевой сервер", канал="Канал или его ID", роль="Роль или её ID, 0 — без пинга",
                       ветка="Ветка этого сервера для итогов или её ID, 0 — убрать",
                       пользователь="ID, кого отмечать в итогах, 0 — брать общий")
@app_commands.autocomplete(сервер=ac_guild, канал=ac_channel, роль=ac_role, ветка=ac_thread)
async def setup_cmd(i: discord.Interaction, сервер: str, канал: str = None, роль: str = None,
                    ветка: str = None, пользователь: str = None):
    g = await valid_guild(i, сервер)
    if not g:
        return
    if канал is not None and not (канал.isdigit() and isinstance(g.get_channel(int(канал)), discord.TextChannel)):
        return await i.response.send_message("Такого текстового канала на сервере нет.", ephemeral=True)
    if роль is not None and not (роль == "0" or (роль.isdigit() and g.get_role(int(роль)))):
        return await i.response.send_message("Такой роли на сервере нет.", ephemeral=True)
    user_id = None if пользователь is None else parse_user(пользователь)
    if пользователь is not None and user_id is None:
        return await i.response.send_message("ID пользователя — это число из 17–20 цифр.", ephemeral=True)
    await i.response.defer()
    if ветка is not None and ветка != "0" and not await find_thread(ветка):
        return await i.followup.send("Ветка не найдена на этом сервере или у бота нет к ней доступа.")
    e = bot.entry(g.id)
    if канал is not None:
        e["channel"] = int(канал)
    if роль is not None:
        e["role"] = int(роль)
    if ветка is not None:
        e["thread"] = int(ветка)
    if user_id is not None:
        e["user"] = user_id
    await bot.save()
    thread = f"<#{e['thread']}>" if e.get("thread") else "не задана"
    user = e.get("user") or bot.cfg["user"]
    await i.followup.send(f"Сохранено **{g.name}**: канал <#{e['channel']}>, роль `{e['role']}`, "
                          f"ветка {thread}, отмечать {f'<@{user}>' if user else 'никого'}",
                          allowed_mentions=NO_PING)


@command("отмечать", "Общий пользователь для отметки в итогах (если у сервера не задан свой)")
@app_commands.describe(пользователь="ID пользователя, 0 — никого")
async def user_cmd(i: discord.Interaction, пользователь: str):
    user_id = parse_user(пользователь)
    if user_id is None:
        return await i.response.send_message("ID пользователя — это число из 17–20 цифр.", ephemeral=True)
    await i.response.defer()
    bot.cfg["user"] = user_id
    await bot.save()
    await i.followup.send(f"В итогах отмечать: {f'<@{user_id}>' if user_id else 'никого'}",
                          allowed_mentions=NO_PING)


@command("включить", "Включить или выключить субботнюю рассылку для сервера")
@app_commands.autocomplete(сервер=ac_guild)
async def toggle_cmd(i: discord.Interaction, сервер: str, включено: bool):
    g = await valid_guild(i, сервер)
    if not g:
        return
    await i.response.defer()
    bot.entry(g.id)["enabled"] = включено
    await bot.save()
    await i.followup.send(f"{g.name}: {'включено' if включено else 'выключено'}")


class TextModal(discord.ui.Modal, title="Текст рассылки"):
    def __init__(self, gid):
        super().__init__()
        self.gid = gid
        e = bot.cfg["guilds"].get(gid, {}) if gid else {}
        t = e.get("texts") or bot.cfg["texts"]
        fields = [("message", "Сообщение ({роль} = пинг)", 1900, discord.TextStyle.paragraph),
                  ("question", "Вопрос голосования", 300, discord.TextStyle.short),
                  ("yes", "Вариант ✅", 55, discord.TextStyle.short),
                  ("no", "Вариант ❌", 55, discord.TextStyle.short)]
        self.inputs = {}
        for key, label, size, style in fields:
            self.inputs[key] = discord.ui.TextInput(label=label, default=t[key], max_length=size, style=style)
            self.add_item(self.inputs[key])

    async def on_submit(self, i):
        await i.response.defer()
        values = {k: v.value for k, v in self.inputs.items()}
        if self.gid:
            bot.entry(self.gid)["texts"] = values
        else:
            bot.cfg["texts"] = values
        await bot.save()
        await i.followup.send("Текст сохранён. Проверьте через /предпросмотр.")


@command("текст", "Изменить текст: общий или для одного сервера")
@app_commands.autocomplete(сервер=ac_guild)
async def text_cmd(i: discord.Interaction, сервер: str = None):
    if сервер and not await valid_guild(i, сервер):
        return
    await i.response.send_modal(TextModal(сервер))


@command("общий_текст", "Убрать отдельный текст сервера и вернуть общий")
@app_commands.autocomplete(сервер=ac_guild)
async def reset_cmd(i: discord.Interaction, сервер: str):
    g = await valid_guild(i, сервер)
    if not g:
        return
    await i.response.defer()
    bot.entry(g.id)["texts"] = None
    await bot.save()
    await i.followup.send(f"{g.name}: теперь используется общий текст")


@command("расписание", "Время субботней отправки и длительность опроса")
@app_commands.describe(время="ЧЧ:ММ", часовой_пояс="Например Europe/Moscow", часы_опроса="1–768")
async def schedule_cmd(i: discord.Interaction, время: str = None, часовой_пояс: str = None,
                       часы_опроса: app_commands.Range[int, 1, 768] = None):
    try:
        if время:
            время = datetime.strptime(время, "%H:%M").strftime("%H:%M")
        if часовой_пояс:
            ZoneInfo(часовой_пояс)
    except Exception:
        return await i.response.send_message("Неверное время или часовой пояс.", ephemeral=True)
    await i.response.defer()
    for key, value in (("time", время), ("tz", часовой_пояс), ("hours", часы_опроса)):
        if value:
            bot.cfg[key] = value
    await bot.save()
    await i.followup.send(f"Суббота {bot.cfg['time']} ({bot.cfg['tz']}), опрос {bot.cfg['hours']} ч.")


@command("статус", "Все текущие настройки")
async def status_cmd(i: discord.Interaction):
    lines = [f"**Суббота {bot.cfg['time']} ({bot.cfg['tz']}), опрос {bot.cfg['hours']} ч.**"]
    for g in bot.guilds:
        if g.id == CONTROL_GUILD_ID:
            continue
        e = bot.cfg["guilds"].get(str(g.id))
        if not e or not e["channel"]:
            lines.append(f"⚪ {g.name}: не настроен")
            continue
        role = g.get_role(e["role"])
        thread = f"<#{e['thread']}>" if e.get("thread") else "нет"
        user = e.get("user") or bot.cfg["user"]
        lines.append(f"{'🟢' if e['enabled'] else '🔴'} {g.name}: <#{e['channel']}>, "
                     f"роль {role.name if role else 'нет'} (`{e['role']}`), "
                     f"текст {'свой' if e['texts'] else 'общий'}, "
                     f"итоги: {thread}, отметка: {f'<@{user}>' if user else 'нет'}")
    await i.response.send_message("\n".join(lines)[:2000], allowed_mentions=NO_PING)


@command("предпросмотр", "Показать сообщение здесь без пинга")
@app_commands.autocomplete(сервер=ac_guild)
async def preview_cmd(i: discord.Interaction, сервер: str = None):
    if сервер and not await valid_guild(i, сервер):
        return
    content, poll = bot.build(сервер)
    await i.response.send_message(content or "(пусто)", poll=poll, allowed_mentions=NO_PING)


class Confirm(discord.ui.View):
    def __init__(self, user_id, targets):
        super().__init__(timeout=60)
        self.user_id, self.targets = user_id, targets

    async def interaction_check(self, i):
        return i.user.id == self.user_id

    @discord.ui.button(label="Отправить", style=discord.ButtonStyle.danger)
    async def send(self, i, button):
        self.stop()  # защита от двойного нажатия
        await i.response.edit_message(content="Отправляю…", view=None)
        report = [await bot.deliver(g) for g in self.targets]
        await i.followup.send("\n".join(report))


@command("отправить", "Принудительно разослать сообщение и голосование")
@app_commands.describe(сервер="Пусто — во все включённые")
@app_commands.autocomplete(сервер=ac_guild)
async def send_cmd(i: discord.Interaction, сервер: str = None):
    if сервер and not await valid_guild(i, сервер):
        return
    targets = [сервер] if сервер else bot.active()
    if not targets:
        return await i.response.send_message("Нет настроенных серверов.", ephemeral=True)
    names = ", ".join(bot.get_guild(int(g)).name for g in targets if bot.get_guild(int(g)))
    await i.response.send_message(f"Отправить сейчас в: {names}?", view=Confirm(i.user.id, targets))


class MailModal(discord.ui.Modal, title="Сообщение по расписанию"):
    text = discord.ui.TextInput(label="Текст ({роль} = пинг роли сервера)",
                                style=discord.TextStyle.paragraph, max_length=1900)

    def __init__(self, mail):
        super().__init__()
        self.mail = mail

    async def on_submit(self, i):
        await i.response.defer()
        now = datetime.now(ZoneInfo(bot.cfg["tz"]))
        # если сегодняшнее время уже прошло, первая отправка будет через неделю
        passed = self.mail["day"] == now.weekday() and self.mail["time"] < now.strftime("%H:%M")
        bot.cfg["mail_id"] += 1
        num = str(bot.cfg["mail_id"])
        bot.cfg["mail"][num] = {**self.mail, "text": self.text.value,
                                "last": now.date().isoformat() if passed else ""}
        await bot.save()
        await i.followup.send(f"Сохранено №{num}: {DAYS[self.mail['day']]} {self.mail['time']} ({bot.cfg['tz']})")


@command("сообщение", "Еженедельное сообщение в заданный день и время (без опроса)")
@app_commands.describe(день="День недели", время="ЧЧ:ММ", сервер="Пусто — во все включённые",
                       канал="Пусто — канал из /настроить (выбор только вместе с сервером)")
@app_commands.choices(день=[app_commands.Choice(name=d, value=n) for n, d in enumerate(DAYS)])
@app_commands.autocomplete(сервер=ac_guild, канал=ac_channel)
async def mail_cmd(i: discord.Interaction, день: int, время: str, сервер: str = None, канал: str = None):
    try:
        время = datetime.strptime(время, "%H:%M").strftime("%H:%M")
    except ValueError:
        return await i.response.send_message("Время в формате ЧЧ:ММ, например 18:30.", ephemeral=True)
    g = None
    if сервер:
        g = await valid_guild(i, сервер)
        if not g:
            return
    if канал and not (g and канал.isdigit() and isinstance(g.get_channel(int(канал)), discord.TextChannel)):
        return await i.response.send_message("Выберите сервер и текстовый канал на нём.", ephemeral=True)
    await i.response.send_modal(MailModal(
        {"day": день, "time": время, "guild": сервер, "channel": int(канал or 0)}))


@command("сообщения", "Список сообщений по расписанию")
async def mail_list_cmd(i: discord.Interaction):
    lines = []
    for num, m in bot.cfg["mail"].items():
        g = m["guild"] and bot.get_guild(int(m["guild"]))
        where = (g.name if g else m["guild"]) if m["guild"] else "все включённые"
        if m["channel"]:
            where += f" <#{m['channel']}>"
        short = " ".join(m["text"].split())[:80]
        lines.append(f"**№{num}** {DAYS[m['day']]} {m['time']} → {where}: {short}")
    await i.response.send_message("\n".join(lines)[:2000] or "Сообщений нет.", allowed_mentions=NO_PING)


@command("удалить_сообщение", "Удалить сообщение из расписания")
@app_commands.describe(номер="Номер из /сообщения")
async def mail_delete_cmd(i: discord.Interaction, номер: int):
    await i.response.defer()
    if not bot.cfg["mail"].pop(str(номер), None):
        return await i.followup.send("Нет сообщения с таким номером.")
    await bot.save()
    await i.followup.send(f"Сообщение №{номер} удалено.")


async def close_polls(gid) -> str:
    """Завершает все открытые опросы бота в настроенном канале сервера."""
    guild = bot.get_guild(int(gid))
    channel = guild and guild.get_channel(bot.entry(gid)["channel"])
    if not channel:
        return f"❌ `{gid}`: сервер или канал недоступен"
    count = 0
    try:
        async for m in channel.history(limit=200):
            if (m.author.id == bot.user.id and m.poll and m.poll.expires_at
                    and m.poll.expires_at > discord.utils.utcnow()):
                if str(m.id) not in bot.cfg["polls"]:
                    bot.track(gid, m)
                await m.end_poll()
                bot.cfg["polls"][str(m.id)]["ends"] = discord.utils.utcnow().timestamp()
                count += 1
    except discord.HTTPException as ex:
        return f"❌ {guild.name}: {ex.text}"
    return f"✅ {guild.name}: закрыто опросов: {count}"


@command("закрыть", "Досрочно завершить голосование")
@app_commands.describe(сервер="Пусто — во всех настроенных")
@app_commands.autocomplete(сервер=ac_guild)
async def close_cmd(i: discord.Interaction, сервер: str = None):
    if сервер and not await valid_guild(i, сервер):
        return
    await i.response.defer()
    targets = [сервер] if сервер else [g for g, e in bot.cfg["guilds"].items() if e["channel"]]
    report = [await close_polls(g) for g in targets]
    await bot.save()
    await i.followup.send("\n".join(report) or "Нет настроенных серверов.")


bot.run(TOKEN)
