"""Velia operator and music discovery index helpers.

Builds bilingual title keys from PRTS music rows and joins operator names by
stable Arknights character ID. Also exposes operator metadata for discovery
filters (profession, origin, race) so the UI can search all operators with
music and combine multiple facet filters.
"""
import json
import re
import time
import urllib.request
from pathlib import Path

BASE = Path(__file__).resolve().parent
CACHE = BASE / 'local' / 'preferences' / 'operator_music_characters.json'
GAME_DATA = 'https://raw.githubusercontent.com/Kengxxiao/ArknightsGameData/master/{lang}/gamedata/excel/character_table.json'

PROFESSION_LABELS = {
    'PIONEER': ('先锋', 'Vanguard'),
    'WARRIOR': ('近卫', 'Guard'),
    'TANK': ('重装', 'Defender'),
    'SNIPER': ('狙击', 'Sniper'),
    'CASTER': ('术师', 'Caster'),
    'MEDIC': ('医疗', 'Medic'),
    'SUPPORT': ('辅助', 'Supporter'),
    'SPECIAL': ('特种', 'Specialist'),
}

NATION_LABELS = {
    'laterano': '拉特兰', 'lateran': '拉特兰', 'kazimierz': '卡西米尔', 'victoria': '维多利亚',
    'columbia': '哥伦比亚', 'iberia': '伊比利亚', 'ursus': '乌萨斯', 'lungmen': '龙门',
    'yan': '炎', 'sargon': '萨尔贡', 'siesta': '汐斯塔', 'rim billiton': '雷姆必拓',
    'rimbilliton': '雷姆必拓', 'sami': '萨米', 'higashi': '东', 'bolivar': '玻利瓦尔',
    'aegir': '阿戈尔', 'minos': '米诺斯', 'leithania': '莱塔尼亚', 'syracuse': '叙拉古',
    'kjerag': '谢拉格', 'rhodes': '罗德岛', 'rhodes island': '罗德岛', 'gaul': '高卢',
    'durin': '杜林', 'kazdel': '卡兹戴尔', 'siracusa': '叙拉古', 'unknown': '未知',
}

RACE_LABELS = {
    'vouivre': '瓦伊凡', 'kuranta': '库兰塔', 'liberi': '黎博利', 'feline': '菲林',
    'perro': '佩洛', 'sarkaz': '萨卡兹', 'lupo': '鲁珀', 'vulpo': '沃尔珀', 'ursus': '乌萨斯',
    'draco': '德拉克', 'aslan': '阿斯兰', 'lung': '龙', 'sankta': '萨科塔',
    'cautus': '卡特斯', 'archosauria': '阿达克利斯', 'caprinae': '卡普里尼', 'forte': '丰蹄',
    'oni': '鬼', 'elf': '精灵', 'aegir': '阿戈尔', 'durin': '杜林', 'petram': '佩特拉姆',
    'manticore': '曼提柯', 'rebbah': '瑞柏巴', 'anasa': '阿纳萨', 'pilosa': '皮洛萨',
    'zalak': '札拉克', 'unknown': '未知',
}


MULTI_SPLIT_RE = re.compile(r'[、，,;/；\n]+')
LINE_SPLIT_RE = re.compile(r'[\n\r]+')


def normalize(text):
    return re.sub(r'[^\w]+', '', str(text or ''), flags=re.UNICODE).casefold()


def _cache_read():
    try:
        data = json.loads(CACHE.read_text(encoding='utf-8'))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _fetch_json(url):
    req = urllib.request.Request(url, headers={'User-Agent': 'Velia/1.0'})
    with urllib.request.urlopen(req, timeout=20) as response:
        return json.loads(response.read(30 * 1024 * 1024 + 1))


def _nation_label(value):
    raw = str(value or '').strip()
    if not raw:
        return ''
    lowered = raw.casefold()
    return NATION_LABELS.get(lowered, raw.replace('_', ' ').replace('-', ' ').title())


def _race_label(value):
    raw = str(value or '').strip()
    if not raw:
        return ''
    lowered = raw.casefold()
    return RACE_LABELS.get(lowered, raw.title())


def operator_profiles(days=30):
    """Return {stable_operator_id: profile_dict}, reusing cached data offline."""
    cached = _cache_read()
    # Older V5 cache stored ID -> [names] only and lacks filter metadata.
    if cached and not all(isinstance(v, dict) for v in cached.values()):
        cached = {}
    if cached:
        try:
            if time.time() - CACHE.stat().st_mtime < days * 86400:
                return cached
        except OSError:
            return cached
    try:
        cn = _fetch_json(GAME_DATA.format(lang='zh_CN'))
        en = _fetch_json(GAME_DATA.format(lang='en_US'))
    except Exception:
        return cached
    profiles = {}
    for operator_id, cn_item in cn.items():
        en_item = en.get(operator_id)
        if not isinstance(cn_item, dict) or not isinstance(en_item, dict):
            continue
        names = sorted({str(cn_item.get('name') or '').strip(), str(en_item.get('name') or '').strip()} - {''})
        if not names:
            continue
        profession_code = str(cn_item.get('profession') or en_item.get('profession') or '').upper()
        profession = PROFESSION_LABELS.get(profession_code, ('', ''))[0] or profession_code.title()
        nation = _nation_label(cn_item.get('nationId') or en_item.get('nationId'))
        race = _race_label(cn_item.get('race') or en_item.get('race'))
        profiles[operator_id] = {
            'names': names,
            'profession': profession,
            'nation': nation,
            'race': race,
            'sub_profession': str(cn_item.get('subProfessionId') or en_item.get('subProfessionId') or '').strip(),
        }
    if profiles:
        CACHE.parent.mkdir(parents=True, exist_ok=True)
        CACHE.write_text(json.dumps(profiles, ensure_ascii=False, indent=2), encoding='utf-8')
        return profiles
    return cached


def operator_names(days=30):
    profiles = operator_profiles(days)
    return {oid: list(profile.get('names', [])) for oid, profile in profiles.items() if isinstance(profile, dict)}


def _split_labels(raw):
    return [s.strip() for s in LINE_SPLIT_RE.split(str(raw or '')) if s.strip()]


def build_index(rows, characters=None):
    """Build normalized title index plus searchable operator discovery metadata.

    PRTS columns: title, artist, MV characters, event, date, album.
    Character association is stored separately from the release kind.
    """
    profiles = characters if characters is not None else operator_profiles()
    if profiles and all(isinstance(v, list) for v in profiles.values()):
        profiles = {oid: {'names': names, 'profession': '', 'nation': '', 'race': ''}
                    for oid, names in profiles.items()}
    name_ids = {}
    alias_values = {}
    for oid, profile in profiles.items():
        if not isinstance(profile, dict):
            continue
        for name in profile.get('names', []):
            key = normalize(name)
            if key:
                name_ids.setdefault(key, set()).add(oid)
                alias_values.setdefault(key, set()).update(profile.get('names', []))
    result = {}
    operator_tracks = {}
    for row in rows:
        if len(row) < 4:
            continue
        titles = _split_labels(row[0])
        if not titles:
            continue
        event = str(row[3] or '').strip()
        event = '' if event in ('-', '—') else event
        date = str(row[4] or '').strip() if len(row) > 4 else ''
        album = str(row[5] or '').strip() if len(row) > 5 else ''
        performer = str(row[1] or '').strip() if len(row) > 1 else ''
        raw_chars = str(row[2] or '')
        char_names = [x.strip() for x in MULTI_SPLIT_RE.split(raw_chars)
                      if x.strip() and x.strip() not in ('-', '—')]
        expanded_names = set(char_names)
        resolved_ids = set()
        for name in char_names:
            for oid in name_ids.get(normalize(name), ()): 
                resolved_ids.add(oid)
                expanded_names.update(profiles.get(oid, {}).get('names', []))
        for title in titles:
            key = normalize(title)
            if not key:
                continue
            rec = result.setdefault(key, {'character': '', 'event': '', 'operator_ids': [],
                                          'title_aliases': [], 'date': '', 'album': '', 'performer': '', 'year': ''})
            old_names = set(filter(None, rec['character'].split('、')))
            rec['character'] = '、'.join(sorted(old_names | expanded_names))
            if event:
                old_events = set(filter(None, rec['event'].split('、')))
                rec['event'] = '、'.join(sorted(old_events | {event}))
            rec['operator_ids'] = sorted(set(rec['operator_ids']) | resolved_ids)
            rec['title_aliases'] = sorted(set(rec['title_aliases']) | set(titles))
            rec['date'] = rec['date'] or date
            rec['album'] = rec['album'] or album
            rec['performer'] = rec['performer'] or performer
            match = re.search(r'(20\d{2})', date)
            if match and not rec['year']:
                rec['year'] = match.group(1)
        for oid in resolved_ids:
            operator_tracks.setdefault(oid, set()).update(titles)
    result['__operator_aliases__'] = {name: sorted(values) for name, values in alias_values.items()}
    result['__operator_tracks__'] = {oid: sorted(titles) for oid, titles in operator_tracks.items()}
    result['__operator_profiles__'] = profiles
    result['__index_version__'] = 6
    return result
