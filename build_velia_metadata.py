"""One-time/resumable source-backed metadata builder for Velia V11.

Run in the Velia project directory after renaming this file to
build_velia_metadata.py:
    python build_velia_metadata.py

Uses the local Monster Siren catalogue if present, otherwise the official API.
Fetches PRTS music table once, then per-song PRTS pages only for missing
composition credits. Fields without documentary evidence remain blank.
The normal Velia UI reads the generated SQLite file offline.
"""
from __future__ import annotations

import argparse
from html.parser import HTMLParser
import json
import re
import sqlite3
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
PREFERENCES = HERE / 'local' / 'preferences'
DB_PATH = PREFERENCES / 'music_metadata.sqlite3'
PRTS_PAGE = '衍生作品/音乐'
PRTS_URL = 'https://prts.wiki/w/' + urllib.parse.quote(PRTS_PAGE)
PRTS_API = 'https://prts.wiki/api.php?'
SIREN_API = 'https://monster-siren.hypergryph.com/api/'
SOURCE_SEED = PREFERENCES / 'velia_source_seed.json'
HEADERS = {'User-Agent': 'Velia-Metadata/1.0 (personal noncommercial indexing)', 'Accept': 'application/json'}


def normalize(value):
    return re.sub(r'[^\w]+', '', str(value or ''), flags=re.UNICODE).casefold()


def get_json(url, max_bytes=25 * 1024 * 1024, timeout=25):
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != 'https' or parsed.hostname not in {'prts.wiki', 'monster-siren.hypergryph.com'}:
        raise ValueError('Unsupported remote host')
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=timeout) as response:
        if int(response.headers.get('Content-Length', '0')) > max_bytes:
            raise ValueError('Response too large')
        body = response.read(max_bytes + 1)
    if len(body) > max_bytes:
        raise ValueError('Response too large')
    return json.loads(body)


def api(endpoint):
    result = get_json(SIREN_API + endpoint)
    if result.get('code') != 0:
        raise ValueError(result.get('msg') or 'Monster Siren API error')
    return result['data']


def official_catalogue():
    albums = {str(a['cid']): a for a in api('albums')}
    records = []
    for s in api('songs').get('list', []):
        cid = str(s.get('cid') or '')
        if not cid.isdigit():
            continue
        album = albums.get(str(s.get('albumCid')), {})
        performers = s.get('artists') or s.get('artistes') or []
        records.append({'cid': cid, 'title': s.get('name') or '',
                        'album': album.get('name') or '', 'artist': ', '.join(
                            x for x in performers if isinstance(x, str) and x.strip())})
    return records


def local_catalogue():
    f = PREFERENCES / 'siren_catalogue.json'
    try:
        data = json.loads(f.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return []
    return data if isinstance(data, list) else []


class PRTSMusicTable(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.section = ''
        self.year = ''
        self.heading_level = None
        self.heading_parts = []
        self.row = None
        self.cell = None
        self.rows = []
        self.in_skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ('h2', 'h3'):
            self.heading_level = tag
            self.heading_parts = []
        elif tag == 'tr':
            self.row = []
        elif tag in ('td', 'th') and self.row is not None:
            self.cell = []
        elif tag == 'br' and self.cell is not None:
            self.cell.append('\n')

    def handle_data(self, data):
        if self.heading_level:
            self.heading_parts.append(data)
        if self.cell is not None:
            self.cell.append(data)

    def handle_endtag(self, tag):
        if tag == self.heading_level:
            name = ''.join(self.heading_parts).strip().replace('[编辑]', '')
            if tag == 'h2':
                self.section = name
                self.year = ''
            elif re.fullmatch(r'20\d{2}', name):
                self.year = name
            self.heading_level = None
        if tag in ('td', 'th') and self.cell is not None:
            data = ''.join(self.cell)
            self.row.append('\n'.join(part.strip() for part in data.split('\n') if part.strip()))
            self.cell = None
        if tag == 'tr' and self.row is not None:
            if self.row and len(self.row) >= 4 and self.row[0].strip() != '标题':
                self.rows.append((self.section, self.year, self.row))
            self.row = None


def split_titles(value):
    return [s.strip() for s in re.split(r'[\n\r]+', str(value or '')) if s.strip()]


def prts_music_rows():
    query = urllib.parse.urlencode({'action': 'parse', 'page': PRTS_PAGE,
                                    'prop': 'text', 'format': 'json'})
    data = get_json(PRTS_API + query, max_bytes=35 * 1024 * 1024, timeout=40)
    markup = data.get('parse', {}).get('text', {}).get('*', '')
    if not markup:
        raise ValueError('PRTS music page unavailable')
    parser = PRTSMusicTable()
    parser.feed(markup)
    items = []
    for section, year, row in parser.rows:
        if len(row) < 6:
            continue
        names = split_titles(row[0])
        if not names:
            continue
        kind = 'EP' if section.strip().upper() == 'EP' else (
            'OST' if section.strip().upper() == 'OST' else '')
        artist = row[1].strip().replace('\n', ', ')
        characters = row[2].strip().replace('\n', '、')
        event = row[3].strip().replace('\n', '、')
        date = row[4].strip()
        album = row[5].strip()
        found_year = re.search(r'20\d{2}', date)
        release_year = (found_year.group(0) if found_year else year)
        if not re.fullmatch(r'20\d{2}', release_year or ''):
            release_year = ''
        item = {'aliases': names, 'artist': artist if artist != '-' else '',
                'characters': characters if characters != '-' else '',
                'event': event if event != '-' else '', 'date': date,
                'year': release_year, 'album': album, 'kind': kind,
                'source_url': PRTS_URL, 'source': 'PRTS:衍生作品/音乐'}
        items.append(item)
    return items


# Verified from the PRTS EP table (2019–2020). These remain available offline
# even if PRTS is temporarily unreachable. No composer/genre/language guesses.
VERIFIED_SEED = [
    ('Speed of Light|飞驰如光','DJ OKAWARI feat. 二宮愛','德克萨斯、能天使','喧闹法则','2019','EP'),
    ('Zone 10⁻⁸|光域 10⁻⁸','Steven Grove','伊桑','','2019','EP'),
    ('Boiling Blood|炽血蒸腾','Jason Walsh, Cristina Vee','煌','局部坏死','2019','EP'),
    ('示岁|Timeless','BaoUner','行动预备组A1','春节','2020','EP'),
    ('独行长路|Solitary Journey','Obadiah Brown-Beach','刻俄柏','独行长路','2020','EP'),
    ('Operation Barrenland (W&W Soundtrack Mix)','W&W','','荒芜行动','2020','EP'),
    ('故乡的风|Hometown Wind','Obadiah Brown-Beach','风笛','荒芜行动','2020','EP'),
    ('春弦|Spring\'s Pulse','横山克','末药、夜莺','春季','2020','EP'),
    ('Curtain Call|谢幕','Steven Grove','傀影','生于黑夜','2020','EP'),
    ('Renegade|变节','Substantial, X.ARI, Jason Walsh','W','一周年庆典','2020','EP'),
    ('Requiem|挽歌','Anna Akhmatova, Obadiah Brown-Beach, Serge Liberovsky','霜星','一周年庆典','2020','EP'),
    ('Sparkling Hydraulics|澄心传动','Obadiah Brown-Beach','温蒂','一周年庆典','2020','EP'),
    ('Reversed Time|时光回溯','Matthew Carl Earl','阿米娅、博士','儿童节','2020','EP'),
    ('从那高地上远眺|Gazing From Great Heights','Obadiah Brown-Beach','乌萨斯学生自治团','乌萨斯的孩子们','2020','EP'),
    ('Everything\'s Alright|一切安好','DJ OKAWARI feat. 澤田かおり','麦哲伦、梅尔','高考应援曲','2020','EP'),
    ('Lily of the Valley|君影轻灵','David Westbom','铃兰','沃伦姆德的薄暮','2020','EP'),
    ('夏浪|Summer Wave','横山克','阿米娅、可露希尔','夏季','2020','EP'),
    ('El Brillo Solitario|孤光独烁','Steven Grove','棘刺','火蓝之心2020','2020','EP'),
    ('Evolutionary Mechanization|机械革新','Obadiah Brown-Beach','森蚺','密林悍将归来','2020','EP'),
    ('ALIVE|犹存','Cristina Vee, Obadiah Brown-Beach','Alive Until Sunset','密林悍将归来','2020','EP'),
    ('Reconnection|溯回','Robert Wolf','史尔特尔','踏寻往昔之风','2020','EP'),
    ('秋绪|Autumn Moods','タイナカサチ','安洁莉娜、可颂','秋季','2020','EP'),
    ('Stay Gold|永怀赤忱','Adam Gubman','瑕光','玛莉娅·临光','2020','EP'),
    ('CONFRONT|对峙','David Westbom','迷迭香','2020「感谢庆典」','2020','EP'),
    ('Lullabye|沉眠曲','Obadiah Brown-Beach, Úyanga Bold','浮士德、梅菲斯特','2020「感谢庆典」','2020','EP'),
    ('LITHOS|山岩','Steven Grove','泥岩','2020「感谢庆典」','2020','EP'),
    ('Tipsy|微醺','Adam Gubman','山','孤岛风云','2020','EP'),
    ('Rock the Night Away','Steven Grove, Lauren Hart, Cristina Vee','W、煌、凛冬、霜叶','圣诞节','2020','EP'),
    ('Till the Bell Tolls|直到钟声敲响','Sterling Maffe','空弦','此地之外','2021','EP'),
    ('冬涤|Winter Absolution','Adam Gubman','闪灵','冬季','2021','EP'),
]


def seed_rows():
    return [{'aliases': t.split('|'), 'artist': a, 'characters': c,
             'event': e, 'year': y, 'kind': k, 'album': '', 'date': '',
             'source_url': PRTS_URL, 'source': 'PRTS:衍生作品/音乐'}
            for t, a, c, e, y, k in VERIFIED_SEED]


def setup_extra(db):
    db.execute('''CREATE TABLE IF NOT EXISTS reference_tracks (
      title_key TEXT PRIMARY KEY, aliases TEXT NOT NULL DEFAULT '[]',
      artist TEXT NOT NULL DEFAULT '', characters TEXT NOT NULL DEFAULT '',
      event TEXT NOT NULL DEFAULT '', year TEXT NOT NULL DEFAULT '',
      kind TEXT NOT NULL DEFAULT '', source TEXT NOT NULL DEFAULT '',
      source_url TEXT NOT NULL DEFAULT '')''')
    db.execute('''CREATE TABLE IF NOT EXISTS metadata_evidence (
      cid TEXT NOT NULL, field TEXT NOT NULL, source_url TEXT NOT NULL DEFAULT '',
      source TEXT NOT NULL DEFAULT '', PRIMARY KEY(cid,field))''')
    db.execute('''CREATE TABLE IF NOT EXISTS lookup_attempts (
      cid TEXT PRIMARY KEY, attempted_at TEXT NOT NULL, status TEXT NOT NULL,
      detail TEXT NOT NULL DEFAULT '')''')
    db.commit()


def add_references(db, rows):
    count = 0
    with db:
        for item in rows:
            keys = {normalize(n) for n in item.get('aliases', []) if normalize(n)}
            for key in keys:
                db.execute('''INSERT INTO reference_tracks
                (title_key,aliases,artist,characters,event,year,kind,source,source_url)
                VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(title_key) DO UPDATE SET
                aliases=excluded.aliases,
                artist=CASE WHEN excluded.artist!='' THEN excluded.artist ELSE reference_tracks.artist END,
                characters=CASE WHEN excluded.characters!='' THEN excluded.characters ELSE reference_tracks.characters END,
                event=CASE WHEN excluded.event!='' THEN excluded.event ELSE reference_tracks.event END,
                year=CASE WHEN excluded.year!='' THEN excluded.year ELSE reference_tracks.year END,
                kind=CASE WHEN excluded.kind!='' THEN excluded.kind ELSE reference_tracks.kind END,
                source=excluded.source,source_url=excluded.source_url''',
                (key, json.dumps(item.get('aliases', []), ensure_ascii=False),
                 item.get('artist', ''), item.get('characters', ''),
                 item.get('event', ''), item.get('year', ''), item.get('kind', ''),
                 item.get('source', ''), item.get('source_url', '')))
                count += 1
    return count


def add_evidence(db, cid, keys, src, url):
    with db:
        for field in keys:
            db.execute('INSERT OR IGNORE INTO metadata_evidence(cid,field,source,source_url) VALUES(?,?,?,?)',
                       (str(cid), field, src, url))


def add_from_references(store):
    db = store.db
    matched = 0
    for song in db.execute('SELECT cid,title,album FROM songs').fetchall():
        candidates = [normalize(song['title'])]
        # No fuzzy or substring joining: only an exact PRTS bilingual alias.
        found = None
        for candidate in candidates:
            found = db.execute('SELECT * FROM reference_tracks WHERE title_key=?', (candidate,)).fetchone()
            if found:
                break
        if not found:
            # A title that does not join exactly remains unresolved.
            continue
        values = {k: found[k] for k in ('year', 'kind') if found[k]}
        store.enrich(song['cid'], values, found['source'], found['source_url'])
        add_evidence(db, song['cid'], values, found['source'], found['source_url'])
        matched += 1
    return matched


class WikiArticleText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.skipping = 0

    def handle_starttag(self, tag, attrs):
        if tag in ('script', 'style'):
            self.skipping += 1
        elif not self.skipping and tag in ('br', 'p', 'div', 'li', 'tr', 'td', 'th', 'h1', 'h2', 'h3'):
            self.parts.append('\n')

    def handle_endtag(self, tag):
        if tag in ('script', 'style') and self.skipping:
            self.skipping -= 1
        elif not self.skipping and tag in ('br', 'p', 'div', 'li', 'tr', 'td', 'th', 'h1', 'h2', 'h3'):
            self.parts.append('\n')

    def handle_data(self, data):
        if not self.skipping:
            self.parts.append(data)


def article_extract(title):
    params = urllib.parse.urlencode({'action': 'query', 'prop': 'extracts|info', 'inprop': 'url',
                                     'explaintext': '1', 'titles': title, 'redirects': '1',
                                     'format': 'json'})
    data = get_json(PRTS_API + params, max_bytes=6 * 1024 * 1024)
    pages = data.get('query', {}).get('pages', {})
    for page in pages.values():
        if 'missing' in page:
            continue
        if normalize(page.get('title', '')) != normalize(title):
            continue
        page_title = page.get('title', title)
        url = page.get('fullurl', '') or 'https://prts.wiki/w/' + urllib.parse.quote(page_title)
        extract = page.get('extract', '') or ''
        if extract:
            return extract, url
        # Some PRTS pages have no TextExtracts output. Parse their actual HTML.
        parse_params = urllib.parse.urlencode({'action': 'parse', 'page': page_title,
                                                'prop': 'text', 'format': 'json'})
        detail = get_json(PRTS_API + parse_params, max_bytes=10 * 1024 * 1024)
        markup = detail.get('parse', {}).get('text', {}).get('*', '')
        if markup:
            parser = WikiArticleText()
            parser.feed(markup)
            return ''.join(parser.parts), url
        return '', url
    return '', ''


def verified_article_values(text):
    """Only extract explicitly labelled credits/tags, never infer a genre from EP/OST."""
    text = text[:14000]
    result = {}
    patterns = {
      'author': r'(?:^|\n)\s*(?:作曲|Composer|Composed by)\s*[:：]\s*([^\n;；]{2,120})',
      'style': r'(?:^|\n)\s*(?:曲风|音乐风格|Genre|Style)\s*[:：]\s*([^\n;；]{2,80})',
      'language': r'(?:^|\n)\s*(?:演唱语言|歌曲语言|Language)\s*[:：]\s*([^\n;；]{2,65})',
      'origin': r'(?:^|\n)\s*(?:出身地|Origin)\s*[:：]\s*([^\n;；]{2,60})',
    }
    for field, pattern in patterns.items():
        match = re.search(pattern, text, re.I)
        if match:
            value = match.group(1).strip(' .、，,:：')
            if value and not re.search(r'[<>\[\]{}]', value):
                result[field] = value
    match = re.search(r'(?:发布时间|发行日期|发售日期)\s*[:：\s]*(20\d{2})', text)
    if match:
        result['year'] = match.group(1)
    return result


def per_song_enrichment(store, *, limit=0, pause=0.8, retry_errors=False):
    db = store.db
    rows = db.execute("SELECT cid,title FROM songs WHERE title!='' ORDER BY CAST(cid AS INTEGER)").fetchall()
    done = 0
    succeeded = 0
    for song in rows:
        cid, title = song['cid'], song['title']
        prev = db.execute('SELECT status FROM lookup_attempts WHERE cid=?', (cid,)).fetchone()
        if prev and prev['status'] in ('ok', 'not_found') and not retry_errors:
            continue
        if limit and done >= limit:
            break
        done += 1
        try:
            body, url = article_extract(title)
            fields = verified_article_values(body) if body else {}
            if fields:
                store.enrich(cid, fields, source='PRTS:music article', source_url=url)
                add_evidence(db, cid, fields, 'PRTS:music article', url)
                succeeded += 1
            status = 'ok' if body else 'not_found'
            detail = ','.join(fields)
        except Exception as exc:
            status = 'error'
            detail = type(exc).__name__ + ': ' + str(exc)[:180]
        with db:
            db.execute("INSERT INTO lookup_attempts(cid,attempted_at,status,detail) VALUES(?,datetime('now'),?,?) ON CONFLICT(cid) DO UPDATE SET attempted_at=excluded.attempted_at,status=excluded.status,detail=excluded.detail", (cid,status,detail))
        if done % 25 == 0:
            print(f'PRTS articles checked: {done}; extracted verified fields: {succeeded}; last CID: {cid}',flush=True)
        if pause:
            time.sleep(pause)
    return done, succeeded


def build(argv=None):
    parser = argparse.ArgumentParser(description='Build a source-backed offline Velia metadata database.')
    parser.add_argument('--offline', action='store_true', help='Do not contact external websites.')
    parser.add_argument('--no-articles', action='store_true', help='Skip per-song PRTS article lookup.')
    parser.add_argument('--limit', type=int, default=0, help='Maximum per-song PRTS article requests (0=all).')
    parser.add_argument('--pause', type=float, default=0.8, help='Seconds between article requests.')
    parser.add_argument('--retry-errors', action='store_true', help='Retry failed article requests.')
    args = parser.parse_args(argv)
    if args.limit < 0 or args.pause < 0.2:
        parser.error('limit must be nonnegative; pause must be at least 0.2 seconds')

    from music_metadata_store import MusicMetadataStore
    store = MusicMetadataStore(DB_PATH)
    setup_extra(store.db)
    add_references(store.db, seed_rows())
    print(f'Offline verified PRTS seed: {len(VERIFIED_SEED)} track references')

    tracks = local_catalogue()
    if not args.offline:
        try:
            tracks = official_catalogue()
            print(f'Official Monster Siren catalogue: {len(tracks)} tracks')
        except Exception as exc:
            print(f'Official catalogue unavailable ({type(exc).__name__}); using local cache: {len(tracks)} tracks')
    if tracks:
        synced = store.sync_catalogue(tracks)
        print(f'Imported/updated by CID: {synced} tracks')
    else:
        print('No local catalogue exists. Leave this database in local/preferences and let Velia populate CIDs on startup.')

    if not args.offline:
        try:
            rows = prts_music_rows()
            added = add_references(store.db, rows)
            print(f'PRTS table: {len(rows)} source rows, {added} title aliases')
        except Exception as exc:
            print(f'PRTS music table unavailable ({type(exc).__name__}); keeping stored references')
    matched = add_from_references(store)
    print(f'Songs with exact PRTS reference match: {matched}')
    if not args.offline and not args.no_articles:
        checked, enriched = per_song_enrichment(store, limit=args.limit, pause=args.pause, retry_errors=args.retry_errors)
        print(f'PRTS individual articles checked this run: {checked}; articles with extracted metadata: {enriched}')
    print(f'Database: {DB_PATH} ({store.count()} CID rows)')
    print(f'Database size: {DB_PATH.stat().st_size:,} bytes')
    store.close()

if __name__ == '__main__':
    build()
