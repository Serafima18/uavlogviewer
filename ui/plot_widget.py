from PyQt5.QtWidgets import (QWidget, QVBoxLayout, QHBoxLayout, QGridLayout,
                             QPushButton, QLabel, QComboBox, QLineEdit, QMessageBox,
                             QMainWindow, QDockWidget, QMenu, QAction, QInputDialog,
                             QSplitter, QFrame, QDialog, QApplication, QListWidget, QListWidgetItem, QDialogButtonBox, QAbstractItemView,
                             QScrollArea, QSizePolicy)
from PyQt5.QtCore import QPoint, QPointF, Qt, QTimer, pyqtSignal, QMimeData
from datetime import datetime, timezone
import pyqtgraph as pg
import numpy as np
from PyQt5.QtGui import QDrag, QColor
from ui.flow_layout import FlowRow

GRAPH_MIME = 'application/x-uav-graph'
PARAM_MIME = 'application/x-uav-param'

# Параметры, которые рисуются как режимы управления (ступеньками, с названиями и заливкой).
MODE_PARAMS = ('MODE.Mode', 'MODE.ModeNum')
MODE_PALETTE = [
    '#4e79a7', '#f28e2b', '#e15759', '#76b7b2', '#59a14f', '#edc948',
    '#b07aa1', '#ff9da7', '#9c755f', '#8cd17d', '#86bcb6', '#d37295',
]


def mode_color(mode):
    """Стабильный цвет режима по его номеру."""
    return MODE_PALETTE[int(mode) % len(MODE_PALETTE)]


# Вспомогательные оси и ViewBox


def _format_number(value: float) -> str:
    """Форматирует числа для подписей осей."""
    if value is None or not np.isfinite(value):
        return ''
    abs_value = abs(value)
    if abs_value >= 1e6 or (0 < abs_value < 1e-3):
        return f'{value:.3e}'
    if abs_value >= 1000:
        return f'{value:.1f}'
    if abs_value >= 1:
        return f'{value:.3f}'.rstrip('0').rstrip('.')
    return f'{value:.6f}'.rstrip('0').rstrip('.')


class TimeAxis(pg.AxisItem):
    """Ось времени: TimeUS отображается как число, GPS — как HH:MM:SS."""

    def __init__(self, get_time_type, get_time_offset, has_custom_x_transform, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._get_time_type = get_time_type
        self._get_time_offset = get_time_offset
        self._has_custom_x_transform = has_custom_x_transform

    def tickStrings(self, values, scale, spacing):
        """Возвращает подписи делений оси."""
        if self._get_time_type() == 'GPS' and not self._has_custom_x_transform():
            labels = []
            for value in values:
                try:
                    dt = datetime.fromtimestamp(value, tz=timezone.utc)
                    labels.append(dt.strftime('%H:%M:%S'))
                except Exception:
                    labels.append('')
            return labels
        return super().tickStrings(values, scale, spacing)


class AlignedWidthMixin:
    """Левая ось, ширина которой равна максимальной среди видимых панелей.

    Время синхронизируется между панелями по значению; чтобы в стопке панелей один
    и тот же момент времени был на одной вертикали, области построения должны
    начинаться с одного пикселя — для этого выравниваются ширины левых осей.
    """
    width_peers = None     # callable -> список осей-соседей (задаёт PlotWidget)
    natural_width = 0.0

    def _natural_width(self):
        if not self.style['showValues']:
            w = 0
        elif self.style['autoExpandTextSpace']:
            w = self.textWidth
        else:
            w = self.style['tickTextWidth']
        w += self.style['tickTextOffset'][0] if self.style['showValues'] else 0
        w += max(0, self.style['tickLength'])
        if self.label.isVisible():
            w += self.label.boundingRect().height() * 0.8
        return w

    def _peers(self):
        return self.width_peers() if self.width_peers is not None else []

    def _updateWidth(self):
        if self.fixedWidth is not None or not self.isVisible() or self.width_peers is None:
            super()._updateWidth()
            return
        self.natural_width = self._natural_width()
        self.apply_aligned_width()
        for peer in self._peers():
            if peer is not self:
                peer.apply_aligned_width()

    def apply_aligned_width(self):
        widths = [peer.natural_width for peer in self._peers()] + [self.natural_width]
        target = max(widths)
        if self.maximumWidth() != target or self.minimumWidth() != target:
            self.setMaximumWidth(target)
            self.setMinimumWidth(target)
            self.picture = None


class AlignedAxis(AlignedWidthMixin, pg.AxisItem):
    """Обычная ось с выравниванием ширины (для объединённых панелей)."""


class ParameterAxis(AlignedWidthMixin, pg.AxisItem):
    """Левая ось ячейки, показывающая raw-Y после обратного пересчёта из display-Y."""

    def __init__(self, parameter_name, get_y_affine, *args, get_mode_labels=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.parameter_name = parameter_name
        self._get_y_affine = get_y_affine
        self._get_mode_labels = get_mode_labels

    def _mode_labels(self):
        if self._get_mode_labels is None:
            return None
        return self._get_mode_labels(self.parameter_name)

    def tickValues(self, minVal, maxVal, size):
        """Для режимов ставим деления ровно на номерах встречающихся режимов."""
        labels = self._mode_labels()
        if labels:
            a, b = self._get_y_affine(self.parameter_name)
            low, high = min(minVal, maxVal), max(minVal, maxVal)
            positions = sorted(a * raw + b for raw in labels)
            return [(1.0, [p for p in positions if low <= p <= high])]
        return super().tickValues(minVal, maxVal, size)

    def tickStrings(self, values, scale, spacing):
        """Показывает исходные значения параметра, а не изменённые display-значения."""
        a, b = self._get_y_affine(self.parameter_name)
        if abs(a) < 1e-12:
            return ['' for _ in values]
        labels = self._mode_labels()
        result = []
        for value in values:
            raw = (value - b) / a
            if labels and abs(raw - round(raw)) < 1e-6 and int(round(raw)) in labels:
                result.append(labels[int(round(raw))])
            else:
                result.append(_format_number(raw))
        return result


def _stretch_view(view_box, ev, axis):
    """Растягивает/сжимает ось при перетаскивании за шкалу (вправо/вверх — растянуть).

    Центр растяжения — точка, где нажата кнопка, поэтому она остаётся на месте.
    """
    dif = ev.scenePos() - ev.lastScenePos()
    center = view_box.mapSceneToView(ev.buttonDownScenePos())
    if axis == 0:
        view_box.scaleBy(x=1.01 ** (-dif.x()), center=center)
    else:
        view_box.scaleBy(y=1.01 ** dif.y(), center=center)


class CellViewBox(pg.ViewBox):
    """
    ViewBox панели графиков:
      - колесо мыши              -> зум по X
      - Shift + колесо           -> зум по Y
      - drag                     -> сдвиг по X, Shift + drag -> сдвиг по Y
      - правая кнопка + drag     -> растянуть/сжать по X (с Shift — по Y)
      - drag за шкалу времени    -> растянуть/сжать по X
      - drag/колесо над шкалой Y -> растянуть/сдвинуть только эту шкалу

    В объединённой панели операции по Y (Shift) относятся к активному графику
    (y_delegate возвращает его ViewBox), а не ко всем графикам панели.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.y_delegate = None     # callable() -> ViewBox для операций по Y или None
        self.axis_event = False    # True, пока обрабатывается событие со шкалы Y

    def _y_target(self):
        target = self.y_delegate() if self.y_delegate is not None else None
        return target if target is not None and target is not self else None

    def wheelEvent(self, ev, axis=None):
        """Разделяет масштабирование колесом мыши по X/Y."""
        if axis is None:
            axis = 1 if ev.modifiers() & Qt.ShiftModifier else 0
            target = self._y_target() if axis == 1 else None
            if target is not None:
                target.delegated_wheel(ev)
                return
            super().wheelEvent(ev, axis=axis)
            return
        # Событие пришло со шкалы: масштабируется только её ось.
        self.axis_event = axis == 1
        try:
            super().wheelEvent(ev, axis=axis)
        finally:
            self.axis_event = False

    def mouseDragEvent(self, ev, axis=None):
        if ev.button() not in (Qt.LeftButton, Qt.RightButton):
            ev.ignore()
            return
        ev.accept()
        if axis is not None:
            # Перетаскивание за шкалу: левая кнопка растягивает, правая — как в pyqtgraph.
            self.axis_event = axis == 1
            try:
                if ev.button() == Qt.LeftButton:
                    _stretch_view(self, ev, axis)
                else:
                    super().mouseDragEvent(ev, axis=axis)
            finally:
                self.axis_event = False
            return
        axis = 1 if ev.modifiers() & Qt.ShiftModifier else 0
        target = self._y_target() if axis == 1 else None
        if target is not None:
            target.delegated_drag(ev)
            return
        # Левая кнопка сдвигает, правая растягивает (родительский метод делает всю работу).
        super().mouseDragEvent(ev, axis=axis)


class OverlayViewBox(pg.ViewBox):
    """Собственная шкала Y графика внутри объединённой панели.

    Лежит под основным ViewBox панели и совпадает с ним по геометрии и оси X.
    Мышь над областью графика обрабатывает основной ViewBox: этот события
    перетаскивания и колеса не забирает (раньше pyqtgraph отдавал ему drag, и
    сдвиг мышью в объединённой панели не работал). Свою ось Y он меняет, когда
    крутят/тянут его шкалу справа или когда активный график панели — его график.
    """

    def __init__(self):
        super().__init__(enableMenu=False)
        self.setMouseEnabled(x=False, y=True)
        self.setAcceptedMouseButtons(Qt.NoButton)
        self.setAcceptHoverEvents(False)

    def wheelEvent(self, ev, axis=None):
        if axis != 1:
            ev.ignore()
            return
        super().wheelEvent(ev, axis=1)

    def mouseDragEvent(self, ev, axis=None):
        if axis != 1 or ev.button() not in (Qt.LeftButton, Qt.RightButton):
            ev.ignore()
            return
        ev.accept()
        if ev.button() == Qt.LeftButton:
            _stretch_view(self, ev, 1)
        else:
            super().mouseDragEvent(ev, axis=1)

    def mouseClickEvent(self, ev):
        ev.ignore()

    def delegated_wheel(self, ev):
        super().wheelEvent(ev, axis=1)

    def delegated_drag(self, ev):
        super().mouseDragEvent(ev, axis=1)


# Ширина правой шкалы Y одного графика объединённой панели (фиксированная, чтобы
# панели в стопке можно было выровнять по горизонтали — см. _realign_right_reserve).
GROUP_AXIS_WIDTH = 78

# Основной виджет графиков


class GraphHeader(QLabel):
    """Перетаскивание заголовка меняет местами графики в сетке."""
    def __init__(self, name, owner):
        super().__init__(name)
        self.name = name
        self.owner = owner
        self._start = None
        self.setStyleSheet('font-weight: bold; padding: 5px; background: #e8edf3;')
        self.setCursor(Qt.OpenHandCursor)

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self._start = event.pos()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._start is not None and (event.pos() - self._start).manhattanLength() > QApplication.startDragDistance():
            drag = QDrag(self)
            mime = QMimeData()
            mime.setData(GRAPH_MIME, self.name.encode('utf-8'))
            drag.setMimeData(mime)
            drag.exec_(Qt.MoveAction)
            self._start = None

    def mouseReleaseEvent(self, event):
        self._start = None
        super().mouseReleaseEvent(event)


class GraphPanel(QFrame):
    """Панель внутри главного окна. Принимает перетаскивание графиков и параметров.

    Зона сброса определяется положением курсора: центр — объединить в эту панель,
    края — поставить рядом слева/справа/сверху/снизу (как в VS Code).
    """
    ZONE_HINTS = {
        'center': 'В эту панель',
        'left': 'В ряд\nслева',
        'right': 'В ряд\nсправа',
        'top': 'Сверху',
        'bottom': 'Снизу',
    }

    def __init__(self, name, owner, plot):
        super().__init__()
        self.name = name
        self.owner = owner
        self.setAcceptDrops(True)
        self.setFrameShape(QFrame.StyledPanel)
        self.setMinimumSize(160, 140)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(2, 2, 2, 2)
        layout.setSpacing(1)
        bar = QHBoxLayout()
        self.header = GraphHeader(name, owner)
        bar.addWidget(self.header, 1)
        detach = QPushButton('↗')
        detach.setToolTip('Вынести график в отдельное окно')
        detach.setFixedWidth(28)
        detach.clicked.connect(lambda: owner._detach_graph(name))
        bar.addWidget(detach)
        close = QPushButton('✕')
        close.setToolTip('Закрыть панель (убрать её графики)')
        close.setFixedWidth(28)
        close.clicked.connect(lambda: owner.request_close_group(name))
        bar.addWidget(close)
        layout.addLayout(bar)
        layout.addWidget(plot, 1)
        self._drop_zone = None

        # Полупрозрачная подсветка зоны, куда попадёт перетаскиваемый график.
        self._overlay = QLabel(self)
        self._overlay.setAlignment(Qt.AlignCenter)
        self._overlay.setStyleSheet(
            'background: rgba(39, 134, 75, 70); border: 2px solid #27864b;'
            'color: #145a2e; font-weight: bold; font-size: 13px;'
        )
        self._overlay.setAttribute(Qt.WA_TransparentForMouseEvents)
        self._overlay.hide()

    @staticmethod
    def _accepts(mime):
        return mime.hasFormat(GRAPH_MIME) or mime.hasFormat(PARAM_MIME)

    def zone_at(self, pos):
        """Зона сброса: левая/правая четверть — поставить в ряд, верх/низ — в столбец.

        Раньше зона выбиралась по ближайшему краю в долях размера: у широкой и
        низкой панели почти всегда получалось «сверху/снизу» (особенно при сбросе
        на заголовок), и график можно было только переставить, но не добавить в ряд.
        """
        x_ratio = pos.x() / max(1, self.width())
        y_ratio = pos.y() / max(1, self.height())
        if x_ratio < 0.25:
            return 'left'
        if x_ratio > 0.75:
            return 'right'
        if y_ratio < 0.3:
            return 'top'
        if y_ratio > 0.7:
            return 'bottom'
        return 'center'

    def _show_overlay(self, zone):
        w, h = self.width(), self.height()
        rects = {
            'center': (int(w * 0.1), int(h * 0.1), int(w * 0.8), int(h * 0.8)),
            'left': (0, 0, w // 4, h),
            'right': (w - w // 4, 0, w // 4, h),
            'top': (w // 4, 0, w - 2 * (w // 4), int(h * 0.3)),
            'bottom': (w // 4, h - int(h * 0.3), w - 2 * (w // 4), int(h * 0.3)),
        }
        self._overlay.setGeometry(*rects[zone])
        self._overlay.setText(self.ZONE_HINTS[zone])
        self._overlay.show()
        self._overlay.raise_()

    def _hide_overlay(self):
        self._drop_zone = None
        self._overlay.hide()

    def dragEnterEvent(self, event):
        if self._accepts(event.mimeData()):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragMoveEvent(self, event):
        if not self._accepts(event.mimeData()):
            event.ignore()
            return
        zone = self.zone_at(event.pos())
        if zone != self._drop_zone:
            self._drop_zone = zone
            self._show_overlay(zone)
        event.acceptProposedAction()

    def dragLeaveEvent(self, event):
        self._hide_overlay()
        super().dragLeaveEvent(event)

    def dropEvent(self, event):
        zone = self._drop_zone or self.zone_at(event.pos())
        self._hide_overlay()
        mime = event.mimeData()
        event.acceptProposedAction()
        if mime.hasFormat(PARAM_MIME):
            parameter = bytes(mime.data(PARAM_MIME)).decode('utf-8')
            # Отложенно: обработчик перестраивает панели, в том числе эту.
            QTimer.singleShot(0, lambda: self.owner.parameter_drop_requested.emit(parameter, self.name, zone))
        else:
            source = bytes(mime.data(GRAPH_MIME)).decode('utf-8')
            QTimer.singleShot(0, lambda: self.owner.move_graph_to_zone(source, self.name, zone))


class GraphWindow(QDialog):
    """Отдельное окно только после явного открепления пользователем."""
    def __init__(self, name, owner, plot):
        super().__init__(owner.window())
        self.name = name
        self.owner = owner
        self.setWindowTitle(name)
        self.resize(760, 460)
        layout = QVBoxLayout(self)
        layout.addWidget(plot)

    def closeEvent(self, event):
        self.owner._attach_graph(self.name)
        super().closeEvent(event)


class PlotWidget(QWidget):
    time_type_changed = pyqtSignal(str)
    cursor_position_changed = pyqtSignal(float, dict)
    active_plot_changed = pyqtSignal(str)
    export_range_changed = pyqtSignal(object, object)
    manual_time_sync_requested = pyqtSignal(str, int)
    plot_close_requested = pyqtSignal(str)                 # параметр, который нужно убрать
    parameter_drop_requested = pyqtSignal(str, str, str)   # параметр, целевая панель ('' — в конец), зона

    def __init__(self):
        super().__init__()

        # Данные, графики и цвета.
        self.curves = {}              # parameter_name: PlotDataItem
        self.plots = self.curves      # совместимость со старым названием
        self.plot_data = {}           # parameter_name: raw/display/ops
        self.plot_colors = {}         # parameter_name: color
        self.active_plot = None

        # Отдельные ячейки.
        self.plot_widgets = {}        # parameter_name: pg.PlotWidget
        self.plot_items = {}          # parameter_name: pg.PlotItem
        self.view_boxes = {}          # parameter_name: CellViewBox
        self.time_axes = {}           # parameter_name: TimeAxis
        self.left_axes = {}           # parameter_name: ParameterAxis
        self.master_view_box = None

        # Режим отображения: одна общая область или отдельные ячейки.
        self.display_mode = 'dock'
        self.common_plot_widget = None
        self.common_plot_item = None
        self.common_view_box = None
        self.common_time_axis = None
        self.common_cursor_line = None
        self.common_export_preview_line = None
        self.common_export_start_line = None
        self.common_export_end_line = None
        self.common_legend = None
        self.common_right_axes = {}   # parameter_name: ParameterAxis для режима одной области

        # Курсор и маркеры.
        self.cursor_lines = {}        # текущие линии курсора в активном режиме
        self.cell_cursor_lines = {}   # parameter_name: InfiniteLine для режима ячеек
        self.cursor_points = {}       # parameter_name: ScatterPlotItem
        self.cursor_line = None       # совместимость со старым кодом
        self.manual_sync_selection_enabled = False
        self.manual_sync_marker = None
        self._manual_sync_lines = {}

        # Смещение TimeUS -> GPS.
        self.time_offset = 0.0

        # Состояние CSV-экспорта.
        self.export_selection_enabled = False
        self.export_selection_target = None
        self.export_start_time = None
        self.export_end_time = None
        self.export_preview_lines = {}
        self.export_start_lines = {}
        self.export_end_lines = {}
        self.cell_export_preview_lines = {}
        self.cell_export_start_lines = {}
        self.cell_export_end_lines = {}
        self.export_preview_line = None
        self.export_start_line = None
        self.export_end_line = None

        # Dock-конструктор: одна панель может содержать несколько параметров.
        self.dock_panels = {}  # имя -> GraphPanel
        self.dock_host = None
        self.graph_order = []
        self.floating_graphs = {}
        self._split_rows = []
        self.graph_groups = {}       # имя параметра -> идентификатор панели
        self.group_widgets = {}      # идентификатор -> общий PlotWidget
        self.group_curves = {}       # идентификатор -> копии кривых
        self.group_cursor_lines = {} # идентификатор -> вертикальный курсор объединённого графика
        self.group_points = {}       # идентификатор -> {параметр: точка курсора в панели}
        self.group_export_lines = {} # идентификатор -> (preview, start, end) линии экспорта
        self.group_overlays = {}     # идентификатор -> {параметр: OverlayViewBox} (кроме первого)
        self.group_axes = {}         # идентификатор -> {параметр: ParameterAxis}
        self.group_members_key = {}  # идентификатор -> кортеж параметров, для которых собрана панель
        self.group_y_base = {}       # идентификатор -> (Y основного ViewBox, {параметр: Y overlay})
        self._group_y_guard = False
        self._panel_plots = {}       # идентификатор -> виджет панели
        self.splitter_layout = None
        self._layout_splitters = []

        # Синхронизация оси X между всеми панелями по значению (а не по пикселям).
        self._x_sync_guard = False

        # Режимы управления (MODE).
        self.mode_intervals = []      # [(начало, конец, режим)] в текущей шкале времени
        self.mode_names = {}          # номер режима -> название
        self.show_mode_names = True   # названия + заливка
        self.mode_bands_on_all = False
        self._mode_items = {}         # id(widget) -> (widget, [items])
        self._mode_labels = {}        # id(view_box) -> [(x0, x1, TextItem)]
        self._mode_label_hooks = set()  # id(view_box), к которым подключено перемещение подписей

        self.setAcceptDrops(True)
        self.init_ui()

    # Создание интерфейса

    def init_ui(self):
        """Инициализация интерфейса графиков."""
        layout = QVBoxLayout(self)

        # Верхняя панель управления. Ряды кнопок переносятся на новую строку при узком
        # окне, а не сжимаются (раньше от надписей оставалась только середина).
        control_row = FlowRow()

        self.time_type_combo = QComboBox()
        self.time_type_combo.addItems(['TimeUS', 'GPS'])
        self.time_type_combo.currentTextChanged.connect(self._on_time_type_combo_changed)

        self.active_plot_combo = QComboBox()
        self.active_plot_combo.currentTextChanged.connect(self.on_active_plot_combo_changed)

        self.display_mode_combo = QComboBox()
        self.display_mode_combo.addItems(['По ячейкам', 'В одной области'])
        self.display_mode_combo.setCurrentText('По ячейкам')
        self.display_mode_combo.currentTextChanged.connect(self.on_display_mode_changed)

        self.color_btn = QPushButton('Изменить цвет')
        self.color_btn.clicked.connect(self.change_active_plot_color)
        self.color_btn.setEnabled(False)

        self.reset_all_btn = QPushButton('Фокус на всех')
        self.reset_all_btn.clicked.connect(self.reset_all_plots)

        self.reset_active_btn = QPushButton('Фокус на активный')
        self.reset_active_btn.clicked.connect(self.reset_active_plot)
        self.reset_active_btn.setEnabled(False)

        self.gps_date_label = QLabel('')
        self.gps_date_label.setStyleSheet('color: gray; font-size: 10px;')

        control_row.add(QLabel('Ось времени:'), self.time_type_combo)
        control_row.add(QLabel('Активный график:'), self.active_plot_combo)
        control_row.add(QLabel('Отображение:'), self.display_mode_combo)
        self.group_btn = QPushButton('Объединить графики')
        self.group_btn.clicked.connect(self.merge_graphs_dialog)
        control_row.add(self.group_btn)
        self.ungroup_btn = QPushButton('Разделить графики')
        self.ungroup_btn.clicked.connect(self.split_graphs_dialog)
        control_row.add(self.ungroup_btn)
        control_row.add(self.color_btn)
        control_row.add(self.reset_all_btn)
        control_row.add(self.reset_active_btn)
        control_row.add(self.gps_date_label)
        layout.addWidget(control_row)

        # Сетка ячеек графиков.
        self.grid_container = QWidget()
        self.grid_layout = QGridLayout(self.grid_container)
        self.grid_layout.setContentsMargins(0, 0, 0, 0)
        self.grid_layout.setSpacing(6)
        self.grid_container.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Ignored)
        layout.addWidget(self.grid_container, 1)
        self.grid_container.hide()

        # QSplitter — настоящая внутренняя область, не создающая отдельных окон.
        # Он лежит в QScrollArea: при большом числе панелей область прокручивается,
        # а не раздвигает главное окно (иначе нижняя панель «Информация о точке»
        # не могла растянуться по вертикали).
        self.dock_host = QSplitter(Qt.Vertical)
        self.dock_host.setChildrenCollapsible(False)
        self.dock_scroll = QScrollArea(self)
        self.dock_scroll.setWidgetResizable(True)
        self.dock_scroll.setFrameShape(QFrame.NoFrame)
        self.dock_scroll.setWidget(self.dock_host)
        self.dock_scroll.setMinimumHeight(60)
        self.dock_scroll.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Ignored)
        layout.addWidget(self.dock_scroll, 1)

        # Панель масштабирования отображения.
        self.scale_axis_combo = QComboBox()
        self.scale_axis_combo.addItems(['Ось X', 'Ось Y'])
        self.scale_target_combo = QComboBox()
        self.scale_target_combo.addItems(['Активный график', 'Все графики'])
        self.scale_factor_edit = QLineEdit('1.0')
        self.scale_factor_edit.setPlaceholderText('Коэффициент')
        self.scale_factor_edit.setMaximumWidth(80)
        self.scale_apply_btn = QPushButton('Применить масштаб')
        self.scale_apply_btn.clicked.connect(self.apply_data_scaling)
        self.scale_reset_btn = QPushButton('Сбросить масштаб')
        self.scale_reset_btn.clicked.connect(self.reset_data_scaling)

        scale_row = FlowRow()
        scale_row.add(QLabel('Масштаб отображения:'), self.scale_axis_combo)
        scale_row.add(self.scale_target_combo)
        scale_row.add(self.scale_factor_edit)
        scale_row.add(self.scale_apply_btn)
        scale_row.add(self.scale_reset_btn)
        layout.addWidget(scale_row)

        # Панель сдвига отображения.
        self.shift_axis_combo = QComboBox()
        self.shift_axis_combo.addItems(['Ось X', 'Ось Y'])
        self.shift_target_combo = QComboBox()
        self.shift_target_combo.addItems(['Активный график', 'Все графики'])
        self.shift_value_edit = QLineEdit('0.0')
        self.shift_value_edit.setPlaceholderText('Смещение')
        self.shift_value_edit.setMaximumWidth(80)
        self.shift_apply_btn = QPushButton('Применить сдвиг')
        self.shift_apply_btn.clicked.connect(self.apply_data_shift)
        self.shift_reset_btn = QPushButton('Сбросить сдвиг')
        self.shift_reset_btn.clicked.connect(self.reset_data_shift)

        shift_row = FlowRow()
        shift_row.add(QLabel('Сдвиг отображения:'), self.shift_axis_combo)
        shift_row.add(self.shift_target_combo)
        shift_row.add(self.shift_value_edit)
        shift_row.add(self.shift_apply_btn)
        shift_row.add(self.shift_reset_btn)
        layout.addWidget(shift_row)

    # Сетка ячеек

    def _is_cell_mode(self):
        """Проверяет, включён ли режим отдельных ячеек."""
        return self.display_mode in ('cells', 'dock')

    def on_display_mode_changed(self, text):
        """Ячейки сразу редактируются мышью в главном окне."""
        self.display_mode = 'single' if text == 'В одной области' else 'dock'
        self.grid_container.setVisible(self.display_mode == 'single')
        self.dock_scroll.setVisible(self.display_mode == 'dock')
        self._rebuild_plot_layout()
        self.reset_all_plots()

    def _create_common_plot(self):
        """Создаёт общий график для режима отображения всех линий в одной области."""
        if self.common_plot_widget is not None:
            return

        self.common_time_axis = TimeAxis(
            get_time_type=lambda: self.time_type_combo.currentText(),
            get_time_offset=lambda: self.time_offset,
            has_custom_x_transform=self._has_custom_x_transform,
            orientation='bottom',
        )

        self.common_view_box = CellViewBox()
        self.common_plot_widget = pg.PlotWidget(
            viewBox=self.common_view_box,
            axisItems={'bottom': self.common_time_axis},
        )

        self.common_plot_widget.getPlotItem().buttonsHidden = True # убрать а
        self.common_plot_widget.setBackground('w')
        self.common_plot_widget.showGrid(x=True, y=True, alpha=0.3)
        self.common_view_box.disableAutoRange(axis=pg.ViewBox.XAxis)
        self.common_view_box.disableAutoRange(axis=pg.ViewBox.YAxis)
        self.common_plot_widget.setLabel('left', 'Значение')
        self.common_plot_widget.setLabel('bottom', 'Время')

        self.common_plot_item = self.common_plot_widget.getPlotItem()
        self.common_legend = self.common_plot_widget.addLegend()

        self.common_plot_widget.scene().sigMouseMoved.connect(self.on_mouse_moved)
        self.common_plot_widget.scene().sigMouseClicked.connect(self.on_mouse_clicked)

        self.common_cursor_line = pg.InfiniteLine(angle=90, movable=False, pen=pg.mkPen('#000000', width=1))
        self.common_cursor_line.setVisible(False)
        self.common_plot_widget.addItem(self.common_cursor_line, ignoreBounds=True)

        self.common_export_preview_line = pg.InfiniteLine(
            angle=90,
            movable=False,
            pen=pg.mkPen((120, 120, 120), width=1, style=Qt.DashLine),
        )
        self.common_export_start_line = pg.InfiniteLine(
            angle=90,
            movable=False,
            pen=pg.mkPen((0, 140, 0), width=2),
        )
        self.common_export_end_line = pg.InfiniteLine(
            angle=90,
            movable=False,
            pen=pg.mkPen((180, 0, 0), width=2),
        )

        for line in (self.common_export_preview_line, self.common_export_start_line, self.common_export_end_line):
            line.setVisible(False)
            self.common_plot_widget.addItem(line, ignoreBounds=True)

    def _clear_common_right_axes(self):
        """Удаляет индивидуальные правые оси из общего графика."""
        if self.common_plot_item is None:
            self.common_right_axes.clear()
            return

        for axis in list(self.common_right_axes.values()):
            try:
                self.common_plot_item.layout.removeItem(axis)
            except Exception:
                pass

        self.common_right_axes.clear()

    def _ensure_common_right_axes(self):
        """Создаёт правые raw-оси для всех графиков в режиме одной области."""
        if self.common_plot_item is None:
            return

        # Пересобираем оси полностью, чтобы порядок соответствовал порядку графиков.
        self._clear_common_right_axes()

        for name in self.plot_data:
            color = self.plot_colors.get(name, '#1f77b4')
            width = 2 if name == self.active_plot else 1

            axis = ParameterAxis(name, self._get_y_affine, orientation='right',
                                 get_mode_labels=self._mode_labels_for)
            axis.setLabel(text=name)
            axis.setStyle(tickTextOffset=6)
            axis.setPen(pg.mkPen(color, width=width))
            axis.setTextPen(pg.mkPen(color, width=width))
            axis.linkToView(self.common_plot_item.vb)

            col = self.common_plot_item.layout.columnCount()
            self.common_plot_item.layout.addItem(axis, 2, col)
            self.common_right_axes[name] = axis

    def _detach_plot_items(self):
        """Убирает линии и маркеры из текущих областей перед переносом в другой режим."""
        widgets = list(self.plot_widgets.values())
        if self.common_plot_widget is not None:
            widgets.append(self.common_plot_widget)

        for widget in widgets:
            for item in list(self.curves.values()) + list(self.cursor_points.values()):
                try:
                    widget.removeItem(item)
                except Exception:
                    pass

        if self.common_legend is not None:
            try:
                self.common_legend.clear()
            except Exception:
                pass

    def _rebuild_plot_layout(self):
        """Перестраивает область графиков под выбранный режим отображения."""
        self._detach_plot_items()
        self._clear_grid_layout()
        if self.display_mode == 'single':
            for window in list(self.floating_graphs.values()):
                window.close()
            self._release_dock_widgets()

        if self._is_cell_mode():
            self._clear_common_right_axes()
            self.cursor_lines = {
                name: self.cell_cursor_lines[name]
                for name in self.plot_data
                if name in self.cell_cursor_lines
            }
            self.export_preview_lines = {
                name: self.cell_export_preview_lines[name]
                for name in self.plot_data
                if name in self.cell_export_preview_lines
            }
            self.export_start_lines = {
                name: self.cell_export_start_lines[name]
                for name in self.plot_data
                if name in self.cell_export_start_lines
            }
            self.export_end_lines = {
                name: self.cell_export_end_lines[name]
                for name in self.plot_data
                if name in self.cell_export_end_lines
            }

            for name in self.plot_data:
                if name in self.curves:
                    self.plot_widgets[name].addItem(self.curves[name])
                if name in self.cursor_points:
                    self.plot_widgets[name].addItem(self.cursor_points[name])

            self.cursor_line = next(iter(self.cursor_lines.values()), None)
            self.export_preview_line = next(iter(self.export_preview_lines.values()), None)
            self.export_start_line = next(iter(self.export_start_lines.values()), None)
            self.export_end_line = next(iter(self.export_end_lines.values()), None)
            if self.display_mode == 'dock':
                self._sync_dock_panels()
                self._sync_x_links()
                self._update_axis_labels()
            else:
                self._rebuild_grid()
        else:
            self._create_common_plot()
            self.grid_layout.addWidget(self.common_plot_widget, 0, 0)
            self.grid_layout.setRowStretch(0, 1)
            self.grid_layout.setColumnStretch(0, 1)
            self.master_view_box = self.common_view_box

            self.cursor_lines = {'__common__': self.common_cursor_line}
            self.export_preview_lines = {'__common__': self.common_export_preview_line}
            self.export_start_lines = {'__common__': self.common_export_start_line}
            self.export_end_lines = {'__common__': self.common_export_end_line}
            self.cursor_line = self.common_cursor_line
            self.export_preview_line = self.common_export_preview_line
            self.export_start_line = self.common_export_start_line
            self.export_end_line = self.common_export_end_line

            for name in self.plot_data:
                if name in self.curves:
                    self.common_plot_widget.addItem(self.curves[name])
                    if self.common_legend is not None:
                        try:
                            self.common_legend.addItem(self.curves[name], name)
                        except Exception:
                            pass
                if name in self.cursor_points:
                    self.common_plot_widget.addItem(self.cursor_points[name])

            self._ensure_common_right_axes()
            self._update_axis_labels()

        if self.active_plot in self.curves:
            self.set_active_plot(self.active_plot)
        self._update_export_lines()
        if self.manual_sync_marker is not None:
            self.show_manual_sync_marker(self.manual_sync_marker)
        self.refresh_mode_decorations()

    def _release_dock_widgets(self):
        """Освобождает PlotWidget перед сменой режима, не удаляя графики."""
        self._clear_splitters()

    def _group_of(self, name):
        return self.graph_groups.get(name, name)

    def _members(self, group):
        return [name for name in self.graph_order
                if name in self.plot_data and self._group_of(name) == group]

    def _clear_splitters(self):
        # Извлекаем PlotWidget до удаления GraphPanel: иначе Qt удалит графики.
        for key, panel in list(self.dock_panels.items()):
            plot = self._panel_plots.get(key)
            if plot is not None and key not in self.floating_graphs:
                plot.setParent(None)
            panel.setParent(None)
            panel.deleteLater()
        self.dock_panels.clear()
        self._panel_plots.clear()
        while self.dock_host.count():
            child = self.dock_host.widget(0)
            child.setParent(None)
            child.deleteLater()
        self._split_rows.clear()
        self._layout_splitters.clear()

    def _destroy_group_widget(self, group):
        """Удаляет объединённую панель (её графики остаются в своих ячейках)."""
        widget = self.group_widgets.pop(group, None)
        for store in (self.group_curves, self.group_cursor_lines, self.group_points,
                      self.group_export_lines, self.group_overlays, self.group_axes,
                      self.group_members_key, self.group_y_base):
            store.pop(group, None)
        if widget is None:
            return
        self._clear_mode_items(widget)
        self._manual_sync_lines.pop(widget, None)
        self._mode_label_hooks.discard(id(widget.getViewBox()))
        try:
            widget.setParent(None)
            widget.deleteLater()
        except RuntimeError:
            pass

    def _group_view_box(self, group, name):
        """ViewBox, в котором нарисован параметр объединённой панели (у каждого своя шкала Y)."""
        overlay = self.group_overlays.get(group, {}).get(name)
        if overlay is not None:
            return overlay
        widget = self.group_widgets.get(group)
        return widget.getViewBox() if widget is not None else None

    def _get_group_plot(self, group, members):
        """Объединённая панель: общая ось X, у каждого графика своя шкала Y.

        Первый график рисуется в основном ViewBox (шкала слева), остальные — в
        собственных OverlayViewBox со шкалами справа. Набор шкал зависит от состава
        группы, поэтому при его изменении панель собирается заново.
        """
        if len(members) == 1:
            return self.plot_widgets[members[0]]
        key = tuple(members)
        if self.group_members_key.get(group) not in (None, key):
            self._destroy_group_widget(group)
        widget = self.group_widgets.get(group)
        if widget is None:
            widget = self._build_group_widget(group, members)
        for name in members:
            data = self.plot_data[name]
            curve = self.group_curves[group][name]
            curve.setData(data['x_display'], data['y_display'])
            curve.setPen(pg.mkPen(self.plot_colors[name], width=2))
        self._focus_group_y(group, members)
        return widget

    def _build_group_widget(self, group, members):
        first = members[0]
        left_axis = ParameterAxis(first, self._get_y_affine, orientation='left',
                                  get_mode_labels=self._mode_labels_for)
        left_axis.width_peers = lambda axis=left_axis: self._aligned_left_axes(axis)
        left_axis.setLabel(text=first)
        time_axis = TimeAxis(
            get_time_type=lambda: self.time_type_combo.currentText(),
            get_time_offset=lambda: self.time_offset,
            has_custom_x_transform=self._has_custom_x_transform,
            orientation='bottom',
        )
        main_vb = CellViewBox()
        widget = pg.PlotWidget(viewBox=main_vb, axisItems={'left': left_axis, 'bottom': time_axis})
        plot_item = widget.getPlotItem()
        plot_item.buttonsHidden = True
        widget.setBackground('w')
        widget.showGrid(x=True, y=True, alpha=0.3)
        widget.setLabel('bottom', 'Время')
        main_vb.disableAutoRange()
        # Новая панель сразу получает текущий диапазон X (он синхронизирован во всех
        # ячейкам). Иначе у неё остаётся диапазон по умолчанию 0..1: если объединены
        # все графики, она единственная видимая, становится «ведущей» при синхронизации,
        # и графики уезжают из поля зрения.
        reference = self.view_boxes.get(first)
        if reference is not None:
            x0, x1 = reference.viewRange()[0]
            self._x_sync_guard = True
            try:
                main_vb.setXRange(x0, x1, padding=0)
            finally:
                self._x_sync_guard = False
        main_vb.sigXRangeChanged.connect(self._on_view_x_range_changed)
        main_vb.sigYRangeChanged.connect(lambda *_args, g=group: self._on_group_main_y_changed(g))
        main_vb.y_delegate = lambda g=group: self._group_y_delegate(g)
        legend = widget.addLegend()
        widget.scene().sigMouseMoved.connect(self.on_mouse_moved)
        widget.scene().sigMouseClicked.connect(self.on_mouse_clicked)

        overlays, axes, curves, points = {}, {first: left_axis}, {}, {}
        for name in members[1:]:
            overlay = OverlayViewBox()
            overlay.setZValue(-10)      # под основным ViewBox: мышь обрабатывает основной
            widget.scene().addItem(overlay)
            overlay.disableAutoRange()
            overlay.sigYRangeChanged.connect(lambda *_args, g=group: self._on_group_overlay_y_changed(g))
            axis = ParameterAxis(name, self._get_y_affine, orientation='right',
                                 get_mode_labels=self._mode_labels_for)
            axis.setLabel(text=name)
            axis.setWidth(GROUP_AXIS_WIDTH)
            axis.linkToView(overlay)
            plot_item.layout.addItem(axis, 2, plot_item.layout.columnCount())
            overlays[name] = overlay
            axes[name] = axis

        # Ось X шкал копируется по значению: связь setXLink работает по пикселям, и
        # из-за разницы в полпикселя между прямоугольниками графики слегка расходились.
        def update_overlays(*_args, vb=main_vb, items=overlays):
            x0, x1 = vb.viewRange()[0]
            for overlay in items.values():
                overlay.setGeometry(vb.sceneBoundingRect())
                overlay.setXRange(x0, x1, padding=0)
        main_vb.sigResized.connect(update_overlays)
        main_vb.sigXRangeChanged.connect(update_overlays)
        update_overlays()

        for name in members:
            color = self.plot_colors[name]
            target = overlays.get(name, main_vb)
            curve = pg.PlotDataItem(pen=pg.mkPen(color, width=2), name=name,
                                    **self._curve_style(name))
            target.addItem(curve)
            legend.addItem(curve, name)
            point = pg.ScatterPlotItem([0], [0], pen=pg.mkPen(color, width=2),
                                       brush=pg.mkBrush(color), size=9, symbol='o')
            point.setVisible(False)
            target.addItem(point, ignoreBounds=True)
            curves[name] = curve
            points[name] = point
            axes[name].setPen(pg.mkPen(color, width=1))
            axes[name].setTextPen(pg.mkPen(color, width=1))

        cursor_line = pg.InfiniteLine(angle=90, movable=False, pen=pg.mkPen('#000000', width=1))
        cursor_line.setVisible(False)
        widget.addItem(cursor_line, ignoreBounds=True)
        export_lines = (
            pg.InfiniteLine(angle=90, movable=False,
                            pen=pg.mkPen((120, 120, 120), width=1, style=Qt.DashLine)),
            pg.InfiniteLine(angle=90, movable=False, pen=pg.mkPen((0, 140, 0), width=2)),
            pg.InfiniteLine(angle=90, movable=False, pen=pg.mkPen((180, 0, 0), width=2)),
        )
        for line in export_lines:
            line.setVisible(False)
            widget.addItem(line, ignoreBounds=True)

        self.group_widgets[group] = widget
        self.group_curves[group] = curves
        self.group_points[group] = points
        self.group_cursor_lines[group] = cursor_line
        self.group_export_lines[group] = export_lines
        self.group_overlays[group] = overlays
        self.group_axes[group] = axes
        self.group_members_key[group] = tuple(members)
        return widget

    def _remember_group_y(self, group):
        """Запоминает соответствие шкал Y панели для пропорционального зума/сдвига."""
        widget = self.group_widgets.get(group)
        if widget is None:
            return
        self.group_y_base[group] = (
            tuple(widget.getViewBox().viewRange()[1]),
            {name: tuple(vb.viewRange()[1]) for name, vb in self.group_overlays.get(group, {}).items()},
        )

    def _group_y_delegate(self, group):
        """ViewBox, к которому относятся операции по Y (Shift) в объединённой панели.

        Если активный график — в этой панели, зум и сдвиг по Y меняют только его
        шкалу: у каждого графика панели своя ось Y. Иначе (None) — все шкалы
        панели пропорционально.
        """
        if self.active_plot in self._members(group):
            return self._group_view_box(group, self.active_plot)
        return None

    def _on_group_overlay_y_changed(self, group):
        if not self._group_y_guard:
            self._remember_group_y(group)

    def _on_group_main_y_changed(self, group):
        """Зум/сдвиг по Y основной шкалы панели.

        Меняет только первый график, если он активный или тянут его шкалу; иначе
        переносится на все шкалы панели пропорционально.
        """
        if self._group_y_guard:
            return
        base = self.group_y_base.get(group)
        widget = self.group_widgets.get(group)
        if base is None or widget is None:
            return
        members = self._members(group)
        if widget.getViewBox().axis_event or (members and self.active_plot == members[0]):
            self._remember_group_y(group)
            return
        (m0, m1), overlay_base = base
        span = m1 - m0
        if abs(span) < 1e-300:
            return
        n0, n1 = widget.getViewBox().viewRange()[1]
        f0, f1 = (n0 - m0) / span, (n1 - m0) / span
        self._group_y_guard = True
        try:
            for name, overlay in self.group_overlays.get(group, {}).items():
                if name in overlay_base:
                    o0, o1 = overlay_base[name]
                    overlay.setYRange(o0 + f0 * (o1 - o0), o0 + f1 * (o1 - o0), padding=0)
        finally:
            self._group_y_guard = False
        self._remember_group_y(group)

    def _sync_dock_panels(self):
        """Восстанавливает панели из сохранённого дерева горизонтальных/вертикальных splitters."""
        names = list(self.plot_data)
        self.graph_order = [n for n in self.graph_order if n in names]
        self.graph_order.extend(n for n in names if n not in self.graph_order)
        groups = []
        for name in self.graph_order:
            group = self._group_of(name)
            if group not in groups and group not in self.floating_graphs:
                groups.append(group)

        # Панели групп, в которых осталось меньше двух графиков, больше не нужны.
        for group in list(self.group_widgets):
            if len(self._members(group)) < 2:
                self._destroy_group_widget(group)

        self.splitter_layout = self._flatten_layout(
            self._prune_layout_tree(self.splitter_layout, set(groups)))
        existing_groups = set(self._layout_group_order(self.splitter_layout))
        for group in groups:
            if group not in existing_groups:
                if self.splitter_layout is None:
                    self.splitter_layout = group
                elif (isinstance(self.splitter_layout, dict)
                      and self.splitter_layout.get('orientation') == 'vertical'):
                    # Новый график — ещё одна строка общей стопки, размером со среднюю.
                    sizes = list(self.splitter_layout.get('sizes', []))
                    count = len(self.splitter_layout['children'])
                    if len(sizes) != count:
                        sizes = [1] * count
                    sizes.append(max(1, int(round(sum(sizes) / count))))
                    self.splitter_layout = {
                        'orientation': 'vertical',
                        'sizes': sizes,
                        'children': list(self.splitter_layout['children']) + [group],
                    }
                else:
                    self.splitter_layout = {
                        'orientation': 'vertical',
                        'sizes': [1, 1],
                        'children': [self.splitter_layout, group],
                    }
                existing_groups.add(group)

        self._clear_splitters()
        if not groups:
            self.splitter_layout = None
            return

        def add_node(parent_splitter, node):
            if isinstance(node, dict):
                orientation = Qt.Horizontal if node.get('orientation') == 'horizontal' else Qt.Vertical
                parent_splitter.setOrientation(orientation)
                children = node.get('children', [])
                for child in children:
                    if isinstance(child, dict):
                        child_splitter = QSplitter(parent_splitter.orientation(), parent_splitter)
                        child_splitter.setChildrenCollapsible(False)
                        parent_splitter.addWidget(child_splitter)
                        self._layout_splitters.append((child_splitter, child))
                        add_node(child_splitter, child)
                    else:
                        add_node(parent_splitter, child)
                sizes = node.get('sizes', [])
                if len(sizes) == len(children):
                    parent_splitter.setSizes([max(1, int(size)) for size in sizes])
                else:
                    parent_splitter.setSizes([1] * len(children))
                parent_splitter.splitterMoved.connect(
                    lambda _position, _index, splitter=parent_splitter, layout_node=node:
                    layout_node.update({'sizes': splitter.sizes()})
                )
                # Края панелей сдвинулись: колонки для выравнивания шкал могли измениться.
                parent_splitter.splitterMoved.connect(
                    lambda *_args: QTimer.singleShot(0, self._realign_left_axes))
                return

            group = node
            members = self._members(group)
            if not members:
                return
            plot = self._get_group_plot(group, members)
            panel = GraphPanel(group, self, plot)
            panel.findChild(GraphHeader).setText(' + '.join(members))
            parent_splitter.addWidget(panel)
            self.dock_panels[group] = panel
            self._panel_plots[group] = plot

        self.dock_host.setChildrenCollapsible(False)
        add_node(self.dock_host, self.splitter_layout)
        if isinstance(self.splitter_layout, str):
            self.dock_host.setSizes([1])
        elif self.splitter_layout.get('orientation') == 'vertical':
            self.dock_host.setSizes([max(1, int(size)) for size in
                                     self.splitter_layout.get('sizes', [1] * self.dock_host.count())])
        self._collect_panel_lines()
        self._sync_x_links()
        QTimer.singleShot(0, self._realign_left_axes)  # после того как панели станут видимыми
        if self.manual_sync_marker is not None:
            self.show_manual_sync_marker(self.manual_sync_marker)
        self.refresh_mode_decorations()

    def _collect_panel_lines(self):
        """Курсор и линии экспорта всех панелей — и в главном окне, и в отдельных окнах.

        Раньше набор собирался только из панелей главного окна: в вынесенных в
        отдельное окно графиках линия курсора «застывала», а у объединённых панелей
        не было линий экспорта.
        """
        stores = {
            'cursor': self.cell_cursor_lines,
            'preview': self.cell_export_preview_lines,
            'start': self.cell_export_start_lines,
            'end': self.cell_export_end_lines,
        }
        result = {kind: {} for kind in stores}
        groups = []
        for name in self.graph_order:
            group = self._group_of(name)
            if name in self.plot_data and group not in groups:
                groups.append(group)
        for group in groups:
            members = self._members(group)
            if len(members) > 1 and group in self.group_widgets:
                result['cursor'][group] = self.group_cursor_lines[group]
                preview, start, end = self.group_export_lines[group]
                result['preview'][group] = preview
                result['start'][group] = start
                result['end'][group] = end
            elif members:
                for kind, cell_store in stores.items():
                    if members[0] in cell_store:
                        result[kind][members[0]] = cell_store[members[0]]
        # Линии убранных из набора панелей не должны оставаться видимыми.
        for old in (self.cursor_lines, self.export_preview_lines,
                    self.export_start_lines, self.export_end_lines):
            for line in old.values():
                try:
                    line.setVisible(False)
                except RuntimeError:
                    pass
        self.cursor_lines = result['cursor']
        self.export_preview_lines = result['preview']
        self.export_start_lines = result['start']
        self.export_end_lines = result['end']
        self.cursor_line = next(iter(self.cursor_lines.values()), None)
        self.export_preview_line = next(iter(self.export_preview_lines.values()), None)
        self.export_start_line = next(iter(self.export_start_lines.values()), None)
        self.export_end_line = next(iter(self.export_end_lines.values()), None)
        self._update_export_lines()

    def request_close_group(self, group):
        """Кнопка ✕ на панели: просим MainWindow снять все графики панели."""
        for name in list(self._members(group)) or [group]:
            self.plot_close_requested.emit(name)

    def place_parameter(self, name, target, zone):
        """Переносит отдельный параметр в зону целевой панели (используется при drop из дерева)."""
        if self.display_mode != 'dock' or name not in self.plot_data:
            return
        if self._group_of(name) == target and zone == 'center':
            return
        if len(self._members(self._group_of(name))) > 1:
            # Параметр сначала отделяем от его прежней панели.
            renamed = self._split_selected([name])
            target = renamed.get(target, target)
            self._clear_splitters()
            self._sync_dock_panels()
        if target not in {self._group_of(n) for n in self.plot_data}:
            return
        self.move_graph_to_zone(self._group_of(name), target, zone)

    # Перетаскивание параметра на пустое место области графиков — добавить в конец.
    def dragEnterEvent(self, event):
        if event.mimeData().hasFormat(PARAM_MIME):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragMoveEvent(self, event):
        if event.mimeData().hasFormat(PARAM_MIME):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event):
        if not event.mimeData().hasFormat(PARAM_MIME):
            event.ignore()
            return
        parameter = bytes(event.mimeData().data(PARAM_MIME)).decode('utf-8')
        event.acceptProposedAction()
        QTimer.singleShot(0, lambda: self.parameter_drop_requested.emit(parameter, '', ''))

    def _layout_group_order(self, node):
        if node is None:
            return []
        if isinstance(node, str):
            return [node]
        ordered = []
        for child in node.get('children', []):
            ordered.extend(self._layout_group_order(child))
        return ordered

    def _prune_layout_tree(self, node, valid_groups):
        if node is None:
            return None
        if isinstance(node, str):
            return node if node in valid_groups else None

        children = node.get('children', [])
        sizes = node.get('sizes', [])
        kept_children = []
        kept_sizes = []
        for index, child in enumerate(children):
            kept = self._prune_layout_tree(child, valid_groups)
            if kept is not None:
                kept_children.append(kept)
                kept_sizes.append(sizes[index] if index < len(sizes) else 1)
        if not kept_children:
            return None
        if len(kept_children) == 1:
            return kept_children[0]
        return {
            'orientation': node.get('orientation', 'vertical'),
            'sizes': kept_sizes,
            'children': kept_children,
        }

    def _remove_layout_group(self, node, group):
        if node is None or isinstance(node, str):
            return None if node == group else node
        children = node.get('children', [])
        sizes = node.get('sizes', [])
        kept_children = []
        kept_sizes = []
        for index, child in enumerate(children):
            kept = self._remove_layout_group(child, group)
            if kept is not None:
                kept_children.append(kept)
                kept_sizes.append(sizes[index] if index < len(sizes) else 1)
        if not kept_children:
            return None
        if len(kept_children) == 1:
            return kept_children[0]
        return {
            'orientation': node.get('orientation', 'vertical'),
            'sizes': kept_sizes,
            'children': kept_children,
        }

    def _flatten_layout(self, node):
        """Убирает вложенные узлы той же ориентации: их панели становятся соседями.

        Без этого ряд из трёх графиков хранился как «ряд из (ряда из двух) и
        одного», и панели получали доли 1/4, 1/4, 1/2.
        """
        if node is None or isinstance(node, str):
            return node
        orientation = node.get('orientation', 'vertical')
        children = node.get('children', [])
        sizes = list(node.get('sizes', []))
        if len(sizes) != len(children):
            sizes = [1] * len(children)
        flat_children, flat_sizes = [], []
        for child, size in zip(children, sizes):
            child = self._flatten_layout(child)
            if isinstance(child, dict) and child.get('orientation', 'vertical') == orientation:
                inner = child.get('sizes', [])
                if len(inner) != len(child['children']):
                    inner = [1] * len(child['children'])
                total = float(sum(inner)) or 1.0
                for grandchild, part in zip(child['children'], inner):
                    flat_children.append(grandchild)
                    flat_sizes.append(size * part / total)
            else:
                flat_children.append(child)
                flat_sizes.append(size)
        if len(flat_children) == 1:
            return flat_children[0]
        total = float(sum(flat_sizes)) or 1.0
        flat_sizes = [max(1, int(round(size * 1000 / total))) for size in flat_sizes]
        return {'orientation': orientation, 'sizes': flat_sizes, 'children': flat_children}

    def _insert_layout_group(self, node, target, source, orientation, before):
        if isinstance(node, dict) and node.get('orientation', 'vertical') == orientation \
                and target in node.get('children', []):
            # Цель уже стоит в ряду/столбце нужной ориентации — добавляем в него же,
            # все панели получают равные доли.
            children = list(node['children'])
            index = children.index(target)
            children.insert(index if before else index + 1, source)
            return {'orientation': orientation, 'sizes': [1] * len(children), 'children': children}, True
        if isinstance(node, str):
            if node != target:
                return node, False
            children = [source, node] if before else [node, source]
            return {
                'orientation': orientation,
                'sizes': [1, 1],
                'children': children,
            }, True

        if node is None:
            return None, False
        children = list(node.get('children', []))
        for index, child in enumerate(children):
            replacement, found = self._insert_layout_group(
                child, target, source, orientation, before
            )
            if found:
                children[index] = replacement
                return {
                    'orientation': node.get('orientation', 'vertical'),
                    'sizes': list(node.get('sizes', [1] * len(children))),
                    'children': children,
                }, True
        return node, False

    def move_graph_to_zone(self, source, target, zone):
        """Объединяет или перемещает панель относительно целевой панели."""
        if source == target or zone not in ('center', 'left', 'right', 'top', 'bottom'):
            return
        source_members = self._members(source)
        target_members = self._members(target)
        if not source_members or not target_members:
            return

        if zone == 'center':
            for name in source_members:
                self.graph_groups[name] = target
            self.splitter_layout = self._remove_layout_group(self.splitter_layout, source)
        else:
            self.splitter_layout = self._remove_layout_group(self.splitter_layout, source)
            orientation = 'horizontal' if zone in ('left', 'right') else 'vertical'
            before = zone in ('left', 'top')
            self.splitter_layout, inserted = self._insert_layout_group(
                self.splitter_layout, target, source, orientation, before
            )
            if not inserted:
                return
        self.splitter_layout = self._flatten_layout(self.splitter_layout)

        group_order = self._layout_group_order(self.splitter_layout)
        ordered_names = [
            name for group in group_order for name in self._members(group)
        ]
        self.graph_order = ordered_names + [
            name for name in self.graph_order if name not in ordered_names
        ]
        self._normalize_groups()
        self._clear_splitters()
        self._sync_dock_panels()

    def get_splitter_layout(self):
        """Возвращает сериализуемую копию дерева панелей и размеров splitters."""
        def clone(node):
            if node is None or isinstance(node, str):
                return node
            return {
                'orientation': node.get('orientation', 'vertical'),
                'sizes': list(node.get('sizes', [])),
                'children': [clone(child) for child in node.get('children', [])],
            }
        return clone(self.splitter_layout)

    def set_splitter_layout(self, layout):
        """Устанавливает сохранённое дерево; панели будут построены при синхронизации."""
        self.splitter_layout = layout

    def get_view_ranges(self):
        """Собирает текущие границы осей для конфигурации."""
        ranges = {}
        if self.common_view_box is not None:
            x_range, y_range = self.common_view_box.viewRange()
            ranges['__common__'] = {'x': list(x_range), 'y': list(y_range)}
        for name, view_box in self.view_boxes.items():
            x_range, y_range = view_box.viewRange()
            ranges[name] = {'x': list(x_range), 'y': list(y_range)}
        for group, widget in self.group_widgets.items():
            x_range, y_range = widget.getViewBox().viewRange()
            ranges[f'group:{group}'] = {'x': list(x_range), 'y': list(y_range)}
            for name, overlay in self.group_overlays.get(group, {}).items():
                ranges[f'group:{group}:{name}'] = {'x': list(x_range), 'y': list(overlay.viewRange()[1])}
        return ranges

    def apply_view_ranges(self, ranges):
        """Применяет сохранённые границы после построения всех графиков."""
        if not isinstance(ranges, dict):
            return
        targets = {}
        if self.common_view_box is not None:
            targets['__common__'] = self.common_view_box
        targets.update(self.view_boxes)
        targets.update({
            f'group:{group}': widget.getViewBox()
            for group, widget in self.group_widgets.items()
        })
        # Свои шкалы Y объединённых панелей — после основной (она пересчитывает их пропорционально).
        for group in self.group_widgets:
            for name, overlay in self.group_overlays.get(group, {}).items():
                targets[f'group:{group}:{name}'] = overlay
        for key, view_box in targets.items():
            saved = ranges.get(key)
            if not isinstance(saved, dict):
                continue
            x_range = saved.get('x')
            y_range = saved.get('y')
            if (
                isinstance(x_range, (list, tuple)) and len(x_range) == 2
                and isinstance(y_range, (list, tuple)) and len(y_range) == 2
            ):
                try:
                    view_box.disableAutoRange()
                    view_box.setRange(
                        xRange=[float(x_range[0]), float(x_range[1])],
                        yRange=[float(y_range[0]), float(y_range[1])],
                        padding=0,
                    )
                except (TypeError, ValueError):
                    continue
        for group in self.group_widgets:
            self._remember_group_y(group)
        self.update_gps_date_label()

    def _swap_graphs(self, source, target):
        if source == target:
            return
        a = self._members(source)
        b = self._members(target)
        if not a or not b:
            return
        indices = [self.graph_order.index(n) for n in a + b]
        positions = sorted(indices)
        sequence = b + a if min(self.graph_order.index(n) for n in a) < min(self.graph_order.index(n) for n in b) else a + b
        for pos, name in zip(positions, sequence):
            self.graph_order[pos] = name
        self._clear_splitters()
        self._sync_dock_panels()

    def _detach_graph(self, group):
        if group in self.floating_graphs or group not in self.dock_panels:
            return
        plot = self._panel_plots[group]
        plot.setParent(None)
        window = GraphWindow(' + '.join(self._members(group)), self, plot)
        window.name = group
        self.floating_graphs[group] = window
        self._clear_splitters()
        self._sync_dock_panels()
        window.show()

    def _attach_graph(self, group):
        window = self.floating_graphs.pop(group, None)
        if window is None:
            return
        plot = self.group_widgets.get(group)
        if plot is None and group in self.plot_widgets:
            plot = self.plot_widgets[group]
        if plot is not None:
            plot.setParent(None)
        self._clear_splitters()
        self._sync_dock_panels()

    def show_all_graphs(self):
        for window in self.floating_graphs.values():
            window.show()
            window.raise_()

    def reset_graph_layout(self):
        for window in list(self.floating_graphs.values()):
            window.close()
        self.graph_order = list(self.plot_data)
        self.splitter_layout = None
        self._clear_splitters()
        if self.display_mode == 'dock':
            self._sync_dock_panels()

    def merge_graphs_dialog(self):
        """Выбрать произвольные 2–N кривых и поместить их в одну панель."""
        if len(self.plot_data) < 2:
            QMessageBox.information(self, 'Объединение', 'Добавьте хотя бы два графика.')
            return
        dialog = QDialog(self)
        dialog.setWindowTitle('Объединить графики')
        layout = QVBoxLayout(dialog)
        layout.addWidget(QLabel('Выберите 2 или больше параметров:\nCtrl + щелчок — добавить, Shift + щелчок — диапазон.'))
        listing = QListWidget(dialog)
        # Обычный щелчок выбирает один пункт, Ctrl — добавляет/снимает, Shift — диапазон.
        listing.setSelectionMode(QAbstractItemView.ExtendedSelection)
        for name in self.graph_order:
            if name in self.plot_data:
                listing.addItem(name)
        layout.addWidget(listing)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        if dialog.exec_() != QDialog.Accepted:
            return
        selected = [item.text() for item in listing.selectedItems()]
        if len(selected) < 2:
            QMessageBox.warning(self, 'Объединение', 'Выберите не менее двух параметров.')
            return
        group = self._group_of(selected[0])
        # Если один из выбранных параметров уже в группе, переносим всю его группу.
        affected = {self._group_of(n) for n in selected}
        for name in list(self.plot_data):
            if self._group_of(name) in affected:
                self.graph_groups[name] = group
        self._refresh_group_layout()

    def split_graphs_dialog(self):
        groups = {}
        for name in self.plot_data:
            groups.setdefault(self._group_of(name), []).append(name)
        choices = [name for name in self.graph_order
                   if name in self.plot_data and len(groups.get(self._group_of(name), [])) > 1]
        if not choices:
            QMessageBox.information(self, 'Разделение', 'Нет объединённых графиков.')
            return
        dialog = QDialog(self)
        dialog.setWindowTitle('Разделить графики')
        layout = QVBoxLayout(dialog)
        layout.addWidget(QLabel('Выберите параметры, которые нужно отделить:\nCtrl + щелчок — добавить, Shift + щелчок — диапазон.'))
        listing = QListWidget(dialog)
        # Обычный щелчок выбирает один пункт, Ctrl — добавляет/снимает, Shift — диапазон.
        listing.setSelectionMode(QAbstractItemView.ExtendedSelection)
        for name in choices:
            members = self._members(self._group_of(name))
            item = QListWidgetItem(f'{name}    (панель: {" + ".join(members)})')
            item.setData(Qt.UserRole, name)
            listing.addItem(item)
        layout.addWidget(listing)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        if dialog.exec_() != QDialog.Accepted:
            return
        selected = [item.data(Qt.UserRole) for item in listing.selectedItems()]
        if selected:
            self._split_selected(selected)
            self._refresh_group_layout()

    def _split_selected(self, selected):
        """Отделяет выбранные параметры от их групп; возвращает {старая группа: новая}.

        Идентификатор группы совпадает с именем одного из её параметров. Раньше,
        если отделялся именно он, остальные графики продолжали ссылаться на него и
        «утаскивали» его обратно в группу: группа из двух не разделялась, а из трёх
        распадалась неправильно. Теперь оставшиеся графики получают новый
        идентификатор, а панель остаётся на своём месте в раскладке.
        """
        selected = [name for name in selected if name in self.plot_data]
        renamed = {}
        for group in {self._group_of(name) for name in selected}:
            members = self._members(group)
            rest = [name for name in members if name not in selected]
            new_group = group if group in rest else (rest[0] if rest else None)
            for name in rest:
                self.graph_groups[name] = new_group
            if new_group is not None and new_group != group:
                renamed[group] = new_group
                self.splitter_layout = self._rename_layout_group(self.splitter_layout, group, new_group)
                window = self.floating_graphs.pop(group, None)
                if window is not None:
                    window.name = new_group
                    self.floating_graphs[new_group] = window
        for name in selected:
            self.graph_groups[name] = name
        self._normalize_groups()
        return renamed

    def _rename_layout_group(self, node, old, new):
        if node is None or isinstance(node, str):
            return new if node == old else node
        return {
            'orientation': node.get('orientation', 'vertical'),
            'sizes': list(node.get('sizes', [])),
            'children': [self._rename_layout_group(child, old, new) for child in node.get('children', [])],
        }

    def _normalize_groups(self):
        groups = {}
        for name in self.plot_data:
            groups.setdefault(self._group_of(name), []).append(name)
        for key, members in groups.items():
            if key not in members:
                for name in members:
                    self.graph_groups[name] = members[0]

    def _refresh_group_layout(self):
        for window in list(self.floating_graphs.values()):
            window.close()
        self._clear_splitters()
        if self.display_mode == 'dock':
            self._sync_dock_panels()

    def _get_grid_shape(self, count):
        """Возвращает размеры сетки по количеству графиков."""
        if count <= 1:
            return 1, 1
        if count == 2:
            return 2, 1
        if count == 3:
            return 3, 1
        if count == 4:
            return 2, 2
        if count <= 6:
            return 3, 2
        return 3, 3

    def _clear_grid_layout(self):
        """Очищает layout сетки, не удаляя сами виджеты графиков."""
        while self.grid_layout.count():
            item = self.grid_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.setParent(None)

        # QGridLayout запоминает stretch строк/колонок даже после удаления виджетов.
        # Поэтому при переходе из сетки 2x2/3x3 в режим одной области пустые
        # строки/колонки могли продолжать занимать место, а общий график оставался
        # размером с одну бывшую ячейку. Перед новой раскладкой всё обнуляем.
        for row in range(9):
            self.grid_layout.setRowStretch(row, 0)
            self.grid_layout.setRowMinimumHeight(row, 0)

        for col in range(9):
            self.grid_layout.setColumnStretch(col, 0)
            self.grid_layout.setColumnMinimumWidth(col, 0)

    def _rebuild_grid(self):
        """Перестраивает расположение ячеек при изменении числа графиков."""
        if not self._is_cell_mode():
            return

        self._clear_grid_layout()

        names = list(self.plot_data.keys())
        rows, cols = self._get_grid_shape(len(names))

        for row in range(3):
            self.grid_layout.setRowStretch(row, 0)
        for col in range(3):
            self.grid_layout.setColumnStretch(col, 0)

        for index, name in enumerate(names):
            row = index // cols
            col = index % cols
            self.grid_layout.addWidget(self.plot_widgets[name], row, col)
            self.grid_layout.setRowStretch(row, 1)
            self.grid_layout.setColumnStretch(col, 1)

        self._sync_x_links()
        self._update_axis_labels()

    def _panel_edges(self, widget):
        """(левый, правый) край панели в координатах главного окна; None, если не видна."""
        try:
            if not widget.isVisible() or widget.window() is not self.window():
                return None
            left = widget.mapTo(self.window(), QPoint(0, 0)).x()
        except RuntimeError:
            return None
        return left, left + widget.width()

    @staticmethod
    def _same_edge(a, b):
        return abs(a - b) <= 2

    def _same_column(self, a, b):
        return self._same_edge(a[0], b[0]) and self._same_edge(a[1], b[1])

    def _aligned_left_axes(self, axis=None):
        """Левые оси видимых панелей той же колонки (те же левый и правый края), что и axis.

        Раньше выравнивались все видимые панели: узкой панели, стоящей рядом с
        широкой, навязывались чужие поля под шкалы, и её область построения сжималась.
        """
        if not self._is_cell_mode():
            return []
        widgets = [(self.plot_widgets[name], self.left_axes.get(name)) for name in self.plot_widgets]
        widgets += [(w, w.getPlotItem().getAxis('left')) for g, w in self.group_widgets.items()
                    if len(self._members(g)) > 1]
        entries = []
        for widget, item in widgets:
            if item is None or not isinstance(item, AlignedWidthMixin):
                continue
            edges = self._panel_edges(widget)
            if edges is not None:
                entries.append((item, edges))
        if axis is None:
            return [item for item, _ in entries]
        own = next((edges for item, edges in entries if item is axis), None)
        if own is None:
            return []
        return [item for item, edges in entries if self._same_column(edges, own)]

    def _realign_left_axes(self):
        axes = self._aligned_left_axes()
        for axis in axes:
            axis.natural_width = axis._natural_width()
        for axis in axes:
            axis.apply_aligned_width()
        self._realign_right_reserve()

    def _realign_right_reserve(self):
        """Выравнивает правый край областей построения панелей главного окна.

        У объединённой панели справа стоят шкалы Y её графиков. Чтобы один и тот же
        момент времени оставался на одной вертикали во всей стопке панелей, у панелей
        с меньшим числом шкал справа добавляется пустое место той же ширины.
        """
        if not self._is_cell_mode():
            return
        entries = []
        for name, widget in self.plot_widgets.items():
            entries.append((widget, []))
        for group, widget in self.group_widgets.items():
            if len(self._members(group)) > 1:
                extra = [self.group_axes[group][n] for n in self._members(group)[1:]
                         if n in self.group_axes.get(group, {})]
                entries.append((widget, extra))
        visible = []
        for widget, extra in entries:
            edges = self._panel_edges(widget)
            if edges is not None:
                visible.append((widget, extra, edges))
        if not visible:
            return
        # Запас добавляется только относительно панелей той же колонки (те же края).
        for widget, extra, own in visible:
            most = max(len(other) for _, other, edges in visible if self._same_column(edges, own))
            reserve = (most - len(extra)) * GROUP_AXIS_WIDTH
            plot_item = widget.getPlotItem()
            if extra:
                plot_item.hideAxis('right')
                for axis in extra[:-1]:
                    axis.setWidth(GROUP_AXIS_WIDTH)
                extra[-1].setWidth(GROUP_AXIS_WIDTH + reserve)
            elif reserve > 0:
                plot_item.showAxis('right')
                spacer = plot_item.getAxis('right')
                spacer.setStyle(showValues=False, tickLength=0)
                spacer.setPen(pg.mkPen(None))
                spacer.setWidth(reserve)
            else:
                plot_item.hideAxis('right')

    def _x_synced_view_boxes(self):
        """Все ViewBox режима панелей: ячейки и объединённые панели."""
        boxes = list(self.view_boxes.values())
        for group, widget in self.group_widgets.items():
            if len(self._members(group)) > 1:
                boxes.append(widget.getViewBox())
        return boxes

    def _visible_view_box(self):
        for view_box in self._x_synced_view_boxes():
            widget = view_box.getViewWidget()
            if widget is not None and widget.isVisible():
                return view_box
        boxes = self._x_synced_view_boxes()
        return boxes[0] if boxes else None

    def _on_view_x_range_changed(self, view_box, x_range):
        """Любая панель сдвинута/отмасштабирована по X — тот же диапазон во всех остальных.

        Раньше использовался setXLink, но pyqtgraph выравнивает связанные графики по
        экранным пикселям: у панелей разной ширины (рядом по горизонтали) диапазоны
        расходились, а объединённые панели не были связаны вовсе.
        """
        if self._x_sync_guard or not self._is_cell_mode():
            return
        self._x_sync_guard = True
        try:
            x0, x1 = float(x_range[0]), float(x_range[1])
            for other in self._x_synced_view_boxes():
                if other is not view_box:
                    other.setXRange(x0, x1, padding=0)
        finally:
            self._x_sync_guard = False
        self.update_gps_date_label()

    def _sync_x_links(self):
        """Выравнивает все панели по X относительно видимой «ведущей» панели."""
        for view_box in self._x_synced_view_boxes():
            # pyqtgraph может сам включить авто-диапазон после добавления кривой.
            view_box.disableAutoRange(axis=pg.ViewBox.XAxis)
            view_box.disableAutoRange(axis=pg.ViewBox.YAxis)
            view_box.setXLink(None)
        self.master_view_box = self._visible_view_box()
        if self.master_view_box is not None:
            self._on_view_x_range_changed(self.master_view_box, self.master_view_box.viewRange()[0])

    def _update_axis_labels(self):
        """Обновляет подписи осей в текущем режиме отображения."""
        bottom_label = 'Display X' if self._has_custom_x_transform() else 'Время'

        if self._is_cell_mode():
            for name, plot_widget in self.plot_widgets.items():
                plot_widget.setLabel('left', name)
                plot_widget.setLabel('bottom', bottom_label)
        elif self.common_plot_widget is not None:
            self.common_plot_widget.setLabel('left', 'Общая шкала')
            self.common_plot_widget.setLabel('bottom', bottom_label)

    def _create_plot_cell(self, parameter_name, color):
        """Создаёт отдельную ячейку для параметра."""
        left_axis = ParameterAxis(parameter_name, self._get_y_affine, orientation='left',
                                  get_mode_labels=self._mode_labels_for)
        left_axis.width_peers = lambda axis=left_axis: self._aligned_left_axes(axis)
        left_axis.setLabel(text=parameter_name)
        left_axis.setPen(pg.mkPen(color, width=1))
        left_axis.setTextPen(pg.mkPen(color, width=1))

        time_axis = TimeAxis(
            get_time_type=lambda: self.time_type_combo.currentText(),
            get_time_offset=lambda: self.time_offset,
            has_custom_x_transform=self._has_custom_x_transform,
            orientation='bottom',
        )

        view_box = CellViewBox()
        plot_widget = pg.PlotWidget(
            viewBox=view_box,
            axisItems={'left': left_axis, 'bottom': time_axis},
        )

        plot_widget.getPlotItem().buttonsHidden = True # убрать а
        plot_widget.setBackground('w')
        plot_widget.showGrid(x=True, y=True, alpha=0.3)
        view_box.disableAutoRange(axis=pg.ViewBox.XAxis)
        view_box.disableAutoRange(axis=pg.ViewBox.YAxis)
        plot_widget.setLabel('left', parameter_name)
        plot_widget.setLabel('bottom', 'Время')
        plot_widget.scene().sigMouseMoved.connect(self.on_mouse_moved)
        view_box.sigXRangeChanged.connect(self._on_view_x_range_changed)
        plot_widget.scene().sigMouseClicked.connect(self.on_mouse_clicked)

        self.plot_widgets[parameter_name] = plot_widget
        self.plot_items[parameter_name] = plot_widget.getPlotItem()
        self.view_boxes[parameter_name] = view_box
        self.time_axes[parameter_name] = time_axis
        self.left_axes[parameter_name] = left_axis

        # Общий курсор представлен отдельной вертикальной линией в каждой ячейке.
        cursor_line = pg.InfiniteLine(angle=90, movable=False, pen=pg.mkPen('#000000', width=1))
        cursor_line.setVisible(False)
        plot_widget.addItem(cursor_line, ignoreBounds=True)
        self.cell_cursor_lines[parameter_name] = cursor_line
        if self._is_cell_mode():
            self.cursor_lines[parameter_name] = cursor_line
            self.cursor_line = self.cursor_line or cursor_line

        # Линии экспортного диапазона тоже дублируются по всем ячейкам.
        preview_line = pg.InfiniteLine(angle=90, movable=False,
                                       pen=pg.mkPen((120, 120, 120), width=1, style=Qt.DashLine))
        start_line = pg.InfiniteLine(angle=90, movable=False, pen=pg.mkPen((0, 140, 0), width=2))
        end_line = pg.InfiniteLine(angle=90, movable=False, pen=pg.mkPen((180, 0, 0), width=2))

        for line in (preview_line, start_line, end_line):
            line.setVisible(False)
            plot_widget.addItem(line, ignoreBounds=True)

        self.cell_export_preview_lines[parameter_name] = preview_line
        self.cell_export_start_lines[parameter_name] = start_line
        self.cell_export_end_lines[parameter_name] = end_line

        if self._is_cell_mode():
            self.export_preview_lines[parameter_name] = preview_line
            self.export_start_lines[parameter_name] = start_line
            self.export_end_lines[parameter_name] = end_line
            self.export_preview_line = self.export_preview_line or preview_line
            self.export_start_line = self.export_start_line or start_line
            self.export_end_line = self.export_end_line or end_line

    def _delete_plot_cell(self, parameter_name):
        """Удаляет ячейку параметра."""
        plot_widget = self.plot_widgets.pop(parameter_name, None)
        if plot_widget is not None:
            self._clear_mode_items(plot_widget)
            marker_line = self._manual_sync_lines.pop(plot_widget, None)
            if marker_line is not None:
                plot_widget.removeItem(marker_line)
            plot_widget.setParent(None)
            plot_widget.deleteLater()

        self.plot_items.pop(parameter_name, None)
        self.view_boxes.pop(parameter_name, None)
        self.time_axes.pop(parameter_name, None)
        self.left_axes.pop(parameter_name, None)
        self.cursor_lines.pop(parameter_name, None)
        self.cell_cursor_lines.pop(parameter_name, None)
        self.export_preview_lines.pop(parameter_name, None)
        self.export_start_lines.pop(parameter_name, None)
        self.export_end_lines.pop(parameter_name, None)
        self.cell_export_preview_lines.pop(parameter_name, None)
        self.cell_export_start_lines.pop(parameter_name, None)
        self.cell_export_end_lines.pop(parameter_name, None)

        self.cursor_line = next(iter(self.cursor_lines.values()), None)
        self.export_preview_line = next(iter(self.export_preview_lines.values()), None)
        self.export_start_line = next(iter(self.export_start_lines.values()), None)
        self.export_end_line = next(iter(self.export_end_lines.values()), None)

    # Raw/display данные

    def _has_custom_x_transform(self):
        """Проверяет, были ли применены преобразования по X."""
        return any(data['ops_x'] for data in self.plot_data.values())

    def _update_bottom_axis_label(self):
        """Совместимость со старой логикой обновления нижней оси."""
        self._update_axis_labels()

    def _get_parameters_to_modify(self, target: str):
        """Возвращает список параметров для преобразования."""
        if target == 'Активный график' and self.active_plot:
            return [self.active_plot]
        if target == 'Все графики':
            return list(self.plot_data.keys())
        return []

    def _apply_ops(self, values: np.ndarray, ops):
        """Применяет список display-операций к raw-массиву."""
        result = np.asarray(values, dtype=float).copy()
        for kind, value in ops:
            if kind == 'scale':
                result *= value
            elif kind == 'shift':
                result += value
        return result

    def _get_affine_from_ops(self, ops):
        """Возвращает коэффициенты display = raw * a + b."""
        a = 1.0
        b = 0.0
        for kind, value in ops:
            if kind == 'scale':
                a *= value
                b *= value
            elif kind == 'shift':
                b += value
        return a, b

    def _get_y_affine(self, parameter_name):
        """Возвращает итоговое преобразование Y для параметра."""
        if parameter_name not in self.plot_data:
            return 1.0, 0.0
        return self._get_affine_from_ops(self.plot_data[parameter_name]['ops_y'])

    def _refresh_axis(self, parameter_name):
        """Перерисовывает оси конкретной ячейки или общей области."""
        axes = [self.left_axes.get(parameter_name), self.time_axes.get(parameter_name)]
        for group_axes in self.group_axes.values():
            axes.append(group_axes.get(parameter_name))
        if not self._is_cell_mode():
            axes.append(self.common_time_axis)
            axes.append(self.common_right_axes.get(parameter_name))

        for axis in axes:
            if axis is not None:
                axis.picture = None
                axis.update()

    def _refresh_all_axes(self):
        """Перерисовывает оси всех ячеек."""
        for name in self.plot_data:
            self._refresh_axis(name)

    def _refresh_right_axis(self, parameter_name):
        """Совместимость: раньше была правая ось, теперь обновляется левая ось ячейки."""
        self._refresh_axis(parameter_name)

    def _refresh_all_right_axes(self):
        """Совместимость: обновляет оси всех ячеек."""
        self._refresh_all_axes()

    def _rebuild_display_data(self, parameter_name):
        """Пересчитывает display-данные из raw-данных и операций."""
        data = self.plot_data[parameter_name]
        data['x_display'] = self._apply_ops(data['x_raw'], data['ops_x'])
        data['y_display'] = self._apply_ops(data['y_raw'], data['ops_y'])

        curve = self.curves.get(parameter_name)
        if curve is not None:
            curve.setData(data['x_display'], data['y_display'])

        for group, curves in self.group_curves.items():
            if parameter_name in curves:
                curves[parameter_name].setData(data['x_display'], data['y_display'])
        self._refresh_axis(parameter_name)
        self._update_bottom_axis_label()
        self.update_gps_date_label()
        self._update_export_lines()

    def _remove_ops_of_kind(self, parameter_name, axis_key, kind):
        """Удаляет все операции одного типа: scale или shift."""
        data = self.plot_data.get(parameter_name)
        if data is None:
            return
        key = 'ops_x' if axis_key == 'x' else 'ops_y'
        data[key] = [op for op in data[key] if op[0] != kind]
        self._rebuild_display_data(parameter_name)

    def _get_display_bounds(self, parameter_names):
        """Возвращает общие display-границы выбранных параметров."""
        x_min = x_max = y_min = y_max = None
        for name in parameter_names:
            data = self.plot_data.get(name)
            if data is None or len(data['x_display']) == 0 or len(data['y_display']) == 0:
                continue

            lx_min = float(np.nanmin(data['x_display']))
            lx_max = float(np.nanmax(data['x_display']))
            ly_min = float(np.nanmin(data['y_display']))
            ly_max = float(np.nanmax(data['y_display']))

            x_min = lx_min if x_min is None else min(x_min, lx_min)
            x_max = lx_max if x_max is None else max(x_max, lx_max)
            y_min = ly_min if y_min is None else min(y_min, ly_min)
            y_max = ly_max if y_max is None else max(y_max, ly_max)

        return x_min, x_max, y_min, y_max

    def _set_x_focus_for_names(self, parameter_names):
        """Устанавливает общий X-диапазон для всех связанных ячеек."""
        x_min, x_max, _, _ = self._get_display_bounds(parameter_names)
        if x_min is None or x_max is None:
            return

        x_range = x_max - x_min
        x_pad = x_range * 0.1 if x_range > 0 else (abs(x_min) * 0.1 if x_min != 0 else 1.0)
        x_range_with_pad = (x_min - x_pad, x_max + x_pad)

        # В режиме ячеек одного setXRange на master ViewBox иногда недостаточно:
        # новая ячейка может применить свой auto-range уже после линковки. Поэтому
        # задаём одинаковый диапазон всем ViewBox явно.
        if self._is_cell_mode():
            self._x_sync_guard = True
            try:
                for view_box in self._x_synced_view_boxes():
                    view_box.disableAutoRange(axis=pg.ViewBox.XAxis)
                    view_box.setXRange(*x_range_with_pad, padding=0)
            finally:
                self._x_sync_guard = False
            return

        if self.common_view_box is not None:
            self.common_view_box.disableAutoRange(axis=pg.ViewBox.XAxis)
            self.common_view_box.setXRange(*x_range_with_pad, padding=0)

    def _set_y_focus_for_names(self, parameter_names):
        """Устанавливает Y-диапазон: общий в одной области или индивидуальный в ячейках."""
        if not self._is_cell_mode():
            _, _, y_min, y_max = self._get_display_bounds(parameter_names)
            if y_min is None or y_max is None or self.common_view_box is None:
                return

            y_range = y_max - y_min
            y_pad = y_range * 0.1 if y_range > 0 else (abs(y_min) * 0.1 if y_min != 0 else 1.0)
            self.common_view_box.disableAutoRange(axis=pg.ViewBox.YAxis)
            self.common_view_box.setYRange(y_min - y_pad, y_max + y_pad, padding=0)
            return

        for name in parameter_names:
            data = self.plot_data.get(name)
            view_box = self.view_boxes.get(name)
            if data is None or view_box is None or len(data['y_display']) == 0:
                continue

            y_min = float(np.nanmin(data['y_display']))
            y_max = float(np.nanmax(data['y_display']))
            y_range = y_max - y_min
            y_pad = y_range * 0.1 if y_range > 0 else (abs(y_min) * 0.1 if y_min != 0 else 1.0)
            view_box.disableAutoRange(axis=pg.ViewBox.YAxis)
            view_box.setYRange(y_min - y_pad, y_max + y_pad, padding=0)

        groups = {self._group_of(name) for name in parameter_names}
        for group in groups:
            members = self._members(group)
            if len(members) > 1 and group in self.group_widgets:
                self._focus_group_y(group, members)

    def _focus_group_y(self, group, members):
        """Подбирает Y объединённой панели: каждую шкалу — по своему графику."""
        widget = self.group_widgets.get(group)
        if widget is None:
            return
        self._group_y_guard = True
        try:
            for name in members:
                view_box = self._group_view_box(group, name)
                _, _, y_min, y_max = self._get_display_bounds([name])
                if view_box is None or y_min is None or y_max is None:
                    continue
                y_range = y_max - y_min
                y_pad = y_range * 0.1 if y_range > 0 else (abs(y_min) * 0.1 if y_min != 0 else 1.0)
                view_box.disableAutoRange()
                view_box.setYRange(y_min - y_pad, y_max + y_pad, padding=0)
        finally:
            self._group_y_guard = False
        self._remember_group_y(group)

    def _set_focus_for_names(self, parameter_names):
        """Фокусирует X и Y на выбранных параметрах."""
        self._set_x_focus_for_names(parameter_names)
        self._set_y_focus_for_names(parameter_names)
        self.update_gps_date_label()
        self._refresh_all_axes()

    # Выбор экспортного диапазона

    def _get_selection_reference_name(self):
        """Выбирает график, по которому raw-время связывается с display-X."""
        if self.active_plot in self.plot_data:
            return self.active_plot
        if self.plot_data:
            return next(iter(self.plot_data))
        return None

    def _raw_time_to_display_x(self, raw_time, reference_name=None):
        """Переводит raw TimeUS в ближайшую display-позицию."""
        if raw_time is None:
            return None

        reference_name = reference_name or self._get_selection_reference_name()
        if reference_name is None or reference_name not in self.plot_data:
            return None

        # Операции по X аффинные, поэтому пересчёт точный. Раньше бралась ближайшая
        # точка графика, и на редких данных (MODE — пара точек) метка сопряжения и
        # границы экспорта «прыгали» к ближайшему сообщению.
        data = self.plot_data[reference_name]
        a, b = self._get_affine_from_ops(data['ops_x'])
        return float(raw_time) * a + b

    def _cell_name_from_scene_pos(self, scene_pos):
        """Определяет область графика под курсором."""
        source_scene = self.sender()
        if source_scene is not None:
            if (
                self.common_plot_widget is not None
                and source_scene is self.common_plot_widget.scene()
            ):
                return '__common__'
            if self.display_mode == 'dock':
                # Все объединённые панели — и в главном окне, и вынесенные в отдельное
                # окно (раньше проверялись только панели главного окна, и над вынесенной
                # группой линии курсора пропадали во всех панелях).
                for group, widget in self.group_widgets.items():
                    if len(self._members(group)) > 1 and source_scene is widget.scene():
                        return group
            for name, widget in self.plot_widgets.items():
                if widget.isVisible() and source_scene is widget.scene():
                    return name
            return None

        if not self._is_cell_mode():
            if self.common_plot_item is not None and self.common_plot_item.vb.sceneBoundingRect().contains(scene_pos):
                return '__common__'
            return None

        if self.display_mode == 'dock':
            for group, widget in self.group_widgets.items():
                if (
                    widget.isVisible()
                    and widget.getPlotItem().vb.sceneBoundingRect().contains(scene_pos)
                ):
                    return group

        for name, plot_item in self.plot_items.items():
            widget = self.plot_widgets.get(name)
            if (
                widget is not None
                and widget.isVisible()
                and plot_item.vb.sceneBoundingRect().contains(scene_pos)
            ):
                return name
        return None

    def _nearest_raw_time_from_scene(self, scene_pos):
        """Находит ближайшее raw-время к клику."""
        source_name = self._cell_name_from_scene_pos(scene_pos)
        reference_name = source_name if source_name not in (None, '__common__') else self._get_selection_reference_name()
        if reference_name is None:
            return None

        if source_name == '__common__':
            plot_item = self.common_plot_item
        elif source_name in self.group_widgets and len(self._members(source_name)) > 1:
            plot_item = self.group_widgets[source_name].getPlotItem()
        else:
            plot_item = self.plot_items[reference_name]
        mouse_point = plot_item.vb.mapSceneToView(scene_pos)
        x_display_cursor = float(mouse_point.x())

        data = self.plot_data[reference_name]
        if len(data['x_display']) == 0:
            return None

        idx = int(np.argmin(np.abs(data['x_display'] - x_display_cursor)))
        return float(data['x_raw'][idx])

    def _emit_export_range_changed(self):
        """Сообщает MainWindow о новом диапазоне экспорта."""
        self.export_range_changed.emit(self.export_start_time, self.export_end_time)

    def _is_export_click_mode_active(self):
        """Проверяет, активен ли выбор границ кликами."""
        return self.export_selection_enabled or self.export_selection_target in ('start', 'end')

    def _set_line_group_visible(self, lines, visible):
        """Показывает/скрывает группу вертикальных линий."""
        for line in lines.values():
            line.setVisible(visible)

    def _set_line_group_pos(self, lines, x_pos, visible=True):
        """Ставит группу вертикальных линий в одну X-позицию."""
        for line in lines.values():
            line.setPos(x_pos)
            line.setVisible(visible)

    def _update_export_lines(self):
        """Обновляет линии экспортного диапазона во всех ячейках."""
        start_display = self._raw_time_to_display_x(self.export_start_time)
        end_display = self._raw_time_to_display_x(self.export_end_time)

        if start_display is None:
            self._set_line_group_visible(self.export_start_lines, False)
        else:
            self._set_line_group_pos(self.export_start_lines, start_display, True)

        if end_display is None:
            self._set_line_group_visible(self.export_end_lines, False)
        else:
            self._set_line_group_pos(self.export_end_lines, end_display, True)

        if not self._is_export_click_mode_active():
            self._set_line_group_visible(self.export_preview_lines, False)

    def set_export_selection_enabled(self, enabled: bool):
        """Включает/выключает режим выбора диапазона двумя кликами."""
        self.export_selection_enabled = bool(enabled)
        if enabled:
            if self.export_start_time is None:
                self.export_selection_target = 'start'
            elif self.export_end_time is None:
                self.export_selection_target = 'end'
            else:
                self.export_selection_target = None
        else:
            self.export_selection_target = None
            self._set_line_group_visible(self.export_preview_lines, False)
        self._update_export_lines()

    def set_next_export_boundary(self, boundary_name: str):
        """Назначает следующий клик началом или концом диапазона."""
        self.export_selection_target = boundary_name if boundary_name in ('start', 'end') else None
        self._update_export_lines()

    def clear_export_selection(self, emit_signal=True):
        """Очищает экспортный диапазон."""
        self.export_start_time = None
        self.export_end_time = None
        self.export_selection_target = 'start' if self.export_selection_enabled else None
        self._set_line_group_visible(self.export_start_lines, False)
        self._set_line_group_visible(self.export_end_lines, False)
        if emit_signal:
            self._emit_export_range_changed()

    def set_export_boundary(self, boundary_name: str, time_value, emit_signal=True):
        """Устанавливает одну границу экспортного диапазона."""
        if time_value is None:
            return

        time_value = float(time_value)
        if boundary_name == 'start':
            self.export_start_time = time_value
        elif boundary_name == 'end':
            self.export_end_time = time_value
        else:
            return

        if self.export_start_time is not None and self.export_end_time is not None:
            if self.export_start_time > self.export_end_time:
                self.export_start_time, self.export_end_time = self.export_end_time, self.export_start_time

        if self.export_selection_enabled:
            if self.export_start_time is None:
                self.export_selection_target = 'start'
            elif self.export_end_time is None:
                self.export_selection_target = 'end'
            else:
                self.export_selection_target = None
        else:
            self.export_selection_target = None

        self._update_export_lines()
        if emit_signal:
            self._emit_export_range_changed()

    def set_export_range(self, start_time, end_time, emit_signal=True):
        """Устанавливает обе границы экспортного диапазона из внешних полей."""
        self.export_start_time = float(start_time) if start_time is not None else None
        self.export_end_time = float(end_time) if end_time is not None else None

        if self.export_start_time is not None and self.export_end_time is not None:
            if self.export_start_time > self.export_end_time:
                self.export_start_time, self.export_end_time = self.export_end_time, self.export_start_time

        if self.export_selection_enabled:
            if self.export_start_time is None:
                self.export_selection_target = 'start'
            elif self.export_end_time is None:
                self.export_selection_target = 'end'
            else:
                self.export_selection_target = None
        else:
            self.export_selection_target = None

        self._update_export_lines()
        if emit_signal:
            self._emit_export_range_changed()

    def get_export_range(self):
        """Возвращает текущий экспортный диапазон."""
        return self.export_start_time, self.export_end_time

    # Управление графиками

    def add_plot(self, parameter_name, x_data, y_data, color='#1f77b4'):
        """Добавляет новый график в отдельную ячейку."""
        if parameter_name in self.curves:
            self.remove_plot(parameter_name)


        x_arr = np.asarray(x_data, dtype=float)
        y_arr = np.asarray(y_data, dtype=float)

        self.plot_data[parameter_name] = {
            'x_raw': x_arr,
            'y_raw': y_arr,
            'x_display': x_arr.copy(),
            'y_display': y_arr.copy(),
            'ops_x': [],
            'ops_y': [],
        }
        self.plot_colors[parameter_name] = color

        self._create_plot_cell(parameter_name, color)

        curve = pg.PlotDataItem(x_arr, y_arr, pen=pg.mkPen(color, width=2),
                                **self._curve_style(parameter_name))
        self.curves[parameter_name] = curve

        cursor_point = pg.ScatterPlotItem([0], [0], pen=pg.mkPen(color, width=2),
                                          brush=pg.mkBrush(color), size=9, symbol='o')
        cursor_point.setVisible(False)
        self.cursor_points[parameter_name] = cursor_point

        self.active_plot_combo.addItem(parameter_name)

        if len(x_arr) > 0:
            self._set_line_group_pos(self.cursor_lines, float(x_arr[0]), True)

        if self.active_plot is None:
            self.set_active_plot(parameter_name)

        self._rebuild_display_data(parameter_name)
        self._rebuild_plot_layout()
        self.reset_all_plots()
        self.refresh_mode_decorations()

        # Дополнительная отложенная фокусировка нужна для случая, когда pyqtgraph
        # применяет внутренний auto-range уже после добавления элемента в сцену.
        QTimer.singleShot(0, self.reset_all_plots)

        return True

    def remove_plot(self, parameter_name):
        """Удаляет график и связанную с ним ячейку."""
        if parameter_name not in self.curves:
            return

        curve = self.curves.pop(parameter_name, None)
        point = self.cursor_points.pop(parameter_name, None)

        # В режиме общей области элементы нужно явно убрать из общего PlotWidget.
        for widget in list(self.plot_widgets.values()) + ([self.common_plot_widget] if self.common_plot_widget is not None else []):
            for item in (curve, point):
                if item is not None:
                    try:
                        widget.removeItem(item)
                    except Exception:
                        pass

        self.graph_groups.pop(parameter_name, None)
        for group, curves in self.group_curves.items():
            if parameter_name in curves:
                widget = self.group_widgets.get(group)
                if widget is not None:
                    widget.removeItem(curves[parameter_name])
                del curves[parameter_name]
        self.plot_data.pop(parameter_name, None)
        self.plot_colors.pop(parameter_name, None)
        common_axis = self.common_right_axes.pop(parameter_name, None)
        if common_axis is not None and self.common_plot_item is not None:
            try:
                self.common_plot_item.layout.removeItem(common_axis)
            except Exception:
                pass

        if parameter_name in self.floating_graphs:
            self.floating_graphs[parameter_name].close()
        if parameter_name in self.dock_panels:
            self._clear_splitters()
        if parameter_name in self.graph_order:
            self.graph_order.remove(parameter_name)
        self._delete_plot_cell(parameter_name)

        index = self.active_plot_combo.findText(parameter_name)
        if index >= 0:
            self.active_plot_combo.removeItem(index)

        if self.active_plot == parameter_name:
            if self.curves:
                self.set_active_plot(next(iter(self.curves)))
            else:
                self.active_plot = None
                self.color_btn.setEnabled(False)
                self.reset_active_btn.setEnabled(False)

        self._normalize_groups()
        self._rebuild_plot_layout()
        self.refresh_mode_decorations()
        self._update_bottom_axis_label()
        self.update_gps_date_label()
        self._refresh_all_axes()
        self._update_export_lines()

    def clear_all_plots(self):
        """Полностью очищает все графики."""
        for name in list(self.curves.keys()):
            self.remove_plot(name)

        self._clear_common_right_axes()
        self.graph_groups.clear()
        self.group_curves.clear()
        self.group_widgets.clear()
        self.plot_data.clear()
        self.plot_colors.clear()
        self.active_plot_combo.clear()
        self.active_plot = None
        self.color_btn.setEnabled(False)
        self.reset_active_btn.setEnabled(False)
        self.clear_export_selection(emit_signal=True)
        self._set_line_group_visible(self.export_preview_lines, False)

    def set_active_plot(self, parameter_name):
        """Устанавливает активный график."""
        if parameter_name not in self.curves:
            return

        self.active_plot = parameter_name

        idx = self.active_plot_combo.findText(parameter_name)
        if idx >= 0 and self.active_plot_combo.currentIndex() != idx:
            self.active_plot_combo.blockSignals(True)
            self.active_plot_combo.setCurrentIndex(idx)
            self.active_plot_combo.blockSignals(False)

        self.color_btn.setEnabled(True)
        self.reset_active_btn.setEnabled(True)

        for name, curve in self.curves.items():
            color = self.plot_colors[name]
            curve.setPen(pg.mkPen(color, width=2 if name == parameter_name else 2))

        for name, axis in self.left_axes.items():
            color = self.plot_colors[name]
            width = 2 if name == parameter_name else 1
            axis.setPen(pg.mkPen(color, width=width))
            axis.setTextPen(pg.mkPen(color, width=width))

        for name, axis in self.common_right_axes.items():
            color = self.plot_colors[name]
            width = 2 if name == parameter_name else 1
            axis.setPen(pg.mkPen(color, width=width))
            axis.setTextPen(pg.mkPen(color, width=width))

        self._update_export_lines()
        self.active_plot_changed.emit(parameter_name)

    def on_active_plot_combo_changed(self, plot_name):
        """Обработка изменения активного графика через комбобокс."""
        if plot_name and plot_name in self.curves:
            self.set_active_plot(plot_name)

    def change_active_plot_color(self):
        """Изменение цвета активного графика."""
        if not self.active_plot:
            return

        from PyQt5.QtWidgets import QColorDialog
        color = QColorDialog.getColor()
        if color.isValid():
            self.update_plot_color(self.active_plot, color.name())

    def update_plot_color(self, parameter_name, color):
        """Обновляет цвет графика, точки курсора и оси."""
        if parameter_name not in self.curves:
            return

        self.plot_colors[parameter_name] = color
        self.curves[parameter_name].setPen(pg.mkPen(color, width=3 if parameter_name == self.active_plot else 2))

        point = self.cursor_points.get(parameter_name)
        if point is not None:
            point.setPen(pg.mkPen(color, width=2))
            point.setBrush(pg.mkBrush(color))

        axis = self.left_axes.get(parameter_name)
        if axis is not None:
            width = 2 if parameter_name == self.active_plot else 1
            axis.setPen(pg.mkPen(color, width=width))
            axis.setTextPen(pg.mkPen(color, width=width))

        common_axis = self.common_right_axes.get(parameter_name)
        if common_axis is not None:
            width = 2 if parameter_name == self.active_plot else 1
            common_axis.setPen(pg.mkPen(color, width=width))
            common_axis.setTextPen(pg.mkPen(color, width=width))

        for curves in self.group_curves.values():
            if parameter_name in curves:
                curves[parameter_name].setPen(pg.mkPen(color, width=2))
        for points in self.group_points.values():
            if parameter_name in points:
                points[parameter_name].setPen(pg.mkPen(color, width=2))
                points[parameter_name].setBrush(pg.mkBrush(color))
        for axes in self.group_axes.values():
            if parameter_name in axes:
                axes[parameter_name].setPen(pg.mkPen(color, width=1))
                axes[parameter_name].setTextPen(pg.mkPen(color, width=1))

    def update_plot_data(self, parameter_name, x_data, y_data):
        """Обновляет raw-данные графика и пересчитывает display-данные."""
        if parameter_name not in self.plot_data:
            return
        self.plot_data[parameter_name]['x_raw'] = np.asarray(x_data, dtype=float)
        self.plot_data[parameter_name]['y_raw'] = np.asarray(y_data, dtype=float)
        self._rebuild_display_data(parameter_name)

    # Фокусировка

    def auto_scale_y(self, parameter_name):
        """Фокусируется по Y на одном параметре."""
        self._set_y_focus_for_names([parameter_name])

    def reset_all_plots(self):
        """Фокусирует X на всех графиках, а Y — отдельно в каждой ячейке."""
        names = list(self.plot_data.keys())
        self._set_x_focus_for_names(names)
        self._set_y_focus_for_names(names)
        self.update_gps_date_label()
        self._refresh_all_axes()

    def reset_active_plot(self):
        """Фокусирует X/Y на активном графике."""
        if self.active_plot:
            self._set_focus_for_names([self.active_plot])

    # Мышь и синхронный курсор

    def on_mouse_moved(self, pos):
        """Обработка движения мыши над любой ячейкой."""
        source_name = self._cell_name_from_scene_pos(pos)
        if source_name is None:
            self._set_line_group_visible(self.cursor_lines, False)
            if self._is_export_click_mode_active():
                self._set_line_group_visible(self.export_preview_lines, False)
            for point in self._all_cursor_points():
                point.setVisible(False)
            return

        if source_name == '__common__':
            source_plot_item = self.common_plot_item
        elif source_name in self.group_widgets and len(self._members(source_name)) > 1:
            # Имя группы совпадает с именем её параметра: ячейку этого параметра
            # (она скрыта) брать нельзя, иначе время считается по чужой геометрии.
            source_plot_item = self.group_widgets[source_name].getPlotItem()
        else:
            source_plot_item = self.plot_items[source_name]
        if not source_plot_item.vb.sceneBoundingRect().contains(pos):
            # Курсор над шкалами или заголовком, а не над графиком: время под ним не
            # определено. Раньше линия в других панелях «убегала» за край и
            # возвращалась с другой стороны.
            self._set_line_group_visible(self.cursor_lines, False)
            if self._is_export_click_mode_active():
                self._set_line_group_visible(self.export_preview_lines, False)
            for point in self._all_cursor_points():
                point.setVisible(False)
            return
        mouse_point = source_plot_item.vb.mapSceneToView(pos)
        x_display_cursor = float(mouse_point.x())

        # Одна и та же вертикальная позиция X показывается во всех ячейках.
        self._set_line_group_pos(self.cursor_lines, x_display_cursor, True)

        if self._is_export_click_mode_active():
            self._set_line_group_pos(self.export_preview_lines, x_display_cursor, True)

        parameter_values = {}
        for name, data in self.plot_data.items():
            x_display = data['x_display']
            y_display = data['y_display']
            x_raw = data['x_raw']
            y_raw = data['y_raw']

            if len(x_display) == 0:
                continue

            idx = int(np.argmin(np.abs(x_display - x_display_cursor)))
            size = 12 if name == self.active_plot else 8
            # Точка есть и в ячейке параметра, и в объединённой панели, где он показан.
            group = self._group_of(name)
            points = [self.cursor_points[name]]
            if len(self._members(group)) > 1 and name in self.group_points.get(group, {}):
                points.append(self.group_points[group][name])
            for point in points:
                point.setData([x_display[idx]], [y_display[idx]])
                point.setVisible(True)
                point.setSize(size)

            parameter_values[name] = {
                'x': float(x_raw[idx]),
                'y': float(y_raw[idx]),
                'display_x': float(x_display[idx]),
                'display_y': float(y_display[idx]),
                'distance': float(abs(x_display[idx] - x_display_cursor)),
            }

        emit_x = x_display_cursor
        if self.active_plot and self.active_plot in parameter_values:
            emit_x = parameter_values[self.active_plot]['x']
        elif parameter_values:
            emit_x = parameter_values[next(iter(parameter_values))]['x']

        self.cursor_position_changed.emit(float(emit_x), parameter_values)

    def _all_cursor_points(self):
        points = list(self.cursor_points.values())
        for group_points in self.group_points.values():
            points.extend(group_points.values())
        return points

    def _nearest_plot_name_in_common(self, scene_pos):
        """Находит ближайший график к клику в режиме общей области."""
        if self.common_plot_item is None:
            return None

        mouse_point = self.common_plot_item.vb.mapSceneToView(scene_pos)
        best_name = None
        best_dist2 = None

        for name, data in self.plot_data.items():
            x_display = data['x_display']
            y_display = data['y_display']
            if len(x_display) == 0:
                continue

            idx = int(np.argmin(np.abs(x_display - float(mouse_point.x()))))
            point_scene = self.common_plot_item.vb.mapViewToScene(
                QPointF(float(x_display[idx]), float(y_display[idx]))
            )

            dx = float(point_scene.x() - scene_pos.x())
            dy = float(point_scene.y() - scene_pos.y())
            dist2 = dx * dx + dy * dy

            if best_dist2 is None or dist2 < best_dist2:
                best_dist2 = dist2
                best_name = name

        if best_name is not None and best_dist2 is not None and best_dist2 < 25 ** 2:
            return best_name
        return None

    def on_mouse_clicked(self, event):
        """Обработка кликов: экспортный диапазон, активный график, фокус."""
        if self.manual_sync_selection_enabled:
            if event.button() == Qt.LeftButton:
                scene_pos = event.scenePos()
                target = self._nearest_manual_sync_target(scene_pos)
                if target is not None:
                    parameter_name, point_index = target
                    self.manual_sync_selection_enabled = False
                    self.manual_time_sync_requested.emit(parameter_name, point_index)
            return

        if event.double():
            self.reset_active_plot()
            return

        scene_pos = event.scenePos()
        source_name = self._cell_name_from_scene_pos(scene_pos)
        if source_name is None:
            return

        if self._is_export_click_mode_active() and event.button() == Qt.LeftButton:
            raw_time = self._nearest_raw_time_from_scene(scene_pos)
            if raw_time is not None:
                if self.export_selection_target in ('start', 'end'):
                    boundary_name = self.export_selection_target
                elif self.export_selection_enabled and self.export_start_time is None:
                    boundary_name = 'start'
                elif self.export_selection_enabled and self.export_end_time is None:
                    boundary_name = 'end'
                else:
                    start_distance = abs(raw_time - self.export_start_time)
                    end_distance = abs(raw_time - self.export_end_time)
                    boundary_name = 'start' if start_distance <= end_distance else 'end'
                self.set_export_boundary(boundary_name, raw_time)
            return

        if event.button() == Qt.LeftButton:
            group, widget = self._group_widget_at(scene_pos)
            if widget is not None:
                target = self._nearest_group_candidate(group, self._members(group), scene_pos)
                if target is not None:
                    self.set_active_plot(target[0])
            elif source_name == '__common__':
                closest_name = self._nearest_plot_name_in_common(scene_pos)
                if closest_name is not None:
                    self.set_active_plot(closest_name)
            else:
                self.set_active_plot(source_name)

    def _group_widget_at(self, scene_pos):
        """Объединённая панель (несколько графиков), над которой находится курсор."""
        source_scene = self.sender()
        for group, widget in self.group_widgets.items():
            if len(self._members(group)) < 2 or not widget.isVisible():
                continue
            if source_scene is not None and source_scene is not widget.scene():
                continue
            if widget.getPlotItem().vb.sceneBoundingRect().contains(scene_pos):
                return group, widget
        return None, None

    def _nearest_manual_sync_target(self, scene_pos):
        """(параметр GPS, индекс точки) ближайшей к клику точки GPS-графика."""
        # Объединённая панель: имя группы совпадает с именем одного из параметров,
        # поэтому её нужно проверять раньше одиночных ячеек.
        group, widget = self._group_widget_at(scene_pos)
        if widget is not None:
            candidates = [
                name for name in self._members(group)
                if name.startswith('GPS.') and len(self.plot_data[name]['x_display'])
            ]
            if not candidates:
                return None
            return self._nearest_group_candidate(group, candidates, scene_pos)

        source_name = self._cell_name_from_scene_pos(scene_pos)
        if source_name is None:
            return None
        if source_name != '__common__':
            if source_name.startswith('GPS.') and source_name in self.plot_data:
                plot_item = self.plot_items[source_name]
                mouse_x = plot_item.vb.mapSceneToView(scene_pos).x()
                x_data = self.plot_data[source_name]['x_display']
                if len(x_data):
                    return source_name, int(np.argmin(np.abs(x_data - mouse_x)))
            return None

        candidates = [
            name for name in self.plot_data
            if name.startswith('GPS.') and len(self.plot_data[name]['x_display'])
        ]
        if not candidates or self.common_plot_item is None:
            return None

        mouse_point = self.common_plot_item.vb.mapSceneToView(scene_pos)
        return self._nearest_manual_sync_candidate(
            candidates, mouse_point.x(), mouse_point.y(), self.common_plot_item.vb
        )

    def _nearest_manual_sync_candidate(self, candidates, mouse_x, mouse_y, view_box=None):
        """Ближайшая точка среди нескольких графиков одной области.

        Расстояние считается в долях видимого диапазона, чтобы графики с разными
        единицами (GMS ~1e8 и NSats ~10) сравнивались честно.
        """
        best_target = None
        best_score = None
        if view_box is not None:
            (vx0, vx1), (vy0, vy1) = view_box.viewRange()
            x_span_view = max(abs(vx1 - vx0), 1e-12)
            y_span_view = max(abs(vy1 - vy0), 1e-12)
        for name in candidates:
            data = self.plot_data[name]
            x_values = data['x_display']
            y_values = data['y_display']
            index = int(np.argmin(np.abs(x_values - mouse_x)))
            x_span = x_span_view if view_box is not None else max(float(np.ptp(x_values)), 1.0)
            y_span = y_span_view if view_box is not None else max(float(np.ptp(y_values)), 1.0)
            score = (
                ((float(x_values[index]) - mouse_x) / x_span) ** 2
                + ((float(y_values[index]) - mouse_y) / y_span) ** 2
            )
            if best_score is None or score < best_score:
                best_score = score
                best_target = (name, index)
        return best_target

    def _nearest_group_candidate(self, group, candidates, scene_pos):
        """Ближайшая точка объединённой панели: у каждого графика своя шкала Y."""
        best_target = None
        best_score = None
        for name in candidates:
            view_box = self._group_view_box(group, name)
            x_values = self.plot_data[name]['x_display']
            if view_box is None or not len(x_values):
                continue
            target = self._nearest_manual_sync_candidate(
                [name], *self._view_xy(view_box, scene_pos), view_box
            )
            if target is None:
                continue
            index = target[1]
            point = view_box.mapViewToScene(QPointF(float(x_values[index]),
                                                    float(self.plot_data[name]['y_display'][index])))
            score = (point.x() - scene_pos.x()) ** 2 + (point.y() - scene_pos.y()) ** 2
            if best_score is None or score < best_score:
                best_score = score
                best_target = target
        return best_target

    @staticmethod
    def _view_xy(view_box, scene_pos):
        point = view_box.mapSceneToView(scene_pos)
        return float(point.x()), float(point.y())

    def set_manual_sync_selection_enabled(self, enabled):
        self.manual_sync_selection_enabled = bool(enabled)

    def _manual_sync_widget_references(self):
        references = [(widget, name) for name, widget in self.plot_widgets.items()]
        if self.common_plot_widget is not None:
            references.append((self.common_plot_widget, self.active_plot))
        for group, widget in self.group_widgets.items():
            members = self._members(group)
            references.append((widget, members[0] if members else None))
        return references

    def show_manual_sync_marker(self, time_value):
        """Показывает вертикальную метку во всех режимах и панелях."""
        self.manual_sync_marker = float(time_value)
        for widget, reference_name in self._manual_sync_widget_references():
            if reference_name not in self.plot_data:
                continue
            line = self._manual_sync_lines.get(widget)
            if line is None:
                line = pg.InfiniteLine(
                    angle=90,
                    movable=False,
                    pen=pg.mkPen((180, 0, 180), width=2, style=Qt.DashLine),
                )
                self._manual_sync_lines[widget] = line
                widget.addItem(line, ignoreBounds=True)
            display_x = self._raw_time_to_display_x(
                self.manual_sync_marker, reference_name
            )
            if display_x is not None:
                line.setPos(display_x)
                line.setVisible(True)

    def clear_manual_sync_marker(self):
        self.manual_sync_marker = None
        for widget, line in list(self._manual_sync_lines.items()):
            try:
                widget.removeItem(line)
            except RuntimeError:
                pass
        self._manual_sync_lines.clear()

    def refresh_time_data(self):
        """Перестраивает X-координаты после изменения временных меток в процессоре."""
        for parameter_name in list(self.plot_data):
            self._rebuild_display_data(parameter_name)
        if self._is_cell_mode():
            self._sync_x_links()
            self._update_axis_labels()
        if self.manual_sync_marker is not None:
            self.show_manual_sync_marker(self.manual_sync_marker)
        self.update_gps_date_label()
        self._update_export_lines()
        self.refresh_mode_decorations()

    # Режимы управления (MODE)

    @staticmethod
    def _curve_style(parameter_name):
        """Режим держится до следующего сообщения MODE — рисуем ступеньками с точками смены."""
        if parameter_name in MODE_PARAMS:
            return {'stepMode': 'left', 'symbol': 'o', 'symbolSize': 6}
        return {}

    def set_mode_info(self, intervals, names):
        """Интервалы режимов (в текущей шкале времени) и словарь номер -> название."""
        self.mode_intervals = list(intervals or [])
        self.mode_names = dict(names or {})
        self.refresh_mode_decorations()

    def set_mode_display(self, show_names=None, on_all=None):
        if show_names is not None:
            self.show_mode_names = bool(show_names)
        if on_all is not None:
            self.mode_bands_on_all = bool(on_all)
        self.refresh_mode_decorations()

    def mode_label(self, mode):
        name = self.mode_names.get(int(mode))
        return f'{int(mode)} {name}' if name else str(int(mode))

    def mode_at(self, raw_time):
        """Номер режима, действующего в момент raw_time (в текущей шкале), или None."""
        for start, end, mode in self.mode_intervals:
            if start <= raw_time < end or (raw_time == end and (start, end, mode) == self.mode_intervals[-1]):
                return mode
        return None

    def _mode_labels_for(self, parameter_name):
        """Подписи делений оси для графика режимов (или None — обычные числа)."""
        if not self.show_mode_names or parameter_name not in MODE_PARAMS:
            return None
        data = self.plot_data.get(parameter_name)
        if data is None or not len(data['y_raw']):
            return None
        values = {int(v) for v in np.unique(data['y_raw']) if np.isfinite(v)}
        return {value: self.mode_label(value) for value in values}

    def _clear_mode_items(self, widget=None):
        keys = [id(widget)] if widget is not None else list(self._mode_items)
        for key in keys:
            entry = self._mode_items.pop(key, None)
            if entry is None:
                continue
            owner, items = entry
            try:
                self._mode_labels.pop(id(owner.getViewBox()), None)
            except RuntimeError:
                pass
            for item in items:
                try:
                    owner.removeItem(item)
                except (RuntimeError, ValueError, AttributeError):
                    pass

    def _mode_targets(self):
        """(виджет, параметр для пересчёта X, есть ли на нём график режимов)."""
        targets = []
        if self.display_mode == 'single':
            if self.common_plot_widget is not None and self.plot_data:
                modes = [n for n in self.plot_data if n in MODE_PARAMS]
                reference = modes[0] if modes else self._get_selection_reference_name()
                targets.append((self.common_plot_widget, reference, bool(modes)))
            return targets
        for name, widget in self.plot_widgets.items():
            targets.append((widget, name, name in MODE_PARAMS))
        for group, widget in self.group_widgets.items():
            members = self._members(group)
            if len(members) < 2:
                continue
            modes = [n for n in members if n in MODE_PARAMS]
            targets.append((widget, modes[0] if modes else members[0], bool(modes)))
        return targets

    def _place_mode_labels(self, view_box, *_args):
        """Держит название режима у левого края видимой части его полосы."""
        labels = self._mode_labels.get(id(view_box))
        if not labels:
            return
        (vx0, vx1), (vy0, vy1) = view_box.viewRange()
        for x0, x1, text in labels:
            visible = x1 > vx0 and x0 < vx1
            text.setVisible(visible)
            if visible:
                text.setPos(max(x0, vx0), vy1)

    def refresh_mode_decorations(self):
        """Перерисовывает цветные полосы режимов и подписи названий."""
        self._clear_mode_items()
        for axis in list(self.left_axes.values()) + list(self.common_right_axes.values()):
            if axis.parameter_name in MODE_PARAMS:
                # Подписи режимов шире чисел: ось должна заново измерить место под текст.
                axis.textWidth = 30
                axis._updateWidth()
                axis.picture = None
                axis.update()
        QTimer.singleShot(0, self._realign_left_axes)
        if not self.show_mode_names or not self.mode_intervals:
            return
        for widget, reference, has_mode in self._mode_targets():
            if not (has_mode or self.mode_bands_on_all) or reference not in self.plot_data:
                continue
            ops_x = self.plot_data[reference]['ops_x']
            view_box = widget.getViewBox()
            items = []
            labels = []
            for start, end, mode in self.mode_intervals:
                x0, x1 = (float(v) for v in self._apply_ops(np.array([start, end]), ops_x))
                color = QColor(mode_color(mode))
                fill = QColor(color)
                fill.setAlpha(45)
                region = pg.LinearRegionItem(
                    values=(min(x0, x1), max(x0, x1)), movable=False,
                    brush=pg.mkBrush(fill), pen=pg.mkPen(None),
                )
                region.setZValue(-100)
                widget.addItem(region, ignoreBounds=True)
                items.append(region)
                boundary = pg.InfiniteLine(
                    pos=x0, angle=90, movable=False,
                    pen=pg.mkPen(color, width=1, style=Qt.DotLine),
                )
                boundary.setZValue(-90)
                widget.addItem(boundary, ignoreBounds=True)
                items.append(boundary)
                text = pg.TextItem(
                    self.mode_label(mode), color=color.darker(160),
                    fill=pg.mkBrush(255, 255, 255, 190), anchor=(0, 0),
                )
                text.setZValue(50)
                widget.addItem(text, ignoreBounds=True)
                items.append(text)
                labels.append((min(x0, x1), max(x0, x1), text))
            self._mode_items[id(widget)] = (widget, items)
            self._mode_labels[id(view_box)] = labels
            if id(view_box) not in self._mode_label_hooks:
                self._mode_label_hooks.add(id(view_box))
                view_box.sigRangeChanged.connect(self._place_mode_labels)
            self._place_mode_labels(view_box)

    # Масштабирование и сдвиг display-данных

    def apply_data_scaling(self):
        """Применяет масштабирование только к отображению, не меняя raw-данные."""
        try:
            axis = self.scale_axis_combo.currentText()
            target = self.scale_target_combo.currentText()
            scale_factor = float(self.scale_factor_edit.text())
        except ValueError:
            QMessageBox.warning(self, 'Ошибка', 'Введите корректный числовой коэффициент')
            return

        if scale_factor == 0:
            QMessageBox.warning(self, 'Ошибка', 'Коэффициент масштабирования не может быть равен 0')
            return

        parameter_names = self._get_parameters_to_modify(target)
        if not parameter_names:
            QMessageBox.information(self, 'Информация', 'Нет графиков для масштабирования')
            return

        axis_key = 'x' if axis == 'Ось X' else 'y'
        ops_key = 'ops_x' if axis_key == 'x' else 'ops_y'

        for name in parameter_names:
            self.plot_data[name][ops_key].append(('scale', scale_factor))
            self._rebuild_display_data(name)

        self._refresh_all_axes()
        self.refresh_mode_decorations()

    def reset_data_scaling(self):
        """Сбрасывает все операции масштабирования по выбранной оси."""
        axis = self.scale_axis_combo.currentText()
        target = self.scale_target_combo.currentText()
        parameter_names = self._get_parameters_to_modify(target)

        if not parameter_names:
            QMessageBox.information(self, 'Информация', 'Нет графиков для сброса масштаба')
            return

        axis_key = 'x' if axis == 'Ось X' else 'y'
        changed = False

        for name in parameter_names:
            ops_key = 'ops_x' if axis_key == 'x' else 'ops_y'
            old_len = len(self.plot_data[name][ops_key])
            self._remove_ops_of_kind(name, axis_key, 'scale')
            changed = changed or len(self.plot_data[name][ops_key]) != old_len

        if not changed:
            QMessageBox.information(self, 'Информация', 'Масштабирование по выбранной оси не применялось')
            return

        self._refresh_all_axes()
        self.refresh_mode_decorations()

    def apply_data_shift(self):
        """Применяет сдвиг только к отображению, не меняя raw-данные."""
        try:
            axis = self.shift_axis_combo.currentText()
            target = self.shift_target_combo.currentText()
            shift_value = float(self.shift_value_edit.text())
        except ValueError:
            QMessageBox.warning(self, 'Ошибка', 'Введите корректное числовое значение смещения')
            return

        parameter_names = self._get_parameters_to_modify(target)
        if not parameter_names:
            QMessageBox.information(self, 'Информация', 'Нет графиков для сдвига')
            return

        axis_key = 'x' if axis == 'Ось X' else 'y'
        ops_key = 'ops_x' if axis_key == 'x' else 'ops_y'

        for name in parameter_names:
            self.plot_data[name][ops_key].append(('shift', shift_value))
            self._rebuild_display_data(name)

        self._refresh_all_axes()
        self.refresh_mode_decorations()

    def reset_data_shift(self):
        """Сбрасывает все операции сдвига по выбранной оси."""
        axis = self.shift_axis_combo.currentText()
        target = self.shift_target_combo.currentText()
        parameter_names = self._get_parameters_to_modify(target)

        if not parameter_names:
            QMessageBox.information(self, 'Информация', 'Нет графиков для сброса сдвига')
            return

        axis_key = 'x' if axis == 'Ось X' else 'y'
        changed = False

        for name in parameter_names:
            ops_key = 'ops_x' if axis_key == 'x' else 'ops_y'
            old_len = len(self.plot_data[name][ops_key])
            self._remove_ops_of_kind(name, axis_key, 'shift')
            changed = changed or len(self.plot_data[name][ops_key]) != old_len

        if not changed:
            QMessageBox.information(self, 'Информация', 'Сдвиг по выбранной оси не применялся')
            return

        self._refresh_all_axes()
        self.refresh_mode_decorations()

    # Время и GPS-подписи

    def _on_time_type_combo_changed(self, text: str):
        """Локальная обработка выбора типа времени."""
        self.time_type_changed.emit(text)
        self.update_gps_date_label()
        axes = list(self.time_axes.values())
        if self.common_time_axis is not None:
            axes.append(self.common_time_axis)

        for axis in axes:
            axis.picture = None
            axis.update()

    def update_gps_date_label(self):
        """Обновляет подпись даты GPS в верхней панели."""
        if self.time_type_combo.currentText() != 'GPS':
            self.gps_date_label.setText('')
            return

        if self._has_custom_x_transform():
            self.gps_date_label.setText('Дата GPS: display X')
            return

        if self.master_view_box is None:
            self.gps_date_label.setText('')
            return

        x_range = self.master_view_box.viewRange()[0]
        x_center = (x_range[0] + x_range[1]) / 2.0

        try:
            dt = datetime.fromtimestamp(x_center, tz=timezone.utc)
            self.gps_date_label.setText(f'Дата GPS: {dt.strftime("%Y-%m-%d")}')
        except Exception:
            self.gps_date_label.setText('')

    def set_time_offset(self, offset: float):
        """Сохраняет смещение TimeUS -> GPS и обновляет GPS-подписи."""
        self.time_offset = offset
        self.update_gps_date_label()
        axes = list(self.time_axes.values())
        if self.common_time_axis is not None:
            axes.append(self.common_time_axis)

        for axis in axes:
            axis.picture = None
            axis.update()
