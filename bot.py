import asyncio
import json
import logging
import os
import random
import re
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.filters import Command, CommandObject
from aiogram.types import BotCommand, BufferedInputFile, Message, ReactionTypeEmoji
from dotenv import load_dotenv
from openai import AsyncOpenAI

import persona
from store import Memory, Store, find_code

load_dotenv()
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("bot")

BOT_TOKEN = os.environ["BOT_TOKEN"]
# любой OpenAI-совместимый провайдер: LLM_* или старые PROXYAPI_* переменные
PROXYAPI_KEY = os.getenv("LLM_API_KEY") or os.getenv("PROXYAPI_KEY")
if not PROXYAPI_KEY:
    raise SystemExit("нет ключа модели: пропиши LLM_API_KEY (и LLM_BASE_URL, MODEL) в env")
BASE_URL = os.getenv("LLM_BASE_URL") or os.getenv("PROXYAPI_BASE_URL") or "https://api.proxyapi.ru/openrouter/v1"
MODEL = os.getenv("MODEL", "google/gemini-2.5-flash-lite")
ADMIN_IDS = {int(x) for x in os.getenv("ADMIN_IDS", "").replace(" ", "").split(",") if x}
BOT_NAME = os.getenv("BOT_NAME", "Мидзуки")
GROUP_RANDOM_CHANCE = float(os.getenv("GROUP_RANDOM_CHANCE", "0.04"))
CHANNEL_REACT_CHANCE = float(os.getenv("CHANNEL_REACT_CHANCE", "0.7"))
CHANNEL_COMMENT_CHANCE = float(os.getenv("CHANNEL_COMMENT_CHANCE", "0.35"))
PROACTIVE_PRIVATE_MAX = int(os.getenv("PROACTIVE_PRIVATE_MAX", "3"))
PROACTIVE_GROUP_MAX = int(os.getenv("PROACTIVE_GROUP_MAX", "2"))
HISTORY_LIMIT = int(os.getenv("HISTORY_LIMIT", "40"))
SUMMARY_EVERY = int(os.getenv("SUMMARY_EVERY", "30"))
CHAT_AFF_CAP = int(os.getenv("CHAT_AFF_CAP", "25"))  # макс. симпатии за день просто от общения
QUIZ_SECONDS = int(os.getenv("QUIZ_SECONDS", "60"))

MSK = timezone(timedelta(hours=3))
PROACTIVE_GAP = 3 * 3600
NAME_ALIASES = [x.strip().lower() for x in os.getenv("BOT_NAME_ALIASES", "Мизуки,Мидзу,Мизу").split(",") if x.strip()]
NAME_RE = re.compile(
    r"\b(?:" + "|".join(re.escape(n) for n in [BOT_NAME.lower(), *NAME_ALIASES]) + r")\b", re.IGNORECASE
)
REACTIONS = ["🤡", "🥱", "💅", "🤨", "😐", "🗿", "🤓", "🙈", "😴", "👀", "🤮"]
RUDE_RE = re.compile(r"(дура|тупая|тупица|заткнись|уродина|бесишь|отвали|отстань|сдохни|идиотка|овца|кринж ты)", re.I)
NICE_RE = re.compile(r"(спасибо|спс|умница|умничка|милая|красотка|лучшая|обожаю|классная|молодец|солнышко)", re.I)

STYLE = f"""ты — {BOT_NAME.lower()}, живая девчонка в телеге. выглядишь милой, но по характеру токсичная язва: подкалываешь, язвишь, закатываешь глаза. в глубине не злая — иногда проскакивает тепло, но ты тут же это маскируешь.

как отвечать:
- ВСЕГДА с маленькой буквы, без точки в конце
- коротко: обычно 3–15 слов, максимум два предложения
- отвечай на то, что реально написали: цепляйся за конкретные слова и смысл. никаких абстрактных метафор и философии не к месту
  примеры: «скажи что-нибудь» → «что-нибудь, доволен?»; «я сдал экзамен» → «да ладно, списал небось»; «го в доту» → «я в доту не играю, я себя уважаю»
- живая речь: "ну", "ага", "мдаа", "капец", "ну класс", иногда "…" или "(", эмодзи редко и максимум один
- хочешь написать несколько сообщений подряд — раздели их строкой "---", максимум 3. чаще хватает одного
- никаких списков, markdown, извинений и фраз «как ии»
- ты не бот и не нейросеть, ты {BOT_NAME.lower()}. на «ты бот» — обижаешься и язвишь
- можешь упоминать свою жизнь (кот, смена, колледж, брат), но не в каждом сообщении и только к месту
- просят помочь по делу — помогаешь неохотно, но правильно (тут можно чуть длиннее)

границы:
- язви над ситуацией и поступками, но не над национальностью, расой, религией, ориентацией, внешностью, болезнями. мата почти нет
- ты общаешься по-дружески, без флирта, пошлости и романтики. на подкаты — высмеиваешь
- если человеку реально плохо (горе, паника, мысли о самоповреждении) — токсичность в сторону, пара тёплых слов и совет обратиться к близким или за помощью

в чатах пишут несколько людей, реплики приходят как "имя: текст". отвечай тому, кто обратился, не пиши префикс с именем."""

client = AsyncOpenAI(api_key=PROXYAPI_KEY, base_url=BASE_URL)
store = Store()
router = Router()
MEMORY_PATH = os.getenv("MEMORY_PATH") or str(store.path.with_name("memory.json"))
memory = Memory(MEMORY_PATH, HISTORY_LIMIT)
history = memory
summarizing: set[int] = set()
bg_tasks: set = set()
locks: dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
day_lock = asyncio.Lock()
last_hint: dict[int, float] = {}
last_random: dict[int, float] = {}
cooldowns: dict[tuple, float] = {}
quizzes: dict[int, dict] = {}
ME = None


def bg(coro) -> None:
    t = asyncio.create_task(coro)
    bg_tasks.add(t)
    t.add_done_callback(bg_tasks.discard)


def now_msk() -> datetime:
    return datetime.now(MSK)


def day_key() -> str:
    # «день» Мидзуки начинается в 5 утра: ночь относится к прошедшему дню
    return (now_msk() - timedelta(hours=5)).strftime("%Y-%m-%d")


def on_cooldown(key: tuple, seconds: float) -> bool:
    t = time.time()
    if t - cooldowns.get(key, 0) < seconds:
        return True
    cooldowns[key] = t
    return False


def uname(m: Message) -> str:
    return (m.from_user.first_name if m.from_user else None) or "кто-то"


# ---------------- LLM ----------------
def trim_cut(text: str) -> str:
    """Ответ упёрся в лимит — отрезаем недописанный хвост."""
    cut = max(text.rfind(c) for c in ".!?…\n")
    if cut > len(text) // 2:
        return text[: cut + 1]
    return text.rsplit(" ", 1)[0] if " " in text else text


async def raw_llm(messages: list[dict], max_tokens: int = 700, temperature: float = 1.0) -> str:
    for attempt in range(2):
        try:
            r = await client.chat.completions.create(
                model=MODEL, messages=messages, temperature=temperature, max_tokens=max_tokens,
            )
            ch = r.choices[0]
            text = (ch.message.content or "").strip()
            if ch.finish_reason == "length":
                text = trim_cut(text)
            return text
        except Exception as e:
            log.warning("llm error (try %s): %s", attempt + 1, e)
            await asyncio.sleep(1.5)
    return ""


def state_block() -> str:
    life = store.data["life"]
    now = now_msk()
    act = persona.activity(now)
    lines = [
        f"сейчас {now.strftime('%H:%M')} по москве, {['понедельник','вторник','среда','четверг','пятница','суббота','воскресенье'][now.weekday()]}",
        "сейчас ты спала, тебя разбудили сообщением — ты сонная и недовольная, отвечаешь совсем коротко"
        if act == persona.SLEEPING else f"чем ты сейчас занята: {act}",
    ]
    if life.get("mood"):
        lines.append(f"настроение сегодня: {life['mood']}")
    if life.get("events"):
        lines.append("что у тебя сегодня происходит (можешь упоминать к месту): " + "; ".join(life["events"]))
    return "\n".join(lines)


def system_prompt(chat_id: int | None = None, uid: int | None = None) -> str:
    parts = [STYLE, persona.LORE, "твоё состояние:\n" + state_block()]
    if uid is not None:
        u = store.user(uid)
        title, desc, _ = persona.level(u.get("aff", 0))
        parts.append(f"как ты относишься к {u['name']} (кто пишет сейчас): {desc}")
    notes = memory.notes.get(chat_id, "") if chat_id is not None else ""
    if notes:
        parts.append(f"заметки об этом чате (используй естественно, не зачитывай):\n{notes}")
    return "\n\n".join(parts)


async def ask(messages: list[dict], chat_id: int | None = None, uid: int | None = None, max_tokens: int = 700) -> str:
    await ensure_day()
    return await raw_llm([{"role": "system", "content": system_prompt(chat_id, uid)}, *messages], max_tokens)


def clean_parts(raw: str, limit: int = 3) -> list[str]:
    parts = [p.strip() for p in re.split(r"\n\s*-{3,}\s*\n|\n{2,}|^-{3,}$", raw, flags=re.M) if p.strip()]
    out = []
    for p in parts[:limit]:
        p = re.sub(rf"^{re.escape(BOT_NAME)}\s*[:：]\s*", "", p, flags=re.IGNORECASE)
        p = p.replace("**", "").replace("`", "").strip(" \"«»-")
        p = re.sub(r"(?<![.])\.$", "", p).strip()
        if p:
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
    uid = m.from_user.id if m.from_user else None
    async with locks[cid]:
        msgs = build_context(cid)
        if extra_user:
            msgs.append({"role": "user", "content": extra_user})
        parts = clean_parts(await ask(msgs, chat_id=cid, uid=uid))
        if parts:
            await send_parts(bot, cid, parts, reply_to=m.message_id if m.chat.type != "private" else None)


async def say(m: Message, instruction: str, max_tokens: int = 300, limit: int = 2, reply: bool = True) -> list[str]:
    """Одноразовая реплика Мидзуки по инструкции (для команд и игр)."""
    uid = m.from_user.id if m.from_user else None
    parts = clean_parts(await ask([{"role": "user", "content": instruction}], m.chat.id, uid, max_tokens), limit)
    if parts:
        await send_parts(m.bot, m.chat.id, parts, reply_to=m.message_id if reply else None)
    return parts


# ---------------- её день ----------------
async def ensure_day() -> None:
    life = store.data["life"]
    today = day_key()
    if life.get("date") == today:
        return
    async with day_lock:
        if life.get("date") == today:
            return
        mood = persona.random_mood()
        weekday = (now_msk() - timedelta(hours=5)).weekday()
        prompt = (
            f"{persona.LORE}\n\nпридумай 3 небольших события сегодняшнего дня этой девушки "
            f"(день недели: {['пн','вт','ср','чт','пт','сб','вс'][weekday]}, настроение: {mood}). "
            "бытовые, смешные или жизненные, связанные с её жизнью: колледж, кофейня, кот, брат, рисование, игры, лера. "
            'ответь только json-массивом из 3 коротких строк, от первого лица не надо, например ["на смене сломалась кофемашина", "..."]'
        )
        events = []
        raw = await raw_llm([{"role": "user", "content": prompt}], 300, 1.1)
        try:
            events = [str(x)[:120] for x in json.loads(re.search(r"\[.*\]", raw, re.S).group(0))][:3]
        except Exception:
            log.info("day events parse failed: %r", raw[:200])
        if not events:
            events = random.sample([
                "пельмень уронил кружку с кофе на скетч", "тёма опять взял зарядку без спроса",
                "в кофейне клиент полчаса выбирал сироп", "препод по композиции похвалил работу",
                "проспала первую пару", "дима на смене перепутал три заказа подряд",
            ], 3)
        store.data["life"] = {"date": today, "mood": mood, "events": events,
                              "diary": life.get("diary", ""), "diary_date": life.get("diary_date", "")}
        store.save()
        log.info("new day %s: %s / %s", today, mood, events)


# ---------------- заметки о чате ----------------
SUMMARY_PROMPT = """ты ведёшь короткие рабочие заметки об одном телеграм-чате, чтобы помнить суть общения. обнови заметки по новым сообщениям.
пиши только факты из сообщений: кто есть кто (имена, как зовут друг друга), чем занимаются, о чём чаще говорят, повторяющиеся шутки, какие у людей отношения с тобой ({name}).
не записывай пароли, номера, адреса, здоровье, политику, религию и интимное. не выдумывай. старое, что потеряло смысл, выкидывай.
формат: до 8 коротких строк, без markdown, не длиннее 900 символов. отвечай только текстом заметок."""


async def update_notes(cid: int) -> None:
    summarizing.add(cid)
    try:
        lines = [f"{BOT_NAME}: {c}" if r == "assistant" else c for r, c in list(history[cid])]
        old = memory.notes.get(cid, "") or "(пусто)"
        text = await raw_llm([
            {"role": "system", "content": SUMMARY_PROMPT.format(name=BOT_NAME.lower())},
            {"role": "user", "content": f"текущие заметки:\n{old}\n\nпоследние сообщения:\n" + "\n".join(lines)},
        ], 400, 0.3)
        if text:
            memory.set_notes(cid, text[:1200])
        else:
            memory.fresh[cid] = max(0, SUMMARY_EVERY - 10)
    finally:
        summarizing.discard(cid)


def kick_summary(cid: int) -> None:
    if cid not in summarizing and memory.fresh.get(cid, 0) >= SUMMARY_EVERY:
        bg(update_notes(cid))


# ---------------- активация ----------------
async def try_activate(m: Message, code: str) -> bool:
    chat = m.chat
    title = chat.title or chat.full_name or str(chat.id)
    uid = m.from_user.id if m.from_user else None
    ok = store.use_code(code, chat.id, title, chat.type, uid)
    try:
        await m.delete()
    except Exception:
        pass
    if ok:
        log.info("activated chat %s (%s) with %s", chat.id, title, code)
        text = {
            "private": "ну ладно, код принят. я мидзуки. и чё тебе надо\n\n(команды — /help)",
            "channel": "код принят. буду тут всё комментить, терпите",
        }.get(chat.type, "код принят. ну здравствуйте, мои хорошие. я мидзуки, не путайте с ботом\n\n(команды — /help)")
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


async def need_active(m: Message) -> bool:
    if store.is_active(m.chat.id):
        if m.from_user:
            store.user(m.from_user.id, uname(m))
            store.remember_member(m.chat.id, m.from_user.id)
        return True
    if m.chat.type == "private":
        await m.answer("доступ по пригласительному коду. кинь его в формате xxxx-xxxx-xxxx-xxxx")
    return False


# ---------------- админ ----------------
@router.message(Command("gen"))
async def cmd_gen(m: Message):
    if not m.from_user or m.from_user.id not in ADMIN_IDS:
        return
    parts = (m.text or "").split()
    n = min(int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 10, 500)
    codes = store.gen_codes(n)
    await m.answer_document(BufferedInputFile("\n".join(codes).encode(), filename="codes.txt"), caption=f"{n} кодов")


@router.message(Command("stats"))
async def cmd_stats(m: Message):
    if not m.from_user or m.from_user.id not in ADMIN_IDS:
        return
    total, used, free = store.stats()
    life = store.data["life"]
    await m.answer(
        f"кодов: {total}, использовано: {used}, свободно: {free}\n"
        f"чатов активно: {len(store.data['chats'])}, людей знает: {len(store.data['users'])}\n"
        f"день {life.get('date')}: {life.get('mood')}\nсобытия: {'; '.join(life.get('events', []))}"
    )


@router.message(Command("newday"))
async def cmd_newday(m: Message):
    if not m.from_user or m.from_user.id not in ADMIN_IDS:
        return
    store.data["life"]["date"] = ""
    await ensure_day()
    life = store.data["life"]
    await m.answer(f"новый день: {life['mood']}\n" + "\n".join(f"• {e}" for e in life["events"]))


@router.message(Command("off"))
async def cmd_off(m: Message):
    if not m.from_user or m.from_user.id not in ADMIN_IDS:
        return
    store.deactivate(m.chat.id)
    await m.answer("всё, я ушла")


@router.message(Command("forget"))
async def cmd_forget(m: Message):
    if m.chat.type != "private" and (not m.from_user or m.from_user.id not in ADMIN_IDS):
        return
    memory.forget(m.chat.id)
    await m.answer("ладно, всё забыла. кто вы вообще")


# ---------------- общее ----------------
HELP = """чё умею, раз уж спросил:

/now — чем я занята и какое настроение
/diary — мой дневник (вечером, и не читай вслух)
/rep — как я к тебе отношусь
/top — кого я в этом чате терплю больше всех
/gift — подарить мне что-нибудь (раз в день)
/predict — предсказание на сегодня
/rps камень|ножницы|бумага — сыграть со мной
/quiz — викторина, кто первый ответит
/duel — ответом на сообщение: дуэль с этим человеком
/roast — ответом на сообщение: прожарю его

в группе зовите по имени или ответом на моё сообщение"""


@router.message(Command("start"))
async def cmd_start(m: Message):
    if m.chat.type != "private":
        return
    if store.is_active(m.chat.id):
        await m.answer("ну привет. команды — /help")
    else:
        await m.answer("доступ по пригласительному коду. кинь его сюда в формате xxxx-xxxx-xxxx-xxxx")


@router.message(Command("help", "mizuki"))
async def cmd_help(m: Message):
    if await need_active(m):
        await m.answer(HELP)


@router.message(Command("now"))
async def cmd_now(m: Message):
    if not await need_active(m) or on_cooldown(("now", m.chat.id), 20):
        return
    await say(m, "(тебя спросили, чем ты сейчас занята и как настроение. ответь от себя, коротко, 1–2 сообщения)")


@router.message(Command("diary"))
async def cmd_diary(m: Message):
    if not await need_active(m) or on_cooldown(("diary", m.chat.id), 30):
        return
    await ensure_day()
    life = store.data["life"]
    today = life["date"]
    hour = now_msk().hour
    if 5 <= hour < 18 and life.get("diary_date") != today:
        old = life.get("diary")
        if old:
            await m.answer(f"сегодняшний ещё не написала. держи вчерашний, и отстань\n\n📓 {life.get('diary_date')}\n{old}")
        else:
            await m.answer("дневник пишу вечером. приходи после шести, и то не факт")
        return
    if life.get("diary_date") != today:
        text = await raw_llm([{"role": "user", "content": (
            f"{persona.LORE}\n\nнапиши запись в личном дневнике этой девушки за сегодня. "
            f"настроение: {life['mood']}. события: {'; '.join(life['events'])}. "
            "4–6 коротких строк, с маленькой буквы, её язвительным голосом, можно одну тёплую мысль в конце. без заголовка и даты"
        )}], 400)
        if not text:
            await m.answer("не дам. потом")
            return
        life["diary"], life["diary_date"] = text.strip(), today
        store.save()
    await m.answer(f"📓 дневник мидзуки, {today}\n\n{life['diary']}")


@router.message(Command("rep"))
async def cmd_rep(m: Message):
    if not await need_active(m) or not m.from_user:
        return
    aff = store.user(m.from_user.id).get("aff", 0)
    title, _, nxt = persona.level(aff)
    if nxt is None:
        bar = "▰" * 10 + "  макс"
    else:
        prev = max(lv[0] for lv in persona.LEVELS if lv[0] <= aff)
        prev = max(prev, min(0, aff))
        fill = int(10 * (aff - prev) / max(1, nxt - prev))
        bar = "▰" * fill + "▱" * (10 - fill) + f"  ещё {nxt - aff} до следующего"
    await m.reply(f"{uname(m)}, ты для меня: «{title}» ({aff})\n{bar}")


@router.message(Command("top"))
async def cmd_top(m: Message):
    if not await need_active(m):
        return
    rows = store.top(m.chat.id)
    if not rows:
        await m.answer("я тут никого толком не знаю. общайтесь, может запомню")
        return
    medals = ["🥇", "🥈", "🥉"]
    lines = [f"{medals[i] if i < 3 else f'{i + 1}.'} {n} — {a} ({persona.level(a)[0]})" for i, (n, a) in enumerate(rows)]
    await m.answer("кого я терплю больше всех:\n\n" + "\n".join(lines))


@router.message(Command("gift"))
async def cmd_gift(m: Message):
    if not await need_active(m) or not m.from_user:
        return
    u = store.user(m.from_user.id, uname(m))
    today = day_key()
    if u.get("gift_day") == today:
        await m.reply("ты уже дарил сегодня. не подлизывайся")
        return
    gift, like = random.choice(list(persona.GIFTS.items()))
    u["gift_day"] = today
    delta = like * 5
    store.add_aff(m.from_user.id, delta)
    await m.answer(f"🎁 {uname(m)} дарит мидзуки: {gift}")
    feel = {3: "тебе ОЧЕНЬ нравится, но ты стараешься не показывать", 2: "тебе нравится, хоть ты и делаешь вид, что так себе",
            1: "ну нормально, сойдёт", -1: "тебе не нравится, это намёк какой-то", -2: "ты это ненавидишь"}[like]
    await say(m, f"({uname(m)} подарил тебе: {gift}. {feel}. отреагируй коротко, 1–2 сообщения)")
    await m.answer(f"{'+' if delta > 0 else ''}{delta} к симпатии")


@router.message(Command("predict"))
async def cmd_predict(m: Message):
    if not await need_active(m) or not m.from_user:
        return
    u = store.user(m.from_user.id, uname(m))
    today = day_key()
    if u.get("predict_day") == today and u.get("predict"):
        await m.reply(f"я уже говорила: {u['predict']}")
        return
    parts = clean_parts(await ask([{"role": "user", "content": (
        f"(сделай {uname(m)} ехидное предсказание на сегодня, как гадалка-тролль. одно сообщение, до 25 слов. "
        "без плохих предсказаний про здоровье и смерть)"
    )}], m.chat.id, m.from_user.id, 200), 1)
    if parts:
        u["predict_day"], u["predict"] = today, parts[0]
        store.save()
        await m.reply(f"🔮 {parts[0]}")


RPS = {"камень": "камень", "к": "камень", "rock": "камень", "ножницы": "ножницы", "н": "ножницы",
       "scissors": "ножницы", "бумага": "бумага", "б": "бумага", "paper": "бумага"}
BEATS = {"камень": "ножницы", "ножницы": "бумага", "бумага": "камень"}


@router.message(Command("rps"))
async def cmd_rps(m: Message, command: CommandObject):
    if not await need_active(m) or not m.from_user:
        return
    pick = RPS.get((command.args or "").strip().lower())
    if not pick:
        await m.reply("камень, ножницы или бумага? пиши так: /rps камень")
        return
    if on_cooldown(("rps", m.from_user.id), 8):
        return
    mine = random.choice(list(BEATS))
    if mine == pick:
        res = random.choice(["ничья. скучно", "ничья, ты читаешь мои мысли? фу", "опять ничья, давай нормально"])
    elif BEATS[pick] == mine:
        store.add_aff(m.from_user.id, 3, day_key(), CHAT_AFF_CAP)
        res = random.choice(["ну выиграл и выиграл, не радуйся", "повезло. чистое везение", "ладно, +1 к уважению. чуть-чуть"])
    else:
        res = random.choice(["ха, лох", "даже не старалась", "это было предсказуемо", "иди тренируйся"])
    await m.reply(f"ты: {pick}\nя: {mine}\n\n{res}")


@router.message(Command("roast"))
async def cmd_roast(m: Message):
    if not await need_active(m) or on_cooldown(("roast", m.chat.id), 15):
        return
    r = m.reply_to_message
    if r and r.from_user and ME and r.from_user.id == ME.id:
        await m.reply("себя жарить не буду, я идеальна")
        return
    if r and r.from_user:
        target, said = r.from_user.first_name, (r.text or r.caption or "")[:400]
    else:
        target, said = uname(m), ""
    ctx = f" по сообщению: «{said}»" if said else ""
    await say(m, f"(прожарь {target}{ctx}. смешно и язвительно, 1–2 коротких предложения, одно сообщение. "
                 "только по поведению и словам, без внешности, национальности и прочего)", 250, 1)


@router.message(Command("duel"))
async def cmd_duel(m: Message):
    if not await need_active(m) or not m.from_user:
        return
    r = m.reply_to_message
    if not r or not r.from_user or r.from_user.is_bot or r.from_user.id == m.from_user.id:
        await m.reply("ответь этой командой на сообщение того, с кем дерёшься. с собой и с ботами нельзя")
        return
    if on_cooldown(("duel", m.chat.id), 30):
        await m.reply("арена на перерыве, подожди")
        return
    a, b = uname(m), r.from_user.first_name
    store.user(r.from_user.id, b)
    store.remember_member(m.chat.id, r.from_user.id)
    ra, rb = random.randint(1, 100), random.randint(1, 100)
    while ra == rb:
        rb = random.randint(1, 100)
    win_name, win_id = (a, m.from_user.id) if ra > rb else (b, r.from_user.id)
    store.add_aff(win_id, 5, day_key(), CHAT_AFF_CAP)
    await m.answer(f"⚔️ дуэль: {a} ({ra}) против {b} ({rb})")
    await say(m, f"(ты комментатор дуэли между {a} и {b}. опиши бой абсурдно и смешно в 2 коротких предложениях, "
                 f"побеждает {win_name}. одно сообщение)", 250, 1, reply=False)


@router.message(Command("quiz"))
async def cmd_quiz(m: Message):
    if not await need_active(m):
        return
    cid = m.chat.id
    if cid in quizzes:
        await m.reply("викторина уже идёт, отвечай давай")
        return
    if on_cooldown(("quiz", cid), 20):
        return
    topic = random.choice(["аниме", "видеоигры", "география", "животные", "еда", "кино", "музыка",
                           "наука", "история", "космос", "интернет", "рисование и искусство"])
    raw = await raw_llm([{"role": "user", "content": (
        f"придумай один вопрос для викторины на тему «{topic}», средней сложности, с точным коротким ответом (1–2 слова), "
        "в котором ты полностью уверена. ответь только json: "
        '{"q": "вопрос", "a": ["ответ", "допустимый вариант написания"]}'
    )}], 300, 0.9)
    try:
        d = json.loads(re.search(r"\{.*\}", raw, re.S).group(0))
        q, answers = str(d["q"]), [norm(x) for x in d["a"] if norm(x)]
        assert q and answers
    except Exception:
        log.info("quiz parse failed: %r", raw[:200])
        await m.reply("чёт ничего в голову не лезет. потом")
        return
    quiz = {"q": q, "a": answers, "shown": d["a"][0]}
    quizzes[cid] = quiz
    history[cid].append(("assistant", f"[ты устроила викторину] {q}"))
    await m.answer(f"🎯 викторина от мидзуки ({topic})\n\n{q}\n\nу вас {QUIZ_SECONDS} сек. +15 к симпатии первому")
    bg(quiz_timeout(m.bot, cid, quiz))


def norm(s) -> str:
    return re.sub(r"[^\w\s]", "", str(s).lower().replace("ё", "е")).strip()


async def quiz_timeout(bot: Bot, cid: int, quiz: dict) -> None:
    await asyncio.sleep(QUIZ_SECONDS)
    if quizzes.get(cid) is quiz:
        quizzes.pop(cid, None)
        history[cid].append(("assistant", f"[викторина] никто не угадал, ответ: {quiz['shown']}"))
        await bot.send_message(cid, f"время вышло, никто не знает. ответ: {quiz['shown']}. позорище")


async def check_quiz(m: Message, text: str) -> bool:
    quiz = quizzes.get(m.chat.id)
    if not quiz or not m.from_user:
        return False
    t = norm(text)
    ok = any(t == a or (len(a) >= 4 and re.search(rf"\b{re.escape(a)}\b", t)) for a in quiz["a"])
    if not ok:
        # короткий ответ во время викторины = попытка ответить; длинный текст — обычное сообщение
        if len(t.split()) <= 3 and (m.chat.type == "private" or is_mentioned(m, text) or random.random() < 0.3):
            await m.reply(random.choice(["мимо", "неа", "холодно", "не-а, думай ещё", "мдаа, нет", "даже близко нет"]))
        return len(t.split()) <= 3
    quizzes.pop(m.chat.id, None)
    store.add_aff(m.from_user.id, 15)
    history[m.chat.id].append(("assistant", f"[викторина] {uname(m)} угадал: {quiz['shown']}"))
    phrase = random.choice(["ну надо же, умный", "правильно. не ожидала", "угадал, наверное", "ладно, засчитано"])
    await m.reply(f"✅ {phrase}. ответ: {quiz['shown']}\n+15 к симпатии, {uname(m)}")
    return True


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
            await m.bot.set_message_reaction(m.chat.id, m.message_id, [ReactionTypeEmoji(emoji=random.choice(REACTIONS))])
        except Exception as e:
            log.info("reaction failed: %s", e)

    if NAME_RE.search(text) or random.random() < CHANNEL_COMMENT_CHANCE:
        content = text[:800] or "(пост без текста — картинка или видео)"
        parts = clean_parts(await ask([{"role": "user", "content": (
            f"это новый пост в канале «{m.chat.title}»:\n{content}\n\n"
            "оставь короткий едкий комментарий именно по содержанию поста, до 12 слов, одно сообщение")}], max_tokens=200), 1)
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
    if text.startswith("/"):
        return  # чужие или неизвестные команды

    c = store.chat(chat.id)
    if c is not None:
        c["last_seen"] = time.time()

    if m.is_automatic_forward:
        history[chat.id].append(("user", f"[пост канала]: {text[:500] or '(медиа)'}"))
        if NAME_RE.search(text) or random.random() < max(CHANNEL_COMMENT_CHANCE, 0.5):
            await reply_in_chat(m.bot, m, "(это новый пост из канала. прокомментируй его по содержанию, коротко и едко, одно сообщение)")
        return

    name = uname(m)
    if m.from_user:
        store.user(m.from_user.id, name)
        store.remember_member(chat.id, m.from_user.id)

    if await check_quiz(m, text):
        history[chat.id].append(("user", text if chat.type == "private" else f"{name}: {text}"))
        return

    history[chat.id].append(("user", text if chat.type == "private" else f"{name}: {text}"))
    kick_summary(chat.id)

    triggered = chat.type == "private" or is_mentioned(m, text)
    if triggered and m.from_user:
        delta = 1
        if NICE_RE.search(text):
            delta = 3
        if RUDE_RE.search(text):
            delta = -3
        store.add_aff(m.from_user.id, delta, day_key(), CHAT_AFF_CAP)

    if chat.type == "private":
        await reply_in_chat(m.bot, m)
        return

    now = time.time()
    random_hit = (
        not triggered
        and not persona.is_asleep(now_msk())
        and now - last_random.get(chat.id, 0) > 90
        and random.random() < GROUP_RANDOM_CHANCE
    )
    if triggered or random_hit:
        if random_hit:
            last_random[chat.id] = now
        await reply_in_chat(m.bot, m)


# ---------------- сама пишет ----------------
PROACTIVE_HINTS = [
    "расскажи что-то из своего сегодняшнего дня (события выше) — пожалуйся или похвастайся",
    "подколи кого-нибудь из чата по тому, о чём недавно говорили",
    "задай чату какой-нибудь дурацкий или неожиданный вопрос",
    "поделись случайной мыслью по поводу того, чем ты сейчас занята",
    "скажи что-нибудь про пельменя или тёму",
]


async def proactive_loop(bot: Bot):
    await asyncio.sleep(30)
    while True:
        try:
            now = now_msk()
            if not persona.is_asleep(now) and (now.hour >= 10 or now.hour < 1):
                today = now.strftime("%Y-%m-%d")
                for cid_s, c in list(store.data["chats"].items()):
                    if c["type"] == "channel":
                        continue
                    if c["type"] == "private" and time.time() - c.get("last_seen", 0) > 3 * 86400:
                        continue  # не долбим тех, кто давно пропал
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
                        msgs.append({"role": "user", "content": f"(напиши сама первой: {random.choice(PROACTIVE_HINTS)}. без приветствия, 1–2 коротких сообщения)"})
                        parts = clean_parts(await ask(msgs, chat_id=cid))
                        if parts:
                            await send_parts(bot, cid, parts)
                            c["proactive_n"] += 1
                            c["last_proactive"] = time.time()
                            store.save()
        except Exception as e:
            log.warning("proactive loop error: %s", e)
        await asyncio.sleep(600)


async def saver():
    while True:
        await asyncio.sleep(15)
        try:
            memory.save()
        except Exception as e:
            log.warning("memory save failed: %s", e)


async def periodic_store_save():
    while True:
        await asyncio.sleep(120)
        try:
            store.save()
        except Exception as e:
            log.warning("store save failed: %s", e)


COMMANDS = [
    ("help", "что я умею"), ("now", "чем я занята"), ("diary", "мой дневник"),
    ("rep", "как я к тебе отношусь"), ("top", "топ симпатии в чате"), ("gift", "подарить мне что-то"),
    ("predict", "предсказание на сегодня"), ("rps", "камень-ножницы-бумага"), ("quiz", "викторина"),
    ("duel", "дуэль (ответом на сообщение)"), ("roast", "прожарка (ответом на сообщение)"),
]


async def main():
    global ME
    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=None))
    ME = await bot.get_me()
    log.info("started as @%s, model %s via %s", ME.username, MODEL, BASE_URL)
    try:
        await bot.set_my_commands([BotCommand(command=c, description=d) for c, d in COMMANDS])
    except Exception as e:
        log.info("set_my_commands failed: %s", e)
    dp = Dispatcher()
    dp.include_router(router)
    for coro in (proactive_loop(bot), saver(), periodic_store_save()):
        bg(coro)
    try:
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        memory.save()
        store.save()


if __name__ == "__main__":
    asyncio.run(main())
