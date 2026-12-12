"""Velia V40: high-quality Spine sprite player.

Spine 3.8 poses are baked off the UI thread. Playback only composites
precomputed RGBA sprites: there is no mesh rasterization in paintEvent.
No interpolation between animations; explicit Sit -> Interact -> Sit.
"""
from __future__ import annotations

import json
import hashlib
import re
import math
import threading
import time
from collections import OrderedDict
from pathlib import Path

from PySide6.QtCore import QEvent, Qt, QTimer, QRectF
from PySide6.QtGui import QImage, QPainter, QBitmap, QRegion
from PySide6.QtWidgets import QWidget

from .settings import load_spine_settings, SPRITE_PIVOT, sprite_cache_root

FPS_DEFAULT = 60

def _frame_image(path):
    image=QImage(str(path))
    if image.isNull() and path.suffix=='.webp':
        # Qt distributions without the WebP plugin use existing Pillow runtime.
        from PIL import Image
        with Image.open(path) as im:
            rgba=im.convert('RGBA')
            image=QImage(rgba.tobytes(),rgba.width,rgba.height,rgba.width*4,QImage.Format_RGBA8888).copy()
    return image



class _SpriteBank:
    """Thread-safe per-frame image bank. Worker never touches QWidget/QPixmap."""
    def __init__(self, root: Path, model_name: str, settings: dict):
        self.root, self.model_name, self.settings = root, model_name, settings
        self.cache = sprite_cache_root(root, model_name, settings)
        self.frames = OrderedDict()
        self._disk_frames = {}
        self._read_requests = OrderedDict()
        self._read_event = threading.Event()
        self._reader = None
        self._union = None
        self.durations = {}
        self.complete = set()
        self.preview = None
        self.error = None
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread = None
        self._bytes = 0
        self._max_bytes = int(settings.get('sprite_cache_mb', 768))*1024*1024
        self._loaded = threading.Event()

    def start(self):
        self._thread = threading.Thread(target=self._run, name='velia-spine-sprite-bank', daemon=True)
        self._thread.start()
        self._reader = threading.Thread(target=self._read_disk, name='velia-spine-cache-reader', daemon=True)
        self._reader.start()

    def stop(self):
        self._stop.set()
        self._read_event.set()
        # No blocking join on close; thread checks stop between frames.

    def snapshot(self, name, index):
        key = (name, index)
        with self._lock:
            result = self.frames.get(key)
            if result is not None:
                self.frames.move_to_end(key)
            elif key in self._disk_frames:
                # Disk work is never performed on the GUI thread. Prefetch
                # upcoming indices so playback can resume after a cache miss.
                count=max(1,math.ceil(self.durations.get(name,0)*self.settings['fps']))
                for i in range(9):
                    k=(name,(index+i)%count)
                    if k not in self.frames and k in self._disk_frames:
                        self._read_requests[k]=None
                while len(self._read_requests)>64:
                    self._read_requests.popitem(last=False)
                self._read_event.set()
            return result

    def is_ready(self, name):
        with self._lock:
            return name in self.complete

    def _offer(self, anim, index, image, x, y, *, evict=False):
        # QImage is reentrant and implicitly shared. Construct it in the worker;
        # QWidget only reads a copy after the lock is released.
        if image.isNull():
            return
        size = image.sizeInBytes()
        with self._lock:
            key = (anim, index)
            if key in self.frames or size>self._max_bytes:
                return
            if evict:
                while self.frames and self._bytes+size>self._max_bytes:
                    _, (old, _, _) = self.frames.popitem(last=False)
                    self._bytes -= old.sizeInBytes()
            if self._bytes + size > self._max_bytes:
                return
            self.frames[key] = (image, x, y)
            self._bytes += size

    def _remember_disk(self, anim, index, path, image, x, y):
        with self._lock:
            self._disk_frames[(anim,index)]=(path,x,y)
        self._offer(anim,index,image,x,y)
        if anim==self.settings['animation'] and index==0 and self.preview is None:
            self.preview=(image,x,y)
        if self._union is not None:
            painter=QPainter(self._union)
            painter.drawImage(x,y,image)
            painter.end()

    def _read_disk(self):
        while not self._stop.is_set():
            self._read_event.wait(.25)
            if self._stop.is_set():
                return
            while not self._stop.is_set():
                with self._lock:
                    if not self._read_requests:
                        self._read_event.clear()
                        break
                    key,_=self._read_requests.popitem(last=False)
                    entry=self._disk_frames.get(key)
                    cached=key in self.frames
                if entry is None or cached:
                    continue
                path,x,y=entry
                self._offer(*key,_frame_image(path),x,y,evict=True)

    def _save_union(self):
        if self._union is None or self._stop.is_set():
            return
        self.cache.mkdir(parents=True,exist_ok=True)
        tmp=self.cache/'silhouette.tmp.png'
        if self._union.save(str(tmp)):
            tmp.replace(self.cache/'silhouette.png')

    def _animation_folder(self, anim):
        # Spine animation paths may contain slashes, Unicode, or Windows
        # reserved names. Keep existing simple cache names backward compatible.
        if '-' not in self.cache.name and re.fullmatch(r'[A-Za-z0-9_-]+',anim) and anim.upper() not in (
                'CON','PRN','AUX','NUL',*(f'COM{i}' for i in range(1,10)),*(f'LPT{i}' for i in range(1,10))):
            return self.cache / anim
        return self.cache / ('track-'+hashlib.sha256(anim.encode('utf-8')).hexdigest())

    def _load_existing(self, anim, count):
        folder = self._animation_folder(anim)
        metadata = folder / 'index.json'
        try:
            items = json.loads(metadata.read_text(encoding='utf-8'))
            if len(items) != count:
                return False
            for i, item in enumerate(items):
                if self._stop.is_set():
                    return False
                path=folder / f'{i:04d}.webp'
                if not path.is_file(): path=folder / f'{i:04d}.png'
                qimage = _frame_image(path)
                if qimage.isNull():
                    return False
                self._remember_disk(anim,i,path,qimage,int(item['x']),int(item['y']))
            self._save_union()
            with self._lock:
                self.complete.add(anim)
            return True
        except (OSError, ValueError, KeyError, TypeError):
            return False

    def _bake(self, renderer, anim, count, fps):
        folder = self._animation_folder(anim)
        folder.mkdir(parents=True, exist_ok=True)
        items = []
        for i in range(count):
            if self._stop.is_set():
                return
            img = renderer.render_sprite(anim, i / fps, antialias=self.settings['antialias_samples'])
            bbox = img.getbbox()
            if bbox is None:
                bbox = (0, 0, 1, 1)
            x0, y0, x1, y1 = bbox
            x0 = max(0, x0 - 3)
            y0 = max(0, y0 - 3)
            x1 = min(img.width, x1 + 3)
            y1 = min(img.height, y1 + 3)
            cropped = img.crop((x0, y0, x1, y1))
            dest = folder / f'{i:04d}.webp'
            tmp = folder / f'{i:04d}.tmp'
            try:
                cropped.save(tmp, format='WEBP', lossless=True, quality=80, method=1, exact=True)
            except (OSError, ValueError):
                dest=folder / f'{i:04d}.png'
                cropped.save(tmp,format='PNG',compress_level=6)
            tmp.replace(dest)
            self._remember_disk(anim,i,dest,_frame_image(dest),x0,y0)
            items.append({'x': x0, 'y': y0})
            if i==0:
                self._save_union()
            # Yield after a bake frame; GUI paint has priority.
            time.sleep(.001)
        temp = folder / 'index.json.tmp'
        temp.write_text(json.dumps(items, separators=(',', ':')), encoding='utf-8')
        temp.replace(folder / 'index.json')
        self._save_union()
        with self._lock:
            self.complete.add(anim)

    def _run(self):
        try:
            root = self.root
            name = self.model_name
            fps = int(self.settings.get('fps', FPS_DEFAULT))
            names = list(dict.fromkeys((
                self.settings.get('animation', 'Sit'),
                self.settings.get('click_animation', 'Interact'),
                self.settings.get('standing_animation', 'Relax'),
                self.settings.get('walking_animation', 'Move'),
                self.settings.get('sit_animation', 'Sit'))))
            manifest_path = self.cache / 'manifest.json'
            if QImage(str(self.cache/'silhouette.png')).isNull() or not manifest_path.is_file():
                self._union=QImage(640,768,QImage.Format_ARGB32_Premultiplied)
                self._union.fill(Qt.transparent)
            try:
                manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
                if (manifest.get('fps') == fps and
                        manifest.get('antialias_samples') == self.settings['antialias_samples']):
                    tracks = manifest.get('animations', {})
                    for anim in names:
                        if anim in tracks:
                            details = tracks[anim]
                            self.durations[anim] = float(details['duration'])
                            self._load_existing(anim, int(details['frames']))
            except (OSError, ValueError, KeyError, TypeError):
                pass
            if all(self.is_ready(anim) for anim in names):
                self._loaded.set()
                return  # Pure sprite playback: never import rasterizer or JIT!
            # New/custom assets fall back to one-time background baking.
            from .frames import SpineSpriteRenderer
            model = SpineSpriteRenderer(root, name, dict(self.settings, disk_frame_cache=False))
            animations = model.load()
            for anim in names:
                if anim in animations:
                    self.durations[anim] = float(model.model.animations[anim]['duration'])
            self._loaded.set()
            for anim in names:
                if self._stop.is_set():
                    break
                if anim not in self.durations or self.is_ready(anim):
                    continue
                count = max(1, math.ceil(self.durations[anim] * fps))
                if not self._load_existing(anim, count):
                    self._bake(model, anim, count, fps)
            if all(self.is_ready(anim) for anim in names):
                manifest_path.write_text(json.dumps({
                    'fps': fps, 'antialias_samples': self.settings['antialias_samples'],
                    'animations': {a: {'duration': self.durations[a],
                                       'frames': max(1, math.ceil(self.durations[a]*fps))}
                                   for a in names}}, separators=(',', ':')), encoding='utf-8')
        except Exception as exc:
            self.error = f'{type(exc).__name__}: {exc}'
            self._loaded.set()
            print('[Velia Spine V40] Frame preparation error:', self.error)


class SpineNewsOverlay(QWidget):
    """Fast alpha overlay: 60 Hz clock, zero rasterization in GUI thread."""

    def __init__(self, editorial_panel, news_widget, news_dir):
        super().__init__(editorial_panel)
        self.news_widget = news_widget
        self.settings = load_spine_settings(news_dir)
        self.settings['render_scale'] = 1.0
        self.settings['antialias_samples'] = int(self.settings.get('antialias_samples', 2))
        self.settings['sprite_cache_mb'] = int(self.settings.get('sprite_cache_mb', 768))
        self._animation = self.settings['animation']
        self._start_time = time.monotonic()
        self._return_at = None
        self._queued_interaction = False
        self._playback_started = False
        self._last_frame = None
        self._draw_item = None
        self._pointer_down = None
        self._bank = None
        self._poster = None
        self._silhouette = QImage()
        self._mask_loaded = False
        self._mask_stamp = None
        self._last_mask_check = 0.
        self._scene_scale = 1.0
        self._anchor = (0., 0.)
        self._last_mask_key = None
        self._last_mask_time = 0.0
        self._news_banner = QRectF()
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_NoSystemBackground, True)
        self.setAttribute(Qt.WA_TransparentForMouseEvents, False)
        self.setStyleSheet('background:transparent;border:none;')
        self.news_widget._spine_click_handler = self
        news_widget.installEventFilter(self)
        editorial_panel.installEventFilter(self)
        self._timer = QTimer(self)
        self._timer.setTimerType(Qt.PreciseTimer)
        self._timer.setInterval(max(1, round(1000 / self.settings['fps'])))
        self._timer.timeout.connect(self._tick)
        if not self.settings['enabled']:
            self.hide()
            return
        model_root = Path(news_dir) / 'effects' / 'spinedisplay'
        model_name = self.settings['model']
        if not (model_root / (model_name + '.skel')).is_file():
            self.hide()
            return
        try:
            self._bank = _SpriteBank(model_root, model_name, self.settings)
            preview_file = self._bank.cache / 'preview.png'
            self._silhouette = QImage(str(self._bank.cache / 'silhouette.png'))
            if self._silhouette.isNull():
                # A new model's empty transparent overlay must not swallow
                # clicks on the news or player while its first mask bakes.
                self.setMask(QRegion(0,0,1,1))
            if preview_file.is_file():
                p = QImage(str(preview_file))
                if not p.isNull():
                    self._poster = (p, 0, 0)
            # Also support a general fallback preview for models without a cache.
            if self._poster is None:
                p = QImage(str(model_root / (model_name + '_preview.png')))
                if not p.isNull():
                    self._poster = (p, 0, 0)
            self._draw_item = self._poster
            self._bank.start()
            self._timer.start()
            QTimer.singleShot(0, self.reposition)
        except Exception as exc:
            print('[Velia Spine V40] Disabled:', exc)
            self.hide()

    def reposition(self):
        if not self.parentWidget() or self._bank is None:
            return
        rect = self.news_widget.geometry()
        if not rect.isValid():
            return
        top = self.settings['overlay_top_px']
        bottom = max(self.settings['overflow_px'], self.settings['overlay_bottom_px'])
        left = self.settings['overlay_left_fraction']
        self.setGeometry(rect.x() + int(rect.width()*left), rect.y()-top,
                         max(160, int(rect.width()*(1-left))),
                         rect.height()+top+bottom)
        # IMPORTANT: only the user-controlled `scale` changes model size.
        # Overlay margins do not enter this formula.
        self._scene_scale = max(.01, self.settings['scale'] * 1.20 * (rect.height()/350.0))
        self._anchor = (
            rect.x() + rect.width()*(.55+.45*self.settings['horizontal_position']) - self.x(),
            rect.y()+rect.height()+self.settings['seat_offset_px']+
            self.settings['vertical_offset_px'] - self.y(),
        )
        self._news_banner = QRectF(rect.x()-self.x(), rect.y()-self.y(), rect.width(), rect.height())
        self.raise_()
        self._apply_silhouette_mask()
        self.update()

    def _apply_silhouette_mask(self):
        """One static union mask for all frames; no per-frame OS mask rebuilding."""
        if self._silhouette.isNull() or self.width() <= 0 or self.height() <= 0:
            return
        canvas = QImage(self.size(), QImage.Format_ARGB32_Premultiplied)
        canvas.fill(Qt.transparent)
        painter = QPainter(canvas)
        painter.setRenderHint(QPainter.SmoothPixmapTransform, True)
        s = self._scene_scale
        ax, ay = self._anchor
        if self.settings['flip_horizontal']:
            painter.translate(2*ax, 0)
            painter.scale(-1, 1)
        bounds = QRectF(ax-SPRITE_PIVOT[0]*s, ay-SPRITE_PIVOT[1]*s,
                        self._silhouette.width()*s, self._silhouette.height()*s)
        painter.drawImage(bounds, self._silhouette)
        painter.end()
        bitmap = QBitmap.fromImage(canvas.createAlphaMask())
        if not bitmap.isNull():
            self.setMask(bitmap)
            self._mask_loaded = True

    def eventFilter(self, obj, event):
        if obj in (self.news_widget, self.parentWidget()) and event.type() in (
                QEvent.Resize, QEvent.Move, QEvent.Show):
            QTimer.singleShot(0, self.reposition)
        return super().eventFilter(obj, event)

    def _local_news_point(self, point):
        return self.news_widget.mapFrom(self, point)

    def _image_point(self, point):
        item = self._draw_item
        if item is None:
            return None
        img, left, top = item
        if self._scene_scale <= 0:
            return None
        x = (point.x()-self._anchor[0])/self._scene_scale + SPRITE_PIVOT[0]
        y = (point.y()-self._anchor[1])/self._scene_scale + SPRITE_PIVOT[1]
        if self.settings['flip_horizontal']:
            x = SPRITE_PIVOT[0]*2 - x
        ix, iy = int(x-left), int(y-top)
        if 0 <= ix < img.width() and 0 <= iy < img.height():
            return img, ix, iy
        return None

    def _model_hit_local(self, point):
        if self._draw_item is None:
            return False
        news_point = self._local_news_point(point)
        if any(zone.contains(news_point) for zone in self.news_widget._arrow_zones()):
            return False
        found = self._image_point(point)
        return bool(found and found[0].pixelColor(found[1],found[2]).alpha() > 28)

    def hit_at_news(self, point):
        if not self.isVisible():
            return False
        return self._model_hit_local(self.mapFrom(self.news_widget, point))

    def trigger_interact(self):
        if self._bank is None:
            return False
        self._interact()
        return True

    def _interact(self):
        if self._bank is None:
            return
        if not self.settings.get('_has_click',True):
            return
        if not self._bank.is_ready(self.settings['click_animation']):
            self._queued_interaction = True
            return
        self._queued_interaction = False
        self._animation = self.settings['click_animation']
        self._start_time = time.monotonic()
        duration = self._bank.durations.get(self._animation, 0)
        self._return_at = self._start_time + max(.001, duration/self.settings['animation_speed'])
        self._last_frame = None
        self._tick()

    def _tick(self):
        if self._bank is None or not self.isVisible():
            return
        mask_path=self._bank.cache/'silhouette.png'
        check_now=time.monotonic()
        if (not getattr(self,'_live_show',False) and
                check_now-self._last_mask_check >= self.settings['hit_mask_interval_ms']/1000.):
            self._last_mask_check=check_now
            try:
                stamp=mask_path.stat().st_mtime_ns
                if stamp!=self._mask_stamp:
                    image=QImage(str(mask_path))
                    if not image.isNull():
                        self._silhouette=image
                        self._mask_stamp=stamp
                        self._apply_silhouette_mask()
            except OSError:
                pass
        if self._queued_interaction and self._bank.is_ready(self.settings['click_animation']):
            self._interact()
        if not self._bank.is_ready(self._animation):
            # Keep the crisp static preview visible. Never stall the GUI to
            # wait for a model, network, disk, compilation or a frame buffer.
            if self._draw_item is None and self._bank.preview:
                self._draw_item = self._bank.preview
                self.update()
            return
        now = time.monotonic()
        if not self._playback_started:
            self._start_time = now
            self._playback_started = True
        if self._return_at is not None and now >= self._return_at:
            self._animation = self.settings['animation']
            self._start_time = now
            self._return_at = None
            self._last_frame = None
        fps = self.settings['fps']
        duration = max(.001, self._bank.durations.get(self._animation, 1.0))
        elapsed = ((now-self._start_time)*self.settings['animation_speed'] +
                   (self.settings['start_time_seconds'] if self._return_at is None else 0))
        frame = int(elapsed*fps) % max(1,math.ceil(duration*fps))
        key = self._animation, frame
        if key == self._last_frame:
            return
        item = self._bank.snapshot(*key)
        if item is None:
            return
        self._draw_item = item
        self._last_frame = key
        self.update()

    def paintEvent(self, event):
        item = self._draw_item
        if item is None:
            return
        image, x0, y0 = item
        s = self._scene_scale
        if s <= 0:
            return
        ax, ay = self._anchor
        p = QPainter(self)
        p.setRenderHint(QPainter.SmoothPixmapTransform, True)
        p.setRenderHint(QPainter.Antialiasing, True)
        if self.settings['flip_horizontal']:
            p.translate(2*ax, 0)
            p.scale(-1, 1)
        rect = QRectF(ax+(x0-SPRITE_PIVOT[0])*s,
                      ay+(y0-SPRITE_PIVOT[1])*s,
                      image.width()*s, image.height()*s)
        p.drawImage(rect,image)
        p.end()

    def mousePressEvent(self,event):
        if event.button() == Qt.LeftButton:
            p = event.position().toPoint()
            self._pointer_down = (p, self._model_hit_local(p))
            event.accept()
        else:
            event.ignore()

    def mouseReleaseEvent(self,event):
        if event.button() != Qt.LeftButton or self._pointer_down is None:
            event.ignore()
            return
        initial, on_model = self._pointer_down
        self._pointer_down = None
        point = event.position().toPoint()
        drag = point.x()-initial.x()
        if abs(drag) > 44 and self._news_banner.contains(initial):
            self.news_widget.move_to(self.news_widget._target+(-1 if drag>0 else 1))
        elif on_model:
            self._interact()
        else:
            news_point = self._local_news_point(point)
            if self.news_widget.rect().contains(news_point):
                zones = self.news_widget._arrow_zones()
                if zones[0].contains(news_point):
                    self.news_widget.move_to(self.news_widget._target-1)
                elif zones[1].contains(news_point):
                    self.news_widget.move_to(self.news_widget._target+1)
                else:
                    self.news_widget.activate_at(news_point)
        event.accept()

    def mouseMoveEvent(self,event):
        self.setCursor(Qt.PointingHandCursor if self._model_hit_local(event.position().toPoint()) else Qt.ArrowCursor)
        event.accept()

    def wheelEvent(self,event):
        p = self._local_news_point(event.position().toPoint())
        if self.news_widget.rect().contains(p):
            delta = event.angleDelta().x() or event.angleDelta().y()
            if delta and len(self.news_widget.entries)>1:
                self.news_widget.move_to(self.news_widget._target+(-1 if delta>0 else 1))
                event.accept()
                return
        event.ignore()

    def closeEvent(self,event):
        self._timer.stop()
        if self._bank is not None:
            self._bank.stop()
        super().closeEvent(event)
