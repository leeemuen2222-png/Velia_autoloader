"""Velia desktop music player. Run via run.bat from the project root.

The local directory holds music, preferences and the disposable ZIP cache.
"""

import hashlib
from difflib import SequenceMatcher
import json
import math
import os
import random
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import unicodedata
import wave
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta
from pathlib import Path
from lyric_languages import index_lyrics, local_lyrics, language_name, lyric_index, show_language_selector, roller_pitch, bilingual_file, declared_bilingual, language_code
import monster_siren_client as siren
import velia_translate as vt
from music_metadata_store import MusicMetadataStore, FIELDS as METADATA_FIELDS
from news_carousel import NewsCarousel, load_news_entries, load_news_effects
from velia_spine.pet import SpinePetOverlay

from PySide6.QtCore import QEasingCurve, QEvent, QObject, QPoint, QPointF, Property, QPropertyAnimation, QRect, QRectF, QSize, Qt, QTimer, QUrl, Signal, QVariantAnimation
from PySide6.QtGui import QColor, QDesktopServices, QFont, QFontMetrics, QImage, QPainter, QPainterPath, QPalette, QPen, QPixmap, QRegion, QKeySequence, QShortcut
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer, QVideoSink
from shiboken6 import isValid as _qt_is_valid
from PySide6.QtWidgets import (
    QAbstractItemView, QAbstractSpinBox, QApplication, QCheckBox, QColorDialog, QComboBox,
    QDialog, QDialogButtonBox, QFileDialog, QFontComboBox, QFrame, QGraphicsDropShadowEffect,
    QGridLayout, QHBoxLayout, QInputDialog, QLabel, QLineEdit, QListWidget,
    QListWidgetItem, QMainWindow, QMenu, QMessageBox, QPushButton, QScrollArea,
    QSizePolicy, QSlider, QSpinBox, QStackedWidget, QStyle, QStyleOptionButton,
    QTextEdit, QToolTip, QVBoxLayout,
    QWidget,
)

try:
    from mutagen import File as MutagenFile
    MUTAGEN_AVAILABLE = True
except ImportError:
    MutagenFile = None
    MUTAGEN_AVAILABLE = False

BASE_DIR = Path(__file__).resolve().parent
LOCAL_DIR = BASE_DIR / "local"
MUSIC_LIBRARY_DIR = LOCAL_DIR / "music"
PREFERENCE_DIR = LOCAL_DIR / "preferences"
CACHE_DIR = LOCAL_DIR / "cache"
ARTWORK_DIR = LOCAL_DIR / "artwork_cache"
LYRIC_CACHE_DIR = LOCAL_DIR / "lyrics"  # Persistent per-CID official LRC cache
RECENTLY_PLAYED_FILE = PREFERENCE_DIR / "recently_played.json"
NEWS_DIR = BASE_DIR / "news"  # Optional local editorial folder, absent in release builds.
LOCAL_ADDED_FILE = PREFERENCE_DIR / "local_music_added.json"
SETTINGS_FILE = PREFERENCE_DIR / "settings.json"
LIBRARY_STATE_FILE = PREFERENCE_DIR / "library_state.json"
DISCOVERY_FILTERS_FILE = PREFERENCE_DIR / "music_discovery_filters.json"
APP_SETTINGS = {"language": "zh"}
ACTIVE_THEME = "night"


class NetworkResults(QObject):
    finished = Signal(str, object, object)



def TXT(zh, en):
    return en if APP_SETTINGS["language"] == "en" else zh


def _write_json(path, data):
    """Write preferences atomically to avoid a truncated file after a crash."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


class LocalPreferences:
    """The small QSettings-like interface used by the existing music module."""

    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            loaded = json.loads(self.path.read_text(encoding="utf-8"))
            self.data = loaded if isinstance(loaded, dict) else {}
        except (OSError, ValueError):
            self.data = {}

    def value(self, key, default=None, type=None):
        value = self.data.get(key, default)
        return type(value) if type is not None else value

    def setValue(self, key, value):
        self.data[key] = value
        _write_json(self.path, self.data)


DAY_COLORS = {
    "#070707": "#f3f5f8", "#080808": "#fafbfd", "#090909": "#ffffff",
    "#0b0b0b": "#ffffff", "#0c0c0c": "#ffffff", "#0d0d0d": "#f8f9fb",
    "#111": "#f1f3f6", "#121212": "#f2f4f7", "#141416": "#ffffff",
    "#151515": "#eceff4", "#171719": "#ffffff",
    "#171717": "#e3e6eb", "#181818": "#e1e5eb", "#222329": "#e7eaf1",
    "#28292f": "#dfe5f2", "#303033": "#cbd2dc", "#303035": "#cbd2dc",
    "#34353a": "#c2c8d2", "#303034": "#d5dbe3", "#424550": "#d6e0f7",
    "#40434d": "#dce5f8", "#e7e8ef": "#586b91", "#a9abb5": "#768bb3",
    "#fff": "#18202c", "#ffffff": "#17202b", "#f9f9fd": "#121925",
    "#f2f2f4": "#222c3c", "#f1f1f1": "#1d2735",
    "#f0f0f0": "#182230", "#eeeeee": "#1e2836", "#ededed": "#1e2836",
    "#e1e1e4": "#252e3b", "#d9d9d9": "#27313e", "#dddddd": "#24303e",
    "#cecece": "#34404f", "#b7b7bb": "#475466", "#919191": "#586477",
    "#888": "#606e81", "#858585": "#627084", "#777": "#627084",
    "#787878": "#5d6d81", "#6a6a6a": "#59677c", "#676767": "#627084",
    "#606060": "#67778d", "#565656": "#8390a0", "#343434": "#a0aab8",
    "#6e6e6e": "#657286", "#f2cf55": "#b77b1c", "#f5d66b": "#c58b25",
}
_COLOR_RE = re.compile(r"#[0-9a-fA-F]{3,8}\b")


def theme_css(css):
    if ACTIVE_THEME == "night":
        return css
    css = _COLOR_RE.sub(lambda match: DAY_COLORS.get(match.group(0).lower(), match.group(0)), css)
    return css.replace("rgba(255,255,255,0.075)", "rgba(26,39,60,0.065)") \
              .replace("rgba(255,255,255,0.030)", "rgba(26,39,60,0.040)") \
              .replace("rgba(255,255,255,0.055)", "rgba(26,39,60,0.10)")


def recolor_widget(widget):
    """Keep the source stylesheet so changing themes is reversible."""
    current = widget.styleSheet()
    rendered = widget.property("veliaRenderedStyle")
    source = widget.property("veliaSourceStyle")
    if current != rendered:
        source = current
    if source:
        updated = theme_css(source)
        if updated != current:
            widget.setStyleSheet(updated)
        widget.setProperty("veliaSourceStyle", source)
        widget.setProperty("veliaRenderedStyle", updated)
    if isinstance(widget, FloatingButton):
        widget.graphicsEffect().setColor(
            QColor(29, 46, 81, 85) if ACTIVE_THEME == "day"
            else QColor(190, 198, 220, 100)
        )


def _rounded_cover(pixmap, size, radius):
    """Actually clip album art; a QLabel border radius alone cannot mask images."""
    source = pixmap.scaled(size, size, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)
    result = QPixmap(size, size)
    result.fill(Qt.transparent)
    painter = QPainter(result)
    painter.setRenderHint(QPainter.Antialiasing)
    path = QPainterPath()
    path.addRoundedRect(0, 0, size, size, radius, radius)
    painter.setClipPath(path)
    painter.drawPixmap(0, 0, source)
    painter.end()
    return result


class FloatingButton(QPushButton):
    """A subtle animated halo makes controls appear to lift on hover."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.setCursor(Qt.PointingHandCursor)
        effect = QGraphicsDropShadowEffect(self)
        effect.setColor(QColor(190, 198, 220, 100))
        effect.setBlurRadius(0)
        effect.setOffset(0, 0)
        self.setGraphicsEffect(effect)
        self._halo = QPropertyAnimation(effect, b"blurRadius", self)
        self._halo.setDuration(170)
        self._halo.setEasingCurve(QEasingCurve.OutCubic)

    def _animate_halo(self, target):
        self._halo.stop()
        self._halo.setStartValue(self.graphicsEffect().blurRadius())
        self._halo.setEndValue(target)
        self._halo.start()

    def enterEvent(self, event):
        if self.isEnabled():
            self._animate_halo(20)
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._animate_halo(0)
        super().leaveEvent(event)


class SearchSubmitButton(FloatingButton):
    """Vector magnifier icon: crisp at high DPI, inherits Velia hover halo."""

    def paintEvent(self, event):
        super().paintEvent(event)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        color = QColor('#53647d' if ACTIVE_THEME == 'day' else '#d6deec')
        painter.setPen(QPen(color, 1.8, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        center_x = self.width() / 2.0 - 2
        center_y = self.height() / 2.0 - 2
        painter.drawEllipse(QRectF(center_x - 5.5, center_y - 5.5, 11, 11))
        painter.drawLine(QPointF(center_x + 4.0, center_y + 4.0),
                         QPointF(center_x + 9.5, center_y + 9.5))
        painter.end()


class VisibleComboBox(QComboBox):
    """Draw the dropdown marker ourselves so it stays visible on Windows."""

    def paintEvent(self, event):
        super().paintEvent(event)
        draw_dropdown_marker(self)


class VisibleFontComboBox(QFontComboBox):
    def paintEvent(self, event):
        super().paintEvent(event)
        draw_dropdown_marker(self)


def draw_dropdown_marker(widget):
    p = QPainter(widget)
    p.setRenderHint(QPainter.Antialiasing)
    p.setPen(QPen(QColor("#586478") if ACTIVE_THEME == "day" else QColor("#d5d8e0"), 2.2,
                  Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
    x, y = widget.width() - 17, widget.height() // 2
    path = QPainterPath(QPointF(x - 5, y - 2))
    path.lineTo(x, y + 3)
    path.lineTo(x + 5, y - 2)
    p.drawPath(path)


class VisibleCheckBox(QCheckBox):
    """Draw a reliable checkbox over Qt's platform indicator."""

    def paintEvent(self, event):
        super().paintEvent(event)
        option = QStyleOptionButton()
        self.initStyleOption(option)
        rect = self.style().subElementRect(QStyle.SE_CheckBoxIndicator, option, self)
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        base = QColor("#ffffff") if ACTIVE_THEME == "day" else QColor("#181a20")
        border = QColor("#71809c") if ACTIVE_THEME == "day" else QColor("#9da5b6")
        if self.isChecked():
            base = QColor("#566d9a") if ACTIVE_THEME == "day" else QColor("#b3bfdc")
        p.setPen(QPen(border, 1.4))
        p.setBrush(base)
        p.drawRoundedRect(QRectF(rect).adjusted(1, 1, -1, -1), 4, 4)
        if self.isChecked():
            p.setPen(QPen(QColor("#ffffff") if ACTIVE_THEME == "day" else QColor("#10151e"),
                          2.4, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
            mark = QPainterPath(QPointF(rect.left() + 4, rect.center().y()))
            mark.lineTo(rect.left() + 8, rect.bottom() - 5)
            mark.lineTo(rect.right() - 3, rect.top() + 5)
            p.drawPath(mark)


class IconSpinBox(QSpinBox):
    """Paint large, antialiased up/down controls and retain click/hold stepping."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setButtonSymbols(QAbstractSpinBox.NoButtons)
        self.setMouseTracking(True)
        self.setCursor(Qt.IBeamCursor)
        self._hover_part = 0
        self._pressed_part = 0
        self._repeating = False
        self._repeat_timer = QTimer(self)
        self._repeat_timer.timeout.connect(self._repeat_step)

    def _button_part(self, pos):
        if pos.x() < self.width() - 29:
            return 0
        return 1 if pos.y() < self.height() / 2 else -1

    def _repeat_step(self):
        if self._pressed_part == 0:
            self._repeat_timer.stop()
            return
        self.stepBy(self._pressed_part)
        if not self._repeating:
            self._repeating = True
            self._repeat_timer.start(75)

    def mouseMoveEvent(self, event):
        part = self._button_part(event.position().toPoint())
        if part != self._hover_part:
            self._hover_part = part
            self.setCursor(Qt.PointingHandCursor if part else Qt.IBeamCursor)
            self.update()
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):
        self._hover_part = 0
        self.setCursor(Qt.IBeamCursor)
        self.update()
        super().leaveEvent(event)

    def mousePressEvent(self, event):
        part = self._button_part(event.position().toPoint())
        if event.button() == Qt.LeftButton and part:
            self.setFocus()
            self._pressed_part = part
            self._repeating = False
            self.stepBy(part)
            self._repeat_timer.start(370)
            self.update()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.LeftButton and self._pressed_part:
            self._pressed_part = 0
            self._repeat_timer.stop()
            self.update()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def paintEvent(self, event):
        super().paintEvent(event)
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        x = self.width() - 28
        half = self.height() / 2
        if self._hover_part:
            top = 2 if self._hover_part > 0 else int(half)
            height = max(6, int(half) - 2)
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(81, 104, 145, 32) if ACTIVE_THEME == "day"
                       else QColor(190, 204, 237, 34))
            p.drawRoundedRect(QRectF(x + 2, top, 23, height), 5, 5)
        p.setPen(QPen(QColor("#c5cddd") if ACTIVE_THEME == "night" else QColor("#7787a2"), 1))
        p.drawLine(x, 6, x, self.height() - 6)
        p.setPen(QPen(QColor("#eff2fb") if ACTIVE_THEME == "night" else QColor("#435577"),
                      2.0, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        center_x = self.width() - 14
        for center_y, direction in ((half * .54, -1), (half * 1.46, 1)):
            shape = QPainterPath(QPointF(center_x - 4.5, center_y - direction * 2.0))
            shape.lineTo(center_x, center_y + direction * 2.0)
            shape.lineTo(center_x + 4.5, center_y - direction * 2.0)
            p.drawPath(shape)


class DialogSpinControls(QWidget):
    """Give QColorDialog's built-in numeric fields the same clear arrows."""

    def __init__(self, spin):
        super().__init__(spin)
        self.spin = spin
        self._hover_part = 0
        self._pressed_part = 0
        self._repeat_timer = QTimer(self)
        self._repeat_timer.timeout.connect(self._repeat_step)
        self._repeating = False
        spin.installEventFilter(self)
        self._fit()
        self.setMouseTracking(True)
        self.setCursor(Qt.PointingHandCursor)
        self.show()

    def _fit(self):
        self.setGeometry(self.spin.width() - 25, 1, 24, max(12, self.spin.height() - 2))

    def eventFilter(self, watched, event):
        if watched is self.spin and event.type() == QEvent.Resize:
            self._fit()
        return super().eventFilter(watched, event)

    def _repeat_step(self):
        if not self._pressed_part:
            self._repeat_timer.stop()
            return
        self.spin.stepBy(self._pressed_part)
        if not self._repeating:
            self._repeating = True
            self._repeat_timer.start(75)

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self._pressed_part = 1 if event.position().y() < self.height() / 2 else -1
            self._repeating = False
            self.spin.stepBy(self._pressed_part)
            self._repeat_timer.start(370)
            self.update()
            event.accept()

    def mouseReleaseEvent(self, event):
        self._pressed_part = 0
        self._repeat_timer.stop()
        self.update()
        event.accept()

    def mouseMoveEvent(self, event):
        self._hover_part = 1 if event.position().y() < self.height() / 2 else -1
        self.update()
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):
        self._hover_part = 0
        self.update()
        super().leaveEvent(event)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        if self._hover_part:
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(81, 104, 145, 35) if ACTIVE_THEME == "day"
                       else QColor(190, 204, 237, 39))
            p.drawRoundedRect(QRectF(1, 1 if self._hover_part > 0 else self.height()/2,
                                     self.width() - 2, self.height()/2 - 1), 4, 4)
        p.setPen(QPen(QColor("#b8c4d4") if ACTIVE_THEME == "day" else QColor("#515b6c"), 1))
        p.drawLine(0, 2, 0, self.height() - 3)
        p.setPen(QPen(QColor("#435577") if ACTIVE_THEME == "day" else QColor("#eff2fb"),
                      2, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        x = self.width() / 2
        for y, direction in ((self.height() * .27, -1), (self.height() * .73, 1)):
            path = QPainterPath(QPointF(x - 4, y - direction * 2))
            path.lineTo(x, y + direction * 2)
            path.lineTo(x + 4, y - direction * 2)
            p.drawPath(path)


class FolderAddButton(FloatingButton):
    """Scalable folder outline with a small plus badge."""

    def paintEvent(self, event):
        super().paintEvent(event)
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.translate((self.width() - 28) / 2, (self.height() - 26) / 2)
        ink = QColor("#425476") if ACTIVE_THEME == "day" else QColor("#e3e7f1")
        p.setPen(QPen(ink, 1.9, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        p.setBrush(Qt.NoBrush)
        folder = QPainterPath(QPointF(2, 7))
        folder.lineTo(2, 20)
        folder.quadTo(2, 22, 4, 22)
        folder.lineTo(22, 22)
        folder.quadTo(24, 22, 24, 20)
        folder.lineTo(24, 10)
        folder.quadTo(24, 8, 22, 8)
        folder.lineTo(12, 8)
        folder.lineTo(9, 5)
        folder.lineTo(4, 5)
        folder.quadTo(2, 5, 2, 7)
        p.drawPath(folder)
        p.setBrush(QColor("#17191e") if ACTIVE_THEME == "night" else QColor("#ffffff"))
        p.drawEllipse(QPointF(22, 5), 5.0, 5.0)
        p.drawLine(QPointF(22, 2.6), QPointF(22, 7.4))
        p.drawLine(QPointF(19.6, 5), QPointF(24.4, 5))


_STAR_CACHE = {}


def rounded_star_pixmap(checked, hovered):
    """512 px antialiased source; rounded five-point outline at display size."""
    key = (checked, hovered, ACTIVE_THEME)
    if key in _STAR_CACHE:
        return _STAR_CACHE[key]
    pixmap = QPixmap(512, 512)
    pixmap.fill(Qt.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.Antialiasing)
    if checked:
        ink = QColor("#b78020") if ACTIVE_THEME == "day" else QColor("#f2cf55")
    elif hovered:
        ink = QColor("#ab8534") if ACTIVE_THEME == "day" else QColor("#e8cc73")
    else:
        ink = QColor("#7e8a9b") if ACTIVE_THEME == "day" else QColor("#7d8697")
    points = []
    for i in range(10):
        angle = -math.pi / 2 + i * math.pi / 5
        radius = 211 if i % 2 == 0 else 118
        points.append(QPointF(256 + math.cos(angle) * radius,
                              256 + math.sin(angle) * radius))
    path = QPainterPath()
    for i, point in enumerate(points):
        before = points[(i - 1) % 10]
        after = points[(i + 1) % 10]
        # Curving around each vertex produces a soft, clean five-point star.
        first = QPointF(point.x() * 0.84 + before.x() * 0.16,
                        point.y() * 0.84 + before.y() * 0.16)
        last = QPointF(point.x() * 0.84 + after.x() * 0.16,
                       point.y() * 0.84 + after.y() * 0.16)
        if i == 0:
            path.moveTo(first)
        else:
            path.lineTo(first)
        path.quadTo(point, last)
    path.closeSubpath()
    painter.setPen(QPen(ink, 15, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
    painter.setBrush(ink if checked else Qt.NoBrush)
    painter.drawPath(path)
    painter.end()
    _STAR_CACHE[key] = pixmap
    return pixmap


class RoundedStarButton(FloatingButton):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setCheckable(True)
        self.setStyleSheet("QPushButton { border:0; background:transparent; padding:0; }")
        self._scale = 1.0
        self._hovered = False
        self._zoom = QPropertyAnimation(self, b"iconScale", self)
        self._zoom.setDuration(180)
        self._zoom.setEasingCurve(QEasingCurve.OutCubic)
        self.toggled.connect(self.update)

    def _get_scale(self):
        return self._scale

    def _set_scale(self, value):
        self._scale = float(value)
        self.update()

    iconScale = Property(float, _get_scale, _set_scale)

    def enterEvent(self, event):
        self._hovered = True
        self._zoom.stop()
        self._zoom.setStartValue(self._scale)
        self._zoom.setEndValue(1.16)
        self._zoom.start()
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._hovered = False
        self._zoom.stop()
        self._zoom.setStartValue(self._scale)
        self._zoom.setEndValue(1.0)
        self._zoom.start()
        self.update()
        super().leaveEvent(event)

    def paintEvent(self, event):
        # The star is vector-rendered at 512 px, then smoothly scaled to the UI.
        pixmap = rounded_star_pixmap(self.isChecked(), self._hovered)
        size = int(min(self.width(), self.height()) * 0.74 * self._scale)
        if size <= 0:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.SmoothPixmapTransform)
        p.drawPixmap((self.width() - size) // 2, (self.height() - size) // 2,
                     pixmap.scaled(size, size, Qt.KeepAspectRatio, Qt.SmoothTransformation))


AUDIO_EXTENSIONS = {".mp3", ".flac", ".wav", ".wave", ".m4a", ".aac", ".ogg", ".opus", ".wma"}
LYRIC_EXTENSIONS = {".lrc", ".lyc"}


def _format_ms(ms):
    ms = max(0, int(ms or 0))
    sec = ms // 1000
    return f"{sec // 60}:{sec % 60:02d}"


def _safe_extract_zip(zip_path, out_dir):
    """Extract a zip without allowing path traversal."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    root = out_dir.resolve()
    with zipfile.ZipFile(zip_path, "r") as zf:
        for member in zf.infolist():
            target = (out_dir / member.filename).resolve()
            try:
                target.relative_to(root)
            except ValueError:
                continue
            if member.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(member, "r") as src_f, open(target, "wb") as dst_f:
                shutil.copyfileobj(src_f, dst_f)


def _metadata_text(easy_tags, key, default=""):
    if not easy_tags:
        return default
    value = easy_tags.get(key)
    if not value:
        return default
    if isinstance(value, (list, tuple)):
        return str(value[0]) if value else default
    return str(value)


def _extract_cover_bytes(raw_audio):
    if raw_audio is None:
        return None
    try:
        pictures = getattr(raw_audio, "pictures", None)
        if pictures:
            return bytes(pictures[0].data)
    except Exception:
        pass

    tags = getattr(raw_audio, "tags", None)
    if tags is None:
        return None

    try:
        if hasattr(tags, "getall"):
            apic = tags.getall("APIC")
            if apic:
                return bytes(apic[0].data)
    except Exception:
        pass

    try:
        covr = tags.get("covr")
        if covr:
            return bytes(covr[0])
    except Exception:
        pass

    return None


def _read_track_info(path):
    path = Path(path)
    info = {
        "path": path,
        "title": path.stem,
        "artist": TXT("未知艺术家", "Unknown Artist"),
        "album": "",
        "track": "",
        "year": "",
        "duration_ms": 0,
        "cover_bytes": None,
        "cover_desc": TXT("无", "None"),
        "lyrics": [],
    }
    if not MUTAGEN_AVAILABLE:
        return info

    try:
        easy = MutagenFile(str(path), easy=True)
        if easy is not None:
            tags = getattr(easy, "tags", None) or {}
            info["title"] = _metadata_text(tags, "title", path.stem)
            info["artist"] = _metadata_text(tags, "artist", info["artist"])
            info["album"] = _metadata_text(tags, "album", "")
            info["track"] = _metadata_text(tags, "tracknumber", "")
            info["year"] = _metadata_text(tags, "date", "")
            length = getattr(getattr(easy, "info", None), "length", 0) or 0
            info["duration_ms"] = int(float(length) * 1000)
    except Exception:
        pass

    try:
        raw = MutagenFile(str(path), easy=False)
        cover = _extract_cover_bytes(raw)
        if cover:
            info["cover_bytes"] = cover
            info["cover_desc"] = TXT("内嵌封面", "Embedded")
    except Exception:
        pass

    # Plain WAV files frequently contain no metadata. Even then, read duration
    # directly from the RIFF/WAVE header so playlist timing still works.
    if path.suffix.lower() in {".wav", ".wave"} and not info["duration_ms"]:
        try:
            with wave.open(str(path), "rb") as wf:
                rate = wf.getframerate()
                frames = wf.getnframes()
                if rate:
                    info["duration_ms"] = int((frames / float(rate)) * 1000)
        except Exception:
            pass

    return info


def _parse_lrc(path):
    """Parse LRC/LYC and group same-timestamp lines into one lyric slot.

    This supports bilingual lyrics naturally:
        [00:12.00]Original language
        [00:12.00]Translated language

    Both lines are kept together and displayed at the same time.
    More than two same-timestamp lines are also preserved.
    """
    grouped = {}
    if not path or not Path(path).exists():
        return []

    try:
        raw = Path(path).read_text(encoding="utf-8-sig", errors="replace")
    except Exception:
        return []

    stamp_re = re.compile(r"\[(\d{1,3}):(\d{2})(?:[.:](\d{1,3}))?\]")

    previous_stamps = []
    # Explicit bilingual files may put the translation on the following line
    # without repeating the timestamp. Untagged files retain legacy parsing.
    allow_continuation = bilingual_file(path)
    for line in raw.splitlines():
        stamps = list(stamp_re.finditer(line))
        if not stamps:
            value = line.strip()
            if allow_continuation and previous_stamps and value and not value.startswith("["):
                for stamp in previous_stamps:
                    bucket = grouped[stamp]
                    if len(bucket) == 1 and value not in bucket:
                        bucket.append(value)
                previous_stamps = []
            else:
                previous_stamps = []
            continue
        previous_stamps = []

        lyric = stamp_re.sub("", line).strip()
        if not lyric:
            continue

        for m in stamps:
            minutes = int(m.group(1))
            seconds = int(m.group(2))
            frac = m.group(3) or "0"

            if len(frac) == 1:
                frac_ms = int(frac) * 100
            elif len(frac) == 2:
                frac_ms = int(frac) * 10
            else:
                frac_ms = int(frac[:3])

            stamp_ms = minutes * 60000 + seconds * 1000 + frac_ms
            bucket = grouped.setdefault(stamp_ms, [])
            previous_stamps.append(stamp_ms)

            # Avoid accidental duplicated bilingual lines while preserving order.
            if lyric not in bucket:
                bucket.append(lyric)

    return [(stamp, lines) for stamp, lines in sorted(grouped.items())]



class DelayedToolTipButton(FloatingButton):
    """Icon button whose help text appears only after a 1-second hover."""
    def __init__(self, parent=None):
        super().__init__(parent)
        self._hover_tip = ""
        self._tip_timer = QTimer(self)
        self._tip_timer.setSingleShot(True)
        self._tip_timer.setInterval(1000)
        self._tip_timer.timeout.connect(self._show_delayed_tip)
        self.setMouseTracking(True)

    def setDelayedToolTip(self, text):
        self._hover_tip = str(text or "")

    def enterEvent(self, event):
        self._tip_timer.start()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._tip_timer.stop()
        QToolTip.hideText()
        super().leaveEvent(event)

    def _show_delayed_tip(self):
        if self.underMouse() and self._hover_tip:
            QToolTip.showText(
                self.mapToGlobal(QPointF(self.width() / 2, self.height()).toPoint()),
                self._hover_tip,
                self,
            )


class TiltCoverLabel(QLabel):
    """A small perspective tilt that follows the parent card's hover progress."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.depth = 0.0

    def set_depth(self, depth):
        self.depth = float(depth)
        self.update()

    def paintEvent(self, event):
        pixmap = self.pixmap()
        if not pixmap or pixmap.isNull():
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setRenderHint(QPainter.SmoothPixmapTransform)
        painter.translate(self.width() / 2 + self.depth * 1.5, self.height() / 2 - self.depth * 1.5)
        painter.shear(-0.075 * self.depth, 0.025 * self.depth)
        size = min(self.width(), self.height()) - 3
        rect = QRectF(-size / 2, -size / 2, size, size)
        clip = QPainterPath()
        clip.addRoundedRect(rect, 11, 11)
        painter.setClipPath(clip)
        painter.drawPixmap(rect.toRect(), pixmap)


class HoverDepthCard(QFrame):
    def __init__(self, parent=None):
        super().__init__(parent)
        self._depth = 0.0
        self._lift_animation = QPropertyAnimation(self, b"cardDepth", self)
        self._lift_animation.setDuration(190)
        self._lift_animation.setEasingCurve(QEasingCurve.OutCubic)

    def _get_depth(self):
        return self._depth

    def _set_depth(self, value):
        self._depth = float(value)
        if hasattr(self, "cover_label"):
            self.cover_label.set_depth(self._depth)
        self.update()

    cardDepth = Property(float, _get_depth, _set_depth)

    def enterEvent(self, event):
        self._lift_animation.stop()
        self._lift_animation.setStartValue(self._depth)
        self._lift_animation.setEndValue(1.0)
        self._lift_animation.start()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._lift_animation.stop()
        self._lift_animation.setStartValue(self._depth)
        self._lift_animation.setEndValue(0.0)
        self._lift_animation.start()
        super().leaveEvent(event)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        x, y = 2, 2 - self._depth
        w, h = self.width() - 5, self.height() - 7
        if w <= 0 or h <= 0:
            return
        day = ACTIVE_THEME == "day"
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(56, 73, 103, int(17 + 25 * self._depth)) if day
                         else QColor(0, 0, 0, int(45 + 55 * self._depth)))
        painter.drawRoundedRect(QRectF(x + 1 + self._depth * 2, y + 4 + self._depth * 3, w, h), 17, 17)
        painter.setBrush(QColor("#f8faff" if day else "#11161e"))
        painter.setPen(QPen(QColor(185, 201, 224, int(85 + 100 * self._depth)) if day
                            else QColor(105, 128, 164, int(35 + 96 * self._depth)), 1))
        painter.drawRoundedRect(QRectF(x, y, w, h), 17, 17)
        if self._depth > 0:
            painter.setPen(QPen(QColor(255, 255, 255, int(110 * self._depth)) if day
                                else QColor(198, 211, 238, int(84 * self._depth)), 1))
            painter.drawLine(QPointF(x + 17, y + 2), QPointF(x + w - 17, y + 2))


class MusicTrackRow(HoverDepthCard):
    clicked = Signal(int)
    favoriteToggled = Signal(int, bool)
    categoryRequested = Signal(int)

    def __init__(self, index, track, cover_pixmap, parent=None):
        super().__init__(parent)
        self.index = index
        self.track = track
        self.setCursor(Qt.PointingHandCursor)
        self.setObjectName("musicTrackRow")
        self.setContextMenuPolicy(Qt.CustomContextMenu)
        self.customContextMenuRequested.connect(self._show_context_menu)
        self.setStyleSheet("QFrame#musicTrackRow { background:transparent; border:0; }")
        lay = QHBoxLayout(self)
        lay.setContentsMargins(10, 9, 10, 9)
        lay.setSpacing(10)

        cover = TiltCoverLabel()
        self.cover_label = cover
        cover.setFixedSize(48, 48)
        cover.setPixmap(_rounded_cover(cover_pixmap, 48, 12))
        cover.setStyleSheet("border-radius: 12px;")
        lay.addWidget(cover)

        words = QVBoxLayout()
        words.setSpacing(1)
        title = QLabel(track["title"])
        title.setStyleSheet("font-size: 14px; font-weight: 650; color: #ededed;")
        self.title_label = title
        artist = QLabel(track["artist"])
        artist.setStyleSheet("font-size: 12px; color: #919191;")
        self.artist_label = artist
        title.setTextInteractionFlags(Qt.NoTextInteraction)
        artist.setTextInteractionFlags(Qt.NoTextInteraction)
        words.addWidget(title)
        words.addWidget(artist)
        lay.addLayout(words, 1)

        self.favorite_btn = RoundedStarButton()
        self.favorite_btn.setCheckable(True)
        self.favorite_btn.setChecked(bool(track.get("favorite", False)))
        self.favorite_btn.setFixedSize(40, 40)
        self.favorite_btn.setCursor(Qt.PointingHandCursor)
        self.favorite_btn.setToolTip(TXT("收藏", "Favorite"))
        self.favorite_btn.clicked.connect(self._favorite_clicked)
        self._sync_star()
        lay.addWidget(self.favorite_btn)
        self.sync_download_state()

    def sync_download_state(self):
        saved = self.track.get("saved_locally", False)
        ready = saved or self.track.get("downloaded", False) or not self.track.get("online")
        self.title_label.setStyleSheet("font-size:14px; font-weight:650; color:" +
                                       ("#ededed" if ready else "#919191") + ";")
        if ACTIVE_THEME == "day":
            recolor_widget(self.title_label)
        self.title_label.setToolTip(TXT("已保存到本地", "Saved locally") if saved else "")
        self.setProperty("savedLocally", saved)
        self.update()

    def _sync_star(self):
        self.favorite_btn.update()

    def _favorite_clicked(self, checked):
        self._sync_star()
        self.favoriteToggled.emit(self.index, bool(checked))

    def _show_context_menu(self, pos):
        menu = QMenu(self)
        category_action = menu.addAction(TXT("设置分类…", "Set Category…"))
        chosen = menu.exec(self.mapToGlobal(pos))
        if chosen == category_action:
            self.categoryRequested.emit(self.index)

    def mousePressEvent(self, event):
        # Clicking the star must not also select/start the row through propagation.
        if event.button() == Qt.LeftButton:
            child = self.childAt(event.position().toPoint())
            if child is self.favorite_btn:
                super().mousePressEvent(event)
                return
            self.clicked.emit(self.index)
        super().mousePressEvent(event)


class MusicAlbumHeader(HoverDepthCard):
    """Visual header for a group of tracks sharing the same album metadata."""
    toggled = Signal()

    def __init__(self, album_name, tracks, cover_pixmap, parent=None):
        super().__init__(parent)
        self.setCursor(Qt.PointingHandCursor)
        self.setObjectName("musicAlbumHeader")
        self.setStyleSheet("QFrame#musicAlbumHeader { background:transparent; border:0; }")

        lay = QHBoxLayout(self)
        lay.setContentsMargins(10, 10, 12, 10)
        lay.setSpacing(10)

        cover = TiltCoverLabel()
        self.cover_label = cover
        cover.setFixedSize(56, 56)
        cover.setPixmap(
            _rounded_cover(cover_pixmap, 56, 12)
        )
        cover.setStyleSheet("border-radius: 12px;")
        lay.addWidget(cover)

        words = QVBoxLayout()
        words.setContentsMargins(0, 0, 0, 0)
        words.setSpacing(2)

        title = QLabel(str(album_name))
        title.setStyleSheet(
            "font-size: 14px; font-weight: 700; color: #eeeeee;"
        )
        title.setWordWrap(True)
        words.addWidget(title)

        artists = []
        for track in tracks:
            artist = str(track.get("artist", "") or "").strip()
            if artist and artist not in artists:
                artists.append(artist)

        if len(artists) == 1:
            detail = TXT(
                f"{artists[0]} · {len(tracks)} 首",
                f"{artists[0]} · {len(tracks)} tracks"
            )
        elif artists:
            detail = TXT(
                f"{len(tracks)} 首 · 多位艺术家",
                f"{len(tracks)} tracks · Various Artists"
            )
        else:
            detail = TXT(
                f"{len(tracks)} 首",
                f"{len(tracks)} tracks"
            )

        subtitle = QLabel(detail)
        subtitle.setStyleSheet(
            "font-size: 11px; color: #858585;"
        )
        words.addWidget(subtitle)
        words.addStretch(1)

        lay.addLayout(words, 1)
        self.arrow = QLabel("›")
        self.arrow.setStyleSheet("font-size:23px; color:#919191; background:transparent; border:0;")
        lay.addWidget(self.arrow)

    def set_expanded(self, expanded):
        self.arrow.setText("⌄" if expanded else "›")

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.toggled.emit()
        super().mouseReleaseEvent(event)


class EvenLyricRoller(QWidget):
    """Fixed-pitch timestamp rows, independent of text and layout size hints."""
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMinimumHeight(320)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self._lyrics = None
        self._target = 0
        self._position = 0.0
        self._message = []
        self._motion = QVariantAnimation(self)
        self._motion.setDuration(240)
        self._motion.setEasingCurve(QEasingCurve.OutCubic)
        self._motion.valueChanged.connect(self._advance)

    def _advance(self, value):
        self._position = float(value)
        self.update()

    def set_lyrics(self, lyrics, current, message):
        target = max(0, current)
        changed_source = lyrics is not self._lyrics
        self._lyrics = lyrics
        self._message = message
        if changed_source or not lyrics or current < 0 or abs(target - self._target) > 1:
            self._motion.stop()
            self._position = float(target)
        elif target != self._target:
            # Continue from the visible position, not the previous target.
            self._motion.stop()
            self._motion.setStartValue(float(self._position))
            self._motion.setEndValue(float(target))
            self._motion.start()
        self._target = target
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.TextAntialiasing)
        pitch = roller_pitch(self.height())
        center = self.height() / 2.0
        if self._lyrics:
            first = max(0, math.floor(self._position) - 4)
            last = min(len(self._lyrics), math.ceil(self._position) + 5)
            entries = ((i, self._lyrics[i][1]) for i in range(first, last))
        else:
            entries = [(0, self._message)]
        flags = Qt.AlignCenter.value | Qt.TextWordWrap.value
        width = max(1, self.width() - 8)
        for i, lines in entries:
            if isinstance(lines, str):
                lines = [lines]
            text = "\n".join(str(line) for line in lines if str(line).strip())
            if not text:
                continue
            distance = abs(i - self._position)
            if distance > 3.6:
                continue
            # All row centers are equally spaced, including during animation.
            rect = QRectF(4, center + (i - self._position) * pitch - pitch / 2 + 3,
                          width, max(1.0, pitch - 6))
            font = QFont(self.font())
            size = round(22 - min(distance, 3) * 3)
            if len(lines) > 1:
                size = min(size, 20)
            font.setWeight(QFont.Weight.Bold if distance < 0.5 else QFont.Weight.Normal)
            # Fit wrapped or multi-line lyrics into the same reserved row.
            for px in range(size, 6, -1):
                font.setPixelSize(px)
                metrics = QFontMetrics(font)
                if metrics.boundingRect(rect.toRect(), flags, text).height() <= rect.height():
                    break
            painter.setFont(font)
            colors = ("#f0f0f0", "#8d8d8d", "#565656", "#343434")
            d = min(3, int(distance + 0.5))
            painter.setPen(QColor(theme_css(colors[d])))
            painter.save()
            painter.setClipRect(rect)
            painter.drawText(rect, flags, text)
            painter.restore()
        painter.end()


class DesktopLyricsWindow(QWidget):
    positionChanged = Signal(int, int)

    def __init__(self, parent=None, saved_position=None):
        super().__init__(None)
        self.setWindowFlags(
            Qt.FramelessWindowHint
            | Qt.Tool
            | Qt.WindowStaysOnTopHint
            | Qt.WindowTransparentForInput
        )
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.label = QLabel("", self)
        self.label.setTextFormat(Qt.PlainText)
        self.label.setAlignment(Qt.AlignCenter)
        self.label.setWordWrap(True)
        self.label.setAttribute(Qt.WA_TransparentForMouseEvents, True)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(26, 12, 26, 12)
        lay.addWidget(self.label)

        self.settings = {}
        self.saved_position = saved_position if isinstance(saved_position, dict) else None
        self.editing = False
        self.real_lyric = ""
        self._drag_offset = None
        self._hue = 0
        self.rainbow_timer = QTimer(self)
        self.rainbow_timer.setInterval(55)
        self.rainbow_timer.timeout.connect(self._advance_rainbow)
        self.apply_settings({
            "font_family": QApplication.font().family(),
            "font_size": 30,
            "font_weight": 700,
            "text_color": "#ffffff",
            "rainbow": False,
            "background_enabled": False,
            "background_color": "#000000",
        })

    def apply_settings(self, settings):
        self.settings = dict(settings)
        if self.settings.get("rainbow"):
            self.rainbow_timer.start()
        else:
            self.rainbow_timer.stop()
        self._apply_style()
        self._reposition()

    def _advance_rainbow(self):
        self._hue = (self._hue + 3) % 360
        self._apply_style()

    def _apply_style(self):
        font = QFont(self.settings.get("font_family", QApplication.font().family()))
        font.setPointSize(int(self.settings.get("font_size", 30)))
        font.setWeight(QFont.Weight(int(self.settings.get("font_weight", 700))))
        self.label.setFont(font)

        if self.settings.get("rainbow"):
            color = QColor.fromHsv(self._hue, 220, 255).name()
        else:
            color = self.settings.get("text_color", "#ffffff")

        if self.settings.get("background_enabled"):
            bg = QColor(self.settings.get("background_color", "#000000"))
            bg_rgba = f"rgba({bg.red()},{bg.green()},{bg.blue()},170)"
        else:
            bg_rgba = "rgba(0,0,0,145)" if self.editing else "rgba(0,0,0,0)"

        self.label.setStyleSheet(
            f"color:{color}; background:{bg_rgba}; border-radius:18px; padding:8px 16px; "
            f"font-family:'{font.family()}'; font-size:{font.pointSize()}pt; font-weight:{font.weight()};"
            + ("border:1px solid #92a5d2;" if self.editing else "border:0;")
        )

    def set_lyric(self, text):
        self.real_lyric = text or ""
        if not self.editing:
            self.label.setText(self.real_lyric)
        if self.isVisible() and not self.editing:
            self._reposition()

    def set_position_editing(self, enabled):
        enabled = bool(enabled)
        if self.editing == enabled:
            return
        visible = self.isVisible()
        self.editing = enabled
        flags = Qt.FramelessWindowHint | Qt.Tool | Qt.WindowStaysOnTopHint
        if not enabled:
            flags |= Qt.WindowTransparentForInput
        self.hide()
        self.setWindowFlags(flags)
        self.setCursor(Qt.OpenHandCursor if enabled else Qt.ArrowCursor)
        self.label.setText(TXT("左键拖动此歌词片段", "Drag this lyric fragment")
                           if enabled else self.real_lyric)
        self._apply_style()
        self._reposition()
        if enabled or visible:
            self.show()
            self.raise_()

    def reset_position(self):
        self.saved_position = None
        self._reposition()

    def mousePressEvent(self, event):
        if self.editing and event.button() == Qt.LeftButton:
            self._drag_offset = event.globalPosition().toPoint() - self.pos()
            self.setCursor(Qt.ClosedHandCursor)
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self.editing and self._drag_offset is not None:
            self.move(event.globalPosition().toPoint() - self._drag_offset)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if self.editing and event.button() == Qt.LeftButton and self._drag_offset is not None:
            self._drag_offset = None
            self.setCursor(Qt.OpenHandCursor)
            self.saved_position = {"x": self.x(), "y": self.y()}
            self.positionChanged.emit(self.x(), self.y())
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def _reposition(self):
        saved = self.saved_position
        try:
            x = int(saved["x"])
            y = int(saved["y"])
        except (TypeError, ValueError, KeyError):
            saved = None
        screen = (QApplication.screenAt(QPoint(x, y)) if saved else None) or QApplication.primaryScreen()
        if not screen:
            return
        geo = screen.availableGeometry()
        width = max(520, int(geo.width() * 0.72))
        # Account for wrapped lyrics, padding and window margins at the selected
        # point size. A fixed 92 px window clipped large fonts and hid the change.
        available_text_width = max(100, width - 84)
        display_font = QFont(self.settings.get("font_family", QApplication.font().family()))
        display_font.setPointSize(int(self.settings.get("font_size", 30)))
        display_font.setWeight(QFont.Weight(int(self.settings.get("font_weight", 700))))
        metrics = QFontMetrics(display_font)
        text = self.label.text() or " "
        text_height = metrics.boundingRect(
            0, 0, available_text_width, 10000, Qt.TextWordWrap | Qt.AlignCenter, text
        ).height()
        height = min(geo.height(), max(92, text_height + 56))
        self.resize(width, height)
        if saved:
            x = max(geo.x(), min(x, geo.right() - width + 1))
            y = max(geo.y(), min(y, geo.bottom() - height + 1))
        else:
            x = geo.x() + (geo.width() - width) // 2
            y = geo.y() + geo.height() - height - 34
        self.move(x, y)


class HoverHomePanel(QFrame):
    """Animated edge highlight without repainting child controls."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.setAttribute(Qt.WA_Hover, True)
        self._hover_level = 0.0
        self._hover_animation = QPropertyAnimation(self, b'hoverLevel', self)
        self._hover_animation.setDuration(190)
        self._hover_animation.setEasingCurve(QEasingCurve.OutCubic)
        self._background_thumbnail = None

    def _get_hover_level(self):
        return self._hover_level

    def _set_hover_level(self, value):
        self._hover_level = float(value)
        self.update()

    hoverLevel = Property(float, _get_hover_level, _set_hover_level)

    def paintEvent(self, event):
        super().paintEvent(event)
        if self._hover_level <= 0:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        color = QColor('#5673a4' if ACTIVE_THEME == 'day' else '#9ab5e7')
        color.setAlpha(int(205 * self._hover_level))
        painter.setBrush(Qt.NoBrush)
        painter.setPen(QPen(color, 2))
        radius = 27 if self.objectName() == 'homeBanner' else 24
        painter.drawRoundedRect(self.rect().adjusted(2, 2, -2, -2), radius, radius)

    def enable_thumbnail(self):
        label = QLabel(self)
        label.setAlignment(Qt.AlignCenter)
        label.setObjectName('homeBackground')
        label.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        label.setStyleSheet('QLabel#homeBackground { background:#273244; color:#a2b1cb; border:0; border-radius:19px; }')
        self._background_thumbnail = label
        label.lower()
        self._layout_thumbnail()

    def _layout_thumbnail(self):
        if self._background_thumbnail is not None:
            x = int(self.width() * float(self.property('thumbnailStart') or 0.39))
            self._background_thumbnail.setGeometry(x, 18, max(20, self.width() - x - 18),
                                                   max(20, self.height() - 36))
            self._background_thumbnail.lower()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._layout_thumbnail()

    def _animate_shadow(self, hovered):
        self._hover_animation.stop()
        self._hover_animation.setStartValue(self._hover_level)
        self._hover_animation.setEndValue(1.0 if hovered else 0.0)
        self._hover_animation.start()

    def enterEvent(self, event):
        self._animate_shadow(True)
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._animate_shadow(False)
        super().leaveEvent(event)


class CoverImageLabel(QLabel):
    """Paint a pixmap edge-to-edge using cover cropping without distortion."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._source_pixmap = QPixmap()
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)

    def setSourcePixmap(self, pixmap):
        self._source_pixmap = QPixmap(pixmap)
        self.update()

    def clearSourcePixmap(self):
        self._source_pixmap = QPixmap()
        self.update()

    def paintEvent(self, event):
        if self._source_pixmap.isNull():
            super().paintEvent(event)
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.SmoothPixmapTransform, True)
        target = QRectF(self.rect())
        source = QRectF(self._source_pixmap.rect())
        if target.width() <= 0 or target.height() <= 0:
            return

        target_ratio = target.width() / target.height()
        source_ratio = source.width() / source.height()
        if source_ratio > target_ratio:
            crop_w = source.height() * target_ratio
            source.setX((self._source_pixmap.width() - crop_w) / 2.0)
            source.setWidth(crop_w)
        else:
            crop_h = source.width() / target_ratio
            source.setY((self._source_pixmap.height() - crop_h) / 2.0)
            source.setHeight(crop_h)
        painter.drawPixmap(target, self._source_pixmap, source)


class HomeArtworkPanel(HoverHomePanel):
    """Foreground content sits over a large background thumbnail."""

    def __init__(self):
        super().__init__()
        self.enable_thumbnail()


class ClickableHomePanel(HoverHomePanel):
    clicked = Signal()

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.LeftButton and self.rect().contains(event.position().toPoint()):
            self.clicked.emit()
            event.accept()
            return
        super().mouseReleaseEvent(event)


class HomeLibraryBanner(HoverHomePanel):
    clicked = Signal()

    def __init__(self):
        super().__init__()
        self.enable_thumbnail()

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.LeftButton and self.rect().contains(event.position().toPoint()):
            self.clicked.emit()
            event.accept()
            return
        super().mouseReleaseEvent(event)


# [Archived V11 advanced search] class FilterChipButton(QPushButton):
#     """Compact checkable chip matching Velia's dark industrial UI."""
# 
#     def __init__(self, text='', parent=None):
#         super().__init__(text, parent)
#         self.setCheckable(True)
#         self.setCursor(Qt.PointingHandCursor)
#         self.setMinimumHeight(30)
#         self.setStyleSheet("""
#             QPushButton {
#                 background:#26282c;
#                 color:#ececec;
#                 border:1px solid #424852;
#                 border-radius:10px;
#                 padding:6px 12px;
#                 font-size:12px;
#                 font-weight:600;
#             }
#             QPushButton:hover {
#                 background:#31353b;
#                 border-color:#6d7685;
#             }
#             QPushButton:pressed {
#                 background:#1d2025;
#                 padding-top:7px;
#                 padding-bottom:5px;
#             }
#             QPushButton:checked {
#                 background:#e8edf7;
#                 color:#0f141d;
#                 border-color:#e8edf7;
#             }
#         """)


# [Archived V11 advanced search] class SearchResultCard(ClickableHomePanel):
#     clickedIndex = Signal(int)
# 
#     def __init__(self, index, track, pixmap, parent=None):
#         super().__init__(parent)
#         self.index = index
#         self.track = track
#         self.setCursor(Qt.PointingHandCursor)
#         self.setMinimumSize(190, 260)
#         self.setStyleSheet(
#             'QFrame { background:#11141a; border:1px solid #252d38; border-radius:22px; }')
#         layout = QVBoxLayout(self)
#         layout.setContentsMargins(14, 14, 14, 12)
#         layout.setSpacing(9)
#         self.cover_label = QLabel()
#         self.cover_label.setAlignment(Qt.AlignCenter)
#         self.cover_label.setFixedSize(160, 160)
#         self.cover_label.setStyleSheet('background:#1d222b; border:1px solid #333a45; border-radius:18px;')
#         self.cover_label.setPixmap(_rounded_cover(pixmap, 160, 18))
#         layout.addWidget(self.cover_label, 0, Qt.AlignHCenter)
#         self.title_label = QLabel(track.get('title', '—'))
#         self.title_label.setWordWrap(True)
#         self.title_label.setStyleSheet('font-size:14px; font-weight:700; color:#efefef; background:transparent; border:0;')
#         layout.addWidget(self.title_label)
#         meta_text = ' · '.join(x for x in [track.get('artist', ''), track.get('album', '')] if x)
#         self.meta_label = QLabel(meta_text)
#         self.meta_label.setWordWrap(True)
#         self.meta_label.setStyleSheet('font-size:11px; color:#95a1b4; background:transparent; border:0;')
#         layout.addWidget(self.meta_label)
#         self.tag_label = QLabel('')
#         self.tag_label.setWordWrap(True)
#         self.tag_label.setStyleSheet('font-size:10px; color:#7e8898; background:transparent; border:0;')
#         layout.addWidget(self.tag_label)
#         layout.addStretch(1)
# 
#     def mouseReleaseEvent(self, event):
#         if event.button() == Qt.LeftButton and self.rect().contains(event.position().toPoint()):
#             self.clickedIndex.emit(self.index)
#             event.accept()
#             return
#         super().mouseReleaseEvent(event)











class MusicPage(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("root")
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.settings_store = LocalPreferences(SETTINGS_FILE)
        saved_language = self.settings_store.value("language", "zh")
        APP_SETTINGS["language"] = saved_language if saved_language in ("zh", "en") else "zh"
        self.theme_mode = self.settings_store.value("theme", "system")
        if self.theme_mode not in ("day", "night", "system"):
            self.theme_mode = "system"
        self._localized_labels = []
        self.library_dir = MUSIC_LIBRARY_DIR
        self.library_dir.mkdir(parents=True, exist_ok=True)
        self.cache_dir = CACHE_DIR
        # The extraction cache is disposable. Rebuild it every time the app starts
        # so ZIP contents can never become stale after users replace archives.
        self._clear_music_cache()

        self.tracks = []
        self.local_tracks = []
        self.online_tracks = []
        self.source_kind = "online"
        self.online_limit = 95
        self._submitted_search_query = ''
        self._playlist_visible_cache = None
        self._playlist_rendered_entries = 0
        self._playlist_total_entries = 0
        # Keep scaled cover pixmaps in RAM instead of decoding on every redraw.
        self._cover_pixmap_cache = {}
        self._cover_pixmap_cache_max = 750
        self._search_cache = {}
        # Playback history is stored separately from the existing favorites and
        # cache databases. Only successfully playing tracks enter this list.
        self._recent_history = self._read_recent_history()
        self._local_added_dates = self._read_local_added_dates()
        self._calendar_cover_widgets = {}  # CID -> live thumbnail labels
        self._recent_last_saved = 0.0
        self._recent_active_key = ''
        self._resume_requested = None
        self._calendar_month = date.today().year * 12 + date.today().month - 1
        self._calendar_selected_day = None
        self._search_revision = 0
        self._more_scheduled = False
        self.network = NetworkResults(self)
        self.network.finished.connect(self._network_done)
        self.executor = ThreadPoolExecutor(max_workers=3, thread_name_prefix="velia-artwork")
        self.media_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="velia-audio")
        self.metadata_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="velia-metadata")
        self.lyric_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="velia-lyrics")
        self.translation_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="velia-translation")
        self._translation_pending = set()
        self._audio_after_lyrics = None
        self._selection_token = 0
        self._purge_token = -1
        self._pending_save = False
        self._pending_metadata_save = None
        self._saving_count = 0
        self._cover_pending = set()
        self._credits_pending = set()
        self._lyric_pending = set()
        self._lyric_state = {}  # cid -> loading / ready / absent / failed
        self._lyric_errors = {}
        self._album_preview_pending = set()
        self._album_preview_done = set()
        self._album_supplement_pending = set()
        self._album_supplement_done = set()
        self._album_scanned_at = {}
        self._album_scan_cache_file = PREFERENCE_DIR / 'siren_scanned_albums.json'
        try:
            stored = json.loads(self._album_scan_cache_file.read_text(encoding='utf-8'))
            if isinstance(stored, dict):
                self._album_scanned_at = {str(k): float(v) for k, v in stored.items()
                                          if str(k).isdigit() and isinstance(v, (int, float))}
        except (ValueError, OSError, TypeError):
            pass
        self._albums_scanned_since_save = 0
        self._album_scan_running = False
        self._date_slider_active = False
        self._date_unknown_active = False
        self._date_month_index = 0
        self._song_date_pending = set()
        self._song_date_queue = []
        self._song_date_scan_running = False
        self._song_date_attempt_cache_file = PREFERENCE_DIR / 'siren_song_date_attempts.json'
        try:
            attempts = json.loads(self._song_date_attempt_cache_file.read_text(encoding='utf-8'))
            self._song_date_attempts = attempts if isinstance(attempts, dict) else {}
        except (ValueError, OSError):
            self._song_date_attempts = {}
        self.album_expanded = set()
        self._playlist_promoted_group = ''
        self._playlist_promoted_track = ''
        self._playlist_entry_widgets = {}
        self._cover_widgets = {}
        self.prts_cache_file = PREFERENCE_DIR / "prts_credits.json"
        self.saved_index_file = PREFERENCE_DIR / "siren_saved.json"
        try:
            self.saved_packages = json.loads(self.saved_index_file.read_text(encoding="utf-8"))
            if not isinstance(self.saved_packages, dict):
                self.saved_packages = {}
        except (OSError, ValueError):
            self.saved_packages = {}
        try:
            self.prts_cache = json.loads(self.prts_cache_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.prts_cache = {}
        self.metadata_db = MusicMetadataStore(PREFERENCE_DIR / 'music_metadata.sqlite3')
        # Discovery state must exist before the first catalogue/index signal.
        # Legacy discovery JSON is superseded by the SQLite metadata index.
        self.discovery_selected = {name: set() for name in (
            'origin', 'author', 'year', 'style', 'language', 'kind')}
        self.discovery_buttons = {}
        self.discovery_results = []
        self._discovery_visible_limit = 24
        self.search_index_file = PREFERENCE_DIR / 'prts_music_index.json'
        try:
            cached_index = json.loads(self.search_index_file.read_text(encoding='utf-8'))
            self.music_search_index = cached_index if isinstance(cached_index, dict) else {}
        except (OSError, ValueError):
            self.music_search_index = {}
        self.current_index = -1
        self.current_lyrics = []
        self.current_lyric_index = -1
        self._seeking = False

        # One shared playback-mode control: sequence -> random -> repeat-one.
        self.playback_modes = ("sequence", "random", "repeat_one")
        self.playback_mode = "sequence"

        self.library_state_path = LIBRARY_STATE_FILE
        self.library_state = self._load_library_state()
        self.active_category = "__all__"

        saved_mode = str(self.settings_store.value("playback_mode", "sequence"))
        if saved_mode in self.playback_modes:
            self.playback_mode = saved_mode

        self.desktop_lyrics = DesktopLyricsWindow(
            self, saved_position=self.settings_store.value("desktop_lyrics_position")
        )
        self.desktop_lyrics.positionChanged.connect(self._save_lyrics_position)

        self.player = QMediaPlayer(self)
        self.audio = QAudioOutput(self)
        self.audio.setVolume(0.82)
        self.player.setAudioOutput(self.audio)
        self.player.positionChanged.connect(self._position_changed)
        self.player.durationChanged.connect(self._duration_changed)
        self.player.playbackStateChanged.connect(self._play_state_changed)
        self.player.mediaStatusChanged.connect(self._media_status_changed)

        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(180)
        self._search_timer.timeout.connect(self._rebuild_playlist)
        self._home_discovery_timer = QTimer(self)
        self._home_discovery_timer.setSingleShot(True)
        self._home_discovery_timer.setInterval(180)
        # self._home_discovery_timer.timeout.connect(self._refresh_home_discovery_results)  # archived
        self._build_ui()
        self._load_customization()
        self._apply_theme()
        self._daily_date = date.today().isoformat()
        self.daily_timer = QTimer(self)
        self.daily_timer.setInterval(60 * 1000)
        self.daily_timer.timeout.connect(self._daily_midnight_check)
        self.daily_timer.start()
        QTimer.singleShot(0, self.reload_library)
        QTimer.singleShot(100, self._load_online_catalogue)
        # The retired advanced search stays in source but is not built or run.
        # QTimer.singleShot(150, self._rebuild_discovery_facets)
        # PRTS is optional: use cached index until explicitly refreshed in Settings.
        # QTimer.singleShot(150, self._refresh_music_search_index)

    def _submit(self, kind, fn, *args):
        queue = (self.translation_executor if kind.startswith("translate:") else self.lyric_executor if kind.startswith("lyrics:") else self.media_executor if kind.startswith(("audio:", "save:")) else
                 self.metadata_executor if kind.startswith(("credits:", "catalogue", "wiki:", "music_index", "album_preview:", "album_supplement:", "lyrics:")) else self.executor)
        future = queue.submit(fn, *args)
        def deliver(done):
            try:
                self.network.finished.emit(kind, done.result(), None)
            except Exception as exc:
                try:
                    self.network.finished.emit(kind, None, str(exc))
                except RuntimeError:
                    pass
        future.add_done_callback(deliver)

    def _load_online_catalogue(self):
        snapshot = PREFERENCE_DIR / "siren_catalogue.json"
        try:
            cached = json.loads(snapshot.read_text(encoding="utf-8"))
            if isinstance(cached, list) and cached:
                changed = sum(bool(self._recalculate_cached_asset_date(record))
                              for record in cached if isinstance(record, dict))
                self._install_online_catalogue(cached)
                if changed:
                    self._persist_expanded_catalogue()
        except (OSError, ValueError):
            pass
        self._submit("catalogue", siren.catalogue)

    def _refresh_music_search_index(self):
        # Keep the cached associations usable offline and update them in one request.
        self._submit('music_index', siren.music_search_index)

    @staticmethod
    def _recalculate_cached_asset_date(record):
        """Re-evaluate estimated album dates from ORIGINAL cover URL (V16).

        Old -5d dates can survive several merges/caches. Never shift an
        already-adjusted date a second time or change official API evidence.
        """
        if record.get('date_confidence') == 'confirmed':
            return False
        source = str(record.get('date_source') or '')
        # Do not modify dates manually added from other evidence sources.
        asset_source = source in ('cover_asset_path', 'cover_asset_path_minus_5d',
                                  'cover_asset_path_minus_1d')
        if source and not asset_source:
            return False
        cover_url = str(record.get('cover_url') or '')
        evidence = siren.publication_evidence({'coverUrl': cover_url}) if cover_url else {}
        if evidence.get('date') and evidence.get('source') == 'cover_asset_path_minus_1d':
            expected = evidence['date']
        elif source == 'cover_asset_path_minus_5d' and record.get('date'):
            # Fallback for offline catalogue entries with no surviving cover URL.
            try:
                expected = (datetime.strptime(record['date'], '%Y-%m-%d')
                            + timedelta(days=4)).strftime('%Y-%m-%d')
            except (TypeError, ValueError):
                return False
        elif source == 'cover_asset_path' and record.get('date'):
            try:
                expected = (datetime.strptime(record['date'], '%Y-%m-%d')
                            - timedelta(days=1)).strftime('%Y-%m-%d')
            except (TypeError, ValueError):
                return False
        else:
            return False
        if (record.get('date') == expected
                and source == 'cover_asset_path_minus_1d'
                and record.get('date_confidence') == 'estimated'):
            return False
        record.update(date=expected, date_source='cover_asset_path_minus_1d',
                      date_confidence='estimated')
        return True

    def _install_online_catalogue(self, songs):
        if not isinstance(songs, list) or not songs:
            return False
        previous = {track['cid']: track for track in self.online_tracks}
        current = (self.tracks[self.current_index]
                   if self.source_kind == 'online' and 0 <= self.current_index < len(self.tracks) else None)
        new_tracks = []
        seen = set()
        # Re-check existing in-memory records, too: a previous run may already
        # have loaded old -5d estimates into the active track objects.
        for old in previous.values():
            self._recalculate_cached_asset_date(old)
        for s in songs:
            s = dict(s)
            self._recalculate_cached_asset_date(s)
            cid = str(s.get("cid", ""))
            if not cid.isdigit() or cid in seen:
                continue
            seen.add(cid)
            if cid in previous:
                track = previous[cid]
                for field in ('title', 'artist', 'album', 'album_cid', 'cover_url', 'intro'):
                    if s.get(field):
                        track[field] = s[field]
                self._merge_track_date_evidence(track, s)
                new_tracks.append(track)
                continue
            key = "siren/" + cid
            new_tracks.append({
                "online": True, "cid": cid, "path": key,
                "title": s.get("title", "—"), "artist": s.get("artist", ""),
                "album": s.get("album", ""), "album_cid": s.get("album_cid", ""),
                "cover_url": s.get("cover_url", ""), "cover_bytes": None,
                "date": s.get("date", ""), "date_source": s.get("date_source", ""),
                "date_confidence": s.get("date_confidence", ""),
                "intro": s.get("intro", ""),
                "cover_desc": TXT("塞壬唱片", "Monster Siren"), "track": "", "year": "",
                "duration_ms": 0, "lyrics": [],
                "kind": "ost" if re.search(r"OST\s*$", s.get("album", ""), re.I) else "other",
                "saved_locally": Path(self.saved_packages.get(cid, "")).is_file(),
                "downloaded": False,
                "favorite": bool(self.library_state.get("favorites", {}).get(key)),
                "category": str(self.library_state.get("categories", {}).get(key, "")),
            })
        if not new_tracks:
            return False
        # A partial catalogue response must never delete cached songs. Keep the
        # existing order, append new IDs, and reuse track objects held by playback.
        self.online_tracks = list(previous.values()) + [track for track in new_tracks if track['cid'] not in previous]
        self.metadata_db.sync_catalogue(self.online_tracks)
        self._refresh_date_slider_limits()
        self._bootstrap_metadata_from_cache()
        if hasattr(self, 'metadata_picker'):
            self._update_metadata_picker()
        self._search_cache.clear()
        if self.source_kind == "online":
            self.tracks = self.online_tracks
            self.current_index = (self.tracks.index(current) if current in self.tracks else -1)
            self._rebuild_playlist()
            self.scan_status.setText(TXT(f"塞壬唱片 · {len(self.tracks)} 首", f"Monster Siren · {len(self.tracks)} tracks"))
            if self.current_index < 0 and self.tracks:
                self.select_track(0, autoplay=False)
        self._refresh_daily_song()
        self._refresh_latest_songs()
        self._refresh_recently_played()
        self._refresh_home_calendar_summary()
        self._refresh_release_calendar()
        return True

    def _bootstrap_metadata_from_cache(self):
        """Merge only supported local facts, never call PRTS during classification."""
        for track in self.online_tracks:
            cid = str(track.get('cid') or '')
            title = str(track.get('title') or '')
            album = str(track.get('album') or '')
            lookup = self._discovery_norm(title)
            rec = self.music_search_index.get(lookup, {})
            if not isinstance(rec, dict):
                rec = {}
            credits = self.prts_cache.get(cid, {})
            if not isinstance(credits, dict):
                credits = {}
            ids = rec.get('operator_ids') if isinstance(rec.get('operator_ids'), list) else []
            origin = ''
            if len(ids) == 1:
                profiles = self.music_search_index.get('__operator_profiles__', {})
                profile = profiles.get(ids[0], {}) if isinstance(profiles, dict) else {}
                if isinstance(profile, dict):
                    origin = str(profile.get('nation') or '')
            # A year in PRTS is a release date, not necessarily composition year.
            year = str(credits.get('year') or rec.get('year') or '')
            kind = str(credits.get('kind') or '').upper()
            if not kind or kind == 'OTHER':
                kind = 'OST' if re.search(r'(?:OST|原声带|Original Soundtrack)\s*$', album, re.I) else ''
            self.metadata_db.enrich(cid, {
                'origin': origin,
                'author': credits.get('composer') or '',
                'year': year,
                'style': credits.get('genre') or credits.get('style') or '',
                'language': credits.get('language') or '',
                'kind': kind,
            }, source='cached PRTS / album', source_url=credits.get('url') or '')

    @staticmethod
    def _official_lyrics_job(cid):
        """Fetch official LRC without downloading audio, caching by stable CID.

        A missing lyricUrl is not a networking failure: many instrumental
        releases contain no official lyric file. Never invent lyric lines.
        """
        cid = str(cid)
        if not cid.isdigit():
            return 'failed', [], 'invalid song id'
        LYRIC_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        cached = LYRIC_CACHE_DIR / (cid + '.lrc')
        if cached.is_file():
            parsed = _parse_lrc(cached)
            if parsed:
                return 'ready', parsed, ''
        last_error = ''
        for attempt in range(3):
            try:
                detail = siren.song_detail(cid)
                lyric_url = detail.get('lyricUrl') or detail.get('lyricURL') or ''
                if not lyric_url:
                    return 'absent', [], ''
                raw = siren.fetch_bytes(lyric_url, 4 * 1024 * 1024)
                if not raw:
                    raise ValueError('official lyric file is empty')
                # Atomic write prevents interrupted requests from poisoning the cache.
                temp = cached.with_suffix('.lrc.part')
                try:
                    temp.write_bytes(raw)
                    lyrics = _parse_lrc(temp)
                    if not lyrics:
                        # Official lyrics may be plain text without LRC timestamps.
                        content = raw.decode('utf-8-sig', errors='replace')
                        lines = [line.strip() for line in content.splitlines()
                                 if line.strip() and not re.match(r'^\[(?:ar|al|ti|by|offset):', line.strip(), re.I)]
                        if (lines and not all(line.startswith('[') for line in lines)
                                and not re.search(r'<html|<!doctype|\"code\"\s*:', content[:600], re.I)):
                            lyrics = [(0, lines[:120])]
                    if not lyrics:
                        raise ValueError('official lyric format could not be parsed')
                    temp.replace(cached)
                    return 'ready', lyrics, ''
                finally:
                    temp.unlink(missing_ok=True)
            except Exception as exc:
                last_error = str(exc)
                if attempt < 2:
                    time.sleep(0.4 * (attempt + 1))
        return 'failed', [], last_error[:160]

    def _online_lyric_options(self, track, lines):
        # Official LRC may carry language tags even though cached file is a CID.
        path=LYRIC_CACHE_DIR/(str(track['cid'])+'.lrc')
        code=declared_bilingual(path)
        if not code:
            try:
                match=re.search(r'(?im)^\s*\[(?:la|lang|language)\s*:\s*([^\]]+)\]',path.read_text(encoding='utf-8-sig',errors='replace'))
                code=language_code(match.group(1).strip()) if match else None
            except OSError: pass
        track.setdefault('lyric_languages',{})[code or 'original']=lines
        track['lyric_language']=code or 'original'

    def _request_official_lyrics(self, track):
        """Resolve lyrics for every selected online song, even without play."""
        if not track.get('online'):
            return
        cid = str(track.get('cid') or '')
        if not cid.isdigit():
            return
        existing = track.get('lyrics') or []
        if existing:
            self._lyric_state[cid] = 'ready'
            return
        if cid in self._lyric_pending:
            return
        if self._lyric_state.get(cid) == 'absent':
            return
        cached = LYRIC_CACHE_DIR / (cid + '.lrc')
        if cached.is_file():
            parsed = _parse_lrc(cached)
            if parsed:
                track['lyrics'] = parsed
                self._online_lyric_options(track, parsed)
                self._lyric_state[cid] = 'ready'
                if 0 <= self.current_index < len(self.tracks) and self.tracks[self.current_index] is track:
                    self.current_lyrics = parsed
                    self._update_lyric_roller(-1)
                return
        self._lyric_pending.add(cid)
        self._lyric_state[cid] = 'loading'
        self._submit('lyrics:' + cid, self._official_lyrics_job, cid)

    def _request_translation(self, track):
        if not track.get('lyrics') or not self.settings_store.value('auto_translate', True, type=bool):
            return
        options = track.setdefault('lyric_languages', {})
        target = str(self.settings_store.value('translation_target', 'zh'))
        if target in options or target+'@auto' in options or any(target in c.split('+') for c in options if '@' not in c):
            return
        # Always translate from original material, never from a previously generated translation.
        source_code = track.get('_translation_source_code') or track.get('lyric_language')
        if source_code and ('+' in source_code or '@' in source_code):
            source_code = next((c for c in options if c in vt.LANGUAGES and c != target), None)
        lines = options.get(source_code) or track.get('_translation_original') or track['lyrics']
        if any(isinstance(v,list) and len(v)>1 for _,v in lines): return
        hint = source_code if source_code in vt.LANGUAGES else str(self.settings_store.value('translation_source','auto'))
        token = self._selection_token
        if token in self._translation_pending: return
        self._translation_pending.add(token)
        lines = list(lines)
        threads = int(self.settings_store.value('translation_threads',2))
        download = self.settings_store.value('translation_download',False,type=bool)
        def work():
            source = vt.detect(lines,hint)
            if not source or source==target:return None
            result=vt.translate(lines,source,target,threads,download)
            return source, target, lines, vt.options_for(lines,source,target,result)
        self._submit('translate:'+str(token),work)

    def _audio_lyrics_timeout(self, token):
        if self._audio_after_lyrics == token == self._selection_token and 0 <= self.current_index < len(self.tracks):
            self._audio_after_lyrics=None
            self._start_selected_audio(self.tracks[self.current_index])

    def _start_selected_audio(self, track):
        self.play_btn.setEnabled(False)
        self.scan_status.setText(TXT("正在获取歌曲并缓存…", "Fetching song into temporary cache…"))
        self._submit("audio:"+str(self._selection_token)+":"+track['cid'],self._online_job,dict(track))

    def _network_done(self, kind, value, error):
        if kind=='translation-install':
            self.translation_status.setText(TXT('安装失败：','Installation failed: ')+str(error)[:200] if error else TXT('安装完成；请选择歌曲重试。','Installed; select a song to retry.'))
            return
        if kind.startswith('translate:'):
            token=int(kind.split(':')[1]); self._translation_pending.discard(token)
            if token!=self._selection_token or not 0<=self.current_index<len(self.tracks):return
            if error:
                self.lyric_language_combo.setToolTip(TXT('自动翻译失败：','Automatic translation failed: ')+str(error)[:180])
                self.scan_status.setToolTip(TXT('自动翻译失败：','Automatic translation failed: ')+str(error)[:180])
                print('[Velia translation]',error);return
            if value:
                source,target,lines,options=value
                track=self.tracks[self.current_index]
                existing=track.setdefault('lyric_languages',{})
                track['_translation_source_code']=source
                track['_translation_original']=lines
                existing.pop('original',None)
                existing.setdefault(source,lines)
                existing.update(options)
                track['lyric_language']=source+'+'+target+'@auto'
                track['lyrics']=self.current_lyrics=existing[track['lyric_language']]
                self.current_lyric_index=lyric_index(self.current_lyrics,self.player.position())
                self._sync_lyric_language_combo(track)
                self._update_lyric_roller(self.current_lyric_index)
            return
        if kind.startswith('lyrics:'):
            cid = kind.split(':', 1)[1]
            self._lyric_pending.discard(cid)
            if error:
                state, lyrics, reason = 'failed', [], str(error)
            elif isinstance(value, tuple) and len(value) == 3:
                state, lyrics, reason = value
            else:
                state, lyrics, reason = 'failed', [], 'unexpected lyrics response'
            self._lyric_state[cid] = state
            if reason:
                self._lyric_errors[cid] = reason
            track = next((item for item in self.online_tracks
                          if str(item.get('cid')) == cid), None)
            if track is not None and state == 'ready' and lyrics:
                track['lyrics'] = lyrics
                self._online_lyric_options(track, lyrics)
            if (track is not None and self.current_index >= 0
                    and self.current_index < len(self.tracks)
                    and self.tracks[self.current_index] is track):
                self.current_lyrics = track.get('lyrics', [])
                self.current_lyric_index = -1
                if self.current_lyrics and self.player.position() > 0:
                    self._position_changed(self.player.position())
                else:
                    self._update_lyric_roller(-1)
                self._sync_lyric_language_combo(track)
                self._request_translation(track)
                if self._audio_after_lyrics == self._selection_token:
                    self._audio_after_lyrics=None
                    self._start_selected_audio(track)
            return
        if kind == 'album_directory':
            if error:
                self._album_scan_running = False
                return
            self._begin_album_scan(value or [])
            return
        if kind.startswith('album_preview:'):
            album_id = kind.split(':', 1)[1]
            self._album_preview_pending.discard(album_id)
            if not error:
                self._album_preview_done.add(album_id)
            if not error and isinstance(value, dict):
                self._apply_album_supplement({'album_cid': album_id, 'songs': [
                    {'cid': t.get('cid'), 'intro': value.get('intro') or '',
                     'album_cid': album_id,
                     **{k: siren.publication_evidence(value).get(key, '')
                        for k, key in (('date','date'),('date_source','source'),('date_confidence','confidence'))}}
                    for t in value.get('songs', []) or []]})
            return
        if kind.startswith('album_supplement:'):
            album_id = kind.split(':', 1)[1]
            self._album_supplement_pending.discard(album_id)
            self._album_supplement_done.add(album_id)
            if not error:
                self._apply_album_supplement(value)
                self._album_scanned_at[album_id] = time.time()
                self._albums_scanned_since_save += 1
                if self._albums_scanned_since_save >= 15:
                    self._persist_expanded_catalogue()
                    self._albums_scanned_since_save = 0
            if self._album_scan_queue:
                QTimer.singleShot(300, self._scan_next_album)
            elif not self._album_supplement_pending:
                self._album_scan_running = False
                self._persist_expanded_catalogue()
                self._start_unknown_song_date_scan()
            return
        if kind.startswith('song_date:'):
            cid = kind.split(':', 1)[1]
            self._song_date_pending.discard(cid)
            # Record attempts for bounded retries rather than hammering the API.
            self._song_date_attempts[cid] = time.time()
            if not error and isinstance(value, dict):
                track = next((t for t in self.online_tracks if t['cid'] == cid), None)
                if track is not None and self._merge_track_date_evidence(track, value):
                    if self._date_slider_active or self._date_unknown_active:
                        self._search_timer.start()
            if not self._song_date_queue and not self._song_date_pending:
                self._song_date_scan_running = False
                self._persist_expanded_catalogue()
                try:
                    _write_json(self._song_date_attempt_cache_file, self._song_date_attempts)
                except OSError:
                    pass
            else:
                QTimer.singleShot(250, self._next_unknown_song_date)
            self._update_date_filter_label()
            self._refresh_home_calendar_summary()
            self._refresh_release_calendar()
            return
        if kind == 'music_index':
            if not error and isinstance(value, dict) and value:
                self.music_search_index = value
                self._search_cache.clear()
                _write_json(self.search_index_file, value)
                self._bootstrap_metadata_from_cache()
                if self.source_kind == 'online' and self.search_box.text().strip():
                    self._rebuild_playlist()
                # self._rebuild_discovery_facets()
                # self._refresh_home_discovery_results()
                self._refresh_daily_song()
            return
        if kind.startswith('daily_intro:'):
            cid = kind.split(':', 1)[1]
            if not error and isinstance(value, dict):
                track = next((t for t in self.online_tracks if t['cid'] == cid), None)
                if track:
                    track['intro'] = value.get('intro', '')
                    latest_label = getattr(self, '_home_latest_cover_labels', {}).get(cid)
                if latest_label is not None and _qt_is_valid(latest_label):
                    latest_label.setPixmap(_rounded_cover(self._pixmap_for_track(track, 100), 100, 14))
                if cid == getattr(self, 'home_daily_cid', None):
                        self._refresh_daily_song()
            return
        if kind == "catalogue":
            if error:
                if not self.online_tracks:
                    self.scan_status.setText(TXT("在线曲库暂不可用 · 请检查网络", "Online catalogue unavailable · check connection"))
                return
            if not isinstance(value, list) or not value:
                return
            if self._install_online_catalogue(value):
                # Cache the union, so an incomplete response cannot replace a
                # complete catalogue on the next startup.
                catalogue = [{key: t.get(key, '') for key in
                              ('cid', 'title', 'artist', 'album', 'album_cid', 'cover_url', 'date', 'date_source', 'date_confidence', 'intro')}
                             for t in self.online_tracks]
                _write_json(PREFERENCE_DIR / 'siren_catalogue.json', catalogue)
                QTimer.singleShot(900, self._scan_album_supplements)
        elif kind.startswith("cover:"):
            cid = kind.split(":", 1)[1]
            self._cover_pending.discard(cid)
            if not error and value:
                ARTWORK_DIR.mkdir(parents=True, exist_ok=True)
                (ARTWORK_DIR / (cid + ".img")).write_bytes(value)
                for track in self.online_tracks:
                    if track["cid"] == cid:
                        track["cover_bytes"] = value
                        for cover_key in [key for key in self._cover_pixmap_cache if key[0] == cid]:
                            self._cover_pixmap_cache.pop(cover_key, None)
                        if self.source_kind == "online" and self.current_index >= 0 and self.tracks[self.current_index] is track:
                            self.hero_cover.setPixmap(_rounded_cover(self._pixmap_for_track(track, 112), 112, 17))
                        break
                for label, size, radius in list(self._cover_widgets.get(cid, [])):
                    if not _qt_is_valid(label):
                        continue
                    label.setPixmap(_rounded_cover(self._pixmap_for_track(track, size), size, radius))
                latest_label = getattr(self, '_home_latest_cover_labels', {}).get(cid)
                if latest_label is not None and _qt_is_valid(latest_label):
                    latest_label.setPixmap(_rounded_cover(self._pixmap_for_track(track, 100), 100, 14))
                for calendar_label, cover_size in getattr(self, '_calendar_cover_widgets', {}).get(cid, []):
                    try:
                        if calendar_label.isVisible() and track is not None:
                            calendar_label.setPixmap(_rounded_cover(
                                self._pixmap_for_track(track, cover_size), cover_size, 10))
                    except RuntimeError:
                        pass
                if any(entry.get('key') == 'siren/' + cid for entry in self._recent_history):
                    self._refresh_recently_played()
                if cid == getattr(self, 'home_daily_cid', None):
                    self.home_daily_cover.setText('')
                    self.home_daily_cover.setPixmap(_rounded_cover(self._pixmap_for_track(track, 144), 144, 17))
        elif kind.startswith("audio:"):
            _, token, cid = kind.split(":")
            if int(token) <= self._purge_token:
                if value and value[0].exists():
                    value[0].unlink(missing_ok=True)
                    value[0].with_suffix(".lrc").unlink(missing_ok=True)
                return
            if str(self._selection_token) != token or self.current_index < 0 or self.tracks[self.current_index].get("cid") != cid:
                return
            self.play_btn.setEnabled(True)
            if error:
                self.scan_status.setText(TXT("下载失败：", "Download failed: ") + error[:120])
                return
            track = self.tracks[self.current_index]
            track["downloaded"] = True
            for row in self.playlist_host.findChildren(MusicTrackRow):
                if row.track is track:
                    row.sync_download_state()
            path, detail, album, lyrics = value
            # Lyrics are independently fetched and cached; an audio response
            # without lyrics must not erase lyrics that arrived first.
            if lyrics:
                track["lyrics"] = lyrics
            track["track"] = str(next((i for i, x in enumerate(album.get("songs", [])) if str(x.get("cid")) == cid), -1) + 1) if album else track.get("track", "")
            track["intro"] = (album or {}).get("intro", "") or track.get('intro', '')
            if not track["intro"]:
                self._submit("wiki:" + token, siren.wiki_fallback, track["title"])
            self.current_lyrics = track.get("lyrics", [])
            self._update_lyric_roller(-1)
            self._show_track_details(track)
            self.player.setSource(QUrl.fromLocalFile(str(path)))
            self.player.play()
            self.scan_status.setText(TXT("正在播放 · 临时缓存", "Playing · temporary cache"))
            if self._pending_save:
                self._save_online_track()
        elif kind.startswith("wiki:"):
            _, token = kind.split(":")
            if str(self._selection_token) == token and self.current_index >= 0 and value:
                track = self.tracks[self.current_index]
                if track.get("online") and not track.get("intro"):
                    track["intro"] = value[0]["summary"]
                    track["intro_source"] = value[0]["url"]
                    self._show_track_details(track)
        elif kind.startswith("credits:"):
            key = kind.split(":", 1)[1]
            self._credits_pending.discard(key)
            if not error and isinstance(value, dict):
                self.prts_cache[key] = value
                if isinstance(value, dict):
                    self.metadata_db.enrich(key, {
                        'author': value.get('composer') or '',
                        'year': value.get('year') or '',
                        'language': value.get('language') or '',
                        'style': value.get('genre') or value.get('style') or '',
                        'kind': value.get('kind') or ''},
                        source='cached PRTS', source_url=value.get('url') or '')
                self._search_cache.clear()
                try:
                    _write_json(self.prts_cache_file, self.prts_cache)
                except OSError:
                    pass
            for track in (*self.online_tracks, *self.local_tracks):
                if self._credits_key(track) == key:
                    self._apply_credits(track, value if isinstance(value, dict) else {})
                    self._update_track_discovery_cache(track)
            if key == getattr(self, 'home_daily_cid', None):
                self._refresh_daily_song()
            if self._pending_metadata_save == key:
                self._pending_metadata_save = None
                if 0 <= self.current_index < len(self.tracks) and self._credits_key(self.tracks[self.current_index]) == key:
                    self._save_online_track()
        elif kind.startswith("save:"):
            self._saving_count = max(0, self._saving_count - 1)
            self.clear_cache_btn.setEnabled(self._saving_count == 0)
            self.refresh_btn.setEnabled(self._saving_count == 0)
            self.save_online_btn.setEnabled(True)
            if not error and value:
                cid = kind.split(":", 1)[1]
                self.saved_packages[cid] = str(value)
                _write_json(self.saved_index_file, self.saved_packages)
                for track in self.online_tracks:
                    if track["cid"] == cid:
                        track["saved_locally"] = True
                        break
                for row in self.playlist_host.findChildren(MusicTrackRow):
                    if row.track.get("cid") == cid:
                        row.sync_download_state()
            self.scan_status.setText((TXT("保存失败：", "Save failed: ") + error[:150]) if error else
                                     TXT(f"已保存：{value.name}", f"Saved: {value.name}"))


    def _apply_credits(self, track, credits):
        if credits:
            track["year"] = credits.get("year") or track.get("year", "")
            prior_composer = track.get('composer', '')
            if prior_composer.strip().casefold() in ('塞壬唱片-msr', '塞壬唱片', 'monster siren records'):
                prior_composer = ''
            track["composer"] = credits.get("composer") or prior_composer
            for field in ('performer', 'lyricist', 'arranger', 'character', 'event', 'credited_artist'):
                track[field] = credits.get(field, '')
            track["credits_url"] = credits.get("url", "")
            track["kind"] = credits.get("kind") or track.get("kind", "other")
            artist_parts = [part.strip() for part in re.split(r'[,，、]', track.get('artist') or '')
                            if part.strip() and part.strip().casefold() not in
                            ('塞壬唱片-msr', '塞壬唱片', 'monster siren records')]
            track['artist'] = ', '.join(artist_parts)
            if not track.get('artist') or track['artist'].strip().casefold() in (
                    '塞壬唱片-msr', '塞壬唱片', 'monster siren records'):
                track['artist'] = (credits.get('credited_artist') or credits.get('performer')
                                   or credits.get('composer') or '')
            if self.current_index >= 0 and self.tracks[self.current_index] is track:
                self.detail_values['Artist'].setText(track.get('artist') or '—')
                self.detail_values['Year'].setText(track.get('year') or '—')
                self.hero_artist.setText(track.get('artist') or '')
                self._show_track_details(track)

    def _credits_key(self, track):
        if track.get('online'):
            return track['cid']
        return 'local_' + hashlib.sha1(self._track_key(track['path']).encode('utf-8')).hexdigest()[:16]

    def _request_credits(self, track):
        key = self._credits_key(track)
        cached = self.prts_cache.get(key, {})
        if cached:
            self._apply_credits(track, cached)
        if not cached and bool(self.settings_store.value('auto_prts_credits', False)) and key not in self._credits_pending:
            self._credits_pending.add(key)
            self._submit('credits:' + key, siren.prts_credits, track['title'], track['album'])

    def _online_job(self, track):
        cid = track["cid"]
        detail = siren.song_detail(cid)
        album = {}  # Album information is fetched separately; never block audio.
        url = detail.get("sourceUrl", "")
        suffix = Path(__import__("urllib.parse", fromlist=["urlparse"]).urlparse(url).path).suffix.lower()
        if suffix not in (".wav", ".mp3", ".flac", ".ogg", ".m4a"):
            suffix = ".wav"
        path = CACHE_DIR / "siren" / "audio" / (cid + suffix)
        siren.download(url, path)
        # Lyrics download independently, including when autoplay is disabled.
        return path, detail, album, []

    def _switch_source(self, index):
        self._selection_token += 1
        self.player.stop()
        self.player.setSource(QUrl())
        self.source_kind = self.source_combo.itemData(index)
        self._playlist_promoted_group = ''
        self._playlist_promoted_track = ''
        self.tracks = self.online_tracks if self.source_kind == "online" else self.local_tracks
        self.current_index = -1
        self._sync_lyric_language_combo(None)
        self.current_lyrics = []
        self.current_lyric_index = -1
        self._update_lyric_roller(-1)
        self.online_limit = 95
        self._rebuild_playlist()
        self._refresh_daily_song()
        self.scan_status.setText(TXT(f"已列出 {len(self.tracks)} 首歌曲", f"{len(self.tracks)} tracks available"))
        if self.tracks:
            self.select_track(0, autoplay=False)
        else:
            self.hero_title.setText(TXT("暂无歌曲", "No tracks"))
            self.hero_cover.clear()
            self._sync_hero_favorite()

    def _save_online_track(self):
        if self.current_index < 0 or not self.tracks[self.current_index].get("online"):
            return
        track = self.tracks[self.current_index]
        source = next((p for p in (CACHE_DIR / "siren" / "audio").glob(track["cid"] + ".*") if p.suffix != ".lrc"), None)
        if source is None:
            if self.play_btn.isEnabled():
                self.select_track(self.current_index)
            self._pending_save = True
            self.scan_status.setText(TXT("下载完成后保存到本地…", "Saving after download…"))
            return
        if track["cid"] in self._credits_pending:
            self._pending_metadata_save = track["cid"]
            self.scan_status.setText(TXT("等待 PRTS 发行资料…", "Waiting for PRTS release details…"))
            return
        self._pending_save = False
        self._saving_count += 1
        self.save_online_btn.setEnabled(False)
        self.clear_cache_btn.setEnabled(False)
        self.refresh_btn.setEnabled(False)
        self.scan_status.setText(TXT("后台整理并保存标准歌曲包…", "Creating song package in background…"))
        lyric_path = LYRIC_CACHE_DIR / (str(track['cid']) + '.lrc')
        if not lyric_path.is_file():
            lyric_path = source.with_suffix('.lrc')
        self._submit("save:" + track["cid"], siren.save_ep_zip, dict(track), source,
                     lyric_path, MUSIC_LIBRARY_DIR / "Monster Siren",
                     bool(self.compress_check.isChecked()),
                     int(self.bitrate_combo.currentData()), int(self.sample_combo.currentData()))

    def _show_track_details(self, track):
        for key, name in (("Album", "album"), ("Track", "track"), ("Year", "year"), ("Cover", "cover_desc")):
            self.detail_values[key].setText(str(track.get(name) or "—"))
        if track.get('date'):
            date_label = track['date'][:7]
            if track.get('date_confidence') == 'estimated':
                date_label = track['date'][:10]
                date_label += TXT('（资源日 -1 天，估计）', ' (asset date -1 day, estimated)')
            self.detail_values['Year'].setText(date_label)
        intro = track.get("intro") or ""
        self.album_intro.setText(re.sub(r"<[^>]+>", "", intro)[:500])
        self.album_intro.setToolTip(track.get("intro_source") or
                                    (siren.ROOT + "/" if track.get("online") else ""))
        self.album_intro.setVisible(bool(intro))
        kind = track.get('kind', 'other')
        character = track.get('character', '').strip(' 〖〗')
        event = track.get('event', '').strip(' 〖〗')
        album = track.get('album', '').strip()
        if kind == 'ep' and character:
            context = TXT(f'{character} 的 EP', f'{character} · Operator EP')
        elif kind == 'ost' and event:
            context = TXT(f'{event} 活动 OST', f'{event} · Event OST')
        elif event:
            context = TXT(f'相关活动：{event}', f'Related event: {event}')
        elif kind in ('ep', 'ost', 'op', 'ed') and album:
            context = f'{kind.upper()} · {album}'
        else:
            context = ''
        self.context_label.setText(context)
        self.context_label.setToolTip(track.get('credits_url', ''))
        self.context_label.setVisible(bool(context))
        parts = []
        for field, zh, en in (('composer', '作曲', 'Composer'),
                              ('lyricist', '作词', 'Lyrics'),
                              ('arranger', '编曲', 'Arrangement'),
                              ('performer', '演唱／演奏', 'Performed by')):
            if track.get(field):
                parts.append(TXT(zh, en) + '：' + track[field])
        self.credits_label.setText('    ·    '.join(parts))
        self.credits_label.setToolTip(track.get("credits_url", ""))
        self.credits_label.setVisible(bool(parts))

    def _localized_label(self, zh, en):
        label = QLabel(TXT(zh, en))
        self._localized_labels.append((label, zh, en))
        return label

    def _language_changed(self, index):
        language = self.language_combo.itemData(index)
        if language not in ("zh", "en") or language == APP_SETTINGS["language"]:
            return
        APP_SETTINGS["language"] = language
        self.settings_store.setValue("language", language)
        self.home_btn.setText(TXT('主页', 'Home'))
        self.home_msr_title.setText(TXT('前往明日方舟音乐库', 'Explore Monster Siren'))
        self.home_msr_note.setText(TXT('塞壬唱片 · 在线曲目与本地音乐', 'Monster Siren · online and local music'))
        self.home_msr_button.setText(TXT('进入音乐库  ↗', 'Enter Library  ↗'))
        self.home_recent_heading.setText(TXT('最近听过', 'Recently Played'))
        self.home_calendar_heading.setText(TXT('塞壬发行日历', 'Monster Siren Release Calendar'))
        self.home_calendar_open_btn.setText(TXT('查看发行日历  ↗', 'Open Release Calendar  ↗'))
        self._refresh_recently_played()
        self._refresh_home_calendar_summary()
        self._refresh_release_calendar()
        self.home_daily_heading.setText(TXT('今日舟乐推荐', 'Today’s Arknights Track'))
        self.home_daily_play.setText(TXT('播放今日推荐  ▶', 'Play Today’s Pick  ▶'))
        self.home_guide.setText(TXT('打开使用指南', 'Open User Guide'))
        self._refresh_daily_song()
        for label, zh, en in self._localized_labels:
            label.setText(TXT(zh, en))
        detail_names = {
            "Title": ("歌名", "Title"),
            "Artist": ("艺术家", "Artist"),
            "Album": ("专辑名", "Album"),
            "Track": ("曲目编号", "Track"),
            "Year": ("年份", "Year"),
            "Cover": ("封面", "Cover"),
        }
        for key, (zh, en) in detail_names.items():
            self.detail_labels[key].setText(TXT(zh, en) + ":")
        self.desktop_btn.setText(TXT("桌面歌词", "Desktop Lyrics"))
        self.refresh_btn.setText(TXT("刷新音乐", "Refresh"))
        self.settings_btn.setText(TXT("返回播放器", "Back to Player") if self.settings_btn.isChecked()
                                  else TXT("音乐设置", "Music Settings"))
        self.system_nav.setText(TXT("系统设置", "System Settings"))
        self.customize_nav.setText(TXT("歌词自定义", "Lyrics Customization"))
        self.position_btn.setText(TXT("保存歌词位置", "Save Lyric Position") if self.desktop_lyrics.editing
                                  else TXT("拖动歌词位置", "Move Lyric Position"))
        self.reset_position_btn.setText(TXT("恢复默认位置", "Reset Default Position"))
        for row, (zh, en) in enumerate((("白昼", "Day"), ("黑夜", "Night"),
                                        ("跟随系统主题", "Follow System Theme"))):
            self.theme_combo.setItemText(row, TXT(zh, en))
        self.open_folder_btn.setText(TXT("打开音乐文件夹", "Open Music Folder"))
        self.open_preference_btn.setText(TXT("打开偏好设置文件夹", "Open Preferences Folder"))
        self.source_combo.setItemText(0, TXT("塞壬唱片 · 在线", "Monster Siren · Online"))
        self.source_combo.setItemText(1, TXT("本地音乐", "Local Music"))
        self.search_box.setPlaceholderText(TXT("搜索曲名、干员中英文名、EP / OP / ED / OST…", "Search tracks, operators (CN/EN), EP / OP / ED / OST…"))
        self.save_online_btn.setText(TXT("保存到本地", "Save Locally"))
        self.compress_check.setText(TXT("后台转为 MP3 并压缩", "Convert to MP3 in background"))
        self.clear_cache_btn.setText(TXT("一键清理临时歌曲缓存", "Clear Temporary Song Cache"))
        self.add_category_btn.setToolTip(TXT("新建分类", "New Category"))
        self.batch_add_btn.setToolTip(TXT("批量加入歌曲", "Batch Add Tracks"))
        self.delete_category_btn.setToolTip(TXT("删除当前歌单 / 分类", "Delete Current Playlist / Category"))
        self.hero_favorite_btn.setToolTip(TXT("收藏", "Favorite"))
        self.text_color_btn.setText(TXT("色轮", "Color Wheel"))
        self.bg_color_btn.setText(TXT("背景色轮", "Background Color"))
        self.rainbow_check.setText(TXT("彩虹模式", "Rainbow"))
        self.bg_enable.setText(TXT("启用背景", "Enable Background"))
        for row, (zh, en) in enumerate((("常规", "Regular"), ("中等", "Medium"),
                                        ("粗体", "Bold"), ("特粗", "Extra Bold"))):
            self.weight_combo.setItemText(row, TXT(zh, en))
        for track in self.tracks:
            if track["artist"] in ("未知艺术家", "Unknown Artist"):
                track["artist"] = TXT("未知艺术家", "Unknown Artist")
            if track["cover_desc"] in ("无", "None", "内嵌封面", "Embedded"):
                is_embedded = track["cover_desc"] in ("内嵌封面", "Embedded")
                track["cover_desc"] = TXT("内嵌封面", "Embedded") if is_embedded else TXT("无", "None")
        self._rebuild_category_combo()
        self._rebuild_playlist()
        self._sync_playback_mode_button()
        self.scan_status.setText(TXT(f"已读取 {len(self.tracks)} 首歌曲",
                                     f"{len(self.tracks)} tracks loaded"))
        if self.current_index >= 0:
            track = self.tracks[self.current_index]
            self.hero_artist.setText(track["artist"])
            self.detail_values["Artist"].setText(track["artist"])
            self.detail_values["Cover"].setText(track["cover_desc"])
        else:
            self.hero_title.setText(TXT("未选择歌曲", "No track selected"))
        self._sync_lyric_language_combo(self.tracks[self.current_index] if 0 <= self.current_index < len(self.tracks) else None)
        self._update_lyric_roller(self.current_lyric_index)
        self.window().setWindowTitle(TXT("Velia音乐播放器", "Velia Music Player"))
        if self.desktop_lyrics.editing:
            self.desktop_lyrics.set_position_editing(False)
            self.desktop_lyrics.set_position_editing(True)

    def _effective_theme(self):
        if self.theme_mode != "system":
            return self.theme_mode
        hints = QApplication.instance().styleHints()
        return "day" if hints.colorScheme() == Qt.ColorScheme.Light else "night"

    def _apply_theme(self):
        global ACTIVE_THEME
        ACTIVE_THEME = self._effective_theme()
        _STAR_CACHE.clear()
        QApplication.instance().setStyleSheet(theme_css(STYLE))
        self._rebuild_playlist()
        if 0 <= self.current_index < len(self.tracks):
            track = self.tracks[self.current_index]
            self.hero_cover.setPixmap(_rounded_cover(self._pixmap_for_track(track, 112), 112, 17))
        self._update_lyric_roller(self.current_lyric_index)
        for widget in [self, *self.findChildren(QWidget)]:
            recolor_widget(widget)
            if isinstance(widget, (RoundedStarButton, FolderAddButton,
                                   VisibleComboBox, VisibleCheckBox, VisibleFontComboBox)):
                widget.update()
        day = ACTIVE_THEME == 'day'
        if hasattr(self, 'home_news_carousel'):
            self.home_news_carousel.set_theme(day)
        for card in self.findChildren(QFrame, 'homePanel'):
            card.setStyleSheet('QFrame#homePanel { background:%s; border:1px solid %s; border-radius:24px; } '
                               'QFrame#homePanel:hover { border-color:%s; }' %
                               (('#ffffff', '#c7d2df', '#7890b3') if day else
                                ('#15181f', '#303742', '#7790b9')))
        for banner in self.findChildren(QFrame, 'homeBanner'):
            banner.setStyleSheet('QFrame#homeBanner { background:%s; border:1px solid %s; border-radius:27px; } '
                                 'QFrame#homeBanner:hover { border-color:%s; }' %
                                 (('#e6edf6', '#bac8d9', '#7890b3') if day else
                                  ('#202836', '#475369', '#92a8ce')))
        self.home_msr_note.setStyleSheet('color:%s; background:transparent; border:0;' %
                                         ('#455a74' if day else '#afb9cc'))
        for holder in self.findChildren(QLabel, 'homeThumbnail'):
            holder.setStyleSheet('QLabel#homeThumbnail { background:%s; border:1px dashed %s; border-radius:17px; color:%s; }' %
                                 (('#d8e2ef', '#8699af', '#455a74') if day else
                                  ('#303a4d', '#69758a', '#c6cfdb')))
        for holder in self.findChildren(QLabel, 'homeBackground'):
            holder.setStyleSheet('QLabel#homeBackground { background:%s; color:%s; border:0; border-radius:19px; }' %
                                 (('#d7e1ee', '#657994') if day else ('#273244', '#a2b1cb')))
        for holder in self.findChildren(QLabel, 'homeLikedCover'):
            holder.setStyleSheet('QLabel#homeLikedCover { background:%s; border:1px dashed %s; border-radius:12px; }' %
                                 (('#d8e2ef', '#8699af') if day else ('#303a4d', '#69758a')))
        self.home_daily_cover.setStyleSheet('background:%s; border:1px dashed %s; border-radius:17px;' %
                                            (('#d8e2ef', '#8699af') if day else ('#303a4d', '#69758a')))
        # Rebuild the six lightweight cards to match the active day/night palette.
        self._home_latest_ids = ()
        self._refresh_latest_songs()
        self._refresh_recently_played()
        self.setStyleSheet("QWidget#root { background: #f3f5f8; }" if ACTIVE_THEME == "day"
                           else "QWidget#root { background: #070707; }")
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor("#f3f5f8" if ACTIVE_THEME == "day" else "#070707"))

    def _theme_changed(self, index):
        theme = self.theme_combo.itemData(index)
        if theme not in ("day", "night", "system"):
            return
        self.theme_mode = theme
        self.settings_store.setValue("theme", theme)
        self._apply_theme()

    def _system_theme_changed(self, _scheme):
        if self.theme_mode == "system":
            self._apply_theme()

    def _select_settings_page(self, index):
        self.settings_content_stack.setCurrentIndex(index)
        self.system_nav.setChecked(index == 0)
        self.customize_nav.setChecked(index == 1)
        self.metadata_nav.setChecked(index == 2)

    def _track_key(self, path):
        if isinstance(path, str) and path.startswith("siren/"):
            return path
        resolved = Path(path).resolve()
        for extracted, archive_key in getattr(self, "archive_roots", {}).items():
            try:
                inside = resolved.relative_to(extracted)
                return "archive:" + archive_key + "!/" + inside.as_posix()
            except ValueError:
                continue
        try:
            return str(resolved.relative_to(self.library_dir.resolve())).replace("\\", "/")
        except Exception:
            return str(resolved).replace("\\", "/")

    def _load_library_state(self):
        try:
            if self.library_state_path.exists():
                raw = json.loads(self.library_state_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    raw.setdefault("favorites", {})
                    raw.setdefault("categories", {})
                    raw.setdefault("custom_categories", [])
                    return raw
        except Exception:
            pass
        return {"favorites": {}, "categories": {}, "custom_categories": []}

    def _save_library_state(self):
        try:
            _write_json(self.library_state_path, self.library_state)
        except Exception:
            pass

    def _all_categories(self):
        builtins = [
            ("__all__", TXT("全部歌曲", "All Songs")),
            ("__favorites__", TXT("收藏", "Favorites")),
            ("__uncategorized__", TXT("未分类", "Uncategorized")),
        ]
        custom = sorted(
            {str(x).strip() for x in self.library_state.get("custom_categories", []) if str(x).strip()},
            key=str.casefold
        )
        return builtins, custom

    def _rebuild_category_combo(self):
        current = self.active_category
        self.category_combo.blockSignals(True)
        self.category_combo.clear()
        builtins, custom = self._all_categories()
        for key, label in builtins:
            self.category_combo.addItem(label, key)
        for name in custom:
            self.category_combo.addItem(name, name)
        ix = self.category_combo.findData(current)
        if ix < 0:
            ix = 0
            self.active_category = "__all__"
        self.category_combo.setCurrentIndex(ix)
        self.category_combo.blockSignals(False)
        if hasattr(self, "batch_add_btn"):
            self._sync_batch_add_button()

    def _category_changed(self, _index):
        self.active_category = self.category_combo.currentData() or "__all__"
        self._sync_batch_add_button()
        self._rebuild_playlist()

    def _sync_batch_add_button(self):
        custom_categories = {
            str(x).strip()
            for x in self.library_state.get("custom_categories", [])
            if str(x).strip()
        }
        is_custom = self.active_category in custom_categories
        self.batch_add_btn.setVisible(is_custom)

        # Built-in views (All Songs / Favorites / Uncategorized) are protected.
        # Only user-created playlists/categories may be deleted.
        if hasattr(self, "delete_category_btn"):
            self.delete_category_btn.setVisible(is_custom)
            self.delete_category_btn.setEnabled(is_custom)

    def _batch_add_to_active_category(self):
        """Assign multiple tracks to the currently selected custom category."""
        custom_categories = {
            str(x).strip()
            for x in self.library_state.get("custom_categories", [])
            if str(x).strip()
        }
        category = self.active_category
        if category not in custom_categories:
            return

        dialog = QDialog(self)
        dialog.setWindowTitle(TXT(
            f"批量加入 · {category}",
            f"Batch Add · {category}"
        ))
        dialog.resize(520, 620)

        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(10)

        title = QLabel(TXT(
            f"选择要加入「{category}」的歌曲",
            f"Select tracks to add to “{category}”"
        ))
        title.setStyleSheet("font-size:16px; font-weight:700;")
        layout.addWidget(title)

        hint = QLabel(TXT(
            "可同时选择多首歌曲。已经属于该分类的歌曲会预先选中。",
            "Select multiple tracks at once. Tracks already in this category are pre-selected."
        ))
        hint.setWordWrap(True)
        hint.setStyleSheet("color:#777; font-size:11px;")
        layout.addWidget(hint)

        track_list = QListWidget()
        track_list.setSelectionMode(QAbstractItemView.MultiSelection)
        track_list.setAlternatingRowColors(False)

        for i, track in enumerate(self.tracks):
            title_text = track.get("title") or Path(track["path"]).stem
            artist_text = track.get("artist") or TXT("未知艺术家", "Unknown Artist")
            item = QListWidgetItem(f"{title_text}   —   {artist_text}")
            item.setData(Qt.UserRole, i)
            track_list.addItem(item)
            if track.get("category", "") == category:
                item.setSelected(True)

        layout.addWidget(track_list, 1)

        select_row = QHBoxLayout()
        select_all = FloatingButton(TXT("全选", "Select All"))
        select_none = FloatingButton(TXT("清空选择", "Clear Selection"))
        select_all.setObjectName("chipButton")
        select_none.setObjectName("chipButton")
        select_all.clicked.connect(lambda: [
            track_list.item(i).setSelected(True)
            for i in range(track_list.count())
        ])
        select_none.clicked.connect(lambda: track_list.clearSelection())
        select_row.addWidget(select_all)
        select_row.addWidget(select_none)
        select_row.addStretch(1)
        layout.addLayout(select_row)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setText(TXT("应用", "Apply"))
        buttons.button(QDialogButtonBox.Cancel).setText(TXT("取消", "Cancel"))
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)

        if dialog.exec() != QDialog.Accepted:
            return

        selected_indices = {
            int(item.data(Qt.UserRole))
            for item in track_list.selectedItems()
        }

        categories = self.library_state.setdefault("categories", {})

        # Batch editor semantics:
        # - selected tracks become members of the current category;
        # - tracks that were in this category but are now unselected are removed
        #   from this category and return to Uncategorized.
        for i, track in enumerate(self.tracks):
            key = self._track_key(track["path"])
            current = track.get("category", "")

            if i in selected_indices:
                categories[key] = category
                track["category"] = category
            elif current == category:
                categories.pop(key, None)
                track["category"] = ""

        self._save_library_state()
        self._rebuild_playlist()

    def _create_category(self):
        name, ok = QInputDialog.getText(
            self,
            TXT("新建分类", "New Category"),
            TXT("分类名称：", "Category name:")
        )
        name = str(name).strip()
        if not ok or not name:
            return
        reserved = {
            TXT("全部歌曲", "All Songs").casefold(),
            TXT("收藏", "Favorites").casefold(),
            TXT("未分类", "Uncategorized").casefold(),
        }
        if name.casefold() in reserved:
            return
        cats = self.library_state.setdefault("custom_categories", [])
        if name not in cats:
            cats.append(name)
            self._save_library_state()
        self.active_category = name
        self._rebuild_category_combo()
        self._rebuild_playlist()

    def _delete_active_category(self):
        custom_categories = [
            str(x).strip()
            for x in self.library_state.get("custom_categories", [])
            if str(x).strip()
        ]
        category = str(self.active_category or "").strip()
        if category not in custom_categories:
            return

        member_count = sum(
            1
            for track in self.tracks
            if str(track.get("category", "")) == category
        )

        box = QMessageBox(self)
        box.setIcon(QMessageBox.Warning)
        box.setWindowTitle(TXT("删除歌单", "Delete Playlist"))
        box.setText(TXT(
            f"确定删除歌单「{category}」吗？",
            f"Delete playlist “{category}”?"
        ))
        box.setInformativeText(TXT(
            f"其中的 {member_count} 首歌曲不会从电脑中删除，只会回到“未分类”。此操作无法撤销。",
            f"The {member_count} track(s) will not be deleted from your computer; they will return to Uncategorized. This cannot be undone."
        ))

        delete_btn = box.addButton(
            TXT("删除", "Delete"),
            QMessageBox.DestructiveRole
        )
        box.addButton(
            TXT("取消", "Cancel"),
            QMessageBox.RejectRole
        )
        box.exec()

        if box.clickedButton() is not delete_btn:
            return

        # Remove the category definition.
        self.library_state["custom_categories"] = [
            name for name in custom_categories
            if name != category
        ]

        # Remove all track -> category assignments pointing at it.
        categories = self.library_state.setdefault("categories", {})
        for key in list(categories.keys()):
            if str(categories.get(key, "")) == category:
                categories.pop(key, None)

        # Keep the in-memory track objects in sync immediately.
        for track in self.tracks:
            if str(track.get("category", "")) == category:
                track["category"] = ""

        self.active_category = "__all__"
        self._save_library_state()
        self._rebuild_category_combo()
        self._rebuild_playlist()

    def _set_track_favorite(self, index, favorite):
        if not (0 <= index < len(self.tracks)):
            return
        track = self.tracks[index]
        key = self._track_key(track["path"])
        favs = self.library_state.setdefault("favorites", {})
        if favorite:
            favs[key] = True
        else:
            favs.pop(key, None)
        track["favorite"] = bool(favorite)
        self._save_library_state()
        if self.active_category == "__favorites__":
            self._rebuild_playlist()

    def _set_track_category_dialog(self, index):
        if not (0 <= index < len(self.tracks)):
            return

        track = self.tracks[index]
        current = track.get("category", "")
        custom = sorted(
            {str(x).strip() for x in self.library_state.get("custom_categories", []) if str(x).strip()},
            key=str.casefold
        )

        choices = [TXT("未分类", "Uncategorized")] + custom + [TXT("＋ 新建分类…", "＋ New Category…")]
        default_index = 0
        if current in custom:
            default_index = custom.index(current) + 1

        choice, ok = QInputDialog.getItem(
            self,
            TXT("歌曲分类", "Track Category"),
            TXT("将这首歌分类到：", "Place this track in:"),
            choices,
            default_index,
            False,
        )
        if not ok:
            return

        new_name_label = TXT("＋ 新建分类…", "＋ New Category…")
        uncategorized_label = TXT("未分类", "Uncategorized")

        if choice == new_name_label:
            name, created = QInputDialog.getText(
                self,
                TXT("新建分类", "New Category"),
                TXT("分类名称：", "Category name:")
            )
            if not created:
                return
            choice = str(name).strip()
            if not choice:
                return
            cats = self.library_state.setdefault("custom_categories", [])
            if choice not in cats:
                cats.append(choice)
        elif choice == uncategorized_label:
            choice = ""

        key = self._track_key(track["path"])
        categories = self.library_state.setdefault("categories", {})
        if choice:
            categories[key] = choice
        else:
            categories.pop(key, None)

        track["category"] = choice
        self._save_library_state()
        self._rebuild_category_combo()
        self._rebuild_playlist()

    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(28, 22, 28, 22)
        root.setSpacing(12)

        top = QHBoxLayout()
        title = self._localized_label("Velia音乐播放器", "Velia Music Player")
        title.setObjectName("pageTitle")
        top.addWidget(title)
        top.addStretch(1)

        self.desktop_btn = FloatingButton(TXT("桌面歌词", "Desktop Lyrics"))
        self.desktop_btn.setCheckable(True)
        self.desktop_btn.setObjectName("chipButton")
        self.desktop_btn.toggled.connect(self._toggle_desktop_lyrics)
        top.addWidget(self.desktop_btn)

        self.refresh_btn = FloatingButton(TXT("刷新音乐", "Refresh"))
        self.refresh_btn.setObjectName("chipButton")
        self.refresh_btn.clicked.connect(self._refresh_music_library)
        top.addWidget(self.refresh_btn)

        self.settings_btn = FloatingButton(TXT("音乐设置", "Music Settings"))
        self.settings_btn.setCheckable(True)
        self.settings_btn.setObjectName("chipButton")
        self.settings_btn.toggled.connect(self._toggle_settings)
        top.addWidget(self.settings_btn)
        root.addLayout(top)

        self.main_stack = QStackedWidget()
        root.addWidget(self.main_stack, 1)
        self.main_stack.addWidget(self._build_player_view())
        self.main_stack.addWidget(self._build_settings_view())
        self.main_stack.addWidget(self._build_home_view())
        # Archived advanced search V11, retained as commented-out UI.
        # self.main_stack.addWidget(self._build_discovery_view())
        self.main_stack.addWidget(self._build_date_filter_view())
        self.main_stack.addWidget(self._build_release_calendar_view())
        self.main_stack.addWidget(self._build_news_detail_view())
        self._page_before_settings = 2
        self.home_btn = FloatingButton(TXT("主页", "Home"))
        self.home_btn.clicked.connect(lambda: self.main_stack.setCurrentIndex(2))
        top.insertWidget(1, self.home_btn)
        self.main_stack.setCurrentIndex(2)
        self._debug_last_ctrl_s = 0.0
        self._debug_refreshing_home = False
        self._debug_refresh_shortcut = QShortcut(QKeySequence('Ctrl+R'), self)
        self._debug_refresh_shortcut.setContext(Qt.WindowShortcut)
        self._debug_refresh_shortcut.activated.connect(self._debug_reset_home)
        self._debug_sit_shortcut = QShortcut(QKeySequence('Ctrl+S'), self)
        self._debug_sit_shortcut.setContext(Qt.WindowShortcut)
        self._debug_sit_shortcut.activated.connect(self._debug_double_ctrl_s)

    def _debug_reset_home(self):
        """Rebuild the Home page once without resetting audio or network services."""
        if self._debug_refreshing_home:
            return
        self._debug_refreshing_home = True
        try:
            self._debug_last_ctrl_s = 0.0
            old_home = self.main_stack.widget(2)
            # Home widgets are deleted by Qt; Python dictionaries may still hold
            # their wrappers. Reset the ID sentinel as well as every cached label
            # BEFORE any queued network response can refresh the new page.
            self._home_latest_ids = ()
            self._home_latest_cover_labels = {}
            self._home_latest_age_labels = {}
            overlay = getattr(self, 'home_spine_overlay', None)
            if overlay is not None:
                # Stop the old pet before creating another animation instance.
                overlay.hide()
                timer = getattr(overlay, '_timer', None)
                if timer is not None:
                    timer.stop()
            self.main_stack.removeWidget(old_home)
            old_home.hide()
            old_home.deleteLater()
            fresh_home = self._build_home_view()
            self.main_stack.insertWidget(2, fresh_home)
            self.main_stack.setCurrentIndex(2)
            QTimer.singleShot(0, self.home_spine_overlay.reposition)
        finally:
            self._debug_refreshing_home = False

    def _debug_double_ctrl_s(self):
        """Require two Ctrl+S presses within 900 ms before force-sitting."""
        now = time.monotonic()
        previous = self._debug_last_ctrl_s
        self._debug_last_ctrl_s = now
        if self.main_stack.currentIndex() != 2:
            self._debug_last_ctrl_s = 0.0
            return
        if previous and 0.08 <= now-previous <= 0.9:
            self._debug_last_ctrl_s = 0.0
            overlay = getattr(self, 'home_spine_overlay', None)
            if overlay is not None:
                overlay.force_pet_sit()

    # ------------------------------------------------------------------
    # Recently Played: small local JSON, never records merely browsing a song.
    # ------------------------------------------------------------------
    @staticmethod
    def _read_recent_history():
        try:
            entries = json.loads(RECENTLY_PLAYED_FILE.read_text(encoding='utf-8'))
            if isinstance(entries, list):
                return [row for row in entries if isinstance(row, dict) and
                        isinstance(row.get('key'), str)][:60]
        except (OSError, ValueError, TypeError):
            pass
        return []

    def _recent_key(self, track):
        if track.get('online') and track.get('cid'):
            return 'siren/' + str(track['cid'])
        return self._track_key(track.get('path', ''))

    def _recent_track_lookup(self, entry):
        key = str(entry.get('key') or '')
        if key.startswith('siren/'):
            cid = key.split('/', 1)[1]
            for idx, item in enumerate(self.online_tracks):
                if str(item.get('cid')) == cid:
                    return 'online', idx, item
        else:
            for idx, item in enumerate(self.local_tracks):
                if self._recent_key(item) == key:
                    return 'local', idx, item
        return None

    def _record_recent_play(self):
        if not 0 <= self.current_index < len(self.tracks):
            return
        item = self.tracks[self.current_index]
        key = self._recent_key(item)
        if not key:
            return
        previous = next((x for x in self._recent_history if x.get('key') == key), {})
        entry = {'key': key, 'title': str(item.get('title') or ''),
                 'album': str(item.get('album') or ''),
                 'position_ms': int(previous.get('position_ms') or 0),
                 'last_played': datetime.now().isoformat(timespec='seconds')}
        self._recent_history = [entry] + [x for x in self._recent_history
                                         if x.get('key') != key][:59]
        self._recent_active_key = key
        self._persist_recent_history()
        self._refresh_recently_played()

    def _save_recent_position(self, force=False):
        if not self._recent_active_key:
            return
        now = time.monotonic()
        if not force and now - self._recent_last_saved < 12:
            return
        item = next((x for x in self._recent_history
                     if x.get('key') == self._recent_active_key), None)
        if item is None:
            return
        position = max(0, int(self.player.position()))
        duration = int(self.player.duration())
        # Finishing a song restarts it rather than resuming in the last seconds.
        if duration > 0 and position >= duration - 3000:
            position = 0
        item['position_ms'] = position
        self._persist_recent_history()
        self._recent_last_saved = now

    def _persist_recent_history(self):
        try:
            _write_json(RECENTLY_PLAYED_FILE, self._recent_history[:60])
        except OSError:
            pass

    def _open_recent_track(self, key):
        entry = next((x for x in self._recent_history if x.get('key') == key), None)
        if not entry:
            return
        resolved = self._recent_track_lookup(entry)
        if not resolved:
            return
        source, index, _ = resolved
        if self.source_kind != source:
            self.source_combo.setCurrentIndex(0 if source == 'online' else 1)
        # The source change may have refreshed the track list.
        resolved = self._recent_track_lookup(entry)
        if not resolved:
            return
        _, index, track = resolved
        self.main_stack.setCurrentIndex(0)
        self._open_and_promote_track(index, autoplay=True)
        # _open_and_promote_track() eventually selects the song. Delay seeking
        # until the source announces its real duration (online may download).
        self._resume_requested = (key, int(entry.get('position_ms') or 0))
        if self.player.duration() > 0:
            self._duration_changed(self.player.duration())

    def _refresh_recently_played(self):
        if not hasattr(self, 'home_recent_row'):
            return
        holder = self.home_recent_row
        while holder.count():
            item = holder.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        rows = [(entry, self._recent_track_lookup(entry)) for entry in self._recent_history]
        rows = [(entry, found) for entry, found in rows if found is not None][:6]
        if not rows:
            empty = QLabel(TXT('还没有播放记录 · 播放歌曲后会自动出现',
                               'No listening history yet · play a track to begin'))
            empty.setStyleSheet('color:#98a7ba; font-size:13px; border:0; background:transparent;')
            holder.addWidget(empty)
        for entry, (_, _, track) in rows:
            card = ClickableHomePanel()
            card.setCursor(Qt.PointingHandCursor)
            card.setFixedWidth(184)
            card.setMinimumHeight(167)
            card.setStyleSheet('QFrame { background:%s; border:1px solid %s; border-radius:18px; } '
                               'QFrame:hover { border-color:%s; }' %
                               (('#edf2f8', '#bac7d8', '#7f98b9') if ACTIVE_THEME == 'day'
                                else ('#161c26', '#354153', '#809ac4')))
            card.clicked.connect(lambda key=entry['key']: self._open_recent_track(key))
            col = QVBoxLayout(card)
            col.setContentsMargins(12, 10, 12, 10)
            col.setSpacing(6)
            cover = QLabel()
            cover.setFixedSize(88, 88)
            cover.setAlignment(Qt.AlignCenter)
            cover.setAttribute(Qt.WA_TransparentForMouseEvents, True)
            cover.setPixmap(_rounded_cover(self._pixmap_for_track(track, 88), 88, 12))
            col.addWidget(cover, 0, Qt.AlignHCenter)
            name = QLabel(str(track.get('title') or '—'))
            name.setWordWrap(True)
            name.setMaximumHeight(38)
            name.setAttribute(Qt.WA_TransparentForMouseEvents, True)
            name.setStyleSheet('font-size:12px; font-weight:700; border:0; background:transparent;')
            col.addWidget(name)
            resume = QLabel(TXT('继续收听  ·  ', 'Resume  ·  ') + _format_ms(int(entry.get('position_ms') or 0)))
            resume.setAttribute(Qt.WA_TransparentForMouseEvents, True)
            resume.setStyleSheet('color:#8b9aaf; font-size:10px; border:0; background:transparent;')
            col.addWidget(resume)
            holder.addWidget(card)
            if track.get('online'):
                self._ensure_cover(track)
        holder.addStretch(1)

    # ------------------------------------------------------------------
    # Added-date registry is deliberately separate from release metadata.
    # User-imported tracks: first day Velia observed the file in local/music.
    # Store a stable per-track key so refresh/restart doesn't reset it.
    # ------------------------------------------------------------------
    @staticmethod
    def _read_local_added_dates():
        try:
            values = json.loads(LOCAL_ADDED_FILE.read_text(encoding='utf-8'))
            if isinstance(values, dict):
                return {str(k): str(v) for k, v in values.items()
                        if isinstance(k, str) and isinstance(v, str)
                        and re.fullmatch(r'\d{4}-\d{2}-\d{2}', v)}
        except (OSError, ValueError, TypeError):
            pass
        return {}

    def _register_local_added_dates(self, tracks):
        """Persist the first observed day; refresh must never rewrite it."""
        today = date.today().isoformat()
        modified = False
        for track in tracks:
            if track.get('_siren_saved_copy'):
                continue  # An official song saved locally is not a new user import.
            key = self._track_key(track.get('path', ''))
            if not key:
                continue
            if key not in self._local_added_dates:
                self._local_added_dates[key] = today
                modified = True
            track['added_date'] = self._local_added_dates[key]
        if modified:
            try:
                _write_json(LOCAL_ADDED_FILE, self._local_added_dates)
            except OSError:
                pass
        if hasattr(self, 'calendar_days_grid'):
            self._refresh_home_calendar_summary()
            self._refresh_release_calendar()

    # ------------------------------------------------------------------
    # Release calendar: official / estimated release dates for online tracks,
    # first-added dates for user-imported local audio (never conflate them).
    # ------------------------------------------------------------------
    def _calendar_dated_entries(self, month=None, day=None):
        results = []
        for track in self.online_tracks:
            raw = str(track.get('date') or '')
            try:
                stamp = datetime.strptime(raw[:10], '%Y-%m-%d').date()
            except (ValueError, TypeError):
                continue
            index_month = stamp.year * 12 + stamp.month - 1
            if month is not None and index_month != month:
                continue
            if day is not None and stamp.day != day:
                continue
            confidence = ('official' if track.get('date_confidence') == 'confirmed'
                          else 'estimated')
            results.append((stamp, track, confidence))
        for track in self.local_tracks:
            if track.get('_siren_saved_copy'):
                continue
            key = self._track_key(track.get('path', ''))
            raw = str(self._local_added_dates.get(key) or track.get('added_date') or '')
            try:
                stamp = datetime.strptime(raw[:10], '%Y-%m-%d').date()
            except (ValueError, TypeError):
                continue
            if month is not None and stamp.year * 12 + stamp.month - 1 != month:
                continue
            if day is not None and stamp.day != day:
                continue
            results.append((stamp, track, 'added'))
        results.sort(key=lambda item: (item[0], str(item[1].get('title') or '')))
        return results

    def _calendar_dated_tracks(self, month=None, day=None):
        """Backwards-compatible official release list for home summary."""
        return [(stamp, track) for stamp, track, kind in self._calendar_dated_entries(month, day)
                if kind != 'added']

    @staticmethod
    def _calendar_release_group(track):
        return (str(track.get('album_cid') or '') or
                str(track.get('album') or '').strip().casefold() or
                str(track.get('cid') or track.get('path') or ''))

    def _calendar_open_track(self, track):
        if track.get('online'):
            self._open_latest_track(str(track.get('cid') or ''))
            return
        key = self._track_key(track.get('path', ''))
        for index, candidate in enumerate(self.local_tracks):
            if self._track_key(candidate.get('path', '')) == key:
                if self.source_kind != 'local':
                    # Source switches reset the current visible playlist.
                    self.source_combo.setCurrentIndex(1)
                self.main_stack.setCurrentIndex(0)
                self._open_and_promote_track(index, autoplay=False)
                return

    def _calendar_click_day(self, day):
        self._calendar_selected_day = day
        self._refresh_release_calendar()

    def _refresh_home_calendar_summary(self):
        if not hasattr(self, 'home_calendar_summary'):
            return
        current = date.today()
        month = current.year * 12 + current.month - 1
        found = self._calendar_dated_entries(month)
        confirmed = sum(kind == 'official' for _, _, kind in found)
        estimated = sum(kind == 'estimated' for _, _, kind in found)
        added = sum(kind == 'added' for _, _, kind in found)
        self.home_calendar_summary.setText(TXT(
            f'{current.year} 年 {current.month} 月 · {len(found)} 首（官方 {confirmed} / 估计 {estimated} / 加入 {added}）',
            f'{current:%B %Y} · {len(found)} tracks ({confirmed} official / {estimated} estimated / {added} added)'))

    def _open_release_calendar(self):
        self._calendar_month = date.today().year * 12 + date.today().month - 1
        self._calendar_selected_day = None
        self._refresh_release_calendar()
        self.main_stack.setCurrentIndex(4)

    def _calendar_step_month(self, delta):
        latest = date.today().year * 12 + date.today().month - 1
        self._calendar_month = min(latest, max(2018 * 12, self._calendar_month + delta))
        self._calendar_selected_day = None
        self._refresh_release_calendar()

    def _build_release_calendar_view(self):
        page = QScrollArea()
        page.setWidgetResizable(True)
        page.setFrameShape(QFrame.NoFrame)
        host = QWidget()
        layout = QVBoxLayout(host)
        layout.setContentsMargins(32, 24, 32, 28)
        layout.setSpacing(15)
        toolbar = QHBoxLayout()
        heading = QLabel(TXT('塞壬发行日历', 'Monster Siren Release Calendar'))
        heading.setStyleSheet('font-size:24px; font-weight:700;')
        toolbar.addWidget(heading)
        toolbar.addStretch(1)
        back = FloatingButton(TXT('返回主页', 'Back to Home'))
        back.clicked.connect(lambda: self.main_stack.setCurrentIndex(2))
        toolbar.addWidget(back)
        layout.addLayout(toolbar)
        description = QLabel(TXT(
            '每个日期显示专辑封面。官方日期和资源路径估计日期分开标注；自己添加的歌曲按首次加入 Velia 的日期显示「加入日期」。',
            'Album covers by date. Official and estimated dates are distinguished; imported local music uses the first-added date.'))
        description.setWordWrap(True)
        description.setStyleSheet('color:#8e9eb1; font-size:12px;')
        layout.addWidget(description)
        navigator = QHBoxLayout()
        prev = FloatingButton('◀')
        prev.clicked.connect(lambda: self._calendar_step_month(-1))
        navigator.addWidget(prev)
        self.calendar_month_heading = QLabel('')
        self.calendar_month_heading.setAlignment(Qt.AlignCenter)
        self.calendar_month_heading.setStyleSheet('font-size:20px; font-weight:700;')
        navigator.addWidget(self.calendar_month_heading, 1)
        nxt = FloatingButton('▶')
        nxt.clicked.connect(lambda: self._calendar_step_month(1))
        navigator.addWidget(nxt)
        layout.addLayout(navigator)
        self.calendar_month_stats = QLabel('')
        self.calendar_month_stats.setStyleSheet('color:#8e9eb1; font-size:12px;')
        layout.addWidget(self.calendar_month_stats)
        self.calendar_days_host = QWidget()
        self.calendar_days_grid = QGridLayout(self.calendar_days_host)
        self.calendar_days_grid.setContentsMargins(0, 0, 0, 0)
        self.calendar_days_grid.setSpacing(6)
        layout.addWidget(self.calendar_days_host)
        self.calendar_selection_header = QLabel('')
        self.calendar_selection_header.setStyleSheet('font-size:17px; font-weight:700;')
        layout.addWidget(self.calendar_selection_header)
        self.calendar_songs_host = QWidget()
        self.calendar_songs_layout = QVBoxLayout(self.calendar_songs_host)
        self.calendar_songs_layout.setContentsMargins(0, 0, 0, 0)
        self.calendar_songs_layout.setSpacing(7)
        layout.addWidget(self.calendar_songs_host)
        layout.addStretch(1)
        page.setWidget(host)
        return page

    def _calendar_select_day(self, day):
        self._calendar_selected_day = day
        self._refresh_release_calendar()

    def _refresh_release_calendar(self):
        if not hasattr(self, 'calendar_days_grid'):
            return
        import calendar
        position = self._calendar_month
        year, zero_based_month = divmod(position, 12)
        month = zero_based_month + 1
        self.calendar_month_heading.setText(TXT(f'{year} 年 {month:02d} 月', f'{year}-{month:02d}'))
        matches = self._calendar_dated_entries(position)
        official = sum(kind == 'official' for _, _, kind in matches)
        estimated = sum(kind == 'estimated' for _, _, kind in matches)
        added = sum(kind == 'added' for _, _, kind in matches)
        self.calendar_month_stats.setText(TXT(
            f'{len(matches)} 首曲目 · 官方 {official} · 估计 {estimated} · 加入日期 {added}',
            f'{len(matches)} tracks · official {official} · estimated {estimated} · added {added}'))
        by_day = {}
        for stamp, track, kind in matches:
            by_day.setdefault(stamp.day, []).append((track, kind))
        while self.calendar_days_grid.count():
            item = self.calendar_days_grid.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        self._calendar_cover_widgets = {}
        week_names = (['一', '二', '三', '四', '五', '六', '日'] if APP_SETTINGS['language'] == 'zh'
                      else ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'])
        for col, day_name in enumerate(week_names):
            label = QLabel(day_name)
            label.setAlignment(Qt.AlignCenter)
            label.setStyleSheet('font-size:12px; font-weight:700; color:#8e9eb1;')
            self.calendar_days_grid.addWidget(label, 0, col)
        first_day, days_in_month = calendar.monthrange(year, month)
        for day in range(1, days_in_month + 1):
            cell_position = first_day + day - 1
            row, col = divmod(cell_position, 7)
            songs = by_day.get(day, [])
            card = ClickableHomePanel()
            card.setObjectName('calendarDateCard')
            card.setCursor(Qt.PointingHandCursor if songs else Qt.ArrowCursor)
            card.setMinimumHeight(150)
            card.setMinimumWidth(100)
            card.setStyleSheet(
                'QFrame#calendarDateCard { background:%s; border:1px solid %s; border-radius:15px; } '
                'QFrame#calendarDateCard:hover { border-color:%s; }' %
                (('#ffffff', '#bfcada', '#6f8dac') if ACTIVE_THEME == 'day' else
                 ('#181d27', '#344052', '#849cc0')))
            if songs:
                card.clicked.connect(lambda selected=day: self._calendar_click_day(selected))
            body = QVBoxLayout(card)
            body.setContentsMargins(7, 5, 7, 7)
            body.setSpacing(4)
            day_label = QLabel(str(day))
            day_label.setAlignment(Qt.AlignCenter)
            day_label.setAttribute(Qt.WA_TransparentForMouseEvents, True)
            day_label.setStyleSheet('font-size:15px; font-weight:700; border:0; background:transparent;')
            body.addWidget(day_label)
            if songs:
                # Keep one cover per distinct album, rather than six identical
                # images for a six-track OST. Show at most two album covers.
                unique = []
                seen = set()
                for track, kind in songs:
                    group = self._calendar_release_group(track)
                    if group in seen:
                        continue
                    seen.add(group)
                    unique.append(track)
                covers = QHBoxLayout()
                covers.setSpacing(3)
                size = 79 if len(unique) == 1 else 61
                for song in unique[:2]:
                    art = QLabel()
                    art.setAlignment(Qt.AlignCenter)
                    art.setFixedSize(size, size)
                    art.setAttribute(Qt.WA_TransparentForMouseEvents, True)
                    art.setStyleSheet('background:transparent; border:0;')
                    art.setPixmap(_rounded_cover(self._pixmap_for_track(song, size), size, 10))
                    covers.addWidget(art, 0, Qt.AlignCenter)
                    if song.get('online'):
                        self._calendar_cover_widgets.setdefault(str(song.get('cid')), []).append((art, size))
                        self._ensure_cover(song)
                body.addLayout(covers)
                tags = set(kind for _, kind in songs)
                if 'added' in tags:
                    detail = TXT('加入日期', 'Added date')
                elif 'estimated' in tags:
                    detail = TXT('估计', 'Estimated')
                else:
                    detail = TXT('官方', 'Official')
                count = QLabel(TXT(f'{len(songs)} 首 · {detail}', f'{len(songs)} · {detail}'))
                count.setAlignment(Qt.AlignCenter)
                count.setAttribute(Qt.WA_TransparentForMouseEvents, True)
                count.setStyleSheet('font-size:10px; color:#8e9eb1; border:0; background:transparent;')
                body.addWidget(count)
                card.setToolTip(TXT(f'{month} 月 {day} 日：{len(songs)} 首 · 点击查看',
                                    f'{month}/{day}: {len(songs)} songs · click to view'))
            else:
                body.addStretch(1)
            self.calendar_days_grid.addWidget(card, row + 1, col)
        if self._calendar_selected_day not in by_day:
            self._calendar_selected_day = next(iter(sorted(by_day)), None)
        day = self._calendar_selected_day
        self.calendar_selection_header.setText(
            TXT(f'{month} 月 {day} 日', f'{year}-{month:02d}-{day:02d}') if day else
            TXT('本月暂无记录', 'No tracks recorded this month'))
        while self.calendar_songs_layout.count():
            item = self.calendar_songs_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        for song, kind in by_day.get(day, []):
            kind_label = {'official': TXT('官方', 'Official'),
                          'estimated': TXT('估计', 'Estimated'),
                          'added': TXT('加入日期', 'Added date')}[kind]
            button = FloatingButton(
                f"{song.get('title') or '—'}   ·   {song.get('album') or '—'}   [{kind_label}]")
            button.setToolTip(TXT('打开歌曲详情', 'Open track details'))
            button.clicked.connect(lambda _=False, track=song: self._calendar_open_track(track))
            self.calendar_songs_layout.addWidget(button)

    def _build_date_filter_view(self):
        page = QWidget()
        frame = QVBoxLayout(page)
        frame.setContentsMargins(34, 32, 34, 32)
        frame.setSpacing(18)
        title = QLabel(TXT('按发行月份筛选', 'Release Month Filter'))
        title.setStyleSheet('font-size:25px;font-weight:700;')
        frame.addWidget(title)
        note = QLabel(TXT('优先使用官方明确日期；若只有封面资源路径，将其标记为估计月份。日期不明的歌曲不计入单月筛选。',
                          'Prefer explicit official dates. Asset-path dates are estimated. Undated songs are excluded from monthly matches.'))
        note.setWordWrap(True)
        frame.addWidget(note)
        self.date_month_label = QLabel('')
        self.date_month_label.setStyleSheet('font-size:21px;font-weight:700;')
        frame.addWidget(self.date_month_label)
        self.date_month_slider = QSlider(Qt.Horizontal)
        self.date_month_slider.setMinimum(0)
        self.date_month_slider.setMaximum(0)
        self.date_month_slider.setSingleStep(1)
        self.date_month_slider.setPageStep(12)
        self.date_month_slider.valueChanged.connect(self._date_filter_changed)
        self.date_month_slider.sliderReleased.connect(
            lambda: self._date_filter_changed(self.date_month_slider.value()))
        frame.addWidget(self.date_month_slider)
        self.date_filter_count = QLabel('')
        frame.addWidget(self.date_filter_count)
        self.date_index_stats = QLabel('')
        self.date_index_stats.setWordWrap(True)
        frame.addWidget(self.date_index_stats)
        actions = QHBoxLayout()
        self.date_clear_btn = FloatingButton(TXT('全部月份', 'All Months'))
        self.date_clear_btn.clicked.connect(self._clear_date_filter)
        actions.addWidget(self.date_clear_btn)
        self.date_unknown_btn = FloatingButton(TXT('未知日期', 'Unknown Date'))
        self.date_unknown_btn.clicked.connect(self._select_unknown_dates)
        actions.addWidget(self.date_unknown_btn)
        back = FloatingButton(TXT('返回歌单', 'Back to Library'))
        back.clicked.connect(lambda: self.main_stack.setCurrentIndex(0))
        actions.addWidget(back)
        actions.addStretch(1)
        frame.addLayout(actions)
        frame.addStretch(1)
        return page

    def _month_number(self, iso_date):
        try:
            value = str(iso_date or '')
            if len(value) < 7:
                return None
            dt = datetime.strptime(value[:7], '%Y-%m')
            return dt.year * 12 + dt.month - 1
        except (ValueError, TypeError):
            return None

    def _refresh_date_slider_limits(self):
        if not hasattr(self, 'date_month_slider'):
            return
        months = [self._month_number(t.get('date')) for t in self.online_tracks]
        months = [value for value in months if value is not None]
        current = date.today().year * 12 + date.today().month - 1
        self._date_month_base = min(months) if months else 2019 * 12
        # Keep the slider's right edge at the computer's current month.
        last = current
        slider = self.date_month_slider
        old_month = getattr(self, '_date_month_index', current)
        slider.blockSignals(True)
        slider.setMaximum(max(0, last - self._date_month_base))
        if not getattr(self, '_date_slider_initialized', False):
            # Display the current month on the knob, but start in All Months mode.
            slider.setValue(max(0, min(current - self._date_month_base, slider.maximum())))
            self._date_slider_initialized = True
        else:
            slider.setValue(max(0, min(old_month - self._date_month_base, slider.maximum())))
        slider.blockSignals(False)
        self._update_date_filter_label()

    def _open_date_filter(self):
        self._refresh_date_slider_limits()
        self.main_stack.setCurrentIndex(3)

    def _date_filter_changed(self, position):
        if not getattr(self, '_date_slider_initialized', False):
            return
        self._date_slider_active = True
        self._date_unknown_active = False
        self._update_date_filter_label()
        self._search_changed()

    def _clear_date_filter(self):
        self._date_slider_active = False
        self._date_unknown_active = False
        self._update_date_filter_label()
        self._search_changed()

    def _select_unknown_dates(self):
        self._date_slider_active = False
        self._date_unknown_active = True
        self._update_date_filter_label()
        self._search_changed()

    def _update_date_filter_label(self):
        if not hasattr(self, 'date_month_label'):
            return
        pos = getattr(self, '_date_month_base', 2019 * 12) + self.date_month_slider.value()
        year, index = divmod(pos, 12)
        self._date_month_index = pos
        total = len(self.online_tracks)
        recognized = [t for t in self.online_tracks if self._month_number(t.get('date')) is not None]
        unknown_count = total - len(recognized)
        confirmed_count = sum(t.get('date_confidence') == 'confirmed' for t in recognized)
        estimated_count = len(recognized) - confirmed_count
        self.date_index_stats.setText(TXT(
            f'日期索引：{len(recognized)} / {total} 首 · 官方 {confirmed_count} · 估计 {estimated_count} · 未知 {unknown_count}',
            f'Dates indexed: {len(recognized)} / {total} · official {confirmed_count} · estimated {estimated_count} · unknown {unknown_count}'))
        self.date_unknown_btn.setText(TXT(f'未知日期（{unknown_count}）', f'Unknown Dates ({unknown_count})'))
        if self._date_unknown_active:
            self.date_month_label.setText(TXT('未知日期', 'Unknown Dates'))
            self.date_filter_count.setText(TXT(f'{unknown_count} 首尚未确定发行月份',
                                               f'{unknown_count} tracks without a release month'))
            self.date_filter_button.setText(TXT('未知', 'Unknown'))
        elif self._date_slider_active:
            self.date_month_label.setText(TXT(f'{year} 年 {index+1:02d} 月', f'{year}-{index+1:02d}'))
            matched = [t for t in recognized if self._month_number(t.get('date')) == pos]
            confirmed = sum(t.get('date_confidence') == 'confirmed' for t in matched)
            self.date_filter_count.setText(TXT(f'{len(matched)} 首（官方日期 {confirmed}，估计 {len(matched)-confirmed}）',
                                               f'{len(matched)} tracks ({confirmed} official; {len(matched)-confirmed} estimated)'))
            self.date_filter_button.setText(TXT(f'{year}/{index+1:02d}', f'{year}/{index+1:02d}'))
        else:
            self.date_month_label.setText(TXT(f'全部月份 · 当前滑块位置 {year} 年 {index+1:02d} 月',
                                              f'All months · knob at {year}-{index+1:02d}'))
            self.date_filter_count.setText(TXT(f'当前显示全部 {total} 首；拖动滑块选择月份',
                                               f'All {total} tracks; move the slider to filter'))
            self.date_filter_button.setText(TXT('筛选', 'Filter'))

    def _scan_album_supplements(self):
        if self._album_scan_running:
            return
        self._album_scan_running = True
        self._submit('album_directory', siren.album_cids)

    def _begin_album_scan(self, albums):
        remaining = [cid for cid in albums if cid not in self._album_supplement_pending
                     and cid not in self._album_supplement_done
                     and time.time() - self._album_scanned_at.get(cid, 0) > 7 * 86400]
        if not remaining:
            self._album_scan_running = False
            self._start_unknown_song_date_scan()
            return
        self._album_scan_running = True
        # Queue one album per event loop tick; metadata pool handles network I/O.
        self._album_scan_queue = remaining
        self._scan_next_album()

    def _scan_next_album(self):
        if not self._album_scan_queue:
            if not self._album_supplement_pending:
                self._album_scan_running = False
                self._start_unknown_song_date_scan()
            return
        # Limit concurrent requests to avoid overloading the public API.
        if len(self._album_supplement_pending) >= 2:
            return
        album_cid = self._album_scan_queue.pop(0)
        self._album_supplement_pending.add(album_cid)
        self._submit('album_supplement:' + album_cid, siren.album_supplement, album_cid)
        if self._album_scan_queue and len(self._album_supplement_pending) < 2:
            QTimer.singleShot(350, self._scan_next_album)

    def _persist_expanded_catalogue(self):
        fields = ('cid', 'title', 'artist', 'album', 'album_cid', 'cover_url',
                  'date', 'date_source', 'date_confidence', 'intro')
        records = [{key: t.get(key, '') for key in fields} for t in self.online_tracks]
        try:
            _write_json(PREFERENCE_DIR / 'siren_catalogue.json', records)
            _write_json(self._album_scan_cache_file, self._album_scanned_at)
        except OSError:
            pass

    @staticmethod
    def _merge_track_date_evidence(track, update):
        """Never replace an official timestamp with a weaker path estimate."""
        new_date = str(update.get('date') or '')
        if not new_date:
            return False
        current_date = str(track.get('date') or '')
        old_verified = track.get('date_confidence') == 'confirmed'
        new_verified = update.get('date_confidence') == 'confirmed'
        if current_date and old_verified and not new_verified:
            return False
        if current_date and not new_verified and track.get('date_source') == update.get('date_source'):
            if current_date == new_date:
                return False
        # A confirmed date supersedes an estimate; empty dates are always filled.
        if current_date and not new_verified and old_verified:
            return False
        for key in ('date', 'date_source', 'date_confidence'):
            track[key] = update.get(key, '')
        return True

    def _start_unknown_song_date_scan(self):
        """Check remaining undated song-details asynchronously and cache attempts."""
        if self._song_date_scan_running:
            return
        current = time.time()
        unknown = [t['cid'] for t in self.online_tracks
                   if not self._month_number(t.get('date')) and t.get('cid')
                   and current - float(self._song_date_attempts.get(t['cid'], 0)) > 7 * 86400]
        if not unknown:
            self._update_date_filter_label()
            return
        self._song_date_scan_running = True
        self._song_date_queue = unknown
        self._next_unknown_song_date()

    def _next_unknown_song_date(self):
        if not self._song_date_scan_running:
            return
        while self._song_date_queue and len(self._song_date_pending) < 2:
            cid = self._song_date_queue.pop(0)
            if cid in self._song_date_pending:
                continue
            self._song_date_pending.add(cid)
            self._submit('song_date:' + cid, siren.song_date_supplement, cid)
        if not self._song_date_queue and not self._song_date_pending:
            self._song_date_scan_running = False

    def _apply_album_supplement(self, payload):
        if not isinstance(payload, dict):
            return
        album_id = str(payload.get('album_cid') or '')
        songs = payload.get('songs') or []
        if not isinstance(songs, list):
            return
        known = {t['cid']: t for t in self.online_tracks}
        revised = []
        for song in songs:
            song = dict(song)
            self._recalculate_cached_asset_date(song)
            cid = str(song.get('cid') or '')
            if not cid.isdigit():
                continue
            old = known.get(cid)
            if old is not None:
                for field in ('intro','cover_url','album','album_cid'):
                    if song.get(field) and not old.get(field):
                        old[field] = song[field]
                self._merge_track_date_evidence(old, song)
            else:
                revised.append(song)
        if revised:
            self._install_online_catalogue(revised)
        if self._date_slider_active or self._date_unknown_active:
            self._search_timer.start()
        if self.current_index >= 0 and self.tracks[self.current_index].get('album_cid') == album_id:
            self._show_track_details(self.tracks[self.current_index])
        self._refresh_date_slider_limits()
        self._refresh_latest_songs()
        self._refresh_home_calendar_summary()
        self._refresh_release_calendar()

    def _home_panel(self, title, artwork=False):
        panel = HomeArtworkPanel() if artwork else HoverHomePanel()
        panel.setObjectName('homePanel')
        panel.setStyleSheet(
            'QFrame#homePanel { background:#15181f; border:1px solid #303742; border-radius:24px; }')
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(25, 20, 25, 20)
        layout.setSpacing(11)
        heading = QLabel(title)
        heading.setStyleSheet('font-size:18px; font-weight:700; border:0; background:transparent;')
        layout.addWidget(heading)
        return panel, layout, heading

    def _build_news_detail_view(self):
        """Local article detail, fully authored by news/news.json."""
        page = QScrollArea()
        page.setFrameShape(QFrame.NoFrame)
        page.setWidgetResizable(True)
        host = QWidget()
        body = QVBoxLayout(host)
        body.setContentsMargins(35, 26, 35, 40)
        body.setSpacing(17)
        top = QHBoxLayout()
        self.news_detail_category = QLabel('')
        self.news_detail_category.setStyleSheet('color:#8c9ab2; font-size:12px;')
        top.addWidget(self.news_detail_category)
        top.addStretch()
        back = FloatingButton(TXT('返回主页', 'Back to Home'))
        back.clicked.connect(lambda: self.main_stack.setCurrentIndex(2))
        top.addWidget(back)
        body.addLayout(top)
        self.news_detail_title = QLabel('')
        self.news_detail_title.setWordWrap(True)
        self.news_detail_title.setTextFormat(Qt.PlainText)
        self.news_detail_title.setStyleSheet('font-size:30px; font-weight:700;')
        body.addWidget(self.news_detail_title)
        self.news_detail_lead = QLabel('')
        self.news_detail_lead.setWordWrap(True)
        self.news_detail_lead.setTextFormat(Qt.PlainText)
        self.news_detail_lead.setStyleSheet('font-size:15px; color:#92a1b4;')
        body.addWidget(self.news_detail_lead)
        self.news_detail_cover = QLabel()
        self.news_detail_cover.setMinimumHeight(280)
        self.news_detail_cover.setMaximumHeight(460)
        self.news_detail_cover.setAlignment(Qt.AlignCenter)
        self.news_detail_cover.setStyleSheet('border-radius:20px; background:#151e2c;')
        body.addWidget(self.news_detail_cover)
        self.news_detail_text_host = QWidget()
        self.news_detail_text_layout = QVBoxLayout(self.news_detail_text_host)
        self.news_detail_text_layout.setContentsMargins(0, 0, 0, 0)
        self.news_detail_text_layout.setSpacing(13)
        body.addWidget(self.news_detail_text_host)
        body.addStretch()
        page.setWidget(host)
        return page

    def _open_news_detail(self, article):
        if not isinstance(article, dict):
            return
        details = article.get('details', {})
        self.news_detail_category.setText('  ·  '.join(filter(None,
            (article.get('tag', ''), article.get('date', '')))))
        self.news_detail_title.setText(details.get('title') or article.get('title', ''))
        self.news_detail_lead.setText(details.get('lead', ''))
        pixpath = details.get('image_path') or article.get('image_path')
        pix = QPixmap(str(pixpath)) if pixpath else QPixmap()
        if not pix.isNull():
            self.news_detail_cover.setPixmap(pix.scaled(
                1100, 440, Qt.KeepAspectRatio, Qt.SmoothTransformation))
            self.news_detail_cover.show()
        else:
            self.news_detail_cover.hide()
        while self.news_detail_text_layout.count():
            item = self.news_detail_text_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        def add_text(value, heading=False):
            label = QLabel(str(value))
            label.setWordWrap(True)
            label.setTextFormat(Qt.PlainText)
            label.setStyleSheet('font-size:20px; font-weight:700;' if heading
                                else 'font-size:14px; line-height:1.6;')
            self.news_detail_text_layout.addWidget(label)
        for paragraph in details.get('body', []):
            add_text(paragraph)
        for section in details.get('sections', []):
            if section.get('heading'):
                add_text(section['heading'], True)
            if section.get('text'):
                add_text(section['text'])
        self.main_stack.setCurrentIndex(5)

    def _build_home_view(self):
        page = QScrollArea()
        page.setWidgetResizable(True)
        page.setFrameShape(QFrame.NoFrame)
        host = QWidget()
        layout = QVBoxLayout(host)
        layout.setContentsMargins(32, 24, 32, 30)
        layout.setSpacing(17)
        heading = self._localized_label('欢迎来到 Velia', 'Welcome to Velia')
        heading.setStyleSheet('font-size:29px; font-weight:700;')
        layout.addWidget(heading)

        # A single editorial module combines the news banner and new releases.
        # Preserve the carousel's own full-bleed rounded clipping and the
        # independent horizontal song-scroll; neither scroll area is nested
        # inside a moving/animated container.
        editorial_panel = HoverHomePanel()
        editorial_panel.setObjectName('homePanel')
        editorial_panel.setStyleSheet(
            'QFrame#homePanel { background:#15181f; border:1px solid #303742; border-radius:24px; }')
        editorial_layout = QVBoxLayout(editorial_panel)
        editorial_layout.setContentsMargins(22, 22, 22, 22)
        editorial_layout.setSpacing(15)

        news_entries = load_news_entries(NEWS_DIR)
        self.home_news_carousel = NewsCarousel(
            news_entries, load_news_effects(NEWS_DIR), directory=NEWS_DIR)
        self.home_news_carousel.set_theme(ACTIVE_THEME == 'day')
        self.home_news_carousel.articleActivated.connect(self._open_news_detail)
        editorial_layout.addWidget(self.home_news_carousel)

        self.home_latest_heading = QLabel(
            TXT('信鸽推送 · 最新歌曲', 'Pigeon Post · New Arrivals'))
        self.home_latest_heading.setStyleSheet(
            'font-size:18px; font-weight:700; background:transparent; border:0;')
        editorial_layout.addWidget(self.home_latest_heading)
        self.home_latest_status = QLabel(
            TXT('正在读取最新曲目…', 'Loading recent tracks…'))
        self.home_latest_status.setStyleSheet(
            'color:#98a7ba; font-size:12px; background:transparent; border:0;')
        editorial_layout.addWidget(self.home_latest_status)
        self.home_latest_scroll = QScrollArea()
        self.home_latest_scroll.setWidgetResizable(True)
        self.home_latest_scroll.setFrameShape(QFrame.NoFrame)
        self.home_latest_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.home_latest_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.home_latest_scroll.setMinimumHeight(224)
        self.home_latest_scroll.setStyleSheet(
            'QScrollArea { background:transparent; border:0; }')
        self.home_latest_host = QWidget()
        self.home_latest_row = QHBoxLayout(self.home_latest_host)
        self.home_latest_row.setContentsMargins(0, 2, 0, 8)
        self.home_latest_row.setSpacing(12)
        self.home_latest_scroll.setWidget(self.home_latest_host)
        editorial_layout.addWidget(self.home_latest_scroll)
        layout.addWidget(editorial_panel)
        # Transparent, asynchronous Spine 3.8 display, positioned over the
        # editorial news artwork and optionally seated on its lower border.
        # Missing model data simply hides this overlay without disabling news.
        self.home_spine_overlay = SpinePetOverlay(
            host, self.home_news_carousel, NEWS_DIR)
        QTimer.singleShot(0, self.home_spine_overlay.reposition)
        QTimer.singleShot(0, self._refresh_latest_songs)

        # Playback history is intentionally a separate lightweight panel.
        recent, recent_layout, self.home_recent_heading = self._home_panel(
            TXT('最近听过', 'Recently Played'))
        self.home_recent_scroll = QScrollArea()
        self.home_recent_scroll.setWidgetResizable(True)
        self.home_recent_scroll.setFrameShape(QFrame.NoFrame)
        self.home_recent_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.home_recent_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.home_recent_scroll.setMinimumHeight(192)
        self.home_recent_scroll.setStyleSheet('QScrollArea { background:transparent; border:0; }')
        self.home_recent_host = QWidget()
        self.home_recent_row = QHBoxLayout(self.home_recent_host)
        self.home_recent_row.setContentsMargins(0, 2, 0, 7)
        self.home_recent_row.setSpacing(12)
        self.home_recent_scroll.setWidget(self.home_recent_host)
        recent_layout.addWidget(self.home_recent_scroll)
        layout.addWidget(recent)
        QTimer.singleShot(0, self._refresh_recently_played)

        # discovery_entry, discovery_entry_layout, self.home_discovery_entry_title = self._home_panel(
        # TXT('音乐发现', 'Music Discovery'))
        # intro = QLabel(TXT('通过本地歌曲资料库，按干员、出身地、作者、发行年份、音乐风格、语言与音乐类型组合检索。',
        # 'Explore local song metadata by operator, origin, creator, release year, genre, language and music type.'))
        # intro.setWordWrap(True)
        # discovery_entry_layout.addWidget(intro)
        # entry = FloatingButton(TXT('打开高级音乐检索  ↗', 'Open Advanced Music Search  ↗'))
        # entry.clicked.connect(lambda: self.main_stack.setCurrentIndex(3))
        # discovery_entry_layout.addWidget(entry, 0, Qt.AlignLeft)
        # layout.addWidget(discovery_entry)
        # 

        banner = HomeLibraryBanner()
        banner.setObjectName('homeBanner')
        banner.setProperty('thumbnailStart', 0.24)
        banner.setCursor(Qt.PointingHandCursor)
        banner.clicked.connect(lambda: self.main_stack.setCurrentIndex(0))
        banner.setMinimumHeight(195)
        banner.setStyleSheet(
            'QFrame#homeBanner { background:#202836; border:1px solid #475369; border-radius:27px; }')
        banner_layout = QHBoxLayout(banner)
        banner_layout.setContentsMargins(29, 21, 25, 21)
        banner_text = QVBoxLayout()
        self.home_msr_title = QLabel(TXT('前往明日方舟音乐库', 'Explore Monster Siren'))
        self.home_msr_title.setStyleSheet('font-size:24px; font-weight:700; background:transparent; border:0;')
        banner_text.addWidget(self.home_msr_title)
        self.home_msr_note = QLabel(TXT('塞壬唱片 · 在线曲目与本地音乐',
                                       'Monster Siren · online and local music'))
        self.home_msr_note.setStyleSheet('color:#afb9cc; background:transparent; border:0;')
        banner_text.addWidget(self.home_msr_note)
        banner_text.addStretch()
        self.home_msr_button = FloatingButton(TXT('进入音乐库  ↗', 'Enter Library  ↗'))
        self.home_msr_button.clicked.connect(lambda: self.main_stack.setCurrentIndex(0))
        banner_text.addWidget(self.home_msr_button, 0, Qt.AlignLeft)
        banner_layout.addLayout(banner_text, 1)
        layout.addWidget(banner)

        daily, daily_layout, self.home_daily_heading = self._home_panel(
            TXT('今日舟乐推荐', 'Today’s Arknights Track'))
        daily.setMinimumHeight(225)
        daily_row = QHBoxLayout()
        self.home_daily_cover = QLabel()
        self.home_daily_cover.setFixedSize(144, 144)
        self.home_daily_cover.setAlignment(Qt.AlignCenter)
        self.home_daily_cover.setStyleSheet(
            'background:#303a4d; border:1px dashed #69758a; border-radius:17px;')
        self.home_daily_cover.setText(TXT('封面', 'Cover'))
        daily_row.addWidget(self.home_daily_cover)
        daily_text = QVBoxLayout()
        self.home_daily_title = QLabel(TXT('正在准备今日推荐…', 'Preparing today’s track…'))
        self.home_daily_title.setStyleSheet('font-size:23px; font-weight:700; background:transparent;')
        self.home_daily_title.setWordWrap(True)
        daily_text.addWidget(self.home_daily_title)
        self.home_daily_meta = QLabel('')
        self.home_daily_meta.setWordWrap(True)
        daily_text.addWidget(self.home_daily_meta)
        self.home_daily_intro = QLabel('')
        self.home_daily_intro.setWordWrap(True)
        self.home_daily_intro.setMaximumHeight(58)
        daily_text.addWidget(self.home_daily_intro)
        daily_text.addStretch()
        self.home_daily_play = FloatingButton(TXT('播放今日推荐  ▶', 'Play Today’s Pick  ▶'))
        self.home_daily_play.setEnabled(False)
        self.home_daily_play.clicked.connect(self._play_daily_song)
        daily_text.addWidget(self.home_daily_play, 0, Qt.AlignLeft)
        daily_row.addLayout(daily_text, 1)
        daily_layout.addLayout(daily_row)
        layout.addWidget(daily)

        calendar_card, calendar_layout, self.home_calendar_heading = self._home_panel(
            TXT('塞壬发行日历', 'Monster Siren Release Calendar'))
        self.home_calendar_summary = QLabel('')
        self.home_calendar_summary.setWordWrap(True)
        self.home_calendar_summary.setStyleSheet('font-size:13px; background:transparent; border:0;')
        calendar_layout.addWidget(self.home_calendar_summary)
        self.home_calendar_open_btn = FloatingButton(TXT('查看发行日历  ↗', 'Open Release Calendar  ↗'))
        self.home_calendar_open_btn.clicked.connect(self._open_release_calendar)
        calendar_layout.addWidget(self.home_calendar_open_btn, 0, Qt.AlignLeft)
        layout.addWidget(calendar_card)
        QTimer.singleShot(0, self._refresh_home_calendar_summary)

        self.home_guide = FloatingButton(TXT('打开使用指南', 'Open User Guide'))
        self.home_guide.clicked.connect(self._show_guide)
        layout.addWidget(self.home_guide, 0, Qt.AlignRight)
        layout.addStretch()
        page.setWidget(host)
        return page

    # ARCHIVED ADVANCED SEARCH: retained for potential future restoration.
    # This function is deliberately not called in _build_ui().
# [Archived V11 advanced search]     def _build_discovery_view(self):
#         page = QScrollArea()
#         page.setWidgetResizable(True)
#         page.setFrameShape(QFrame.NoFrame)
#         host = QWidget()
#         layout = QVBoxLayout(host)
#         layout.setContentsMargins(32, 24, 32, 30)
#         layout.setSpacing(17)
#         header = QHBoxLayout()
#         title = self._localized_label('音乐发现 · 高级检索', 'Music Discovery · Advanced Search')
#         title.setStyleSheet('font-size:27px; font-weight:700;')
#         header.addWidget(title)
#         header.addStretch(1)
#         back = FloatingButton(TXT('返回主页', 'Back to Home'))
#         back.clicked.connect(lambda: self.main_stack.setCurrentIndex(2))
#         header.addWidget(back)
#         layout.addLayout(header)
#         discovery, discovery_layout, self.home_discovery_heading = self._home_panel(
#             TXT('音乐检索与筛选', 'Music Discovery & Filters'))
#         discovery.setMinimumHeight(540)
#         query_row = QHBoxLayout()
#         self.home_discovery_search = QLineEdit()
#         self.home_discovery_search.setPlaceholderText(TXT('搜索曲名、干员中英文名、专辑或活动名…', 'Search tracks, operators (CN/EN), albums or events…'))
#         self.home_discovery_search.textChanged.connect(self._home_discovery_changed)
#         self.home_discovery_search.setMinimumHeight(40)
#         query_row.addWidget(self.home_discovery_search, 1)
#         self.home_discovery_reset = FloatingButton(TXT('清空筛选', 'Clear Filters'))
#         self.home_discovery_reset.clicked.connect(self._clear_home_discovery_filters)
#         query_row.addWidget(self.home_discovery_reset)
#         discovery_layout.addLayout(query_row)
# 
#         self.home_discovery_summary = QLabel(TXT('正在准备音乐筛选索引…', 'Preparing discovery filters…'))
#         self.home_discovery_summary.setWordWrap(True)
#         self.home_discovery_summary.setStyleSheet('color:#8c97a8; font-size:12px; background:transparent; border:0;')
#         discovery_layout.addWidget(self.home_discovery_summary)
# 
#         self.discovery_group_box = QWidget()
#         self.discovery_group_layout = QVBoxLayout(self.discovery_group_box)
#         self.discovery_group_layout.setContentsMargins(0, 0, 0, 0)
#         self.discovery_group_layout.setSpacing(12)
#         discovery_layout.addWidget(self.discovery_group_box)
# 
#         self.home_results_heading = QLabel(TXT('搜索结果', 'Search Results'))
#         self.home_results_heading.setStyleSheet('font-size:18px; font-weight:700; background:transparent; border:0; margin-top:6px;')
#         discovery_layout.addWidget(self.home_results_heading)
#         self.home_results_meta = QLabel('')
#         self.home_results_meta.setStyleSheet('color:#909cad; font-size:12px; background:transparent; border:0;')
#         discovery_layout.addWidget(self.home_results_meta)
#         self.home_results_host = QWidget()
#         self.home_results_grid = QGridLayout(self.home_results_host)
#         self.home_results_grid.setContentsMargins(0, 0, 0, 0)
#         self.home_results_grid.setHorizontalSpacing(14)
#         self.home_results_grid.setVerticalSpacing(14)
#         discovery_layout.addWidget(self.home_results_host)
#         layout.addWidget(discovery)
# 
#         page.setWidget(host)
#         QTimer.singleShot(0, self._rebuild_discovery_facets)
#         QTimer.singleShot(0, self._refresh_home_discovery_results)
#         return page

    def _split_multi_values(self, value):
        if isinstance(value, list):
            parts = []
            for item in value:
                parts.extend(self._split_multi_values(item))
            return parts
        cleaned = []
        for part in re.split(r'[、，,;/；\n]+', str(value or '')):
            piece = part.strip()
            if piece and piece not in ('-', '—', 'Unknown', '未知'):
                cleaned.append(piece)
        return cleaned

    def _discovery_norm(self, value):
        return re.sub(r'[^\w]+', '', str(value or ''), flags=re.UNICODE).casefold()

    def _infer_language_label(self, track, rec, credits):
        # A song title's writing system does not establish the language sung.
        # Only explicit metadata should be used for this facet.
        stated = str(credits.get('language') or rec.get('language') or '').strip()
        return stated or TXT('未知', 'Unknown')

    def _infer_style_label(self, track, rec, credits):
        # EP/OST/OP/ED describes a release's function, not musical genre.
        stated = str(credits.get('genre') or credits.get('style') or rec.get('genre') or '').strip()
        return stated or TXT('未分类', 'Unclassified')

# [Archived V11 advanced search]     def _track_discovery_record(self, track):
#         """Offline-first: classification only uses stored, source-backed values."""
#         cid = str(track.get('cid') or '')
#         stored = self.metadata_db.get(cid) if cid.isdigit() else {}
#         lookup = self._discovery_norm(track.get('title'))
#         rec = self.music_search_index.get(lookup, {}) if track.get('online') else {}
#         if not isinstance(rec, dict):
#             rec = {}
#         credits = self.prts_cache.get(cid, {}) if track.get('online') else {}
#         if not isinstance(credits, dict):
#             credits = {}
#         # Database writes occur only during catalogue import, explicit metadata
#         # refresh or manual edits; filtering itself stays strictly read-only.
#         operator_names = self._split_multi_values(rec.get('character') or credits.get('character') or '')
#         # Origin represents the associated operator's place of origin, never
#         # the creator's nationality or the song's recording location.
#         origins = self._split_multi_values(stored.get('origin'))
#         record = {
#             'cid': cid,
#             'operator_names': operator_names,
#             'origin': origins,
#             'author': self._split_multi_values(stored.get('author')),
#             'year': stored.get('year') or '未知',
#             'style': stored.get('style') or '未分类',
#             'language': stored.get('language') or '未知',
#             'kind': (stored.get('kind') or '未分类').upper(),
#         }
#         return record

    def _update_track_discovery_cache(self, track):
        pass
        # Retired advanced-search result refresh.
        # if hasattr(self, 'home_results_host'):
        #     self._rebuild_discovery_facets()
        #     self._refresh_home_discovery_results()

# [Archived V11 advanced search]     def _rebuild_discovery_facets(self):
#         if not hasattr(self, 'discovery_group_layout'):
#             return
#         for i in reversed(range(self.discovery_group_layout.count())):
#             item = self.discovery_group_layout.takeAt(i)
#             widget = item.widget()
#             if widget is not None:
#                 widget.deleteLater()
#         self.discovery_buttons = {key: {} for key in ('origin', 'author', 'year', 'style', 'language', 'kind')}
#         catalogue = {
#             'origin': ['龙门','雷姆必拓','阿戈尔','谢拉格','萨米','萨尔贡','莱塔尼亚','罗德岛','维多利亚','米诺斯','瓦伊凡','玻利瓦尔','炎','汐斯塔','拉特兰','哥伦比亚','叙拉古','卡西米尔','卡兹戴尔','伊比利亚','乌萨斯','东','杜林','未公开/不公开','未知','其他'],
#             'author': [],
#             'language': ['中文','英语','日语','韩语','德语','法语','意大利语','西班牙语','俄语','拉丁语','其他','多语言','纯音乐','未知'],
#             'style': ['流行','摇滚','后朋克','金属','电子','EDM','合成器流行','爵士','嘻哈','说唱','古典','管弦','民谣','乡村','放克','灵魂乐','R&B','环境音乐','实验音乐','原声配乐','其他','未分类'],
#             'kind': ['EP','OP','ED','OST','BGM','THEME','OTHER'],
#         }
#         fixed_kinds = ['EP', 'OP', 'ED', 'OST', 'BGM', 'THEME', 'OTHER']
#         facet_values = {key: set() for key in self.discovery_buttons}
#         for track in self.online_tracks:
#             rec = self._track_discovery_record(track)
#             for value in rec['origin']:
#                 facet_values['origin'].add(value)
#             for value in rec['author']:
#                 facet_values['author'].add(value)
#             facet_values['year'].add(rec['year'])
#             facet_values['style'].add(rec['style'])
#             facet_values['language'].add(rec['language'])
#             facet_values['kind'].add(rec['kind'])
#         facet_values['kind'] = list(dict.fromkeys(catalogue['kind'] + sorted(facet_values['kind'])))
#         years = sorted([v for v in facet_values['year'] if re.fullmatch(r'20\d{2}', str(v))], reverse=True)
#         extras = sorted(v for v in facet_values['year'] if v not in years)
#         facet_values['year'] = years + extras
#         for key in ('origin', 'author', 'style', 'language'):
#             facet_values[key] = list(dict.fromkeys(catalogue[key] + sorted(facet_values[key])))
# 
#         label_map = {
#             'origin': TXT('出身地', 'Origin'),
#             'author': TXT('作者/作曲', 'Composer / Author'),
#             'year': TXT('发行年份', 'Release Year'),
#             'style': TXT('音乐风格', 'Music Style'),
#             'language': TXT('语言', 'Language'),
#             'kind': TXT('音乐类型', 'Music Type'),
#         }
#         for key, values in facet_values.items():
#             section = QWidget()
#             sec_layout = QVBoxLayout(section)
#             sec_layout.setContentsMargins(0, 0, 0, 0)
#             sec_layout.setSpacing(6)
#             top = QHBoxLayout()
#             title = QLabel(label_map[key])
#             title.setStyleSheet('font-size:13px; font-weight:700; background:transparent; border:0;')
#             top.addWidget(title)
#             top.addStretch(1)
#             select_all = FloatingButton(TXT('全选', 'Select All'))
#             select_all.setFixedHeight(28)
#             select_all.clicked.connect(lambda _=False, category=key, vals=list(values): self._set_home_discovery_group(category, vals))
#             top.addWidget(select_all)
#             clear = FloatingButton(TXT('清除', 'Clear'))
#             clear.setFixedHeight(28)
#             clear.clicked.connect(lambda _=False, category=key: self._clear_home_discovery_group(category))
#             top.addWidget(clear)
#             sec_layout.addLayout(top)
#             grid_widget = QWidget()
#             grid = QGridLayout(grid_widget)
#             grid.setContentsMargins(0, 0, 0, 0)
#             grid.setHorizontalSpacing(8)
#             grid.setVerticalSpacing(8)
#             columns = 5 if key == 'kind' else 6
#             for idx, value in enumerate(values):
#                 btn = FilterChipButton(str(value))
#                 btn.setChecked(value in self.discovery_selected.get(key, set()))
#                 btn.toggled.connect(lambda checked, category=key, current=value: self._toggle_home_discovery_filter(category, current, checked))
#                 self.discovery_buttons[key][value] = btn
#                 grid.addWidget(btn, idx // columns, idx % columns)
#             sec_layout.addWidget(grid_widget)
#             self.discovery_group_layout.addWidget(section)
#         self.home_discovery_summary.setText(TXT(f'支持干员中英文名搜索，并可按出身地 / 作者 / 发行年份 / 风格 / 语言 / 类型组合筛选。当前在线曲库：{len(self.online_tracks)} 首。',
#                                                 f'Search by operator CN/EN names and combine origin / composer / release year / style / language / type filters. Current online library: {len(self.online_tracks)} tracks.'))

# [Archived V11 advanced search]     def _toggle_home_discovery_filter(self, category, value, checked):
#         bucket = self.discovery_selected.setdefault(category, set())
#         if checked:
#             bucket.add(value)
#         else:
#             bucket.discard(value)
#         self._home_discovery_changed()

# [Archived V11 advanced search]     def _set_home_discovery_group(self, category, values):
#         self.discovery_selected[category] = set(values)
#         for value, button in self.discovery_buttons.get(category, {}).items():
#             button.blockSignals(True)
#             button.setChecked(value in self.discovery_selected[category])
#             button.blockSignals(False)
#         self._home_discovery_changed()

# [Archived V11 advanced search]     def _clear_home_discovery_group(self, category):
#         self.discovery_selected[category] = set()
#         for button in self.discovery_buttons.get(category, {}).values():
#             button.blockSignals(True)
#             button.setChecked(False)
#             button.blockSignals(False)
#         self._home_discovery_changed()

# [Archived V11 advanced search]     def _clear_home_discovery_filters(self):
#         if hasattr(self, 'home_discovery_search'):
#             self.home_discovery_search.clear()
#         for category in list(self.discovery_selected):
#             self.discovery_selected[category].clear()
#             for button in self.discovery_buttons.get(category, {}).values():
#                 button.blockSignals(True)
#                 button.setChecked(False)
#                 button.blockSignals(False)
#         self._home_discovery_changed()

# [Archived V11 advanced search]     def _home_discovery_changed(self):
#         self._discovery_visible_limit = 24
#         if hasattr(self, '_home_discovery_timer'):
#             self._home_discovery_timer.start()

# [Archived V11 advanced search]     def _show_more_discovery_results(self):
#         self._discovery_visible_limit += 24
#         self._refresh_home_discovery_results()

# [Archived V11 advanced search]     def _matches_home_discovery(self, track, query):
#         rec = self._track_discovery_record(track)
#         norm = self._discovery_norm
#         if query:
#             q = query.casefold()
#             score = self._search_score(track, q)
#             fields = [track.get('title', ''), track.get('artist', ''), track.get('album', '')] + rec['operator_names'] + rec['author']
#             if score < 0 and not any(norm(q) and norm(q) in norm(value) for value in fields):
#                 return False, -1, rec
#         else:
#             score = 0
#         mapping = {'origin': rec['origin'], 'author': rec['author'],
#                    'year': [rec['year']], 'style': [rec['style']], 'language': [rec['language']], 'kind': [rec['kind']]}
#         for category, selected in self.discovery_selected.items():
#             if not selected:
#                 continue
#             values = set(mapping.get(category, []))
#             if not values.intersection(selected):
#                 return False, -1, rec
#         if query:
#             score = max(score, 0)
#             for name in rec['operator_names']:
#                 if norm(name) == norm(query):
#                     score += 120
#                 elif norm(query) and norm(query) in norm(name):
#                     score += 55
#         score += len(rec['origin'])
#         return True, score, rec

# [Archived V11 advanced search]     def _refresh_home_discovery_results(self):
#         if not hasattr(self, 'home_results_grid'):
#             return
#         while self.home_results_grid.count():
#             item = self.home_results_grid.takeAt(0)
#             widget = item.widget()
#             if widget is not None:
#                 widget.deleteLater()
#         query = self.home_discovery_search.text().strip() if hasattr(self, 'home_discovery_search') else ''
#         matches = []
#         for index, track in enumerate(self.online_tracks):
#             ok, score, rec = self._matches_home_discovery(track, query)
#             if ok:
#                 matches.append((score, index, track, rec))
#         matches.sort(key=lambda item: (-item[0], item[1]))
#         self.discovery_results = [item[1] for item in matches]
#         if not matches:
#             empty = QLabel(TXT('没有找到符合条件的音乐。', 'No music matched these filters.'))
#             empty.setAlignment(Qt.AlignCenter)
#             empty.setStyleSheet('color:#718196; padding:30px 0; background:transparent; border:0;')
#             self.home_results_grid.addWidget(empty, 0, 0)
#             self.home_results_meta.setText(TXT('0 首结果', '0 results'))
#             return
#         self.home_results_meta.setText(TXT(f'共 {len(matches)} 首结果 · 点击封面可进入歌曲详情',
#                                            f'{len(matches)} results · click a cover to open the track'))
#         cols = 4
#         limit = getattr(self, '_discovery_visible_limit', 24)
#         for pos, (score, index, track, rec) in enumerate(matches[:limit]):
#             self._ensure_cover(track)
#             card = SearchResultCard(index, track, self._pixmap_for_track(track, 160))
#             labels = []
#             if rec['kind']:
#                 labels.append(rec['kind'])
#             if rec['year'] and rec['year'] != TXT('未知', 'Unknown'):
#                 labels.append(str(rec['year']))
#             if rec['language']:
#                 labels.append(rec['language'])
#             if rec['operator_names']:
#                 labels.append(' / '.join(rec['operator_names'][:2]))
#             card.tag_label.setText('  ·  '.join(labels[:4]))
#             card.clickedIndex.connect(self._open_home_result_track)
#             self.home_results_grid.addWidget(card, pos // cols, pos % cols)
#         if len(matches) > limit:
#             show_more = FloatingButton(TXT(
#                 f'显示更多 · 剩余 {len(matches) - limit} 首',
#                 f'Show more · {len(matches) - limit} remaining'))
#             show_more.clicked.connect(self._show_more_discovery_results)
#             self.home_results_grid.addWidget(show_more, (min(len(matches), limit) + cols - 1) // cols, 0, 1, cols)

# [Archived V11 advanced search]     def _open_home_result_track(self, index):
#         if self.source_kind != 'online':
#             self.source_combo.setCurrentIndex(0)
#         self.main_stack.setCurrentIndex(0)
#         self.select_track(index, autoplay=False)

    def _show_guide(self):
        if getattr(self, 'guide_window', None) is not None and self.guide_window.isVisible():
            self.guide_window.raise_()
            self.guide_window.activateWindow()
            return
        guide = QDialog(self)
        guide.setWindowTitle(TXT('Velia 使用指南', 'Velia User Guide'))
        guide.setWindowFlag(Qt.Window, True)
        guide.resize(690, 570)
        outer = QVBoxLayout(guide)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        content = QWidget()
        body = QVBoxLayout(content)
        body.setContentsMargins(24, 20, 24, 24)
        body.setSpacing(13)
        sections = [
            (TXT('主页', 'Home'), TXT(
                '点击“前往明日方舟音乐库”进入播放器。今日舟乐每天推荐一首曲目。',
                'Enter the Monster Siren library from Home. Today’s Pick recommends one track per day.')),
            (TXT('搜索与分类', 'Search and Categories'), TXT(
                '通过主页顶部的“音乐发现”打开高级检索，可使用本地数据库按出身地、作者、发行年份、音乐风格、演唱语言和 EP/OP/ED/OST 等类型组合筛选。播放器左侧仍支持曲名、专辑、干员中英文名与活动搜索。歌曲资料可在“音乐设置 → 歌曲信息编辑”中修改；PRTS 索引仅在设置中手动请求刷新。点击专辑展开曲目；五角星用于收藏，文件夹用于管理歌单。',
                'Search by title, album or artist. Enter an operator name in Chinese or English for related music, or search by event and EP/OP/ED/OST type. The PRTS search index updates in the background and remains cached. Expand albums with a click; use stars and folders for favorites and categories.')),
            (TXT('播放与保存', 'Playback and Saving'), TXT(
                '在线曲目首次播放会下载到临时缓存；“保存到本地”会将歌曲整理至 local/music。关闭时清理临时歌曲缓存，也可在设置中手动清理。',
                'Online songs download to a temporary cache on first play. Save Locally places music in local/music. Temporary audio is cleared on exit or with the settings button.')),
            (TXT('文件位置', 'Files'), TXT(
                '个人偏好位于 local/preferences；本地歌曲位于 local/music。',
                'Preferences live in local/preferences; locally saved songs live in local/music.')),
        ]
        for heading, description in sections:
            title = QLabel(heading)
            title.setStyleSheet('font-size:19px; font-weight:700;')
            body.addWidget(title)
            paragraph = QLabel(description)
            paragraph.setWordWrap(True)
            paragraph.setTextInteractionFlags(Qt.TextSelectableByMouse)
            body.addWidget(paragraph)
            body.addSpacing(9)
        body.addStretch()
        scroll.setWidget(content)
        outer.addWidget(scroll)
        close = FloatingButton(TXT('关闭', 'Close'))
        close.clicked.connect(guide.close)
        outer.addWidget(close, 0, Qt.AlignRight)
        self.guide_window = guide
        guide.show()

    @staticmethod
    def _raw_listing_asset_date(track):
        """Read only the YYYYMMDD token in the original cover URL (no -1d)."""
        for url in (track.get('cover_url'), track.get('album_cover_url')):
            match = re.search(r'/siren/pic/(20\d{6})/', str(url or ''))
            if not match:
                continue
            try:
                return datetime.strptime(match.group(1), '%Y%m%d').date()
            except ValueError:
                continue
        return None

    @staticmethod
    def _latest_age_text(raw_date, today=None):
        """A label for an observable resource date, not an invented release date."""
        today = today or date.today()
        days = (today - raw_date).days
        if days < 0:
            return TXT(f'资源日期在 {abs(days)} 天后 · {raw_date:%Y-%m-%d}',
                       f'Asset date in {abs(days)} days · {raw_date:%Y-%m-%d}')
        if days == 0:
            return TXT('<1天前上架 · 资源日期', 'Listed <1 day ago · asset date')
        return TXT(f'约 {days} 天前上架 · 资源日期', f'Listed about {days} days ago · asset date')

    def _open_latest_track(self, cid):
        if self.source_kind != 'online':
            self.source_combo.setCurrentIndex(0)
        index = next((i for i, track in enumerate(self.online_tracks)
                      if str(track.get('cid')) == str(cid)), -1)
        if index < 0:
            return
        self.main_stack.setCurrentIndex(0)
        # Open the detail page without starting a download until the user plays.
        self._open_and_promote_track(index, autoplay=False)

    def _refresh_latest_songs(self):
        if not hasattr(self, 'home_latest_row'):
            return
        # Raw resource upload dates are separate from estimated publication dates.
        dated = []
        today = date.today()
        for track in self.online_tracks:
            if not track.get('cid') or not track.get('title'):
                continue
            raw = self._raw_listing_asset_date(track)
            if raw is not None:
                dated.append((raw, int(track['cid']) if str(track['cid']).isdigit() else 0, track))
        dated.sort(key=lambda x: (x[0], x[1]), reverse=True)
        # Files may carry a future-dated resource folder. Show only releases whose
        # resource date has arrived; do not claim a future resource is already live.
        eligible = [x for x in dated if x[0] <= today]
        displayed = eligible[:6] if eligible else dated[:6]
        identifiers = tuple(str(track['cid']) for _, _, track in displayed)
        if identifiers != getattr(self, '_home_latest_ids', ()):
            self._home_latest_ids = identifiers
            while self.home_latest_row.count():
                item = self.home_latest_row.takeAt(0)
                widget = item.widget()
                if widget is not None:
                    widget.deleteLater()
            self._home_latest_cover_labels = {}
            self._home_latest_age_labels = {}
            for raw_date, _, track in displayed:
                card = ClickableHomePanel()
                card.setCursor(Qt.PointingHandCursor)
                card.setFixedWidth(188)
                card.setMinimumHeight(201)
                card.setStyleSheet('QFrame { background:%s; border:1px solid %s; border-radius:18px; } QFrame:hover { border-color:%s; }' %
                                   (('#edf2f8', '#bac7d8', '#7f98b9') if ACTIVE_THEME == 'day' else
                                    ('#161c26', '#354153', '#809ac4')))
                card.clicked.connect(lambda cid=str(track['cid']): self._open_latest_track(cid))
                col = QVBoxLayout(card)
                col.setContentsMargins(12, 11, 12, 10)
                col.setSpacing(6)
                cover = QLabel()
                cover.setFixedSize(100, 100)
                cover.setAlignment(Qt.AlignCenter)
                cover.setAttribute(Qt.WA_TransparentForMouseEvents, True)
                cover.setPixmap(_rounded_cover(self._pixmap_for_track(track, 100), 100, 14))
                col.addWidget(cover, 0, Qt.AlignHCenter)
                name = QLabel(str(track.get('title') or '—'))
                name.setWordWrap(True)
                name.setMaximumHeight(41)
                name.setStyleSheet('color:%s; font-size:12px; font-weight:700; border:0; background:transparent;' %
                                   ('#223247' if ACTIVE_THEME == 'day' else '#e7eef9'))
                name.setAttribute(Qt.WA_TransparentForMouseEvents, True)
                col.addWidget(name)
                age = QLabel(self._latest_age_text(raw_date, today))
                age.setWordWrap(True)
                age.setStyleSheet('color:%s; font-size:10px; border:0; background:transparent;' %
                                  ('#536981' if ACTIVE_THEME == 'day' else '#a8b7ca'))
                age.setAttribute(Qt.WA_TransparentForMouseEvents, True)
                col.addWidget(age)
                col.addStretch(1)
                self.home_latest_row.addWidget(card, 0, Qt.AlignTop)
                self._home_latest_cover_labels[str(track['cid'])] = cover
                self._home_latest_age_labels[str(track['cid'])] = age
                self._ensure_cover(track)
            self.home_latest_row.addStretch(1)
        else:
            for raw_date, _, track in displayed:
                age_label = self._home_latest_age_labels.get(str(track['cid']))
                if age_label is not None and _qt_is_valid(age_label):
                    age_label.setText(self._latest_age_text(raw_date, today))
                label = self._home_latest_cover_labels.get(str(track['cid']))
                if label is not None and _qt_is_valid(label) and track.get('cover_bytes'):
                    label.setPixmap(_rounded_cover(self._pixmap_for_track(track, 100), 100, 14))
        if displayed:
            self.home_latest_status.setText(TXT(
                f'最新 {len(displayed)} 首',
                f'Latest {len(displayed)} tracks'))
        else:
            self.home_latest_status.setText(TXT(
                '暂无新歌',
                'No new arrivals'))

    def _refresh_daily_song(self):
        if not hasattr(self, 'home_daily_title'):
            return
        if not self.online_tracks:
            self.home_daily_title.setText(TXT('正在准备今日推荐…', 'Preparing today’s track…'))
            return
        today = date.today().isoformat()
        eligible = [t for t in self.online_tracks if t.get('title') and t.get('cid')]
        if not eligible:
            return
        saved = self.settings_store.value('daily_recommendation', {})
        track = next((t for t in eligible if t['cid'] == saved.get('cid')), None) if (
            isinstance(saved, dict) and saved.get('date') == today) else None
        if track is None:
            eligible.sort(key=lambda t: int(t['cid']))
            index = int(hashlib.sha256(today.encode('ascii')).hexdigest(), 16) % len(eligible)
            track = eligible[index]
            self.settings_store.setValue('daily_recommendation', {'date': today, 'cid': track['cid']})
        self.home_daily_cid = track['cid']
        self.home_daily_title.setText(track['title'])
        self.home_daily_meta.setText('  ·  '.join(filter(None, (
            track.get('artist', ''), track.get('album', ''),
            self.prts_cache.get(track['cid'], {}).get('year', '')))))
        intro = re.sub(r'<[^>]+>', '', track.get('intro') or '').strip()
        self.home_daily_intro.setText(intro[:240] if intro else TXT(
            '该曲目暂无官方简介；点击播放可查看歌曲信息。',
            'No description available yet. Play to explore the song.'))
        self.home_daily_play.setEnabled(True)
        cover_path = ARTWORK_DIR / (track['cid'] + '.img')
        if cover_path.is_file():
            try:
                track['cover_bytes'] = cover_path.read_bytes()
            except OSError:
                pass
        if track.get('cover_bytes'):
            self.home_daily_cover.setText('')
            self.home_daily_cover.setPixmap(_rounded_cover(
                self._pixmap_for_track(track, 144), 144, 17))
        else:
            self.home_daily_cover.setText(TXT('封面载入中', 'Loading cover'))
            self.home_daily_cover.clear()
            self.home_daily_cover.setText(TXT('封面载入中', 'Loading cover'))
            self._ensure_cover(track)
        if track.get('album_cid') and getattr(self, '_daily_intro_cid', None) != track['cid']:
            self._daily_intro_cid = track['cid']
            self._submit('daily_intro:' + track['cid'], siren.album_detail, track['album_cid'])

    def _play_daily_song(self):
        cid = getattr(self, 'home_daily_cid', '')
        index = next((i for i, t in enumerate(self.online_tracks) if t['cid'] == cid), -1)
        if index < 0:
            return
        if self.source_kind != 'online':
            self.source_combo.setCurrentIndex(0)
        self.main_stack.setCurrentIndex(0)
        self._open_and_promote_track(index, autoplay=True)

    def _daily_midnight_check(self):
        current_day = date.today().isoformat()
        if getattr(self, '_daily_date', None) != current_day:
            self._daily_date = current_day
            self._refresh_daily_song()
            self._refresh_latest_songs()
            self._refresh_home_calendar_summary()
            self._refresh_release_calendar()

    def _build_player_view(self):
        page = QWidget()
        main = QHBoxLayout(page)
        main.setContentsMargins(0, 0, 0, 0)
        main.setSpacing(18)

        # Left playlist
        left = QFrame()
        left.setMinimumWidth(360)
        left.setMaximumWidth(440)
        left.setObjectName("playlistPanel")
        left.setStyleSheet("QFrame#playlistPanel { background:#0c0c0c; border:1px solid #181818; border-radius:22px; }")
        ll = QVBoxLayout(left)
        ll.setContentsMargins(10, 10, 10, 10)
        ll.setSpacing(7)

        playlist_head = QHBoxLayout()
        label = self._localized_label("歌单", "Playlist")
        label.setStyleSheet("font-size:15px; font-weight:700; color:#dddddd;")
        playlist_head.addWidget(label)
        playlist_head.addStretch(1)

        self.category_combo = VisibleComboBox()
        self.category_combo.setMinimumWidth(118)
        self.category_combo.setMaximumWidth(160)
        self.category_combo.currentIndexChanged.connect(self._category_changed)
        playlist_head.addWidget(self.category_combo)

        self.add_category_btn = FolderAddButton()
        self.add_category_btn.setFixedSize(38, 34)
        self.add_category_btn.setToolTip(TXT("新建分类", "New Category"))
        self.add_category_btn.setObjectName("chipButton")
        self.add_category_btn.setStyleSheet(
            """
            QPushButton {
                font-size: 16px;
                font-weight: 700;
                padding: 0;
            }
            """
        )
        self.add_category_btn.clicked.connect(self._create_category)
        playlist_head.addWidget(self.add_category_btn)

        self.batch_add_btn = FloatingButton("＋")
        self.batch_add_btn.setFixedSize(30, 28)
        self.batch_add_btn.setObjectName("chipButton")
        self.batch_add_btn.setToolTip(TXT("批量加入歌曲", "Batch Add Tracks"))
        self.batch_add_btn.clicked.connect(self._batch_add_to_active_category)
        self.batch_add_btn.hide()
        playlist_head.addWidget(self.batch_add_btn)

        self.delete_category_btn = FloatingButton("−")
        self.delete_category_btn.setFixedSize(30, 28)
        self.delete_category_btn.setObjectName("chipButton")
        self.delete_category_btn.setToolTip(
            TXT("删除当前歌单 / 分类", "Delete Current Playlist / Category")
        )
        self.delete_category_btn.setStyleSheet(
            """
            QPushButton {
                font-size: 18px;
                font-weight: 700;
                padding: 0;
            }
            QPushButton:hover {
                background: #2a1212;
                border-color: #5c2525;
            }
            """
        )
        self.delete_category_btn.clicked.connect(
            self._delete_active_category
        )
        self.delete_category_btn.hide()
        playlist_head.addWidget(self.delete_category_btn)

        ll.addLayout(playlist_head)
        self._rebuild_category_combo()

        online_row = QHBoxLayout()
        self.source_combo = VisibleComboBox()
        self.source_combo.addItem(TXT("塞壬唱片 · 在线", "Monster Siren · Online"), "online")
        self.source_combo.addItem(TXT("本地音乐", "Local Music"), "local")
        self.source_combo.currentIndexChanged.connect(self._switch_source)
        self.source_combo.setMaximumWidth(155)
        online_row.addWidget(self.source_combo)
        self.date_filter_button = FloatingButton(TXT('筛选', 'Filter'))
        self.date_filter_button.setObjectName('chipButton')
        self.date_filter_button.setToolTip(TXT('按发行月份筛选歌曲', 'Filter songs by release month'))
        self.date_filter_button.clicked.connect(self._open_date_filter)
        online_row.addWidget(self.date_filter_button)
        self.search_box = QLineEdit()
        self.search_box.setPlaceholderText(TXT("搜索曲名、干员中英文名、EP / OP / ED / OST…", "Search tracks, operators (CN/EN), EP / OP / ED / OST…"))
        self.search_box.setMinimumWidth(95)
        self.search_box.returnPressed.connect(self._submit_search)
        online_row.addWidget(self.search_box, 1)
        self.search_submit_btn = SearchSubmitButton()
        self.search_submit_btn.setObjectName('chipButton')
        self.search_submit_btn.setFixedSize(36, 34)
        self.search_submit_btn.setToolTip(TXT('执行搜索（Enter）', 'Search (Enter)'))
        self.search_submit_btn.setCursor(Qt.PointingHandCursor)
        self.search_submit_btn.setStyleSheet('''
            QPushButton { font-size:24px; font-weight:500; padding:0; }
            QPushButton:hover { border-color:#9eaec5; }
            QPushButton:pressed { padding-top:2px; }
        ''')
        self.search_submit_btn.clicked.connect(self._submit_search)
        online_row.addWidget(self.search_submit_btn)
        ll.addLayout(online_row)

        self.scan_status = QLabel("")
        self.scan_status.setStyleSheet("color:#777; font-size:11px;")
        self.scan_status.setWordWrap(True)
        ll.addWidget(self.scan_status)

        self.playlist_scroll = QScrollArea()
        self.playlist_scroll.setWidgetResizable(True)
        self.playlist_scroll.setFrameShape(QFrame.NoFrame)
        self.playlist_host = QWidget()
        self.playlist_layout = QVBoxLayout(self.playlist_host)
        self.playlist_layout.setContentsMargins(0, 0, 0, 0)
        self.playlist_layout.setSpacing(3)
        self.playlist_layout.addStretch(1)
        self.playlist_scroll.setWidget(self.playlist_host)
        self.playlist_scroll.verticalScrollBar().valueChanged.connect(self._maybe_load_more)
        ll.addWidget(self.playlist_scroll, 1)
        self.to_top_btn = FloatingButton(TXT("↑ 回到顶部", "↑ Back to Top"))
        self.to_top_btn.setToolTip(TXT("立即回到歌曲列表顶部", "Jump to the top of the song list"))
        self.to_top_btn.clicked.connect(lambda: self.playlist_scroll.verticalScrollBar().setValue(0))
        self.to_top_btn.setVisible(False)
        ll.addWidget(self.to_top_btn, 0, Qt.AlignRight)
        main.addWidget(left)

        # Right detail / lyrics / transport
        right = QFrame()
        right.setObjectName("detailPanel")
        right.setStyleSheet("QFrame#detailPanel { background:#090909; border:1px solid #171717; border-radius:22px; }")
        rl = QVBoxLayout(right)
        rl.setContentsMargins(20, 18, 20, 18)
        rl.setSpacing(12)

        header = QHBoxLayout()
        header.setSpacing(18)

        info_box = QWidget()
        info_box.setMaximumWidth(430)
        info_box.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Maximum)
        info_grid = QGridLayout(info_box)
        info_grid.setContentsMargins(0, 0, 0, 0)
        info_grid.setHorizontalSpacing(8)
        info_grid.setVerticalSpacing(2)
        info_grid.setColumnStretch(1, 1)

        self.detail_values = {}
        self.detail_labels = {}
        details = [
            ("Title", TXT("歌名", "Title")),
            ("Artist", TXT("艺术家", "Artist")),
            ("Album", TXT("专辑名", "Album")),
            ("Track", TXT("曲目编号", "Track")),
            ("Year", TXT("年份", "Year")),
            ("Cover", TXT("封面", "Cover")),
        ]
        for row, (key, zhlabel) in enumerate(details):
            lab = QLabel(f"{zhlabel}:")
            lab.setFixedWidth(66)
            lab.setFixedHeight(21)
            lab.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
            lab.setStyleSheet(
                "color:#777; font-size:11px; background:transparent; border:0; padding:0;"
            )

            val = QLabel("—")
            val.setFixedHeight(21)
            val.setMinimumWidth(120)
            val.setMaximumWidth(340)
            val.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
            val.setStyleSheet(
                "color:#cecece; font-size:11px; background:transparent; border:0; padding:0;"
            )
            val.setTextInteractionFlags(Qt.TextSelectableByMouse)
            val.setToolTip("")

            info_grid.addWidget(lab, row, 0)
            info_grid.addWidget(val, row, 1)
            self.detail_labels[key] = lab
            self.detail_values[key] = val

        header.addWidget(info_box, 0, Qt.AlignLeft | Qt.AlignTop)
        header.addStretch(1)

        now = QVBoxLayout()
        now.setAlignment(Qt.AlignRight | Qt.AlignTop)
        self.hero_cover = QLabel()
        self.hero_cover.setFixedSize(112, 112)
        self.hero_cover.setAlignment(Qt.AlignCenter)
        self.hero_cover.setStyleSheet("background:#121212; border:1px solid #252525; border-radius:18px;")
        now.addWidget(self.hero_cover, 0, Qt.AlignRight)
        hero_title_row = QHBoxLayout()
        hero_title_row.setSpacing(6)
        hero_title_row.addStretch(1)

        self.hero_favorite_btn = RoundedStarButton()
        self.hero_favorite_btn.setCheckable(True)
        self.hero_favorite_btn.setFixedSize(44, 44)
        self.hero_favorite_btn.setCursor(Qt.PointingHandCursor)
        self.hero_favorite_btn.setToolTip(TXT("收藏", "Favorite"))
        self.hero_favorite_btn.clicked.connect(self._hero_favorite_toggled)
        hero_title_row.addWidget(self.hero_favorite_btn)

        self.hero_title = QLabel(TXT("未选择歌曲", "No track selected"))
        self.hero_title.setAlignment(Qt.AlignRight)
        self.hero_title.setWordWrap(True)
        self.hero_title.setMaximumWidth(260)
        self.hero_title.setStyleSheet("font-size:15px; font-weight:700; color:#eeeeee;")
        hero_title_row.addWidget(self.hero_title)
        now.addLayout(hero_title_row)
        self.hero_artist = QLabel("")
        self.hero_artist.setAlignment(Qt.AlignRight)
        self.hero_artist.setStyleSheet("color:#888; font-size:12px;")
        now.addWidget(self.hero_artist, 0, Qt.AlignRight)
        header.addLayout(now)
        rl.addLayout(header)
        self.album_intro = QLabel("")
        self.album_intro.setWordWrap(True)
        self.album_intro.setMaximumHeight(76)
        self.album_intro.setStyleSheet("color:#858585; font-size:11px; padding:2px 5px;")
        self.album_intro.hide()
        rl.addWidget(self.album_intro)

        self.context_label = QLabel('')
        self.context_label.setStyleSheet('color:#8a9ab9; font-size:12px; padding:1px 5px;')
        self.context_label.setWordWrap(True)
        self.context_label.hide()
        rl.addWidget(self.context_label)

        self.credits_label = QLabel("")
        self.credits_label.setStyleSheet("color:#858585; font-size:11px; padding:2px 5px;")
        self.credits_label.setWordWrap(True)
        self.credits_label.hide()
        rl.addWidget(self.credits_label)

        self.save_online_btn = FloatingButton(TXT("保存到本地", "Save Locally"))
        self.save_online_btn.setObjectName("chipButton")
        self.save_online_btn.clicked.connect(self._save_online_track)
        self.save_online_btn.hide()
        rl.addWidget(self.save_online_btn, 0, Qt.AlignRight)

        # Large lyric roller area between metadata and transport.
        lyric_frame = QFrame()
        lyric_frame.setObjectName("lyricsPanel")
        lyric_frame.setStyleSheet("QFrame#lyricsPanel { background:#080808; border:0; border-radius:18px; }")
        lyric_lay = QVBoxLayout(lyric_frame)
        lyric_lay.setContentsMargins(30, 12, 30, 12)
        lyric_lay.setSpacing(4)

        self.lyric_roller = EvenLyricRoller(lyric_frame)
        lyric_lay.addWidget(self.lyric_roller, 1)
        rl.addWidget(lyric_frame, 1)

        transport = QFrame()
        transport.setObjectName("transportPanel")
        transport.setStyleSheet("QFrame#transportPanel { background:#0d0d0d; border:1px solid #181818; border-radius:18px; }")
        tl = QVBoxLayout(transport)
        tl.setContentsMargins(14, 10, 14, 10)
        tl.setSpacing(7)

        time_row = QHBoxLayout()
        self.current_time = QLabel("0:00")
        self.current_time.setStyleSheet("color:#777; font-size:11px;")
        self.total_time = QLabel("0:00")
        self.total_time.setStyleSheet("color:#777; font-size:11px;")
        self.progress = QSlider(Qt.Horizontal)
        self.progress.setRange(0, 1000)
        self.progress.sliderPressed.connect(self._seek_started)
        self.progress.sliderReleased.connect(self._seek_finished)
        time_row.addWidget(self.current_time)
        time_row.addWidget(self.progress, 1)
        time_row.addWidget(self.total_time)
        tl.addLayout(time_row)

        controls = QHBoxLayout()
        self.lyric_language_combo = VisibleComboBox()
        self.lyric_language_combo.setMinimumWidth(108)
        self.lyric_language_combo.setMaximumWidth(300)
        self.lyric_language_combo.setFixedHeight(32)
        self.lyric_language_combo.setToolTip(TXT("歌词语言", "Lyric language"))
        self.lyric_language_combo.currentIndexChanged.connect(self._lyric_language_changed)
        self.lyric_language_combo.hide()
        controls.addWidget(self.lyric_language_combo)
        controls.addStretch(1)
        self.prev_btn = FloatingButton("◀")
        self.prev_btn.setFixedSize(38, 34)
        self.prev_btn.clicked.connect(self._previous)
        self.play_btn = FloatingButton("▶")
        self.play_btn.setFixedSize(52, 38)
        self.play_btn.clicked.connect(self._toggle_play)
        self.next_btn = FloatingButton("▶")
        self.next_btn.setFixedSize(38, 34)
        self.next_btn.clicked.connect(self._next)

        self.play_mode_btn = DelayedToolTipButton()
        self.play_mode_btn.setFixedSize(38, 34)
        self.play_mode_btn.setObjectName("chipButton")
        self.play_mode_btn.clicked.connect(self._cycle_playback_mode)

        for b in (self.prev_btn, self.play_btn, self.next_btn):
            b.setObjectName("chipButton")
        controls.addWidget(self.prev_btn)
        controls.addWidget(self.play_btn)
        controls.addWidget(self.next_btn)
        controls.addWidget(self.play_mode_btn)
        self._sync_playback_mode_button()

        controls.addSpacing(14)
        vol = self._localized_label("音量", "Vol")
        vol.setStyleSheet("color:#777; font-size:11px;")
        controls.addWidget(vol)
        self.volume = QSlider(Qt.Horizontal)
        self.volume.setRange(0, 100)
        self.volume.setValue(82)
        self.volume.setFixedWidth(110)
        self.volume.valueChanged.connect(lambda v: self.audio.setVolume(v / 100.0))
        controls.addWidget(self.volume)
        tl.addLayout(controls)
        rl.addWidget(transport)

        main.addWidget(right, 1)
        return page

    def _build_settings_view(self):
        page = QWidget()
        outer = QHBoxLayout(page)
        outer.setContentsMargins(8, 8, 8, 8)
        outer.setSpacing(16)

        rail = QFrame()
        rail.setFixedWidth(230)
        rail.setObjectName("settingsRail")
        rail.setStyleSheet("QFrame#settingsRail { background:#0b0b0b; border:1px solid #181818; border-radius:22px; }")
        rlay = QVBoxLayout(rail)
        rlay.setContentsMargins(12, 12, 12, 12)

        heading = self._localized_label("音乐设置", "Music Settings")
        heading.setStyleSheet("font-size:17px; font-weight:700;")
        rlay.addWidget(heading)

        self.system_nav = FloatingButton(TXT("系统设置", "System Settings"))
        self.system_nav.setObjectName("chipButton")
        self.system_nav.setCheckable(True)
        self.system_nav.setChecked(True)
        self.system_nav.clicked.connect(lambda: self._select_settings_page(0))
        rlay.addWidget(self.system_nav)

        self.customize_nav = FloatingButton(TXT("歌词自定义", "Lyrics Customization"))
        self.customize_nav.setObjectName("chipButton")
        self.customize_nav.setCheckable(True)
        self.customize_nav.clicked.connect(lambda: self._select_settings_page(1))
        rlay.addWidget(self.customize_nav)
        self.metadata_nav = FloatingButton(TXT("歌曲信息编辑", "Track Metadata"))
        self.metadata_nav.setObjectName("chipButton")
        self.metadata_nav.setCheckable(True)
        self.metadata_nav.clicked.connect(lambda: self._select_settings_page(2))
        rlay.addWidget(self.metadata_nav)
        rlay.addStretch(1)
        outer.addWidget(rail)

        self.settings_content_stack = QStackedWidget()
        self.settings_content_stack.addWidget(self._build_system_settings_view())
        self.settings_content_stack.addWidget(self._build_lyric_settings_view())
        self.settings_content_stack.addWidget(self._build_metadata_settings_view())
        outer.addWidget(self.settings_content_stack, 1)
        return page

    def _build_system_settings_view(self):
        system = QScrollArea()
        system.setWidgetResizable(True)
        system.setFrameShape(QFrame.NoFrame)
        host = QWidget()
        grid = QGridLayout(host)
        grid.setContentsMargins(24, 18, 24, 18)
        grid.setHorizontalSpacing(18)
        grid.setVerticalSpacing(18)
        title = self._localized_label("系统设置", "System Settings")
        title.setStyleSheet("font-size:20px; font-weight:700;")
        grid.addWidget(title, 0, 0, 1, 2)

        grid.addWidget(self._localized_label("界面语言", "Interface Language"), 1, 0)
        self.language_combo = VisibleComboBox()
        self.language_combo.addItem("简体中文", "zh")
        self.language_combo.addItem("English", "en")
        self.language_combo.setCurrentIndex(self.language_combo.findData(APP_SETTINGS["language"]))
        self.language_combo.currentIndexChanged.connect(self._language_changed)
        grid.addWidget(self.language_combo, 1, 1)

        grid.addWidget(self._localized_label("界面主题", "Appearance"), 2, 0)
        self.theme_combo = VisibleComboBox()
        self.theme_combo.addItem(TXT("白昼", "Day"), "day")
        self.theme_combo.addItem(TXT("黑夜", "Night"), "night")
        self.theme_combo.addItem(TXT("跟随系统主题", "Follow System Theme"), "system")
        self.theme_combo.setCurrentIndex(self.theme_combo.findData(self.theme_mode))
        self.theme_combo.currentIndexChanged.connect(self._theme_changed)
        grid.addWidget(self.theme_combo, 2, 1)

        self.open_folder_btn = FloatingButton(TXT("打开音乐文件夹", "Open Music Folder"))
        self.open_folder_btn.setObjectName("chipButton")
        self.open_folder_btn.clicked.connect(self._open_music_folder)
        grid.addWidget(self.open_folder_btn, 6, 0, 1, 2)

        self.open_preference_btn = FloatingButton(TXT("打开偏好设置文件夹", "Open Preferences Folder"))
        self.open_preference_btn.setObjectName("chipButton")
        self.open_preference_btn.clicked.connect(self._open_preference_folder)
        grid.addWidget(self.open_preference_btn, 7, 0, 1, 2)

        self.compress_check = VisibleCheckBox(TXT("后台转为 MP3 并压缩", "Convert to MP3 in background"))
        self.compress_check.setChecked(bool(self.settings_store.value("encode_mp3", True)))
        self.compress_check.toggled.connect(lambda checked: self.settings_store.setValue("encode_mp3", checked))
        grid.addWidget(self.compress_check, 8, 0, 1, 2)
        self.prts_auto_check = VisibleCheckBox(TXT('允许播放时在线抓取 PRTS 资料（可能失败）',
                                                 'Fetch PRTS metadata while playing (may fail)'))
        self.prts_auto_check.setChecked(bool(self.settings_store.value('auto_prts_credits', False)))
        self.prts_auto_check.toggled.connect(lambda checked: self.settings_store.setValue('auto_prts_credits', checked))
        grid.addWidget(self.prts_auto_check, 13, 0, 1, 2)

        grid.addWidget(self._localized_label("MP3 比特率", "MP3 Bitrate"), 9, 0)
        self.bitrate_combo = VisibleComboBox()
        for bitrate in (128, 192, 256, 320):
            self.bitrate_combo.addItem(f"{bitrate} kbps", bitrate)
        bitrate_index = self.bitrate_combo.findData(int(self.settings_store.value("mp3_bitrate", 256)))
        self.bitrate_combo.setCurrentIndex(max(0, bitrate_index))
        self.bitrate_combo.currentIndexChanged.connect(
            lambda _: self.settings_store.setValue("mp3_bitrate", self.bitrate_combo.currentData()))
        grid.addWidget(self.bitrate_combo, 9, 1)

        grid.addWidget(self._localized_label("MP3 采样率", "MP3 Sample Rate"), 10, 0)
        self.sample_combo = VisibleComboBox()
        for rate in (32000, 44100, 48000):
            self.sample_combo.addItem(f"{rate:,} Hz", rate)
        rate_index = self.sample_combo.findData(int(self.settings_store.value("mp3_sample_rate", 44100)))
        self.sample_combo.setCurrentIndex(max(0, rate_index))
        self.sample_combo.currentIndexChanged.connect(
            lambda _: self.settings_store.setValue("mp3_sample_rate", self.sample_combo.currentData()))
        grid.addWidget(self.sample_combo, 10, 1)

        self.clear_cache_btn = FloatingButton(TXT("一键清理临时歌曲缓存", "Clear Temporary Song Cache"))
        self.clear_cache_btn.setObjectName("chipButton")
        self.clear_cache_btn.clicked.connect(self._clear_online_audio_cache)
        grid.addWidget(self.clear_cache_btn, 11, 0, 1, 2)

        note = self._localized_label(
            "歌曲和个人偏好保存在项目下的 local 文件夹中。",
            "Music and preferences are stored in this project's local folder."
        )
        note.setWordWrap(True)
        note.setStyleSheet("color:#787878; font-size:12px;")
        grid.addWidget(note, 12, 0, 1, 2)
        grid.addWidget(self._localized_label('自动歌词翻译','Automatic lyric translation'),14,0,1,2)
        self.translate_check=VisibleCheckBox(TXT('启用自动翻译（本地与在线）','Automatic translation (local and online)'))
        self.translate_check.setChecked(self.settings_store.value('auto_translate',True,type=bool))
        self.translate_check.toggled.connect(lambda v:self.settings_store.setValue('auto_translate',v))
        grid.addWidget(self.translate_check,15,0,1,2)
        for row,key,zh,en,default,choices in [(16,'translation_target','目标语言','Target language','zh',vt.LANGUAGES),(17,'translation_source','原始语言（无标签时）','Source language (untagged)','auto',('auto',)+vt.LANGUAGES)]:
            grid.addWidget(self._localized_label(zh,en),row,0)
            combo=VisibleComboBox()
            for code in choices:combo.addItem(TXT('自动检测','Auto detect') if code=='auto' else language_name(code,APP_SETTINGS['language']=='en'),code)
            combo.setCurrentIndex(max(0,combo.findData(str(self.settings_store.value(key,default)))))
            combo.currentIndexChanged.connect(lambda _,c=combo,k=key:self.settings_store.setValue(k,c.currentData()))
            grid.addWidget(combo,row,1)
        grid.addWidget(self._localized_label('CPU 翻译线程','CPU translation threads'),18,0)
        spin=IconSpinBox();spin.setRange(1,4);spin.setValue(int(self.settings_store.value('translation_threads',2)))
        spin.valueChanged.connect(lambda v:self.settings_store.setValue('translation_threads',v));grid.addWidget(spin,18,1)
        download=VisibleCheckBox(TXT('允许按需下载量化模型','Allow on-demand model downloads'))
        download.setChecked(self.settings_store.value('translation_download',False,type=bool))
        download.toggled.connect(lambda v:self.settings_store.setValue('translation_download',v));grid.addWidget(download,19,0,1,2)
        install=FloatingButton(TXT('安装轻量翻译运行库','Install lightweight translation runtime'))
        install.clicked.connect(self._install_translation_runtime)
        grid.addWidget(install,20,0,1,2)
        self.translation_status=self._localized_label('首次安装需要联网；之后已下载的模型可离线使用。','First installation requires internet; downloaded models work offline.')
        self.translation_status.setWordWrap(True);grid.addWidget(self.translation_status,21,0,1,2)
        grid.setRowStretch(22, 1)
        system.setWidget(host)
        return system

    def _install_translation_runtime(self):
        self.translation_status.setText(TXT('正在安装翻译运行库…','Installing translation runtime…'))
        def install():
            result=subprocess.run([sys.executable,'-m','pip','install','ctranslate2','sentencepiece','langid'],capture_output=True,text=True,timeout=240)
            if result.returncode:raise RuntimeError(result.stderr[-500:])
            return True
        self._submit('translation-install',install)

    def _build_metadata_settings_view(self):
        page = QScrollArea()
        page.setWidgetResizable(True)
        host = QWidget()
        layout = QVBoxLayout(host)
        layout.setContentsMargins(26, 22, 26, 24)
        layout.setSpacing(10)
        heading = QLabel(TXT('歌曲资料 · 本地编辑', 'Track Metadata · Offline Editor'))
        heading.setStyleSheet('font-size:20px; font-weight:700;')
        layout.addWidget(heading)
        help_text = QLabel(TXT('选择曲目后编辑。浅色提示是来源资料；输入内容会作为人工覆盖值保存。清空某一栏并保存，会恢复该栏原有来源资料。出身地指关联干员的出身地。',
                               'Select a track. Placeholders show sourced values; your entries are saved as manual overrides. Clear a field and save to restore the source value. Origin means the linked operator’s origin.'))
        help_text.setWordWrap(True)
        layout.addWidget(help_text)
        self.metadata_picker_search = QLineEdit()
        self.metadata_picker_search.setPlaceholderText(TXT('按曲名或 CID 筛选…', 'Find title or CID…'))
        self.metadata_picker_search.textChanged.connect(self._update_metadata_picker)
        layout.addWidget(self.metadata_picker_search)
        self.metadata_picker = VisibleComboBox()
        self.metadata_picker.setMinimumHeight(36)
        self.metadata_picker.currentIndexChanged.connect(self._metadata_pick_changed)
        layout.addWidget(self.metadata_picker)
        self.metadata_edit_fields = {}
        labels = [('origin','出身地','Origin'), ('author','作者/作曲','Author / Composer'),
                  ('year','发行年份（YYYY）','Release Year (YYYY)'), ('style','音乐风格','Genre'),
                  ('language','演唱语言（纯音乐则写“纯音乐”）','Vocal Language'),
                  ('kind','音乐类型（EP/OP/ED/OST/BGM/THEME/OTHER）','Music Type')]
        for key, zh, en in labels:
            label = QLabel(TXT(zh, en))
            layout.addWidget(label)
            edit = QLineEdit()
            edit.setMinimumHeight(34)
            layout.addWidget(edit)
            self.metadata_edit_fields[key] = edit
        actions = QHBoxLayout()
        save = FloatingButton(TXT('保存当前歌曲信息','Save Track Metadata'))
        save.clicked.connect(self._save_metadata_editor)
        actions.addWidget(save)
        export = FloatingButton(TXT('导出完整 CSV 表格','Export Full CSV'))
        export.clicked.connect(self._export_metadata_csv)
        actions.addWidget(export)
        refresh = FloatingButton(TXT('尝试更新 PRTS 索引','Refresh PRTS Index'))
        refresh.clicked.connect(self._refresh_music_search_index)
        actions.addWidget(refresh)
        layout.addLayout(actions)
        self.metadata_editor_status = QLabel('')
        layout.addWidget(self.metadata_editor_status)
        layout.addStretch(1)
        page.setWidget(host)
        QTimer.singleShot(0, self._update_metadata_picker)
        return page

    def _update_metadata_picker(self, *_):
        if not hasattr(self, 'metadata_picker'):
            return
        query = self.metadata_picker_search.text().strip().casefold()
        previous = self.metadata_picker.currentData()
        self.metadata_picker.blockSignals(True)
        self.metadata_picker.clear()
        for track in self.online_tracks:
            cid = str(track.get('cid') or '')
            title = str(track.get('title') or '')
            if not query or query in title.casefold() or query in cid:
                self.metadata_picker.addItem(title + '  [' + cid + ']', cid)
        idx = self.metadata_picker.findData(previous)
        self.metadata_picker.setCurrentIndex(idx if idx >= 0 else (0 if self.metadata_picker.count() else -1))
        self.metadata_picker.blockSignals(False)
        self._metadata_pick_changed()

    def _metadata_pick_changed(self, *_):
        if not hasattr(self, 'metadata_picker'):
            return
        cid = self.metadata_picker.currentData()
        sourced = self.metadata_db.get_source(cid) if cid else {}
        overrides = self.metadata_db.get_manual(cid) if cid else {}
        for key, edit in self.metadata_edit_fields.items():
            edit.setPlaceholderText(str(sourced.get(key) or TXT('待确认', 'Unverified')))
            edit.setText(str(overrides.get(key) or ''))
        self.metadata_editor_status.setText(
            TXT('本地数据库记录：', 'Local database records: ')
            + str(self.metadata_db.count()) + TXT(' 首 · 人工修改优先', ' tracks · manual edits take priority'))

    def _save_metadata_editor(self):
        cid = self.metadata_picker.currentData()
        if not cid:
            return
        values = {key: widget.text().strip() for key, widget in self.metadata_edit_fields.items()}
        try:
            self.metadata_db.save_manual(cid, values)
        except (ValueError, OSError) as exc:
            QMessageBox.warning(self, TXT('资料无效','Invalid metadata'), str(exc))
            return
        self._search_cache.clear()
        # self._rebuild_discovery_facets()  # old advanced search disabled
        # self._refresh_home_discovery_results()
        self._metadata_pick_changed()
        self.metadata_editor_status.setText(
            TXT('已保存人工修订 · CID ', 'Manual metadata saved · CID ') + str(cid))

    def _export_metadata_csv(self):
        try:
            destination = self.metadata_db.export_csv(PREFERENCE_DIR / 'music_metadata_export.csv')
        except OSError as exc:
            QMessageBox.warning(self, TXT('导出失败','Export failed'), str(exc))
            return
        self.metadata_editor_status.setText(TXT('已导出到：','Exported to: ') + str(destination))

    def _build_lyric_settings_view(self):

        custom = QScrollArea()
        custom.setWidgetResizable(True)
        custom.setFrameShape(QFrame.NoFrame)
        host = QWidget()
        grid = QGridLayout(host)
        grid.setContentsMargins(24, 18, 24, 18)
        grid.setHorizontalSpacing(16)
        grid.setVerticalSpacing(12)

        title = self._localized_label("桌面歌词自定义", "Desktop Lyrics Customization")
        title.setStyleSheet("font-size:20px; font-weight:700;")
        grid.addWidget(title, 0, 0, 1, 3)

        row = 1
        grid.addWidget(self._localized_label("字幕大小", "Subtitle Size"), row, 0)
        self.font_size_spin = IconSpinBox()
        self.font_size_spin.setRange(14, 72)
        self.font_size_spin.setSuffix(" pt")
        self.font_size_spin.valueChanged.connect(self._customization_changed)
        grid.addWidget(self.font_size_spin, row, 1)
        row += 1

        grid.addWidget(self._localized_label("字体", "Font"), row, 0)
        self.font_combo = VisibleFontComboBox()
        self.font_combo.currentFontChanged.connect(self._customization_changed)
        grid.addWidget(self.font_combo, row, 1, 1, 2)
        row += 1

        grid.addWidget(self._localized_label("粗细", "Weight"), row, 0)
        self.weight_combo = VisibleComboBox()
        self.weight_combo.addItem(TXT("常规", "Regular"), 400)
        self.weight_combo.addItem(TXT("中等", "Medium"), 500)
        self.weight_combo.addItem(TXT("粗体", "Bold"), 700)
        self.weight_combo.addItem(TXT("特粗", "Extra Bold"), 800)
        self.weight_combo.currentIndexChanged.connect(self._customization_changed)
        grid.addWidget(self.weight_combo, row, 1)
        row += 1

        grid.addWidget(self._localized_label("字幕颜色", "Subtitle Color"), row, 0)
        color_row = QHBoxLayout()

        self.rgb_r = IconSpinBox()
        self.rgb_g = IconSpinBox()
        self.rgb_b = IconSpinBox()
        for prefix, spin in (("R", self.rgb_r), ("G", self.rgb_g), ("B", self.rgb_b)):
            spin.setRange(0, 255)
            spin.setPrefix(prefix + " ")
            spin.setFixedWidth(92)
            spin.valueChanged.connect(self._rgb_changed)
            color_row.addWidget(spin)

        self.text_color_edit = QLineEdit("#ffffff")
        self.text_color_edit.setFixedWidth(92)
        self.text_color_edit.editingFinished.connect(self._hex_color_changed)
        color_row.addWidget(self.text_color_edit)

        self.text_color_btn = FloatingButton(TXT("色轮", "Color Wheel"))
        self.text_color_btn.setObjectName("chipButton")
        self.text_color_btn.clicked.connect(self._choose_text_color)
        color_row.addWidget(self.text_color_btn)

        self.rainbow_check = VisibleCheckBox(TXT("彩虹模式", "Rainbow"))
        self.rainbow_check.toggled.connect(self._customization_changed)
        color_row.addWidget(self.rainbow_check)
        color_row.addStretch(1)
        grid.addLayout(color_row, row, 1, 1, 2)
        row += 1

        grid.addWidget(self._localized_label("字幕背景", "Subtitle Background"), row, 0)
        bg_row = QHBoxLayout()
        self.bg_enable = VisibleCheckBox(TXT("启用背景", "Enable Background"))
        self.bg_enable.toggled.connect(self._customization_changed)
        self.bg_color_edit = QLineEdit("#000000")
        self.bg_color_edit.setFixedWidth(100)
        self.bg_color_edit.editingFinished.connect(self._customization_changed)
        self.bg_color_btn = FloatingButton(TXT("背景色轮", "Background Color"))
        self.bg_color_btn.setObjectName("chipButton")
        self.bg_color_btn.clicked.connect(self._choose_bg_color)
        bg_row.addWidget(self.bg_enable)
        bg_row.addWidget(self.bg_color_edit)
        bg_row.addWidget(self.bg_color_btn)
        bg_row.addStretch(1)
        grid.addLayout(bg_row, row, 1, 1, 2)
        row += 1

        grid.addWidget(self._localized_label("歌词位置", "Lyric Position"), row, 0)
        position_row = QHBoxLayout()
        self.position_btn = FloatingButton(TXT("拖动歌词位置", "Move Lyric Position"))
        self.position_btn.setObjectName("chipButton")
        self.position_btn.clicked.connect(self._toggle_position_editing)
        position_row.addWidget(self.position_btn)
        self.reset_position_btn = FloatingButton(TXT("恢复默认位置", "Reset Default Position"))
        self.reset_position_btn.setObjectName("chipButton")
        self.reset_position_btn.clicked.connect(self._reset_lyrics_position)
        position_row.addWidget(self.reset_position_btn)
        position_row.addStretch(1)
        grid.addLayout(position_row, row, 1, 1, 2)
        row += 1

        note = self._localized_label(
            "默认背景为透明。RGB/十六进制颜色与色轮可同时使用；开启彩虹模式后字幕颜色会持续变化。",
            "Background is transparent by default. Hex/RGB-style color entry and the color wheel can be used together; Rainbow mode continuously cycles lyric color."
        )
        note.setWordWrap(True)
        note.setStyleSheet("color:#787878; font-size:12px;")
        grid.addWidget(note, row, 0, 1, 3)
        row += 1
        grid.setRowStretch(row, 1)

        custom.setWidget(host)
        return custom

    def _clear_online_audio_cache(self):
        if self._saving_count:
            return
        self._selection_token += 1
        self._purge_token = self._selection_token
        self._pending_save = False
        current_file = self.player.source().toLocalFile()
        if current_file and Path(current_file).is_relative_to(CACHE_DIR / "siren" / "audio"):
            self.player.stop()
            self.player.setSource(QUrl())
        target = CACHE_DIR / "siren" / "audio"
        shutil.rmtree(target, ignore_errors=True)
        target.mkdir(parents=True, exist_ok=True)
        self.scan_status.setText(TXT("临时歌曲缓存已清理", "Temporary song cache cleared"))

    def _clear_music_cache(self):
        """Completely remove the disposable extraction cache before a rescan."""
        # QMediaPlayer on Windows may briefly retain a handle to the current source.
        # Disconnect the source first, then give Qt a chance to release that handle.
        try:
            self.player.stop()
            self.player.setSource(QUrl())
        except Exception:
            pass
        QApplication.processEvents()

        if self.cache_dir.exists():
            for _ in range(3):
                shutil.rmtree(self.cache_dir, ignore_errors=True)
                if not self.cache_dir.exists():
                    break
                QApplication.processEvents()

        self.cache_dir.mkdir(parents=True, exist_ok=True)
        return self.cache_dir.exists()

    def _refresh_music_library(self):
        """Refresh button path: clear cache first, then perform a clean rescan."""
        self.refresh_btn.setEnabled(False)
        self.scan_status.setText(TXT(
            "正在清除音乐缓存…",
            "Clearing music cache…"
        ))
        QApplication.processEvents()

        self._clear_music_cache()

        self.scan_status.setText(TXT(
            "缓存已清除，正在重新读取音乐…",
            "Cache cleared. Rescanning music…"
        ))
        QApplication.processEvents()

        # Run the actual scan on the next event-loop turn so the user can see that
        # cache removal completed before the library scan begins.
        QTimer.singleShot(0, self._reload_library_after_cache_clear)

    def _reload_library_after_cache_clear(self):
        try:
            self.reload_library(clear_cache=False)
        finally:
            self.refresh_btn.setEnabled(True)

    def _extract_archives_recursive(self):
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.archive_roots = {}
        queue = [
            p for p in self.library_dir.rglob("*")
            if p.is_file() and p.suffix.lower() == ".zip" and self.cache_dir not in p.parents
        ]
        seen = set()

        while queue:
            zp = queue.pop(0)
            try:
                stat = zp.stat()
                signature = f"{zp.resolve()}|{stat.st_mtime_ns}|{stat.st_size}"
            except Exception:
                continue
            digest = hashlib.sha1(signature.encode("utf-8", errors="ignore")).hexdigest()[:14]
            if digest in seen:
                continue
            seen.add(digest)

            out = self.cache_dir / digest
            try:
                archive_key = zp.resolve().relative_to(self.library_dir.resolve()).as_posix()
            except ValueError:
                archive_key = None
                for parent, source in self.archive_roots.items():
                    try:
                        archive_key = source + "!/" + zp.resolve().relative_to(parent).as_posix()
                        break
                    except ValueError:
                        continue
                if archive_key is None:
                    archive_key = zp.name
            marker = out / ".source_signature"
            needs_extract = True
            if marker.exists():
                try:
                    needs_extract = marker.read_text(encoding="utf-8") != signature
                except Exception:
                    pass
            if needs_extract:
                if out.exists():
                    shutil.rmtree(out, ignore_errors=True)
                out.mkdir(parents=True, exist_ok=True)
                try:
                    _safe_extract_zip(zp, out)
                    marker.write_text(signature, encoding="utf-8")
                except Exception:
                    continue

            self.archive_roots[out.resolve()] = archive_key

            for nested in out.rglob("*.zip"):
                queue.append(nested)

    def reload_library(self, clear_cache=True):
        previously_selected = (
            self._track_key(self.tracks[self.current_index]["path"])
            if 0 <= self.current_index < len(self.tracks) else None
        )
        if clear_cache:
            self.scan_status.setText(TXT(
                "正在清理缓存并读取音乐文件…",
                "Clearing cache and scanning music files…"
            ))
            QApplication.processEvents()
            self._clear_music_cache()
        else:
            self.scan_status.setText(TXT(
                "正在重新读取音乐文件…",
                "Rescanning music files…"
            ))
            QApplication.processEvents()

        self._extract_archives_recursive()

        all_files = [p for p in self.library_dir.rglob("*") if p.is_file()]
        # ZIP files are kept in local/music; their playable contents live in
        # disposable extraction directories under local/cache.
        for extracted_root in self.archive_roots:
            all_files.extend(p for p in extracted_root.rglob("*") if p.is_file())
        lyric_files = [p for p in all_files if p.suffix.lower() in LYRIC_EXTENSIONS]
        audio_files = [p for p in all_files if p.suffix.lower() in AUDIO_EXTENSIONS]

        lyric_index_data = index_lyrics(lyric_files)

        tracks = []
        for path in sorted(audio_files, key=lambda p: (p.name.casefold(), str(p).casefold())):
            info = _read_track_info(path)
            sidecar = path.with_suffix(".json")
            if sidecar.is_file():
                try:
                    stored = json.loads(sidecar.read_text(encoding="utf-8"))
                    if isinstance(stored, dict) and stored.get("source", "").startswith(siren.ROOT):
                        info['_siren_saved_copy'] = True
                        for field in ("title", "artist", "album", "intro"):
                            info[field] = stored.get(field) or info.get(field, "")
                except (OSError, ValueError):
                    pass
            cover_file = next((path.with_suffix(ext) for ext in (".png", ".jpg", ".jpeg")
                               if path.with_suffix(ext).is_file()), None)
            if cover_file:
                try:
                    info["cover_bytes"] = cover_file.read_bytes()
                    info["cover_desc"] = TXT("本地封面", "Local cover")
                except OSError:
                    pass
            info["lyrics"], info["lyric_languages"], info["lyric_language"] = local_lyrics(
                path, lyric_index_data, _parse_lrc, retain_single=True)
            key = self._track_key(path)
            info["favorite"] = bool(self.library_state.get("favorites", {}).get(key, False))
            info["category"] = str(self.library_state.get("categories", {}).get(key, ""))
            tracks.append(info)

        self.local_tracks = tracks
        self._register_local_added_dates(tracks)
        self.tracks = self.online_tracks if self.source_kind == "online" else self.local_tracks
        self._rebuild_playlist()
        self.scan_status.setText(TXT(
            f"本地 {len(tracks)} 首 · 塞壬唱片 {len(self.online_tracks)} 首",
            f"Local {len(tracks)} · Monster Siren {len(self.online_tracks)}"
        ))

        match = next(
            (i for i, track in enumerate(self.tracks)
             if self._track_key(track["path"]) == previously_selected),
            None,
        )
        if self.tracks:
            self.select_track(match if match is not None else 0, autoplay=False)
        else:
            self.current_index = -1
            self._sync_lyric_language_combo(None)
            self.current_lyrics = []
            self.hero_cover.clear()
            self.hero_title.setText(TXT("未选择歌曲", "No track selected"))
            self.hero_artist.clear()
            for label in self.detail_values.values():
                label.setText("—")
            self._sync_hero_favorite()
            self.progress.setValue(0)
            self.current_time.setText("0:00")
            self.total_time.setText("0:00")
            self._update_lyric_roller(-1)

    @staticmethod
    def _album_key(track, album_name_ids=None):
        """Prefer the stable Monster Siren album CID over visible title text.

        Older catalogue caches sometimes lack album_cid. Match those records
        to a CID only when the normalized album name identifies exactly one
        official album; otherwise keep a separate, name-based group.
        """
        album_cid = str(track.get("album_cid") or "").strip()
        album = " ".join(str(track.get("album") or "").split()).casefold()
        if album_cid and album_cid.isdigit():
            return "cid:" + album_cid
        if album:
            possible = (album_name_ids or {}).get(album, ())
            if len(possible) == 1:
                return "cid:" + next(iter(possible))
            return "name:" + album
        return ""

    def _playlist_album_name_ids(self):
        """Build a temporary alias map; never merge ambiguous album titles."""
        names = {}
        for track in self.tracks:
            cid = str(track.get('album_cid') or '').strip()
            title = ' '.join(str(track.get('album') or '').split()).casefold()
            if title and cid.isdigit():
                names.setdefault(title, set()).add(cid)
        return names

    def _promote_existing_playlist_widgets(self, track, group_key):
        """Move rendered rows instead of rebuilding the entire playlist."""
        if not hasattr(self, 'playlist_layout'):
            return False
        song_key = str(track.get('cid') or track.get('path') or '')
        entry = (self._playlist_entry_widgets.get('group:' + group_key)
                 if group_key else None)
        if not entry:
            entry = self._playlist_entry_widgets.get('song:' + song_key)
        if not entry or any(self.playlist_layout.indexOf(widget) < 0 for widget in entry):
            return False
        place = 1 if self._submitted_search_query else 0
        for widget in entry:
            self.playlist_layout.removeWidget(widget)
        for offset, widget in enumerate(entry):
            self.playlist_layout.insertWidget(place + offset, widget)
        self.playlist_host.layout().activate()
        self.playlist_scroll.verticalScrollBar().setValue(0)
        return True

    def _select_playlist_track(self, index):
        """Open the clicked song, then pin its album or row in the playlist."""
        if not 0 <= index < len(self.tracks):
            return
        track = self.tracks[index]
        group_key = self._album_key(track, self._playlist_album_name_ids())
        self._playlist_promoted_group = group_key
        self._playlist_promoted_track = str(track.get('cid') or track.get('path') or '')
        self.select_track(index)
        self.online_limit = max(self.online_limit, 95)
        if self._promote_existing_playlist_widgets(track, group_key):
            return
        self._rebuild_playlist()
        self.playlist_scroll.verticalScrollBar().setValue(0)

    def _open_and_promote_track(self, index, autoplay=False):
        """Used by home cards: keep the selected album first in the song list."""
        if not 0 <= index < len(self.tracks):
            return
        track = self.tracks[index]
        self._playlist_promoted_group = self._album_key(track, self._playlist_album_name_ids())
        self._playlist_promoted_track = str(track.get('cid') or track.get('path') or '')
        self.select_track(index, autoplay=autoplay)
        self._rebuild_playlist()
        self.playlist_scroll.verticalScrollBar().setValue(0)

    @staticmethod
    def _album_track_order(track):
        """Return a stable sortable key from common track-number metadata.

        Handles values such as: 1, 01, 3/12, "Track 4", A1, or missing data.
        Tracks without a usable number are placed after numbered tracks while
        retaining their original library order through the caller's index.
        """
        raw = str(track.get("track", "") or "").strip()
        if not raw:
            return (1, 10**9, raw.casefold())

        # Prefer the first integer because common tags are "3/12".
        m = re.search(r"\d+", raw)
        if m:
            try:
                return (0, int(m.group(0)), raw.casefold())
            except Exception:
                pass

        return (1, 10**9, raw.casefold())

    def _track_visible_in_active_category(self, track):
        category = track.get("category", "")
        favorite = bool(track.get("favorite", False))

        if self.active_category == "__favorites__" and not favorite:
            return False
        if self.active_category == "__uncategorized__" and category:
            return False
        if self.active_category not in (
            "__all__", "__favorites__", "__uncategorized__"
        ):
            if category != self.active_category:
                return False
        return True

    @staticmethod
    def _search_normalize(value):
        return re.sub(r'[^\w]+', '', str(value or ''), flags=re.UNICODE).casefold()

    @staticmethod
    def _music_kind(track, credits):
        """Only use positive evidence; association with an operator != EP."""
        title = str(track.get('title') or '')
        album = str(track.get('album') or '')
        # Metadata v4 corrects the older overly broad inference.
        kind = str(credits.get('kind') or '').casefold()
        if int(credits.get('metadata_version') or 0) >= 4 and kind in ('ep', 'op', 'ed', 'ost', 'bgm', 'theme'):
            return kind
        if re.search(r'(?:^|[\s\[(【（_-])(?:OP|Opening)(?:$|[\s\])】）_-])|片头曲|主题歌\s*[（(]?OP', title, re.I):
            return 'op'
        if re.search(r'(?:^|[\s\[(【（_-])(?:ED|Ending)(?:$|[\s\])】）_-])|片尾曲|主题歌\s*[（(]?ED', title, re.I):
            return 'ed'
        if re.search(r'(?:^|[\s\[(【（_-])OST(?:$|[\s\])】）_-])|原声带|Original\s+Soundtrack', album, re.I):
            return 'ost'
        if re.search(r'(?:^|[\s\[(【（_-])(?:Operator\s+EP|干员EP)(?:$|[\s\])】）_-])', album, re.I):
            return 'ep'
        # Older cached metadata may be incorrect: never trust an old 'ep'.
        return kind if kind in ('op', 'ed', 'ost', 'bgm', 'theme') else 'other'

    def _search_document(self, track):
        cid = str(track.get('cid') or '')
        key = (cid or str(track.get('path') or id(track)))
        fingerprint = (track.get('title'), track.get('artist'), track.get('album'))
        cached = self._search_cache.get(key)
        if cached and cached[0] == fingerprint:
            return cached[1]
        norm = self._search_normalize
        basic = [str(track.get(field, '') or '') for field in ('title', 'artist', 'album')]
        credits = self.prts_cache.get(cid, {}) if track.get('online') else {}
        if not isinstance(credits, dict):
            credits = {}
        rec = self.music_search_index.get(norm(track.get('title')), {}) if track.get('online') else {}
        album_rec = self.music_search_index.get(norm(track.get('album')), {}) if track.get('online') else {}
        if not isinstance(rec, dict): rec = {}
        if not isinstance(album_rec, dict): album_rec = {}
        # Prefer exact-title associations from the bilingual PRTS index.
        # Song names stored as CN/EN lines now both map to the same record.
        title_aliases = rec.get('title_aliases', [])
        if isinstance(title_aliases, list):
            basic[0] += ' ' + ' '.join(str(x) for x in title_aliases)
        character = rec.get('character') or album_rec.get('character') or credits.get('character') or ''
        event = rec.get('event') or album_rec.get('event') or credits.get('event') or ''
        # Curated, title-specific fallback for releases omitted from the PRTS
        # music table. The character table covers operators, not every NPC.
        title_key = norm(track.get('title'))
        album_key = norm(track.get('album'))
        if title_key in ('sanctuaryinside', 'sanctuaryinsideinstrumental') or album_key == 'sanctuaryinside':
            character = '蕾缪安、Lemuen' + ('、' + character if character else '')
        # Wang's official EP is 无名策 (The Nameless Gambit).
        # Exact release/track matching avoids attaching it to unrelated music.
        wang_titles = ('无名策', '無名策', '无名策instrumentalversion',
                       '無名策instrumentalversion', 'thenamelessgambit',
                       'wumingce')
        if title_key in wang_titles or album_key in ('无名策', '無名策', 'thenamelessgambit'):
            character = '望、Wang、二哥' + ('、' + character if character else '')
            # Include CN traditional/simplified and official English title variants.
            basic[0] += ' 无名策 無名策 The Nameless Gambit'
        aliases = self.music_search_index.get('__operator_aliases__', {})
        if not isinstance(aliases, dict): aliases = {}
        char_terms = []
        # Preserve every mentioned operator instead of treating composite names as one.
        for name in re.split(r'[、，,;/；\n]+', str(character)):
            name = name.strip()
            if not name: continue
            char_terms.append(name)
            char_terms.extend(aliases.get(norm(name), []))
            # Common written variant of Lemuen's Chinese name.
            if norm(name) in ('蕾缪安', '雷缪安', 'lemuen'):
                char_terms.extend(('蕾缪安', '雷缪安', 'Lemuen'))
            if norm(name) in ('望', 'wang', '二哥'):
                char_terms.extend(('望', 'Wang', '二哥'))
        stored_kind = self.metadata_db.get(cid).get('kind', '') if cid.isdigit() else ''
        kind = str(stored_kind or self._music_kind(track, credits)).casefold()
        doc = (basic, char_terms, [event], kind)
        self._search_cache[key] = (fingerprint, doc)
        return doc

    def _search_score(self, track, query):
        basic, characters, events, kind = self._search_document(track)
        parts = re.findall(r'[^\s]+', query.casefold())
        norm = self._search_normalize
        type_names = {'ep': 'ep', '干员ep': 'ep', 'operator ep': 'ep',
                      'op': 'op', 'opening': 'op', '片头曲': 'op',
                      'ed': 'ed', 'ending': 'ed', '片尾曲': 'ed',
                      'ost': 'ost', 'soundtrack': 'ost', '原声带': 'ost',
                      'bgm': 'bgm', '背景音乐': 'bgm',
                      'theme': 'theme', '主题曲': 'theme'}
        type_filter = None
        remaining = []
        for part in parts:
            if part in type_names:
                type_filter = type_names[part]
            else:
                remaining.append(part)
        if type_filter is not None and kind != type_filter:
            return -1
        score = 0
        for term in remaining:
            t = norm(term)
            if not t: continue
            values = [(basic[0], 100), (basic[1], 55), (basic[2], 65)]
            values += [(name, 85) for name in characters]
            values += [(event, 65) for event in events]
            # One-character CJK operator names must match an entire alias,
            # rather than a stray character within unrelated metadata.
            single_cjk = len(t) == 1 and '\u3400' <= t <= '\u9fff'
            matches = [weight + (60 if norm(value) == t else 0) +
                       (25 if norm(value).startswith(t) else 0)
                       for value, weight in values
                       if (norm(value) == t if single_cjk else t in norm(value))]
            if not matches:
                return -1
            score += max(matches)
        return score if remaining or type_filter else -1

    def _search_candidates(self, visible, query):
        """Return ALL defensible matches, ranked. First six get a dedicated UI.

        Ranking is deterministic and does not pretend scores are probabilities.
        A unique exact title remains a single confirmed result.
        """
        normalized = self._search_normalize(query)
        scored = [(self._search_score(track, query), index, track)
                  for index, track in visible]
        positive = [(score, index, track) for score, index, track in scored if score >= 0]
        positive.sort(key=lambda entry: (-entry[0], entry[1]))

        if normalized and len(query.split()) <= 5:
            exact = []
            for score, index, track in positive:
                titles = [str(track.get('title') or '')]
                rec = self.music_search_index.get(
                    self._search_normalize(track.get('title')), {}) if track.get('online') else {}
                if isinstance(rec, dict) and isinstance(rec.get('title_aliases'), list):
                    titles.extend(rec['title_aliases'])
                if any(self._search_normalize(title) == normalized for title in titles):
                    exact.append((score, index, track))
            if len(exact) == 1:
                return [(exact[0][1], exact[0][2])]

        # Fuzzy candidates appear BELOW all direct matches, with no arbitrary
        # six-song cut-off. One-letter queries are never fuzzy matched.
        if len(normalized) >= 2:
            direct_ids = {index for _, index, _ in positive}
            tokens = query.casefold().split()
            types = {'ep':'ep', 'op':'op', 'ed':'ed', 'ost':'ost', 'bgm':'bgm',
                     'theme':'theme'}
            kind_filters = [types[token] for token in tokens if token in types]
            query_terms = [token for token in tokens if token not in types]
            for score, index, track in scored:
                if index in direct_ids or not query_terms:
                    continue
                basic, characters, events, kind = self._search_document(track)
                if kind_filters and kind != kind_filters[-1]:
                    continue
                fields = [*basic, *characters, *events]
                ratios = []
                for token in query_terms:
                    needle = self._search_normalize(token)
                    if len(needle) < 2:
                        ratios = []
                        break
                    comparisons = []
                    for field in fields:
                        value = self._search_normalize(field)
                        if value:
                            comparisons.append(SequenceMatcher(None, needle, value).ratio())
                    if not comparisons:
                        ratios = []
                        break
                    ratios.append(max(comparisons))
                if ratios and min(ratios) >= 0.72:
                    positive.append((-100 + int(sum(ratios) * 20), index, track))
            positive.sort(key=lambda item: (-item[0], item[1]))
        return [(index, track) for _, index, track in positive]

    def _submit_search(self):
        """Only Enter/the search icon commits a new query."""
        new_query = self.search_box.text().strip()
        if self._submitted_search_query != new_query:
            self._submitted_search_query = new_query
            self._playlist_promoted_group = ''
            self._playlist_promoted_track = ''
            self.online_limit = 95
            self._rebuild_playlist()
        elif new_query:
            # A repeated Enter deliberately refreshes an unchanged query.
            self._rebuild_playlist()

    def _search_changed(self):
        # Existing callers (date filter, catalogue refresh) may still call this.
        # Text typing is not connected to it; don't commit unsubmitted input.
        self.online_limit = 95
        self._rebuild_playlist()

    def _track_matches_query(self, track, query):
        return self._search_score(track, query) >= 0

    def _rebuild_playlist(self, append=False):
        scroll_y = self.playlist_scroll.verticalScrollBar().value() if hasattr(self, 'playlist_scroll') else 0
        if hasattr(self, 'playlist_scroll'):
            self.playlist_scroll.verticalScrollBar().blockSignals(True)
        if not append:
            self._cover_widgets = {}
            self._playlist_entry_widgets = {}
            self._playlist_rendered_entries = 0
            while self.playlist_layout.count() > 1:
                item = self.playlist_layout.takeAt(0)
                w = item.widget()
                if w is not None:
                    w.deleteLater()
        else:
            # Only remove the previous "show more" button. All existing rows,
            # hover animations and pixmaps remain intact.
            if getattr(self, '_playlist_more_widget', None) is not None:
                self.playlist_layout.removeWidget(self._playlist_more_widget)
                self._playlist_more_widget.deleteLater()
                self._playlist_more_widget = None

        visible = [
            (i, track)
            for i, track in enumerate(self.tracks)
            if self._track_visible_in_active_category(track)
            and (self._month_number(track.get('date')) is None if self._date_unknown_active else
                 (not self._date_slider_active or self._month_number(track.get('date')) == self._date_month_index))
        ]
        query = self._submitted_search_query.casefold()
        if query:
            visible = self._search_candidates(visible, query)
        remaining = 0

        # Group by canonical album CID even when a search query is active.
        # This fixes single-album searches displaying every song as a separate
        # row, while an old cache with no CID can still join unambiguous names.
        album_name_ids = self._playlist_album_name_ids()
        resolved_key = lambda track: self._album_key(track, album_name_ids)
        album_members = {}
        for i, track in visible:
            key = resolved_key(track)
            if key:
                album_members.setdefault(key, []).append((i, track))

        grouped_keys = {key for key, members in album_members.items()
                        if len(members) >= 2}

        # A direct user selection pins the album (or albumless track) first.
        # Do not change the underlying library order or the search scores.
        priority_group = getattr(self, '_playlist_promoted_group', '')
        priority_track = getattr(self, '_playlist_promoted_track', '')
        if priority_group and any(resolved_key(t) == priority_group for _, t in visible):
            visible.sort(key=lambda pair: 0 if resolved_key(pair[1]) == priority_group else 1)
        elif priority_track:
            visible.sort(key=lambda pair: 0 if str(pair[1].get('cid') or pair[1].get('path') or '') == priority_track else 1)

        rendered_album_keys = set()
        shown = 0
        rendered = 0
        offset = self._playlist_rendered_entries if append else 0
        total_entries = 0
        # Count actual displayed entries (albums are one entry when grouped).
        for index, track in visible:
            key = resolved_key(track)
            if key in grouped_keys:
                if key in rendered_album_keys:
                    continue
                rendered_album_keys.add(key)
            total_entries += 1
        rendered_album_keys.clear()
        self._playlist_total_entries = total_entries

        for i, track in visible:
            album_key = resolved_key(track)
            if album_key in rendered_album_keys:
                continue
            if album_key in grouped_keys:
                rendered_album_keys.add(album_key)
            entry_number = rendered
            rendered += 1
            if entry_number < offset:
                continue
            if self.source_kind == "online" and entry_number >= self.online_limit:
                remaining += 1
                continue
            if query and entry_number in (0, 6):
                heading = QLabel(TXT('最相关结果 · 同专辑已合并' if entry_number == 0 else '其他可能匹配',
                                     'Top results · grouped by album' if entry_number == 0 else 'Other possible matches'))
                heading.setStyleSheet('font-size:12px; font-weight:700; color:#74859e; padding:11px 9px 4px;')
                self.playlist_layout.insertWidget(self.playlist_layout.count() - 1, heading)

            if album_key in grouped_keys:
                members = list(album_members[album_key])
                members.sort(
                    key=lambda pair: (
                        self._album_track_order(pair[1]),
                        pair[0],
                    )
                )

                # "First song" means the first song after album-track sorting.
                first_index, first_track = members[0]
                self._ensure_cover(first_track)
                album_name = next((str(item.get('album') or '').strip()
                                   for _, item in members if str(item.get('album') or '').strip()),
                                  TXT('未命名专辑', 'Untitled Album'))

                header = MusicAlbumHeader(
                    album_name,
                    [member_track for _, member_track in members],
                    self._pixmap_for_track(first_track, 80),
                )
                header.set_expanded(album_key in self.album_expanded)
                if first_track.get("online"):
                    self._cover_widgets.setdefault(first_track["cid"], []).append((header.cover_label, 80, 12))
                self.playlist_layout.insertWidget(
                    self.playlist_layout.count() - 1,
                    header
                )
                body = QWidget()
                body.setMaximumHeight(0)
                body_layout = QVBoxLayout(body)
                body_layout.setContentsMargins(9, 0, 0, 0)
                body_layout.setSpacing(2)
                body.setVisible(False)
                self.playlist_layout.insertWidget(self.playlist_layout.count() - 1, body)
                self._playlist_entry_widgets['group:' + album_key] = (header, body)
                def toggle_group(_checked=False, key=album_key, widget=body, title=header, group=members):
                    expanded = key not in self.album_expanded
                    if expanded:
                        self.album_expanded.add(key)
                        if widget.layout().count() == 0:
                            for member_index, member_track in group:
                                self._ensure_cover(member_track)
                                row = MusicTrackRow(member_index, member_track, self._pixmap_for_track(member_track, 64))
                                row.clicked.connect(self._select_playlist_track)
                                row.favoriteToggled.connect(self._set_track_favorite)
                                row.categoryRequested.connect(self._set_track_category_dialog)
                                widget.layout().addWidget(row)
                                if ACTIVE_THEME == "day":
                                    for visual in (row, *row.findChildren(QWidget)):
                                        recolor_widget(visual)
                                if member_track.get("online"):
                                    self._cover_widgets.setdefault(member_track["cid"], []).append((row.cover_label, 64, 12))
                        widget.setVisible(True)
                        widget.setMaximumHeight(16777215)
                        target_height = widget.layout().sizeHint().height()
                        widget.setMaximumHeight(0)
                    else:
                        self.album_expanded.discard(key)
                        target_height = 0
                    title.set_expanded(expanded)
                    animation = QPropertyAnimation(widget, b"maximumHeight", widget)
                    animation.setDuration(220)
                    animation.setEasingCurve(QEasingCurve.OutCubic)
                    animation.setStartValue(widget.height())
                    animation.setEndValue(target_height)
                    if not expanded:
                        animation.finished.connect(lambda: widget.setVisible(False))
                    widget._height_animation = animation
                    animation.start()
                header.toggled.connect(toggle_group)
                if album_key == priority_group and album_key in grouped_keys:
                    # Expand the song's album automatically when promoted.
                    self.album_expanded.add(album_key)
                if album_key in self.album_expanded:
                    # Materialize the expanded rows without accidentally
                    # collapsing a previously opened folder.
                    self.album_expanded.discard(album_key)
                    toggle_group()
                shown += len(members)
                continue

            # Albumless songs and albums represented by only one visible track
            # remain normal standalone rows.
            self._ensure_cover(track)
            row = MusicTrackRow(
                i,
                track,
                self._pixmap_for_track(track, 64)
            )
            row.clicked.connect(self._select_playlist_track)
            row.favoriteToggled.connect(self._set_track_favorite)
            row.categoryRequested.connect(self._set_track_category_dialog)
            if track.get("online"):
                self._cover_widgets.setdefault(track["cid"], []).append((row.cover_label, 64, 12))
            self.playlist_layout.insertWidget(
                self.playlist_layout.count() - 1,
                row
            )
            song_key = str(track.get('cid') or track.get('path') or '')
            self._playlist_entry_widgets['song:' + song_key] = (row,)
            shown += 1

        self._playlist_rendered_entries = min(self.online_limit, total_entries) if self.source_kind == 'online' else total_entries
        if shown == 0 and total_entries == 0:
            empty = QLabel(
                TXT(
                    "这个分类里还没有歌曲",
                    "No tracks in this category"
                )
            )
            empty.setAlignment(Qt.AlignCenter)
            empty.setStyleSheet(
                "color:#606060; padding:24px 4px; border:0;"
            )
            self.playlist_layout.insertWidget(
                self.playlist_layout.count() - 1,
                empty
            )
        self._playlist_more_widget = None
        if remaining > 0:
            more = FloatingButton(TXT(f"显示更多 · 剩余 {remaining} 项", f"Show more · {remaining} more"))
            more.clicked.connect(self._show_more_online)
            self.playlist_layout.insertWidget(self.playlist_layout.count() - 1, more)
            self._playlist_more_widget = more
        if ACTIVE_THEME == "day":
            # Recolor only newly appended widgets, not the complete history.
            if append:
                for pos in range(self.playlist_layout.count()):
                    w = self.playlist_layout.itemAt(pos).widget()
                    if w is not None and pos >= max(0, self.playlist_layout.count() - (shown * 2 + 4)):
                        recolor_widget(w)
            else:
                for widget in self.playlist_host.findChildren(QWidget):
                    recolor_widget(widget)
        # Preserve the viewport as rows are appended. Never queue a delayed
        # scroll update: rapid wheel events could race with an older rebuild.
        bar = self.playlist_scroll.verticalScrollBar()
        self.playlist_host.layout().activate()
        bar.setValue(min(scroll_y, bar.maximum()))
        bar.blockSignals(False)
        self.to_top_btn.setVisible(bar.value() > 250)

    def _show_more_online(self):
        self._more_scheduled = False
        self.online_limit += 75
        self._rebuild_playlist(append=True)

    def _placeholder_cover(self):
        pix = QPixmap(160, 160)
        pix.fill(QColor("#e8ecf2" if ACTIVE_THEME == "day" else "#151515"))
        p = QPainter(pix)
        p.setPen(QColor("#708099" if ACTIVE_THEME == "day" else "#555555"))
        f = QFont()
        f.setPointSize(28)
        f.setBold(True)
        p.setFont(f)
        p.drawText(pix.rect(), Qt.AlignCenter, "♪")
        p.end()
        return pix

    def _pixmap_for_track(self, track, size=160):
        data = track.get('cover_bytes')
        key = (str(track.get('cid') or track.get('path') or id(track)), size)
        cache = self._cover_pixmap_cache
        cached = cache.get(key)
        if cached is not None:
            return cached
        pix = QPixmap()
        if data and pix.loadFromData(data):
            pix = pix.scaled(size, size, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)
        else:
            pix = self._placeholder_cover().scaled(size, size, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)
            # Never cache placeholders: a background cover fetch must replace them.
            return pix
        if len(cache) >= self._cover_pixmap_cache_max:
            # Bounded memory; insertion order gives approximate FIFO eviction.
            for stale_key in list(cache)[:100]:
                cache.pop(stale_key, None)
        cache[key] = pix
        return pix

    def _ensure_cover(self, track):
        if not track.get("online") or track.get("cover_bytes") or not track.get("cover_url"):
            return
        cid = track["cid"]
        cover_path = ARTWORK_DIR / (cid + ".img")
        if cover_path.exists():
            track["cover_bytes"] = cover_path.read_bytes()
        elif cid not in self._cover_pending:
            self._cover_pending.add(cid)
            self._submit("cover:" + cid, siren.fetch_bytes, track["cover_url"], 5 * 1024 * 1024)

    def _maybe_load_more(self, value):
        self.to_top_btn.setVisible(value > 250)
        if self.source_kind != "online" or self._more_scheduled:
            return
        scrollbar = self.playlist_scroll.verticalScrollBar()
        if scrollbar.maximum() > 0 and value >= scrollbar.maximum() - 180 and self.online_limit < self._playlist_total_entries:
            self._more_scheduled = True
            QTimer.singleShot(100, self._show_more_online)


    def _sync_hero_favorite(self):
        if 0 <= self.current_index < len(self.tracks):
            favorite = bool(self.tracks[self.current_index].get("favorite", False))
        else:
            favorite = False
        self.hero_favorite_btn.setVisible(0 <= self.current_index < len(self.tracks))
        self.hero_favorite_btn.blockSignals(True)
        self.hero_favorite_btn.setChecked(favorite)
        self.hero_favorite_btn.update()
        self.hero_favorite_btn.blockSignals(False)

    def _hero_favorite_toggled(self, checked):
        if 0 <= self.current_index < len(self.tracks):
            self._set_track_favorite(self.current_index, bool(checked))
            self._sync_hero_favorite()

    def _sync_lyric_language_combo(self, track):
        combo = self.lyric_language_combo
        options = track.get("lyric_languages", {}) if track else {}
        previous = combo.blockSignals(True)
        try:
            combo.clear()
            combo.setToolTip(TXT("歌词语言", "Lyric language"))
            if show_language_selector(options) or (track and track.get("online") and options):
                english = APP_SETTINGS["language"] == "en"
                for code in sorted(options, key=lambda c: ("@auto" in c,c)):
                    label = TXT("原始歌词", "Original lyrics") if code == "original" else language_name(code.replace("@auto", ""), english)
                    if "@auto" in code: label += TXT(" · 自动翻译", " · Automatic translation")
                    combo.addItem(label, code)
                combo.setCurrentIndex(combo.findData(track.get("lyric_language")))
                combo.show()
            else:
                combo.hide()
        finally:
            combo.blockSignals(previous)

    def _lyric_language_changed(self, index):
        if index < 0 or not 0 <= self.current_index < len(self.tracks):
            return
        track = self.tracks[self.current_index]
        code = self.lyric_language_combo.itemData(index)
        options = track.get("lyric_languages", {})
        if code not in options:
            return
        track["lyric_language"] = code
        track["lyrics"] = self.current_lyrics = options[code]
        self.current_lyric_index = lyric_index(self.current_lyrics, self.player.position())
        self._update_lyric_roller(self.current_lyric_index)

    def select_track(self, index, autoplay=True):
        if index < 0 or index >= len(self.tracks):
            return
        self._save_recent_position(force=True)
        self._recent_active_key = ''
        self._resume_requested = None
        self._selection_token += 1
        self._pending_save = False
        self._pending_metadata_save = None
        self.current_index = index
        track = self.tracks[index]
        msr_local = ('Monster Siren' in str(track.get('path', '')) or
                     'Monster Siren' in self._track_key(track.get('path', '')) or
                     '塞壬唱片' in str(track.get('artist', '')))
        artist_parts = [part.strip() for part in re.split(r'[,，、]', track.get('artist') or '')
                        if part.strip() and part.strip().casefold() not in
                        ('塞壬唱片-msr', '塞壬唱片', 'monster siren records')]
        track['artist'] = ', '.join(artist_parts)
        if track.get('online') or msr_local:
            self._request_credits(track)
        self.current_lyrics = track.get("lyrics", [])
        self.current_lyric_index = -1
        self._sync_lyric_language_combo(track)
        if track.get('online'):
            self._request_official_lyrics(track)
            self.current_lyrics = track.get('lyrics', [])
        self.player.stop()
        self.player.setSource(QUrl())
        self._audio_after_lyrics = None
        self._request_translation(track)
        if track.get("online") and autoplay:
            if str(track['cid']) in self._lyric_pending:
                self._audio_after_lyrics=self._selection_token
                self.play_btn.setEnabled(False)
                self.scan_status.setText(TXT('正在获取歌词…','Fetching lyrics…'))
                QTimer.singleShot(3000,lambda token=self._selection_token:self._audio_lyrics_timeout(token))
            else:
                self._start_selected_audio(track)
        elif not track.get("online"):
            self.play_btn.setEnabled(True)
            self.player.setSource(QUrl.fromLocalFile(str(track["path"])))

        self.detail_values["Title"].setText(track["title"] or "—")
        self.detail_values["Artist"].setText(track["artist"] or "—")
        self.detail_values["Album"].setText(track["album"] or "—")
        self.detail_values["Track"].setText(track["track"] or "—")
        self.detail_values["Year"].setText(track["year"] or "—")
        self.detail_values["Cover"].setText(track["cover_desc"] or "—")

        self.hero_cover.setPixmap(_rounded_cover(self._pixmap_for_track(track, 112), 112, 17))
        self.hero_title.setText(track["title"])
        self.hero_artist.setText(track["artist"])
        self._sync_hero_favorite()
        self.total_time.setText(_format_ms(track["duration_ms"]))
        self.progress.setValue(0)
        self.current_time.setText("0:00")
        self._update_lyric_roller(-1)
        self._show_track_details(track)
        if track.get('online') and track.get('album_cid') and not track.get('intro'):
            album_cid = str(track['album_cid'])
            if album_cid not in self._album_preview_pending and album_cid not in self._album_preview_done:
                self._album_preview_pending.add(album_cid)
                self._submit('album_preview:' + album_cid, siren.album_detail, album_cid)
        self.save_online_btn.setVisible(bool(track.get("online")))
        if autoplay and not track.get("online"):
            self.player.play()

    def _toggle_play(self):
        if self.current_index < 0 and self.tracks:
            self.select_track(0)
        if self.current_index < 0:
            return
        if self.tracks[self.current_index].get("online") and not self.player.source().isValid():
            self.select_track(self.current_index)
            return
        if self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self.player.pause()
        else:
            self.player.play()

    def _play_state_changed(self, state):
        self.play_btn.setText("Ⅱ" if state == QMediaPlayer.PlaybackState.PlayingState else "▶")
        if state == QMediaPlayer.PlaybackState.PlayingState:
            self._record_recent_play()
        else:
            self._save_recent_position(force=True)

    def _playback_mode_label(self):
        labels = {
            "sequence": TXT("顺序播放", "Sequential playback"),
            "random": TXT("随机播放", "Shuffle"),
            "repeat_one": TXT("单曲循环", "Repeat one"),
        }
        return labels.get(self.playback_mode, labels["sequence"])

    def _sync_playback_mode_button(self):
        # Icon-only UI. The name appears only after hovering for one second.
        icons = {
            "sequence": "⇥",
            "random": "⤨",
            "repeat_one": "↻¹",
        }
        self.play_mode_btn.setText(icons.get(self.playback_mode, "⇥"))
        self.play_mode_btn.setDelayedToolTip(self._playback_mode_label())
        self.play_mode_btn.setAccessibleName(self._playback_mode_label())

    def _cycle_playback_mode(self):
        try:
            i = self.playback_modes.index(self.playback_mode)
        except ValueError:
            i = 0
        self.playback_mode = self.playback_modes[(i + 1) % len(self.playback_modes)]
        self.settings_store.setValue("playback_mode", self.playback_mode)
        self._sync_playback_mode_button()

    def _random_track_index(self):
        if not self.tracks:
            return -1
        if len(self.tracks) == 1:
            return 0
        choices = [i for i in range(len(self.tracks)) if i != self.current_index]
        return random.choice(choices)

    def _advance_after_end(self):
        if not self.tracks or self.current_index < 0:
            return

        if self.playback_mode == "repeat_one":
            # Reuse the same loaded source and restart from the beginning.
            self.player.setPosition(0)
            self.player.play()
            return

        if self.playback_mode == "random":
            nxt = self._random_track_index()
        else:
            nxt = (self.current_index + 1) % len(self.tracks)

        if nxt >= 0:
            self.select_track(nxt)

    def _next(self):
        if not self.tracks:
            return
        if self.playback_mode == "random":
            nxt = self._random_track_index()
        else:
            nxt = (self.current_index + 1) % len(self.tracks)
        if nxt >= 0:
            self.select_track(nxt)

    def _previous(self):
        if not self.tracks:
            return
        # Previous remains deterministic so the user can manually go back even
        # while random playback is enabled.
        prev = (self.current_index - 1) % len(self.tracks)
        self.select_track(prev)

    def _media_status_changed(self, status):
        if status == QMediaPlayer.MediaStatus.EndOfMedia:
            self._advance_after_end()

    def _duration_changed(self, duration):
        self.total_time.setText(_format_ms(duration))
        # Resume only after the media source has loaded its real duration.
        request = self._resume_requested
        if request and duration > 0 and 0 <= self.current_index < len(self.tracks):
            track = self.tracks[self.current_index]
            if request[0] == self._recent_key(track):
                seek_to = max(0, min(int(request[1]), max(0, int(duration) - 3000)))
                self._resume_requested = None
                if seek_to > 0:
                    self.player.setPosition(seek_to)

    def _position_changed(self, pos):
        if not self._seeking:
            duration = self.player.duration()
            if duration > 0:
                self.progress.setValue(int(pos * 1000 / duration))
        self.current_time.setText(_format_ms(pos))
        self._save_recent_position()

        idx = lyric_index(self.current_lyrics, pos)
        if idx != self.current_lyric_index:
            self.current_lyric_index = idx
            self._update_lyric_roller(idx)

    def _seek_started(self):
        self._seeking = True

    def _seek_finished(self):
        self._seeking = False
        duration = self.player.duration()
        if duration > 0:
            self.player.setPosition(int(duration * self.progress.value() / 1000))

    @staticmethod
    def _lyric_slot_text(slot):
        """Return one display string for a bilingual/multilingual lyric slot."""
        if not slot:
            return ""
        if isinstance(slot, str):
            return slot
        return "\n".join(str(line) for line in slot if str(line).strip())

    def _lyric_slot_lines(self, slot):
        if not slot:
            return []
        if isinstance(slot, str):
            return [slot]
        return [str(line) for line in slot if str(line).strip()]

    def _update_lyric_roller(self, current):
        if not self.current_lyrics:
            status = ''
            if 0 <= self.current_index < len(self.tracks):
                current_track = self.tracks[self.current_index]
                if current_track.get('online'):
                    status = self._lyric_state.get(str(current_track.get('cid') or ''), '')
            if status == 'loading':
                message = TXT('正在获取官方歌词…', 'Loading official lyrics…')
            elif status == 'absent':
                message = TXT('官方未提供歌词（可能为纯音乐／伴奏）',
                              'No official lyrics available (possibly instrumental)')
            elif status == 'failed':
                message = TXT('歌词加载失败，请重新选择歌曲重试',
                              'Lyrics request failed; reselect to retry')
            else:
                message = TXT('暂无歌词', 'No lyrics available')
            slot_lines = [[], [], [], [message], [], [], []]
        else:
            slot_lines = []
            for offset in range(-3, 4):
                idx = current + offset
                if current < 0:
                    # Initial state: put the very first lyric in the center slot.
                    # Previous-lyric slots above it remain empty, while upcoming
                    # lyrics can already appear below.
                    idx = offset if offset >= 0 else -1
                if 0 <= idx < len(self.current_lyrics):
                    slot_lines.append(self._lyric_slot_lines(self.current_lyrics[idx][1]))
                else:
                    slot_lines.append([])

        self.lyric_roller.set_lyrics(self.current_lyrics, current, slot_lines[3])
        current_text = "\n".join(slot_lines[3])
        self.desktop_lyrics.set_lyric(current_text)


    def _toggle_desktop_lyrics(self, enabled):
        if enabled:
            self.desktop_lyrics.show()
            self.desktop_lyrics.raise_()
            self.desktop_lyrics._reposition()
        else:
            if self.desktop_lyrics.editing:
                self._toggle_position_editing()
            self.desktop_lyrics.hide()

    def _save_lyrics_position(self, x, y):
        self.settings_store.setValue("desktop_lyrics_position", {"x": x, "y": y})

    def _toggle_position_editing(self):
        enabled = not self.desktop_lyrics.editing
        self.desktop_lyrics.set_position_editing(enabled)
        self.position_btn.setText(TXT("保存歌词位置", "Save Lyric Position") if enabled
                                  else TXT("拖动歌词位置", "Move Lyric Position"))
        if not enabled and not self.desktop_btn.isChecked():
            self.desktop_lyrics.hide()

    def _reset_lyrics_position(self):
        self.desktop_lyrics.reset_position()
        self.settings_store.setValue("desktop_lyrics_position", None)

    def _toggle_settings(self, enabled):
        # Return to the page the user came from instead of always jumping to the
        # player. This keeps Home and Playground navigation consistent.
        if enabled:
            current = self.main_stack.currentIndex()
            if current != 1:
                self._page_before_settings = current
            self.main_stack.setCurrentIndex(1)
        else:
            target = getattr(self, '_page_before_settings', 2)
            if target == 1 or target < 0 or target >= self.main_stack.count():
                target = 2
            self.main_stack.setCurrentIndex(target)
        self.settings_btn.setText(
            TXT("返回", "Back") if enabled else TXT("音乐设置", "Music Settings")
        )

    def _open_music_folder(self):
        self.library_dir.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.library_dir.resolve())))

    def _open_preference_folder(self):
        PREFERENCE_DIR.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(PREFERENCE_DIR.resolve())))

    def _set_text_color_controls(self, color):
        if not color.isValid():
            return
        widgets = (self.rgb_r, self.rgb_g, self.rgb_b)
        for widget in widgets:
            widget.blockSignals(True)
        self.text_color_edit.blockSignals(True)
        self.rgb_r.setValue(color.red())
        self.rgb_g.setValue(color.green())
        self.rgb_b.setValue(color.blue())
        self.text_color_edit.setText(color.name())
        self.text_color_edit.blockSignals(False)
        for widget in widgets:
            widget.blockSignals(False)

    def _rgb_changed(self, *args):
        color = QColor(self.rgb_r.value(), self.rgb_g.value(), self.rgb_b.value())
        self.text_color_edit.blockSignals(True)
        self.text_color_edit.setText(color.name())
        self.text_color_edit.blockSignals(False)
        self._customization_changed()

    def _hex_color_changed(self):
        color = QColor(self.text_color_edit.text())
        if not color.isValid():
            color = QColor("#ffffff")
        self._set_text_color_controls(color)
        self._customization_changed()

    def _pick_color(self, initial, chinese_title, english_title):
        if not initial.isValid():
            initial = QColor("#ffffff")
        dialog = QColorDialog(initial, self)
        dialog.setOption(QColorDialog.DontUseNativeDialog, True)
        dialog.setWindowTitle(TXT(chinese_title, english_title))
        light = ACTIVE_THEME == "day"
        background = "#f3f5f8" if light else "#15171c"
        field = "#ffffff" if light else "#22252d"
        foreground = "#253147" if light else "#edf0f7"
        border = "#b8c4d4" if light else "#515b6c"
        hover = "#e5ebf5" if light else "#343d4d"
        palette = dialog.palette()
        palette.setColor(QPalette.Window, QColor(background))
        palette.setColor(QPalette.WindowText, QColor(foreground))
        palette.setColor(QPalette.Text, QColor(foreground))
        palette.setColor(QPalette.Base, QColor(field))
        palette.setColor(QPalette.Button, QColor(field))
        palette.setColor(QPalette.ButtonText, QColor(foreground))
        dialog.setPalette(palette)
        dialog.setStyleSheet(f"""
            QColorDialog {{ background:{background}; color:{foreground}; }}
            QColorDialog QLabel {{ color:{foreground}; background:transparent; }}
            QColorDialog QLineEdit, QColorDialog QSpinBox {{
                color:{foreground}; background:{field}; border:1px solid {border};
                border-radius:7px; padding:5px 8px;
            }}
            QColorDialog QPushButton {{
                color:{foreground}; background:{field}; border:1px solid {border};
                border-radius:9px; padding:7px 12px;
            }}
            QColorDialog QPushButton:hover {{ background:{hover}; border-color:{foreground}; }}
        """)
        # Replace the tiny platform arrows while retaining editing, scrolling,
        # and press-and-hold stepping in the dialog's own numeric fields.
        for spin in dialog.findChildren(QSpinBox):
            spin.setButtonSymbols(QAbstractSpinBox.NoButtons)
            spin.setMinimumWidth(91)
            spin.setStyleSheet("QSpinBox { padding-right: 29px; }")
            spin._velia_arrows = DialogSpinControls(spin)
        if APP_SETTINGS["language"] == "zh":
            translations = {
                "Basic colors": "基础颜色", "Custom colors": "自定义颜色",
                "Hue:": "色相：", "Sat:": "饱和度：", "Val:": "亮度：",
                "Red:": "红色：", "Green:": "绿色：", "Blue:": "蓝色：",
                "Alpha channel:": "透明度：", "HTML:": "十六进制：",
                "Pick Screen Color": "从屏幕取色", "Add to Custom Colors": "加入自定义颜色",
                "OK": "确定", "Cancel": "取消",
            }
            for widget in [*dialog.findChildren(QLabel), *dialog.findChildren(QPushButton)]:
                key = widget.text().replace("&", "").strip()
                if key in translations:
                    widget.setText(translations[key])
        return dialog.selectedColor() if dialog.exec() == QDialog.Accepted else QColor()

    def _choose_text_color(self):
        initial = QColor(self.text_color_edit.text())
        color = self._pick_color(initial, "选择歌词颜色", "Select Lyric Color")
        if color.isValid():
            self._set_text_color_controls(color)
            self._customization_changed()

    def _choose_bg_color(self):
        initial = QColor(self.bg_color_edit.text())
        color = self._pick_color(initial if initial.isValid() else QColor("#000000"),
                                 "选择歌词背景颜色", "Select Lyric Background Color")
        if color.isValid():
            self.bg_color_edit.setText(color.name())
            self._customization_changed()

    def _load_customization(self):
        family = self.settings_store.value("font_family", QApplication.font().family())
        size = int(self.settings_store.value("font_size", 30))
        weight = int(self.settings_store.value("font_weight", 700))
        text_color = str(self.settings_store.value("text_color", "#ffffff"))
        rainbow = str(self.settings_store.value("rainbow", "false")).lower() == "true"
        bg_enabled = str(self.settings_store.value("background_enabled", "false")).lower() == "true"
        bg_color = str(self.settings_store.value("background_color", "#000000"))

        self.font_combo.setCurrentFont(QFont(family))
        self.font_size_spin.setValue(size)
        idx = self.weight_combo.findData(weight)
        self.weight_combo.setCurrentIndex(max(0, idx))
        self._set_text_color_controls(QColor(text_color))
        self.rainbow_check.setChecked(rainbow)
        self.bg_enable.setChecked(bg_enabled)
        self.bg_color_edit.setText(bg_color)
        self._customization_changed()

    def _customization_changed(self, *args):
        color = QColor(self.text_color_edit.text())
        text_color = color.name() if color.isValid() else "#ffffff"
        bg = QColor(self.bg_color_edit.text())
        bg_color = bg.name() if bg.isValid() else "#000000"

        settings = {
            "font_family": self.font_combo.currentFont().family(),
            "font_size": self.font_size_spin.value(),
            "font_weight": int(self.weight_combo.currentData() or 400),
            "text_color": text_color,
            "rainbow": self.rainbow_check.isChecked(),
            "background_enabled": self.bg_enable.isChecked(),
            "background_color": bg_color,
        }

        self.settings_store.setValue("font_family", settings["font_family"])
        self.settings_store.setValue("font_size", settings["font_size"])
        self.settings_store.setValue("font_weight", settings["font_weight"])
        self.settings_store.setValue("text_color", settings["text_color"])
        self.settings_store.setValue("rainbow", settings["rainbow"])
        self.settings_store.setValue("background_enabled", settings["background_enabled"])
        self.settings_store.setValue("background_color", settings["background_color"])
        self.desktop_lyrics.apply_settings(settings)

STYLE = """
* { outline: none; }
QMainWindow, QWidget#root { background: #070707; }
QWidget {
    color: #d9d9d9;
    background: transparent;
    font-family: "Segoe UI", "Microsoft YaHei UI", Arial, sans-serif;
    font-size: 13px;
}
QLabel#pageTitle { color: #f1f1f1; font-size: 29px; font-weight: 650; }
QPushButton#chipButton, QPushButton {
    color: #b7b7bb;
    background: #141416;
    border: 1px solid #303033;
    border-radius: 13px;
    min-height: 28px;
    padding: 3px 12px;
}
QPushButton:hover, QPushButton#chipButton:hover {
    color: #f9f9fd;
    background: #222329;
    border-color: #737887;
}
QPushButton:pressed, QPushButton#chipButton:pressed {
    background: #303139;
    border-color: #a0a5b4;
}
QPushButton:checked, QPushButton#chipButton:checked {
    background: #28292f;
    color: #f2f2f4;
    border-color: #777b87;
}
QPushButton:disabled { color: #555; background: #111; border-color: #262626; }
QComboBox, QSpinBox, QLineEdit, QListWidget {
    color: #e1e1e4;
    background: #141416;
    border: 1px solid #303035;
    border-radius: 11px;
    padding: 5px 9px;
    selection-background-color: #424550;
}
QSpinBox { padding-right: 34px; }
QComboBox:hover, QSpinBox:hover, QLineEdit:hover { border-color: #656976; }
QComboBox::drop-down { border: none; width: 28px; }
QComboBox::down-arrow { image: none; width: 0px; height: 0px; }
QComboBox QAbstractItemView { background: #171719; color: #eee; selection-background-color: #40434d; }
QCheckBox { spacing: 9px; color: #d9d9d9; }
QCheckBox::indicator { width: 21px; height: 21px; border: 0; background: transparent; }
QScrollArea { border: none; background: transparent; }
QScrollBar:vertical { background: transparent; width: 8px; margin: 3px 0; }
QScrollBar::handle:vertical { background: #34353a; border-radius: 4px; min-height: 30px; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
QSlider::groove:horizontal { background: #303034; height: 5px; border-radius: 3px; }
QSlider::sub-page:horizontal { background: #a9abb5; border-radius: 3px; }
QSlider::handle:horizontal { background: #e7e8ef; width: 15px; height: 15px; margin: -5px 0; border-radius: 7px; }
QSlider::handle:horizontal:hover { background: #fff; }
QDialog, QMessageBox, QInputDialog {
    background: #0d0d0d;
    color: #e1e1e4;
}
QDialog QLabel, QMessageBox QLabel, QInputDialog QLabel { color: #d9d9d9; }
QMenu {
    background: #141416;
    color: #e1e1e4;
    border: 1px solid #303035;
    border-radius: 9px;
    padding: 5px;
}
QMenu::item { padding: 7px 18px; border-radius: 5px; }
QMenu::item:selected { background: #424550; }
QToolTip { color: #eee; background: #1b1b1f; border: 1px solid #444; border-radius: 7px; padding: 5px; }
"""


class MusicWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        language = LocalPreferences(SETTINGS_FILE).value("language", "zh")
        self.setWindowTitle("Velia Music Player" if language == "en" else "Velia音乐播放器")
        self.resize(1380, 850)
        self.setMinimumSize(1070, 710)
        self.page = MusicPage(self)
        self.page.setObjectName("root")
        self.setCentralWidget(self.page)

    def closeEvent(self, event):
        self.page._save_recent_position(force=True)
        self.page.desktop_lyrics.close()
        self.page.player.stop()
        self.page.player.setSource(QUrl())
        self.page.executor.shutdown(wait=False, cancel_futures=True)
        self.page.media_executor.shutdown(wait=False, cancel_futures=True)
        self.page.metadata_executor.shutdown(wait=False, cancel_futures=True)
        self.page.lyric_executor.shutdown(wait=False,cancel_futures=True)
        self.page.translation_executor.shutdown(wait=False,cancel_futures=True)
        # No pending workers use the SQLite connection; close it on the GUI
        # thread so Windows can safely release the file lock on exit.
        self.page.metadata_db.close()
        def clean_after_network():
            self.page.executor.shutdown(wait=True)
            self.page.media_executor.shutdown(wait=True)
            self.page.metadata_executor.shutdown(wait=True)
            shutil.rmtree(CACHE_DIR, ignore_errors=True)
        threading.Thread(target=clean_after_network, name="velia-cache-cleanup", daemon=False).start()
        super().closeEvent(event)


def main():
    app = QApplication(sys.argv)
    app.setApplicationName("Velia Music Player")
    app.setStyle("Fusion")
    app.setStyleSheet(STYLE)
    window = MusicWindow()
    hints = app.styleHints()
    if hasattr(hints, "colorSchemeChanged"):
        hints.colorSchemeChanged.connect(window.page._system_theme_changed)
    window.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
