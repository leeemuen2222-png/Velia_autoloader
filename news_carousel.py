"""Velia news carousel. Local files only; safe when news/ does not exist.

The canvas is always fully painted. Transitions blend two FULL-BLEED layers;
image parallax/zoom is performed by cropping the source, never by moving the
whole card offscreen. This prevents exposing the light parent/background.
"""
from __future__ import annotations

import json
from pathlib import Path

from PySide6.QtCore import QEasingCurve, Property, QElapsedTimer, QPropertyAnimation, QPoint, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QLinearGradient, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import QSizePolicy, QWidget

MAX_ARTICLES = 3
MAX_MANIFEST_SIZE = 128 * 1024
MAX_IMAGE_SIZE = 12 * 1024 * 1024
DEFAULT_DURATION = 560
DEFAULT_INTERVAL = 6500


def _local_image(directory: Path, image_name: str):
    if not image_name:
        return None
    base = (directory / 'images').resolve()
    candidate = (base / str(image_name)).resolve()
    try:
        if (candidate.is_file() and candidate.is_relative_to(base)
                and candidate.suffix.lower() in ('.png', '.jpg', '.jpeg', '.webp')
                and candidate.stat().st_size <= MAX_IMAGE_SIZE):
            return candidate
    except (OSError, ValueError):
        pass
    return None


def _offset(value):
    """Pixel offset; accepts [x,y] or {x,y} and prevents runaway placement."""
    if isinstance(value, dict):
        value = (value.get('x', 0), value.get('y', 0))
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        return (0, 0)
    try:
        return tuple(max(-600, min(600, int(v))) for v in value)
    except (ValueError, TypeError, OverflowError):
        return (0, 0)


def _read_details(entry, directory):
    raw = entry.get('details', {})
    if not isinstance(raw, dict):
        raw = {}
    body = raw.get('body', [])
    if isinstance(body, str):
        body = [body]
    if not isinstance(body, list):
        body = []
    sections = raw.get('sections', [])
    if not isinstance(sections, list):
        sections = []
    sections = [{'heading': str(v.get('heading', ''))[:120],
                 'text': str(v.get('text', ''))[:4000]}
                for v in sections[:12] if isinstance(v, dict)]
    return {'title': str(raw.get('title') or entry.get('title', ''))[:200],
            'lead': str(raw.get('lead', ''))[:1000],
            'body': [str(v)[:5000] for v in body[:30]],
            'sections': sections,
            'image_path': _local_image(directory, str(raw.get('image') or entry.get('image', '')))}


def load_news_entries(directory: Path):
    """Load three stable slots and keep per-slide positioning and news details."""
    manifest = directory / 'news.json'
    try:
        if not manifest.is_file() or manifest.stat().st_size > MAX_MANIFEST_SIZE:
            return []
        payload = json.loads(manifest.read_text(encoding='utf-8'))
    except (OSError, ValueError, UnicodeError):
        return []
    entries = payload.get('articles') if isinstance(payload, dict) else None
    if not isinstance(entries, list):
        return []
    result = []
    valid_slots = {f'slot{i}' for i in range(1, MAX_ARTICLES+1)}
    for entry in entries:
        if not isinstance(entry, dict) or entry.get('visible') is False:
            continue
        slot = str(entry.get('id', '')).strip()
        if slot not in valid_slots or any(x['id'] == slot for x in result):
            continue
        title = str(entry.get('title', '')).strip()[:95]
        if not title:
            continue
        raw_offset = entry.get('offset', {})
        if not isinstance(raw_offset, dict):
            raw_offset = {}
        extra = entry.get('extra_text', {})
        if isinstance(extra, str):
            extra = {'text': extra}
        if not isinstance(extra, dict):
            extra = {}
        try:
            font_size = max(9, min(26, int(extra.get('font_size', 12))))
        except (ValueError, TypeError, OverflowError):
            font_size = 12
        color = str(extra.get('color', '#D6E5F5'))
        if not QColor(color).isValid():
            color = '#D6E5F5'
        result.append({
            'id': slot, 'title': title,
            'subtitle': str(entry.get('subtitle', ''))[:240],
            'tag': str(entry.get('tag', ''))[:60],
            'date': str(entry.get('date', ''))[:24],
            'image_path': _local_image(directory, str(entry.get('image', ''))),
            'offset': {key: _offset(raw_offset.get(key)) for key in ('tag', 'title', 'subtitle', 'extra_text')},
            'base_offset': _offset(raw_offset),
            'extra_text': {'text': str(extra.get('text', ''))[:350],
                           'font_size': font_size, 'color': color},
            'details': _read_details(entry, directory),
        })
    return sorted(result, key=lambda e: int(e['id'][-1]))[:MAX_ARTICLES]


def load_news_effects(directory: Path):
    path = directory / 'effects' / 'presets.json'
    try:
        from velia_spine.config_split import merged
        settings = merged(path.parent)
        if not isinstance(settings, dict):
            return {}
    except (OSError, ValueError, UnicodeError):
        return {}
    try:
        duration = max(320, min(900, int(settings.get('duration_ms', DEFAULT_DURATION))))
        tilt = max(0.0, min(0.20, float(settings.get('tilt_strength', 0.075))))
        interval = max(3000, min(60000, int(settings.get('auto_advance_ms', DEFAULT_INTERVAL))))
    except (ValueError, TypeError, OverflowError):
        return {}
    return {'duration_ms': duration, 'tilt_strength': tilt,
            'auto_advance_ms': interval,
            'auto_play': settings.get('auto_play', True) is not False}


class NewsCarousel(QWidget):
    """Hardware-independent animated banner, with full-bleed transition.

    Every transition paints two opaque full-size frames into the same rounded
    clipping region. No moving widget, translucent base, or blank-frame flash.
    """
    indexChanged = Signal(int)
    articleActivated = Signal(object)

    def __init__(self, entries, effects=None, parent=None, directory=None):
        super().__init__(parent)
        self.entries = list(entries[:MAX_ARTICLES])
        effects = effects or {}
        self.setMinimumHeight(292)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setAttribute(Qt.WA_OpaquePaintEvent, False)
        self.setCursor(Qt.PointingHandCursor if self.entries else Qt.ArrowCursor)
        self._day = False
        self._index = 0
        self._target = 0
        self._progress = 1.0
        self._direction = 1
        self._pressed = None
        self._hover_arrow = 0
        self._tilt = float(effects.get('tilt_strength', 0.075))
        self._pixmaps = {}
        for item in self.entries:
            path = item.get('image_path')
            if path not in self._pixmaps:
                self._pixmaps[path] = QPixmap(str(path)) if path else QPixmap()
        self._fallback = QPixmap()
        if directory is not None:
            path = _local_image(Path(directory), 'default.png')
            if path:
                self._fallback = QPixmap(str(path))
        self._animation = QPropertyAnimation(self, b'animationProgress', self)
        self._animation.setDuration(int(effects.get('duration_ms', DEFAULT_DURATION)))
        self._animation.setEasingCurve(QEasingCurve.InOutCubic)
        self._animation.finished.connect(self._animation_finished)
        self._timer = QTimer(self)
        self._timer.setSingleShot(False)
        self._timer.setInterval(int(effects.get('auto_advance_ms', DEFAULT_INTERVAL)))
        self._timer.timeout.connect(self._advance)
        self._auto_play = effects.get('auto_play', True) is not False
        self._wheel_gate = QElapsedTimer()
        self._wheel_gate.start()
        self.setAccessibleName('新闻轮播' if self.entries else '新闻背景')
        # Deliberately omit all text, arrows and controls when news is empty.

    def set_theme(self, is_day):
        self._day = bool(is_day)
        self.update()

    def get_animation_progress(self):
        return self._progress

    def set_animation_progress(self, value):
        self._progress = float(value)
        self.update()

    animationProgress = Property(float, get_animation_progress, set_animation_progress)

    def showEvent(self, event):
        super().showEvent(event)
        self._resume_auto()

    def hideEvent(self, event):
        self._timer.stop()
        super().hideEvent(event)

    def enterEvent(self, event):
        self._timer.stop()  # Let readers read the headline without auto-switching.
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._resume_auto()
        self._hover_arrow = 0
        self.update()
        super().leaveEvent(event)

    def _resume_auto(self):
        if self._auto_play and len(self.entries) > 1 and self.isVisible() and not self.underMouse():
            self._timer.start()

    def _advance(self):
        if (len(self.entries) > 1 and not self.underMouse()
                and self._animation.state() != QPropertyAnimation.Running):
            self.move_to(self._index + 1)

    def move_to(self, index):
        count = len(self.entries)
        if count < 2:
            return
        if self._animation.state() == QPropertyAnimation.Running:
            return  # Do not interrupt a 60fps transition with queued wheel events.
        destination = index % count
        if destination == self._index:
            return
        self._target = destination
        self._direction = 1 if (destination - self._index) % count == 1 else -1
        self._progress = 0.0
        self._animation.setStartValue(0.0)
        self._animation.setEndValue(1.0)
        self._timer.stop()
        self._animation.start()

    def _animation_finished(self):
        self._index = self._target
        self._progress = 1.0
        self.indexChanged.emit(self._index)
        self.update()
        self._resume_auto()

    def _color(self, light, dark):
        return QColor(light if self._day else dark)

    def _arrow_zones(self):
        h = self.height()
        return (QRectF(10, h/2-26, 47, 52), QRectF(self.width()-57, h/2-26, 47, 52))

    def _background(self, painter, rect):
        if not self._fallback.isNull():
            self._draw_cover(painter, self._fallback, rect, 0.0)
            return
        gradient = QLinearGradient(0, 0, rect.width(), rect.height())
        gradient.setColorAt(0.0, QColor('#101b2b'))
        gradient.setColorAt(0.53, QColor('#1e314a'))
        gradient.setColorAt(1.0, QColor('#0b111d'))
        painter.fillRect(rect, gradient)

    @staticmethod
    def _draw_cover(painter, pix, rect, depth):
        """Cover crop within fixed destination; depth shifts source view, not the canvas."""
        w, h = pix.width(), pix.height()
        if not w or not h:
            return
        ratio = max(rect.width()/w, rect.height()/h) * (1.02 + 0.055 * depth)
        sw = min(w, rect.width()/ratio)
        sh = min(h, rect.height()/ratio)
        x = (w-sw)/2 + depth * (w-sw)*0.12
        y = (h-sh)/2
        x = max(0.0, min(float(w)-sw, x))
        painter.drawPixmap(rect, pix, QRectF(x, y, sw, sh))

    def _paint_slide(self, painter, article, rect, opacity=1.0, depth=0.0):
        painter.save()
        painter.setOpacity(max(0.0, min(1.0, opacity)))
        pix = self._pixmaps.get(article.get('image_path'))
        if pix is not None and not pix.isNull():
            self._draw_cover(painter, pix, rect, depth)
        else:
            self._background(painter, rect)
        shade = QLinearGradient(0, 0, rect.width(), 0)
        shade.setColorAt(0, QColor(7, 12, 21, 236))
        shade.setColorAt(0.57, QColor(7, 12, 21, 136))
        shade.setColorAt(1, QColor(7, 12, 21, 24))
        painter.fillRect(rect, shade)
        scale = max(0.83, min(1.25, self.height()/310))
        left = 92
        available = max(140, int(self.width()*0.63-left))
        base_x, base_y = article.get('base_offset', (0, 0))
        offsets = article.get('offset', {})
        def shifted(box, name):
            dx, dy = offsets.get(name, (0, 0))
            return box.translated(base_x+dx, base_y+dy)
        painter.setPen(QColor('#c1d0e5'))
        small = QFont('Segoe UI', max(9, int(10*scale)))
        small.setWeight(QFont.DemiBold)
        painter.setFont(small)
        painter.drawText(shifted(QRectF(left, 47, available, 26), 'tag'),
                         Qt.AlignVCenter | Qt.AlignLeft,
                         '     '.join(filter(None, (article['tag'], article['date']))))
        painter.setPen(QColor('white'))
        heading = QFont('Segoe UI', max(21, int(28*scale)))
        heading.setWeight(QFont.Bold)
        painter.setFont(heading)
        painter.drawText(shifted(QRectF(left, 77, available, 110), 'title'),
                         Qt.TextWordWrap | Qt.AlignVCenter, article['title'])
        painter.setPen(QColor('#cad6e7'))
        body = QFont('Segoe UI', max(10, int(11*scale)))
        painter.setFont(body)
        painter.drawText(shifted(QRectF(left, 191, available, 60), 'subtitle'),
                         Qt.TextWordWrap | Qt.AlignTop, article['subtitle'])
        extra = article.get('extra_text', {})
        if extra.get('text'):
            painter.setPen(QColor(extra.get('color', '#D6E5F5')))
            painter.setFont(QFont('Segoe UI', extra.get('font_size', 12)))
            painter.drawText(shifted(QRectF(left, 258, available, 45), 'extra_text'),
                             Qt.TextWordWrap | Qt.AlignTop, extra['text'])
        painter.restore()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        painter.setRenderHint(QPainter.SmoothPixmapTransform, True)
        outer = QRectF(0, 0, max(1, self.width()), max(1, self.height()))
        card = outer.adjusted(1.0, 1.0, -1.0, -1.0)
        clip = QPainterPath()
        clip.addRoundedRect(card, 23, 23)
        painter.setClipPath(clip)
        # Only paint inside the rounded card so the page background shows in the corners.
        self._background(painter, card)
        if self.entries:
            if self._progress >= 1 or self._index == self._target:
                self._paint_slide(painter, self.entries[self._index], card)
            else:
                p = max(0.0, min(1.0, self._progress))
                self._paint_slide(painter, self.entries[self._index], card,
                                  opacity=1.0, depth=self._tilt * p)
                self._paint_slide(painter, self.entries[self._target], card,
                                  opacity=p, depth=self._tilt * (1.0-p))
        painter.setClipping(False)
        painter.setPen(QPen(self._color('#c3cfdf', '#3c4b60'), 1.1))
        painter.setBrush(Qt.NoBrush)
        painter.drawRoundedRect(card, 23, 23)
        if len(self.entries) > 1:
            for arrow, zone in zip((-1, 1), self._arrow_zones()):
                hovered = self._hover_arrow == arrow
                fill = self._color('#ffffff', '#1c293b')
                fill.setAlpha(230 if hovered else 175)
                painter.setBrush(fill)
                painter.setPen(QPen(self._color('#b4c3d6', '#64738a'), 1))
                painter.drawRoundedRect(zone, 17, 17)
                center = zone.center()
                painter.setPen(QPen(self._color('#334c70', '#dae6f5'), 2.0, Qt.SolidLine, Qt.RoundCap))
                x = center.x() + (2 if arrow < 0 else -2)
                y = center.y()
                dx = -5 if arrow < 0 else 5
                painter.drawLine(QPoint(int(x-dx), int(y-7)), QPoint(int(x), int(y)))
                painter.drawLine(QPoint(int(x), int(y)), QPoint(int(x-dx), int(y+7)))
            painter.setPen(Qt.NoPen)
            for i in range(len(self.entries)):
                x = self.width()/2 + (i-(len(self.entries)-1)/2)*17
                painter.setBrush(self._color('#244b84', '#e9f1fe') if i == self._target
                                 else self._color('#97a7bb', '#69788f'))
                painter.drawEllipse(QRectF(x-3.5, self.height()-21, 7, 7))
        painter.end()

    def wheelEvent(self, event):
        delta = event.angleDelta().x() or event.angleDelta().y()
        if len(self.entries) > 1 and delta:
            if self._wheel_gate.elapsed() >= 220:
                self._wheel_gate.restart()
                self.move_to(self._target + (-1 if delta > 0 else 1))
            event.accept()
        else:
            event.ignore()

    def mousePressEvent(self, event):
        if self.entries and event.button() == Qt.LeftButton:
            point = event.position().toPoint()
            overlay = getattr(self, '_spine_click_handler', None)
            self._spine_click_down = bool(overlay is not None and overlay.hit_at_news(point))
            if self._spine_click_down:
                self._spine_click_start = point
                event.accept()
                return
            self._pressed = point
            self.setCursor(Qt.ClosedHandCursor)
            event.accept()
        else:
            super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        point = event.position().toPoint()
        if self._pressed is None and len(self.entries) > 1:
            zones = self._arrow_zones()
            hovered = -1 if zones[0].contains(point) else (1 if zones[1].contains(point) else 0)
            if hovered != self._hover_arrow:
                self._hover_arrow = hovered
                self.update()
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.LeftButton and getattr(self, '_spine_click_down', False):
            self._spine_click_down = False
            point = event.position().toPoint()
            diff = point.x() - self._spine_click_start.x()
            if abs(diff) >= 44:
                self.move_to(self._target + (-1 if diff > 0 else 1))
            else:
                overlay = getattr(self, '_spine_click_handler', None)
                if overlay is not None:
                    overlay.trigger_interact()
            event.accept()
            return
        if event.button() == Qt.LeftButton and self._pressed is not None:
            start = self._pressed
            self._pressed = None
            self.setCursor(Qt.PointingHandCursor)
            diff = event.position().x() - start.x()
            if abs(diff) >= 44:
                self.move_to(self._target + (-1 if diff > 0 else 1))
            else:
                point = event.position().toPoint()
                a, b = self._arrow_zones()
                if a.contains(point):
                    self.move_to(self._target-1)
                elif b.contains(point):
                    self.move_to(self._target+1)
                elif self._animation.state() != QPropertyAnimation.Running:
                    self.articleActivated.emit(self.entries[self._index])
            event.accept()
        else:
            super().mouseReleaseEvent(event)

    def activate_at(self, point):
        """Used when an overlaid transparent Spine layer receives the click."""
        if not self.entries:
            return
        a, b = self._arrow_zones()
        if a.contains(point):
            self.move_to(self._target-1)
        elif b.contains(point):
            self.move_to(self._target+1)
        elif self._animation.state() != QPropertyAnimation.Running:
            self.articleActivated.emit(self.entries[self._index])

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Right:
            self.move_to(self._target+1)
            event.accept()
        elif event.key() == Qt.Key_Left:
            self.move_to(self._target-1)
            event.accept()
        else:
            super().keyPressEvent(event)
