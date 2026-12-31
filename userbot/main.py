"""
Miqot Food — e'lon guruhlariga kunlik menyuni egasining o'z akkauntidan tashlovchi.

Qanday ishlaydi:
  * Egasi "Saqlangan xabarlar"ga izohi #menyu bilan boshlanadigan rasm/matn yuboradi.
  * Dastur shu menyuni tanlangan guruhlarga jadval bo'yicha (Riyadh vaqti) tashlaydi,
    har guruh orasida 1-2 daqiqa tanaffus qiladi.
  * Boshqaruv faqat Saqlangan xabarlar orqali (#yordam). Guruhlarda hech qachon buyruqqa
    javob bermaydi.

Kuzatuv (kuzatuv.py): tanlangan guruhlarda kimdir ovqat, dastavka, ziyofat so'rasa, Saqlangan
xabarlarga guruh nomi, yozgan odam, matn va xabar havolasi bilan ogohlantirish keladi.
Guruhga hech narsa yozilmaydi. Buyruqlar: #kuzatuv, #sozlar, #soz_qosh, #soz_olib.

Kirish: bir martalik veb-sahifa (LOGIN_PASSWORD bilan himoyalangan). Telegram kodi va
ikki bosqichli parol faqat shu sahifaga yoziladi; sessiya DATA_DIR dagi faylda saqlanadi.

Railway o'zgaruvchilari:
  API_ID, API_HASH      — my.telegram.org dan
  LOGIN_PASSWORD        — kirish sahifasini ochadigan parol (o'zingiz o'ylab topasiz)
  DATA_DIR              — volume yo'li (masalan /data)
  SLOTS                 — ixtiyoriy, standart "06:20,11:30,12:30,15:30,17:00,21:00"
  PAUSE_MIN, PAUSE_MAX  — ixtiyoriy, guruhlar orasidagi tanaffus soniyada (standart 60 va 120)
  TIMEZONE              — ixtiyoriy, standart Asia/Riyadh
"""
import asyncio
import copy
import hmac
import html
import json
import os
import random
import re
import sys
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import aiohttp
from aiohttp import web
from telethon import TelegramClient, events, errors, utils
from telethon.sessions import StringSession
from telethon.tl.functions.messages import SendMultiMediaRequest
from telethon.tl.types import (Channel, Chat, InputSingleMedia, User, UpdateNewChannelMessage,
                               UpdateNewMessage)

import kuzatuv

try:
    sys.stdout.reconfigure(line_buffering=True)   # loglar darrov ko'rinsin
except Exception:
    pass

API_ID = int(os.environ.get("API_ID", "0") or 0)
API_HASH = os.environ.get("API_HASH", "")
LOGIN_PASSWORD = os.environ.get("LOGIN_PASSWORD", "")
DATA_DIR = os.environ.get("DATA_DIR", ".")
TZ = ZoneInfo(os.environ.get("TIMEZONE", "Asia/Riyadh"))
SLOTS = [s.strip() for s in os.environ.get(
    "SLOTS", "06:20,11:30,12:30,15:30,17:00,21:00").split(",") if s.strip()]
BREAKFAST_SLOTS = [s.strip() for s in os.environ.get(
    "BREAKFAST_SLOTS", "06:20").split(",") if s.strip()]   # bu vaqtlarda faqat nonushta menyusi
ENV_AD_SLOTS = [s.strip() for s in os.environ.get(
    "AD_SLOTS", "12:00,13:00,14:00,14:45,16:00,18:00").split(",") if s.strip()]
AD_COUNT = int(os.environ.get("AD_COUNT", "6"))            # kuniga nechta reklama vaqti
AD_EARLIEST = os.environ.get("AD_EARLIEST", "10:30")       # eng erta reklama vaqti
AD_LATEST = os.environ.get("AD_LATEST", "22:00")           # eng kech reklama vaqti
AD_MENU_GAP = 20      # menyu vaqtidan kamida shuncha daqiqa uzoq
AD_GAP = int(os.environ.get("AD_GAP", "45"))   # ikki reklama orasida kamida shuncha daqiqa


AD_FIXED = [s.strip() for s in os.environ.get(
    "AD_FIXED", "10:30,19:30,21:30").split(",") if s.strip()]   # har doim turadigan reklama vaqtlari (o'zgarmaydi)


def ad_slots():
    """Reklama vaqtlari: haftalik faollik bo'yicha o'zi tanlaganlari (yoki Railway'dagi AD_SLOTS)
    va har doim turadigan AD_FIXED kechki vaqtlar."""
    if os.environ.get("ADS_OFF", "0") == "1":   # reklamalar vaqtincha o'chirilgan (matnlari saqlanadi)
        return []
    auto = STATE.get("ad_slots") or []
    if len(auto) != AD_COUNT:          # soni o'zgargan bo'lsa, Railway'dagi AD_SLOTS ishlatiladi
        auto = ENV_AD_SLOTS
    if AD_COUNT <= 0:                  # faqat doimiy vaqtlar (AD_FIXED)
        auto = []
    return sorted(set(auto) | set(AD_FIXED), key=_mins)
AD_LATE_MIN = 60   # reklama vaqtidan bir soatdan ko'p kechiksa, o'tkazib yuboriladi
PAUSE_MIN = int(os.environ.get("PAUSE_MIN", "60"))
PAUSE_MAX = int(os.environ.get("PAUSE_MAX", "120"))
PORT = int(os.environ.get("PORT", "8080"))
BOT_API_URL = os.environ.get("BOT_API_URL", "").rstrip("/")   # Miqot botning manzili (sanoq uchun)
STATS_KEY = os.environ.get("STATS_KEY", "")
LINK_TEXT = os.environ.get("LINK_TEXT", "🛍 Buyurtma berish:")

os.makedirs(DATA_DIR, exist_ok=True)
SESSION_FILE = os.path.join(DATA_DIR, "session.txt")
STATE_FILE = os.path.join(DATA_DIR, "state.json")

DEVICE = dict(device_model="Miqot avto-e'lon", system_version="server", app_version="1.0")


def now():
    return datetime.now(TZ)


def today_str():
    return now().strftime("%Y-%m-%d")


def slot_dt(day, hhmm):
    h, m = map(int, hhmm.split(":"))
    return datetime(day.year, day.month, day.day, h, m, tzinfo=TZ)


# ---------------- holat (volume'da saqlanadi) ----------------

def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            st = json.load(f)
    except Exception:
        st = {}
    st.setdefault("groups", {})        # id(str) -> nom
    st.setdefault("listing", {})       # oxirgi #guruhlar ro'yxati: raqam(str) -> {"id","title"}
    st.setdefault("menu", None)        # {"date","msg_id"} — asosiy menyu, faqat o'sha kuni
    st.setdefault("tags", {})          # guruh id -> havola belgisi (g1, g2, ...)
    st.setdefault("nolink", [])        # havola qo'shilmaydigan guruhlar
    st.setdefault("ads", [])           # [{"msg_id"}] — #elon reklamalari, o'chirilguncha
    st.setdefault("ad_next", 0)        # navbatdagi reklama (reklamalar navbat bilan ketadi)
    st.setdefault("breakfast", None)   # {"msg_id"} — nonushta, yangisi kelguncha har kuni
    w = st.setdefault("watch", {})     # guruhlardagi ovqat so'rovlarini kuzatish
    w.setdefault("on", True)
    w.setdefault("ads_too", False)     # reklamaga o'xshaganlarini ham yuborish
    w.setdefault("words", copy.deepcopy(kuzatuv.DEFAULT_WORDS))
    for cat, words in kuzatuv.DEFAULT_WORDS.items():
        w["words"].setdefault(cat, list(words))
    w.setdefault("stats", {})
    w.setdefault("only", {})           # faqat kuzatiladigan guruhlar (menyu/reklama ketmaydi): id -> nom          # {"date","alerts","ads","dups"}
    st.setdefault("day", {})           # {"date","stopped","slots":{hhmm:[gid,...]},"fails":{gid:sabab},"sent":n,"reported","no_menu_told"}
    return st


def save_state(st):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=1)
    os.replace(tmp, STATE_FILE)


def day_state(st):
    d = st.get("day") or {}
    if d.get("date") != today_str():
        d = {"date": today_str(), "stopped": False, "slots": {}, "fails": {}, "sent": 0,
             "reported": False, "no_menu_told": False}
        st["day"] = d
    return d


STATE = load_state()
STATE_LOCK = asyncio.Lock()


# ---------------- sessiya ----------------

def read_session():
    try:
        with open(SESSION_FILE, encoding="utf-8") as f:
            return f.read().strip()
    except Exception:
        return ""


def write_session(s):
    with open(SESSION_FILE, "w", encoding="utf-8") as f:
        f.write(s)
    try:
        os.chmod(SESSION_FILE, 0o600)
    except Exception:
        pass


client = None          # ishlayotgan TelegramClient (kirgandan keyin)
login = {"client": None, "phone": None, "hash": None, "need_2fa": False}
fails = {"n": 0, "until": 0}


# ---------------- kirish sahifasi ----------------

PAGE = """<!doctype html><html lang="uz"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Miqot avto-e'lon</title>
<style>body{{font-family:-apple-system,system-ui,sans-serif;background:#0f1b3d;color:#fff;
max-width:420px;margin:40px auto;padding:0 16px}}h2{{color:#e6b84c}}
input,button{{width:100%;box-sizing:border-box;font-size:18px;padding:12px;margin:8px 0;border-radius:10px;border:0}}
button{{background:#e6b84c;color:#0f1b3d;font-weight:700}}.m{{background:#1c2b55;padding:12px;border-radius:10px}}</style>
</head><body><h2>Miqot avto-e'lon</h2>{body}</body></html>"""


def page(body):
    return web.Response(text=PAGE.format(body=body), content_type="text/html")


def form(fields, note=""):
    inputs = "".join(
        f'<input name="{n}" type="{t}" placeholder="{html.escape(p)}" autocomplete="off" required>'
        for n, t, p in fields)
    return page((f'<p class="m">{note}</p>' if note else "") +
                f'<form method="post">{inputs}<button>Davom etish</button></form>')


def pw_ok(given):
    if not LOGIN_PASSWORD:
        return False
    return hmac.compare_digest(given.encode(), LOGIN_PASSWORD.encode())


async def h_index(request):
    if client is not None:
        return page('<p class="m">✅ Akkaunt ulangan. Dastur ishlayapti.<br><br>'
                    "Boshqarish: Telegram'dagi Saqlangan xabarlarga <b>#yordam</b> deb yozing.</p>")
    if not API_ID or not API_HASH or not LOGIN_PASSWORD:
        return page('<p class="m">Railway o\'zgaruvchilari to\'liq emas: API_ID, API_HASH va '
                    "LOGIN_PASSWORD kerak.</p>")
    if login["need_2fa"]:
        return form([("pw", "password", "Kirish sahifasi paroli"),
                     ("twofa", "password", "Telegram ikki bosqichli parolingiz")],
                    "Akkauntingizda ikki bosqichli parol bor.")
    if login["hash"]:
        return form([("pw", "password", "Kirish sahifasi paroli"),
                     ("code", "text", "Telegram yuborgan kod")],
                    "Telegram ilovangizga kod keldi. Shu yerga yozing.")
    return form([("pw", "password", "Kirish sahifasi paroli"),
                 ("phone", "tel", "Telefon raqami (+966...)")])


async def h_post(request):
    global client
    if client is not None:
        raise web.HTTPFound("/")
    if time.time() < fails["until"]:
        return page('<p class="m">Ko\'p marta xato parol kiritildi. 15 daqiqadan keyin urinib ko\'ring.</p>')
    data = await request.post()
    if not pw_ok(data.get("pw", "")):
        fails["n"] += 1
        if fails["n"] >= 5:
            fails["n"], fails["until"] = 0, time.time() + 900
        return page('<p class="m">Kirish sahifasi paroli noto\'g\'ri. <a href="/" style="color:#e6b84c">Qaytish</a></p>')
    fails["n"] = 0
    try:
        if login["need_2fa"]:
            c = login["client"]
            await c.sign_in(password=data.get("twofa", ""))
            return await finish_login()
        if login["hash"]:
            c = login["client"]
            code = re.sub(r"\D", "", data.get("code", ""))
            try:
                await c.sign_in(phone=login["phone"], code=code, phone_code_hash=login["hash"])
            except errors.SessionPasswordNeededError:
                login["need_2fa"] = True
                raise web.HTTPFound("/")
            return await finish_login()
        phone = re.sub(r"[^\d+]", "", data.get("phone", ""))
        c = TelegramClient(StringSession(), API_ID, API_HASH, **DEVICE)
        await c.connect()
        sent = await c.send_code_request(phone)
        login.update(client=c, phone=phone, hash=sent.phone_code_hash, need_2fa=False)
        raise web.HTTPFound("/")
    except web.HTTPException:
        raise
    except (errors.PhoneCodeInvalidError, errors.PasswordHashInvalidError):
        return page('<p class="m">Kod yoki parol noto\'g\'ri. <a href="/" style="color:#e6b84c">Qaytadan</a></p>')
    except errors.PhoneCodeExpiredError:
        await reset_login()
        return page('<p class="m">Kodning muddati o\'tdi. <a href="/" style="color:#e6b84c">Boshidan boshlash</a></p>')
    except Exception as e:
        await reset_login()
        return page(f'<p class="m">Xato: {html.escape(type(e).__name__)}. '
                    '<a href="/" style="color:#e6b84c">Boshidan boshlash</a></p>')


async def reset_login():
    c = login.get("client")
    login.update(client=None, phone=None, hash=None, need_2fa=False)
    if c:
        try:
            await c.disconnect()
        except Exception:
            pass


async def finish_login():
    c = login["client"]
    write_session(c.session.save())
    login.update(client=None, phone=None, hash=None, need_2fa=False)
    await start_client(c)
    await c.send_message("me", "✅ Miqot avto-e'lon ulandi.\n\n" + HELP)
    raise web.HTTPFound("/")


async def h_health(request):
    return web.Response(text="ok")


# ---------------- Telegram tomoni ----------------

HELP = (
    "📋 Buyruqlar (shu Saqlangan xabarlarga yozing):\n\n"
    "#menyu — rasmning izohini yoki matnni shu so'z bilan boshlang. Bugungi asosiy menyu bo'ladi.\n"
    "#nonushta — xuddi shunday, nonushta menyusi. Faqat nonushta vaqtida tashlanadi va "
    "yangisini yubormaguningizcha har kuni qayta ishlatiladi.\n"
    "#nonushta_ochir — nonushta menyusini o'chiradi (ertalab hech narsa ketmaydi)\n"
    "#elon — rasm izohini yoki matnni shu so'z bilan boshlasangiz, reklama bo'ladi. "
    "Har kuni reklama vaqtlarida ketadi, o'chirilguncha. Bir nechta bo'lsa, navbat bilan.\n"
    "#elonlar — reklamalar ro'yxati · #elon_ochir 1 — 1-reklamani o'chirish · "
    "#sinov elon 1 — ko'rib chiqish\n"
    "#guruhlar — siz a'zo guruhlar raqam bilan chiqadi (✅ = tanlangan)\n"
    "#qosh 1 3 5 — shu raqamli guruhlarni ro'yxatga qo'shish\n"
    "#olib 3 — guruhni ro'yxatdan olish\n"
    "#sinov — asosiy menyuni shu yerga namuna qilib yuboradi\n"
    "#sinov nonushta — nonushta menyusini namuna qilib yuboradi\n"
    "#sinov 4 — menyuni hozir 4-raqamli chatga bir marta yuboradi (#sinov nonushta 4 ham bo'ladi)\n"
    "#holat — bugungi holat\n"
    "#hisobot — qaysi guruhdan nechta odam botga kirdi va buyurtma berdi\n"
    "#faollik — guruhlar faolligi: a'zolar, so'nggi 7 kunlik xabarlar, faol soatlar (#faollik 14 — 14 kun)\n"
    "#havola_tekshir — bugungi menyular yozuvi o'chirilganmi tekshiradi (o'chganlariga keyin havolasiz)\n"
    "#havolasiz 3 — 3-guruhga havolasiz yuborish (havola taqiqlangan guruhlar uchun)\n"
    "#havolali 3 — havolani qaytarish\n"
    "#kuzatuv — guruhlarda ovqat/dastavka/ziyofat so'raganlarni kuzatish holati "
    "(#kuzatuv yop / #kuzatuv och, #kuzatuv sinov matn — so'zni sinash)\n"
    "#kuzat_qosh 4 — 4-guruhni faqat kuzatish (menyu/reklama ketmaydi) · #kuzat_olib 4\n"
    "#sozlar — kuzatiladigan so'zlar · #soz_qosh ovqat: dastavka, osh bormi · "
    "#soz_olib ovqat: 3 (toifalar: ovqat, ziyofat, joy, kontekst, istisno)\n"
    "#toxta — bugun boshqa tashlamaydi\n"
    "#davom — bugun yana davom etadi\n\n"
    f"Nonushta vaqti: {', '.join(BREAKFAST_SLOTS)}. Asosiy menyu: "
    f"{', '.join(s for s in SLOTS if s not in BREAKFAST_SLOTS)}. Reklama vaqtlari har hafta guruhlar faolligiga qarab o'zi tanlanadi (#holat da ko'rinadi) (Riyadh). Guruhlar orasida {PAUSE_MIN // 60}-{PAUSE_MAX // 60} daqiqa tanaffus."
)


def strip_tag(text):
    return re.sub(r"^\s*#(menyu|nonushta)\b[ \t]*\n?", "", text or "", flags=re.IGNORECASE)


def is_breakfast(slot):
    return slot in BREAKFAST_SLOTS


def menu_ready(breakfast):
    if breakfast:
        return bool(STATE.get("breakfast"))
    return (STATE.get("menu") or {}).get("date") == today_str()


async def get_menu_msg(breakfast=False):
    if not menu_ready(breakfast):
        return None
    m = STATE["breakfast"] if breakfast else STATE["menu"]
    return await client.get_messages("me", ids=m["msg_id"])


TAG_RE = re.compile(r"^\s*#(menyu|nonushta|elon|e'lon)(?![\w_])[ \t]*\n?", re.IGNORECASE)


def utf16_len(t):
    return len(t.encode("utf-16-le")) // 2


def clean_caption(m):
    """Xabar matni va formatlari (qalin, havola, Premium emoji). #menyu/#nonushta olib tashlanadi,
    formatlarning joyi shunga qarab suriladi."""
    text = m.message or ""
    ents = list(m.entities or [])
    mt = TAG_RE.match(text)
    if not mt:
        return text, ents
    cut = utf16_len(text[:mt.end()])
    out = []
    for e in ents:
        end = e.offset + e.length
        if end <= cut:
            continue                      # #menyu so'zining o'z belgisi
        e = copy.copy(e)
        start = max(e.offset, cut)
        e.length = end - start
        e.offset = start - cut
        out.append(e)
    return text[mt.end():], out


_STRIP_RE = re.compile(r"(?:https?://)?(?:t\.me|telegram\.me|wa\.me)/\S*|https?://\S+|@(?=[A-Za-z]\w{3,})", re.I)
_LINK_ENTS = ("MessageEntityUrl", "MessageEntityTextUrl", "MessageEntityMention", "MessageEntityMentionName",
              "InputMessageEntityMentionName")


_PHONE_LINE_RE = re.compile(r"(?:\+?\d[\d\s\-().]{7,}\d)")


def strip_links(text, ents, phones=False):
    """Havolasiz guruhlar uchun: t.me/http havola yoki @nom bor qatorlarni olib tashlaydi,
    havola formatlarini o'chiradi, qolgan formatlarni suradi."""
    # havola yoki @nom bor qatorlar butunlay olib tashlanadi (masalan "Buyurtma: @bot")
    spans, pos = [], 0
    for line in (text or "").splitlines(keepends=True):
        if _STRIP_RE.search(line) or (phones and any(
                sum(ch.isdigit() for ch in m.group()) >= 9 for m in _PHONE_LINE_RE.finditer(line))):
            spans.append((pos, pos + len(line)))
        pos += len(line)
    bad = _LINK_ENTS + (("MessageEntityPhone",) if phones else ())
    keep = [e for e in (ents or []) if type(e).__name__ not in bad]
    if not spans:
        return text, keep
    u = lambda i: utf16_len(text[:i])
    uspans = [(u(a), u(b)) for a, b in spans]
    out_ents = []
    for e in keep:
        start, end = e.offset, e.offset + e.length
        def shift(x):
            d = 0
            for a, b in uspans:
                if b <= x:
                    d += b - a
                elif a < x:
                    d += x - a
            return x - d
        ns, ne = shift(start), shift(end)
        if ne > ns:
            e = copy.copy(e)
            e.offset, e.length = ns, ne - ns
            out_ents.append(e)
    pieces, last = [], 0
    for a, b in spans:
        pieces.append(text[last:a])
        last = b
    pieces.append(text[last:])
    return "".join(pieces), out_ents


def has_media(m):
    return bool(m.media) and not getattr(m, "web_preview", None)


async def album_of(msg):
    """Menyu albom bo'lsa, undagi hamma rasm/videolarni tartib bilan qaytaradi."""
    gid = getattr(msg, "grouped_id", None)
    if not gid:
        return [msg]
    ids = list(range(max(1, msg.id - 10), msg.id + 11))
    around = await client.get_messages("me", ids=ids)
    items = [m for m in around if m and getattr(m, "grouped_id", None) == gid and has_media(m)]
    items.sort(key=lambda m: m.id)
    return items or [msg]


_bot_name = {"v": os.environ.get("BOT_USERNAME", "").lstrip("@")}


async def fetch_stats():
    """Miqot botdan havola belgilari bo'yicha sanoqni oladi. Bo'lmasa None."""
    if not BOT_API_URL or not STATS_KEY:
        return None
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as sess:
            async with sess.get(f"{BOT_API_URL}/api/manba", params={"key": STATS_KEY}) as r:
                if r.status != 200:
                    print(f"Sanoq olinmadi: HTTP {r.status}")
                    return None
                data = await r.json()
        if data.get("bot"):
            _bot_name["v"] = data["bot"]
        return data
    except Exception as e:
        print(f"Sanoq olinmadi: {e!r}")
        return None


async def bot_name():
    if not _bot_name["v"]:
        await fetch_stats()
    return _bot_name["v"]


def tag_of(gid):
    """Har guruhning doimiy belgisi: g1, g2, ... (yangi guruhga yangi raqam)."""
    tags = STATE["tags"]
    if gid not in tags:
        used = {int(t[1:]) for t in tags.values() if t[1:].isdigit()}
        n = 1
        while n in used:
            n += 1
        tags[gid] = f"g{n}"
    return tags[gid]


async def link_for(gid):
    """Shu guruh uchun botga olib boradigan havola (yoki None)."""
    if os.environ.get("ADD_LINK", "1") == "0":     # egasi: pastdagi havola qo'shilmasin
        return None
    if gid in STATE["nolink"]:
        return None
    name = await bot_name()
    if not name:
        return None
    async with STATE_LOCK:
        tag = tag_of(gid)
        save_state(STATE)
    return f"https://t.me/{name}?start={tag}"


def add_link(text, link):
    if not link:
        return text
    return (text.rstrip() + "\n\n" if text.strip() else "") + f"{LINK_TEXT} {link}"


NO_MEDIA_ERRORS = tuple(e for e in (getattr(errors, n, None) for n in (
    "ChatSendPhotosForbiddenError", "ChatSendMediaForbiddenError", "ChatSendVideosForbiddenError",
    "ChatSendDocsForbiddenError")) if e)


async def send_menu(target, msg, link=None, plain=False):
    """plain=True — havolasiz guruh: havola ham, yozuvdagi @nom va t.me havolalar ham olib tashlanadi."""
    if plain:
        link = None
    try:
        return await _send_menu(target, msg, link, plain)
    except (errors.MediaCaptionTooLongError, errors.MessageTooLongError):
        if not link:
            raise
        await _send_menu(target, msg, None, plain)   # izoh juda uzun — havolasiz yuboramiz
        return []
    except NO_MEDIA_ERRORS:
        return await send_text_only(target, msg, link, plain)   # guruhda rasm taqiqlangan — faqat matn


async def send_text_only(target, msg, link=None, plain=False):
    """Rasm taqiqlangan guruh uchun: menyu/reklamaning faqat matni (formatlari bilan)."""
    items = await album_of(msg) if has_media(msg) else [msg]
    src = next((m for m in items if (m.message or "").strip()), None)
    if src is None:
        raise RuntimeError("rasm taqiqlangan, menyuda matn yo'q")
    text, ents = clean_caption(src)
    if plain:
        text, ents = strip_links(text, ents, plain >= 2)
    text = add_link(text, link)
    m = await client.send_message(target, text, formatting_entities=ents, parse_mode=None,
                                  link_preview=False)
    print(f"Rasmsiz (faqat matn) yuborildi: {target}")
    return [(m.id, True)] if m else []


async def _send_menu(target, msg, link=None, plain=False):
    items = await album_of(msg)
    if len(items) > 1:
        peer = await client.get_input_entity(target)
        multi = []
        cap_i = next((i for i, m in enumerate(items) if (m.message or "").strip()), 0)
        split_text = None
        for i, m in enumerate(items):
            text, ents = clean_caption(m)
            if plain:
                text, ents = strip_links(text, ents, plain >= 2)
            if plain == 3:              # rasmlar yozuvsiz, matn keyin alohida xabar
                if text.strip() and split_text is None:
                    split_text = (text, ents)
                text, ents = "", []
            if i == cap_i:
                text = add_link(text, link)
            multi.append(InputSingleMedia(
                media=utils.get_input_media(m.media), message=text,
                random_id=random.randrange(-2 ** 63, 2 ** 63), entities=ents or None))
        res = await client(SendMultiMediaRequest(peer=peer, multi_media=multi))
        out = []
        for u in getattr(res, "updates", []) or []:
            m = getattr(u, "message", None)
            if isinstance(u, (UpdateNewChannelMessage, UpdateNewMessage)) and getattr(m, "id", None):
                out.append((m.id, bool((getattr(m, "message", "") or "").strip())))
        if split_text:
            await asyncio.sleep(3)
            tm = await client.send_message(target, split_text[0], formatting_entities=split_text[1] or None,
                                           parse_mode=None, link_preview=False)
            if tm:
                out.append((tm.id, True))
        return out
    text, ents = clean_caption(msg)
    if plain:
        text, ents = strip_links(text, ents, plain >= 2)
    text = add_link(text, link)
    if has_media(msg) and plain == 3 and text.strip():
        p = await client.send_file(target, msg.media, caption="", parse_mode=None)
        await asyncio.sleep(3)
        t = await client.send_message(target, text, formatting_entities=ents, parse_mode=None,
                                      link_preview=False)
        return [(p.id, False)] + ([(t.id, True)] if t else [])
    if has_media(msg):
        m = await client.send_file(target, msg.media, caption=text, formatting_entities=ents,
                                   parse_mode=None)
    else:
        m = await client.send_message(target, text, formatting_entities=ents, parse_mode=None,
                                      link_preview=False)
    return [(m.id, bool(text.strip()))] if m else []


def next_slot_text(breakfast=None):
    d = STATE["day"]
    n = now()
    for s in SLOTS:
        if breakfast is not None and is_breakfast(s) != breakfast:
            continue
        if s not in d["slots"] and slot_dt(n, s) > n - timedelta(minutes=1):
            return s
    return None


async def cmd_listing(event):
    rows, i = [], 0
    listing = {}
    async for dlg in client.iter_dialogs():
        ent = dlg.entity
        is_group = isinstance(ent, Chat) or (isinstance(ent, Channel) and ent.megagroup)
        if not is_group or getattr(ent, "left", False):
            continue
        i += 1
        gid = str(utils.get_peer_id(ent))
        listing[str(i)] = {"id": gid, "title": dlg.name}
        mark = "✅" if gid in STATE["groups"] else ("👁" if gid in STATE["watch"]["only"] else "▫️")
        nl = " 🚫havolasiz" if gid in STATE["nolink"] and gid in STATE["groups"] else ""
        rows.append(f"{i}. {mark} {dlg.name}{nl}")
    async with STATE_LOCK:
        STATE["listing"] = listing
        save_state(STATE)
    if not rows:
        await event.reply("Siz a'zo bo'lgan guruh topilmadi.")
        return
    head = (f"Guruhlar ({len(STATE['groups'])} ta tanlangan). Qo'shish: #qosh 1 3, olish: #olib 2\n"
            "👁 = faqat kuzatiladi (menyu ketmaydi): #kuzat_qosh 4 / #kuzat_olib 4\n\n")
    text = head
    for r in rows:
        if len(text) + len(r) > 3800:
            await event.reply(text)
            text = ""
        text += r + "\n"
    await event.reply(text)


def numbers(arg):
    return [x for x in re.findall(r"\d+", arg)]


async def cmd_add_remove(event, arg, add):
    if not STATE["listing"]:
        await event.reply("Avval #guruhlar deb yozing, keyin raqam bilan tanlang.")
        return
    done, bad = [], []
    async with STATE_LOCK:
        for n in numbers(arg):
            item = STATE["listing"].get(n)
            if not item:
                bad.append(n)
                continue
            if add:
                STATE["groups"][item["id"]] = item["title"]
                STATE["watch"]["only"].pop(item["id"], None)
                tag_of(item["id"])
            else:
                STATE["groups"].pop(item["id"], None)
            done.append(item["title"])
        save_state(STATE)
    word = "qo'shildi" if add else "olib tashlandi"
    msg = (f"✅ {word}: " + ", ".join(done)) if done else "Hech narsa o'zgarmadi."
    if bad:
        msg += f"\nBunday raqam yo'q: {', '.join(bad)}"
    msg += f"\nJami tanlangan: {len(STATE['groups'])} ta"
    await event.reply(msg)


async def cmd_ads_list(event):
    if not STATE["ads"]:
        await event.reply("Reklama yo'q. Qo'shish: rasm izohini yoki matnni #elon bilan boshlang.")
        return
    lines = [f"📢 Reklamalar ({len(STATE['ads'])} ta), har kuni {', '.join(ad_slots())} da navbat bilan:"]
    for i, ad in enumerate(STATE["ads"], 1):
        m = await client.get_messages("me", ids=ad["msg_id"])
        if m is None:
            first = "(Saqlangan xabarlardan o'chirilgan)"
        else:
            body, _ = clean_caption(m)
            first = (body.strip().splitlines() or ["(matnsiz rasm)"])[0][:60]
        lines.append(f"{i}. {first}")
    lines.append("\nO'chirish: #elon_ochir 1 · hammasi: #elon_ochir hammasi · ko'rish: #sinov elon 1")
    await event.reply("\n".join(lines))


async def cmd_status(event):
    async with STATE_LOCK:
        d = day_state(STATE)
        save_state(STATE)
    menu = "bor ✅" if menu_ready(False) else "yo'q ❌"
    bf = "bor ✅" if menu_ready(True) else "yo'q ❌"
    nxt = next_slot_text()
    lines = [f"📊 Bugun ({today_str()})",
             f"Asosiy menyu: {menu}",
             f"Nonushta menyusi: {bf}",
             f"Reklamalar: {len(STATE['ads'])} ta, vaqtlari: {', '.join(ad_slots()) or 'o‘chirilgan'}",
             f"Guruhlar: {len(STATE['groups'])} ta",
             f"Kuzatuv: {'yoqilgan' if STATE['watch'].get('on') else 'o‘chirilgan'}, bugun "
             f"{watch_stats()['alerts']} ta so'rov topildi (#kuzatuv)",
             f"Tashlangan xabarlar: {d['sent']} ta",
             f"Holat: {'⏸ to‘xtatilgan' if d['stopped'] else '▶️ ishlayapti'}",
             f"Keyingi vaqt: {nxt or 'bugun qolmadi'}"]
    if d["fails"]:
        lines.append(f"Qabul qilmagan guruhlar: {len(d['fails'])} ta")
    await event.reply("\n".join(lines))


async def on_saved(event):
    """Faqat Saqlangan xabarlardagi (o'zingizga) yozuvlar."""
    msg = event.message
    text = (msg.raw_text or "").strip()
    low = text.lower()
    if low.startswith("#") and await watch_command(event, text, low):
        return
    if low.startswith("#menyu"):
        async with STATE_LOCK:
            STATE["menu"] = {"date": today_str(), "msg_id": msg.id}
            d = day_state(STATE)
            save_state(STATE)
        nxt = next_slot_text(False)
        await asyncio.sleep(2)            # albomning qolgan rasmlari ham kelib olsin
        n_items = len(await album_of(msg)) if has_media(msg) else 0
        await event.reply(
            f"✅ Bugungi asosiy menyu saqlandi{f' ({n_items} ta rasm/video)' if n_items else ''}. "
            f"{len(STATE['groups'])} ta guruhga tashlanadi.\n"
            f"Keyingi vaqt: {nxt or 'bugun vaqt qolmadi'}\n"
            "Ko'rinishini tekshirish: #sinov")
        return
    if low.startswith("#nonushta_ochir") or low.startswith("#nonushta ochir"):
        async with STATE_LOCK:
            STATE["breakfast"] = None
            save_state(STATE)
        await event.reply("🗑 Nonushta menyusi o'chirildi. Ertalab guruhlarga hech narsa ketmaydi.")
        return
    if low.startswith("#nonushta"):
        async with STATE_LOCK:
            STATE["breakfast"] = {"msg_id": msg.id}
            save_state(STATE)
        nxt = next_slot_text(True)
        await asyncio.sleep(2)
        n_items = len(await album_of(msg)) if has_media(msg) else 0
        await event.reply(
            f"✅ Nonushta menyusi saqlandi{f' ({n_items} ta rasm/video)' if n_items else ''}. Har kuni {', '.join(BREAKFAST_SLOTS)} da "
            f"{len(STATE['groups'])} ta guruhga tashlanadi, yangisini yubormaguningizcha.\n"
            f"Keyingi nonushta vaqti: {nxt or 'ertaga'}\n"
            "Ko'rinishini tekshirish: #sinov nonushta")
        return
    if low.startswith("#elonlar") or low.startswith("#e'lonlar"):
        await cmd_ads_list(event)
        return
    if low.startswith("#elon_ochir") or low.startswith("#e'lon_ochir"):
        arg = text.split(None, 1)[1] if len(text.split(None, 1)) > 1 else ""
        async with STATE_LOCK:
            if "hammasi" in arg.lower():
                gone = len(STATE["ads"])
                STATE["ads"] = []
            else:
                idx = sorted({int(x) - 1 for x in numbers(arg)}, reverse=True)
                gone = 0
                for i in idx:
                    if 0 <= i < len(STATE["ads"]):
                        STATE["ads"].pop(i)
                        gone += 1
            save_state(STATE)
        if gone:
            await event.reply(f"🗑 {gone} ta reklama o'chirildi. Qoldi: {len(STATE['ads'])} ta. Ro'yxat: #elonlar")
        else:
            await event.reply("Qaysi reklamani o'chiray? Masalan: #elon_ochir 1 yoki #elon_ochir hammasi. Ro'yxat: #elonlar")
        return
    if re.match(r"^#(elon|e'lon)(?![\w_])", low):
        async with STATE_LOCK:
            STATE["ads"].append({"msg_id": msg.id, "date": today_str()})
            save_state(STATE)
        await asyncio.sleep(2)
        n_items = len(await album_of(msg)) if has_media(msg) else 0
        await event.reply(
            f"📢 Reklama saqlandi{f' ({n_items} ta rasm/video)' if n_items else ''}. "
            f"Hozir {len(STATE['ads'])} ta reklama bor, har kuni {', '.join(ad_slots())} da "
            f"{len(STATE['groups'])} ta guruhga navbat bilan ketadi (har vaqtda bittasi). "
            "O'chirilmaguncha har kuni takrorlanadi.\n"
            "Ro'yxat: #elonlar · o'chirish: #elon_ochir 1 · ko'rish: #sinov elon 1")
        return
    if low.startswith("#faollik"):
        nums = numbers(text)
        days = min(max(int(nums[0]), 1), 30) if nums else 7
        asyncio.create_task(run_activity(days, event))
        return
    if low.startswith("#hisobot"):
        txt = await group_stats_text()
        await event.reply(txt or "Hisobotni olib bo'lmadi: Miqot bot bilan aloqa yo'q yoki guruh tanlanmagan.")
        return
    if low.startswith("#havolasiz") or low.startswith("#havolali"):
        off = low.startswith("#havolasiz")
        if not STATE["listing"]:
            await event.reply("Avval #guruhlar deb yozing, keyin raqam bilan tanlang.")
            return
        done = []
        async with STATE_LOCK:
            for n in numbers(text):
                item = STATE["listing"].get(n)
                if not item:
                    continue
                if off and item["id"] not in STATE["nolink"]:
                    STATE["nolink"].append(item["id"])
                if not off and item["id"] in STATE["nolink"]:
                    STATE["nolink"].remove(item["id"])
                done.append(item["title"])
            save_state(STATE)
        await event.reply(("🚫 Havolasiz yuboriladi: " if off else "🔗 Havola bilan yuboriladi: ")
                          + (", ".join(done) or "hech narsa o'zgarmadi"))
        return
    if low.startswith("#guruhlar"):
        await cmd_listing(event)
    elif low.startswith("#qosh"):
        await cmd_add_remove(event, text[5:], True)
    elif low.startswith("#olib"):
        await cmd_add_remove(event, text[5:], False)
    elif low.startswith("#holat"):
        await cmd_status(event)
    elif low.startswith("#toxta") or low.startswith("#to'xta"):
        async with STATE_LOCK:
            day_state(STATE)["stopped"] = True
            save_state(STATE)
        await event.reply("⏸ Bugun boshqa tashlanmaydi. Ertaga o'zi davom etadi. Qayta yoqish: #davom")
    elif low.startswith("#davom"):
        async with STATE_LOCK:
            day_state(STATE)["stopped"] = False
            save_state(STATE)
        await event.reply(f"▶️ Davom etadi. Keyingi vaqt: {next_slot_text() or 'bugun qolmadi'}")
    elif low.startswith("#sinov"):
        if re.match(r"^#sinov\s+(elon|e'lon)", low):
            nums = numbers(text)
            i = int(nums[0]) - 1 if nums else 0
            if not (0 <= i < len(STATE["ads"])):
                await event.reply("Bunday reklama yo'q. Ro'yxat: #elonlar")
                return
            ad = await client.get_messages("me", ids=STATE["ads"][i]["msg_id"])
            if ad is None:
                await event.reply("Bu reklama Saqlangan xabarlardan o'chirilgan. #elon_ochir bilan olib tashlang.")
                return
            await send_menu("me", ad)
            return
        bf = "nonushta" in low
        menu = await get_menu_msg(bf)
        if not menu:
            await event.reply("Nonushta menyusi yo'q. Avval #nonushta bilan yuboring." if bf
                              else "Bugungi menyu yo'q. Avval #menyu bilan yuboring.")
            return
        nums = numbers(text)
        if not nums:
            name = await bot_name()
            sample = f"https://t.me/{name}?start=sinov" if name else None
            await send_menu("me", menu, sample)
            return
        item = STATE["listing"].get(nums[0])
        if not item:
            await event.reply("Bunday raqam yo'q. Avval #guruhlar deb yozing.")
            return
        try:
            await send_menu(int(item["id"]), menu, await link_for(item["id"]), plain_level(item["id"]))
            await event.reply(f"✅ Sinov yuborildi: {item['title']}")
        except Exception as e:
            await event.reply(f"❌ Yuborilmadi ({item['title']}): {reason(e)}")
    elif low.startswith("#yordam") or low.startswith("#help"):
        await event.reply(HELP)


# ---------------- guruhlarda ovqat so'rovlarini kuzatish ----------------
# Guruhga hech narsa yozmaydi. Faqat egasining Saqlangan xabarlariga ogohlantirish yuboradi.

WATCH_RECENT = {}        # (yuboruvchi, matn) -> vaqt — bir xil xabar bir nechta guruhga tashlansa, bitta ogohlantirish
WATCH_SEEN = {}          # (guruh, xabar id) -> vaqt
WATCH_PER_USER = {}      # yuboruvchi -> [vaqtlar] (bir odamdan soatiga 5 tadan ko'p emas)
WATCH_DUP_SEC = 6 * 3600
ME_ID = {"v": None}


def watch_stats():
    w = STATE["watch"]
    st = w.get("stats") or {}
    if st.get("date") != today_str():
        st = {"date": today_str(), "alerts": 0, "ads": 0, "dups": 0}
        w["stats"] = st
    return st


async def bot_alert(html_text):
    """Ogohlantirishni Miqot bot orqali egasining shaxsiy chatiga ham yuboradi (telefon jiringlaydi)."""
    if not BOT_API_URL or not STATS_KEY or not STATE["watch"].get("bot_on", True):
        return False
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as sess:
            also = [ME_ID["v"]] if ME_ID["v"] and os.environ.get("ALERT_TO_SELF", "1") == "1" else []
            async with sess.post(f"{BOT_API_URL}/api/kuzatuv", params={"key": STATS_KEY},
                                 json={"html": html_text, "also": also,
                                       "owner": os.environ.get("ALERT_TO_OWNER", "1") == "1"}) as r:
                data = await r.json(content_type=None) if r.content_type else {}
                if r.status != 200:
                    print(f"[kuzatuv] botga ketmadi: HTTP {r.status} {data}")
                    return False
                if (data or {}).get("results"):
                    print(f"[kuzatuv] bot natijasi: {data['results']}")
        return True
    except Exception as e:
        print(f"[kuzatuv] botga ketmadi: {e!r}")
        return False


async def log_groups():
    """Logga guruhlar ro'yxati: id, nom, t.me havolasi (muammoli guruhni topish uchun)."""
    rows = [(g, t, "menyu") for g, t in STATE["groups"].items()] + \
           [(g, t, "faqat kuzatuv") for g, t in STATE["watch"]["only"].items()]
    for gid, title, kind in rows:
        try:
            ent = await client.get_entity(int(gid))
            uname = getattr(ent, "username", None)
            link = f"t.me/{uname}" if uname else "havola yo'q (yopiq guruh)"
            print(f"[guruh] {gid} | {title} | {link} | {kind}")
        except Exception as e:
            print(f"[guruh] {gid} | {title} | TOPILMADI ({type(e).__name__}) | {kind}")


async def apply_watch_add_env():
    """WATCH_ADD="ovqat:somsa,manti;ziyofat:..." — kuzatuv so'zlariga qo'shadi (bor bo'lsa qo'shmaydi)."""
    raw = os.environ.get("WATCH_ADD", "")
    added = []
    async with STATE_LOCK:
        for part in [x for x in raw.split(";") if x.strip()]:
            cat, _, words = part.partition(":")
            cat = cat.strip().lower()
            if cat not in kuzatuv.CATS:
                continue
            lst = STATE["watch"]["words"].setdefault(cat, [])
            have = {kuzatuv.normalize(x) for x in lst}
            for w in [x.strip() for x in words.split(",") if x.strip()]:
                if kuzatuv.normalize(w) not in have:
                    lst.append(w)
                    have.add(kuzatuv.normalize(w))
                    added.append(f"{cat}:{w}")
        if added:
            save_state(STATE)
    if added:
        print(f"[kuzatuv] so'z qo'shildi: {', '.join(added)}")


async def apply_nolink_env():
    """NOLINK_GROUPS o'zgaruvchisidagi guruh id'larini havolasiz ro'yxatga qo'shadi."""
    for gid in [x.strip() for x in os.environ.get("NOLINK_GROUPS", "").split(",") if x.strip()]:
        async with STATE_LOCK:
            if gid not in STATE["nolink"]:
                STATE["nolink"].append(gid)
                save_state(STATE)
                print(f"[havola] havolasiz qilindi: {STATE['groups'].get(gid, gid)} ({gid})")


async def apply_split_env():
    for gid in [x.strip() for x in os.environ.get("SPLIT_GROUPS", "").split(",") if x.strip()]:
        await mark_split(gid, "telefonsiz yozuv ham o'chirilgan")


async def apply_nophone_env():
    for gid in [x.strip() for x in os.environ.get("NOPHONE_GROUPS", "").split(",") if x.strip()]:
        await mark_nophone(gid, "menyu yozuvi havolasiz ham o'chirilgan")


async def apply_drop_env():
    """GROUP_DROP o'zgaruvchisidagi guruh id'larini (vergul bilan) menyu ro'yxatidan olib tashlaydi
    (masalan, akkaunt chiqarib yuborilgan guruh)."""
    for gid in [x.strip() for x in os.environ.get("GROUP_DROP", "").split(",") if x.strip()]:
        async with STATE_LOCK:
            title = STATE["groups"].pop(gid, None)
            STATE["watch"]["only"].pop(gid, None)
            save_state(STATE)
        if title:
            print(f"[guruh] ro'yxatdan olindi: {title} ({gid})")


async def apply_watch_only_env():
    """WATCH_ONLY o'zgaruvchisidagi guruhlarni (t.me nomi, vergul bilan) faqat kuzatishga o'tkazadi:
    menyu/reklama ro'yxatidan olinadi, kuzatuv qoladi."""
    names = [x.strip().split("/")[-1].lstrip("@") for x in os.environ.get("WATCH_ONLY", "").split(",") if x.strip()]
    for name in names:
        try:
            ent = await client.get_entity(name)
            gid = str(utils.get_peer_id(ent))
            title = getattr(ent, "title", name)
            async with STATE_LOCK:
                was = STATE["groups"].pop(gid, None)
                STATE["watch"]["only"][gid] = title
                save_state(STATE)
            print(f"[kuzatuv] faqat kuzatiladi: {title} ({gid}, @{name})"
                  + (" — menyu/reklama ro'yxatidan olindi" if was else ""))
        except Exception as e:
            print(f"[kuzatuv] WATCH_ONLY {name}: topilmadi ({e!r})")


async def bot_alert_test_once():
    """Yangi o'rnatilgandan keyin bir marta: bot orqali sinov xabari (egasiga va Admin akkauntga)."""
    if STATE["watch"].get("bot_test3_done"):
        return
    await asyncio.sleep(120)      # Miqot bot ham yangilanib olsin
    name = await bot_name()
    if name and not STATE["watch"].get("bot_started"):
        try:
            await client.send_message(name, "/start")   # Admin akkaunt botni ishga tushiradi, bot unga yoza olsin
            async with STATE_LOCK:
                STATE["watch"]["bot_started"] = now().isoformat()
                save_state(STATE)
            print(f"[kuzatuv] Admin akkaunt @{name} ni ishga tushirdi")
            await asyncio.sleep(5)
        except Exception as e:
            print(f"[kuzatuv] botni ishga tushirib bo'lmadi: {e!r}")
    ok = await bot_alert("✅ <b>Sinov</b>: guruhlarda ovqat, dastavka yoki ziyofat so'ralsa, "
                         "ogohlantirish shu chatga keladi (Saqlangan xabarlarga ham).")
    print(f"[kuzatuv] bot sinov xabari: {'ketdi' if ok else 'ketmadi'}")
    if ok:
        async with STATE_LOCK:
            STATE["watch"]["bot_test3_done"] = now().isoformat()
            save_state(STATE)


def msg_link(chat, msg_id):
    if isinstance(chat, Channel):
        if getattr(chat, "username", None):
            return f"https://t.me/{chat.username}/{msg_id}"
        return f"https://t.me/c/{chat.id}/{msg_id}"
    return None


def person_html(sender):
    if sender is None:
        return "noma'lum"
    name = " ".join(x for x in [getattr(sender, "first_name", None), getattr(sender, "last_name", None)] if x) \
        or getattr(sender, "title", None) or "nomsiz"
    out = f'<a href="tg://user?id={sender.id}">{html.escape(name)}</a>'
    if getattr(sender, "username", None):
        out += f" (@{html.escape(sender.username)})"
    return out


def alert_html(res, chat_title, sender, text, link, when, ad=None):
    icon, label = kuzatuv.CATS[res["cat"]]
    if res["cat"] == "joy":
        label = "Joy + ovqat/tadbir"
    body = text if len(text) <= 900 else text[:900] + "…"
    lines = [f"{icon} <b>{label} so'rovi</b>" + (" ⚠️ <i>reklamaga o'xshaydi</i>" if ad else ""),
             f"👥 {html.escape(chat_title or 'guruh')}",
             f"👤 {person_html(sender)}",
             f"🕒 {when.strftime('%H:%M')}",
             f"💬 <i>{html.escape(body)}</i>",
             f"🔑 {html.escape(', '.join(dict.fromkeys(res['hits'])))}"]
    if ad:
        lines.append(f"⚠️ {html.escape(ad)}")
    lines.append(f'🔗 <a href="{link}">Xabarni ochish</a>' if link
                 else "🔗 Havola yo'q (oddiy guruh) — guruhni ochib qarang")
    return "\n".join(lines)


def _watch_prune(t):
    for dct in (WATCH_RECENT, WATCH_SEEN):
        for k, v in list(dct.items()):
            if t - v > WATCH_DUP_SEC:
                dct.pop(k, None)
    for k, v in list(WATCH_PER_USER.items()):
        v[:] = [x for x in v if t - x < 3600]
        if not v:
            WATCH_PER_USER.pop(k, None)


async def on_group(event):
    """Guruhdagi har bir yangi xabar: so'rovga o'xshasa — Saqlangan xabarlarga ogohlantirish."""
    w = STATE["watch"]
    if not w.get("on"):
        return
    gid = str(event.chat_id)
    if gid not in STATE["groups"] and gid not in w.get("only", {}):
        return
    msg = event.message
    if msg.out or msg.fwd_from or getattr(msg, "via_bot_id", None):
        return
    text = msg.raw_text or ""
    res, ad = kuzatuv.check(text, w["words"])
    if not res:
        return
    sender = await event.get_sender()
    if not isinstance(sender, User) or sender.bot or sender.id == ME_ID["v"]:
        return
    t = time.time()
    _watch_prune(t)
    key_msg = (gid, msg.id)
    key_txt = (sender.id, kuzatuv.normalize(text)[:200])
    async with STATE_LOCK:
        st = watch_stats()
        if key_msg in WATCH_SEEN:
            return
        WATCH_SEEN[key_msg] = t
        if key_txt in WATCH_RECENT or len(WATCH_PER_USER.get(sender.id, [])) >= 5:
            st["dups"] += 1
            save_state(STATE)
            return
        if ad and not w.get("ads_too"):
            st["ads"] += 1
            save_state(STATE)
            print(f"[kuzatuv] reklama deb o'tkazildi ({ad}): {STATE['groups'].get(gid, gid)}")
            return
        WATCH_RECENT[key_txt] = t
        WATCH_PER_USER.setdefault(sender.id, []).append(t)
        st["alerts"] += 1
        save_state(STATE)
    chat = await event.get_chat()
    title = getattr(chat, "title", None) or STATE["groups"].get(gid) or w["only"].get(gid, gid)
    txt = alert_html(res, title, sender, text, msg_link(chat, msg.id), now(), ad)
    try:
        await client.send_message("me", txt, parse_mode="html", link_preview=False)
    except Exception as e:
        print(f"[kuzatuv] Saqlangan xabarlarga ketmadi: {e!r}")
    sent_bot = await bot_alert(txt)
    print(f"[kuzatuv] ogohlantirish: {res['cat']} — {title} (bot: {'ha' if sent_bot else 'yoq'})")


def _parse_cat(arg):
    """'ovqat: a, b' -> ('ovqat', 'a, b'); toifa yozilmasa — ovqat."""
    m = re.match(r"\s*([a-z'ʻ’]+)\s*:\s*(.*)$", arg, re.S | re.I)
    if m and m.group(1).lower() in kuzatuv.CATS:
        return m.group(1).lower(), m.group(2)
    return "ovqat", arg


def _split_words(arg):
    return [x.strip() for x in re.split(r"[,\n;]+", arg) if x.strip()]


def words_text():
    w = STATE["watch"]["words"]
    out = ["🔎 Kuzatiladigan so'zlar (lotin va kirill yozuvi ikkalasi ham topiladi, "
           "katta-kichik harf farqi yo'q):"]
    for cat, (icon, label) in kuzatuv.CATS.items():
        items = w.get(cat, [])
        out.append(f"\n{icon} {cat} — {label} ({len(items)} ta)")
        out += [f"{i}. {kuzatuv.show(x)}" for i, x in enumerate(items, 1)] or ["(bo'sh)"]
    out.append("\nQo'shish: #soz_qosh ovqat: osh bormi, dastavka\n"
               "Olish: #soz_olib ovqat: 3 5 yoki #soz_olib ziyofat: banket")
    return "\n".join(out)


async def reply_long(event, text):
    chunk = ""
    for line in text.split("\n"):
        if len(chunk) + len(line) > 3800:
            await event.reply(chunk)
            chunk = ""
        chunk += line + "\n"
    if chunk.strip():
        await event.reply(chunk)


async def watch_command(event, text, low):
    """Kuzatuv buyruqlari. Bajarilsa True."""
    w = STATE["watch"]
    if low.startswith("#sozlar") or low.startswith("#so'zlar"):
        await reply_long(event, words_text())
        return True
    if low.startswith("#soz_qosh") or low.startswith("#soz_olib"):
        add = low.startswith("#soz_qosh")
        cat, arg = _parse_cat(text[len("#soz_qosh"):])
        items = _split_words(arg)
        if not items:
            await event.reply("Masalan: #soz_qosh ovqat: osh bormi, dastavka  (toifalar: "
                              + ", ".join(kuzatuv.CATS) + ")")
            return True
        lst = w["words"].setdefault(cat, [])
        done = []
        async with STATE_LOCK:
            if add:
                have = {kuzatuv.normalize(x) for x in lst}
                for x in items:
                    if kuzatuv.normalize(x) and kuzatuv.normalize(x) not in have:
                        lst.append(x)
                        have.add(kuzatuv.normalize(x))
                        done.append(x)
            else:
                nums = [int(x) for x in re.findall(r"\b\d+\b", arg)] if all(
                    re.fullmatch(r"[\d\s]+", x) for x in items) else []
                drop = set()
                if nums:
                    drop = {i - 1 for i in nums if 1 <= i <= len(lst)}
                else:
                    want = {kuzatuv.normalize(x) for x in items}
                    drop = {i for i, x in enumerate(lst) if kuzatuv.normalize(x) in want}
                done = [lst[i] for i in sorted(drop)]
                lst[:] = [x for i, x in enumerate(lst) if i not in drop]
            save_state(STATE)
        verb = "qo'shildi" if add else "olib tashlandi"
        await event.reply((f"✅ {cat}: {verb}: " + ", ".join(kuzatuv.show(x) for x in done)) if done
                          else "Hech narsa o'zgarmadi (so'z allaqachon bor yoki topilmadi). Ro'yxat: #sozlar")
        return True
    if low.startswith("#havola_tekshir"):
        await event.reply("Tekshiryapman, bir-ikki daqiqa…")
        asyncio.create_task(scan_today_captions(event))
        return True
    if low.startswith("#kuzat_qosh") or low.startswith("#kuzat_olib"):
        add = low.startswith("#kuzat_qosh")
        if not STATE["listing"]:
            await event.reply("Avval #guruhlar deb yozing, keyin raqam bilan: #kuzat_qosh 5")
            return True
        nums = numbers(text)
        if not nums:
            await event.reply("Masalan: #kuzat_qosh 5 (raqam #guruhlar ro'yxatidan)")
            return True
        out = []
        async with STATE_LOCK:
            for n in nums:
                item = STATE["listing"].get(n)
                if not item:
                    out.append(f"{n}: bunday raqam yo'q")
                    continue
                if add:
                    w["only"][item["id"]] = item["title"]
                    was = STATE["groups"].pop(item["id"], None)
                    out.append(f"👁 {item['title']}: faqat kuzatiladi"
                               + (" (menyu va reklama ro'yxatidan olindi)" if was else ""))
                else:
                    w["only"].pop(item["id"], None)
                    out.append(f"{item['title']}: kuzatuvdan olindi")
            save_state(STATE)
        await event.reply("\n".join(out) + f"\n\nFaqat kuzatiladigan guruhlar: {len(w['only'])} ta. "
                          "Bu guruhlarga menyu va reklama ketmaydi.")
        return True
    if low.startswith("#kuzat"):
        arg = re.sub(r"^#\w+", "", text).strip()
        a = arg.lower()
        if a.startswith("sinov"):
            sample = arg[5:].strip()
            if not sample:
                await event.reply("Masalan: #kuzatuv sinov Dastafka bormi Aziziyaga?")
                return True
            res, ad = kuzatuv.check(sample, w["words"])
            if not res:
                await event.reply("➖ Bu xabarga ogohlantirish kelmaydi (so'z topilmadi yoki istisno).")
                return True
            me = await client.get_me()
            txt = alert_html(res, "SINOV guruh", me, sample, None, now(), ad)
            note = ("\n\n(Sinov. Reklamaga o'xshagani uchun haqiqiy guruhda kelmaydi — "
                    "#kuzatuv reklama och desangiz keladi.)" if ad and not w.get("ads_too") else "\n\n(Sinov)")
            await client.send_message("me", txt + note, parse_mode="html", link_preview=False)
            await bot_alert(txt + note)
            return True
        async with STATE_LOCK:
            if a in ("yop", "o'chir", "ochir", "off"):
                w["on"] = False
            elif a in ("och", "yoq", "on"):
                w["on"] = True
            elif a.startswith("bot"):
                w["bot_on"] = a.split()[-1] in ("och", "yoq", "on")
            elif a.startswith("reklama"):
                w["ads_too"] = a.split()[-1] in ("och", "yoq", "on")
            st = watch_stats()
            save_state(STATE)
        await event.reply(
            f"🔎 Kuzatuv: {'▶️ yoqilgan' if w['on'] else '⏸ o‘chirilgan'}\n"
            f"Guruhlar: {len(STATE['groups'])} ta (#guruhlar dagi ✅ lar) + faqat kuzatiladigan "
            f"{len(w.get('only', {}))} ta (👁, #kuzat_qosh 5 / #kuzat_olib 5)\n"
            f"Bugun ogohlantirish: {st['alerts']} ta · reklama deb o'tkazildi: {st['ads']} ta · "
            f"takror: {st['dups']} ta\n"
            f"Reklamaga o'xshaganlar: {'ham keladi' if w.get('ads_too') else 'kelmaydi'} "
            "(#kuzatuv reklama och / #kuzatuv reklama yop)\n"
            f"Miqot botga ham yuborish: {'ha' if w.get('bot_on', True) else 'yoq'} "
            "(#kuzatuv bot och / #kuzatuv bot yop)\n"
            "So'zlar: #sozlar · sinash: #kuzatuv sinov matn · #kuzatuv yop / #kuzatuv och")
        return True
    return False


def reason(e):
    if isinstance(e, errors.SlowModeWaitError):
        return f"guruhda sekin rejim ({e.seconds} soniya)"
    if isinstance(e, (errors.ChatWriteForbiddenError, errors.ChatAdminRequiredError)):
        return "guruhga yozish taqiqlangan"
    if isinstance(e, (errors.UserBannedInChannelError,)):
        return "akkaunt bu guruhda bloklangan"
    if isinstance(e, errors.ChannelPrivateError):
        return "guruhdan chiqarilgansiz yoki guruh yopiq"
    if isinstance(e, errors.FloodWaitError):
        return f"Telegram kutishni so'radi ({e.seconds} soniya)"
    if isinstance(e, errors.ChatSendMediaForbiddenError):
        return "guruhda rasm yuborish taqiqlangan"
    return type(e).__name__


# ---------- sekin rejimli guruhlar: postlar orasida kamida SLOW_GAP_MIN daqiqa ----------
SLOW_GROUPS = [x.strip() for x in os.environ.get("SLOW_GROUPS", "").split(",") if x.strip()]
SLOW_GAP_MIN = int(os.environ.get("SLOW_GAP_MIN", "80"))


def too_soon(gid):
    if gid not in SLOW_GROUPS:
        return False
    last = (STATE.get("last_post") or {}).get(gid)
    return bool(last) and time.time() - last < SLOW_GAP_MIN * 60


SLOW_LATEST = os.environ.get("SLOW_LATEST", "22:45")   # kechiktirilgan post bundan kech ketmaydi


def enqueue_slow(gid, slot, msg_id, with_link):
    """Sekin rejimli guruh uchun postni navbatga qo'yadi (chaqiruvchi STATE_LOCK ichida).
    Navbatda xuddi shu xabar (masalan, bugungi menyu) allaqachon bo'lsa, ikkinchisi qo'shilmaydi."""
    q = STATE.setdefault("slow_queue", {}).setdefault(gid, [])
    if any(it["msg_id"] == msg_id for it in q):
        return
    item = {"slot": slot, "msg_id": msg_id, "with_link": bool(with_link), "date": today_str()}
    if slot.startswith("elon"):
        # reklama navbatdagi menyudan oldin ketadi: menyu kechroq, yangi vaqti bilan boradi
        i = next((k for k, it in enumerate(q) if not it["slot"].startswith("elon")), len(q))
        q.insert(i, item)
    else:
        q.append(item)


async def slow_loop():
    """Navbatdagi postlarni oraliq o'tishi bilan, tartib bo'yicha yuboradi."""
    while True:
        await asyncio.sleep(30)
        try:
            n = now()
            for gid in list((STATE.get("slow_queue") or {}).keys()):
                q = STATE["slow_queue"][gid]
                q[:] = [it for it in q if it.get("date") == today_str()]
                if os.environ.get("ADS_OFF", "0") == "1":   # reklamalar o'chirilgan: navbatdagisi ham ketmaydi
                    q[:] = [it for it in q if not it["slot"].startswith("elon")]
                if not q or too_soon(gid) or gid not in STATE["groups"]:
                    continue
                if n > slot_dt(n, SLOW_LATEST) or day_state(STATE)["stopped"]:
                    continue
                it = q[0]
                msg = await client.get_messages("me", ids=it["msg_id"])
                title = STATE["groups"].get(gid, gid)
                if not msg:
                    q.pop(0)
                    continue
                link = await link_for(gid) if it["with_link"] else None
                try:
                    sent = await send_menu(int(gid), msg, link, plain_level(gid))
                    async with STATE_LOCK:
                        q.pop(0)
                        STATE.setdefault("last_post", {})[gid] = time.time()
                        day_state(STATE)["sent"] += 1
                        save_state(STATE)
                    print(f"[{it['slot']} kechiktirilgan] yuborildi: {title}")
                    if sent:
                        asyncio.create_task(verify_caption(gid, sent, it["slot"]))
                except errors.SlowModeWaitError as e:
                    async with STATE_LOCK:
                        STATE.setdefault("last_post", {})[gid] = time.time() - SLOW_GAP_MIN * 60 + e.seconds + 30
                    print(f"[{it['slot']} kechiktirilgan] {title}: yana {e.seconds} s kutiladi")
                except Exception as e:
                    async with STATE_LOCK:
                        q.pop(0)
                        day_state(STATE)["fails"][gid] = f"{title}: {reason(e)}"
                        save_state(STATE)
                    print(f"[{it['slot']} kechiktirilgan] {gid} yuborilmadi: {e!r}")
        except Exception as e:
            print(f"Sekin navbat xatosi: {e!r}")


async def ads_review():
    """Reklamalar ro'yxatini logga yozadi; ADS_DROP_MATCH dagi so'z bor reklamalarni olib tashlaydi."""
    match = kuzatuv.normalize(os.environ.get("ADS_DROP_MATCH", ""))
    keep, dropped = [], []
    for i, ad in enumerate(list(STATE["ads"]), 1):
        try:
            m = await client.get_messages("me", ids=ad["msg_id"])
            items = await album_of(m) if m and has_media(m) else ([m] if m else [])
            txt = next(((x.message or "") for x in items if (x.message or "").strip()), "")
        except Exception as e:
            txt = f"(o'qib bo'lmadi: {e!r})"
        first = txt.strip().replace("\n", " ")[:80]
        print(f"[reklama] {i}. id={ad['msg_id']} sana={ad.get('date')} — {first}")
        if os.environ.get("AD_FULL_LOG") == "1":
            t2, _ = clean_caption(next((x for x in items if (x.message or "").strip()), items[0])) if items else ("", [])
            print(f"[reklama] {i}. to'liq: " + t2.replace("\n", " ⏎ "))
            print(f"[reklama] {i}. telefonsiz: " + strip_links(t2, [], True)[0].replace("\n", " ⏎ "))
        if match and match in kuzatuv.normalize(txt):
            dropped.append(ad["msg_id"])
        else:
            keep.append(ad)
    if dropped:
        async with STATE_LOCK:
            STATE["ads"] = keep
            STATE["ad_next"] = 0
            d = day_state(STATE)
            for k in [k for k, v in (d.get("ad_pick") or {}).items() if v in dropped]:
                d["ad_pick"].pop(k, None)
            for q in (STATE.get("slow_queue") or {}).values():
                q[:] = [it for it in q if it["msg_id"] not in dropped]
            save_state(STATE)
        print(f"[reklama] olib tashlandi: {dropped}; qoldi {len(keep)} ta")


async def diag_forwards():
    """Tashxis (DIAG_FWD=1): bugun guruhlarda kanaldan uzatilgan xabarlar kim tomonidan yuborilgan,
    va Admin akkauntning faol seanslari. Faqat o'qiydi."""
    if os.environ.get("DIAG_FWD") != "1":
        return
    from telethon.tl.functions.account import GetAuthorizationsRequest
    try:
        auths = await client(GetAuthorizationsRequest())
        for a in auths.authorizations:
            print(f"[seans] {a.app_name} {a.app_version} | {a.device_model} {a.platform} | "
                  f"{a.country} | oxirgi: {a.date_active:%m-%d %H:%M} UTC | joriy={a.current}")
    except Exception as e:
        print(f"[seans] {e!r}")
    try:
        from telethon.tl.functions.account import GetConnectedBotsRequest
        cb = await client(GetConnectedBotsRequest())
        users = {u.id: u for u in cb.users}
        for b in cb.connected_bots:
            u = users.get(b.bot_id)
            print(f"[biznes-bot] @{getattr(u, 'username', None)} id={b.bot_id} huquqlar={b.rights.to_dict()} "
                  f"chatlar={b.recipients.to_dict()}")
        if not cb.connected_bots:
            print("[biznes-bot] ulangan bot yo'q")
    except Exception as e:
        print(f"[biznes-bot] {e!r}")
    if os.environ.get("DIAG_FWD_SCAN", "0") != "1":
        return
    start = slot_dt(now(), "00:00")
    gids = list(STATE["groups"]) + list(STATE["watch"].get("only", {}))
    for gid in gids:
        try:
            async for m in client.iter_messages(int(gid), limit=300):
                if m.date < start:
                    break
                f = m.fwd_from
                if not f:
                    continue
                if m.out and type(getattr(f, "from_id", None)).__name__ != "PeerChannel":
                    print(f"[uzatish] {STATE['groups'].get(gid) or gid}: {m.id}@{m.date.astimezone(TZ):%H:%M} "
                          f"men uzatganman, manba={f.from_id} nom={f.from_name}")
                    continue
                if not getattr(f, "from_id", None) or type(f.from_id).__name__ != "PeerChannel":
                    continue
                try:
                    ch = await client.get_entity(f.from_id)
                    chname = getattr(ch, "title", "?")
                except Exception:
                    chname = str(f.from_id.channel_id)
                if "miqot" not in chname.lower() and not m.out:
                    continue
                print(f"[uzatish] {STATE['groups'].get(gid) or gid}: {m.id}@{m.date.astimezone(TZ):%H:%M} "
                      f"kanal={chname} imzo={f.post_author} yuboruvchi={m.sender_id} men={m.out} "
                      f"albom={m.grouped_id or '-'} matn={len((m.message or '').strip())}")
            await asyncio.sleep(1)
        except Exception as e:
            print(f"[uzatish] {gid}: {e!r}")
    print(f"[uzatish] tekshiruv tugadi: {len(gids)} ta guruh")


async def diag_title():
    """DIAG_TITLE: shu so'z bilan boshlanadigan barcha chatlar va ulardagi oxirgi uzatilgan postlarimiz."""
    q = os.environ.get("DIAG_TITLE", "").lower()
    if not q:
        return
    start = slot_dt(now(), "00:00")
    async for dlg in client.iter_dialogs():
        if not (dlg.name or "").lower().startswith(q):
            continue
        gid = str(utils.get_peer_id(dlg.entity))
        kind = type(dlg.entity).__name__
        sel = "menyu" if gid in STATE["groups"] else ("kuzatuv" if gid in STATE["watch"]["only"] else "ro'yxatda yo'q")
        a = getattr(dlg.entity, "participants_count", None)
        print(f"[nom] {gid} | {dlg.name} | {kind} | a'zo={a} | {sel}")
        try:
            async for m in client.iter_messages(dlg.entity, from_user="me", limit=30):
                if m.date < start:
                    break
                if m.fwd_from:
                    print(f"[nom]   {m.id}@{m.date.astimezone(TZ):%H:%M} UZATILGAN manba={getattr(m.fwd_from, 'from_id', None)} "
                          f"imzo={m.fwd_from.post_author} albom={str(m.grouped_id or '-')[-4:]} matn={len((m.message or '').strip())}")
        except Exception as e:
            print(f"[nom]   {e!r}")


async def diag_fwd2():
    """DIAG_FWD2=1: uzatilgan albom qayerdan — 7 kunlik uzatishlarimiz, rejalashtirilgan xabarlar,
    Miqot kanallaridagi oxirgi postlar. Faqat o'qiydi."""
    if os.environ.get("DIAG_FWD2") != "1" and not os.environ.get("DIAG_TITLE"):
        return
    from telethon.tl.functions.messages import GetScheduledHistoryRequest
    q = os.environ.get("DIAG_TITLE", "saudiyadagi").lower()
    since = now() - timedelta(days=7)
    gids = list(STATE["groups"]) + list(STATE["watch"].get("only", {}))
    async for dlg in client.iter_dialogs():
        name = dlg.name or ""
        gid = str(utils.get_peer_id(dlg.entity))
        low = name.lower()
        if "miqot" in low and getattr(dlg.entity, "broadcast", False):
            try:
                rows = []
                async for m in client.iter_messages(dlg.entity, limit=25):
                    rows.append(f"{m.id}@{m.date.astimezone(TZ):%m-%d %H:%M} v={m.views} "
                                f"imzo={m.post_author} g{str(m.grouped_id or '-')[-4:]} matn={len((m.message or '').strip())}")
                print(f"[kanal] {gid} | {name} | @{getattr(dlg.entity, 'username', None)} | "
                      f"imzo_yoniq={getattr(dlg.entity, 'signatures', None)} | " + " ; ".join(rows))
            except Exception as e:
                print(f"[kanal] {gid}: {e!r}")
            continue
        if not (low.startswith(q) or gid in gids):
            continue
        try:
            sch = await client(GetScheduledHistoryRequest(peer=dlg.entity, hash=0))
            msgs = getattr(sch, "messages", []) or []
            if msgs:
                print(f"[rejali] {gid} | {name}: {len(msgs)} ta: " + " ; ".join(
                    f"{m.id}@{m.date.astimezone(TZ):%m-%d %H:%M}{' FWD' if getattr(m, 'fwd_from', None) else ''}"
                    f" g{str(getattr(m, 'grouped_id', None) or '-')[-4:]}" for m in msgs[:20]))
        except Exception as e:
            print(f"[rejali] {gid}: {e!r}")
        if low.startswith(q):
            try:
                rows = []
                async for m in client.iter_messages(dlg.entity, from_user="me", limit=200):
                    if m.date < since:
                        break
                    if m.fwd_from:
                        rows.append(f"{m.id}@{m.date.astimezone(TZ):%m-%d %H:%M} manba={getattr(m.fwd_from, 'from_id', None)} "
                                    f"imzo={m.fwd_from.post_author} g{str(m.grouped_id or '-')[-4:]} matn={len((m.message or '').strip())}")
                print(f"[uzat7] {gid} | {name} | a'zo={getattr(dlg.entity, 'participants_count', None)} | "
                      f"forum={getattr(dlg.entity, 'forum', None)} | {len(rows)} ta: " + " ; ".join(rows[:30]))
            except Exception as e:
                print(f"[uzat7] {gid}: {e!r}")
        await asyncio.sleep(0.5)
    print("[uzat7] tugadi")


async def log_recent_posts():
    """Tashxis: havolasiz/telefonsiz guruhlarda oxirgi postlarimiz (yozuvi bormi)."""
    extra = [x.strip() for x in os.environ.get("DIAG_GROUPS", "").split(",") if x.strip()]
    for gid in list(dict.fromkeys(list(STATE.get("nophone") or []) + extra)):
        try:
            rows = []
            async for m in client.iter_messages(int(gid), from_user="me", limit=20):
                rows.append(f"{m.id}@{m.date.astimezone(TZ):%m-%d %H:%M} g{m.grouped_id or '-'} "
                            f"matn={len((m.message or '').strip())}{' FWD' if m.fwd_from else ''}")
            print(f"[tashxis] {STATE['groups'].get(gid, gid)}: " + " | ".join(rows))
            ids_env = os.environ.get("DIAG_IDS", "")
            if ids_env:
                a, b = map(int, ids_env.split("-"))
                ms = await client.get_messages(int(gid), ids=list(range(a, b + 1)))
                print(f"[tashxis] id'lar {a}-{b}: " + " | ".join(
                    f"{i}:{'yoq' if m is None else ('men' if m.out else 'boshqa')}"
                    f"{'' if m is None else ' matn=' + str(len((m.message or '').strip()))}"
                    f"{'' if m is None else ' ' + m.date.astimezone(TZ).strftime('%H:%M')}"
                    f"{'' if m is None or not m.fwd_from else ' FWD(' + str(getattr(m.fwd_from, 'from_id', None)) + ',' + str(getattr(m.fwd_from, 'post_author', None)) + ')'}"
                    f"{'' if m is None or not m.grouped_id else ' g' + str(m.grouped_id)[-4:]}"
                    for i, m in zip(range(a, b + 1), ms)))
        except Exception as e:
            print(f"[tashxis] {gid}: {e!r}")


async def log_menu_caption():
    """Tashxis uchun: bugungi menyu yozuvi (asl va havolasiz ko'rinishi) logga."""
    try:
        menu = await get_menu_msg(False)
        if not menu:
            return
        items = await album_of(menu) if has_media(menu) else [menu]
        src = next((m for m in items if (m.message or "").strip()), None)
        if not src:
            print("[menyu] yozuv yo'q")
            return
        text, ents = clean_caption(src)
        plain, _ = strip_links(text, ents)
        print(f"[menyu] albomda {len(items)} ta, yozuv {items.index(src) + 1}-sida")
        print("[menyu] asl yozuv: " + text.replace("\n", " ⏎ "))
        print("[menyu] havolasiz: " + plain.replace("\n", " ⏎ "))
        print("[menyu] telefonsiz: " + strip_links(text, ents, True)[0].replace("\n", " ⏎ "))
        print("[menyu] formatlar: " + ", ".join(sorted({type(e).__name__ for e in (ents or [])})))
    except Exception as e:
        print(f"[menyu] {e!r}")


async def seed_last_post():
    """Ishga tushganda: sekin rejimli guruhlardagi oxirgi postimiz vaqtini Telegram'dan olamiz."""
    for gid in SLOW_GROUPS:
        try:
            async for m in client.iter_messages(int(gid), from_user="me", limit=1):
                t = m.date.timestamp()
                lp = STATE.setdefault("last_post", {})
                if t > lp.get(gid, 0):
                    lp[gid] = t
            print(f"[sekin] {STATE['groups'].get(gid, gid)}: oxirgi post "
                  f"{datetime.fromtimestamp(STATE.get('last_post', {}).get(gid, 0), TZ):%H:%M}, "
                  f"oraliq {SLOW_GAP_MIN} daqiqa")
        except Exception as e:
            print(f"[sekin] {gid}: {e!r}")


# ---------- havolali yozuv o'chirilganini tekshirish ----------
CAPTION_CHECK_SEC = int(os.environ.get("CAPTION_CHECK_SEC", "180"))


def plain_level(gid):
    """0 — o'zgartirmasdan, 1 — havola/@nom qatorlari olinadi, 2 — telefon raqami qatori ham olinadi."""
    if gid in (STATE.get("split") or []):
        return 3
    if gid in (STATE.get("nophone") or []):
        return 2
    return 1 if gid in STATE["nolink"] else 0


async def mark_nophone(gid, why):
    async with STATE_LOCK:
        lst = STATE.setdefault("nophone", [])
        if gid in lst:
            return False
        lst.append(gid)
        if gid not in STATE["nolink"]:
            STATE["nolink"].append(gid)
        save_state(STATE)
    title = STATE["groups"].get(gid, gid)
    print(f"[havola] {title} ({gid}): {why} — endi telefon raqami qatori ham olinadi")
    try:
        await client.send_message("me", f"📵 {title}: {why}. Bu guruhga endi menyu @nom, havola va "
                                        "telefon raqami qatorisiz ketadi.")
    except Exception as e:
        print(f"[havola] xabar yuborilmadi: {e!r}")
    return True


async def mark_split(gid, why):
    async with STATE_LOCK:
        lst = STATE.setdefault("split", [])
        if gid in lst:
            return False
        lst.append(gid)
        for k in ("nolink", "nophone"):
            if gid not in STATE.setdefault(k, []):
                STATE[k].append(gid)
        save_state(STATE)
    title = STATE["groups"].get(gid, gid)
    print(f"[havola] {title} ({gid}): {why} — endi rasmlar yozuvsiz, matn alohida xabar bo'lib ketadi")
    try:
        await client.send_message("me", f"🧩 {title}: {why}. Bu guruhga endi menyu rasmlari yozuvsiz, "
                                        "matni esa alohida xabar bo'lib ketadi.")
    except Exception as e:
        print(f"[havola] xabar yuborilmadi: {e!r}")
    return True


async def mark_nolink(gid, why):
    async with STATE_LOCK:
        if gid in STATE["nolink"]:
            return False
        STATE["nolink"].append(gid)
        save_state(STATE)
    title = STATE["groups"].get(gid, gid)
    print(f"[havola] {title} ({gid}): {why} — endi havolasiz yuboriladi")
    try:
        await client.send_message("me", f"🚫 {title}: {why}. Bu guruhga endi menyu havolasiz ketadi.\n"
                                        "Qaytarish: #guruhlar, keyin #havolali N")
    except Exception as e:
        print(f"[havola] xabar yuborilmadi: {e!r}")
    return True


async def verify_caption(gid, sent, slot):
    """Yuborilgandan bir necha daqiqa keyin: havolali yozuv o'chirilganmi?"""
    await asyncio.sleep(CAPTION_CHECK_SEC)
    try:
        ids = [i for i, _ in sent]
        msgs = await client.get_messages(int(gid), ids=ids)
        gone = [i for (i, has_text), m in zip(sent, msgs) if has_text and m is None]
        if gone:
            if not await mark_nolink(gid, f"{slot} dagi menyuning yozuvi o'chirildi"):
                if not await mark_nophone(gid, f"{slot} dagi havolasiz yozuv ham o'chirildi"):
                    if not await mark_split(gid, f"{slot} dagi telefonsiz yozuv ham o'chirildi"):
                        print(f"[havola] {STATE['groups'].get(gid, gid)}: {slot} — alohida matn ham o'chirildi")
        else:
            print(f"[havola] {STATE['groups'].get(gid, gid)}: {slot} yozuvi joyida")
    except Exception as e:
        print(f"[havola] tekshirib bo'lmadi ({gid}): {e!r}")


async def scan_today_captions(reply_to=None):
    """Bugun yuborilgan menyularni tekshiradi: yozuvsiz qolgan albom yoki butunlay o'chgan post
    bo'lsa, guruh havolasiz ro'yxatiga qo'shiladi."""
    d = day_state(STATE)
    start = slot_dt(now(), "00:00")
    menu_gids = set()
    for slot, gl in (d.get("slots") or {}).items():
        if not slot.startswith("elon"):
            menu_gids.update(gl)
    marked, ok = [], 0
    for gid in list(STATE["groups"]):
        if gid in STATE["nolink"] or gid in d.get("fails", {}) or gid not in menu_gids:
            continue
        try:
            mine = [m async for m in client.iter_messages(int(gid), from_user="me", limit=60)
                    if m.date and m.date >= start]
        except Exception as e:
            print(f"[havola] {gid} o'qib bo'lmadi: {e!r}")
            continue
        albums = {}
        for m in mine:
            if m.grouped_id:
                albums.setdefault(m.grouped_id, []).append(m)
        bad = [g for g, items in albums.items() if not any((x.message or "").strip() for x in items)]
        if bad:
            if await mark_nolink(gid, "bugungi menyu rasmlari qoldi, yozuvi (havolali) o'chirilgan"):
                marked.append(STATE["groups"].get(gid, gid))
        elif not mine:
            if await mark_nolink(gid, "bugungi menyu butunlay o'chirilgan"):
                marked.append(STATE["groups"].get(gid, gid))
        else:
            ok += 1
        await asyncio.sleep(2)
    msg = (f"🔍 Bugungi menyular tekshirildi. Havolasiz ro'yxatga qo'shildi: {len(marked)} ta"
           + (":\n- " + "\n- ".join(marked) if marked else "") + f"\nYozuvi joyida: {ok} ta guruh.")
    print("[havola] " + msg.replace("\n", " | "))
    if reply_to is not None:
        await reply_to.reply(msg)
    return marked


async def run_slot(slot, menu, with_link=True):
    """Bitta vaqt aylanishi: tanlangan guruhlarga birma-bir, orasida tanaffus."""
    gids = list(STATE["groups"].keys())
    random.shuffle(gids)
    try:
        await client.get_dialogs()
    except Exception as e:
        print(f"Dialoglarni yangilab bo'lmadi: {e!r}")
    first = True
    for gid in gids:
        async with STATE_LOCK:
            d = day_state(STATE)
            if d["stopped"] or gid not in STATE["groups"]:
                if d["stopped"]:
                    return
                continue
            if gid in d["slots"].get(slot, []):
                continue
            if too_soon(gid):
                d["slots"].setdefault(slot, []).append(gid)
                enqueue_slow(gid, slot, menu.id, with_link)
                save_state(STATE)
                print(f"[{slot}] kechiktirildi (sekin rejim): {STATE['groups'].get(gid, gid)}, "
                      f"navbat: {len(STATE['slow_queue'][gid])} ta")
                continue
        if not first:
            await asyncio.sleep(random.randint(PAUSE_MIN, PAUSE_MAX))
        first = False
        err = None
        sent = None
        link = await link_for(gid) if with_link else None
        try:
            sent = await send_menu(int(gid), menu, link, plain_level(gid))
        except errors.FloodWaitError as e:
            if e.seconds <= 600:
                await asyncio.sleep(e.seconds + 5)
                try:
                    sent = await send_menu(int(gid), menu, link, plain_level(gid))
                except Exception as e2:
                    err = e2
            else:
                err = e
        except Exception as e:
            err = e
        async with STATE_LOCK:
            d = day_state(STATE)
            d["slots"].setdefault(slot, []).append(gid)
            if err is None:
                d["sent"] += 1
                STATE.setdefault("last_post", {})[gid] = time.time()
                print(f"[{slot}] yuborildi: {STATE['groups'].get(gid, gid)} "
                      f"(xabarlar: {[(i, int(t)) for i, t in (sent or [])]})")
                if sent:
                    asyncio.create_task(verify_caption(gid, sent, slot))
            else:
                d["fails"][gid] = f"{STATE['groups'].get(gid, gid)}: {reason(err)}"
                print(f"[{slot}] {gid} yuborilmadi: {err!r}")
            save_state(STATE)


async def scheduler():
    while True:
        try:
            await tick()
        except Exception as e:
            print(f"Jadval xatosi: {e!r}")
        await asyncio.sleep(20)


async def tick():
    if client is None:
        return
    await tick_menu()
    await tick_ads()
    n = now()
    last_all = max(SLOTS + (ad_slots() if STATE["ads"] else []))
    if slot_dt(n, last_all) <= n:
        await maybe_report()


async def tick_ads():
    """#elon reklamalari: AD_SLOTS vaqtlarida, reklamalar navbat bilan (har vaqtda bittadan)."""
    if not STATE["ads"] or not ad_slots():
        return
    n = now()
    async with STATE_LOCK:
        d = day_state(STATE)
    if d["stopped"]:
        return
    due = [s for s in ad_slots() if slot_dt(n, s) <= n]
    if not due:
        return
    latest = due[-1]
    key = f"elon {latest}"
    if key in d.get("ad_skipped", []):
        return
    started = bool(d["slots"].get(key))
    if not started and n - slot_dt(n, latest) > timedelta(minutes=AD_LATE_MIN):
        async with STATE_LOCK:
            day_state(STATE).setdefault("ad_skipped", []).append(key)   # kech qolgan — o'tkazamiz
            save_state(STATE)
        return
    if set(STATE["groups"]) - set(d["slots"].get(key, [])):
        async with STATE_LOCK:
            d = day_state(STATE)
            pick = d.setdefault("ad_pick", {})
            if key not in pick:                       # shu vaqt uchun reklamani bir marta tanlaymiz
                i = STATE["ad_next"] % len(STATE["ads"])
                pick[key] = STATE["ads"][i]["msg_id"]
                STATE["ad_next"] = i + 1
            msg_id = pick[key]
            save_state(STATE)
        msg = await client.get_messages("me", ids=msg_id)
        if msg is None:
            return
        await run_slot(key, msg, with_link=False)


async def tick_menu():
    n = now()
    async with STATE_LOCK:
        d = day_state(STATE)
        save_state(STATE)
    if d["stopped"]:
        return
    due = [s for s in SLOTS if slot_dt(n, s) <= n]
    if not due:
        return
    # O'tib ketgan vaqtlar: eng oxirgisi bajariladi, undan oldingilari o'tkazib yuboriladi
    latest = due[-1]
    for s in due[:-1]:
        if s not in d["slots"]:
            async with STATE_LOCK:
                day_state(STATE)["slots"].setdefault(s, [])
                save_state(STATE)
    bf = is_breakfast(latest)
    if bf and n - slot_dt(n, latest) > timedelta(minutes=90):
        return   # nonushta vaqti ancha o'tib ketgan — kech tashlanmaydi
    if not menu_ready(bf):
        if not bf and not d["no_menu_told"] and STATE["groups"]:
            async with STATE_LOCK:
                day_state(STATE)["no_menu_told"] = True
                save_state(STATE)
            await client.send_message("me", "ℹ️ Bugun asosiy menyu yuborilmagan, guruhlarga hech narsa "
                                            "tashlanmadi. #menyu bilan yuborsangiz, darhol tashlay boshlaydi.")
        return
    done_ids = set(d["slots"].get(latest, []))
    if set(STATE["groups"]) - done_ids:
        menu = await get_menu_msg(bf)
        if menu is None:
            return
        await run_slot(latest, menu)


async def maybe_report():
    async with STATE_LOCK:
        d = day_state(STATE)
        if d["reported"]:
            return
        d["reported"] = True
        save_state(STATE)
    lines = [f"📊 Bugungi hisobot ({today_str()})",
             f"Tashlangan xabarlar: {d['sent']} ta, {len(STATE['groups'])} ta guruhga"]
    if d["fails"]:
        lines.append("\n❌ Qabul qilmaganlar:")
        lines += [f"• {v}" for v in d["fails"].values()]
    stats_text = await group_stats_text(top=5)
    if stats_text:
        lines.append("\n" + stats_text)
    await client.send_message("me", "\n".join(lines))


FAOLLIK_MAX_MSGS = 2000   # har guruhdan ko'pi bilan shuncha xabar o'qiladi
FAOLLIK_RUNNING = False


async def activity_scan(days=7):
    """Guruhlar faolligi — faqat o'qiydi, hech narsa yubormaydi. Faqat umumiy sonlar qaytadi."""
    since = datetime.now(TZ) - timedelta(days=days)
    out = []
    async for dlg in client.iter_dialogs():
        ent = dlg.entity
        is_group = isinstance(ent, Chat) or (isinstance(ent, Channel) and ent.megagroup)
        if not is_group or getattr(ent, "left", False):
            continue
        gid = str(utils.get_peer_id(ent))
        row = {"title": dlg.name, "selected": gid in STATE["groups"], "members": None,
               "msgs": 0, "posters": 0, "hours": [0] * 24, "ours": 0, "replies_to_ours": 0,
               "views_ours": 0, "capped": False, "error": None}
        try:
            row["members"] = (await client.get_participants(ent, limit=0)).total
        except Exception as e:
            row["members"] = getattr(ent, "participants_count", None)
        senders, our_ids, reply_ids = set(), set(), []
        try:
            n = 0
            async for m in client.iter_messages(ent, limit=FAOLLIK_MAX_MSGS, wait_time=0.5):
                if m.date is None or m.date < since:
                    break
                if getattr(m, "action", None):
                    continue
                n += 1
                if m.out:
                    row["ours"] += 1
                    our_ids.add(m.id)
                    row["views_ours"] += m.views or 0
                    continue
                row["msgs"] += 1
                row["hours"][m.date.astimezone(TZ).hour] += 1
                if m.sender_id:
                    senders.add(m.sender_id)
                if m.reply_to and getattr(m.reply_to, "reply_to_msg_id", None):
                    reply_ids.append(m.reply_to.reply_to_msg_id)
            row["capped"] = n >= FAOLLIK_MAX_MSGS
        except Exception as e:
            row["error"] = reason(e)
        row["posters"] = len(senders)
        row["replies_to_ours"] = sum(1 for r in reply_ids if r in our_ids)
        senders.clear()
        out.append(row)
        await asyncio.sleep(1)
    return out


def activity_text(rows, days):
    rows = sorted(rows, key=lambda r: -r["msgs"])
    tot = [0] * 24
    for r in rows:
        for h, v in enumerate(r["hours"]):
            tot[h] += v
    lines = [f"📊 Guruhlar faolligi, so'nggi {days} kun ({len(rows)} ta guruh, ✅ = e'lon ro'yxatida):"]
    for r in rows:
        mark = "✅" if r["selected"] else "▫️"
        mem = f"{r['members']} a'zo" if r["members"] is not None else "a'zo soni noma'lum"
        if r["error"]:
            lines.append(f"{mark} {r['title']}: {mem}, xabarlarni o'qib bo'lmadi ({r['error']})")
            continue
        top_h = sorted(range(24), key=lambda h: -r["hours"][h])[:3]
        top_h = [f"{h:02d}" for h in top_h if r["hours"][h]]
        more = "+" if r["capped"] else ""
        lines.append(f"{mark} {r['title']}: {mem}, {r['msgs']}{more} xabar, {r['posters']} kishi yozgan"
                     + (f", faol soatlar {', '.join(top_h)}" if top_h else "")
                     + f"; bizniki {r['ours']} ta, ularga {r['replies_to_ours']} javob")
    if sum(tot):
        mx = max(tot)
        lines.append("\n🕐 Hamma guruhlar, soat bo'yicha (Riyadh):")
        for h in range(24):
            if tot[h]:
                lines.append(f"{h:02d}: {'▇' * max(1, round(tot[h] * 12 / mx))} {tot[h]}")
    return "\n".join(lines)


async def run_activity(days=7, reply_to=None):
    global FAOLLIK_RUNNING
    if FAOLLIK_RUNNING:
        if reply_to:
            await reply_to.reply("Faollik hisoblanmoqda, biroz kuting.")
        return
    FAOLLIK_RUNNING = True
    try:
        if reply_to:
            await reply_to.reply(f"⏳ So'nggi {days} kun hisoblanmoqda, bir necha daqiqa oladi…")
        rows = await activity_scan(days)
        print("FAOLLIK " + json.dumps({"days": days, "at": now().isoformat(), "rows": rows},
                                      ensure_ascii=False))
        txt = activity_text(rows, days)
        while txt:
            part, txt = txt[:3900], txt[3900:]
            await client.send_message("me", part)
    except Exception as e:
        print(f"Faollik xatosi: {e!r}")
    finally:
        FAOLLIK_RUNNING = False


async def activity_once_after_start():
    """Yangi buyruq qo'shilgandan keyin bir marta o'zi ishlaydi."""
    if STATE.get("faollik_auto_done"):
        return
    await asyncio.sleep(60)
    await run_activity(7)
    async with STATE_LOCK:
        STATE["faollik_auto_done"] = now().isoformat()
        save_state(STATE)


def _mins(hhmm):
    h, m = map(int, hhmm.split(":"))
    return h * 60 + m


def pick_ad_slots(hour_totals, n=None):
    """Guruhlar eng faol soatlariga yaqin n ta reklama vaqti: AD_EARLIEST..AD_LATEST oralig'ida,
    menyu vaqtlaridan AD_MENU_GAP daqiqa, bir-biridan AD_GAP daqiqa uzoq. 15 daqiqalik qadam."""
    n = n or AD_COUNT
    menu = [_mins(s) for s in SLOTS]
    cands = []
    for t in range(_mins(AD_EARLIEST), _mins(AD_LATEST) + 1, 15):
        if any(abs(t - m) < AD_MENU_GAP for m in menu):
            continue
        cands.append(t)
    cands.sort(key=lambda t: (-hour_totals[t // 60], t))
    fixed = [_mins(s) for s in AD_FIXED]
    chosen = []
    for t in cands:
        if all(abs(t - c) >= AD_GAP for c in chosen + fixed):
            chosen.append(t)
        if len(chosen) >= n:
            break
    return [f"{t // 60:02d}:{t % 60:02d}" for t in sorted(chosen)]


async def ad_auto_update(reply=True):
    """Selected guruhlarning so'nggi 7 kunlik faolligidan reklama vaqtlarini yangilaydi."""
    global FAOLLIK_RUNNING
    if FAOLLIK_RUNNING:
        return False
    FAOLLIK_RUNNING = True
    try:
        rows = await activity_scan(7)
    finally:
        FAOLLIK_RUNNING = False
    tot = [0] * 24
    for r in rows:
        if r["selected"] and not r["error"]:
            for h, v in enumerate(r["hours"]):
                tot[h] += v
    if not sum(tot):
        print("Reklama vaqtlari: faollik ma'lumoti yo'q, o'zgarmadi")
        return False
    old = ad_slots()
    new_auto = pick_ad_slots(tot)
    async with STATE_LOCK:
        STATE["ad_slots"] = new_auto
        STATE["ad_auto_at"] = now().isoformat()
        save_state(STATE)
    new = ad_slots()
    print(f"Reklama vaqtlari yangilandi: {old} -> {new}; soatlar={tot}")
    if reply:
        top = sorted(range(24), key=lambda h: -tot[h])[:3]
        await client.send_message("me", (
            "🕐 Reklama vaqtlari yangilandi (guruhlarning so'nggi 7 kunlik faolligiga qarab):\n"
            f"{', '.join(new)} (doimiy {', '.join(AD_FIXED)} o'zgarmaydi)\n"
            f"Eng faol soatlar: {', '.join(f'{h:02d}:00' for h in top)}. "
            "Har hafta o'zi qayta hisoblaydi."))
    return True


async def ad_auto_loop():
    """Haftada bir marta (tunda soat 3 da) reklama vaqtlarini faollikka qarab yangilaydi.
    Hali bir marta ham hisoblanmagan bo'lsa, ishga tushgandan bir necha daqiqa keyin."""
    await asyncio.sleep(120)
    if os.environ.get("AD_AUTO", "1") == "0" or AD_COUNT <= 0:
        print("Reklama vaqtlarini avtomatik yangilash o'chirilgan")
        return
    while True:
        try:
            last = STATE.get("ad_auto_at")
            due = not last
            if last:
                age = now() - datetime.fromisoformat(last)
                due = age > timedelta(days=6, hours=20) and now().hour == 3
            if due:
                await ad_auto_update()
        except Exception as e:
            print(f"Reklama vaqtini yangilash xatosi: {e!r}")
        await asyncio.sleep(600)


async def group_stats_text(top=None):
    """Guruhlar bo'yicha: havoladan nechta odam kirdi, nechtasi buyurtma berdi."""
    data = await fetch_stats()
    if data is None:
        return None
    src = data.get("src") or {}
    rows = []
    for gid, title in STATE["groups"].items():
        tag = STATE["tags"].get(gid)
        st = src.get(tag, {}) if tag else {}
        rows.append((st.get("orders", 0), st.get("users", 0), st.get("buyers", 0), title,
                     plain_level(gid)))
    if not rows:
        return None
    rows.sort(key=lambda r: (-r[0], -r[1], r[3]))
    shown = rows[:top] if top else rows
    lines = ["👥 Guruhlar bo'yicha (havola orqali birinchi marta kelganlar):"]
    for orders, users, buyers, title, nolink in shown:
        if nolink:
            lines.append(f"• {title}: havolasiz, sanab bo'lmaydi")
        elif users == 0:
            lines.append(f"• {title}: hali hech kim kirmadi")
        else:
            lines.append(f"• {title}: {users} kishi kirdi, {buyers} tasi buyurtma berdi ({orders} ta buyurtma)")
    if top and len(rows) > top:
        lines.append(f"…va yana {len(rows) - top} ta guruh. Hammasi: #hisobot")
    return "\n".join(lines)


async def start_client(c):
    global client
    client = c
    me = await c.get_me()
    await c.get_dialogs()   # guruhlarni tanib olish uchun (StringSession ularni saqlamaydi)

    @c.on(events.NewMessage(chats=me.id, outgoing=True))
    async def _saved(event):
        if event.chat_id != me.id:
            return
        try:
            await on_saved(event)
        except Exception as e:
            print(f"Buyruq xatosi: {e!r}")
            try:
                await event.reply(f"Xato: {type(e).__name__}")
            except Exception:
                pass

    ME_ID["v"] = me.id

    @c.on(events.NewMessage(incoming=True, func=lambda e: e.is_group))
    async def _group(event):
        try:
            await on_group(event)
        except Exception as e:
            print(f"Kuzatuv xatosi: {e!r}")

    print(f"Ulandi: {me.first_name} ({me.id})")
    d = STATE.get("day") or {}
    print(f"Holat: guruhlar={len(STATE['groups'])}, "
          f"asosiy menyu bugun={'bor' if menu_ready(False) else 'yoq'}, "
          f"nonushta={'bor' if menu_ready(True) else 'yoq'}, reklamalar={len(STATE['ads'])}, "
          f"kun={d.get('date')}, yuborilgan={d.get('sent', 0)}, "
          f"vaqtlar={ {k: len(v) for k, v in (d.get('slots') or {}).items()} }, "
          f"xatolar={len(d.get('fails') or {})}, to'xtatilgan={d.get('stopped')}")
    print(f"Menyu vaqtlari: {SLOTS}; reklama vaqtlari: {ad_slots()}")
    asyncio.create_task(ad_auto_loop())
    asyncio.create_task(bot_alert_test_once())
    await apply_watch_only_env()
    await apply_drop_env()
    await apply_watch_add_env()
    await apply_nolink_env()
    await apply_nophone_env()
    await apply_split_env()
    await log_groups()
    await seed_last_post()
    asyncio.create_task(log_menu_caption())
    asyncio.create_task(log_recent_posts())
    asyncio.create_task(diag_forwards())
    asyncio.create_task(diag_fwd2())
    asyncio.create_task(diag_title())
    await ads_review()
    asyncio.create_task(slow_loop())
    asyncio.create_task(scan_today_captions())
    asyncio.create_task(activity_once_after_start())


async def main():
    app = web.Application()
    app.router.add_get("/", h_index)
    app.router.add_post("/", h_post)
    app.router.add_get("/health", h_health)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()
    print(f"Kirish sahifasi {PORT}-portda")

    sess = read_session()
    if sess and API_ID and API_HASH:
        c = TelegramClient(StringSession(sess), API_ID, API_HASH, **DEVICE)
        await c.connect()
        if await c.is_user_authorized():
            await start_client(c)
        else:
            print("Sessiya eskirgan — kirish sahifasidan qayta ulaning.")
            await c.disconnect()
    else:
        print("Akkaunt hali ulanmagan — kirish sahifasini oching.")

    await scheduler()


if __name__ == "__main__":
    asyncio.run(main())
