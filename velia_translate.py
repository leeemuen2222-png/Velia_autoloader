"""Optional CPU-only lyric translation, persistent cache and verified model packs."""
import hashlib, json, os, re, tempfile, urllib.request, zipfile
from pathlib import Path
from lyric_languages import language_code
ROOT=Path(__file__).resolve().parent
MODELS=ROOT/'translation_models'
CACHE=ROOT/'local'/'lyrics'/'auto_translation'
LANGUAGES=('en','zh','ja','de','fr','ru','es','it','la')
PACKS={
'de-en':'076877cba9629fe7e1e34c68ab15d373d3fd44e74b5a4c5e074c15f7417a7dbb',
'en-de':'d47a029da7554b93648320fcecd3c3f03482764dce444421d32c0d43e06fdbc6',
'en-es':'ca5eaf044b47e1b811be1ff813d52d9fe6f2db4458fbf886855038d2d12028f1',
'en-fr':'7ce0090b91667a4b1a1b60a942265509d6c3af6340de89ad3d76c20c718a3287',
'en-it':'946abcc423f6196a0d793d194d9b5ecb62442b06f917acecbadc7ccc4692dbc2',
'en-ru':'ef4e4e91150fa15173ce3eca717cf1724e83e68397cbdf6185b945ad3b1010d0',
'en-zh':'44cb14586160b847d0999fd161d032f505bd9c50fb17c58348ec9fe7f39c40a0',
'es-en':'0c73bd6c58b98a8bb8510a39c6c68b92399ee98f8b216ddae96bc2f0d570bf97',
'fr-en':'a55146c4ec0581c537207659e850987297a69a07372d9c48739b6355fb8c750a',
'it-en':'9daca18dabf48bf2b2057b822a555d5c192895b744b9713fd91cdc1429d3ed63',
'ja-en':'7ea71364fdf7625d342cc5049837fe7aa012a75492c0a6f8ecc8a06250d8c1dd',
'ru-en':'5cb23afb5c89c7d9698b99722d4b8a787eb39cbbc665750b90601e89103bcab0',
'zh-en':'1b8522dc3dc578654b58c661d5b6ae249c7c36200b863e1d64859ef8565050fd',
}
REQUIRED=('model.bin','config.json','source.spm','target.spm')

def route(source,target):
    if source not in LANGUAGES or target not in LANGUAGES: raise ValueError('Unsupported translation language')
    if source==target:return []
    return [source+'-'+target] if 'en' in (source,target) else [source+'-en','en-'+target]

def detect(lines,hint='auto'):
    if hint in LANGUAGES:return hint
    text=' '.join(' '.join(v) if isinstance(v,list) else str(v) for _,v in lines)[:5000]
    if re.search(r'[\u3040-\u30ff]',text):return 'ja'
    if re.search(r'[\u4e00-\u9fff]',text):return 'zh'
    try:
        import langid
        code=langid.classify(text)[0]
        return code if code in LANGUAGES else None
    except ImportError:return None

def model_path(pair,download=False):
    dest=MODELS/pair
    if all((dest/f).is_file() for f in REQUIRED):return dest
    if not download or pair not in PACKS:raise RuntimeError('Missing model '+pair+'; see V68_README.txt')
    MODELS.mkdir(parents=True,exist_ok=True)
    url='https://huggingface.co/Second-Dawn-Lab/owll-language-packs/resolve/main/opus-mt-'+pair+'-ct2-int8.zip'
    with tempfile.TemporaryDirectory(dir=MODELS) as td:
        temp=Path(td)/'model.zip'; h=hashlib.sha256(); total=0
        with urllib.request.urlopen(url,timeout=30) as r,temp.open('wb') as f:
            while True:
                chunk=r.read(1024*1024)
                if not chunk:break
                total+=len(chunk)
                if total>300*1024*1024:raise ValueError('Model download exceeds limit')
                h.update(chunk);f.write(chunk)
        if h.hexdigest()!=PACKS[pair]:raise ValueError('Model checksum mismatch')
        stage=Path(td)/'model';stage.mkdir()
        with zipfile.ZipFile(temp) as z:
            allowed=set(REQUIRED)|{'shared_vocabulary.json','source_vocabulary.json','target_vocabulary.json','manifest.json','LICENSE','README.md'}
            seen=set(); size=0
            for info in z.infolist():
                name=Path(info.filename).name
                if name not in allowed or info.is_dir():continue
                size+=info.file_size
                if name in seen or size>400*1024*1024:raise ValueError('Invalid model archive')
                seen.add(name)
                with z.open(info) as src,(stage/name).open('wb') as out:
                    import shutil;shutil.copyfileobj(src,out)
        if not all((stage/f).is_file() for f in REQUIRED):raise ValueError('Incomplete model')
        if dest.exists():raise RuntimeError('Incomplete model directory: '+str(dest))
        stage.rename(dest)
    return dest

def infer(pair,texts,threads,download):
    import ctranslate2, sentencepiece
    p=model_path(pair,download)
    src=sentencepiece.SentencePieceProcessor(model_file=str(p/'source.spm'))
    tgt=sentencepiece.SentencePieceProcessor(model_file=str(p/'target.spm'))
    tag=(p/'target_tag.txt').read_text(encoding='utf8').strip() if (p/'target_tag.txt').exists() else ''
    tr=ctranslate2.Translator(str(p),device='cpu',compute_type='int8',intra_threads=threads,inter_threads=1)
    tokens=[([tag] if tag else [])+src.encode(s,out_type=str)+['</s>'] for s in texts]
    results=tr.translate_batch(tokens,beam_size=2,max_batch_size=16,max_decoding_length=256)
    return [tgt.decode([t for t in r.hypotheses[0] if t not in ('</s>','<pad>')]) for r in results]

def translate(lines,source,target,threads=2,download=False,engine=infer,cache=CACHE):
    pairs=route(source,target)
    if not pairs:return []
    originals=[(int(t),v[0] if isinstance(v,list) and v else str(v)) for t,v in lines]
    key=hashlib.sha256(json.dumps(['v68-int8-beam2',source,target,originals],ensure_ascii=False).encode()).hexdigest()
    path=Path(cache)/(key+'.json')
    try:
        result=json.loads(path.read_text(encoding='utf8'))
        if len(result)==len(originals) and all(t==o[0] and isinstance(v,str) and v for (t,v),o in zip(result,originals)):return result
    except (OSError,ValueError,TypeError):pass
    unique=list(dict.fromkeys(v for _,v in originals)); output=unique
    for pair in pairs:output=engine(pair,output,max(1,min(4,int(threads))),download)
    if len(output)!=len(unique) or any(not isinstance(v,str) or not v.strip() for v in output):raise ValueError('Incomplete translation')
    lookup=dict(zip(unique,output)); result=[(t,lookup[v]) for t,v in originals]
    path.parent.mkdir(parents=True,exist_ok=True)
    with tempfile.NamedTemporaryFile('w',encoding='utf8',dir=path.parent,delete=False) as f:
        json.dump(result,f,ensure_ascii=False);temp=Path(f.name)
    temp.replace(path)
    return result

def options_for(lines,source,target,translated):
    if len(lines)!=len(translated):raise ValueError('Timestamp count mismatch')
    both=[]; single=[]
    for (t,v),(tt,translation) in zip(lines,translated):
        if t!=tt:raise ValueError('Timestamp mismatch')
        original=v[0] if isinstance(v,list) else v
        single.append((t,[translation]));both.append((t,[original,translation]))
    return {target+'@auto':single,source+'+'+target+'@auto':both}
