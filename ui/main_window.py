import os
import sys
import json
from datetime import datetime, timezone

from PyQt5.QtCore import Qt, QThread, QTimer, pyqtSignal, QByteArray
from PyQt5.QtGui import QColor, QPalette
from PyQt5.QtWidgets import (QAction, QActionGroup, QApplication, QComboBox, QDockWidget,
                             QFileDialog, QFormLayout, QHBoxLayout, QLabel,
                             QLineEdit, QMainWindow, QMessageBox, QProgressBar,
                             QPushButton, QStatusBar, QTextEdit, QToolBar,
                             QVBoxLayout, QWidget, QColorDialog, QSizePolicy)

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from log_processor import LogProcessor
from ui.parameter_tree import ParameterTreeWidget
from ui.plot_widget import PlotWidget

CONFIG_FORMAT_VERSION = 1
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load_flight_modes():
    """Таблицы названий режимов из utils/flight_modes.json: {тип: {номер: название}}."""
    candidates = [os.path.join(BASE_DIR, 'utils', 'flight_modes.json')]
    bundle_dir = getattr(sys, '_MEIPASS', None)
    if bundle_dir:
        candidates.insert(0, os.path.join(bundle_dir, 'utils', 'flight_modes.json'))
    for path in candidates:
        try:
            with open(path, 'r', encoding='utf-8') as modes_file:
                raw = json.load(modes_file)
        except (OSError, json.JSONDecodeError) as error:
            print(f'Не удалось загрузить названия режимов из {path}: {error}')
            continue
        tables = {}
        for vehicle, modes in raw.items():
            if vehicle.startswith('_') or not isinstance(modes, dict):
                continue
            table = {}
            for number, name in modes.items():
                try:
                    table[int(number)] = str(name)
                except (TypeError, ValueError):
                    continue
            tables[vehicle] = table
        return tables
    return {}


class ParseThread(QThread):
    finished = pyqtSignal(bool)
    progress = pyqtSignal(str)

    def __init__(self, processor, file_path):
        super().__init__()
        self.processor = processor
        self.file_path = file_path

    def run(self):
        """Запускает парсинг лога в отдельном потоке, чтобы интерфейс не зависал."""
        self.progress.emit('Парсинг MAVLink лога...')
        try:
            self.processor.parse_log()
            self.finished.emit(True)
        except Exception as e:
            print(f'Ошибка парсинга: {e}')
            self.finished.emit(False)


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.processor = None
        self.current_plots = {}  # parameter_name: (x_data, y_data, color)
        self.current_time_type = None
        self.last_cursor_time = None
        self._updating_export_fields = False
        self.manual_time_sync_record = None
        self._pending_configuration = None
        self.current_log_path = None
        self.flight_modes = load_flight_modes()
        self.mode_vehicle_choice = 'auto'   # 'auto' или ключ из flight_modes.json
        self.init_ui()

    def init_ui(self):
        """Инициализация основного окна приложения."""
        self.setWindowTitle('UAVLogViewer')
        self.setGeometry(100, 100, 1600, 900)

        # Центральная область — график занимает основное пространство окна.
        central_widget = QWidget()

        central_widget.setMinimumWidth(0)
        central_widget.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Expanding)

        self.setCentralWidget(central_widget)

        main_layout = QHBoxLayout(central_widget)
        main_layout.setContentsMargins(0, 0, 0, 0)

        # Виджет графиков.
        self.plot_widget = PlotWidget()

        self.plot_widget.setMinimumWidth(0)
        self.plot_widget.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Expanding)

        self.plot_widget.time_type_changed.connect(self.on_time_type_changed)
        self.plot_widget.cursor_position_changed.connect(self.on_cursor_position_changed)
        self.plot_widget.active_plot_changed.connect(self.on_active_plot_changed)
        self.plot_widget.export_range_changed.connect(self.on_export_range_changed)
        self.plot_widget.manual_time_sync_requested.connect(
            self.on_manual_time_sync_requested
        )
        self.plot_widget.plot_close_requested.connect(self.on_plot_close_requested)
        self.plot_widget.parameter_drop_requested.connect(self.on_parameter_drop_requested)
        self.current_time_type = self.plot_widget.time_type_combo.currentText()
        main_layout.addWidget(self.plot_widget)

        # Графики располагаются в основном окне. Их можно менять в размерах,
        # перемещать за заголовки и выносить отдельно двойным щелчком.
        self.setDockNestingEnabled(True)
        self.setDockOptions(QMainWindow.AllowNestedDocks | QMainWindow.AllowTabbedDocks)

        self.setCorner(Qt.BottomRightCorner, Qt.RightDockWidgetArea)

        # Боковые/нижние панели.
        self.create_parameter_dock()
        self.create_cursor_info_dock()
        self.create_export_dock()

        self.resizeDocks([self.cursor_info_dock], [200], Qt.Vertical)
        self.resizeDocks([self.parameter_dock], [300], Qt.Horizontal)

        # Статусная строка и индикатор загрузки.
        self.status_bar = QStatusBar()
        self.setStatusBar(self.status_bar)

        self.progress_bar = QProgressBar()
        self.progress_bar.setVisible(False)
        self.progress_bar.setMaximumWidth(200)
        self.status_bar.addPermanentWidget(self.progress_bar)

        # Меню и панель инструментов.
        self.create_menu()
        self.create_toolbar()
        layout_menu = self.menuBar().addMenu('Расположение графиков')
        layout_menu.addAction('Показать все графики', self.plot_widget.show_all_graphs)
        layout_menu.addAction('Восстановить сетку', self.plot_widget.reset_graph_layout)
        layout_menu.addAction('Объединить графики', self.plot_widget.merge_graphs_dialog)
        layout_menu.addAction('Разделить графики', self.plot_widget.split_graphs_dialog)

        self.status_bar.showMessage('Готов к работе. Выберите файл лога для анализа.')

    def create_parameter_dock(self):
        """Создаёт dock-панель с деревом MAVLink-параметров."""
        dock_widget = QDockWidget('Параметры MAVLink', self)
        dock_widget.setObjectName('parameter_dock')
        dock_widget.setAllowedAreas(Qt.LeftDockWidgetArea | Qt.RightDockWidgetArea)
        dock_widget.setFeatures(QDockWidget.DockWidgetMovable | QDockWidget.DockWidgetFloatable)

        self.parameter_dock = dock_widget

        self.tree_widget = ParameterTreeWidget()

        self.tree_widget.setMinimumWidth(0)
        self.tree_widget.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Expanding)

        self.tree_widget.parameter_toggled.connect(self.on_parameter_toggled)
        self.tree_widget.color_changed.connect(self.on_color_changed)

        dock_widget.setWidget(self.tree_widget)
        self.addDockWidget(Qt.RightDockWidgetArea, dock_widget)

    def create_cursor_info_dock(self):
        """Создаёт нижнюю панель с информацией о точке под курсором."""
        info_dock = QDockWidget('Информация о точке', self)
        info_dock.setObjectName('cursor_info_dock')
        info_dock.setAllowedAreas(Qt.AllDockWidgetAreas)

        self.cursor_info_dock = info_dock

        info_dock.setFeatures(
            QDockWidget.DockWidgetClosable |
            QDockWidget.DockWidgetMovable |
            QDockWidget.DockWidgetFloatable
        )

        self.cursor_info_text = QTextEdit()
        self.cursor_info_text.setReadOnly(True)
        self.cursor_info_text.setStyleSheet('font-family: monospace;')

        self.cursor_info_text.setMinimumHeight(0)
        self.cursor_info_text.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)

        info_dock.setMinimumHeight(0)
        info_dock.setWidget(self.cursor_info_text)
        self.addDockWidget(Qt.BottomDockWidgetArea, info_dock)

    def create_export_dock(self):
        """Создаёт панель экспорта CSV и элементы выбора диапазона."""
        self.export_dock = QDockWidget('Экспорт CSV', self)
        self.export_dock.setObjectName('export_dock')
        self.export_dock.setAllowedAreas(Qt.LeftDockWidgetArea | Qt.RightDockWidgetArea)
        self.export_dock.setFeatures(QDockWidget.DockWidgetMovable | QDockWidget.DockWidgetFloatable)

        panel = QWidget()
        layout = QVBoxLayout(panel)

        # Короткая подсказка по порядку работы с экспортом.
        hint = QLabel(
            '1) Отметьте нужные графики.\n'
            '2) Либо включите режим выбора диапазона кликами, либо назначьте начало/конец следующим кликом.\n'
            '3) При необходимости отредактируйте границы вручную.\n'
            '4) Выберите каталог и выполните экспорт.'
        )
        hint.setWordWrap(True)
        layout.addWidget(hint)
        self.export_time_hint = QLabel('')
        self.export_time_hint.setWordWrap(True)
        self.export_time_hint.setStyleSheet('color: gray;')
        layout.addWidget(self.export_time_hint)

        # Основные поля экспорта.
        form = QFormLayout()
        self.export_form = form

        self.export_mode_combo = QComboBox()
        self.export_mode_combo.addItems([
            'Все графики одним файлом',
            'Каждый график в отдельный файл',
        ])
        self.export_mode_combo.currentTextChanged.connect(self.update_export_mode_ui)
        form.addRow('Режим:', self.export_mode_combo)

        self.export_delimiter_edit = QLineEdit(';')
        self.export_delimiter_edit.setMaxLength(1)
        form.addRow('Разделитель:', self.export_delimiter_edit)

        self.export_start_edit = QLineEdit()
        self.export_start_edit.setPlaceholderText('Начало диапазона, сек')
        self.export_start_edit.editingFinished.connect(self.apply_export_range_from_fields)
        form.addRow('Начало TimeUS:', self.export_start_edit)

        self.export_end_edit = QLineEdit()
        self.export_end_edit.setPlaceholderText('Конец диапазона, сек')
        self.export_end_edit.editingFinished.connect(self.apply_export_range_from_fields)
        form.addRow('Конец TimeUS:', self.export_end_edit)

        self.export_directory_edit = QLineEdit()
        form.addRow('Каталог:', self.export_directory_edit)

        self.export_filename_edit = QLineEdit('export')
        form.addRow('Имя файла:', self.export_filename_edit)

        layout.addLayout(form)

        # Выбор папки сохранения.
        browse_row = QHBoxLayout()
        self.export_browse_btn = QPushButton('Выбрать каталог...')
        self.export_browse_btn.clicked.connect(self.choose_export_directory)
        browse_row.addWidget(self.export_browse_btn)
        layout.addLayout(browse_row)

        # Выбор диапазона двумя кликами и очистка границ.
        range_row = QHBoxLayout()
        self.export_select_btn = QPushButton('Выбор диапазона кликами')
        self.export_select_btn.setCheckable(True)
        self.export_select_btn.toggled.connect(self.on_export_selection_toggled)
        range_row.addWidget(self.export_select_btn)

        self.export_clear_btn = QPushButton('Очистить границы')
        self.export_clear_btn.clicked.connect(self.clear_export_range)
        range_row.addWidget(self.export_clear_btn)
        layout.addLayout(range_row)

        # Одноразовый выбор только начала или только конца диапазона.
        click_row = QHBoxLayout()
        self.export_start_pick_btn = QPushButton('Начало: следующий клик')
        self.export_start_pick_btn.setCheckable(True)
        self.export_start_pick_btn.clicked.connect(self.arm_export_start_pick)
        click_row.addWidget(self.export_start_pick_btn)

        self.export_end_pick_btn = QPushButton('Конец: следующий клик')
        self.export_end_pick_btn.setCheckable(True)
        self.export_end_pick_btn.clicked.connect(self.arm_export_end_pick)
        click_row.addWidget(self.export_end_pick_btn)
        layout.addLayout(click_row)

        self.export_info_label = QLabel('Диапазон не выбран')
        self.export_info_label.setWordWrap(True)
        layout.addWidget(self.export_info_label)

        self.export_btn = QPushButton('Выгрузить CSV')
        self.export_btn.clicked.connect(self.export_csv)
        layout.addWidget(self.export_btn)

        layout.addStretch()

        self.export_dock.setWidget(panel)
        self.addDockWidget(Qt.LeftDockWidgetArea, self.export_dock)
        self.export_dock.hide()

        self.update_export_mode_ui()
        self._update_export_time_labels()

    def _update_export_time_labels(self):
        """Границы экспорта задаются в текущей шкале времени графиков."""
        time_type = self.plot_widget.time_type_combo.currentText() or 'TimeUS'
        unit = 'GPS, сек Unix' if time_type == 'GPS' else 'TimeUS, сек'
        for edit, title in ((self.export_start_edit, 'Начало'), (self.export_end_edit, 'Конец')):
            label = self.export_form.labelForField(edit)
            if label is not None:
                label.setText(f'{title} ({time_type}):')
            edit.setPlaceholderText(f'{title} диапазона, {unit}')
        self.export_time_hint.setText(
            f'Границы — в шкале «{time_type}». В CSV всегда пишутся TimeUS (мкс) и TimeGPS.'
        )

    def create_menu(self):
        """Создаёт главное меню приложения."""
        menubar = self.menuBar()

        # Меню «Файл».
        file_menu = menubar.addMenu('Файл')

        open_action = QAction('Открыть лог', self)
        open_action.triggered.connect(self.open_file)
        file_menu.addAction(open_action)

        save_config_action = QAction('Сохранить конфигурацию', self)
        save_config_action.setShortcut('Ctrl+S')
        save_config_action.triggered.connect(self.save_configuration)
        file_menu.addAction(save_config_action)

        load_config_action = QAction('Открыть конфигурацию', self)
        load_config_action.setShortcut('Ctrl+Shift+O')
        load_config_action.triggered.connect(self.load_configuration)
        file_menu.addAction(load_config_action)

        export_action = QAction('Экспорт CSV', self)
        export_action.triggered.connect(self.toggle_export_panel)
        file_menu.addAction(export_action)

        clear_action = QAction('Очистить все графики', self)
        clear_action.triggered.connect(self.clear_all_plots)
        file_menu.addAction(clear_action)

        time_menu = menubar.addMenu('Время')
        manual_sync_action = QAction('Выбрать метку сопряжения GPS', self)
        manual_sync_action.triggered.connect(self.start_manual_time_sync)
        time_menu.addAction(manual_sync_action)
        reset_sync_action = QAction('Сбросить ручное сопряжение', self)
        reset_sync_action.triggered.connect(self.reset_manual_time_sync)
        time_menu.addAction(reset_sync_action)

        file_menu.addSeparator()

        exit_action = QAction('Выход', self)
        exit_action.triggered.connect(self.close)
        file_menu.addAction(exit_action)

        # Меню «Вид».
        view_menu = menubar.addMenu('Вид')

        # Вариант 1 — параметры MAVLink справа на всю высоту
        parameters_corner_action = view_menu.addAction("Правый нижний угол: Параметры MAVLink")

        parameters_corner_action.triggered.connect(lambda: self.set_dock_corner_mode("parameters"))

        # Вариант 2 — информация о точке занимает низ
        info_corner_action = view_menu.addAction("Правый нижний угол: Информация о точке")

        info_corner_action.triggered.connect(lambda: self.set_dock_corner_mode("info"))

        reset_all_action = QAction('Сбросить масштаб всех графиков', self)
        reset_all_action.triggered.connect(self.plot_widget.reset_all_plots)
        view_menu.addAction(reset_all_action)

        cursor_info_action = self.cursor_info_dock.toggleViewAction()

        cursor_info_action.setText('Показать панель информации о точке')

        view_menu.addAction(cursor_info_action)

        reset_active_action = QAction('Сбросить масштаб активного графика', self)
        reset_active_action.triggered.connect(self.plot_widget.reset_active_plot)
        view_menu.addAction(reset_active_action)

        view_menu.addSeparator()

        export_panel_action = QAction('Показать панель экспорта', self)
        export_panel_action.triggered.connect(self.toggle_export_panel)
        view_menu.addAction(export_panel_action)

        change_color_action = QAction('Изменить цвет активного графика', self)
        change_color_action.triggered.connect(self.change_active_plot_color)
        view_menu.addAction(change_color_action)

        view_menu.addSeparator()
        self.mode_names_action = QAction('Режимы MODE: названия и цветная заливка', self)
        self.mode_names_action.setCheckable(True)
        self.mode_names_action.setChecked(True)
        self.mode_names_action.toggled.connect(
            lambda checked: self.plot_widget.set_mode_display(show_names=checked)
        )
        view_menu.addAction(self.mode_names_action)

        self.mode_bands_all_action = QAction('Заливка режимов на всех графиках', self)
        self.mode_bands_all_action.setCheckable(True)
        self.mode_bands_all_action.toggled.connect(
            lambda checked: self.plot_widget.set_mode_display(on_all=checked)
        )
        view_menu.addAction(self.mode_bands_all_action)

        self.vehicle_menu = view_menu.addMenu('Тип аппарата (названия режимов)')
        self.vehicle_action_group = QActionGroup(self)
        self.vehicle_action_group.setExclusive(True)
        self.vehicle_actions = {}
        for key in ['auto'] + list(self.flight_modes):
            action = QAction('Автоопределение' if key == 'auto' else key, self)
            action.setCheckable(True)
            action.setChecked(key == 'auto')
            action.triggered.connect(lambda _checked=False, k=key: self.set_mode_vehicle(k))
            self.vehicle_action_group.addAction(action)
            self.vehicle_menu.addAction(action)
            self.vehicle_actions[key] = action

        # Меню «Справка».
        help_menu = menubar.addMenu('Справка')
        about_action = QAction('О программе', self)
        about_action.triggered.connect(self.show_about)
        help_menu.addAction(about_action)

    def create_toolbar(self):
        """Создаёт верхнюю панель инструментов."""
        toolbar = QToolBar('Основные инструменты')
        toolbar.setObjectName('main_toolbar')
        self.addToolBar(Qt.TopToolBarArea, toolbar)

        open_btn = QPushButton('Открыть лог')
        open_btn.clicked.connect(self.open_file)
        toolbar.addWidget(open_btn)

        toolbar.addSeparator()

        export_btn = QPushButton('Экспорт CSV')
        export_btn.clicked.connect(self.toggle_export_panel)
        toolbar.addWidget(export_btn)

        toolbar.addSeparator()

        clear_btn = QPushButton('Очистить все')
        clear_btn.clicked.connect(self.clear_all_plots)
        toolbar.addWidget(clear_btn)

        toolbar.addSeparator()

        self.active_plot_label = QLabel('Активный график: нет')
        toolbar.addWidget(self.active_plot_label)

        toolbar.addSeparator()

        self.color_btn = QPushButton('Изменить цвет')
        self.color_btn.clicked.connect(self.change_active_plot_color)
        self.color_btn.setEnabled(False)
        toolbar.addWidget(self.color_btn)

    def on_plot_close_requested(self, parameter_name):
        """Кнопка ✕ на панели графика: снимаем галочку параметра (график удалится)."""
        checkbox = self.tree_widget.parameter_checkboxes.get(parameter_name)
        if checkbox is not None and checkbox.isChecked():
            checkbox.setChecked(False)
        elif parameter_name in self.current_plots:
            self.remove_plot(parameter_name)

    def on_parameter_drop_requested(self, parameter_name, target, zone):
        """Параметр перетащен из дерева: добавить график и поставить в указанную зону."""
        checkbox = self.tree_widget.parameter_checkboxes.get(parameter_name)
        if checkbox is None:
            return
        if parameter_name not in self.current_plots:
            checkbox.setChecked(True)
            if parameter_name not in self.current_plots:
                return
        if target and zone:
            self.plot_widget.place_parameter(parameter_name, target, zone)
            QTimer.singleShot(0, self.plot_widget.reset_all_plots)

    def _effective_vehicle(self):
        if self.mode_vehicle_choice != 'auto':
            return self.mode_vehicle_choice
        if self.processor is not None:
            return self.processor.vehicle_type
        return None

    def set_mode_vehicle(self, key):
        """Выбор таблицы названий режимов: 'auto' или тип аппарата."""
        if key != 'auto' and key not in self.flight_modes:
            key = 'auto'
        self.mode_vehicle_choice = key
        action = self.vehicle_actions.get(key)
        if action is not None and not action.isChecked():
            action.setChecked(True)
        self._update_mode_info()

    def _update_mode_info(self):
        """Передаёт графикам интервалы режимов в текущей шкале и их названия."""
        auto_action = self.vehicle_actions.get('auto')
        detected = self.processor.vehicle_type if self.processor is not None else None
        if auto_action is not None:
            auto_action.setText(f'Автоопределение ({detected or "не определён"})')
        if self.processor is None:
            self.plot_widget.set_mode_info([], {})
            return
        time_type = self.plot_widget.time_type_combo.currentText() or 'TimeUS'
        intervals = self.processor.get_mode_intervals(time_type)
        names = self.flight_modes.get(self._effective_vehicle() or '', {})
        self.plot_widget.set_mode_info(intervals, names)

    def show_export_panel(self):
        """Показывает панель экспорта и поднимает её поверх остальных dock-панелей."""
        self.export_dock.show()
        self.export_dock.raise_()

    def toggle_export_panel(self):
        """Переключает видимость панели экспорта CSV."""
        if self.export_dock.isVisible():
            self.export_dock.hide()
        else:
            self.show_export_panel()

    def update_export_mode_ui(self):
        """Обновляет доступность поля имени файла в зависимости от режима экспорта."""
        single_file_mode = self.export_mode_combo.currentIndex() == 0
        self.export_filename_edit.setEnabled(single_file_mode)
        if single_file_mode:
            self.export_filename_edit.setPlaceholderText('Имя файла без расширения')
        else:
            self.export_filename_edit.setPlaceholderText('Не используется в этом режиме')

    def choose_export_directory(self):
        """Открывает диалог выбора директории для сохранения CSV."""
        directory = QFileDialog.getExistingDirectory(
            self,
            'Выберите директорию для сохранения CSV',
            self.export_directory_edit.text().strip() or os.getcwd(),
        )
        if directory:
            self.export_directory_edit.setText(directory)

    def _parse_optional_float(self, text: str):
        """Преобразует поле диапазона в float; пустое поле считается незаданной границей."""
        cleaned = text.strip().replace(',', '.')
        if not cleaned:
            return None
        return float(cleaned)

    def apply_export_range_from_fields(self):
        """Применяет диапазон экспорта, введённый вручную в текстовые поля."""
        if self._updating_export_fields:
            return

        try:
            start_value = self._parse_optional_float(self.export_start_edit.text())
            end_value = self._parse_optional_float(self.export_end_edit.text())
        except ValueError:
            QMessageBox.warning(self, 'Ошибка', 'Границы диапазона должны быть числами')
            self.on_export_range_changed(*self.plot_widget.get_export_range())
            return

        self.plot_widget.set_export_range(start_value, end_value)

    def on_export_range_changed(self, start_time, end_time):
        """Синхронизирует текстовые поля и подпись при изменении диапазона на графике."""
        self._updating_export_fields = True
        try:
            self.export_start_edit.setText('' if start_time is None else f'{start_time:.6f}')
            self.export_end_edit.setText('' if end_time is None else f'{end_time:.6f}')
        finally:
            self._updating_export_fields = False

        # Если одноразовый выбор кликом завершился, кнопки нужно визуально отжать.
        if getattr(self, 'export_start_pick_btn', None) is not None or getattr(self, 'export_end_pick_btn', None) is not None:
            if self.plot_widget.export_selection_target is None:
                self._set_single_pick_buttons(False, False)

        if start_time is None and end_time is None:
            self.export_info_label.setText('Диапазон не выбран')
        elif start_time is None:
            self.export_info_label.setText(f'Выбран только конец: {end_time:.6f} сек')
        elif end_time is None:
            self.export_info_label.setText(f'Выбрано только начало: {start_time:.6f} сек')
        else:
            self.export_info_label.setText(
                f'Диапазон: {start_time:.6f} .. {end_time:.6f} сек '
                f'(длительность {end_time - start_time:.6f} сек)'
            )

    def _set_single_pick_buttons(self, start_checked: bool, end_checked: bool):
        """Без лишних сигналов выставляет состояние кнопок одноразового выбора границы."""
        if hasattr(self, 'export_start_pick_btn'):
            self.export_start_pick_btn.blockSignals(True)
            self.export_start_pick_btn.setChecked(bool(start_checked))
            self.export_start_pick_btn.blockSignals(False)
        if hasattr(self, 'export_end_pick_btn'):
            self.export_end_pick_btn.blockSignals(True)
            self.export_end_pick_btn.setChecked(bool(end_checked))
            self.export_end_pick_btn.blockSignals(False)

    def on_export_selection_toggled(self, enabled):
        """Включает/выключает режим выбора экспортного диапазона кликами по графику."""
        if enabled and not self.current_plots:
            QMessageBox.information(self, 'Информация', 'Сначала отобразите хотя бы один график')
            self.export_select_btn.blockSignals(True)
            self.export_select_btn.setChecked(False)
            self.export_select_btn.blockSignals(False)
            return

        if enabled:
            self._set_single_pick_buttons(False, False)

        self.plot_widget.set_export_selection_enabled(enabled)
        if enabled:
            self.status_bar.showMessage('Режим выбора диапазона включён: поставьте начало и конец кликами по графику')
        else:
            self.status_bar.showMessage('Режим выбора диапазона выключен')

    def clear_export_range(self):
        """Очищает выбранные границы экспортного диапазона."""
        self._set_single_pick_buttons(False, False)
        self.plot_widget.clear_export_selection()

    def arm_export_boundary_pick(self, boundary_name):
        """Готовит одноразовый выбор начала или конца диапазона следующим кликом."""
        if not self.current_plots:
            QMessageBox.information(self, 'Информация', 'Сначала отобразите хотя бы один график')
            self._set_single_pick_buttons(False, False)
            return

        # Одноразовый выбор границы не должен конфликтовать с режимом выбора диапазона.
        self.export_select_btn.blockSignals(True)
        self.export_select_btn.setChecked(False)
        self.export_select_btn.blockSignals(False)
        self.plot_widget.set_export_selection_enabled(False)
        self.plot_widget.set_next_export_boundary(boundary_name)

        self._set_single_pick_buttons(boundary_name == 'start', boundary_name == 'end')
        label = 'начало' if boundary_name == 'start' else 'конец'
        self.status_bar.showMessage(f'Выберите {label} диапазона одним следующим кликом по графику')

    def arm_export_start_pick(self, checked=False):
        """Обработчик кнопки одноразового выбора начала диапазона."""
        if checked:
            self.arm_export_boundary_pick('start')
        else:
            if self.plot_widget.export_selection_target == 'start':
                self.plot_widget.set_next_export_boundary(None)
            self._set_single_pick_buttons(False, self.export_end_pick_btn.isChecked())
            self.status_bar.showMessage('Выбор начала следующим кликом отменён')

    def arm_export_end_pick(self, checked=False):
        """Обработчик кнопки одноразового выбора конца диапазона."""
        if checked:
            self.arm_export_boundary_pick('end')
        else:
            if self.plot_widget.export_selection_target == 'end':
                self.plot_widget.set_next_export_boundary(None)
            self._set_single_pick_buttons(self.export_start_pick_btn.isChecked(), False)
            self.status_bar.showMessage('Выбор конца следующим кликом отменён')

    def open_file(self):
        """Открывает диалог выбора MAVLink-лога."""
        file_path, _ = QFileDialog.getOpenFileName(
            self,
            'Выберите MAVLink лог',
            '',
            'MAVLink логи (*.tlog *.bin *.log);;Все файлы (*)',
        )
        if file_path:
            self.load_file(file_path)

    def load_file(self, file_path):
        """Создаёт LogProcessor и запускает парсинг выбранного файла."""
        self.current_log_path = os.path.abspath(file_path)
        self.manual_time_sync_record = None
        self.plot_widget.set_manual_sync_selection_enabled(False)
        self.plot_widget.clear_manual_sync_marker()
        self.status_bar.showMessage(f'Загрузка файла: {os.path.basename(file_path)}')
        self.progress_bar.setVisible(True)
        self.progress_bar.setRange(0, 0)

        # Перед загрузкой нового лога убираем старые графики и выбранные параметры.
        self.clear_all_plots()
        self.processor = LogProcessor(file_path)

        # Парсинг выполняется в отдельном потоке.
        self.parse_thread = ParseThread(self.processor, file_path)
        self.parse_thread.finished.connect(self.on_parse_finished)
        self.parse_thread.progress.connect(self.status_bar.showMessage)
        self.parse_thread.start()

    def start_manual_time_sync(self):
        if self.processor is None:
            QMessageBox.information(self, 'Информация', 'Сначала откройте файл лога')
            return
        if not any(name.startswith('GPS.') for name in self.current_plots):
            QMessageBox.information(
                self,
                'Информация',
                'Добавьте график параметра GPS, чтобы выбрать точку сопряжения',
            )
            return

        self.plot_widget.set_export_selection_enabled(False)
        self.plot_widget.set_next_export_boundary(None)
        if hasattr(self, 'export_select_btn'):
            self.export_select_btn.setChecked(False)
        self._set_single_pick_buttons(False, False)
        self.plot_widget.set_manual_sync_selection_enabled(True)
        self.status_bar.showMessage(
            'Выберите точку на графике параметра GPS для ручного сопряжения'
        )

    def on_manual_time_sync_requested(self, parameter_name, point_index):
        if self.processor is None or not parameter_name.startswith('GPS.'):
            return

        record = self.processor.get_parameter_record(
            parameter_name,
            point_index,
            self.plot_widget.time_type_combo.currentText(),
        )
        if record is None:
            QMessageBox.warning(
                self,
                'Ручное сопряжение',
                'Не удалось определить выбранную GPS-запись.',
            )
            return

        gps_week = record['data'].get('GWk')
        gps_ms = record['data'].get('GMS')
        time_us = record['timestamp'].get('TimeUS_raw')
        if gps_week is None or gps_ms is None or time_us is None:
            QMessageBox.warning(
                self,
                'Ручное сопряжение',
                'Выбранная GPS-запись не содержит GWk, GMS и исходный TimeUS.',
            )
            return

        try:
            self.processor.set_manual_time_sync(gps_week, gps_ms, time_us)
        except (TypeError, ValueError) as error:
            QMessageBox.warning(self, 'Ручное сопряжение', str(error))
            return

        self.manual_time_sync_record = {
            'GWk': int(gps_week),
            'GMS': int(gps_ms),
            'TimeUS': int(time_us),
            'record_id': int(record['record_id']),
            'parameter_name': parameter_name,
        }
        self.plot_widget.set_time_offset(self._get_active_time_offset() or 0.0)
        self._refresh_plot_time_data()
        self._refresh_manual_sync_marker()
        self._update_mode_info()
        self.status_bar.showMessage(
            f'Ручное сопряжение: GWk={int(gps_week)}, GMS={int(gps_ms)} '
            f'== TimeUS={int(time_us)} мкс (точка {parameter_name})'
        )

    def reset_manual_time_sync(self):
        if self.processor is None:
            QMessageBox.information(self, 'Информация', 'Сначала откройте файл лога')
            return
        self.processor.clear_manual_time_sync()
        self.manual_time_sync_record = None
        self.plot_widget.set_manual_sync_selection_enabled(False)
        self.plot_widget.set_time_offset(self._get_active_time_offset() or 0.0)
        self._refresh_plot_time_data()
        self.plot_widget.clear_manual_sync_marker()
        self._update_mode_info()
        self.status_bar.showMessage('Ручное сопряжение сброшено; используется автоматическое')

    def _get_active_time_offset(self):
        if self.processor is None:
            return None
        return self.processor.get_active_offset()

    def _refresh_plot_time_data(self):
        if self.processor is None:
            return
        time_type = self.plot_widget.time_type_combo.currentText()
        for parameter_name, (_, _, color) in list(self.current_plots.items()):
            x_data, y_data = self.processor.get_parameter_data(parameter_name, time_type)
            if x_data is None or y_data is None:
                continue
            self.current_plots[parameter_name] = (x_data, y_data, color)
            self.plot_widget.update_plot_data(parameter_name, x_data, y_data)
        self.plot_widget.refresh_time_data()

    def _manual_sync_marker_time(self):
        """Положение метки сопряжения в текущей шкале времени."""
        if self.processor is None or self.manual_time_sync_record is None:
            return None
        time_us = self.manual_time_sync_record.get('TimeUS')
        if time_us is None:
            return None
        board_seconds = int(time_us) / 1_000_000.0
        if self.plot_widget.time_type_combo.currentText() == 'GPS':
            offset = self._get_active_time_offset()
            return None if offset is None else board_seconds + offset
        return board_seconds

    def _refresh_manual_sync_marker(self):
        marker_time = self._manual_sync_marker_time()
        if marker_time is None:
            self.plot_widget.clear_manual_sync_marker()
        else:
            self.plot_widget.show_manual_sync_marker(marker_time)

    def on_parse_finished(self, success):
        """Обрабатывает результат парсинга и обновляет интерфейс."""
        self.progress_bar.setVisible(False)

        if success:
            self.status_bar.showMessage(
                f'Лог прочитан за {self.processor.parse_seconds:.2f} с '
                f'(парсер: {self.processor.parser_name})'
            )

            # Дерево параметров строится по реально найденным сообщениям и полям.
            parameters_tree = self.processor.get_available_parameters()
            self.tree_widget.update_tree(parameters_tree)

            # Обновляем список доступных временных шкал.
            time_types = self.processor.get_time_types_available()
            current_time_type = self.plot_widget.time_type_combo.currentText()
            self.plot_widget.time_type_combo.clear()
            self.plot_widget.time_type_combo.addItems(time_types)
            self.plot_widget.set_time_offset(
                self._get_active_time_offset() or 0.0
            )

            # По возможности сохраняем предыдущий выбранный тип времени.
            if current_time_type in time_types:
                self.plot_widget.time_type_combo.setCurrentText(current_time_type)
            elif time_types:
                self.plot_widget.time_type_combo.setCurrentText(time_types[0])

            self._update_mode_info()
            self._update_export_time_labels()

            if self._pending_configuration is not None:
                config = self._pending_configuration
                self._pending_configuration = None
                self._restore_loaded_configuration(config)

        else:
            self._pending_configuration = None
            QMessageBox.critical(
                self,
                'Ошибка',
                'Не удалось распарсить файл. Убедитесь, что это корректный MAVLink лог.',
            )
            self.status_bar.showMessage('Ошибка парсинга файла')

    def on_parameter_toggled(self, parameter_name, is_checked, color):
        """Добавляет или удаляет график при переключении чекбокса в дереве."""
        if is_checked:
            if not self.add_plot(parameter_name, color):
                # не удалось добавить – снимаем галочку
                checkbox = self.tree_widget.parameter_checkboxes.get(parameter_name)
                if checkbox:
                    checkbox.blockSignals(True)
                    checkbox.setChecked(False)
                    checkbox.blockSignals(False)
        else:
            self.remove_plot(parameter_name)

    def on_color_changed(self, parameter_name, color):
        """Синхронизирует цвет графика после изменения цвета в дереве параметров."""
        if parameter_name in self.current_plots:
            self.plot_widget.update_plot_color(parameter_name, color)
            x_data, y_data, _ = self.current_plots[parameter_name]
            self.current_plots[parameter_name] = (x_data, y_data, color)

    def add_plot(self, parameter_name, color):
        """Получает данные параметра из LogProcessor и добавляет их на график."""
        if self.processor is None:
            QMessageBox.warning(self, 'Предупреждение', 'Сначала откройте файл лога')
            return False

        time_type = self.plot_widget.time_type_combo.currentText()

        x_data, y_data = self.processor.get_parameter_data(parameter_name, time_type)

        if x_data is not None and y_data is not None and len(x_data) > 0:
            success = self.plot_widget.add_plot(parameter_name, x_data, y_data, color)
            if success:
                self.current_plots[parameter_name] = (x_data, y_data, color)
                self.plot_widget.set_active_plot(parameter_name)
                self.status_bar.showMessage(f'Добавлен график: {parameter_name}')
            return success
        else:
            # Если данных нет, объясняем пользователю, какие временные шкалы доступны.
            msg_type = parameter_name.split('.')[0]
            stats = self.processor.get_message_statistics()
            if msg_type in stats:
                available_times = stats[msg_type]['available_timestamps']
                message = (
                    f"Для параметра {parameter_name} нет данных с временем '{time_type}'. "
                    f"Доступные типы времени: {', '.join(available_times)}"
                )
            else:
                message = (
                    f"Для параметра {parameter_name} "
                    f"нет данных с временем '{time_type}'"
                )

            QMessageBox.warning(self, 'Данные недоступны', message)
            if parameter_name in self.tree_widget.parameter_checkboxes:
                self.tree_widget.parameter_checkboxes[parameter_name].setChecked(False)
            return False

    def remove_plot(self, parameter_name):
        """Удаляет график из PlotWidget и из списка текущих графиков MainWindow."""
        self.plot_widget.remove_plot(parameter_name)
        if parameter_name in self.current_plots:
            del self.current_plots[parameter_name]
            self.status_bar.showMessage(f'Удален график: {parameter_name}')

    def clear_all_plots(self):
        """Очищает все графики, выбранные чекбоксы и состояние выбора диапазона."""
        self.plot_widget.clear_all_plots()
        self.current_plots.clear()

        # Снимаем чекбоксы без лишних повторных сигналов.
        for checkbox in self.tree_widget.parameter_checkboxes.values():
            checkbox.blockSignals(True)
            checkbox.setChecked(False)
            checkbox.blockSignals(False)

        self.active_plot_label.setText('Активный график: нет')
        self.color_btn.setEnabled(False)
        self.last_cursor_time = None

        if hasattr(self, 'export_select_btn'):
            self.export_select_btn.blockSignals(True)
            self.export_select_btn.setChecked(False)
            self.export_select_btn.blockSignals(False)

        self._set_single_pick_buttons(False, False)

        self.status_bar.showMessage('Все графики очищены')

    def on_time_type_changed(self, time_type):
        """Пересчитывает X графиков в новой шкале, сохраняя раскладку, сдвиги и масштаб."""
        previous = self.current_time_type
        self.current_time_type = time_type
        if not time_type:
            return
        if hasattr(self, 'export_form'):
            self._update_export_time_labels()
        if self.processor is None:
            return

        missing = []
        for name, (_, _, color) in list(self.current_plots.items()):
            x, y = self.processor.get_parameter_data(name, time_type)
            if x is None or not len(x):
                missing.append(name)
                continue
            self.current_plots[name] = (x, y, color)
            self.plot_widget.update_plot_data(name, x, y)
        for name in missing:
            checkbox = self.tree_widget.parameter_checkboxes.get(name)
            if checkbox is not None and checkbox.isChecked():
                checkbox.setChecked(False)
            else:
                self.remove_plot(name)
        if missing:
            self.status_bar.showMessage(
                f'Нет данных в шкале {time_type}, графики убраны: {", ".join(missing)}'
            )

        # Диапазон экспорта переводим в новую шкалу.
        offset = self._get_active_time_offset()
        start, end = self.plot_widget.get_export_range()
        if previous in ('TimeUS', 'GPS') and previous != time_type and (start is not None or end is not None):
            if offset is None:
                self.plot_widget.clear_export_selection()
            else:
                delta = offset if time_type == 'GPS' else -offset
                self.plot_widget.set_export_range(
                    None if start is None else start + delta,
                    None if end is None else end + delta,
                )

        self.plot_widget.refresh_time_data()
        self.plot_widget.reset_all_plots()
        self.plot_widget.update_gps_date_label()
        self._update_mode_info()
        self._refresh_manual_sync_marker()

    def on_cursor_position_changed(self, x_pos, parameter_values):
        """Обновляет панель «Информация о точке» при движении курсора по графику."""
        self.last_cursor_time = x_pos

        if not parameter_values:
            return

        offset = self._get_active_time_offset()
        gps_axis = self.plot_widget.time_type_combo.currentText() == 'GPS'
        time_label = 'GPS' if gps_axis else 'TimeUS'

        def to_dt(ts):
            if gps_axis:
                gps_seconds = ts
            elif offset is not None:
                gps_seconds = ts + offset
            else:
                return None
            try:
                return datetime.fromtimestamp(gps_seconds, tz=timezone.utc)
            except (ValueError, OverflowError, OSError):
                return None

        def time_text(ts):
            if gps_axis:
                dt = to_dt(ts)
                return dt.strftime('%H:%M:%S.%f')[:-3] + ' UTC' if dt else f'{ts:.3f}'
            return f'{ts:.3f} сек'

        dt_gps = to_dt(x_pos)
        if gps_axis:
            info_lines = []
            if offset is not None:
                info_lines.append(f'TimeUS: {x_pos - offset:.3f} сек')
        else:
            info_lines = [f'TimeUS: {x_pos:.3f} сек']

        if dt_gps:
            info_lines.append(f'Дата GPS (UTC):  {dt_gps.strftime("%Y-%m-%d")}')
            info_lines.append(f'Время GPS (UTC): {dt_gps.strftime("%H:%M:%S.%f")[:-3]}')
        else:
            info_lines.append('GPS: недоступно')
        if self.manual_time_sync_record is not None:
            info_lines.append('Сопряжение: ручное')

        mode = self.plot_widget.mode_at(x_pos)
        if mode is not None:
            info_lines.append(f'Режим: {self.plot_widget.mode_label(mode)}')

        # Если выбран экспортный диапазон, показываем его в той же информационной панели.
        export_start, export_end = self.plot_widget.get_export_range()
        if export_start is not None or export_end is not None:
            info_lines.append('')
            info_lines.append(f'Экспортный диапазон ({time_label}):')
            info_lines.append(f'  Начало: {"не задано" if export_start is None else time_text(export_start)}')
            info_lines.append(f'  Конец:  {"не задано" if export_end is None else time_text(export_end)}')

        info_lines.append('')
        active_plot = self.plot_widget.active_plot

        def value_text(name, value):
            if name in ('MODE.Mode', 'MODE.ModeNum'):
                return self.plot_widget.mode_label(value)
            return f'{value:.6f}'

        # Сначала отдельно показываем активный график.
        if active_plot and active_plot in parameter_values:
            active_data = parameter_values[active_plot]
            dt_gps_point = to_dt(active_data['x'])

            info_lines.append(f'► Активный график ({active_plot}):')
            info_lines.append(f'   Значение: {value_text(active_plot, active_data["y"])}')
            info_lines.append(f'   {time_label}:   {time_text(active_data["x"])}')
            if dt_gps_point and not gps_axis:
                info_lines.append(f'   GPS:      {dt_gps_point.strftime("%H:%M:%S.%f")[:-3]} UTC')
            info_lines.append('')

        # Затем список значений всех отображаемых графиков.
        info_lines.append('Все графики:')
        for param_name, data in parameter_values.items():
            marker = '► ' if param_name == active_plot else '  '
            info_lines.append(
                f'{marker}{param_name}: {value_text(param_name, data["y"])} '
                f'({time_label}: {time_text(data["x"])})'
            )

        self._set_cursor_info_text('\n'.join(info_lines))

    def _set_cursor_info_text(self, new_text):
        """Меняет текст панели, не сбрасывая прокрутку (вертикальную и горизонтальную)."""
        if self.cursor_info_text.toPlainText() == new_text:
            return
        v_bar = self.cursor_info_text.verticalScrollBar()
        h_bar = self.cursor_info_text.horizontalScrollBar()
        v_value, h_value = v_bar.value(), h_bar.value()

        def restore():
            v_bar.setValue(min(v_value, v_bar.maximum()))
            h_bar.setValue(min(h_value, h_bar.maximum()))

        self.cursor_info_text.setUpdatesEnabled(False)
        try:
            self.cursor_info_text.setPlainText(new_text)
            restore()
        finally:
            self.cursor_info_text.setUpdatesEnabled(True)
        # Документ может доразмечаться позже — повторяем после обработки событий.
        QTimer.singleShot(0, restore)

    def on_active_plot_changed(self, parameter_name):
        """Обновляет элементы интерфейса при смене активного графика."""
        self.active_plot_label.setText(f'Активный график: {parameter_name}')
        self.color_btn.setEnabled(True)

        # В статусной строке показываем доступные временные шкалы для типа сообщения.
        if self.processor:
            msg_type = parameter_name.split('.')[0]
            stats = self.processor.get_message_statistics()
            if msg_type in stats:
                available_times = stats[msg_type]['available_timestamps']
                self.status_bar.showMessage(
                    f'Активный: {parameter_name}. Доступное время: {", ".join(available_times)}'
                )

    def change_active_plot_color(self):
        """Открывает диалог выбора цвета для активного графика."""
        if not self.plot_widget.active_plot:
            return

        current_color = self.plot_widget.plot_colors.get(self.plot_widget.active_plot, '#1f77b4')
        color = QColorDialog.getColor(QColor(current_color))

        if color.isValid():
            new_color = color.name()

            # Обновляем цвет линии на графике.
            self.plot_widget.update_plot_color(self.plot_widget.active_plot, new_color)

            # Синхронизируем кнопку цвета в дереве параметров.
            if self.plot_widget.active_plot in self.tree_widget.parameter_colors:
                self.tree_widget.set_parameter_color(self.plot_widget.active_plot, new_color)

            # Синхронизируем цвет в списке текущих графиков.
            if self.plot_widget.active_plot in self.current_plots:
                x_data, y_data, _ = self.current_plots[self.plot_widget.active_plot]
                self.current_plots[self.plot_widget.active_plot] = (x_data, y_data, new_color)

            self.status_bar.showMessage(f"Цвет графика '{self.plot_widget.active_plot}' изменен")

    def _get_selected_parameter_names(self):
        """Возвращает имена всех параметров, которые сейчас отображаются на графике."""
        return list(self.current_plots.keys())

    def export_csv(self):
        """Выполняет экспорт выбранных графиков в CSV по выбранному диапазону TimeUS."""
        if self.processor is None:
            QMessageBox.information(self, 'Информация', 'Сначала откройте лог')
            return

        parameter_names = self._get_selected_parameter_names()
        if not parameter_names:
            QMessageBox.information(self, 'Информация', 'Нет отображаемых графиков для экспорта')
            return

        start_time, end_time = self.plot_widget.get_export_range()
        if start_time is None or end_time is None:
            QMessageBox.information(
                self,
                'Информация',
                'Нужно задать и начало, и конец диапазона экспорта',
            )
            return

        delimiter = self.export_delimiter_edit.text() or ';'
        if len(delimiter) != 1:
            QMessageBox.warning(self, 'Ошибка', 'Разделитель должен состоять из одного символа')
            return

        output_directory = self.export_directory_edit.text().strip()
        if not output_directory:
            QMessageBox.information(self, 'Информация', 'Выберите директорию сохранения')
            return

        if not os.path.isdir(output_directory):
            QMessageBox.warning(self, 'Ошибка', 'Указанная директория не существует')
            return

        try:
            if self.export_mode_combo.currentIndex() == 0:
                # Режим: все выбранные параметры в одном CSV-файле.
                file_name = self.export_filename_edit.text().strip() or 'export'
                if not file_name.lower().endswith('.csv'):
                    file_name += '.csv'
                output_path = os.path.join(output_directory, file_name)
                result = self.processor.export_parameters_combined(
                    parameter_names,
                    start_time,
                    end_time,
                    output_path,
                    delimiter,
                    self.plot_widget.time_type_combo.currentText() or 'TimeUS',
                )
                QMessageBox.information(
                    self,
                    'Экспорт завершен',
                    f'Файл сохранён:\n{result["path"]}\n\nСтрок: {result["row_count"]}',
                )
                self.status_bar.showMessage(f'Экспорт завершён: {result["path"]}')
            else:
                # Режим: каждый параметр в отдельный CSV-файл.
                result = self.processor.export_parameters_separate(
                    parameter_names,
                    start_time,
                    end_time,
                    output_directory,
                    delimiter,
                    self.plot_widget.time_type_combo.currentText() or 'TimeUS',
                )
                QMessageBox.information(
                    self,
                    'Экспорт завершен',
                    f'Файлы сохранены в:\n{result["directory"]}\n\n'
                    f'Файлов: {result["file_count"]}\nСтрок суммарно: {result["row_count"]}',
                )
                self.status_bar.showMessage(f'Экспорт завершён в каталог: {result["directory"]}')
        except Exception as e:
            QMessageBox.critical(self, 'Ошибка экспорта', f'Не удалось выполнить экспорт:\n{e}')

    def collect_configuration(self):
        open_plots = [
            name for name in self.plot_widget.graph_order
            if name in self.current_plots
        ]
        open_plots.extend(
            name for name in self.current_plots if name not in open_plots
        )
        log_path = self.current_log_path
        if not log_path and self.processor is not None:
            log_path = self.processor.logfile_path
        export_start, export_end = self.plot_widget.get_export_range()
        return {
            'format_version': CONFIG_FORMAT_VERSION,
            'log_path': os.path.abspath(log_path) if log_path else '',
            'time_type': self.plot_widget.time_type_combo.currentText(),
            'export_range': [export_start, export_end],
            'mode_display': {
                'show_names': self.mode_names_action.isChecked(),
                'bands_on_all': self.mode_bands_all_action.isChecked(),
                'vehicle': self.mode_vehicle_choice,
            },
            'window': {
                'geometry': bytes(self.saveGeometry().toBase64()).decode('ascii'),
                'state': bytes(self.saveState().toBase64()).decode('ascii'),
            },
            'open_plots': open_plots,
            'plot_colors': dict(self.plot_widget.plot_colors),
            'active_plot': self.plot_widget.active_plot,
            'display_mode': self.plot_widget.display_mode,
            'ops_x': {
                name: [list(operation) for operation in data['ops_x']]
                for name, data in self.plot_widget.plot_data.items()
            },
            'ops_y': {
                name: [list(operation) for operation in data['ops_y']]
                for name, data in self.plot_widget.plot_data.items()
            },
            'view_ranges': self.plot_widget.get_view_ranges(),
            'graph_order': list(self.plot_widget.graph_order),
            'graph_groups': dict(self.plot_widget.graph_groups),
            'splitter_layout': self.plot_widget.get_splitter_layout(),
            'floating_graphs': list(self.plot_widget.floating_graphs),
            'manual_time_sync': (
                dict(self.manual_time_sync_record)
                if self.manual_time_sync_record is not None
                else None
            ),
        }

    def save_configuration(self):
        if self.processor is None:
            QMessageBox.information(self, 'Информация', 'Сначала откройте файл лога')
            return
        path, _ = QFileDialog.getSaveFileName(
            self,
            'Сохранить конфигурацию',
            '',
            'Конфигурации UAVLogViewer (*.json);;Все файлы (*)',
        )
        if not path:
            return
        if not path.lower().endswith('.json'):
            path += '.json'
        config = self.collect_configuration()
        if config['log_path']:
            try:
                # Относительный путь позволяет перенести папку «лог + конфигурация» целиком.
                config['log_path_relative'] = os.path.relpath(
                    config['log_path'], os.path.dirname(os.path.abspath(path))
                )
            except ValueError:  # Windows: лог и конфигурация на разных дисках
                pass
        try:
            with open(path, 'w', encoding='utf-8') as config_file:
                json.dump(
                    config,
                    config_file,
                    ensure_ascii=False,
                    indent=2,
                )
        except (OSError, TypeError, ValueError) as error:
            QMessageBox.critical(
                self,
                'Ошибка сохранения',
                f'Не удалось сохранить конфигурацию:\n{error}',
            )
            return
        self.status_bar.showMessage(f'Конфигурация сохранена: {path}')

    def load_configuration(self):
        path, _ = QFileDialog.getOpenFileName(
            self,
            'Открыть конфигурацию',
            '',
            'Конфигурации UAVLogViewer (*.json);;Все файлы (*)',
        )
        if not path:
            return
        try:
            with open(path, 'r', encoding='utf-8') as config_file:
                config = json.load(config_file)
        except (OSError, json.JSONDecodeError) as error:
            QMessageBox.critical(
                self,
                'Ошибка конфигурации',
                f'Не удалось прочитать конфигурацию:\n{error}',
            )
            return
        self.apply_configuration(config, path)

    def apply_configuration(self, config, config_path=None):
        """Проверяет конфигурацию и запускает загрузку указанного в ней лога."""
        if not isinstance(config, dict) or config.get('format_version') != CONFIG_FORMAT_VERSION:
            QMessageBox.warning(
                self,
                'Ошибка конфигурации',
                'Неподдерживаемая версия формата конфигурации.',
            )
            return
        if not isinstance(config.get('open_plots', []), list):
            QMessageBox.warning(
                self,
                'Ошибка конфигурации',
                'Список открытых графиков имеет неверный формат.',
            )
            return
        log_path = config.get('log_path')
        if not isinstance(log_path, str) or not log_path:
            QMessageBox.warning(
                self,
                'Ошибка конфигурации',
                'В конфигурации не указан путь к логу.',
            )
            return
        log_path = os.path.abspath(log_path)
        relative = config.get('log_path_relative')
        if not os.path.isfile(log_path) and config_path and isinstance(relative, str) and relative:
            candidate = os.path.normpath(
                os.path.join(os.path.dirname(os.path.abspath(config_path)), relative)
            )
            if os.path.isfile(candidate):
                log_path = candidate
        if not os.path.isfile(log_path):
            QMessageBox.warning(
                self,
                'Ошибка конфигурации',
                f'Файл лога не найден:\n{log_path}',
            )
            return
        self._pending_configuration = config
        self.load_file(log_path)

    def _restore_loaded_configuration(self, config):
        """Восстанавливает состояние после успешной загрузки лога."""
        time_type = config.get('time_type')
        if isinstance(time_type, str) and self.plot_widget.time_type_combo.findText(time_type) >= 0:
            self.plot_widget.time_type_combo.setCurrentText(time_type)

        mode_display = config.get('mode_display')
        if isinstance(mode_display, dict):
            self.mode_names_action.setChecked(bool(mode_display.get('show_names', True)))
            self.mode_bands_all_action.setChecked(bool(mode_display.get('bands_on_all', False)))
            vehicle = mode_display.get('vehicle', 'auto')
            self.set_mode_vehicle(vehicle if isinstance(vehicle, str) else 'auto')

        sync = config.get('manual_time_sync')
        if isinstance(sync, dict):
            try:
                gps_week = int(sync['GWk'])
                gps_ms = int(sync['GMS'])
                time_us = int(sync['TimeUS'])
                # Пара GWk/GMS == TimeUS самодостаточна: запись в логе для неё не нужна.
                self.processor.set_manual_time_sync(gps_week, gps_ms, time_us)
                self.manual_time_sync_record = {
                    'GWk': gps_week,
                    'GMS': gps_ms,
                    'TimeUS': time_us,
                    'record_id': sync.get('record_id'),
                    'parameter_name': sync.get('parameter_name', 'GPS'),
                }
            except (KeyError, TypeError, ValueError) as error:
                self.manual_time_sync_record = None
                QMessageBox.warning(
                    self,
                    'Ручное сопряжение',
                    f'Не удалось восстановить ручную метку:\n{error}',
                )
        self.plot_widget.set_time_offset(self._get_active_time_offset() or 0.0)

        colors = config.get('plot_colors', {})
        if not isinstance(colors, dict):
            colors = {}
        for parameter_name in config.get('open_plots', []):
            if not isinstance(parameter_name, str):
                continue
            checkbox = self.tree_widget.parameter_checkboxes.get(parameter_name)
            if checkbox is None:
                continue
            color = colors.get(parameter_name, self.tree_widget.get_parameter_color(parameter_name))
            if not isinstance(color, str) or not QColor(color).isValid():
                color = self.tree_widget.get_parameter_color(parameter_name)
            self.tree_widget.set_parameter_color(parameter_name, color)
            checkbox.blockSignals(True)
            checkbox.setChecked(True)
            checkbox.blockSignals(False)
            if self.add_plot(parameter_name, color):
                self.plot_widget.update_plot_color(parameter_name, color)
                x_data, y_data, _ = self.current_plots[parameter_name]
                self.current_plots[parameter_name] = (x_data, y_data, color)

        ops_x = config.get('ops_x', {})
        ops_y = config.get('ops_y', {})
        for name, data in self.plot_widget.plot_data.items():
            for key, source in (('ops_x', ops_x), ('ops_y', ops_y)):
                operations = source.get(name, []) if isinstance(source, dict) else []
                restored = []
                for operation in operations:
                    if (
                        isinstance(operation, (list, tuple))
                        and len(operation) == 2
                        and operation[0] in ('scale', 'shift')
                    ):
                        try:
                            restored.append((operation[0], float(operation[1])))
                        except (TypeError, ValueError):
                            continue
                data[key] = restored
            self.plot_widget._rebuild_display_data(name)

        plot_names = set(self.plot_widget.plot_data)
        saved_order = config.get('graph_order', [])
        if isinstance(saved_order, list):
            self.plot_widget.graph_order = [
                name for name in saved_order
                if isinstance(name, str) and name in plot_names
            ]
        self.plot_widget.graph_order.extend(
            name for name in self.current_plots
            if name not in self.plot_widget.graph_order
        )

        saved_groups = config.get('graph_groups', {})
        if isinstance(saved_groups, dict):
            self.plot_widget.graph_groups = {
                name: group
                for name, group in saved_groups.items()
                if name in plot_names and isinstance(group, str)
            }
        self.plot_widget._normalize_groups()

        valid_group_ids = {
            self.plot_widget._group_of(name) for name in plot_names
        }

        def validate_layout(node):
            if isinstance(node, str):
                return node if node in valid_group_ids else None
            if not isinstance(node, dict):
                return None
            orientation = node.get('orientation')
            children = node.get('children')
            if orientation not in ('horizontal', 'vertical') or not isinstance(children, list):
                return None
            valid_children = [
                child for child in (validate_layout(item) for item in children)
                if child is not None
            ]
            if len(valid_children) == 1:
                return valid_children[0]
            if not valid_children:
                return None
            sizes = node.get('sizes', [])
            if not isinstance(sizes, list):
                sizes = []
            normalized_sizes = []
            for index in range(len(valid_children)):
                try:
                    normalized_sizes.append(max(1, int(sizes[index])))
                except (IndexError, TypeError, ValueError):
                    normalized_sizes.append(1)
            return {
                'orientation': orientation,
                'sizes': normalized_sizes,
                'children': valid_children,
            }

        self.plot_widget.set_splitter_layout(
            validate_layout(config.get('splitter_layout'))
        )
        self.plot_widget._sync_dock_panels()

        display_mode = config.get('display_mode')
        mode_text = 'В одной области' if display_mode == 'single' else 'По ячейкам'
        if self.plot_widget.display_mode_combo.currentText() != mode_text:
            self.plot_widget.display_mode_combo.setCurrentText(mode_text)
        active_plot = config.get('active_plot')
        if active_plot in self.plot_widget.curves:
            self.plot_widget.set_active_plot(active_plot)

        floating_graphs = config.get('floating_graphs', [])
        if display_mode == 'dock' and isinstance(floating_graphs, list):
            for group in floating_graphs:
                if not isinstance(group, str):
                    continue
                group_id = self.plot_widget._group_of(group) if group in plot_names else group
                self.plot_widget._detach_graph(group_id)

        view_ranges = config.get('view_ranges', {})
        QTimer.singleShot(
            0,
            lambda saved=config: self._finish_configuration_restore(saved),
        )

    def _finish_configuration_restore(self, config):
        window = config.get('window')
        if isinstance(window, dict):
            try:
                if window.get('geometry'):
                    self.restoreGeometry(QByteArray.fromBase64(window['geometry'].encode('ascii')))
                if window.get('state'):
                    self.restoreState(QByteArray.fromBase64(window['state'].encode('ascii')))
            except (AttributeError, TypeError, UnicodeEncodeError):
                pass
        self._refresh_plot_time_data()
        self.plot_widget.apply_view_ranges(config.get('view_ranges', {}))
        export_range = config.get('export_range')
        if isinstance(export_range, (list, tuple)) and len(export_range) == 2:
            try:
                self.plot_widget.set_export_range(
                    None if export_range[0] is None else float(export_range[0]),
                    None if export_range[1] is None else float(export_range[1]),
                )
            except (TypeError, ValueError):
                pass
        self._refresh_manual_sync_marker()
        self._update_mode_info()
        self.status_bar.showMessage('Конфигурация восстановлена')

    def show_about(self):
        """Показывает окно «О программе» с краткой справкой по управлению."""
        about_text = """
        <h2>MAVLink Log Analyzer</h2>
        <p>Приложение для анализа логов MAVLink</p>
        <p><b>Управление:</b></p>
        <ul>
            <li><b>Клик по графику</b> — выбор активного графика</li>
            <li><b>Двойной клик</b> — сброс масштаба активного графика</li>
            <li><b>Перетаскивание</b> — перемещение по оси X</li>
            <li><b>Shift + перетаскивание</b> — перемещение по оси Y</li>
            <li><b>Колесо мыши</b> — масштабирование по оси X</li>
            <li><b>Колесо мыши + Shift</b> — масштабирование по оси Y</li>
            <li><b>Панель «Экспорт CSV»</b> — выбор диапазона и выгрузка отображаемых графиков</li>
            <li><b>Перетаскивание параметра из дерева</b> на панель: центр — в эту панель,
                край — рядом слева/справа/сверху/снизу; заголовок панели тоже можно перетаскивать</li>
            <li><b>↗ / ✕ на панели</b> — вынести в отдельное окно / убрать графики панели</li>
            <li><b>Время → Выбрать метку сопряжения GPS</b> — клик по точке GPS-графика задаёт пару
                TimeGPS == TimeUS, остальное время пересчитывается от неё</li>
            <li><b>Вид → Режимы MODE</b> — названия режимов и цветная заливка, тип аппарата</li>
            <li><b>Файл → Сохранить конфигурацию (Ctrl+S)</b> — графики, раскладка, зум, сдвиги,
                масштаб, метка сопряжения и путь к логу в JSON</li>
        </ul>
        """
        QMessageBox.about(self, 'О программе', about_text)

    def closeEvent(self, event):
        """Останавливает поток парсинга при закрытии окна."""
        if hasattr(self, 'parse_thread') and self.parse_thread.isRunning():
            self.parse_thread.terminate()
            self.parse_thread.wait()
        event.accept()

    def set_dock_corner_mode(self, mode): # Изменение нижнего угла
        if mode == "parameters":
            self.setCorner(Qt.BottomRightCorner, Qt.RightDockWidgetArea)

        elif mode == "info":
            self.setCorner(Qt.BottomRightCorner, Qt.BottomDockWidgetArea)

if __name__ == '__main__':
    app = QApplication(sys.argv)
    app.setStyle('Fusion')

    palette = QPalette()
    palette.setColor(QPalette.Window, QColor(240, 240, 240))
    palette.setColor(QPalette.WindowText, QColor(0, 0, 0))
    app.setPalette(palette)

    window = MainWindow()
    window.show()
    sys.exit(app.exec_())
