"""Run once using the same Python as Velia. Optional conversion requires torch."""
import argparse, subprocess, sys
from pathlib import Path
p=argparse.ArgumentParser();p.add_argument('--convert',choices=['en-ja','la-en','en-la']);a=p.parse_args()
subprocess.check_call([sys.executable,'-m','pip','install','ctranslate2','sentencepiece','langid'])
if a.convert:
    subprocess.check_call([sys.executable,'-m','pip','install','transformers<5','torch','sacremoses'])
    models={'en-ja':('Helsinki-NLP/opus-mt-en-jap',''), 'la-en':('Helsinki-NLP/opus-mt-itc-en',''), 'en-la':('Helsinki-NLP/opus-mt-en-itc','>>lat_Latn<<')}
    repo,tag=models[a.convert]; dest=Path(__file__).resolve().parent/'translation_models'/a.convert
    from ctranslate2.converters import TransformersConverter
    TransformersConverter(repo,copy_files=['source.spm','target.spm']).convert(str(dest),quantization='int8')
    if tag:(dest/'target_tag.txt').write_text(tag,encoding='utf8')
