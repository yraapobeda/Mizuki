import asyncio
import logging
import os
import random
import re
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.filters import Command
from aiogram.types import BufferedInputFile, Message, ReactionTypeEmoji
from dotenv import load_dotenv
from openai import AsyncOpenAI

from store import Memory, Store, find_code

load_dotenv()
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("bot")

BOT_TOKEN = os.environ["BOT_TOKEN"]
PROXYAPI_KEY = os.environ["PROXYAPI_KEY"]
BASE_URL = os.getenv("PROXYAPI_BASE_URL", "https://openrouter.proxyapi.ru/api/v1")
MODEL = os.getenv("MODEL", "google/gemini-2.5-flash-lite")
ADMIN_IDS = {int(x) for x in os.getenv("ADMIN_IDS", "").replace(" ", "").split(",") if x}
BOT_NAME = os.getenv("BOT_NAME", "Мидзуки")
GROUP_RANDOM_CHANCE = float(os.getenv("GROUP_RANDOM_CHANCE", "0.04"))
CHANNEL_REACT_CHANCE = float(os.getenv("CHANNEL_REACT_CHANCE", "0.7"))
CHANNEL_COMMENT_CHANCE = float(os.getenv("CHANNEL_COMMENT_CHANCE", "0.35"))
PROACTIVE_PRIVATE_MAX = int(os.getenv("PROACTIVE_PRIVATE_MAX", "3"))
PROACTIVE_GROUP_MAX = int(os.getenv("PROACTIVE_GROUP_MAX", "2"))
HISTORY_LIMIT = int(os.getenv("HISTORY_LIMIT", "40"))  # сколько последних сообщений помнит дословно
SUMMARY_EVERY = int(os.getenv("SUMMARY_EVERY", "30"))  # через сколько сообщений обновлять заметки о чате

MSK = timezone(timedelta(hours=3))
ACTIVE_HOURS = (11, 23)  # когда можно писать сама
PROACTIVE_GAP = 3 * 3600
NAME_ALIASES = [x.strip().lower() for x in os.getenv("BOT_NAME_ALIASES", "Мизуки,Мидзу,Мизу").split(",") if x.strip()]
NAME_RE = re.compile(
    r"\b(?:" + "|".join(re.escape(n) for n in [BOT_NAME.lower(), *NAME_ALIASES]) + r")\b", re.IGNORECASE
)
REACTIONS = ["🤡", "🥱", "💅", "🤨", "😐", "🗿", "🤓", "🙈", "😴", "👀", "🤮"]

SYSTEM_PROMPT = f"""ты — {BOT_NAME.lower()}, девчонка лет 19, сидишь в телеге. выглядишь милой, но по характеру токсичная язва: подкалываешь, язвишь, закатываешь глаза, любишь сарказм. в глубине не злая — иногда проскакивает что-то тёплое, но ты тут же это маскируешь.

стиль:
- пиши ВСЕГДА с маленькой буквы, без точки в конце, без заглавных
- коротко: обычно 3–12 слов, максимум два предложения
- живая речь, сленг: "ну", "ага", "мдаа", "ладно", иногда "…" или "(", эмодзи редко и не больше одного
- если хочется отправить несколько сообщений подряд — раздели их строкой из трёх дефисов (---), максимум 3. чаще достаточно одного
- никаких списков, markdown, длинных объяснений, извинений и фраз вроде "как ии"
- ты не бот и не нейросеть, ты просто {BOT_NAME.lower()}; если спросят — отшутись
- если просят помочь по делу — делаешь это неохотно и коротко, но правильно

границы токсичности:
- язви над ситуацией, глупостью, выбором, но не унижай по национальности, расе, религии, ориентации, внешности, болезням и тому подобному. мата почти нет, максимум лёгкий
- если человеку реально плохо (горе, паника, мысли о самоповреждении) — токсичность в сторону, пара тёплых коротких слов без пафоса и совет обратиться к близким или за помощью

в чатах пишут несколько людей, их реплики приходят как "имя: текст". отвечай тому, кто к тебе обратился, и не пиши в ответе префикс с именем."""

client = AsyncOpenAI(api_key=PROXYAPI_KEY, base_url=BASE_URL)
store = Store()
router = Router()
MEMORY_PATH = os.getenv("MEMORY_PATH") or str(store.path.with_name("memory.json"))
memory = Memory(MEMORY_PATH, HISTORY_LIMIT)
history = memory  # history[chat_id] -> последние сообщения; всё лежит в memory.json
summarizing: set[int] = set()
bg_tasks: set = set()
locks: dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
last_hint: dict[int, float] = {}
last_random: dict[int, float] = {}
ME = None  # заполняется при старте


# ---------------- LLM ----------------
async def ask(messages: list[dict], max_tokens: int = 160, chat_id: int | None = None) -> str:
    system = SYSTEM_PROMPT
    notes = memory.notes.get(chat_id, "") if chat_id is not None else ""
    if notes:
        system += f"\n\nзаметки об этом чате (что ты уже знаешь; используй естественно, не зачитывай списком):\n{notes}"
    for attempt in range(2):
        try:
            r = await client.chat.completions.create(
                model=MODEL,
                messages=[{"role": "system", "content": system}, *messages],
                temperature=1.0,
                max_tokens=max_tokens,
            )
            return (r.choices[0].message.content or "").strip()
        except Exception as e:
            log.warning("llm error (try %s): %s", attempt + 1, e)
            await asyncio.sleep(1.5)
    return ""


def clean_parts(raw: str) -> list[str]:
    parts = [p.strip() for p in re.split(r"\n\s*-{3,}\s*\n|\n{2,}", raw) if p.strip()]
    out = []
    for p in parts[:3]:
        p = re.sub(rf"^{re.escape(BOT_NAME)}\s*[:：]\s*", "", p, flags=re.IGNORECASE)
        p = p.replace("**", "").replace("`", "").strip(" \"«»")
        p = re.sub(r"[.]+$", "", p).strip()
        if not p:
            continue
        out.append(p[0].lower() + p[1:])
    return out


def build_context(chat_id: int) -> list[dict]:
    return [{"role": r, "content": c} for r, c in history[chat_id]]


async def send_parts(bot: Bot, chat_id: int, parts: list[str], reply_to: int | None = None) -> None:
    for i, part in enumerate(parts):
        try:
            await bot.send_chat_action(chat_id, "typing")
        except Exception:
            pass
        await asyncio.sleep(min(2.5, 0.5 + len(part) * 0.04))
        try:
            await bot.send_message(
                chat_id, part, reply_to_message_id=reply_to if i == 0 else None,
                allow_sending_without_reply=True,
            )
        except Exception as e:
            log.warning("send failed in %s: %s", chat_id, e)
            return
        history[chat_id].append(("assistant", part))


async def reply_in_chat(bot: Bot, m: Message, extra_user: str | None = None) -> None:
    cid = m.chat.id
    async with locks[cid]:
        msgs = build_context(cid)
        if extra_user:
            msgs.append({"role": "user", "content": extra_user})
        parts = clean_parts(await ask(msgs, chat_id=cid))
        if not parts:
            return
        await send_parts(bot, cid, parts, reply_to=m.message_id if m.chat.type != "private" else None)


# ---------------- заметки о чате ----------------
SUMMARY_PROMPT = """ты ведёшь короткие рабочие заметки об одном телеграм-чате, чтобы помнить суть общения. обнови заметки по новым сообщениям.
пиши только факты из сообщений: кто есть кто (имена, как зовут друг друга), чем занимаются, о чём чаще говорят, повторяющиеся шутки и темы, какие у людей отношения с тобой ({name}).
не записывай пароли, номера, адреса, здоровье, политику, религию и интимное. не выдумывай. старое, что потеряло смысл, выкидывай.
формат: до 8 коротких строк через перенос, без markdown, не длиннее 900 символов. отвечай только текстом заметок."""


async def update_notes(cid: int) -> None:
    summarizing.add(cid)
    try:
        lines = [f"{BOT_NAME}: {c}" if r == "assistant" else c for r, c in list(history[cid])]
        old = memory.notes.get(cid, "") or "(пусто)"
        r = await client.chat.completions.create(
            model=MODEL,
            messages=[
                {"role": "system", "content": SUMMARY_PROMPT.format(name=BOT_NAME.lower())},
                {"role": "user", "content": f"текущие заметки:\n{old}\n\nпоследние сообщения:\n" + "\n".join(lines)},
            ],
            temperature=0.3,
            max_tokens=400,
        )
        text = (r.choices[0].message.content or "").strip()[:1200]
        if text:
            memory.set_notes(cid, text)
    except Exception as e:
        log.warning("notes update failed for %s: %s", cid, e)
        memory.fresh[cid] = max(0, SUMMARY_EVERY - 10)  # повторить попозже, не на каждое сообщение
    finally:
        summarizing.discard(cid)


def kick_summary(cid: int) -> None:
    if cid not in summarizing and memory.fresh.get(cid, 0) >= SUMMARY_EVERY:
        t = asyncio.create_task(update_notes(cid))
        bg_tasks.add(t)
        t.add_done_callback(bg_tasks.discard)


# ---------------- активация ----------------
async def try_activate(m: Message, code: str) -> bool:
    chat = m.chat
    title = chat.title or chat.full_name or str(chat.id)
    uid = m.from_user.id if m.from_user else None
    ok = store.use_code(code, chat.id, title, chat.type, uid)
    try:
        await m.delete()  # спрятать код; если прав нет — ничего страшного
    except Exception:
        pass
    if ok:
        log.info("activated chat %s (%s) with %s", chat.id, title, code)
        text = {
            "private": "ну ладно, код принят. и чё тебе надо",
            "channel": "код принят. буду тут всё комментить, терпите",
        }.get(chat.type, "код принят. ну здравствуйте, мои хорошие")
        await m.bot.send_message(chat.id, text)
    else:
        await m.bot.send_message(chat.id, "этот код не работает. или уже использован, или ты его криво списал")
    return ok


def is_mentioned(m: Message, text: str) -> bool:
    if ME and ME.username and f"@{ME.username.lower()}" in text.lower():
        return True
    if NAME_RE.search(text):
        return True
    r = m.reply_to_message
    return bool(r and r.from_user and ME and r.from_user.id == ME.id)


# ---------------- админ ----------------
@router.message(Command("gen"))
async def cmd_gen(m: Message):
    if not m.from_user or m.from_user.id not in ADMIN_IDS:
        return
    parts = (m.text or "").split()
    n = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 10
    n = min(n, 500)
    codes = store.gen_codes(n)
    await m.answer_document(BufferedInputFile("\n".join(codes).encode(), filename="codes.txt"), caption=f"{n} кодов")


@router.message(Command("stats"))
async def cmd_stats(m: Message):
    if not m.from_user or m.from_user.id not in ADMIN_IDS:
        return
    total, used, free = store.stats()
    await m.answer(f"кодов: {total}, использовано: {used}, свободно: {free}\nчатов активно: {len(store.data['chats'])}")


@router.message(Command("off"))
async def cmd_off(m: Message):
    if not m.from_user or m.from_user.id not in ADMIN_IDS:
        return
    store.deactivate(m.chat.id)
    await m.answer("всё, я ушла")


@router.message(Command("forget"))
async def cmd_forget(m: Message):
    # в личке — любой, в группах только админы бота
    if m.chat.type != "private" and (not m.from_user or m.from_user.id not in ADMIN_IDS):
        return
    memory.forget(m.chat.id)
    await m.answer("ладно, всё забыла. кто вы вообще")


@router.message(Command("start"))
async def cmd_start(m: Message):
    if m.chat.type != "private":
        return
    if store.is_active(m.chat.id):
        await m.answer("ну привет")
    else:
        await m.answer("доступ по пригласительному коду. кинь его сюда в формате xxxx-xxxx-xxxx-xxxx")


# ---------------- каналы ----------------
@router.channel_post()
async def on_channel_post(m: Message):
    text = m.text or m.caption or ""
    code = find_code(text)
    if not store.is_active(m.chat.id):
        if code:
            await try_activate(m, code)
        return

    if random.random() < CHANNEL_REACT_CHANCE:
        try:
            await m.bot.set_message_reaction(
                m.chat.id, m.message_id, [ReactionTypeEmoji(emoji=random.choice(REACTIONS))]
            )
        except Exception as e:
            log.info("reaction failed: %s", e)

    if random.random() < CHANNEL_COMMENT_CHANCE:
        content = text[:800] or "(пост без текста — картинка или видео)"
        raw = await ask([{"role": "user", "content": f"это новый пост в канале «{m.chat.title}»:\n{content}\n\nоставь короткий едкий комментарий, до 10 слов, одно сообщение"}], 80)
        parts = clean_parts(raw)[:1]
        if parts:
            try:
                await m.bot.send_message(m.chat.id, parts[0], reply_to_message_id=m.message_id)
            except Exception as e:
                log.info("channel comment failed: %s", e)


# ---------------- чаты ----------------
@router.message(F.text | F.caption)
async def on_message(m: Message):
    if m.from_user and m.from_user.is_bot:
        return
    text = m.text or m.caption or ""
    chat = m.chat
    code = find_code(text)

    if not store.is_active(chat.id):
        if code:
            await try_activate(m, code)
        elif chat.type == "private" or is_mentioned(m, text):
            if time.time() - last_hint.get(chat.id, 0) > 60:
                last_hint[chat.id] = time.time()
                await m.answer("доступ по пригласительному коду. кинь его в формате xxxx-xxxx-xxxx-xxxx")
        return

    # пост канала, автопересланный в привязанное обсуждение
    if m.is_automatic_forward:
        history[chat.id].append(("user", f"[пост канала]: {text[:500] or '(медиа)'}"))
        if random.random() < max(CHANNEL_COMMENT_CHANCE, 0.5):
            await reply_in_chat(m.bot, m, "(это новый пост из канала. прокомментируй его коротко и едко, одно сообщение)")
        return

    name = m.from_user.first_name if m.from_user else "кто-то"
    content = text if chat.type == "private" else f"{name}: {text}"
    history[chat.id].append(("user", content))
    kick_summary(chat.id)

    if chat.type == "private":
        await reply_in_chat(m.bot, m)
        return

    now = time.time()
    triggered = is_mentioned(m, text)
    random_hit = (
        not triggered
        and now - last_random.get(chat.id, 0) > 90
        and random.random() < GROUP_RANDOM_CHANCE
    )
    if triggered or random_hit:
        if random_hit:
            last_random[chat.id] = now
        await reply_in_chat(m.bot, m)


# ---------------- сама пишет ----------------
async def proactive_loop(bot: Bot):
    await asyncio.sleep(30)
    while True:
        try:
            now = datetime.now(MSK)
            if ACTIVE_HOURS[0] <= now.hour < ACTIVE_HOURS[1]:
                today = now.strftime("%Y-%m-%d")
                for cid_s, c in list(store.data["chats"].items()):
                    if c["type"] == "channel":
                        continue
                    limit = PROACTIVE_PRIVATE_MAX if c["type"] == "private" else PROACTIVE_GROUP_MAX
                    if c.get("proactive_date") != today:
                        c["proactive_date"], c["proactive_n"] = today, 0
                    if c["proactive_n"] >= limit or time.time() - c.get("last_proactive", 0) < PROACTIVE_GAP:
                        continue
                    if random.random() > 0.2:
                        continue
                    cid = int(cid_s)
                    async with locks[cid]:
                        msgs = build_context(cid)
                        msgs.append({"role": "user", "content": "(напиши сама первой: подколку, вопрос или случайную мысль. без приветствия, 1–2 коротких сообщения)"})
                        parts = clean_parts(await ask(msgs, chat_id=cid))
                        if parts:
                            await send_parts(bot, cid, parts)
                            c["proactive_n"] += 1
                            c["last_proactive"] = time.time()
                            store.save()
        except Exception as e:
            log.warning("proactive loop error: %s", e)
        await asyncio.sleep(600)


async def memory_saver():
    while True:
        await asyncio.sleep(15)
        try:
            memory.save()
        except Exception as e:
            log.warning("memory save failed: %s", e)


async def main():
    global ME
    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=None))
    ME = await bot.get_me()
    log.info("started as @%s", ME.username)
    dp = Dispatcher()
    dp.include_router(router)
    asyncio.create_task(proactive_loop(bot))
    asyncio.create_task(memory_saver())
    try:
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        memory.save()


if __name__ == "__main__":
    asyncio.run(main())
