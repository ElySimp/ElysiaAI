import difflib
import re

STT_INITIAL_PROMPT = (
    "Elysia, Alicia, Ailicia, Ellie, Ely, Ok Elysia, Hey Alicia, "
    "putar musik, putar lagu, play, play music, cari lagu, search, "
    "bukan yang ini, salah lagu, wrong song, nomor 14, number 3, "
    "skip, lewati, pause, jeda, resume, lanjutkan, stop, berhenti, "
    "volume, kencengin, pelanin, loop, ulang, shuffle, acak, queue, antrian, keluar, leave."
)

_WAKE_GREETING_PATTERN = r"(?:ok|oke|okay|okey|hey|hei|hai|hi|halo|yo)"
_WAKE_FILLER_LEAD_PATTERN = r"(?:eh|oi|oy|ehh)"
_WAKE_NAME_LONG_PATTERN = (
    r"(?:elysia|elisia|elicia|elisha|elisya|elisa|eliza|elyza|"
    r"alicia|ailicia|alisia|alysia|alisha|alisa|alyssa|lysia|syna)"
)
_WAKE_NAME_SHORT_PATTERN = r"(?:ellie|elly|ely|eli|elie|elia)"
_WAKE_NAME_ALL_PATTERN = rf"(?:{_WAKE_NAME_LONG_PATTERN}|{_WAKE_NAME_SHORT_PATTERN})"
_WAKE_LEAD_TOKENS = frozenset(
    {"ok", "oke", "okay", "okey", "hey", "hei", "hai", "hi", "halo", "yo", "eh", "oi", "oy", "ehh"}
)
_WAKE_FUZZY_LONG_TARGETS = ("elysia", "alicia")

# Anchored patterns require the wake phrase at the start of the utterance.
_ANCHORED_WAKE_PATTERNS = (
    re.compile(
        rf"^\s*(?:(?:{_WAKE_GREETING_PATTERN}|{_WAKE_FILLER_LEAD_PATTERN})\s+)?{_WAKE_NAME_ALL_PATTERN}\b",
        re.IGNORECASE,
    ),
)

# Unanchored patterns kept for Mode 2 conversational wake flexibility.
_UNANCHORED_WAKE_PATTERNS = (
    re.compile(
        rf"\b{_WAKE_GREETING_PATTERN}\s+{_WAKE_NAME_ALL_PATTERN}\b",
        re.IGNORECASE,
    ),
    re.compile(rf"\b{_WAKE_NAME_LONG_PATTERN}\b", re.IGNORECASE),
    re.compile(
        rf"^\s*(?:{_WAKE_FILLER_LEAD_PATTERN}\s+)?{_WAKE_NAME_SHORT_PATTERN}\b",
        re.IGNORECASE,
    ),
)

_WAKE_PREFIX_RE = re.compile(
    rf"^\s*(?:(?:{_WAKE_GREETING_PATTERN}|{_WAKE_FILLER_LEAD_PATTERN})\s+)?{_WAKE_NAME_ALL_PATTERN}\b[\s,.:;!?-]*",
    re.IGNORECASE,
)

_POLITE_FILLER_RE = re.compile(
    r"^(?:(?:tolong|coba|bantu|please|pls|bisa|dong)\b[\s,.:;!?-]*)+",
    re.IGNORECASE,
)

_SLEEP_PHRASE_PATTERNS = (
    re.compile(
        rf"\b(?:makasih|terima kasih|thanks|thank you)\s+{_WAKE_NAME_ALL_PATTERN}\b",
        re.IGNORECASE,
    ),
    re.compile(
        rf"\b{_WAKE_NAME_ALL_PATTERN}\s+(?:standby|stop|diam|tidur|bye|cukup)\b",
        re.IGNORECASE,
    ),
    re.compile(r"\bstop listening\b", re.IGNORECASE),
)

_LOOP_OFF_RE = re.compile(
    r"^(?:loop\s+off|repeat\s+off|stop\s+(?:loop|repeat|ulang)|"
    r"matikan\s+(?:loop|ulang)|matiin\s+(?:loop|ulang)|jangan\s+ulang)$",
    re.IGNORECASE,
)
_PAUSE_CMD_RE = re.compile(
    r"^(?:pause|paus|pos|jeda|tahan|berhenti\s+sebentar|hold\s+on)$",
    re.IGNORECASE,
)
_SKIP_CMD_RE = re.compile(
    r"^(?:skip|skib|sekip|next(?:\s+(?:song|track|lagu))?|lewati|lewat|"
    r"lagu\s+selanjutnya|lagu\s+berikutnya|lanjut\s+lagu|ganti\s+lagu)$",
    re.IGNORECASE,
)
_RESUME_CMD_RE = re.compile(
    r"^(?:resume|resum|unpause|continue|lanjut|lanjutkan|lanjutin|terusin|"
    r"putar\s+lagi|mainkan\s+lagi|play\s+again|nyalain\s+lagi)$",
    re.IGNORECASE,
)
_STOP_CMD_RE = re.compile(
    r"^(?:stop(?:\s+(?:music|musik|lagu))?|berhenti|"
    r"matikan\s+(?:musik|lagu|music)|matiin\s+(?:musik|lagu|music)|diam|shut\s+up)$",
    re.IGNORECASE,
)
_LOOP_QUEUE_RE = re.compile(
    r"^(?:loop\s+(?:queue|antrian|semua)|repeat\s+(?:queue|all)|ulang(?:i)?\s+(?:antrian|semua))$",
    re.IGNORECASE,
)
_LOOP_TRACK_RE = re.compile(
    r"^(?:loop\s+(?:track|song|satu|lagu)|repeat\s+(?:track|song|this|one)|ulang(?:i)?\s+(?:lagu(?:\s+ini)?|satu))$",
    re.IGNORECASE,
)
_LOOP_CYCLE_RE = re.compile(r"^(?:loop|repeat|ulang|ulangi)$", re.IGNORECASE)
_RADIO_ON_RE = re.compile(
    r"^(?:radio\s+on|start\s+radio|enable\s+radio|autoplay\s+on|"
    r"nyala(?:in|kan)\s+radio|hidup(?:in|kan)\s+radio|aktif(?:in|kan)\s+radio|mode\s+radio)$",
    re.IGNORECASE,
)
_RADIO_OFF_RE = re.compile(
    r"^(?:radio\s+off|stop\s+radio|disable\s+radio|autoplay\s+off|"
    r"mati(?:in|kan)\s+radio|nonaktif(?:in|kan)\s+radio)$",
    re.IGNORECASE,
)
_MUTE_CMD_RE = re.compile(
    r"^(?:mute|bisu|senyap|(?:volume|vol|suara)\s+(?:nol|zero|0))$",
    re.IGNORECASE,
)
_VOL_UP_RE = re.compile(
    r"^(?:volume\s+up|louder|turn(?:\s+it)?\s+up|kencengin|kencangin|kencangkan|"
    r"besarin(?:\s+suara|\s+volume)?|besarkan(?:\s+suara|\s+volume)?|"
    r"gedein(?:\s+suara|\s+volume)?|tambah\s+(?:volume|suara)|"
    r"naikin\s+(?:volume|suara)|naikkan\s+(?:volume|suara)|keraskan(?:\s+suara|\s+volume)?)$",
    re.IGNORECASE,
)
_VOL_DOWN_RE = re.compile(
    r"^(?:volume\s+down|quieter|softer|lower|turn(?:\s+it)?\s+down|"
    r"kecilin(?:\s+suara|\s+volume)?|kecilkan(?:\s+suara|\s+volume)?|"
    r"pelanin(?:\s+suara|\s+volume)?|pelankan(?:\s+suara|\s+volume)?|"
    r"kurangi\s+(?:volume|suara)|kurangin\s+(?:volume|suara)|"
    r"turunin\s+(?:volume|suara)|turunkan\s+(?:volume|suara))$",
    re.IGNORECASE,
)
_VOL_LEVEL_RE = re.compile(
    r"^(?:(?:set|atur|ubah)\s+)?(?:volume|vol|suara)(?:\s+(?:ke|jadi|to|at))?\s+(.+)$",
    re.IGNORECASE,
)
_SHUFFLE_CMD_RE = re.compile(
    r"^(?:shuffle(?:\s+queue)?|acak(?:\s+(?:lagu|antrian|playlist))?)$",
    re.IGNORECASE,
)
_CLEAR_CMD_RE = re.compile(
    r"^(?:clear(?:\s+queue)?|hapus\s+antrian|bersihkan\s+antrian|kosongkan\s+antrian)$",
    re.IGNORECASE,
)
_QUEUE_CMD_RE = re.compile(
    r"^(?:(?:show|lihat|cek)\s+)?(?:queue|antrian|daftar\s+lagu|list\s+lagu)$",
    re.IGNORECASE,
)
_NP_CMD_RE = re.compile(
    r"^(?:now\s+playing|np|what\s+song\s+is\s+this|what\s+is\s+playing|"
    r"lagu\s+apa\s+ini|ini\s+lagu\s+apa|judul\s+lagu\s+ini|lagu\s+sekarang|sedang\s+putar\s+apa)$",
    re.IGNORECASE,
)
_LEAVE_CMD_RE = re.compile(
    r"^(?:leave(?:\s+vc)?|disconnect|keluar(?:\s+vc)?|cabut|bye)$",
    re.IGNORECASE,
)
_SEARCH_CMD_RE = re.compile(
    r"^(?:search|serch|find|cari|cariin|carikan)(?:\s+(?:for|lagu|musik|music|song|track))?\s+(.+)$",
    re.IGNORECASE,
)
_PLAY_CMD_RE = re.compile(
    r"^(?:play|pley|plai|putar|putarin|putarkan|stel|setel|setelin|mainkan|mainin|nyalain|nyalakan)"
    r"(?:\s+(?:musik|music|lagu|song|track))?\s+(.+)$",
    re.IGNORECASE,
)

_VOL_UNITS = {
    "nol": 0,
    "kosong": 0,
    "zero": 0,
    "satu": 1,
    "one": 1,
    "dua": 2,
    "two": 2,
    "tiga": 3,
    "three": 3,
    "empat": 4,
    "four": 4,
    "lima": 5,
    "five": 5,
    "enam": 6,
    "six": 6,
    "tujuh": 7,
    "seven": 7,
    "delapan": 8,
    "eight": 8,
    "sembilan": 9,
    "nine": 9,
    "sepuluh": 10,
    "ten": 10,
    "sebelas": 11,
    "eleven": 11,
    "dua belas": 12,
    "twelve": 12,
    "tiga belas": 13,
    "thirteen": 13,
    "empat belas": 14,
    "fourteen": 14,
    "lima belas": 15,
    "fifteen": 15,
    "enam belas": 16,
    "sixteen": 16,
    "tujuh belas": 17,
    "seventeen": 17,
    "delapan belas": 18,
    "eighteen": 18,
    "sembilan belas": 19,
    "nineteen": 19,
}

_VOL_TENS = (
    ("sembilan puluh", 90),
    ("delapan puluh", 80),
    ("tujuh puluh", 70),
    ("enam puluh", 60),
    ("lima puluh", 50),
    ("empat puluh", 40),
    ("tiga puluh", 30),
    ("dua puluh", 20),
    ("ninety", 90),
    ("eighty", 80),
    ("seventy", 70),
    ("sixty", 60),
    ("fifty", 50),
    ("forty", 40),
    ("thirty", 30),
    ("twenty", 20),
)

_WRONG_SONG_PATTERNS = (
    re.compile(r"\bbukan\s+(?:bukan\s+)?(?:yang\s+)?(?:ini|itu)\b", re.IGNORECASE),
    re.compile(r"\bbukan\s+lagu\s+(?:ini|itu|yang\s+ini)\b", re.IGNORECASE),
    re.compile(r"\bsalah\s+lagu\b", re.IGNORECASE),
    re.compile(r"\blagunya\s+(?:salah|bukan)\b", re.IGNORECASE),
    re.compile(r"\bganti\s+lagu\s+lain\b", re.IGNORECASE),
    re.compile(r"\bwrong\s+song\b", re.IGNORECASE),
    re.compile(r"\bnot\s+this\s+(?:one|song)\b", re.IGNORECASE),
)

_NUMBER_CUE_DIGIT_RE = re.compile(
    r"\b(?:nomor|nomo|nomer|no\.?|yang|pilih|number|ke|track|lagu)\s*(\d{1,2})\b",
    re.IGNORECASE,
)
_BARE_DIGIT_RE = re.compile(r"^\s*(?:oh\s+|eh\s+|yang\s+)?(\d{1,2})\b", re.IGNORECASE)

_WORD_TO_NUM = (
    ("lima belas", 15),
    ("kelima belas", 15),
    ("empat belas", 14),
    ("keempat belas", 14),
    ("tiga belas", 13),
    ("ketiga belas", 13),
    ("dua belas", 12),
    ("kedua belas", 12),
    ("sebelas", 11),
    ("kesebelas", 11),
    ("sepuluh", 10),
    ("kesepuluh", 10),
    ("sembilan", 9),
    ("kesembilan", 9),
    ("delapan", 8),
    ("kedelapan", 8),
    ("tujuh", 7),
    ("ketujuh", 7),
    ("enam", 6),
    ("keenam", 6),
    ("lima", 5),
    ("kelima", 5),
    ("empat", 4),
    ("keempat", 4),
    ("tiga", 3),
    ("ketiga", 3),
    ("dua", 2),
    ("kedua", 2),
    ("satu", 1),
    ("pertama", 1),
    ("fifteen", 15),
    ("fourteen", 14),
    ("thirteen", 13),
    ("twelve", 12),
    ("eleven", 11),
    ("ten", 10),
    ("nine", 9),
    ("eight", 8),
    ("seven", 7),
    ("six", 6),
    ("five", 5),
    ("four", 4),
    ("three", 3),
    ("two", 2),
    ("one", 1),
)


def normalize_transcript(transcript):
    """Normalize a transcript to lowercase alphanumeric tokens."""
    text = (transcript or "").strip().lower()
    if not text:
        return ""
    normalized = re.sub(r"[^a-z0-9\s]", " ", text)
    return re.sub(r"\s+", " ", normalized).strip()


def matches_fuzzy_wake_token(token, allow_short=False, min_ratio=0.82):
    """Match near-miss Whisper spellings while avoiding casual-speech false triggers."""
    clean = re.sub(r"[^a-z]", "", (token or "").lower())
    if len(clean) >= 5:
        for target in _WAKE_FUZZY_LONG_TARGETS:
            if difflib.SequenceMatcher(None, clean, target).ratio() >= min_ratio:
                return True
    if allow_short and len(clean) >= 4:
        if difflib.SequenceMatcher(None, clean, "ellie").ratio() >= 0.85:
            return True
    return False


def is_wake_phrase(transcript, anchored=True):
    """Return True if transcript invokes Elysia/Alicia/Ellie.

    When anchored=True (Mode 1), the wake name must appear at the start of the
    utterance (optionally preceded by a greeting/filler like 'Ok' or 'Hey').
    """
    normalized = normalize_transcript(transcript)
    if not normalized:
        return False

    patterns = _ANCHORED_WAKE_PATTERNS if anchored else _UNANCHORED_WAKE_PATTERNS
    for pattern in patterns:
        if pattern.search(normalized):
            return True

    tokens = normalized.split()
    if not tokens:
        return False

    if anchored:
        if matches_fuzzy_wake_token(tokens[0], allow_short=True, min_ratio=0.82):
            return True
        if len(tokens) >= 2 and tokens[0] in _WAKE_LEAD_TOKENS:
            if matches_fuzzy_wake_token(tokens[1], allow_short=True, min_ratio=0.82):
                return True
        return False

    for idx, token in enumerate(tokens):
        allow_short = idx == 0 or (idx == 1 and tokens[0] in _WAKE_LEAD_TOKENS)
        if matches_fuzzy_wake_token(token, allow_short=allow_short, min_ratio=0.78):
            return True
    return False


def strip_wake_prefix(transcript):
    """Strip a leading wake phrase (e.g. 'Ok Alicia, ') and return the remainder."""
    raw = (transcript or "").strip()
    if not raw:
        return ""
    stripped = _WAKE_PREFIX_RE.sub("", raw, count=1).strip(" ,.:;!?-")
    if stripped != raw:
        return stripped

    parts = raw.split(maxsplit=2)
    if parts and matches_fuzzy_wake_token(parts[0], allow_short=True, min_ratio=0.80):
        return raw[len(parts[0]) :].strip(" ,.:;!?-")
    if len(parts) >= 2 and parts[0].lower().strip(",.:;!?") in _WAKE_LEAD_TOKENS:
        if matches_fuzzy_wake_token(parts[1], allow_short=True, min_ratio=0.80):
            return raw.split(None, 2)[2].strip(" ,.:;!?-") if len(parts) >= 3 else ""
    return raw


def parse_volume_number(raw_text):
    """Parse a 0-100 volume level from digits or Indonesian/English words."""
    text = (raw_text or "").strip().lower()
    if not text:
        return None
    text = re.sub(r"\b(?:persen|percent)\b", "", text)
    text = text.replace("%", " ")
    text = re.sub(r"[^a-z0-9\s]", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return None

    if text in ("seratus", "one hundred", "hundred", "full", "max", "maksimal"):
        return "100"

    digit_match = re.match(r"^(\d{1,3})$", text)
    if digit_match:
        return str(max(0, min(100, int(digit_match.group(1)))))

    if text in _VOL_UNITS:
        return str(_VOL_UNITS[text])

    for tens_phrase, tens_val in _VOL_TENS:
        if text == tens_phrase:
            return str(tens_val)
        if text.startswith(tens_phrase + " "):
            rem = text[len(tens_phrase) :].strip()
            if rem in _VOL_UNITS and 1 <= _VOL_UNITS[rem] <= 9:
                return str(max(0, min(100, tens_val + _VOL_UNITS[rem])))
    return None


def is_sleep_phrase(transcript):
    """Return True if transcript asks Elysia to return to standby."""
    normalized = normalize_transcript(transcript)
    if not normalized:
        return False
    return any(p.search(normalized) for p in _SLEEP_PHRASE_PATTERNS)


def is_wrong_song_phrase(transcript):
    """Return True if transcript says the currently playing track is wrong."""
    normalized = normalize_transcript(transcript)
    if not normalized:
        return False
    return any(p.search(normalized) for p in _WRONG_SONG_PATTERNS)


def extract_song_number(transcript, allow_bare=False):
    """Extract a 1-based song index (1..25) from spoken text, or None."""
    normalized = normalize_transcript(transcript)
    if not normalized:
        return None

    match = _NUMBER_CUE_DIGIT_RE.search(normalized)
    if match:
        val = int(match.group(1))
        if 1 <= val <= 25:
            return val

    if allow_bare:
        bare = _BARE_DIGIT_RE.match(normalized)
        if bare:
            val = int(bare.group(1))
            if 1 <= val <= 25:
                return val

    cue_present = any(
        cue in normalized
        for cue in ("nomor", "nomo", "nomer", "no ", "yang", "pilih", "number", "ke", "lagu", "track")
    )
    if cue_present or allow_bare:
        for phrase, val in _WORD_TO_NUM:
            if re.search(rf"\b{re.escape(phrase)}\b", normalized):
                return val
    return None


def parse_voice_music_command(command_text):
    """Parse a bilingual (ID/EN) music command after stripping the wake word."""
    cleaned = _POLITE_FILLER_RE.sub("", (command_text or "").strip()).strip(" ,.:;!?-")
    if not cleaned:
        return None

    norm = normalize_transcript(cleaned)
    if not norm:
        return None

    if is_wrong_song_phrase(cleaned):
        return ("wrong_song", "")
    if _LOOP_OFF_RE.match(norm):
        return ("loop", "off")
    if _PAUSE_CMD_RE.match(norm):
        return ("pause", "")
    if _SKIP_CMD_RE.match(norm):
        return ("skip", "")
    if _RESUME_CMD_RE.match(norm):
        return ("resume", "")
    if _RADIO_OFF_RE.match(norm):
        return ("radio", "off")
    if _RADIO_ON_RE.match(norm):
        return ("radio", "on")
    if _STOP_CMD_RE.match(norm):
        return ("stop", "")
    if _LOOP_QUEUE_RE.match(norm):
        return ("loop", "queue")
    if _LOOP_TRACK_RE.match(norm):
        return ("loop", "track")
    if _LOOP_CYCLE_RE.match(norm):
        return ("loop", "")
    if _MUTE_CMD_RE.match(norm):
        return ("volume", "0")
    if _VOL_UP_RE.match(norm):
        return ("volume_up", "")
    if _VOL_DOWN_RE.match(norm):
        return ("volume_down", "")

    vol_match = _VOL_LEVEL_RE.match(norm)
    if vol_match:
        parsed_vol = parse_volume_number(vol_match.group(1))
        if parsed_vol is not None:
            return ("volume", parsed_vol)

    if _SHUFFLE_CMD_RE.match(norm):
        return ("shuffle", "")
    if _CLEAR_CMD_RE.match(norm):
        return ("clear", "")
    if _QUEUE_CMD_RE.match(norm):
        return ("queue", "")
    if _NP_CMD_RE.match(norm):
        return ("np", "")
    if _LEAVE_CMD_RE.match(norm):
        return ("leave", "")

    search_match = _SEARCH_CMD_RE.match(cleaned)
    if search_match:
        query = search_match.group(1).strip(" ,.:;!?-")
        if query:
            return ("search", query)

    play_match = _PLAY_CMD_RE.match(cleaned)
    if play_match:
        query = play_match.group(1).strip(" ,.:;!?-")
        if query:
            return ("play", query)

    return None
