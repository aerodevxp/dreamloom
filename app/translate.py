"""Sentence translation for the reading overlay.

The engine is local: Meta's NLLB-200 distilled 600M, quantised to int8 and run on CPU through
CTranslate2. It is *not* the chat model, it never calls the chat endpoint, and it is never
invoked while a reply is being generated — a translation happens only when the reader clicks a
sentence, and the result is cached in the account database so the same sentence is never paid
for twice.

Two things make the click feel instant:

  * The language check is cheap. A script scan settles Cyrillic, Arabic, CJK and the rest
    without a model; only Latin-script and Cyrillic prose needs the detector, and that is a
    small n-gram classifier rather than the translation model.
  * The translator is loaded once, lazily, on the first real translation. Sentences too short
    or too ambiguous to name a language are skipped instead of guessed at — a one-word line
    like "Okay." is not worth a wrong label or a wrong translation.
"""

import hashlib
import logging
import os
import re
import threading

log = logging.getLogger("uvicorn.error")

MODEL_DIR = os.environ.get(
    "NLLB_MODEL_DIR", "/data/models/nllb-200-distilled-600M-ct2-int8"
)

# iso-639-1 -> the language tag NLLB uses. Only languages the detector can name and the model
# can translate are listed; anything else reads as "not a language I can work with". Each tag
# is checked against the model's own vocabulary before use, so a stale entry here fails as a
# clean refusal rather than as garbage output.
NLLB = {
    "af": "afr_Latn", "ar": "arb_Arab", "az": "azj_Latn", "be": "bel_Cyrl",
    "bg": "bul_Cyrl", "bn": "ben_Beng", "bs": "bos_Latn", "ca": "cat_Latn",
    "cs": "ces_Latn", "cy": "cym_Latn", "da": "dan_Latn", "de": "deu_Latn",
    "el": "ell_Grek", "en": "eng_Latn", "es": "spa_Latn", "et": "est_Latn",
    "eu": "eus_Latn", "fa": "pes_Arab", "fi": "fin_Latn", "fr": "fra_Latn",
    "ga": "gle_Latn", "gl": "glg_Latn", "he": "heb_Hebr", "hi": "hin_Deva",
    "hr": "hrv_Latn", "hu": "hun_Latn", "hy": "hye_Armn", "id": "ind_Latn",
    "is": "isl_Latn", "it": "ita_Latn", "ja": "jpn_Jpan", "ka": "kat_Geor",
    "kk": "kaz_Cyrl", "ko": "kor_Hang", "lt": "lit_Latn", "lv": "lvs_Latn",
    "mk": "mkd_Cyrl", "mn": "khk_Cyrl", "ms": "zsm_Latn", "nb": "nob_Latn",
    "nl": "nld_Latn", "nn": "nno_Latn", "pl": "pol_Latn", "pt": "por_Latn",
    "ro": "ron_Latn", "ru": "rus_Cyrl", "sk": "slk_Latn", "sl": "slv_Latn",
    "sq": "als_Latn", "sr": "srp_Cyrl", "sv": "swe_Latn", "sw": "swh_Latn",
    "ta": "tam_Taml", "te": "tel_Telu", "th": "tha_Thai", "tl": "tgl_Latn",
    "tr": "tur_Latn", "uk": "ukr_Cyrl", "ur": "urd_Arab", "uz": "uzn_Latn",
    "vi": "vie_Latn", "zh": "zho_Hans",
}

LANG_NAME = {
    "af": "Afrikaans", "ar": "Arabic", "az": "Azerbaijani", "be": "Belarusian",
    "bg": "Bulgarian", "bn": "Bengali", "bs": "Bosnian", "ca": "Catalan",
    "cs": "Czech", "cy": "Welsh", "da": "Danish", "de": "German",
    "el": "Greek", "en": "English", "es": "Spanish", "et": "Estonian",
    "eu": "Basque", "fa": "Persian", "fi": "Finnish", "fr": "French",
    "ga": "Irish", "gl": "Galician", "he": "Hebrew", "hi": "Hindi",
    "hr": "Croatian", "hu": "Hungarian", "hy": "Armenian", "id": "Indonesian",
    "is": "Icelandic", "it": "Italian", "ja": "Japanese", "ka": "Georgian",
    "kk": "Kazakh", "ko": "Korean", "lt": "Lithuanian", "lv": "Latvian",
    "mk": "Macedonian", "mn": "Mongolian", "ms": "Malay", "nb": "Norwegian",
    "nl": "Dutch", "nn": "Norwegian", "pl": "Polish", "pt": "Portuguese",
    "ro": "Romanian", "ru": "Russian", "sk": "Slovak", "sl": "Slovene",
    "sq": "Albanian", "sr": "Serbian", "sv": "Swedish", "sw": "Swahili",
    "ta": "Tamil", "te": "Telugu", "th": "Thai", "tl": "Tagalog",
    "tr": "Turkish", "uk": "Ukrainian", "ur": "Urdu", "uz": "Uzbek",
    "vi": "Vietnamese", "zh": "Chinese",
}

# Language families handed to the n-gram detector. Anything outside these is either settled by
# its script alone (CJK, Greek, Hebrew, Thai, Indic, Georgian, Armenian) or not supported.
LATIN_GROUP = (
    "af", "az", "bs", "ca", "cs", "cy", "da", "de", "en", "es", "et", "eu",
    "fi", "fr", "ga", "gl", "hr", "hu", "id", "is", "it", "lt", "lv", "ms",
    "nb", "nl", "nn", "pl", "pt", "ro", "sk", "sl", "sq", "sv", "sw", "tl",
    "tr", "uz", "vi",
)
CYRILLIC_GROUP = ("be", "bg", "kk", "mk", "mn", "ru", "sr", "uk")
ARABIC_GROUP = ("ar", "fa", "ur")

# Script by codepoint. The order matters: kana and hangul are checked before the CJK block, so
# a Japanese sentence is not mistaken for Chinese because it happens to be kanji-heavy.
_RANGES = (
    ("cyrillic", 0x0400, 0x052F),
    ("arabic", 0x0600, 0x06FF),
    ("arabic", 0x0750, 0x077F),
    ("hebrew", 0x0590, 0x05FF),
    ("greek", 0x0370, 0x03FF),
    ("japanese", 0x3040, 0x30FF),
    ("korean", 0xAC00, 0xD7AF),
    ("korean", 0x1100, 0x11FF),
    ("korean", 0x3130, 0x318F),
    ("chinese", 0x4E00, 0x9FFF),
    ("chinese", 0x3400, 0x4DBF),
    ("thai", 0x0E00, 0x0E7F),
    ("devanagari", 0x0900, 0x097F),
    ("bengali", 0x0980, 0x09FF),
    ("tamil", 0x0B80, 0x0BFF),
    ("telugu", 0x0C00, 0x0C7F),
    ("georgian", 0x10A0, 0x10FF),
    ("armenian", 0x0530, 0x058F),
)

# Scripts that settle the language outright, without a detector run at all.
SCRIPT_LANG = {
    "japanese": "ja", "korean": "ko", "chinese": "zh", "greek": "el",
    "hebrew": "he", "thai": "th", "devanagari": "hi", "bengali": "bn",
    "tamil": "ta", "telugu": "te", "georgian": "ka", "armenian": "hy",
}

# A detected language has to be named with at least this much confidence. Below it the sentence
# is treated as unreadable rather than guessed at: a two-word line mislabelled as Tagalog and
# then "translated" into English says something the original never did.
MIN_SCORE = 0.30
# Latin-script sentences shorter than this are skipped outright — the detector needs a few
# words of n-grams to be worth listening to.
MIN_LATIN_LETTERS = 8

_NUMBER = re.compile(r"\d")

_detectors = {}


def _detector(group):
    """A lingua detector limited to one language family. Built once per family.

    Only a *successful* build is cached. A missing or broken `lingua` install fails the build
    once; caching that failure turned a transient import error into a detector that stayed
    broken for the rest of the process's life, long after the package was installed and the
    model was ready. A failed attempt returns None and is tried again on the next sentence.
    """
    if group in _detectors:
        return _detectors[group]
    codes = {"latin": LATIN_GROUP, "cyrillic": CYRILLIC_GROUP,
             "arabic": ARABIC_GROUP}.get(group) or ()
    built = None
    try:
        from lingua import Language, LanguageDetectorBuilder
        by_iso = {}
        for lang in Language.all():
            iso1 = lang.iso_code_639_1
            if iso1:
                by_iso.setdefault(iso1.name.lower(), lang)
        langs = [by_iso[code] for code in codes if code in by_iso]
        if langs:
            built = LanguageDetectorBuilder.from_languages(*langs).build()
    except Exception:
        log.exception("could not build the %s language detector", group)
        built = None
    if built is not None:
        _detectors[group] = built
    return built


def _script_of(text):
    """The dominant script of `text`, and how many letters were counted."""
    counts = {}
    letters = 0
    for ch in text:
        if not ch.isalpha():
            continue
        letters += 1
        code = ord(ch)
        script = "latin"
        for name, low, high in _RANGES:
            if low <= code <= high:
                script = name
                break
        counts[script] = counts.get(script, 0) + 1
    if not counts:
        return "", 0
    # Any kana at all makes it Japanese; any hangul makes it Korean. Both are diagnostic in a
    # way kanji alone is not.
    if counts.get("japanese"):
        return "japanese", letters
    if counts.get("korean"):
        return "korean", letters
    script = max(counts, key=counts.get)
    return script, letters


def detect(text):
    """The language of one sentence as (iso-639-1 code, confidence), or ("", 0.0)."""
    clean = " ".join(str(text or "").split())
    if not clean:
        return "", 0.0
    script, letters = _script_of(clean)
    if not script:
        return "", 0.0
    code = SCRIPT_LANG.get(script)
    if code:
        if letters < 2 or code not in NLLB:
            return "", 0.0
        return code, 1.0
    group = {"cyrillic": "cyrillic", "arabic": "arabic", "latin": "latin"}.get(script)
    if not group or letters < 2:
        return "", 0.0
    if group == "latin" and letters < MIN_LATIN_LETTERS:
        return "", 0.0
    det = _detector(group)
    if det is None:
        return "", 0.0
    try:
        found = det.compute_language_confidence_values(clean)
    except Exception:
        log.exception("language detection failed")
        return "", 0.0
    if not found:
        return "", 0.0
    best = found[0]
    iso1 = best.language.iso_code_639_1
    code = iso1.name.lower() if iso1 else ""
    score = float(best.value or 0.0)
    if code not in NLLB or score < MIN_SCORE:
        return "", 0.0
    return code, score


# --------------------------------------------------------------------------- the model

_LOAD_LOCK = threading.Lock()
_TRANSLATE_LOCK = threading.Lock()
_state = {"translator": None, "sp": None, "vocab": None, "tried": False}


def ready():
    """Whether the model files are on disk. Cheap enough to call per request."""
    need = ("model.bin", "sentencepiece.bpe.model", "shared_vocabulary.txt")
    return all(os.path.isfile(os.path.join(MODEL_DIR, name)) for name in need)


def _load():
    """Load the translator once. Returns (translator, sentencepiece processor) or (None, None)."""
    if _state["translator"] is not None:
        return _state["translator"], _state["sp"]
    with _LOAD_LOCK:
        if _state["translator"] is not None:
            return _state["translator"], _state["sp"]
        if not ready():
            if not _state["tried"]:
                log.info("translation model not found at %s — click-to-translate is off",
                         MODEL_DIR)
                _state["tried"] = True
            return None, None
        try:
            import ctranslate2
            import sentencepiece as spm
            sp = spm.SentencePieceProcessor(
                model_file=os.path.join(MODEL_DIR, "sentencepiece.bpe.model")
            )
            translator = ctranslate2.Translator(MODEL_DIR, device="cpu", compute_type="int8")
            vocab = set()
            vocab_path = os.path.join(MODEL_DIR, "shared_vocabulary.txt")
            if os.path.isfile(vocab_path):
                with open(vocab_path, encoding="utf-8") as handle:
                    vocab = {line.strip() for line in handle if line.strip()}
        except Exception:
            log.exception("could not load the translation model from %s", MODEL_DIR)
            _state["tried"] = True
            return None, None
        _state["translator"] = translator
        _state["sp"] = sp
        _state["vocab"] = vocab
        _state["tried"] = True
        log.info("translation model ready at %s", MODEL_DIR)
        return translator, sp


def _tag(code):
    """The NLLB tag for one iso code, confirmed against the model's own vocabulary."""
    tag = NLLB.get((code or "").lower())
    if not tag:
        return ""
    vocab = _state.get("vocab")
    if vocab and tag not in vocab:
        return ""
    return tag


def _run(text, source, target):
    """One translation, straight from the model. Returns '' when it cannot be done."""
    translator, sp = _load()
    if translator is None or sp is None:
        return ""
    src_tag, tgt_tag = _tag(source), _tag(target)
    if not src_tag or not tgt_tag or src_tag == tgt_tag:
        return ""
    pieces = sp.encode(text, out_type=str)
    if not pieces:
        return ""
    # The source sentence END token is required. The model's config leaves `add_source_eos` off,
    # and without that final `</s>` the decoder is unconditioned: it loops one word for the
    # whole decoding budget instead of translating.
    payload = [src_tag] + pieces + ["</s>"]
    with _TRANSLATE_LOCK:
        try:
            result = translator.translate_batch(
                [payload],
                target_prefix=[[tgt_tag]],
                beam_size=2,
                max_decoding_length=200,
            )
            hypothesis = result[0].hypotheses[0]
        except Exception:
            log.exception("translation failed (%s -> %s)", source, target)
            return ""
    # The target tag is echoed back as the first hypothesis token; it is part of the prefix,
    # not part of the sentence.
    if hypothesis and hypothesis[0] == tgt_tag:
        hypothesis = hypothesis[1:]
    return sp.decode(hypothesis).strip()


# --------------------------------------------------------------------------- the cache

def _key(source, target, text):
    return hashlib.sha1(f"{source}\x1f{target}\x1f{text}".encode("utf-8")).hexdigest()


def _cached(key):
    try:
        from . import db
        with db.session() as conn:
            row = conn.execute(
                "SELECT body FROM translation WHERE key = ?", (key,)
            ).fetchone()
    except Exception:
        return ""
    return (dict(row).get("body") if row else "") or ""


def _remember(key, source, target, body):
    try:
        from . import db
        with db.session() as conn:
            conn.execute(
                "INSERT INTO translation (key, source_lang, target_lang, body) "
                "VALUES (?, ?, ?, ?) ON CONFLICT(key) DO UPDATE SET body = excluded.body",
                (key, source, target, body),
            )
    except Exception:
        log.exception("could not cache a translation")


def translate(text, source, target):
    """A sentence in `target`, from the cache or the model. Empty string when unavailable."""
    clean = " ".join(str(text or "").split())
    source = (source or "").lower()[:2]
    target = (target or "").lower()[:2]
    if not clean or not source or not target or source == target:
        return ""
    key = _key(source, target, clean)
    hit = _cached(key)
    if hit:
        return hit
    out = _run(clean, source, target)
    if out:
        _remember(key, source, target, out)
    return out


def name(code):
    return LANG_NAME.get((code or "").lower(), (code or "").upper())


# --------------------------------------------------------------------------- settings

def code_for(token):
    """An iso code from a code or a plain language name ('en', 'English', 'français' no).

    The settings box is for a person, not a locale table, so it takes what they would type:
    a two-letter code in any case, or the English name of a language. Anything it cannot
    place is ignored rather than guessed at.
    """
    text = " ".join(str(token or "").split())
    if not text:
        return ""
    low = text.lower()
    if low in NLLB:
        return low
    for code, label in LANG_NAME.items():
        if low == label.lower():
            return code
    return ""


def preferences():
    """(known codes, target code) from the signed-in account's settings.

    `known` is what the reader says they can read — a sentence in one of those is left
    alone. `target` is where everything else is translated to; blank means the first known
    language, which is almost always the one they read anyway.
    """
    try:
        from . import settings
        raw = settings.value("TRANSLATE_LANGS") or ""
        want = settings.value("TRANSLATE_TARGET") or ""
    except Exception:
        raw, want = "en", ""
    known = []
    for token in re.split(r"[,;/|]+", raw):
        code = code_for(token)
        if code and code not in known:
            known.append(code)
    target = code_for(want) or (known[0] if known else "")
    if target and target not in known:
        known.append(target)
    return known, target


# --------------------------------------------------------------------------- fetching

_HF_REPO = "JustFrederik/nllb-200-distilled-600M-ct2-int8"
_HF_FILES = ("config.json", "model.bin", "shared_vocabulary.txt", "sentencepiece.bpe.model")


def fetch(callback=None):
    """Download the model into `MODEL_DIR`. Returns the directory, or '' on failure.

    Not run at boot: the model is ~600 MB and a machine that never clicks a sentence should
    not pay for it. `python -m app.translate --fetch` runs it by hand, and a partial or
    interrupted run is resumed because a file is only renamed into place once complete.
    """
    import urllib.request
    os.makedirs(MODEL_DIR, exist_ok=True)
    base = f"https://huggingface.co/{_HF_REPO}/resolve/main/"
    for filename in _HF_FILES:
        path = os.path.join(MODEL_DIR, filename)
        request = urllib.request.Request(base + filename, headers={"User-Agent": "dreamloom"})
        with urllib.request.urlopen(request, timeout=120) as response:
            expected = int(response.headers.get("Content-Length") or 0)
            if os.path.isfile(path) and expected and os.path.getsize(path) == expected:
                if callback:
                    callback(f"have {filename}")
                continue
            temp = path + ".part"
            got = 0
            with open(temp, "wb") as out:
                while True:
                    block = response.read(1024 * 256)
                    if not block:
                        break
                    out.write(block)
                    got += len(block)
            os.replace(temp, path)
            if callback:
                callback(f"fetched {filename} ({got} bytes)")
    return MODEL_DIR if ready() else ""


if __name__ == "__main__":
    import sys
    logging.basicConfig(level=logging.INFO)
    if "--fetch" in sys.argv:
        where = fetch(callback=print)
        print("model ready at", where or "(failed)")
    else:
        print("usage: python -m app.translate --fetch")

