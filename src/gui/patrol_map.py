"""Interactive atlas. Screen transforms always pass through the original map projection."""

import math

from PIL.ImageQt import ImageQt
from PySide6.QtCore import QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QPainter, QPen, QPixmap, QPolygonF
from PySide6.QtWidgets import QApplication, QSizePolicy, QWidget

from src.data.map_images import request_map
from src.patrol.progress import CURRENT, DONE, INK, PENDING, PLAYER, SHINY, SIGHTING, terrain
from src.patrol.store import departures


class PatrolMap(QWidget):
    add_point = Signal(float, float)
    select_point = Signal(int)
    select_start = Signal(int)

    def __init__(self):
        super().__init__()
        self.setMinimumSize(230, 340)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.area = self.plan = self.progress = None
        self.selected = -1
        self.editable = False
        self.zoom = 1.
        self.center = QPointF()
        self._press = None
        self._drag = False
        self._color_map = self._loading = None
        self._poll = QTimer(self)
        self._poll.setInterval(150)
        self._poll.timeout.connect(self._check_map)
        self.setMouseTracking(True)

    def set_area(self, area):
        if self.area == area:
            return
        self.area = area
        self._poll.stop()
        self._color_map = self._loading = None
        self.base = QPixmap.fromImage(ImageQt(terrain(area)))
        self.fit(False)
        if self.isVisible():
            self.request_color()

    def showEvent(self, event):
        super().showEvent(event)
        self.request_color()

    def request_color(self):
        if self.area and self._color_map is None and self._loading is None:
            self._loading = request_map(self.area)
            self._poll.start()

    def _check_map(self):
        if self._loading is None or not self._loading.done():
            return
        self._poll.stop()
        self._color_map = self._loading.result()
        self._loading = None
        if self._color_map is not None:
            self.base = QPixmap.fromImage(ImageQt(self._color_map))
            self.update()

    def scale(self):
        assert self.area is not None
        p = self.area.projection
        return self.zoom * min(self.width()/p.width, self.height()/p.height)

    def to_screen(self, xz):
        assert self.area is not None
        pixel = QPointF(*self.area.projection.world_to_pixel(*xz))
        return QPointF(self.width()/2, self.height()/2) + (pixel - self.center) * self.scale()

    def native(self, pos):
        return self.center + (pos - QPointF(self.width()/2, self.height()/2)) / self.scale()

    def fit(self, route=True):
        if not self.area:
            return
        p = self.area.projection
        self.zoom = 1.
        self.center = QPointF(p.width/2, p.height/2)
        if route and self.plan:
            points = list(self.plan.path)
            if self.progress:
                points.extend(d.xz for d in self.progress.discoveries)
                if self.progress.position:
                    points.append(self.progress.position)
            xs, ys = zip(*(p.world_to_pixel(*pt) for pt in points), strict=True)
            self.center = QPointF((min(xs)+max(xs))/2, (min(ys)+max(ys))/2)
            self.zoom = min(120., (self.width()-60) / max(max(xs)-min(xs), p.scale*90) / self.scale(),
                            (self.height()-60) / max(max(ys)-min(ys), p.scale*90) / self.scale())
        self.update()

    def zoom_by(self, factor, anchor=None):
        if not self.area:
            return
        anchor = anchor if anchor is not None else QPointF(self.width()/2, self.height()/2)
        before = self.native(anchor)
        self.zoom = max(0.6, min(160., self.zoom * factor))
        self.center += before - self.native(anchor)
        self.update()

    def wheelEvent(self, event):
        self.zoom_by(1.22 ** (event.angleDelta().y()/120), event.position())
        event.accept()

    def mousePressEvent(self, event):
        if self.area and event.button() in (Qt.MouseButton.LeftButton, Qt.MouseButton.MiddleButton):
            self._press = event.position()
            self._original = self.center
            self._drag = False

    def mouseMoveEvent(self, event):
        if not self.area:
            return
        if self._press is not None:
            delta = event.position() - self._press
            self._drag |= delta.manhattanLength() >= QApplication.startDragDistance()
            if self._drag:
                self.setCursor(Qt.CursorShape.ClosedHandCursor)
                self.center = self._original - delta / self.scale()
                self.update()
            return
        px = self.native(event.position())
        x, z = self.area.projection.pixel_to_world(px.x(), px.y())
        self.setToolTip(f"X {x:.1f}   Z {z:.1f}")

    def mouseReleaseEvent(self, event):
        if self._press is None:
            return
        self._press = None
        self.unsetCursor()
        if self._drag or event.button() != Qt.MouseButton.LeftButton:
            return
        pos = event.position()
        if self.plan:
            for i in reversed(range(len(self.plan.points))):
                if (self.to_screen(self.plan.points[i].xz) - pos).manhattanLength() <= 14:
                    self.select_point.emit(i)
                    return
        if not self.editable:
            return
        if not self.plan:
            for point in departures(self.area):
                if (self.to_screen(point.spawn_xz) - pos).manhattanLength() <= 14:
                    self.select_start.emit(point.id)
                    return
            return
        px = self.native(pos)
        assert self.area is not None
        p = self.area.projection
        if 0 <= px.x() < p.width and 0 <= px.y() < p.height:
            self.add_point.emit(*p.pixel_to_world(px.x(), px.y()))

    def paintEvent(self, event):
        painter = QPainter(self)
        try:
            painter.fillRect(self.rect(), QColor(INK))
            if self.area:
                self._paint(painter)
        finally:
            painter.end()

    def _paint(self, painter):
        painter.setRenderHints(QPainter.RenderHint.Antialiasing | QPainter.RenderHint.SmoothPixmapTransform)
        assert self.area is not None
        projection = self.area.projection
        scale = self.scale()
        top = QPointF(self.width()/2, self.height()/2) - self.center * scale
        painter.drawPixmap(QRectF(top.x(), top.y(), projection.width*scale, projection.height*scale),
                           self.base, QRectF(self.base.rect()))

        def dot(pos, color, radius, text=""):
            painter.setPen(QPen(QColor(INK), 2))
            painter.setBrush(QColor(color))
            painter.drawEllipse(pos, radius, radius)
            if text:
                painter.drawText(QRectF(pos.x()-22, pos.y()-12, 44, 24), Qt.AlignmentFlag.AlignCenter, text)

        if not self.plan:
            for point in departures(self.area):
                dot(self.to_screen(point.spawn_xz), DONE, 6)
            return
        progress = self.progress
        path = list(map(self.to_screen, self.plan.path))
        # Draw the active leg last so overlapping return trips still show their direction.
        active = progress.segment if progress else None
        for i in sorted(range(len(path)-1), key=lambda i: i == active):
            done = progress and i in progress.completed
            color = CURRENT if i == active else DONE if done else PENDING
            a, b = path[i:i+2]
            painter.setPen(QPen(QColor(INK), 6))
            painter.drawLine(a, b)
            pen = QPen(QColor(color), 3)
            if progress and not done and i != active:
                pen.setStyle(Qt.PenStyle.DashLine)
            painter.setPen(pen)
            painter.drawLine(a, b)
            length = math.hypot((b-a).x(), (b-a).y())
            if length > 45:
                axis = (b-a)/length
                side = QPointF(-axis.y(), axis.x())*4
                tip = (a+b)/2 + axis*5
                painter.drawPolyline(QPolygonF([tip-axis*9+side, tip, tip-axis*9-side]))
        dot(path[0], DONE, 13, "S")
        for i, pos in enumerate(path[1:]):
            if i == self.selected and not progress:
                dot(pos, PLAYER, 16)
            color = CURRENT if i == active else DONE if progress and i in progress.completed else "white"
            dot(pos, color, 12, str(i+1))
        if progress:
            for i, item in enumerate(progress.discoveries, 1):
                pos = self.to_screen(item.xz)
                color = SHINY if item.source == "minimap" else SIGHTING
                painter.setPen(QPen(QColor(INK), 1.5))
                painter.setBrush(QColor(color))
                star = QPolygonF()
                for j in range(10):
                    radius = 15 if j % 2 == 0 else 7
                    star.append(pos + QPointF(math.sin(j*math.pi/5), -math.cos(j*math.pi/5))*radius)
                painter.drawPolygon(star)
                dot(pos + QPointF(16, -14), color, 10, str(i))
            if progress.position:
                # A field-only sighting starts exactly under the player. Keep the
                # blue centre visible inside the star until the player moves away.
                pos = self.to_screen(progress.position)
                dot(pos, "white", 8)
                dot(pos, PLAYER, 6)
