"""Run with Velia CLOSED. Losslessly compact generated PNG frame caches only."""
from pathlib import Path
from PIL import Image
import io, os, argparse
from concurrent.futures import ThreadPoolExecutor

def compact(path):
    try:
        with Image.open(path) as im: rgba=im.convert('RGBA')
        out=io.BytesIO();rgba.save(out,'WEBP',lossless=True,quality=80,method=1,exact=True)
        data=out.getvalue();old=path.stat().st_size
        if len(data)>=old:return old,old,False
        with Image.open(io.BytesIO(data)) as check:
            if check.convert('RGBA').tobytes()!=rgba.tobytes():return old,old,False
        dest=path.with_suffix('.webp');temp=dest.with_suffix('.webp.tmp');temp.write_bytes(data);temp.replace(dest)
        path.unlink();return old,len(data),True
    except Exception as e:
        print(path,e);return 0,0,False

def run(root):
    paths=[p for p in Path(root).rglob('*.png') if p.stem.isdigit() and (p.parent/'index.json').is_file()]
    with ThreadPoolExecutor(max_workers=4) as pool: results=list(pool.map(compact,paths))
    old=sum(x[0] for x in results);new=sum(x[1] for x in results)
    print(f'{sum(x[2] for x in results)}/{len(paths)} frames converted; {old:,} -> {new:,} bytes; saved {old-new:,}')
if __name__=='__main__':run(Path(__file__).resolve().parent/'news/effects/spinedisplay/frames')
