"""Smart (rule based) reaction picker for MainReactionBot.

No AI and no network calls: a message is matched against pre-built keyword
tables (English, Bangla script and Banglish) and its media type. Everything is
fixed in code - there is no owner switch.

``pick_group()`` returns the name of a mood group, or ``None`` when the message
is not understood. ``None`` (or any error) means the caller must use the
original random system, exactly as before.
"""

from __future__ import annotations

import random
import re
import unicodedata
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

# ---------------------------------------------------------------------------
# Mood groups: all 70 emojis, every emoji appears exactly once.
# ---------------------------------------------------------------------------

GROUPS: Dict[str, List[str]] = {
    "love": ["❤", "🥰", "😍", "❤‍🔥", "💘", "😘", "💋", "🤗"],
    "approve": ["👍", "👏", "👌", "🙏", "🤝", "🫡", "💯", "🆒", "😎", "🏆"],
    "excited": ["🔥", "🤩", "🎉", "⚡", "🍾", "🦄"],
    "shock": ["🤯", "😱", "😨", "🙈", "🙉", "🙊"],
    "funny": ["😁", "🤣", "🤪", "🤡", "🌚", "🗿", "💩"],
    "sad": ["😢", "😭", "💔", "🕊"],
    "think": ["🤔", "🤨", "😐", "🥱", "😴", "🥴", "🤷", "🤷‍♂", "🤷‍♀"],
    "tech": ["👀", "🤓", "👨‍💻", "✍", "👾"],
    "festive": ["🎃", "👻", "🎅", "🎄", "☃"],
    "anger": ["🤬", "😡"],
    "misc": ["🐳", "🌭", "🍌", "🍓", "💅", "😇", "💊", "😈"],
}

# Order used to break ties (first wins).
PRIORITY: Tuple[str, ...] = (
    "shock", "excited", "love", "funny", "sad", "approve",
    "tech", "think", "misc", "festive", "anger",
)

# Groups that are "positive": a negated hit ("not good") moves to "think".
POSITIVE_GROUPS = {"love", "approve", "excited", "funny"}

# Message media type -> group (used only when the text gave no answer).
MEDIA_GROUP = {
    "photo": "love",
    "video": "excited",
    "video_note": "excited",
    "animation": "funny",
    "sticker": "funny",
    "voice": "approve",
    "audio": "approve",
    "link": "tech",
    "document": "tech",
    "poll": "think",
}

# Extra emojis people type in text (not necessarily in the 70) -> group.
_EXTRA_EMOJI = {
    "😂": "funny", "😆": "funny", "😹": "funny", "😅": "funny", "😜": "funny",
    "🥲": "sad", "😞": "sad", "😔": "sad", "☹": "sad", "🥺": "sad", "😿": "sad",
    "💖": "love", "💕": "love", "💗": "love", "💓": "love", "💞": "love",
    "😊": "love", "☺": "love", "😻": "love", "💝": "love", "♥": "love",
    "🙌": "approve", "✅": "approve", "✔": "approve", "💪": "approve", "👑": "approve",
    "🚀": "excited", "🥳": "excited", "✨": "excited", "🎊": "excited", "💥": "excited",
    "😮": "shock", "😲": "shock", "😯": "shock", "🙀": "shock",
    "🧐": "think", "😕": "think", "🙄": "think", "😒": "think", "👎": "think",
    "🤮": "think", "🖕": "think", "🤢": "think",
    "😠": "anger", "💢": "anger",
    "💻": "tech", "📱": "tech", "📢": "tech", "📌": "tech", "🔔": "tech", "📰": "tech",
    "🎁": "excited", "🏅": "approve", "🥇": "approve",
    "🍕": "misc", "🍔": "misc", "🍟": "misc", "🍎": "misc", "🍉": "misc",
}

# ---------------------------------------------------------------------------
# Keyword tables. Single words are matched as whole tokens; entries with a
# space are phrases. English, Bangla and Banglish are all mixed on purpose.
# ---------------------------------------------------------------------------

_KEYWORDS: Dict[str, str] = {
    "love": """
love loved lovely loving beautiful cute sweet sweetheart darling dear honey crush
heart hearts adorable gorgeous pretty handsome kiss kisses hug hugs
ভালোবাসা ভালবাসা ভালোবাসি ভালবাসি প্রেম সুন্দর সুন্দরী প্রিয় মিষ্টি আদর জান জানু ভালোবাসার
bhalobasha valobasha bhalobashi valobashi prem sundor shundor sundar shundori sundori
priyo mishti ador jaan jaanu kiyut
good_night goodnight gn shubho_ratri shuvo_ratri shuvoratri
""",
    "approve": """
good great nice awesome excellent perfect superb wonderful fantastic cool best brilliant
thanks thank thx thnx tysm welldone bravo respect salute agree agreed yes yeah yep ok okay
correct right proud legend legendary classy solid top bro
mashallah masha_allah alhamdulillah jazakallah ameen amin subhanallah
ভালো ভাল দারুণ চমৎকার অসাধারণ দুর্দান্ত ধন্যবাদ শুকরিয়া মাশাআল্লাহ আলহামদুলিল্লাহ আমিন সুবহানাল্লাহ
ঠিক সঠিক সেরা বাহ বাহবা সালাম হ্যাঁ জি
valo bhalo bhaloi valoi darun dorun osadharon oshadharon osaron chomotkar durdanto
dhonnobad dhanyabad thik thikache shera sera baah bah wah shabash sabash shaabash salam ji haan
good_morning gm shuprobhat suprobhat shuvo_sokal shubho_sokal
well_done thank_you thanks_a_lot keep_it_up thik_ache
সুপ্রভাত শুভ_সকাল
""",
    "excited": """
congrats congratulations celebrate celebration party winner win won victory launch launched
release released new update updated breaking trending viral hot fire lit offer sale free
bonus giveaway jackpot champion champions goal yay hurray hooray epic massive
অভিনন্দন শুভেচ্ছা নতুন আপডেট উৎসব জয় বিজয় জিতেছে জিতলো চ্যাম্পিয়ন অফার ফ্রি
obhinandon obhinondon shubhechha notun natun jitse jitlo joy bijoy
""",
    "shock": """
wow omg shocking shocked unbelievable insane crazy mindblowing scary scared horror
terrifying wtf whoa woah unreal
ওয়াও অবিশ্বাস্য ভয়ংকর ভয়ঙ্কর পাগল পাগলামি বাপরে
oboishshash obishsho voyonkor bhoyonkor pagol baprey baprerbap ohmygod
oh_my_god mind_blown mind_blowing cant_believe
""",
    "funny": """
haha hahaha lol lmao rofl funny joke jokes meme memes comedy hilarious xd hehe
মজা মজার হাহা হাসি হাসির কমেডি ফানি জোক
moja mojar hasi hasir hasate
""",
    "sad": """
sad cry crying cried died death dead rip tragic tragedy accident lost loss heartbroken
heartbreak pain sorry condolence condolences funeral grief
দুঃখ দুঃখিত দুখ কষ্ট মৃত্যু ইন্তেকাল মারা কান্না কাঁদছি দুর্ঘটনা শোক ব্যথা
dukkho dukho kosto kashto mrittu intekal mara kanna dhurghotona shok betha
passed_away inna_lillahi innalillahi innalillahe ইন্নালিল্লাহি
""",
    "think": """
why how what which when where really maybe hmm hmmm confused question doubt idk perhaps
wondering unsure doubtful
কেন কীভাবে কিভাবে কোথায় কখন কোনটা সন্দেহ জানি_না
keno kivabe kibhabe kothay kokhon konta sondeho
dont_know not_sure
ঘুম ঘুমাই ঘুমাচ্ছি ghum ghumai sleep sleepy tired boring bored
""",
    "tech": """
code coding bot bots python telegram api github app apk download tutorial tips guide info
information news report notice notification alert software developer dev script error bug
website tool tools course ai hack mod premium channel link links
কোড বট ডাউনলোড অ্যাপ টিউটোরিয়াল টিপস গাইড তথ্য খবর সংবাদ নোটিশ সফটওয়্যার ওয়েবসাইট টুল কোর্স চ্যানেল লিংক
khobor songbad totho tothyo
how_to
""",
    "festive": """
christmas xmas halloween santa snowman snowfall
বড়দিন হ্যালোইন
borodin
merry_christmas happy_halloween
""",
    "anger": """
angry anger furious rage hate hated
রাগ রাগী ক্ষুব্ধ ঘৃণা
raag ragi ghrina
so_angry
""",
    "misc": """
food pizza burger hotdog banana strawberry fruit lunch dinner eat eating medicine pill
tablet angel innocent nail nails beauty makeup devil evil whale
খাবার ওষুধ ফল দেবদূত
khabar oshudh osudh dawa
""",
}

# Words that flip meaning when placed before / after a keyword.
_PRE_NEG = {
    "not", "no", "never", "dont", "didnt", "doesnt", "isnt", "wasnt", "arent",
    "werent", "wont", "cant", "cannot", "without", "hardly", "nothing", "neither",
}
_POST_NEG = {"na", "naa", "nai", "noy", "nei", "nah", "না", "নয়", "নেই", "নাই", "নি", "নয়"}

# Weights.
_W_WORD = 1.0
_W_PHRASE = 2.0
_W_EMOJI = 2.0
_W_QUESTION = 0.75
_W_EXCLAIM = 1.0
_THRESHOLD = 0.75

_TOKEN_RE = re.compile(r"[0-9A-Za-z\u00C0-\u024F\u0980-\u09FF]+")
_RUN3_RE = re.compile(r"(.)\1{2,}")
_RUN_ALL_RE = re.compile(r"([a-z])\1+")
_URL_RE = re.compile(r"(?:https?://|www\.|t\.me/|\b[a-z0-9-]+\.(?:com|net|org|io|me|xyz|app|cc|co)\b)", re.I)
_VS16 = "\ufe0f"
_ZW = ("\u200c", "\u200d")


def _nfc(s: str) -> str:
    return unicodedata.normalize("NFC", s)


def _collapse3(word: str) -> str:
    """'goooood' -> 'good' (runs of 3+ become 2)."""
    return _RUN3_RE.sub(lambda m: m.group(1) * 2, word)


def _dedupe(word: str) -> str:
    """'niiice' -> 'nice' (every Latin letter run becomes 1)."""
    return _RUN_ALL_RE.sub(r"\1", word)


# ---------------------------------------------------------------------------
# Build lookup tables once at import time.
# ---------------------------------------------------------------------------

_WORDS: Dict[str, str] = {}
_WORDS_DEDUPED: Dict[str, str] = {}
_PHRASES: Dict[str, str] = {}
_MAX_PHRASE_LEN = 1


def _norm_kw(raw: str) -> str:
    return _nfc(raw.lower()).replace("'", "").replace("’", "")


def _build() -> None:
    global _MAX_PHRASE_LEN
    for group, blob in _KEYWORDS.items():
        for raw in blob.split():
            kw = _norm_kw(raw)
            if "_" in kw:
                parts = [p for p in kw.split("_") if p]
                if len(parts) > 1:
                    _PHRASES[" ".join(parts)] = group
                    _MAX_PHRASE_LEN = max(_MAX_PHRASE_LEN, len(parts))
                    continue
                kw = parts[0] if parts else ""
            if kw:
                _WORDS.setdefault(kw, group)
    for kw, group in list(_WORDS.items()):
        if kw.isascii():
            d = _dedupe(kw)
            if d not in _WORDS and len(d) >= 4:
                _WORDS_DEDUPED.setdefault(d, group)


_build()


def _all_emoji_map() -> Dict[str, str]:
    mapping: Dict[str, str] = {}
    for group, emojis in GROUPS.items():
        for e in emojis:
            mapping[e.replace(_VS16, "")] = group
    for e, g in _EXTRA_EMOJI.items():
        mapping.setdefault(e.replace(_VS16, ""), g)
    return mapping


_EMOJI_MAP = _all_emoji_map()
# Longest first so "❤‍🔥" is consumed before plain "❤".
_EMOJI_KEYS = sorted(_EMOJI_MAP, key=len, reverse=True)


def _norm_emoji(e: str) -> str:
    return e.replace(_VS16, "")


# ---------------------------------------------------------------------------
# Public helpers
# ---------------------------------------------------------------------------

def validate(reaction_emojis: Iterable[str]) -> List[str]:
    """Return a list of problems between GROUPS and the bot's emoji list."""
    problems: List[str] = []
    expected = [_norm_emoji(e) for e in reaction_emojis]
    seen: Dict[str, str] = {}
    for group, emojis in GROUPS.items():
        for e in emojis:
            n = _norm_emoji(e)
            if n in seen:
                problems.append(f"duplicate {e!r} in {group} and {seen[n]}")
            seen[n] = group
    for n in expected:
        if n not in seen:
            problems.append(f"missing from groups: {n!r}")
    for n in seen:
        if n not in expected:
            problems.append(f"not in REACTION_EMOJIS: {n!r}")
    return problems


def _tokens(text: str) -> List[str]:
    cleaned = text
    for z in _ZW:
        cleaned = cleaned.replace(z, "")
    cleaned = _nfc(cleaned.lower()).replace("'", "").replace("’", "")
    return [_collapse3(t) for t in _TOKEN_RE.findall(cleaned)]


def _is_negated(tokens: Sequence[str], start: int, end: int) -> bool:
    for t in tokens[max(0, start - 2):start]:
        if t in _PRE_NEG:
            return True
    nxt = tokens[end:end + 1]
    return bool(nxt) and nxt[0] in _POST_NEG


def _lookup_word(tok: str) -> Optional[str]:
    group = _WORDS.get(tok)
    if group:
        return group
    if tok.isascii():
        d = _dedupe(tok)
        group = _WORDS.get(d) or _WORDS_DEDUPED.get(d)
        if group:
            return group
    if len(tok) >= 4 and tok.isascii():
        # hahaha / hehehe / hahah
        if re.fullmatch(r"(?:ha|he|hi){2,}h?", tok):
            return "funny"
    return None


def _score_text(text: str) -> Dict[str, float]:
    scores: Dict[str, float] = {}

    def add(group: str, weight: float) -> None:
        scores[group] = scores.get(group, 0.0) + weight

    raw = text.replace(_VS16, "")

    # 1) emojis typed inside the text
    work = raw
    for key in _EMOJI_KEYS:
        if key in work:
            count = work.count(key)
            add(_EMOJI_MAP[key], _W_EMOJI * min(count, 3))
            work = work.replace(key, " ")

    # 2) words and phrases
    tokens = _tokens(work)
    i = 0
    n = len(tokens)
    while i < n:
        matched = False
        for size in range(min(_MAX_PHRASE_LEN, n - i), 1, -1):
            phrase = " ".join(tokens[i:i + size])
            group = _PHRASES.get(phrase)
            if group:
                _apply(add, group, _W_PHRASE, _is_negated(tokens, i, i + size))
                i += size
                matched = True
                break
        if matched:
            continue
        group = _lookup_word(tokens[i])
        if group:
            _apply(add, group, _W_WORD, _is_negated(tokens, i, i + 1))
        i += 1

    # 3) punctuation hints
    if work.count("!") >= 3:
        add("excited", _W_EXCLAIM)
    if work.count("?") >= 2:
        add("think", _W_EXCLAIM)
    elif "?" in work:
        add("think", _W_QUESTION)
    return scores


def _apply(add, group: str, weight: float, negated: bool) -> None:
    if not negated:
        add(group, weight)
    elif group in POSITIVE_GROUPS:
        add("think", weight)
    # negated sad / anger / tech ... -> ignored


def _best(scores: Dict[str, float]) -> Optional[str]:
    best_group = None
    best_score = 0.0
    for group in PRIORITY:
        s = scores.get(group, 0.0)
        if s > best_score:
            best_group, best_score = group, s
    if best_group is not None and best_score >= _THRESHOLD:
        return best_group
    return None


def media_kind(message) -> Optional[str]:
    """Media type of a Telegram message, or None for plain text."""
    for attr, kind in (
        ("photo", "photo"), ("video", "video"), ("video_note", "video_note"),
        ("animation", "animation"), ("sticker", "sticker"), ("voice", "voice"),
        ("audio", "audio"), ("poll", "poll"), ("document", "document"),
    ):
        if getattr(message, attr, None):
            return kind
    return None


def _has_link(message, text: str) -> bool:
    for ents in (getattr(message, "entities", None), getattr(message, "caption_entities", None)):
        for ent in ents or ():
            if getattr(ent, "type", "") in ("url", "text_link"):
                return True
    return bool(text and _URL_RE.search(text))


def pick_group(message) -> Optional[str]:
    """Return the mood group for ``message`` or None if it is not understood."""
    text = (getattr(message, "text", None) or getattr(message, "caption", None) or "")
    text = text[:2000]
    if text:
        group = _best(_score_text(text))
        if group:
            return group
    kind = media_kind(message)
    if kind in ("document",) and _has_link(message, text):
        kind = "link"
    if kind is None and _has_link(message, text):
        kind = "link"
    if kind:
        return MEDIA_GROUP.get(kind)
    return None


def pool_for_group(group: str, allowed: Sequence[str], chat_id: int, message_id: int,
                   size: int = 5) -> List[str]:
    """Emojis of ``group`` that the chat allows, same pick for every worker bot."""
    wanted = {_norm_emoji(e) for e in GROUPS.get(group, ())}
    candidates = [e for e in allowed if _norm_emoji(e) in wanted]
    if not candidates:
        return []
    order = {_norm_emoji(e): i for i, e in enumerate(GROUPS[group])}
    candidates.sort(key=lambda e: order.get(_norm_emoji(e), 10 ** 6))
    if len(candidates) <= size:
        return candidates
    rng = random.Random(f"smart:{chat_id}:{message_id}")
    return rng.sample(candidates, size)


def smart_pool(message, allowed: Sequence[str], chat_id: int, message_id: int) -> List[str]:
    """Never raises: any problem returns [] so the caller uses the old random system."""
    try:
        group = pick_group(message)
        if not group:
            return []
        return pool_for_group(group, allowed, chat_id, message_id)
    except Exception:
        return []
