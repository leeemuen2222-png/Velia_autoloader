"""Velia news Spine 3.8 overlay - native %45 pose solver + tested mesh rasterizer.

Unlike the legacy QPainter per-triangle draw this backend first builds a single
RGBA image in a worker, keeping atlas rotation/trim, mesh UVs and draw order
consistent. OpenCV+NumPy accelerate rasterization when available; Pillow is the
standalone fallback. Source atlas/PNG are never resized or modified.
"""
from __future__ import annotations

import json
import math
import re
import time
import hashlib
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from collections import OrderedDict
from pathlib import Path

try:
    from PIL import Image, ImageDraw
except ImportError:
    Image = ImageDraw = None
from .core import NativeModel, parse

try:
    import numpy as np
except ImportError:
    np = None
try:
    import cv2
except ImportError:
    cv2 = None
FAST_RENDER = np is not None and cv2 is not None
try:
    from numba import njit
except ImportError:
    njit = None
NUMBA_RENDER = np is not None and njit is not None
ARRAY_RENDER = NUMBA_RENDER or FAST_RENDER

if NUMBA_RENDER:
    @njit(cache=True, nogil=True)
    def _jit_triangle(canvas, image, sx0, sy0, sx1, sy1, sx2, sy2,
                      x0, y0, x1, y1, x2, y2, opacity):
        h, w = canvas.shape[:2]
        ih, iw = image.shape[:2]
        det=(x1-x0)*(y2-y0)-(x2-x0)*(y1-y0)
        if -1e-6 < det < 1e-6:
            return
        inv=1.0/det
        left=max(0,int(math.floor(min(x0,x1,x2))))
        right=min(w,int(math.ceil(max(x0,x1,x2)))+1)
        top=max(0,int(math.floor(min(y0,y1,y2))))
        bottom=min(h,int(math.ceil(max(y0,y1,y2)))+1)
        for yy in range(top,bottom):
            for xx in range(left,right):
                # Barycentric texture interpolation: same affine UV mapping as %45.
                aa=((xx-x0)*(y2-y0)-(x2-x0)*(yy-y0))*inv
                bb=((x1-x0)*(yy-y0)-(xx-x0)*(y1-y0))*inv
                cc=1.0-aa-bb
                if aa < -0.002 or bb < -0.002 or cc < -0.002:
                    continue
                sx=cc*sx0+aa*sx1+bb*sx2
                sy=cc*sy0+aa*sy1+bb*sy2
                if sx < 0 or sy < 0 or sx >= iw or sy >= ih:
                    continue
                ix=int(sx);iy=int(sy)
                fx=sx-ix;fy=sy-iy
                ix1=min(iw-1,ix+1);iy1=min(ih-1,iy+1)
                wa=(1-fx)*(1-fy);wb=fx*(1-fy);wc=(1-fx)*fy;wd=fx*fy
                sa=(image[iy,ix,3]*wa+image[iy,ix1,3]*wb+image[iy1,ix,3]*wc+image[iy1,ix1,3]*wd)/255.0*opacity
                if sa <= 0.0001:continue
                inva=1.0-sa
                for k in range(3):
                    value=image[iy,ix,k]*wa+image[iy,ix1,k]*wb+image[iy1,ix,k]*wc+image[iy1,ix1,k]*wd
                    canvas[yy,xx,k]=value*sa+canvas[yy,xx,k]*inva
                canvas[yy,xx,3]=sa*255.0+canvas[yy,xx,3]*inva

MAX_SKEL_BYTES = 20 * 1024 * 1024
MAX_ATLAS_BYTES = 4 * 1024 * 1024
MAX_TEXTURE_BYTES = 24 * 1024 * 1024
DEFAULT_SETTINGS = {
    'enabled': True, 'model': 'build_char_4152_morphs',
    'animation': 'Sit', 'click_animation': 'Interact',
    'sit_animation': 'Sit', 'seat_bone': 'F_Hip',
    'sit_on_border': True, 'scale': 0.85,
    'horizontal_position': 0.55, 'vertical_offset_px': 0,
    'seat_offset_px': -12, 'fps': 60,
    'transition_ms': 480, 'overflow_px': 170,
    'start_time_seconds': 0.0, 'animation_speed': 1.0,
    'flip_horizontal': False, 'render_scale': 1.0,
    'hit_mask_interval_ms': 350,
    'preload_enabled': True, 'preload_frames_per_tick': 2,
    'frame_cache_mb': 1536, 'preload_max_seconds': 30.0,
    'overlay_top_px': 180, 'overlay_bottom_px': 380,
    'overlay_left_fraction': 0.32,
    'prebuffer_seconds': 5.0, 'prebuffer_click_seconds': 5.0,
    'disk_frame_cache': True, 'disk_cache_mb': 1024,
    'qimage_cache_mb': 256,
    'antialias_samples': 2,
    'sprite_cache_mb': 768,
}


def load_spine_settings(news_dir):
    try:
        data = json.loads((Path(news_dir) / 'effects' / 'presets.json').read_text(encoding='utf-8'))
    except (OSError, ValueError, UnicodeError):
        data = {}
    values = data.get('spinedisplay', {}) if isinstance(data, dict) else {}
    if not isinstance(values, dict):
        values = {}
    result = {**DEFAULT_SETTINGS, **{k: v for k, v in values.items() if k in DEFAULT_SETTINGS}}
    if not isinstance(result['model'], str) or not re.fullmatch(r'[\w-]{1,100}', result['model']):
        result['enabled'] = False
    for k in ('animation', 'click_animation', 'sit_animation', 'seat_bone'):
        if not isinstance(result[k], str) or len(result[k]) > 100:
            result[k] = DEFAULT_SETTINGS[k]
    limits = {
        'scale': (float, .15, 3.0),
        'horizontal_position': (float, .05, .95),
        'vertical_offset_px': (int, -500, 500),
        'seat_offset_px': (int, -250, 250),
        'fps': (int, 8, 60),
        'transition_ms': (int, 80, 1600),
        'overflow_px': (int, 50, 600),
        'start_time_seconds': (float, 0.0, 120.0),
        'animation_speed': (float, 0.1, 3.0),
        'render_scale': (float, 1.0, 1.0),
        'preload_frames_per_tick': (int, 0, 4),
        'frame_cache_mb': (int, 64, 2048),
        'disk_cache_mb': (int, 64, 4096),
        'qimage_cache_mb': (int, 64, 1024),
        'overlay_top_px': (int, 0, 500),
        'overlay_bottom_px': (int, 100, 900),
        'overlay_left_fraction': (float, 0.20, 0.75),
        'prebuffer_seconds': (float, 0.0, 5.0),
        'prebuffer_click_seconds': (float, 0.0, 5.0),
        'preload_max_seconds': (float, 1.0, 30.0),
        'hit_mask_interval_ms': (int, 150, 1500),
        'antialias_samples': (int, 1, 2),
        'sprite_cache_mb': (int, 128, 2048),
    }
    for k, (fn, lo, hi) in limits.items():
        try:
            v = fn(result[k])
            if not math.isfinite(v):
                raise ValueError(k)
            result[k] = max(lo, min(hi, v))
        except (ValueError, TypeError, OverflowError):
            result[k] = DEFAULT_SETTINGS[k]
    result['preload_enabled'] = result['preload_enabled'] is not False
    result['disk_frame_cache'] = result['disk_frame_cache'] is not False
    if not isinstance(result['flip_horizontal'], bool):
        result['flip_horizontal'] = DEFAULT_SETTINGS['flip_horizontal']
    return result


def _read_atlas(path):
    if path.stat().st_size > MAX_ATLAS_BYTES:
        raise ValueError('Atlas exceeds size limit')
    pages, regions, page, region = {}, {}, None, None
    for line in path.read_text(encoding='utf-8-sig').splitlines():
        v = line.strip()
        if not v:
            page, region = None, None
        elif ':' not in v:
            if page is None:
                page, region = v, None
                pages[page] = {}
            else:
                region = v
                regions[v] = {'page': page}
        else:
            k, value = (t.strip() for t in v.split(':', 1))
            if region is None and page is not None:
                pages[page][k] = value
            elif region is not None:
                regions[region][k] = value
    return pages, regions


def _read_images(root, model):
    pages, regions = _read_atlas(root / (model + '.atlas'))
    sheets = {}
    for name, info in pages.items():
        if Path(name).name != name:
            raise ValueError('Unsafe atlas page name')
        file = root / name
        if not file.exists() or file.stat().st_size > MAX_TEXTURE_BYTES:
            raise ValueError(f'Missing texture: {name}')
        with Image.open(file) as image:
            tex = image.convert('RGBA')
        if 'size' in info:
            atlas_size = tuple(int(s) for s in info['size'].split(','))
            if tex.size != atlas_size:
                # Never stretch model textures; a mismatch is invalid source data.
                raise ValueError(f'PNG/Atlas size mismatch {name}: {tex.size} != {atlas_size}')
        sheets[name] = tex
    textures = {}
    for name, info in regions.items():
        sheet = sheets[info['page']]
        x, y = (int(s) for s in info['xy'].split(','))
        w, h = (int(s) for s in info['size'].split(','))
        rotate = info.get('rotate', 'false').lower()
        deg = 90 if rotate == 'true' else (0 if rotate == 'false' else int(rotate))
        pw, ph = (h, w) if deg % 180 else (w, h)
        if min(x, y, w, h) < 0 or x+pw > sheet.width or y+ph > sheet.height:
            raise ValueError(f'Invalid atlas region {name}')
        piece = sheet.crop((x, y, x+pw, y+ph))
        if deg:
            piece = piece.rotate(-deg, expand=True, resample=Image.Resampling.BICUBIC)
        ow, oh = (int(s) for s in info.get('orig', f'{w},{h}').split(','))
        ox, oy = (int(s) for s in info.get('offset', '0,0').split(','))
        if ow < w or oh < h or ox < 0 or oy < 0 or ox+w > ow or oy+h > oh:
            raise ValueError(f'Invalid region trim {name}')
        full = Image.new('RGBA', (ow, oh))
        full.paste(piece, (ox, oh-h-oy))
        textures[name] = np.asarray(full).copy() if ARRAY_RENDER else full
    return textures


def _smooth(t):
    t = max(0., min(1., t))
    return t*t*t*(10 + t*(-15+6*t))



def _cv_triangle(canvas, image, src, dest, alpha):
    ih, iw = image.shape[:2]
    a = np.asarray(src,np.float32)
    b = np.asarray(dest,np.float32)
    if abs(float(np.linalg.det(np.stack([a[1]-a[0],a[2]-a[0]])))) < 1e-5:
        return
    hh, ww = canvas.shape[:2]
    x0 = max(0, math.floor(float(b[:,0].min()))-1)
    x1 = min(ww, math.ceil(float(b[:,0].max()))+2)
    y0 = max(0, math.floor(float(b[:,1].min()))-1)
    y1 = min(hh, math.ceil(float(b[:,1].max()))+2)
    if x0 >= x1 or y0 >= y1:
        return
    mat = cv2.getAffineTransform(a,b)
    mat[0,2] -= x0
    mat[1,2] -= y0
    patch = cv2.warpAffine(image,mat,(x1-x0,y1-y0),
                           flags=cv2.INTER_LINEAR,borderMode=cv2.BORDER_CONSTANT,
                           borderValue=(0,0,0,0)).astype(np.float32)
    mask = np.zeros((y1-y0,x1-x0),np.uint8)
    cv2.fillConvexPoly(mask,np.rint(b-[x0,y0]).astype(np.int32),255)
    opacity = (patch[:,:,3]/255.0)*(mask/255.0)*alpha
    target = canvas[y0:y1,x0:x1]
    target[:,:,:3] = patch[:,:,:3]*opacity[:,:,None] + target[:,:,:3]*(1-opacity[:,:,None])
    target[:,:,3] = opacity*255 + target[:,:,3]*(1-opacity)


def _pil_triangle(canvas, image, src, dst, alpha):
    # Self-contained fallback: inverse affine warp + triangle mask.
    sx0,sy0 = src[0]; sx1,sy1 = src[1]; sx2,sy2 = src[2]
    x0,y0 = dst[0]; x1,y1 = dst[1]; x2,y2 = dst[2]
    determinant = (x1-x0)*(y2-y0)-(x2-x0)*(y1-y0)
    if abs(determinant) < 1e-5:
        return
    a = ((sx1-sx0)*(y2-y0)-(sx2-sx0)*(y1-y0))/determinant
    b = ((sx2-sx0)*(x1-x0)-(sx1-sx0)*(x2-x0))/determinant
    d = ((sy1-sy0)*(y2-y0)-(sy2-sy0)*(y1-y0))/determinant
    e = ((sy2-sy0)*(x1-x0)-(sy1-sy0)*(x2-x0))/determinant
    c = sx0-a*x0-b*y0
    f = sy0-d*x0-e*y0
    rx0 = max(0,math.floor(min(x0,x1,x2))-1)
    rx1 = min(canvas.width,math.ceil(max(x0,x1,x2))+2)
    ry0 = max(0,math.floor(min(y0,y1,y2))-1)
    ry1 = min(canvas.height,math.ceil(max(y0,y1,y2))+2)
    if rx0>=rx1 or ry0>=ry1:
        return
    roi = image.transform((rx1-rx0,ry1-ry0),Image.Transform.AFFINE,
                          (a,b,a*rx0+b*ry0+c,d,e,d*rx0+e*ry0+f),
                          resample=Image.Resampling.BILINEAR)
    mask=Image.new('L',roi.size)
    drawer=ImageDraw.Draw(mask)
    drawer.polygon([(int(round(x-rx0)),int(round(y-ry0))) for x,y in dst],fill=255)
    opacity=roi.getchannel('A')
    opacity=Image.frombytes('L',roi.size,bytes(round(x*alpha) for x in opacity.getdata())) if alpha<.999 else opacity
    from PIL import ImageChops
    roi.putalpha(ImageChops.multiply(mask,opacity))
    canvas.alpha_composite(roi,(rx0,ry0))


class SpineFrameRenderer:
    """Pure frame source that can be tested independently from the Qt window."""
    def __init__(self, root: Path, model_name: str, settings: dict):
        self.root, self.name, self.settings = root, model_name, settings
        self.model = None
        self.textures = {}
        self.available = []
        self.seat_index = None
        self.bounds = None
        self._frame_cache = OrderedDict()
        self._frame_cache_bytes = 0
        self._frame_cache_budget = int(settings.get('frame_cache_mb',192)) * 1024 * 1024
        self._warm_positions = {}
        self._frames_rendered = 0
        self._cache_hits = 0
        self._disk_cache = None
        self._disk_bytes = 0
        self._disk_lock = threading.Lock()
        self._disk_write_jobs = set()
        self._disk_futures = {}
        self._disk_executor = ThreadPoolExecutor(max_workers=1,thread_name_prefix='velia-spine-disk')
        self._disk_budget = int(settings.get('disk_cache_mb', 1024))*1024*1024
        self._prebuffer_done = False
        self._prebuffer_total = 0
        self._prebuffer_done_frames = 0

    def load(self):
        path = self.root / (self.name+'.skel')
        if path.stat().st_size > MAX_SKEL_BYTES:
            raise ValueError('SKEL exceeds size limit')
        self.model = NativeModel(path.read_bytes(),parse)
        self.model.cache_limit = 4
        self.available = list(self.model.animations)
        self.textures = _read_images(self.root,self.name)
        self.seat_index = next((i for i,b in enumerate(self.model.bones)
                                if b.name == self.settings['seat_bone']),None)
        if not self.available or not self.textures:
            raise ValueError('Missing model animations or textures')
        points=[]
        # Measure common scale once, independent of pose / transition.
        for name in dict.fromkeys([self.settings['sit_animation'],self.settings['animation'],self.settings['click_animation']]):
            if name not in self.model.animations:
                continue
            d = float(self.model.animations[name]['duration'])
            for t in (0, d*.2, d*.5, d*.8):
                matrices, geometry, _ = self.model.frame(name,t)
                pivot = matrices[self.seat_index][4:6] if self.seat_index is not None else (0.,0.)
                points += [(x-pivot[0],y-pivot[1]) for g in geometry for x,y in g[2]]
        if points:
            self.bounds = (min(x for x,y in points),min(y for x,y in points),
                           max(x for x,y in points),max(y for x,y in points))
        self.model.cache.clear()
        if self.settings.get('disk_frame_cache', True):
            # Invalidate cached frames whenever the actual model, Atlas or PNG changes.
            digest = hashlib.sha256()
            for name in (self.name+'.skel', self.name+'.atlas'):
                digest.update((self.root/name).read_bytes())
            for filename in sorted(self.root.glob('*.png')):
                digest.update(filename.name.encode('utf-8'))
                digest.update(filename.read_bytes())
            digest.update(b'news-spine-v40-antialias-cache')
            self._disk_cache = self.root.parents[2] / 'local' / 'cache' / 'spine_frames' / digest.hexdigest()[:20]
            try:
                self._disk_cache.mkdir(parents=True, exist_ok=True)
                self._prune_disk_cache()
            except OSError:
                self._disk_cache = None
        return self.available

    def render_pil(self, animation: str, time_seconds: float, width: int, height: int,
                   news_edge: int, source_pose=None, transition_fraction=1.0, render_scale=1.0):
        duration=float(self.model.animations[animation]['duration'])
        pose = self.model.frame(animation, (time_seconds%duration) if duration>0 else 0)
        matrices,geom = pose[0],pose[1]
        pivot = matrices[self.seat_index][4:6] if self.seat_index is not None else (0.,0.)
        bound = self.bounds or (-150,-150,150,250)
        # Overlay margins ONLY expand the transparent clipping canvas.
        # Size/anchor use the original V36 news-banner reference frame and
        # remain invariant under overlay_top/bottom/left changes.
        banner_w = max(1.0, float(self.settings.get('_news_banner_width',
            width / max(.01, 1.0 - self.settings['overlay_left_fraction']))))
        banner_h = max(1.0, float(self.settings.get('_news_banner_height',
            news_edge - self.settings['overlay_top_px'] + 2)))
        ref_w = max(150.0, banner_w * 0.45)
        ref_edge = banner_h - 2.0
        ref_h = banner_h + 170.0
        base = min((ref_w-24.0)/max(1,bound[2]-bound[0]),
                   max(1.0,ref_edge-15.0)/max(1,bound[3]),
                   max(1.0,ref_h-ref_edge-12.0)/max(1,-bound[1]))
        scale = max(.001, base * self.settings['scale'])
        cx = banner_w * (0.55 + 0.45 * self.settings['horizontal_position']
                         - self.settings['overlay_left_fraction'])
        cy = news_edge + (self.settings['seat_offset_px'] + self.settings['vertical_offset_px']) * render_scale
        # No clip to the news image rectangle: legs naturally cross the bottom border.
        aa=int(self.settings.get('antialias_samples', 2))
        output = np.zeros((height*aa,width*aa,4),np.float32) if ARRAY_RENDER else Image.new('RGBA',(width*aa,height*aa))
        for g in geom:
            _,path,vertices,uv,tri,color,slot = g[:7]
            tex = self.textures.get(path)
            if tex is None:
                tex = self.textures.get(path.rsplit('/', 1)[-1])
            if tex is None:
                continue
            alpha=((int(color)&255)/255)*((int(slot)&255)/255)*(g[7] if len(g)>7 else 1)
            if alpha<.001:
                continue
            # RGB / alpha tint and draw order are inherited from the native pose evaluator.
            points=[((cx+(x-pivot[0])*scale)*aa,(cy-(y-pivot[1])*scale)*aa) for x,y in vertices]
            th,tw=(tex.shape[:2] if ARRAY_RENDER else (tex.height,tex.width))
            for i in range(0,len(tri)-2,3):
                ix=tri[i:i+3]
                if min(ix)<0 or max(ix)>=len(points) or max(ix)>=len(uv):
                    continue
                dst=[points[j] for j in ix]
                src=[(uv[j][0]*tw,uv[j][1]*th) for j in ix]
                if NUMBA_RENDER:
                    _jit_triangle(output,tex,
                                  src[0][0],src[0][1],src[1][0],src[1][1],src[2][0],src[2][1],
                                  dst[0][0],dst[0][1],dst[1][0],dst[1][1],dst[2][0],dst[2][1],alpha)
                elif FAST_RENDER:
                    _cv_triangle(output,tex,src,dst,alpha)
                else:
                    _pil_triangle(output,tex,src,dst,alpha)
        if ARRAY_RENDER:
            output = Image.fromarray(np.uint8(np.clip(output,0,255)), 'RGBA')
        if aa > 1:
            output = output.resize((width,height),Image.Resampling.LANCZOS)
        if self.settings['flip_horizontal']:
            output = output.transpose(Image.Transpose.FLIP_LEFT_RIGHT)
        return output,(pose[0],pose[1])


    def _disk_filename(self, key):
        if self._disk_cache is None:
            return None
        animation, frame, w, h, edge = key
        # Dimensions, scale/position/flip all affect pixels. Encode all layout
        # settings in key: never reuse a frame rendered under other preferences.
        relevant = tuple(self.settings.get(k) for k in (
            'scale','horizontal_position','vertical_offset_px','seat_offset_px',
            'flip_horizontal','seat_bone'))
        layout = hashlib.sha1(repr(relevant).encode('utf-8')).hexdigest()[:12]
        safe_anim = re.sub(r'[^a-zA-Z0-9_-]', '_', animation)[:48]
        return self._disk_cache / f'{layout}_{safe_anim}_{frame}_{w}x{h}_{edge}.png'

    def _prune_disk_cache(self):
        if self._disk_cache is None:
            return
        try:
            files = [f for f in self._disk_cache.glob('*.png') if f.is_file()]
            total = sum(f.stat().st_size for f in files)
            if total <= self._disk_budget:
                return
            # Delete oldest cached frames first; no source model files are touched.
            for f in sorted(files, key=lambda v: v.stat().st_mtime):
                size=f.stat().st_size
                f.unlink(missing_ok=True)
                total -= size
                if total <= int(self._disk_budget*0.9):
                    break
        except OSError:
            return

    def _load_disk(self, key):
        file = self._disk_filename(key)
        if file is None or not file.is_file():
            return None
        try:
            with Image.open(file) as img:
                if img.size != (key[2], key[3]):
                    return None
                return img.convert('RGBA')
        except (OSError, ValueError):
            return None

    @staticmethod
    def _write_disk(file, image):
        # Never block the animation render thread on PNG compression or I/O.
        temp = file.with_name(file.name + f'.{threading.get_ident()}.part')
        try:
            image.save(temp, format='PNG', compress_level=1)
            os.replace(temp, file)
        except OSError:
            try:
                temp.unlink(missing_ok=True)
            except OSError:
                pass

    def _schedule_disk_write(self, key, image):
        file = self._disk_filename(key)
        if file is None or file.exists() or file in self._disk_write_jobs:
            return
        # Critical for desktop-pet style playback: NEVER block the render
        # worker on slow storage. Keep completed futures pruned and defer writes
        # if the queue is busy. Frames remain valid in the in-memory LRU.
        for f, future in list(self._disk_futures.items()):
            if future.done():
                self._disk_futures.pop(f, None)
                self._disk_write_jobs.discard(f)
        if len(self._disk_futures) >= 12:
            return
        self._disk_write_jobs.add(file)
        job = self._disk_executor.submit(self._write_disk,file,image)
        self._disk_futures[file] = job

    def prebuffer(self, width, height, edge):
        """Warm initial seconds BEFORE starting a 60 Hz visible animation.

        A cold render is expensive. This method runs only on the worker and
        prepares the first second of idle + first part of click animation.
        Subsequent frames continue filling in the background on demand.
        """
        targets=[]
        for name, seconds in ((self.settings['animation'],self.settings['prebuffer_seconds']),
                              (self.settings['click_animation'],self.settings['prebuffer_click_seconds'])):
            if name not in self.model.animations:
                continue
            fps=self.settings['fps']
            duration=float(self.model.animations[name]['duration'])
            n=min(max(1,math.ceil(max(.001,duration)*fps)),max(1,int(seconds*fps)))
            targets.extend((name,i) for i in range(n))
        self._prebuffer_total=len(targets)
        for name,frame in targets:
            self._warm_one(name,frame,width,height,edge)
            self._prebuffer_done_frames += 1
        self._prebuffer_done=True
        return len(targets)

    def shutdown(self):
        self._disk_executor.shutdown(wait=False,cancel_futures=True)

    def _cache_key(self, animation, frame_number, width, height, edge):
        return (animation, int(frame_number), int(width), int(height), int(edge))

    def _cache_insert(self, key, image):
        cost = image.width * image.height * 4
        if cost > self._frame_cache_budget:
            return
        previous = self._frame_cache.pop(key, None)
        if previous is not None:
            self._frame_cache_bytes -= previous.width * previous.height * 4
        self._frame_cache[key] = image
        self._frame_cache_bytes += cost
        while self._frame_cache_bytes > self._frame_cache_budget and self._frame_cache:
            _, removed = self._frame_cache.popitem(last=False)
            self._frame_cache_bytes -= removed.width * removed.height * 4

    def render_cached(self, animation, time_seconds, width, height, edge):
        """Quantize animation pose to configured 60 Hz slots and reuse full-res RGBA."""
        fps = self.settings['fps']
        duration = float(self.model.animations[animation]['duration'])
        cycle = max(1, math.ceil(max(0.001, duration)*fps))
        frame = round(max(0., time_seconds) * fps) % cycle
        key = self._cache_key(animation, frame, width, height, edge)
        cached = self._frame_cache.get(key)
        if cached is not None:
            self._frame_cache.move_to_end(key)
            self._cache_hits += 1
            return cached, None
        image = self._load_disk(key)
        if image is not None:
            self._cache_insert(key, image)
            return image, None
        image, pose = self.render_pil(animation, frame / fps, width, height, edge, render_scale=1.0)
        self._frames_rendered += 1
        self._cache_insert(key, image)
        self._schedule_disk_write(key,image)
        return image, pose

    def _warm_one(self, animation, frame, width, height, edge):
        fps = self.settings['fps']
        key = self._cache_key(animation, frame, width, height, edge)
        if key in self._frame_cache:
            return
        image = self._load_disk(key)
        if image is None:
            image, _ = self.render_pil(animation, frame / fps, width, height, edge, render_scale=1.0)
            self._frames_rendered += 1
            self._schedule_disk_write(key,image)
        self._cache_insert(key, image)

    def render_and_preload(self, animation, time_seconds, width, height, edge,
                           prefetch_targets=()):
        """Legacy preload method; V39 playback calls render_cached directly.

        NativeModel is intentionally accessed from only one executor thread.
        Returning the requested image before the next task ensures the visible
        frame always has priority over speculative animation rendering.
        """
        key = self._cache_key(animation, round(max(0.,time_seconds)*self.settings['fps']) % max(1,math.ceil(max(.001,float(self.model.animations[animation]['duration']))*self.settings['fps'])), width, height, edge)
        was_cached = key in self._frame_cache
        image, pose = self.render_cached(animation, time_seconds, width, height, edge)
        # All speculative work is bounded. Cache reuse makes subsequent loops
        # cost only a lookup and memory copy, with no quality reduction.
        if self.settings.get('preload_enabled', True):
            fps = self.settings['fps']
            # Cold frames must appear promptly: warm fewer speculative frames
            # before returning to the GUI. Once cached, use idle time to fill.
            quota = self.settings['preload_frames_per_tick'] if was_cached else 0
            for name, frame in list(prefetch_targets)[:quota]:
                if name in self.model.animations:
                    cycle = max(1,math.ceil(max(.001,float(self.model.animations[name]['duration'])) * fps))
                    self._warm_one(name,frame % cycle,width,height,edge)
        return image, pose




# Fixed-coordinate sprite rendering decouples Spine meshes from QWidget geometry.
# One rasterized animation frame is reusable at any overlay margin or news size.
SPRITE_WIDTH = 640
SPRITE_HEIGHT = 768
SPRITE_PIVOT = (320.0, 370.0)
SPRITE_UNIT_SCALE = 1.5
SPRITE_BAKER_REVISION = 'v40-rotate-native-aa2'


class SpineSpriteRenderer(SpineFrameRenderer):
    def render_sprite(self, animation, time_seconds, antialias=2):
        if animation not in self.model.animations:
            raise ValueError('Unknown animation: ' + str(animation))
        duration = float(self.model.animations[animation]['duration'])
        matrices, geometry, *_ = self.model.frame(
            animation, time_seconds % duration if duration > 0 else 0.)
        pivot = matrices[self.seat_index][4:6] if self.seat_index is not None else (0., 0.)
        return self._raster_geometry(geometry, pivot, antialias)

    def render_dynamic(self, animation, time_seconds, joint_offsets, antialias=2, *, pose_override=None):
        """Render a physics-modified native weighted mesh, not cutout PNG parts."""
        from .core.affine import weighted
        duration = float(self.model.animations[animation]['duration'])
        base, geometry, *_ = self.model.frame(
            animation, time_seconds % duration if duration > 0 else 0., gpu=True)
        modified = joint_offsets.modified_matrices(pose_override if pose_override is not None else base)
        world_geom = []
        for region, path, weights, uv, tri, color, slot in geometry:
            world_geom.append((region,path,weighted(modified,weights),uv,tri,color,slot))
        pivot = modified[self.seat_index][4:6] if self.seat_index is not None else (0.,0.)
        expanded = bool(getattr(joint_offsets,'grab_held',False) or abs(getattr(joint_offsets,'root_angle',0.))>.35)
        size = (1024,1152) if expanded else (SPRITE_WIDTH,SPRITE_HEIGHT)
        self.dynamic_origin = (size[0]/2.,size[1]/2.) if expanded else SPRITE_PIVOT
        return self._raster_geometry(world_geom, pivot, antialias, size=size, origin=self.dynamic_origin)

    def _raster_geometry(self, geometry, pivot, antialias=2, *, size=None, origin=None):
        aa = int(antialias)
        if aa not in (1, 2):
            raise ValueError('antialias must be 1 or 2')
        width, height = size or (SPRITE_WIDTH, SPRITE_HEIGHT)
        origin = origin or SPRITE_PIVOT
        output = np.zeros((height*aa, width*aa, 4), np.float32) if ARRAY_RENDER else Image.new('RGBA', (width*aa, height*aa))
        for g in geometry:
            _, path, vertices, uv, tri, color, slot = g[:7]
            tex = self.textures.get(path)
            if tex is None:
                tex = self.textures.get(path.rsplit('/', 1)[-1])
            if tex is None:
                continue
            alpha = ((int(color) & 255)/255)*((int(slot) & 255)/255)*(g[7] if len(g)>7 else 1)
            if alpha < 0.001:
                continue
            points = [((origin[0]+(x-pivot[0])*SPRITE_UNIT_SCALE)*aa,
                       (origin[1]-(y-pivot[1])*SPRITE_UNIT_SCALE)*aa)
                      for x, y in vertices]
            th, tw = tex.shape[:2] if ARRAY_RENDER else (tex.height, tex.width)
            for i in range(0, len(tri)-2, 3):
                ix = tri[i:i+3]
                if min(ix) < 0 or max(ix) >= len(points) or max(ix) >= len(uv):
                    continue
                dst = [points[j] for j in ix]
                src = [(uv[j][0]*tw, uv[j][1]*th) for j in ix]
                if NUMBA_RENDER:
                    _jit_triangle(output, tex,
                                  src[0][0], src[0][1], src[1][0], src[1][1], src[2][0], src[2][1],
                                  dst[0][0], dst[0][1], dst[1][0], dst[1][1], dst[2][0], dst[2][1], alpha)
                elif FAST_RENDER:
                    _cv_triangle(output, tex, src, dst, alpha)
                else:
                    _pil_triangle(output, tex, src, dst, alpha)
        if ARRAY_RENDER:
            output = Image.fromarray(np.uint8(np.clip(output, 0, 255)), 'RGBA')
        if aa != 1:
            output = output.resize((width, height), Image.Resampling.LANCZOS)
        return output


def model_fingerprint(root, name):
    digest = hashlib.sha256(SPRITE_BAKER_REVISION.encode('ascii'))
    pages, _ = _read_atlas(Path(root) / (name+'.atlas'))
    for filename in [name+'.skel', name+'.atlas', *sorted(pages)]:
        digest.update(filename.encode('utf-8'))
        digest.update((Path(root)/filename).read_bytes())
    return digest.hexdigest()[:20]


def sprite_cache_root(root, name):
    # Stored alongside the model (a user-editable data location), separate from
    # the news text and effects configuration.
    return Path(root) / 'frames' / model_fingerprint(root, name)
