"""Compact offline-first metadata catalogue for Velia. Standard library only.

No remote access. Reliable source-derived values are merged without overwriting
manual corrections. One row per Monster Siren CID, extensible on next refresh.
"""
import csv
import re
import sqlite3
from pathlib import Path

FIELDS = ('origin', 'author', 'year', 'style', 'language', 'kind')
DISPLAY = {'origin': '出身地', 'author': '作者/作曲', 'year': '发行年份',
           'style': '音乐风格', 'language': '演唱语言', 'kind': '音乐类型'}
KIND_VALUES = {'EP', 'OP', 'ED', 'OST', 'BGM', 'THEME', 'OTHER'}


class MusicMetadataStore:
    def __init__(self, filename):
        self.path = Path(filename)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path, timeout=10)
        self.db.row_factory = sqlite3.Row
        self.db.execute('PRAGMA journal_mode=DELETE')
        self.db.execute('PRAGMA synchronous=NORMAL')
        self.db.execute('''CREATE TABLE IF NOT EXISTS songs (
            cid TEXT PRIMARY KEY, title TEXT NOT NULL DEFAULT '',
            album TEXT NOT NULL DEFAULT '', artist TEXT NOT NULL DEFAULT '',
            origin TEXT NOT NULL DEFAULT '', author TEXT NOT NULL DEFAULT '',
            year TEXT NOT NULL DEFAULT '', style TEXT NOT NULL DEFAULT '',
            language TEXT NOT NULL DEFAULT '', kind TEXT NOT NULL DEFAULT '',
            source TEXT NOT NULL DEFAULT '', source_url TEXT NOT NULL DEFAULT ''
        )''')
        self.db.execute('''CREATE TABLE IF NOT EXISTS manual (
            cid TEXT NOT NULL, field TEXT NOT NULL, value TEXT NOT NULL,
            PRIMARY KEY (cid, field),
            FOREIGN KEY (cid) REFERENCES songs(cid)
        )''')
        self.db.commit()

    @staticmethod
    def _cid(track):
        cid = str(track.get('cid') or '')
        return cid if cid.isdigit() else ''

    @staticmethod
    def _clean(value):
        return str(value or '').strip()[:500]

    def sync_catalogue(self, tracks):
        """Import all known CIDs without removing older entries or edits."""
        records = []
        for track in tracks:
            cid = self._cid(track)
            if cid:
                records.append((cid, self._clean(track.get('title')),
                                self._clean(track.get('album')),
                                self._clean(track.get('artist'))))
        with self.db:
            self.db.executemany('''INSERT INTO songs (cid,title,album,artist)
                VALUES (?,?,?,?) ON CONFLICT(cid) DO UPDATE SET
                title=excluded.title, album=excluded.album,
                artist=CASE WHEN excluded.artist!='' THEN excluded.artist ELSE songs.artist END''', records)
        return len(records)

    def enrich(self, cid, values, source='cached', source_url=''):
        """Only fill missing source fields; never override manual changes."""
        cid = str(cid)
        if not cid.isdigit() or not isinstance(values, dict):
            return
        allowed = {k: self._clean(v) for k, v in values.items()
                   if k in FIELDS and self._clean(v) and self._clean(v).casefold()
                   not in ('unknown','未知','未分类','other','待确认')}
        if 'kind' in allowed and allowed['kind'].upper() not in KIND_VALUES:
            allowed.pop('kind')
        with self.db:
            self.db.execute('INSERT OR IGNORE INTO songs(cid) VALUES (?)', (cid,))
            for key, value in allowed.items():
                self.db.execute('UPDATE songs SET '+key+'=? WHERE cid=? AND '+key+"=''", (value, cid))
            if allowed:
                self.db.execute("UPDATE songs SET source=?,source_url=? WHERE cid=? AND source=''",
                                (self._clean(source), self._clean(source_url), cid))

    def get(self, cid):
        record = self.db.execute('SELECT * FROM songs WHERE cid=?', (str(cid),)).fetchone()
        if record is None:
            return {}
        result = dict(record)
        for override in self.db.execute('SELECT field,value FROM manual WHERE cid=?', (str(cid),)):
            result[override['field']] = override['value']
        return result

    def get_manual(self, cid):
        return {row['field']: row['value'] for row in
                self.db.execute('SELECT field,value FROM manual WHERE cid=?', (str(cid),))}

    def get_source(self, cid):
        record = self.db.execute('SELECT * FROM songs WHERE cid=?', (str(cid),)).fetchone()
        return dict(record) if record else {}

    def save_manual(self, cid, values):
        if not str(cid).isdigit():
            raise ValueError('Invalid song CID')
        if not isinstance(values, dict):
            raise ValueError('Invalid metadata')
        with self.db:
            self.db.execute('INSERT OR IGNORE INTO songs(cid) VALUES (?)', (str(cid),))
            for key, value in values.items():
                if key not in FIELDS:
                    continue
                value = self._clean(value)
                if key == 'year' and value and not re.fullmatch(r'(19|20)\d{2}', value):
                    raise ValueError('Year must be YYYY or empty')
                if key == 'kind' and value and value.upper() not in KIND_VALUES:
                    raise ValueError('Unsupported music type')
                if value:
                    self.db.execute('''INSERT INTO manual(cid,field,value) VALUES (?,?,?)
                        ON CONFLICT(cid,field) DO UPDATE SET value=excluded.value''',
                        (str(cid), key, value.upper() if key == 'kind' else value))
                else:
                    self.db.execute('DELETE FROM manual WHERE cid=? AND field=?', (str(cid), key))

    def export_csv(self, filename):
        destination = Path(filename)
        destination.parent.mkdir(parents=True, exist_ok=True)
        with destination.open('w', newline='', encoding='utf-8-sig') as f:
            writer = csv.writer(f)
            writer.writerow(['cid','title','album','artist',*FIELDS,'source','source_url'])
            for row in self.db.execute('SELECT cid FROM songs ORDER BY CAST(cid AS INTEGER)'):
                record = self.get(row['cid'])
                writer.writerow([record.get(k, '') for k in ['cid','title','album','artist',*FIELDS,'source','source_url']])
        return destination

    def count(self):
        return self.db.execute('SELECT COUNT(*) FROM songs').fetchone()[0]

    def close(self):
        self.db.close()
