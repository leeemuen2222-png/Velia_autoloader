"""Run using Velia's Python; downloads only selected model routes."""
import argparse, time, traceback
from velia_translate import route, model_path, infer
p=argparse.ArgumentParser();p.add_argument('--source',default='en');p.add_argument('--target',default='zh');p.add_argument('--text',default='A light across the sea.');a=p.parse_args()
try:
    texts=[a.text]
    for pair in route(a.source,a.target):
        print('Preparing',pair,flush=True); model_path(pair,True)
        start=time.perf_counter(); texts=infer(pair,texts,2,False)
        print(pair,repr(texts),round(time.perf_counter()-start,3),'seconds',flush=True)
except Exception:
    traceback.print_exc();raise SystemExit(1)
