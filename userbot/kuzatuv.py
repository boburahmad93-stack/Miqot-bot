"""
Guruhlardagi ovqat / dastavka / ziyofat so'rovlarini aniqlash (faqat matn tahlili).

Hech narsa yubormaydi — main.py shu yerdagi funksiyalar bilan xabarni tekshiradi va
egasining Saqlangan xabarlariga ogohlantirish yozadi. Guruhga hech qachon javob yozilmaydi.

So'zlar lotin va kirill yozuvida, katta-kichik harfdan qat'i nazar topiladi. Taqqoslashdan
oldin ikkala tomon ham bir xil "soddalashtiriladi": kirill -> lotin, tutuq belgilari olib
tashlanadi, x->h, q->k, f->v, ketma-ket bir xil harflar bittaga tushadi. Shuning uchun
"Dastafka", "доставка", "dastavkaga", "Xandama", "Хандама", "exson", "эҳсон" bir xil topiladi.
"""
import re

# toifalar: nomi -> (belgi, izoh)
CATS = {
    "ovqat": ("🍽", "Ovqat / dastavka"),
    "ziyofat": ("🎉", "Ziyofat / ehson"),
    "joy": ("📍", "Joy (faqat ovqat yoki tadbir so'zi bilan birga)"),
    "kontekst": ("🔎", "Joy so'zi bilan birga kelishi kerak bo'lgan so'zlar"),
    "istisno": ("🚫", "Shu so'z bo'lsa ogohlantirmaydi"),
}

DEFAULT_WORDS = {
    "ovqat": [
        # dastavka va har xil yozilishi (dastafka, dostafka ham shular bilan topiladi)
        "dastavka", "dostavka", "dastovka", "dostovka", "dasdavka", "dastavika",
        "yetkazib bera", "yetkazib ber", "yetkazasiz",
        "yetkazib kel", "olib kelib bera", "olib kelib ber",
        "ovqat kerak", "ovqat bormi", "ovqat kim", "ovqat buyurtma", "ovqat zakaz",
        "avqat kerak", "avqat bormi", "ovqot kerak", "ovqot bormi", "uy ovqati kerak",
        "yemak kerak", "yemak bormi", "taom kerak", "taom bormi",
        "obed", "tushlik kerak", "tushlik bormi", "tushlikka", "kechki ovqat",
        "nonushta kerak", "nonushta bormi", "nonushtaga",
        "osh kerak", "osh bormi", "osh kim", "palov kerak", "palov bormi",
        "somsa kerak", "somsa bormi", "manti kerak", "manti bormi",
        "somsa", "samsa", "manti", "manty",
        "mastava", "mastova", "moshxo'rda", "mashxo'rda", "mashxurda", "dimlama", "norin", "narin",
        "xonim", "hanum", "qurtoba", "go'shtsay", "gushtsay", "gulyash", "bifshteks", "kotlet",
        "jarkop", "jarkob", "jarkoe", "qotirma", "ajabsanda", "bo'stirma", "golubs", "golubtsi",
        "tiftel", "tefteli", "lag'mon", "lagman", "sho'rva", "shurva", "shurpa", "kabob", "kabab", "kebab",
        "lag'mon kerak", "lag'mon bormi", "sho'rva kerak", "sho'rva bormi",
        "kabob kerak", "shashlik kerak", "qozon kabob",
        # ruscha
        "еда", "еду", "плов", "ужин", "покушать", "заказать еду",
    ],
    "ziyofat": [
        "ziyofat", "ziyafat", "ziofat", "zyofat", "ehson", "ehsan", "nazr",
        "osh berish", "osh bermoqchi", "osh beramiz", "osh tarqat",
        "katta qozon", "qozon kerak", "qozon bormi", "qozonda osh",
        "to'yga osh", "to'y oshi", "mehmonlarga osh", "mehmonga ovqat", "tadbirga ovqat",
        "dasturxon", "banket", "банкет",
    ],
    "joy": [
        "Handama", "Hndama", "Handamo", "Handema",
        "Rojhi", "Rajhi", "Rojihi", "Rajihi", "Раджхи",
    ],
    "kontekst": [
        "osh", "ovqat", "avqat", "palov", "плов", "qozon", "ziyofat", "ehson", "nazr",
        "to'y", "mehmon", "tadbir", "taom", "somsa", "manti", "kabob", "shashlik",
        "obed", "еда", "dasturxon", "zakaz", "buyurtma", "dastavka", "dostavka",
    ],
    "istisno": [],
}

# Reklama/taklif belgisi — raqobatchilar e'loni ko'pincha shunaqa so'zlar bilan bo'ladi
OFFER_WORDS = [
    "yetkazib beramiz", "etkazib beramiz", "tayyorlab beramiz", "pishirib beramiz",
    "olib borib beramiz", "kabul kilinadi", "kabul kilamiz", "taklif kilamiz", "tayyorlaymiz",
    "pishiramiz", "yetkazamiz", "etkazamiz", "hizmat", "hizmatlari",
    "aksiya", "chegirma", "skidka", "bepul yetkaz", "buyurtma uchun", "zakaz uchun",
    "murojat", "murojaat", "mazali", "lazatli", "kanalimiz", "kanalga", "obuna",
    "prinimaem", "dostavlyaem", "besplat", "nash kanal", "zvonite", "piwite", "pishite",
]

_CYR = {
    "а": "a", "б": "b", "в": "v", "г": "g", "ғ": "g", "д": "d", "е": "e", "ё": "yo",
    "ж": "j", "з": "z", "и": "i", "й": "y", "к": "k", "қ": "q", "л": "l", "м": "m",
    "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u", "ў": "o",
    "ф": "f", "х": "x", "ҳ": "h", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "sh", "ъ": "",
    "ы": "i", "ь": "", "э": "e", "ю": "yu", "я": "ya", "і": "i", "ї": "i", "є": "e",
}
_APOS = "'`ʻʼ‘’´ʹ"
_SUFFIX_RE = re.compile(r"^(lar|lari|larga|ga|ka|da|dan|ni|ning|mi|i|im|ing|imiz|ingiz|ku|chi|dek|gacha|a|u|i)*$")


def normalize(text):
    t = (text or "").lower()
    t = "".join(_CYR.get(ch, ch) for ch in t)
    for a in _APOS:
        t = t.replace(a, "")
    t = t.replace("x", "h").replace("q", "k").replace("f", "v")
    t = re.sub(r"[^a-z0-9]+", " ", t)
    t = re.sub(r"\bye", "e", t)                  # yetkazib = etkazib = етказиб
    t = re.sub(r"([a-z])\1+", r"\1", t)          # kerakkk -> kerak, ziyoffat -> ziyovat
    t = re.sub(r"\s+mi\b", "mi", t)               # "bor mi" -> "bormi"
    return t.strip()


def tokens(text):
    return normalize(text).split()


def _tok_match(kw, tok):
    if tok == kw:
        return True
    if not tok.startswith(kw):
        return False
    if len(kw) <= 3:                               # qisqa so'z (osh, toy, eda): faqat qo'shimcha bilan
        return bool(_SUFFIX_RE.match(tok[len(kw):]))
    return True


def phrase_match(phrase, toks, window=6):
    """Ibora so'zlari xabarda (istalgan tartibda) bir-biriga yaqin turgan bo'lsa — True."""
    kws = normalize(phrase).split()
    if not kws:
        return False
    if len(kws) == 1:
        return any(_tok_match(kws[0], t) for t in toks)
    for i, t in enumerate(toks):
        if not _tok_match(kws[0], t) and not any(_tok_match(k, t) for k in kws[1:]):
            continue
        part = toks[max(0, i - window):i + window + 1]
        if all(any(_tok_match(k, x) for x in part) for k in kws):
            return True
    return False


_PHONE_RE = re.compile(r"(?:\+?\d[\d\s\-().]{7,}\d)")
_PRICE_RE = re.compile(r"\d+\s*(?:riyal|rial|real|reyal|ryal|sar|rl|риял|реал|рял|сар)\b", re.I)
_LINK_RE = re.compile(r"(https?://|t\.me/|wa\.me/|@[A-Za-z][\w]{3,})", re.I)


def offer_reason(text):
    """Xabar reklama/taklifga o'xshasa — sababi, aks holda None."""
    raw = text or ""
    if len(raw) > 350:
        return "uzun matn (e'longa o'xshaydi)"
    if _PRICE_RE.search(raw):
        return "narx yozilgan"
    if _LINK_RE.search(raw):
        return "havola yoki @nom bor"
    toks = tokens(raw)
    for w in OFFER_WORDS:
        if phrase_match(w, toks, window=3):
            return f"taklif so'zi: {w}"
    return None


def classify(text, words):
    """Natija: None yoki {"cat": "ovqat"/"ziyofat"/"joy", "hits": [...]}.
    words — toifa -> so'zlar ro'yxati (STATE dagi)."""
    toks = tokens(text)
    if not toks:
        return None
    for w in words.get("istisno", []):
        if phrase_match(w, toks):
            return None
    hits = {c: [w for w in words.get(c, []) if phrase_match(w, toks)] for c in ("ovqat", "ziyofat", "joy")}
    if hits["ziyofat"]:
        return {"cat": "ziyofat", "hits": hits["ziyofat"] + hits["joy"]}
    if hits["ovqat"]:
        return {"cat": "ovqat", "hits": hits["ovqat"] + hits["joy"]}
    if hits["joy"]:
        ctx = [w for w in words.get("kontekst", []) if phrase_match(w, toks)]
        if ctx:
            return {"cat": "joy", "hits": hits["joy"] + ctx}
    return None


def check(text, words):
    """To'liq tekshiruv: (natija yoki None, reklama sababi yoki None)."""
    res = classify(text, words)
    if not res:
        return None, None
    return res, offer_reason(text)


# ---------- ko'rsatish uchun: lotin <-> kirill ----------
_L2C = [("sh", "ш"), ("ch", "ч"), ("o'", "ў"), ("g'", "ғ"), ("yo", "ё"), ("yu", "ю"),
        ("ya", "я"), ("ye", "е"), ("ts", "ц")]
_L1 = {"a": "а", "b": "б", "d": "д", "e": "е", "f": "ф", "g": "г", "h": "ҳ", "i": "и",
       "j": "ж", "k": "к", "l": "л", "m": "м", "n": "н", "o": "о", "p": "п", "q": "қ",
       "r": "р", "s": "с", "t": "т", "u": "у", "v": "в", "x": "х", "y": "й", "z": "з"}


def to_cyr(w):
    t = (w or "").lower()
    for a in _APOS:
        t = t.replace(a, "'")
    out, i = [], 0
    while i < len(t):
        if (i == 0 or not t[i - 1].isalpha()) and t[i] == "e":
            out.append("э"); i += 1; continue
        for lat, cyr in _L2C:
            if t.startswith(lat, i):
                out.append(cyr); i += len(lat); break
        else:
            out.append(_L1.get(t[i], "" if t[i] == "'" else t[i])); i += 1
    return "".join(out)


def to_lat(w):
    t = (w or "").lower()
    rep = {"ў": "o'", "ғ": "g'", "қ": "q", "ҳ": "h", "х": "x"}
    return "".join(rep.get(ch, _CYR.get(ch, ch)) for ch in t)


def show(w):
    """Ro'yxatda so'zni ikki yozuvda ko'rsatish: lotin / kirill."""
    if re.search(r"[а-яёўғқҳ]", w.lower()):
        return f"{w} / {to_lat(w)}"
    return f"{w} / {to_cyr(w)}"
