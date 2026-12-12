"""Local lyric language discovery, without runtime dependencies."""
import json
import re
from pathlib import Path
_DATA = json.loads(Path(__file__).with_name("lyric_languages.json").read_text(encoding="utf-8"))
ALIASES, NAMES = _DATA["aliases"], _DATA["names"]

def language_code(suffix):
    return ALIASES.get(suffix.casefold().replace("_", "-"))

def tagged_language(suffix):
    """Recognize one code or exactly two distinct codes; region aliases win."""
    suffix = re.sub(r"[_.+-](?:bilingual|双语)$", "", suffix, flags=re.I)
    single = language_code(suffix)
    if single:
        return single
    for match in re.finditer(r"[_.+&-]", suffix):
        a = language_code(suffix[:match.start()])
        b = language_code(suffix[match.end():])
        if a and b and a != b:
            return "+".join(sorted((a, b)))
    return None

def declared_bilingual(path):
    """Optional explicit LRC language metadata; no language guessing."""
    try:
        raw = Path(path).read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return None
    for match in re.finditer(r"(?im)^\s*\[(?:la|lang|language)\s*:\s*([^\]]+)\]", raw):
        code = tagged_language(match.group(1).strip().replace(",", "+").replace(" ", ""))
        if code and "+" in code:
            return code
    return None


def bilingual_file(path):
    stem = Path(path).stem.casefold()
    for i, ch in enumerate(stem):
        if ch in "_.-":
            code = tagged_language(stem[i+1:])
            if code and "+" in code:
                return True
    return bool(declared_bilingual(path))


def language_name(code, english=False):
    if "+" in code:
        names = [NAMES[c][int(english)] for c in code.split("+")]
        return " ".join(names) + (" Bilingual" if english else " 双语")
    return NAMES[code][int(english)]

def show_language_selector(options):
    return len(options) >= 2 or any("+" in code for code in options)


def roller_pitch(height, rows=7, margin=8):
    """Every timestamp has the same center-to-center spacing."""
    return max(1.0, (height - 2 * margin) / rows)

def index_lyrics(paths):
    plain, tagged = {}, {}
    for path in sorted(set(paths), key=lambda p: (p.suffix.lower() != ".lrc", str(p).casefold(), str(p))):
        stem = path.stem.casefold()
        plain.setdefault(stem, []).append(path)
        # Try all separators: the audio basename itself can contain underscores.
        for i, char in enumerate(stem):
            if char not in "_.-": continue
            code = tagged_language(stem[i+1:])
            if code:
                tagged.setdefault((path.parent, stem[:i]), []).append((code, path))
    return plain, tagged

def local_lyrics(audio, index, parse, retain_single=False):
    plain, tagged = index
    stem = audio.stem.casefold()
    candidates = plain.get(stem, [])
    exact = sorted(candidates, key=lambda p: (p.parent != audio.parent, p.suffix.lower() != ".lrc"))
    options = {}
    for code, path in tagged.get((audio.parent, stem), []):
        if code not in options:
            lines = parse(path)
            if lines: options[code] = lines
    default = []
    for p in exact:
        lines = parse(p)
        if not lines:
            continue
        if not default:
            default = lines
        if p.parent == audio.parent:
            code = declared_bilingual(p)
            if code:
                options.setdefault(code, lines)
    if options:
        # Prefer Chinese then English, unless only another language exists.
        first = min(options, key=lambda c: ({"zh":0,"zh-hans":1,"zh-hant":2,"en":3}.get(c,4),c))
        if retain_single or show_language_selector(options): return options[first], options, first
        return default or options[first], {}, None
    return default, {}, None

def lyric_index(lyrics, position):
    lo, hi = 0, len(lyrics)
    while lo < hi:
        mid = (lo + hi) // 2
        if lyrics[mid][0] <= position:
            lo = mid + 1
        else:
            hi = mid
    return lo - 1
