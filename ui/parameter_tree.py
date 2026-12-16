from PyQt5.QtWidgets import (QTreeWidget, QTreeWidgetItem, QHeaderView,
                             QColorDialog, QPushButton, QAbstractItemView)
from PyQt5.QtCore import Qt, pyqtSignal, QMimeData
from PyQt5.QtGui import QBrush, QColor, QFont

PARAM_MIME = 'application/x-uav-param'
PARAM_ROLE = Qt.UserRole + 1
MISSING_COLOR = QColor('#c62828')   # параметры, которых нет в логе
MISSING_HINT = 'Нет в этом логе: тип описан в логе (FMT), но записей или значений нет'


class ParameterCheck:
    """Галочка параметра — флажок самого элемента дерева.

    Раньше в колонку с названием вставлялся отдельный QCheckBox по центру, и он
    закрывал текст параметра. Класс повторяет нужную часть интерфейса QCheckBox
    (isChecked/setChecked/blockSignals), поэтому MainWindow работает как прежде.
    """

    def __init__(self, tree, item, parameter_name):
        self._tree = tree
        self._item = item
        self.parameter_name = parameter_name
        self._blocked = False
        self._last = False

    def isChecked(self):
        return self._item.checkState(0) == Qt.Checked

    def setChecked(self, checked):
        self._item.setCheckState(0, Qt.Checked if checked else Qt.Unchecked)

    def blockSignals(self, block):
        previous = self._blocked
        self._blocked = bool(block)
        return previous

    def _state_changed(self):
        """Вызывается деревом при изменении элемента; сигналит только о смене флажка."""
        checked = self.isChecked()
        if checked == self._last:
            return
        self._last = checked
        if not self._blocked:
            self._tree._on_parameter_toggled(self.parameter_name, checked)


class ParameterTreeWidget(QTreeWidget):
    parameter_toggled = pyqtSignal(str, bool, str)  # parameter_name, is_checked, color
    color_changed = pyqtSignal(str, str)            # parameter_name, color

    def __init__(self):
        super().__init__()
        self.setHeaderLabels(["Параметр", "Цвет"])
        self.setColumnCount(2)
        header = self.header()

        # Последняя колонка не растягивается: она нужна только под кнопку цвета.
        header.setStretchLastSection(False)

        # Левая колонка занимает всё доступное место.
        header.setSectionResizeMode(0, QHeaderView.Stretch)

        # Правая колонка фиксированная, чтобы кнопки цвета всегда были ровными.
        header.setSectionResizeMode(1, QHeaderView.Fixed)
        # Под кнопку 20x20 и под заголовок «Цвет» целиком.
        self.setColumnWidth(1, max(44, header.fontMetrics().horizontalAdvance('Цвет') + 20))
        header.setMinimumSectionSize(40)  # чтобы нельзя было ужать колонку в ноль

        # Не даём пользователю случайно менять ширину колонки цвета.
        header.setSectionsClickable(True)
        header.setSectionResizeMode(1, QHeaderView.Fixed)

        # Параметр можно перетащить на нужное место в области графиков.
        self.setDragEnabled(True)
        self.setDragDropMode(QAbstractItemView.DragOnly)
        self.setToolTip('Отметьте параметр или перетащите его на нужное место области графиков')

        self.parameter_checkboxes = {}      # parameter_name: ParameterCheck
        self.parameter_color_buttons = {}   # parameter_name: QPushButton
        self.parameter_colors = {}          # parameter_name: color
        self.missing_parameters = set()     # параметры, которых нет в логе
        self.itemChanged.connect(self._on_item_changed)

    def _on_item_changed(self, item, column):
        if column != 0:
            return
        check = self.parameter_checkboxes.get(item.data(0, PARAM_ROLE))
        if check is not None:
            check._state_changed()

    def update_tree(self, parameters_tree):
        """Обновляет дерево параметров после загрузки/парсинга лога.

        Параметры, которых нет в логе, показываются красным, без флажка и кнопки
        цвета; они идут после имеющихся.
        """
        self.blockSignals(True)
        self.clear()
        self.blockSignals(False)
        self.parameter_checkboxes.clear()
        self.parameter_color_buttons.clear()
        self.parameter_colors.clear()
        self.missing_parameters.clear()

        # Предопределённая палитра цветов для новых параметров.
        default_colors = [
            '#1f77b4', '#ff7f0e', '#2ca02c', '#d62728', '#9467bd',
            '#8c564b', '#e377c2', '#7f7f7f', '#bcbd22', '#17becf'
        ]
        color_index = 0
        missing_brush = QBrush(MISSING_COLOR)

        # Сначала типы с записями (в порядке лога), затем отсутствующие в логе.
        ordered = sorted(parameters_tree.items(), key=lambda kv: not kv[1].get('has_data', True))
        for msg_type, msg_info in ordered:
            msg_present = msg_info.get('has_data', True)
            # Верхний уровень дерева — тип MAVLink-сообщения.
            msg_item = QTreeWidgetItem(self)
            msg_item.setFlags(Qt.ItemIsEnabled)
            msg_item.setFirstColumnSpanned(True)
            font = QFont()
            font.setBold(True)
            msg_item.setFont(0, font)
            description = msg_info.get('description', '')
            if msg_present:
                msg_item.setText(0, msg_type)
                records = msg_info.get('records')
                hint = f'{description}\nЗаписей в логе: {records}' if records else description
                msg_item.setToolTip(0, hint)
            else:
                msg_item.setText(0, f'{msg_type} — нет в логе')
                msg_item.setForeground(0, missing_brush)
                msg_item.setToolTip(0, f'{description}\n{MISSING_HINT}')

            fields = sorted(msg_info['fields'].items(), key=lambda kv: not kv[1]['has_data'])
            for field_name, field_info in fields:
                parameter_name = field_info['full_name']
                desc = field_info.get('description', '')

                # Второй уровень дерева — конкретное поле внутри сообщения.
                field_item = QTreeWidgetItem(msg_item)
                field_item.setText(0, field_name)

                if not field_info['has_data']:
                    field_item.setFlags(Qt.ItemIsEnabled)
                    field_item.setForeground(0, missing_brush)
                    field_item.setToolTip(0, f'{desc}\n{MISSING_HINT}' if desc else MISSING_HINT)
                    self.missing_parameters.add(parameter_name)
                    continue

                field_item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable
                                    | Qt.ItemIsUserCheckable | Qt.ItemIsDragEnabled)
                field_item.setData(0, PARAM_ROLE, parameter_name)
                field_item.setCheckState(0, Qt.Unchecked)
                if desc:
                    field_item.setToolTip(0, desc)

                default_color = default_colors[color_index % len(default_colors)]
                self.parameter_colors[parameter_name] = default_color
                color_index += 1

                # Кнопка выбора цвета для конкретного параметра.
                color_button = QPushButton()
                color_button.setFixedSize(20, 20)
                color_button.setStyleSheet(f"background-color: {default_color}; border: 1px solid #666;")
                color_button.clicked.connect(
                    lambda checked=False, p=parameter_name:
                    self._choose_color(p)
                )
                self.setItemWidget(field_item, 1, color_button)

                self.parameter_checkboxes[parameter_name] = ParameterCheck(self, field_item, parameter_name)
                self.parameter_color_buttons[parameter_name] = color_button

    def mimeTypes(self):
        return [PARAM_MIME]

    def mimeData(self, items):
        """Перетаскивается только поле (второй уровень дерева)."""
        mime = QMimeData()
        for item in items:
            name = item.data(0, PARAM_ROLE)
            if name:
                mime.setData(PARAM_MIME, name.encode('utf-8'))
                mime.setText(name)
                break
        return mime

    def _on_parameter_toggled(self, parameter_name, is_checked):
        """Сообщает MainWindow, что пользователь включил/выключил параметр."""
        color = self.parameter_colors[parameter_name]
        self.parameter_toggled.emit(parameter_name, is_checked, color)

    def _choose_color(self, parameter_name):
        """Открывает диалог выбора цвета для параметра."""
        current_color = QColor(self.parameter_colors[parameter_name])
        color = QColorDialog.getColor(current_color)
        if color.isValid():
            self.set_parameter_color(parameter_name, color.name())
            self.color_changed.emit(parameter_name, color.name())

    def set_parameter_color(self, parameter_name, color):
        """Сохраняет цвет параметра и обновляет соответствующую кнопку."""
        if parameter_name in self.parameter_color_buttons:
            self.parameter_colors[parameter_name] = color
            button = self.parameter_color_buttons[parameter_name]
            button.setStyleSheet(f"background-color: {color}; border: 1px solid #666;")

    def get_parameter_color(self, parameter_name):
        """Возвращает сохранённый цвет параметра или цвет по умолчанию."""
        return self.parameter_colors.get(parameter_name, '#1f77b4')
