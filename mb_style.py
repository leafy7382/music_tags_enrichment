"""MusicBrainz style, capitalization, and track-title linting engine.

Solves the common MusicBrainz "Guess Case" capitalization blockers — especially for
classical works, multi-language titles, opus/catalog designations, keys, and tempo
markings — deterministically offline before any data touches MusicBrainz.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import asdict, dataclass, field
from typing import Any

# MusicBrainz English Title Case minor words (kept lowercase unless first/last or after break)
MB_ENGLISH_MINOR_WORDS: frozenset[str] = frozenset({
    "a", "an", "the",
    "and", "but", "or", "nor", "for", "so", "yet",
    "as", "at", "by", "in", "of", "on", "to", "up",
    "per", "via", "vs", "vs.", "v.",
})

# Standard classical catalog prefixes and their canonical MusicBrainz casing
CATALOG_PREFIX_CANONICAL: dict[str, str] = {
    "bwv": "BWV",
    "kv": "KV",
    "k.": "K.",
    "hob.": "Hob.",
    "hob": "Hob.",
    "rv": "RV",
    "woo": "WoO",
    "hwv": "HWV",
    "twv": "TWV",
    "wq": "Wq",
    "wq.": "Wq.",
    "sz.": "Sz.",
    "sz": "Sz.",
    "swv": "SWV",
    "buxwv": "BuxWV",
    "mwv": "MWV",
    "fp": "FP",
    "wwv": "WWV",
    "trv": "TrV",
    "jw": "JW",
    "anh.": "Anh.",
    "anh": "Anh.",
    "posth.": "posth.",
    "op.": "op.",
    "no.": "no.",
    "nos.": "nos.",
    "nr.": "Nr.",
    "bd.": "Bd.",
}

# Common Italian/French/German/Latin classical tempo & character words that MB's
# pop/rock "Guess Case" wrongly Title-Cases (they should stay lowercase mid-phrase
# in sentence-cased tempo descriptions like "Allegro ma non troppo").
CLASSICAL_TEMPO_LOWER_WORDS: frozenset[str] = frozenset({
    # Italian connectors & modifiers
    "ma", "non", "troppo", "tanto", "breve", "e", "ed", "con", "molto", "poco", "più", "piu",
    "meno", "assai", "quasi", "senza", "sempre", "subito", "alla", "al", "all'",
    "del", "della", "delle", "degli", "dei", "di", "da", "dal", "dalla", "in",
    "un", "una", "il", "la", "le", "lo", "gli", "i", "per", "nel", "nella",
    "sul", "sulla", "tra", "fra", "su", "col", "colla",
    # Italian tempo/expression terms when NOT first word of movement
    "brio", "fuoco", "moto", "spirito", "espressione", "espressivo", "grazia",
    "grazioso", "cantabile", "sostenuto", "vivace", "vivo", "giusto", "moderato",
    "maestoso", "appassionato", "agitato", "risoluto", "tranquillo", "dolce",
    "espressiva", "giocoso", "scherzando", "affettuoso", "mesto", "lugubre",
    "funebre", "pesante", "leggiero", "leggero", "brillante", "elegante",
    "energico", "feroce", "furioso", "grandioso", "impetuoso", "largamente",
    "lusingando", "marcato", "misterioso", "morendo", "nobile", "patetico",
    "piacevole", "religioso", "semplice", "serioso", "soave", "solenne",
    "tempestoso", "teneramente", "vigoroso", "attacca", "variazioni", "tema",
    "allegro", "allegretto", "adagio", "adagietto", "andante", "andantino",
    "largo", "larghetto", "lento", "presto", "prestissimo", "grave", "tempo",
    "scherzo", "menuetto", "minuetto", "finale", "rondo", "rondò", "coda",
    "trio", "marcia", "danza", "corrente", "sarabanda", "giga", "alemanda",
    "preludio", "fuga", "aria", "recitativo", "coro", "sinfonia", "ouverture",
    # French connectors & tempo modifiers
    "très", "tres", "assez", "plus", "moins", "peu", "bien", "avec", "sans",
    "et", "ou", "de", "du", "des", "au", "aux", "en", "sur", "pour", "par",
    "lent", "lente", "lentement", "vif", "vive", "animé", "anime", "modéré",
    "modere", "modérément", "doux", "douce", "doucement", "calme", "expressif",
    "gracieux", "léger", "leger", "légèrement", "majestueux", "mouvement",
    "presque", "rapide", "retenu", "tendre", "tranquille", "triste",
    # German connectors & tempo modifiers (adjectives/adverbs stay lowercase)
    "sehr", "ziemlich", "etwas", "nicht", "zu", "und", "mit", "ohne", "aber",
    "doch", "noch", "nur", "im", "in", "am", "an", "auf", "aus", "bei", "durch",
    "für", "fur", "nach", "über", "uber", "um", "unter", "von", "vor", "wie",
    "langsam", "schnell", "lebhaft", "mäßig", "massig", "bewegt", "ruhig",
    "rasch", "feurig", "innig", "kräftig", "kraftig", "leicht", "munter",
    "sanft", "schleppend", "schwer", "stürmisch", "traumend", "träumend",
    "traurig", "zart", "gehalten", "getragen", "fließend", "fliessend",
    "ausdrucksvoll", "gemächlich", "gemachlich", "leidenschaftlich",
    "geschwind", "heiter", "ernst", "feierlich", "breit", "frisch",
})

# Opening classical tempo words that strongly indicate a sentence-cased tempo clause
CLASSICAL_TEMPO_STARTERS: frozenset[str] = frozenset({
    "allegro", "allegretto", "adagio", "adagietto", "andante", "andantino",
    "largo", "larghetto", "lento", "presto", "prestissimo", "grave", "vivace",
    "vivo", "moderato", "maestoso", "molto", "poco", "quasi", "tempo",
    "scherzo", "menuetto", "minuetto", "finale", "rondo", "rondò", "marcia",
    "sehr", "langsam", "schnell", "lebhaft", "mäßig", "ruhig", "rasch",
    "bewegt", "ziemlich", "etwas", "nicht", "feierlich", "kräftig", "zart",
    "très", "lent", "vif", "animé", "modéré", "assez", "calme", "doux",
    "presque", "plus", "moins", "avec", "sans",
})

# Well-known acronyms & Roman numerals to preserve in uppercase
_ROMAN_NUMERAL_RE = re.compile(
    r"^(?=[IVXLCDM]+$)(?:M{0,3})(?:CM|CD|D?C{0,3})(?:XC|XL|L?X{0,3})(?:IX|IV|V?I{0,3})$"
)
_ROMAN_PREFIX_RE = re.compile(r"^([IVX]{1,5})(\.)(\s+)(.*)$")
_ARABIC_PREFIX_RE = re.compile(r"^(\d{1,3}|No\.\s*\d{1,3}|Nr\.\s*\d{1,3})(\.?)(\s+)(.*)$", re.I)

# Musical key patterns: "in C Minor", "in E-Flat Major", "in B flat minor", "in F# Minor", "in B♭ Major"
_KEY_RE = re.compile(
    r"\b(in)\s+([A-G](?:[\s-](?:flat|sharp)|[♯♭#b])?)\s+(major|minor)\b",
    re.IGNORECASE,
)
# Opus / No. patterns
_OPUS_RE = re.compile(r"\b(op)\.?\s*(\d+[a-z]?)\b", re.IGNORECASE)
_NO_RE = re.compile(r"\b(no)\.?\s*(\d+[a-z]?)\b", re.IGNORECASE)
_NOS_RE = re.compile(r"\b(nos)\.?\s*(\d+)\b", re.IGNORECASE)
_OP_POSTH_RE = re.compile(r"\bop\.?\s*posth\.?", re.IGNORECASE)

# Suspicious Guess-Case mangling detector (e.g. "Allegro Ma Non Troppo")
_MANGLED_TEMPO_RE = re.compile(
    r"\b(?:Allegro|Adagio|Andante|Largo|Lento|Presto|Vivace|Moderato|Sehr|Très)\s+"
    r"(?:Ma|Non|Con|Molto|Poco|E|Più|Meno|Assai|Quasi|Senza|Alla|Langsam|Schnell|Lebhaft|Bewegt|Ruhig|Très|Lent|Modéré)\b"
)

# Common uppercase acronyms that should stay uppercase
_PRESERVE_UPPER: frozenset[str] = frozenset({
    "BWV", "KV", "RV", "HWV", "TWV", "SWV", "MWV", "WWV", "FP", "JW",
    "CD", "LP", "EP", "DJ", "MC", "UK", "US", "USA", "NYC", "BBC", "TV", "FM", "AM",
    "SACD", "DSD", "FLAC", "II", "III", "IV", "VI", "VII", "VIII", "IX", "XI", "XII",
    "XIII", "XIV", "XV", "XVI", "XVII", "XVIII", "XIX", "XX", "XXI",
})


@dataclass
class LintIssue:
    code: str
    severity: str  # "blocker" | "warn" | "info"
    message: str


@dataclass
class FormattedTitleResult:
    original: str
    formatted: str
    changed: bool
    mode: str
    issues: list[LintIssue] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "original": self.original,
            "formatted": self.formatted,
            "changed": self.changed,
            "mode": self.mode,
            "issues": [asdict(i) for i in self.issues],
        }


def _is_all_caps(text: str) -> bool:
    letters = [ch for ch in text if ch.isalpha()]
    if len(letters) < 4:
        return False
    upper = sum(1 for ch in letters if ch.isupper())
    return (upper / len(letters)) >= 0.85


def _cap_first(word: str) -> str:
    if not word:
        return word
    # Preserve leading punctuation like (, [, ", '
    i = 0
    while i < len(word) and not word[i].isalnum():
        i += 1
    if i >= len(word):
        return word
    return word[:i] + word[i].upper() + word[i + 1 :]


def _clean_whitespace_and_unicode(text: str) -> str:
    out = unicodedata.normalize("NFC", text or "")
    for ch in ("\xa0", "\u3000", "\r", "\n", "\t"):
        out = out.replace(ch, " ")
    out = re.sub(r"\s+", " ", out).strip()
    out = re.sub(r"\(\(([^()]+)\)\)", r"(\1)", out)
    out = re.sub(r"\s+([,;:!?])", r"\1", out)
    out = re.sub(r"\(\s+", "(", out)
    out = re.sub(r"\s+\)", ")", out)
    return out


def _normalize_key_str(tonic: str) -> str:
    """Normalize key tonic like 'e-flat' or 'B flat' -> 'E-flat' / 'B-flat', 'f#' -> 'F#', 'c' -> 'C'."""
    m_acc = re.match(r"^([A-G])[\s-](flat|sharp)$", tonic.strip(), re.I)
    if m_acc:
        return f"{m_acc.group(1).upper()}-{m_acc.group(2).lower()}"
    if len(tonic) >= 2:
        return tonic[0].upper() + tonic[1:].lower()
    return tonic.upper()


def _fix_classical_tokens(text: str, *, sentence_start: bool = True) -> str:
    """Apply deterministic MusicBrainz Classical Style Guidelines for keys, opus, and catalogs."""
    out = text

    # Normalize keys: "in C Minor" -> "in C minor", "in E-Flat Major" -> "in E-flat major"
    def _key_sub(m: re.Match[str]) -> str:
        prep = "In" if (sentence_start and m.start() == 0) else "in"
        tonic = _normalize_key_str(m.group(2))
        mode = m.group(3).lower()
        return f"{prep} {tonic} {mode}"

    out = _KEY_RE.sub(_key_sub, out)

    # Normalize "op. posth."
    out = _OP_POSTH_RE.sub("op. posth.", out)

    # Normalize "Op. 67" -> "op. 67" (except right at start or right after ": ")
    def _op_sub(m: re.Match[str]) -> str:
        before = out[: m.start()].rstrip()
        if m.start() == 0 or before.endswith(":"):
            return f"Op. {m.group(2)}"
        return f"op. {m.group(2)}"

    out = _OPUS_RE.sub(_op_sub, out)

    def _no_sub(m: re.Match[str]) -> str:
        before = out[: m.start()].rstrip()
        if m.start() == 0 or before.endswith(":"):
            return f"No. {m.group(2)}"
        return f"no. {m.group(2)}"

    out = _NO_RE.sub(_no_sub, out)

    def _nos_sub(m: re.Match[str]) -> str:
        before = out[: m.start()].rstrip()
        if m.start() == 0 or before.endswith(":"):
            return f"Nos. {m.group(2)}"
        return f"nos. {m.group(2)}"

    out = _NOS_RE.sub(_nos_sub, out)

    # Normalize standard catalog prefixes (BWV, Hob., K., KV, RV, WoO, HWV, TWV, Sz., etc.)
    def _cat_token(m: re.Match[str]) -> str:
        raw = m.group(1)
        low = raw.lower()
        if low in CATALOG_PREFIX_CANONICAL:
            # Don't accidentally turn normal words; require following digit/roman
            return CATALOG_PREFIX_CANONICAL[low] + m.group(2)
        return m.group(0)

    out = re.sub(
        r"\b(bwv|kv|k\.|hob\.?|rv|woo|hwv|twv|wq\.?|sz\.?|swv|buxwv|mwv|fp|wwv|trv|jw|anh\.?)(\s+(?:\d|[IVX]+))",
        _cat_token,
        out,
        flags=re.IGNORECASE,
    )

    # Normalize Haydn Hoboken & similar Roman:Arabic catalog tokens (e.g. "Hob. Iii:38" -> "Hob. III:38")
    out = re.sub(
        r"\b(Hob\.)\s+([ivxlcdm]+)(:\s*\d+[a-z]?)",
        lambda m: f"{m.group(1)} {m.group(2).upper()}{m.group(3)}",
        out,
        flags=re.IGNORECASE,
    )

    # Normalize "- attacca" or "(attacca)"
    out = re.sub(r"\bAttacca\b", "attacca", out)
    return out


def _looks_like_tempo_clause(clause: str) -> bool:
    """Return True if `clause` (after optional Roman/Arabic movement number) starts with a tempo/expression phrase."""
    s = clause.strip()
    m = _ROMAN_PREFIX_RE.match(s)
    if m:
        s = m.group(4).strip()
    else:
        m2 = _ARABIC_PREFIX_RE.match(s)
        if m2:
            s = m2.group(4).strip()
    if not s:
        return False
    first = re.sub(r"^[^A-Za-zÀ-ÿ]+|[^A-Za-zÀ-ÿ]+$", "", s.split()[0]).lower()
    if first in CLASSICAL_TEMPO_STARTERS:
        return True
    # Also detect if majority of words are known Italian/French/German tempo words
    words = [re.sub(r"^[^A-Za-zÀ-ÿ]+|[^A-Za-zÀ-ÿ]+$", "", w).lower() for w in s.split()]
    words = [w for w in words if w]
    if len(words) >= 2:
        hits = sum(1 for w in words if w in CLASSICAL_TEMPO_LOWER_WORDS)
        if hits >= 2 and (hits / len(words)) >= 0.5:
            return True
    return False


def _format_tempo_sentence_case(clause: str, *, preserve_proper_caps: bool = True) -> str:
    """Format a classical movement / tempo marking in sentence case while preserving
    Roman/Arabic movement numbers, catalog codes, and proper nouns."""
    was_all_caps = _is_all_caps(clause)

    # Preserve leading Roman or Arabic movement prefix (e.g., "I. ", "IV. ", "1. ", "12. ")
    prefix = ""
    rest = clause.strip()
    m_rom = _ROMAN_PREFIX_RE.match(rest)
    if m_rom and _ROMAN_NUMERAL_RE.match(m_rom.group(1).upper()):
        prefix = f"{m_rom.group(1).upper()}. "
        rest = m_rom.group(4).strip()
    else:
        m_num = re.match(r"^(\d{1,3})\.(\s+)(.*)$", rest)
        if m_num:
            prefix = f"{m_num.group(1)}. "
            rest = m_num.group(3).strip()

    # Split on en-dash / em-dash / " - " / " / " / ". " so each tempo section starts capitalized
    # e.g., "Adagio – Allegro ma non troppo" or "Intermezzo. Adagio"
    parts = re.split(r"(\s+[–—\-/]\s+|\s*:\s*|\.\s+)", rest)
    out_parts: list[str] = []
    for idx, part in enumerate(parts):
        if idx % 2 == 1:
            out_parts.append(part)
            continue
        tokens = part.split(" ")
        new_tokens: list[str] = []
        for t_idx, tok in enumerate(tokens):
            if not tok:
                continue
            lead = re.match(r"^([^A-Za-zÀ-ÿ0-9]*)", tok).group(1)
            trail = re.search(r"([^A-Za-zÀ-ÿ0-9]*)$", tok).group(1)
            core = tok[len(lead) : len(tok) - len(trail) if trail else len(tok)]
            if not core:
                new_tokens.append(tok)
                continue
            up = core.upper()
            low = core.lower()
            if up in _PRESERVE_UPPER or (len(core) <= 4 and _ROMAN_NUMERAL_RE.match(up) and core.isupper() and not was_all_caps):
                new_core = up
            elif t_idx == 0 or (lead and lead[-1] in ("(", "[")):
                new_core = core[0].upper() + core[1:].lower()
            elif low in CLASSICAL_TEMPO_LOWER_WORDS or low in MB_ENGLISH_MINOR_WORDS:
                new_core = low
            elif was_all_caps:
                new_core = low
            elif preserve_proper_caps and core[0].isupper() and not core.isupper():
                new_core = core
            else:
                new_core = low
            new_tokens.append(f"{lead}{new_core}{trail}")
        out_parts.append(" ".join(new_tokens))

    joined = prefix + "".join(out_parts)
    return _fix_classical_tokens(joined, sentence_start=True)


def format_english_title_case(text: str) -> str:
    """Format `text` using official MusicBrainz English Title Case rules."""
    cleaned = _clean_whitespace_and_unicode(text)
    if not cleaned:
        return ""
    was_all_caps = _is_all_caps(cleaned)
    # Split on whitespace while keeping structural separators
    tokens = cleaned.split(" ")
    out: list[str] = []
    force_cap_next = True

    for i, tok in enumerate(tokens):
        is_last = i == len(tokens) - 1
        # Standalone punctuation separator resets capitalization for next word
        if tok in ("-", "–", "—", "/", ":", ";", "|"):
            out.append(tok)
            force_cap_next = True
            continue

        lead = re.match(r"^([^A-Za-zÀ-ÿ0-9]*)", tok).group(1)
        trail = re.search(r"([^A-Za-zÀ-ÿ0-9]*)$", tok).group(1)
        core = tok[len(lead) : len(tok) - len(trail) if trail else len(tok)]

        if not core:
            out.append(tok)
            continue

        # Handle slash-joined or hyphenated sub-words cleanly
        if "/" in core and not core.startswith("http"):
            sub = "/".join(format_english_title_case(p) for p in core.split("/"))
            out.append(f"{lead}{sub}{trail}")
            force_cap_next = any(ch in trail for ch in (":", "?", "!", "–", "—"))
            continue

        must_cap = force_cap_next or is_last or any(ch in lead for ch in ("(", "[", '"', "“"))
        up = core.upper()
        low = core.lower()

        if up in _PRESERVE_UPPER:
            new_core = up
        elif not was_all_caps and core.isupper() and len(core) <= 5 and core.isalpha():
            # Preserve intentional short acronyms like "USA", "BBC", "NYC"
            new_core = core
        elif "-" in core:
            # Hyphenated words: capitalize both parts unless second part is minor word
            hparts = core.split("-")
            formatted_h = []
            for hi, hp in enumerate(hparts):
                hl = hp.lower()
                if hi == 0:
                    formatted_h.append(hp[0].upper() + hp[1:].lower() if hp else hp)
                elif hl in MB_ENGLISH_MINOR_WORDS and hi != len(hparts) - 1:
                    formatted_h.append(hl)
                else:
                    formatted_h.append(hp[0].upper() + hp[1:].lower() if hp else hp)
            new_core = "-".join(formatted_h)
        elif not must_cap and low in MB_ENGLISH_MINOR_WORDS:
            new_core = low
        else:
            # Preserve internal camelCase like McCartney, MacDonald if not all caps
            if not was_all_caps and any(c.isupper() for c in core[1:]) and any(c.islower() for c in core):
                new_core = core[0].upper() + core[1:]
            else:
                new_core = core[0].upper() + core[1:].lower()

        out.append(f"{lead}{new_core}{trail}")
        force_cap_next = any(ch in trail for ch in (":", "?", "!", ";"))

    return " ".join(out)


def format_sentence_case(text: str, *, preserve_proper_caps: bool = True) -> str:
    """Sentence case for Italian, French, Spanish, Czech, Polish, Russian, or German."""
    cleaned = _clean_whitespace_and_unicode(text)
    if not cleaned:
        return ""
    was_all_caps = _is_all_caps(cleaned)
    parts = re.split(r"(\s*:\s*|\s+[–—\-/]\s+)", cleaned)
    out_parts: list[str] = []

    for idx, part in enumerate(parts):
        if idx % 2 == 1:
            out_parts.append(part)
            continue
        tokens = part.split(" ")
        new_tokens: list[str] = []
        for t_idx, tok in enumerate(tokens):
            if not tok:
                continue
            lead = re.match(r"^([^A-Za-zÀ-ÿ0-9]*)", tok).group(1)
            trail = re.search(r"([^A-Za-zÀ-ÿ0-9]*)$", tok).group(1)
            core = tok[len(lead) : len(tok) - len(trail) if trail else len(tok)]
            if not core:
                new_tokens.append(tok)
                continue
            up = core.upper()
            if up in _PRESERVE_UPPER or (_ROMAN_NUMERAL_RE.match(up) and trail == "."):
                new_core = up
            elif t_idx == 0:
                new_core = core[0].upper() + core[1:].lower()
            elif was_all_caps:
                new_core = core.lower()
            elif preserve_proper_caps and core[0].isupper() and not core.isupper():
                new_core = core
            else:
                new_core = core.lower()
            new_tokens.append(f"{lead}{new_core}{trail}")
        out_parts.append(" ".join(new_tokens))

    return _fix_classical_tokens("".join(out_parts), sentence_start=True)


def _format_classical_segment(segment: str) -> str:
    """Format a single classical segment (either a work title or a movement/tempo clause)."""
    seg = segment.strip()
    if not seg:
        return ""
    if _looks_like_tempo_clause(seg):
        return _format_tempo_sentence_case(seg)

    m_rom = _ROMAN_PREFIX_RE.match(seg)
    if m_rom and _ROMAN_NUMERAL_RE.match(m_rom.group(1).upper()):
        rest = m_rom.group(4).strip()
        if _looks_like_tempo_clause(rest):
            return f"{m_rom.group(1).upper()}. {_format_tempo_sentence_case(rest)}"
        return f"{m_rom.group(1).upper()}. {_fix_classical_tokens(format_english_title_case(rest), sentence_start=True)}"

    m_num = re.match(r"^(\d{1,3})\.(\s+)(.*)$", seg)
    if m_num:
        rest = m_num.group(3).strip()
        if _looks_like_tempo_clause(rest) or re.search(r"\b(?:alla|adagio|allegro|andante|presto|largo|lento|vivace|finale|scherzo)\b", rest, re.I):
            return f"{m_num.group(1)}. {_format_tempo_sentence_case(rest)}"
        return f"{m_num.group(1)}. {_fix_classical_tokens(format_english_title_case(rest), sentence_start=True)}"

    return _fix_classical_tokens(format_english_title_case(seg), sentence_start=True)


def format_classical_csg(text: str) -> str:
    """Format a classical work or track title following MusicBrainz Classical Style Guidelines.

    Handles:
      - `Work Title: I. Allegro ma non troppo`
      - `Composer: Work Title - 1. Allegro ma non tanto`
      - Standalone movements (`II. Adagio sostenuto`)
      - Multi-level titles (`Work — Section: Movement`)
      - `op.`, `no.`, `in C minor` / `in B-flat minor`, catalog codes (`BWV`, `K.`, `Hob.`, `RV`, etc.)
      - ALL-CAPS repair without corrupting classical terminology
    """
    cleaned = _clean_whitespace_and_unicode(text)
    if not cleaned:
        return ""

    # First check for " - <movement number>" or " – <movement number>" split (common in DG/Philips rips)
    m_dash_mov = re.search(r"(\s+[–—\-]\s+)((?:[IVX]{1,5}|\d{1,3})\.\s+.*)$", cleaned)
    if m_dash_mov:
        left = cleaned[: m_dash_mov.start()]
        sep = m_dash_mov.group(1)
        right = m_dash_mov.group(2)
        return f"{format_classical_csg(left)}{sep}{_format_classical_segment(right)}"

    # If the title has a Work: Movement colon structure, format each side appropriately!
    if ": " in cleaned:
        work_part, mov_part = cleaned.split(": ", 1)
        return f"{_format_classical_segment(work_part)}: {format_classical_csg(mov_part)}"

    return _format_classical_segment(cleaned)


def lint_title(text: str, *, mode: str = "classical_csg") -> list[LintIssue]:
    """Detect MusicBrainz style/capitalization issues that commonly cause blockers or downvotes."""
    issues: list[LintIssue] = []
    if not text or not text.strip():
        issues.append(LintIssue("EMPTY_TITLE", "blocker", "Track title is empty."))
        return issues

    if _is_all_caps(text):
        issues.append(LintIssue("ALL_CAPS", "blocker", "ALL-CAPS title violates MusicBrainz capitalization guidelines."))

    if "  " in text or text != text.strip():
        issues.append(LintIssue("WHITESPACE", "warn", "Extra leading, trailing, or consecutive whitespace."))

    if "((" in text or "))" in text:
        issues.append(LintIssue("DOUBLE_PARENS", "warn", "Double parentheses found."))

    if text.count("(") != text.count(")") or text.count("[") != text.count("]"):
        issues.append(LintIssue("UNBALANCED_BRACKETS", "blocker", "Unbalanced parentheses or brackets."))

    if mode == "classical_csg":
        if re.search(r"(?<!^)(?<!:\s)\bOp\.\s*\d", text):
            issues.append(LintIssue("OPUS_CASING", "warn", 'Mid-title "Op." should be lowercase "op." per MB Classical Style Guidelines.'))
        if re.search(r"(?<!^)(?<!:\s)\bNo\.\s*\d", text):
            issues.append(LintIssue("NO_CASING", "warn", 'Mid-title "No." should be lowercase "no." per MB Classical Style Guidelines.'))
        if re.search(r"\b[Ii]n\s+[A-G](?:-(?:[Ff]lat|[Ss]harp)|[♯♭#b])?\s+(?:Major|Minor)\b", text):
            issues.append(LintIssue("KEY_CASING", "warn", 'Key mode "Major"/"Minor" should be lowercase ("in C minor").'))
        if _MANGLED_TEMPO_RE.search(text):
            issues.append(
                LintIssue(
                    "TEMPO_TITLE_CASED",
                    "warn",
                    "Tempo marking appears Title-Cased (like MB Guess Case); Italian/German/French tempi should be sentence-cased.",
                )
            )
    return issues


def format_title(text: str, mode: str = "classical_csg") -> FormattedTitleResult:
    """Format and lint a single title in one of:
    `classical_csg`, `english_title`, `sentence`, `german`, `preserve`.
    """
    orig = text or ""
    if mode == "preserve":
        formatted = orig
    elif mode == "classical_csg":
        formatted = format_classical_csg(orig)
    elif mode == "english_title":
        formatted = format_english_title_case(orig)
    elif mode == "sentence":
        formatted = format_sentence_case(orig, preserve_proper_caps=True)
    elif mode == "german":
        formatted = format_sentence_case(orig, preserve_proper_caps=True)
    else:
        raise ValueError(f"Unsupported formatting mode: {mode!r}")

    issues = lint_title(orig, mode=mode)
    return FormattedTitleResult(
        original=orig,
        formatted=formatted,
        changed=(formatted != orig),
        mode=mode,
        issues=issues,
    )


def format_tracklist(
    titles: list[str],
    *,
    mode: str = "classical_csg",
) -> list[FormattedTitleResult]:
    """Batch-format and lint a list of track/work titles."""
    return [format_title(t, mode=mode) for t in titles]
