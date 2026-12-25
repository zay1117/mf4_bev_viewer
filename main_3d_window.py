# main_3d_window.py
import os
import sys
import json
import time
import html as _html
import numpy as np
from pathlib import Path
from qt_compat import QtWidgets, QtCore, QtGui, pg, Signal
import config_3d as cfg
from loader_3d import MF4SceneData, MF4LoaderWorker
from renderer_3d import Scene3DWidget
import calc_3d

pg.setConfigOptions(antialias=False)  # 曲线抗锯齿很吃 CPU，波形图不需要

VIRTUAL_FILE = Path(getattr(cfg, "VIRTUAL_FILE", Path.home() / ".mf4_viewer_calc.json"))
WATCH_FILE = Path(getattr(cfg, "WATCH_FILE", Path.home() / ".mf4_viewer_watch.json"))
CHAN_LIST_LIMIT = 5000   # 通道列表最多显示条数（继续输入关键字缩小范围即可）
ADD_ALL_LIMIT = 200      # “Add all shown” 一次最多添加的数量
PALETTE = ["#00e5ff", "#ffaa00", "#ff4d4d", "#66ff66", "#cc66ff", "#ffff66", "#ff66b2", "#66d9ff",
           "#ff8c42", "#7dffb3", "#b3b3ff", "#ffd1dc"]
Checked = QtCore.Qt.CheckState.Checked
Unchecked = QtCore.Qt.CheckState.Unchecked


class ClickableSlider(QtWidgets.QSlider):
    """支持鼠标点击轨道任意位置直接跳转"""

    def mousePressEvent(self, event):
        if event.button() == QtCore.Qt.MouseButton.LeftButton and self.maximum() > self.minimum():
            ratio = event.position().x() / max(1.0, float(self.width()))
            val = self.minimum() + round(ratio * (self.maximum() - self.minimum()))
            self.setValue(int(np.clip(val, self.minimum(), self.maximum())))
        super().mousePressEvent(event)


class Scene3DAnalyzerWidget(QtWidgets.QWidget):
    frameChanged = Signal(int, float)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.data: MF4SceneData | None = None
        self.current_frame = 0
        self.pending_frame: int | None = None
        self._ignore_slider_change = False
        self.is_playing = False
        self._play_t0 = 0.0
        self._play_f0 = 0
        self._obs_shown = 0
        self.curves: dict[str, pg.PlotDataItem] = {}
        self.curve_meta: dict[str, dict] = {}   # 颜色 / 归一化参数 / 数据范围
        self._color_map: dict[str, str] = {}    # 同一信号始终同一种颜色（切换 Normalize 不会换色）
        self._last_readout = ""
        self._moving_cursor = False
        self.dot_labels: dict[str, pg.TextItem] = {}   # 圆点旁边的“字段名 + 数值”标签
        self._dot_data: list[dict] = []
        self._sep_lines: list = []            # 分行模式下的行分隔线
        self.watch_names: list[str] = []      # 与 sig_table 行一一对应
        self._virtual_defs: dict[str, dict] = self._read_virtuals()   # 计算量定义（全部，和当前文件无关）
        self._saved_missing: list[dict] = []  # 保存文件里、当前 MF4 没有的信号（保存时原样保留）
        self._chan_lower: list[str] = []
        self._chan_matches: list[str] = []

        self.obs_cols = [
            "Slot", "Kind", "ID", "PosnLgt(m)", "PosnLat(m)", "Width", "Length", "Hei",
            "VLgt", "VLat", "ALgt", "ALat", "AgDir", "Type", "Sts", "FusnSrc", "SideNear"
        ]
        self.selected_label_cols: list[int] = [2]

        self._init_ui()
        self._init_timers()

    # ================= UI =================
    def _init_ui(self):
        root = QtWidgets.QVBoxLayout(self)
        root.setContentsMargins(6, 6, 6, 6)

        top = QtWidgets.QHBoxLayout()
        root.addLayout(top)
        self.btn_open = QtWidgets.QPushButton("Open MF4...")
        self.btn_open.setFixedWidth(110)
        self.btn_open.clicked.connect(self._choose_file)
        top.addWidget(self.btn_open)

        self.btn_jump_obj = QtWidgets.QPushButton("Jump to Active Obj Frame")
        self.btn_jump_obj.setFixedWidth(175)
        self.btn_jump_obj.clicked.connect(self._jump_to_first_obj_frame)
        top.addWidget(self.btn_jump_obj)

        self.btn_export = QtWidgets.QPushButton("✂ Export segment…")
        self.btn_export.setToolTip("截取一段时间的数据导出成新文件（MF4 / ASC，可同时导出对应的视频片段），用来分段分析")
        self.btn_export.setFixedWidth(130)
        self.btn_export.setEnabled(False)
        self.btn_export.clicked.connect(self._open_export_dialog)
        top.addWidget(self.btn_export)

        self.chk_labels = QtWidgets.QCheckBox("3D labels")
        self.chk_labels.setChecked(True)
        top.addWidget(self.chk_labels)

        top.addWidget(QtWidgets.QLabel("布局:"))
        for text, ratio, tip in (("3D 大", (72, 28), "左侧 3D 窗口占大部分"),
                                 ("均分", (50, 50), "左右各一半"),
                                 ("数据大", (28, 72), "右侧数据区占大部分"),
                                 ("仅 3D", (100, 0), "隐藏右侧数据区（拖分隔条可再拉出来）")):
            b = QtWidgets.QPushButton(text)
            b.setToolTip(tip)
            b.setFixedWidth(58)
            b.clicked.connect(lambda _=False, r=ratio: self._apply_split_preset(r))
            top.addWidget(b)

        self.lbl_status = QtWidgets.QLabel("Click 'Open MF4...' or drag & drop an .mf4 file here.")
        top.addWidget(self.lbl_status, stretch=1)

        main_split = self.main_split = QtWidgets.QSplitter(QtCore.Qt.Orientation.Horizontal)
        root.addWidget(main_split, stretch=1)

        self.scene_3d = Scene3DWidget(self)
        main_split.addWidget(self.scene_3d)
        self.chk_labels.toggled.connect(self._on_labels_toggled)
        # 切换障碍物数据源 / 图层 / 速度箭头后，立即重画当前帧
        self.scene_3d.viewOptionsChanged.connect(lambda: self.seek_frame(self.current_frame))
        self._video_win = None
        self.scene_3d.videoRequested.connect(self._open_video_window)

        right_split = self.right_split = QtWidgets.QSplitter(QtCore.Qt.Orientation.Vertical)
        main_split.addWidget(right_split)

        self.tabs = QtWidgets.QTabWidget()
        self.tabs.currentChanged.connect(lambda _: self.seek_frame(self.current_frame))
        right_split.addWidget(self.tabs)

        self._build_obstacle_tab()
        self._build_lane_tab()
        self.tabs.addTab(self._build_signal_tab(), "Signals")

        # 波形图（带工具栏 + 游标读数）
        plot_box = QtWidgets.QWidget()
        pl = QtWidgets.QVBoxLayout(plot_box)
        pl.setContentsMargins(0, 0, 0, 0)
        pl.setSpacing(2)
        pbar = QtWidgets.QHBoxLayout()
        pbar.addWidget(QtWidgets.QLabel("曲线布局:"))
        self.cmb_layout = QtWidgets.QComboBox()
        self.cmb_layout.addItems(["分行 Stacked", "叠加 Overlay"])
        self.cmb_layout.setToolTip("分行：每个信号独占一行（各自归一化），左侧显示信号名和游标处数值，线再多也不乱；\n"
                                   "叠加：所有曲线画在同一坐标系")
        self.cmb_layout.currentIndexChanged.connect(self._on_layout_changed)
        self.cmb_layout.currentIndexChanged.connect(lambda *_: self._save_layout() if hasattr(self, "right_split") else None)
        pbar.addWidget(self.cmb_layout)
        btn_fit = QtWidgets.QPushButton("Fit view")
        btn_fit.setToolTip("自动缩放到能完整看到所有已画出的曲线")
        btn_fit.clicked.connect(self._fit_view)
        pbar.addWidget(btn_fit)
        self.chk_readout = QtWidgets.QCheckBox("Cursor values (叠加)")
        self.chk_readout.setToolTip("在黄色游标处显示所有曲线的数值，并在曲线上标出圆点")
        self.chk_readout.setChecked(True)
        self.chk_readout.toggled.connect(lambda _: self._update_cursor_readout())
        pbar.addWidget(self.chk_readout)
        self.chk_dotlabels = QtWidgets.QCheckBox("Dot labels")
        self.chk_dotlabels.setToolTip("在游标处每个圆点旁边直接标出 字段名 + 数值（自动错开避免重叠）")
        self.chk_dotlabels.setChecked(True)
        self.chk_dotlabels.toggled.connect(lambda _: self._update_cursor_readout())
        pbar.addWidget(self.chk_dotlabels)
        pbar.addStretch(1)
        pl.addLayout(pbar)

        self.wave_plot = pg.PlotWidget(title="Time-Series Overview (Drag Yellow Line to Seek)")
        self.wave_plot.showGrid(x=True, y=False, alpha=0.3)
        self.wave_plot.setDownsampling(auto=True, mode="peak")  # 长数据自动抽稀
        self.wave_plot.setClipToView(True)                      # 只画可见区间
        # 游标线 / 圆点 / 标签每帧都在移动，默认的“只重绘变化区域”模式会残留旧像素（拖影、重复的黄线和半截标签）。
        # 波形图已做抽稀，整块重绘很便宜，所以改成整块重绘，保证不留残影。
        self.wave_plot.setViewportUpdateMode(QtWidgets.QGraphicsView.ViewportUpdateMode.FullViewportUpdate)
        self.cursor_line = pg.InfiniteLine(
            pos=0.0, angle=90, movable=True, pen=pg.mkPen("#ffff00", width=2),
            label="t={value:0.3f}s",
            labelOpts={"position": 0.06, "color": "#ffff00", "fill": (14, 17, 23, 210), "movable": False},
        )
        self.cursor_line.sigPositionChanged.connect(self._on_cursor_dragged)
        self.wave_plot.addItem(self.cursor_line)
        self.cursor_dots = pg.ScatterPlotItem(size=10, pen=pg.mkPen("#000000", width=1.5))
        self.cursor_dots.setZValue(40)   # 圆点画在标签之上
        self.wave_plot.addItem(self.cursor_dots)
        pl.addWidget(self.wave_plot, stretch=1)
        right_split.addWidget(plot_box)
        self.wave_plot.getPlotItem().getViewBox().sigRangeChanged.connect(lambda *_: self._layout_dot_labels())

        # 游标读数面板：悬浮在波形图右上角，不挡鼠标操作
        self.readout = QtWidgets.QLabel(self.wave_plot.viewport())
        self.readout.setAttribute(QtCore.Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.readout.setTextFormat(QtCore.Qt.TextFormat.RichText)
        self.readout.setStyleSheet(
            "background-color: rgba(14,17,23,225); border: 1px solid #ffff00; border-radius: 5px;"
            "padding: 5px 8px; color: #e8e8e8;"
        )
        self.readout.hide()
        self.wave_plot.viewport().installEventFilter(self)

        # ---- 可拖动的分隔条：加粗、悬停高亮、可一路拖到底隐藏；尺寸自动记忆
        grip_css = ("QSplitter::handle{background:#3b4656;border-radius:2px;}"
                    "QSplitter::handle:hover{background:#00bcd4;}"
                    "QSplitter::handle:pressed{background:#ffd600;}")
        for sp in (main_split, right_split):
            sp.setHandleWidth(8)
            sp.setStyleSheet(grip_css)
            sp.setChildrenCollapsible(True)
        self.scene_3d.setMinimumSize(120, 120)
        right_split.setMinimumWidth(120)
        self.tabs.setMinimumHeight(60)
        plot_box.setMinimumHeight(60)
        main_split.setStretchFactor(0, 3)
        main_split.setStretchFactor(1, 4)
        right_split.setStretchFactor(0, 3)
        right_split.setStretchFactor(1, 2)
        right_split.setSizes([360, 480])
        main_split.setSizes([640, 900])
        self._restore_layout()
        self._on_layout_changed()    # 默认“分行”模式
        main_split.splitterMoved.connect(lambda *_: self._save_layout())
        right_split.splitterMoved.connect(lambda *_: self._save_layout())

        # 底部控制栏
        ctrl = QtWidgets.QHBoxLayout()
        root.addLayout(ctrl)

        self.btn_play = QtWidgets.QPushButton("Play")
        self.btn_play.setFixedWidth(70)
        self.btn_play.clicked.connect(self.toggle_play)
        ctrl.addWidget(self.btn_play)

        btn_prev = QtWidgets.QPushButton("< -1")
        btn_prev.setFixedWidth(48)
        btn_prev.clicked.connect(lambda: self._user_seek(self.current_frame - 1))
        ctrl.addWidget(btn_prev)

        btn_next = QtWidgets.QPushButton("+1 >")
        btn_next.setFixedWidth(48)
        btn_next.clicked.connect(lambda: self._user_seek(self.current_frame + 1))
        ctrl.addWidget(btn_next)

        ctrl.addWidget(QtWidgets.QLabel("Speed:"))
        self.speed_combo = QtWidgets.QComboBox()
        self.speed_combo.addItems(["0.25x", "0.5x", "1x", "2x", "4x"])
        self.speed_combo.setCurrentText("1x")
        self.speed_combo.currentTextChanged.connect(lambda _: self._rebase())
        ctrl.addWidget(self.speed_combo)

        self.slider = ClickableSlider(QtCore.Qt.Orientation.Horizontal)
        self.slider.setMinimum(0)
        self.slider.setMaximum(0)
        self.slider.setEnabled(False)
        self.slider.valueChanged.connect(self._on_slider_value_changed)
        ctrl.addWidget(self.slider, stretch=1)

        self.lbl_time = QtWidgets.QLabel("t = 0.000s | Frame 0 / 0")
        self.lbl_time.setFixedWidth(220)
        ctrl.addWidget(self.lbl_time)

    def _build_obstacle_tab(self):
        obs_panel = QtWidgets.QWidget()
        obs_layout = QtWidgets.QVBoxLayout(obs_panel)
        obs_layout.setContentsMargins(2, 2, 2, 2)

        self.lbl_label_hint = QtWidgets.QLabel()
        self.lbl_label_hint.setStyleSheet("color: #00e5ff; font-weight: bold;")
        obs_layout.addWidget(self.lbl_label_hint)

        self.obs_table = QtWidgets.QTableWidget(cfg.MAX_OBJECTS, len(self.obs_cols))
        self.obs_table.verticalHeader().setVisible(False)
        # 关键提速：固定行高列宽。原来的 ResizeToContents 每改一次文字都会重算整列宽度，是卡顿主因
        vh = self.obs_table.verticalHeader()
        vh.setSectionResizeMode(QtWidgets.QHeaderView.ResizeMode.Fixed)
        vh.setDefaultSectionSize(22)
        header = self.obs_table.horizontalHeader()
        header.setSectionResizeMode(QtWidgets.QHeaderView.ResizeMode.Fixed)
        header.setDefaultSectionSize(76)
        header.setSectionsClickable(True)
        header.sectionClicked.connect(self._toggle_obs_label_column)
        for r in range(cfg.MAX_OBJECTS):
            self.obs_table.setRowHidden(r, True)
            for c in range(len(self.obs_cols)):
                item = QtWidgets.QTableWidgetItem("")
                item.setFlags(QtCore.Qt.ItemFlag.ItemIsEnabled)
                self.obs_table.setItem(r, c, item)
        obs_layout.addWidget(self.obs_table)
        self._update_obs_headers()
        self.tabs.addTab(obs_panel, "Obstacles (FusionObj)")

    def _build_lane_tab(self):
        lane_headers = ["Attribute"] + list(cfg.LANE_GROUPS.keys())
        self.lane_rows = list(cfg.LANE_ATTRS)
        self.lane_table = QtWidgets.QTableWidget(len(self.lane_rows), len(lane_headers))
        self.lane_table.setHorizontalHeaderLabels(lane_headers)
        self.lane_table.verticalHeader().setVisible(False)
        self.lane_table.horizontalHeader().setSectionResizeMode(QtWidgets.QHeaderView.ResizeMode.Stretch)
        for r, attr in enumerate(self.lane_rows):
            attr_item = QtWidgets.QTableWidgetItem(attr)
            attr_item.setFlags(QtCore.Qt.ItemFlag.ItemIsEnabled)
            self.lane_table.setItem(r, 0, attr_item)
            for c in range(1, len(lane_headers)):
                val_item = QtWidgets.QTableWidgetItem("0.0")
                val_item.setFlags(QtCore.Qt.ItemFlag.ItemIsEnabled)
                self.lane_table.setItem(r, c, val_item)
        self.tabs.addTab(self.lane_table, "Lane Lines (FusionLane)")

    def _build_signal_tab(self) -> QtWidgets.QWidget:
        """上：全部通道（搜索 -> Add 到下面）；下：Watch list（看数值 / 画波形 / 删除）"""
        panel = QtWidgets.QWidget()
        lay = QtWidgets.QVBoxLayout(panel)
        lay.setContentsMargins(2, 2, 2, 2)
        split = QtWidgets.QSplitter(QtCore.Qt.Orientation.Vertical)
        lay.addWidget(split)

        # ================= 上半：通道浏览器 =================
        top = QtWidgets.QWidget()
        tl = QtWidgets.QVBoxLayout(top)
        tl.setContentsMargins(0, 0, 0, 0)
        tl.addWidget(QtWidgets.QLabel("<b>① All channels in this MF4</b>  —  搜索，然后加入下面的 Watch list"))

        self.search_box = QtWidgets.QLineEdit()
        self.search_box.setPlaceholderText("Search (space = AND), e.g.  P_  Follow  Dist")
        self.search_box.setClearButtonEnabled(True)
        self.search_box.textChanged.connect(lambda _: self.filter_timer.start())
        tl.addWidget(self.search_box)

        self.lbl_chan_count = QtWidgets.QLabel("")
        tl.addWidget(self.lbl_chan_count)

        self.chan_model = QtCore.QStringListModel(self)
        self.chan_view = QtWidgets.QListView()
        self.chan_view.setModel(self.chan_model)
        self.chan_view.setUniformItemSizes(True)
        self.chan_view.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
        self.chan_view.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.ExtendedSelection)
        self.chan_view.doubleClicked.connect(lambda idx: self._add_watch([idx.data()]))
        tl.addWidget(self.chan_view, stretch=1)

        row = QtWidgets.QHBoxLayout()
        self.btn_add_sel = QtWidgets.QPushButton("Add selected")
        self.btn_add_sel.setToolTip("把上面列表中【高亮选中】的通道加入 Watch list（Ctrl/Shift 多选；双击单个通道也可直接加入）")
        self.btn_add_sel.clicked.connect(self._add_selected_channels)
        self.btn_add_all = QtWidgets.QPushButton("Add all matches")
        self.btn_add_all.setToolTip("把【当前搜索结果全部】加入 Watch list，不需要先选中")
        self.btn_add_all.clicked.connect(self._add_all_shown)
        row.addWidget(self.btn_add_sel)
        row.addWidget(self.btn_add_all)
        row.addStretch(1)
        tl.addLayout(row)
        split.addWidget(top)

        # ================= 下半：Watch list =================
        bottom = QtWidgets.QWidget()
        bl = QtWidgets.QVBoxLayout(bottom)
        bl.setContentsMargins(0, 0, 0, 0)

        head = QtWidgets.QHBoxLayout()
        head.addWidget(QtWidgets.QLabel("<b>② Watch list</b>  (自动保存)"))
        self.lbl_watch_msg = QtWidgets.QLabel("")
        self.lbl_watch_msg.setStyleSheet("color: #00e5ff;")
        head.addWidget(self.lbl_watch_msg, stretch=1)
        self.chk_norm = QtWidgets.QCheckBox("Normalize plots")
        self.chk_norm.setToolTip("每条曲线归一化到 0~1，方便同时看量纲差别很大的信号")
        self.chk_norm.toggled.connect(self._rebuild_curves)
        head.addWidget(self.chk_norm)
        bl.addLayout(head)

        self.sig_table = QtWidgets.QTableWidget(0, 3)
        self.sig_table.setHorizontalHeaderLabels(["Plot", "Signal", "Value"])
        self.sig_table.verticalHeader().setVisible(False)
        self.sig_table.verticalHeader().setDefaultSectionSize(24)
        self.sig_table.verticalHeader().setSectionResizeMode(QtWidgets.QHeaderView.ResizeMode.Fixed)
        self.sig_table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows)
        self.sig_table.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.ExtendedSelection)
        self.sig_table.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
        hh = self.sig_table.horizontalHeader()
        hh.setSectionResizeMode(0, QtWidgets.QHeaderView.ResizeMode.Fixed)
        hh.setSectionResizeMode(1, QtWidgets.QHeaderView.ResizeMode.Interactive)  # 可手动拖宽
        hh.setSectionResizeMode(2, QtWidgets.QHeaderView.ResizeMode.Stretch)      # Value 占满剩余宽度
        self.sig_table.setColumnWidth(0, 46)
        self.sig_table.setColumnWidth(1, 340)
        self.sig_table.itemChanged.connect(self._on_sig_checked)
        self.sig_table.setContextMenuPolicy(QtCore.Qt.ContextMenuPolicy.CustomContextMenu)
        self.sig_table.customContextMenuRequested.connect(self._watch_menu)
        self.sig_table.cellDoubleClicked.connect(self._watch_dbl)
        self.sig_table.itemSelectionChanged.connect(self._update_buttons)
        bl.addWidget(self.sig_table, stretch=1)

        sc = QtGui.QShortcut(QtGui.QKeySequence("Delete"), self.sig_table)
        sc.setContext(QtCore.Qt.ShortcutContext.WidgetShortcut)
        sc.activated.connect(self._remove_selected)

        row2 = QtWidgets.QHBoxLayout()
        self.btn_remove_sel = QtWidgets.QPushButton("Remove selected")
        self.btn_remove_sel.setToolTip("从 Watch list 删除【选中的行】（单击行选中，Ctrl/Shift 多选，也可按 Delete 键）")
        self.btn_remove_sel.clicked.connect(self._remove_selected)
        self.btn_remove_all = QtWidgets.QPushButton("Remove all")
        self.btn_remove_all.setToolTip("清空整个 Watch list")
        self.btn_remove_all.clicked.connect(self._remove_all)
        self.btn_plot_sel = QtWidgets.QPushButton("Plot selected")
        self.btn_plot_sel.setToolTip("把选中的行全部勾上并画到波形图")
        self.btn_plot_sel.clicked.connect(self._plot_selected)
        self.btn_hide_plots = QtWidgets.QPushButton("Hide all plots")
        self.btn_hide_plots.setToolTip("取消所有勾选、清空波形图（信号仍保留在 Watch list 里）")
        self.btn_hide_plots.clicked.connect(self._clear_all_checked_signals)
        self.btn_defaults = QtWidgets.QPushButton("Add defaults")
        self.btn_defaults.setToolTip("把 config_3d.EXTRA_SIGNALS 里的信号加入 Watch list（已有的不会重复）")
        self.btn_defaults.clicked.connect(self._add_default_watch)
        self.btn_calc = QtWidgets.QPushButton("ƒ New calc…")
        self.btn_calc.setToolTip("新建计算量：用多个信号做加减乘除 / 比例 / 与上一帧比较 等运算，得到一个虚拟信号（不写入文件）")
        self.btn_calc.clicked.connect(lambda: self._open_calc())
        self.btn_edit_calc = QtWidgets.QPushButton("Edit calc")
        self.btn_edit_calc.setToolTip("编辑选中的计算量（也可以双击该行 / 右键）")
        self.btn_edit_calc.clicked.connect(lambda: self._open_calc(edit=True))
        for b in (self.btn_remove_sel, self.btn_remove_all, self.btn_plot_sel, self.btn_hide_plots,
                  self.btn_calc, self.btn_edit_calc):
            row2.addWidget(b)
        row2.addStretch(1)
        row2.addWidget(self.btn_defaults)
        bl.addLayout(row2)
        split.addWidget(bottom)
        split.setSizes([260, 300])

        self.chan_view.selectionModel().selectionChanged.connect(lambda *_: self._update_buttons())
        self._update_buttons()
        return panel

    # ================= 定时器 / 播放 =================
    def _init_timers(self):
        self.timer = QtCore.QTimer(self)
        self.timer.setInterval(16)  # 固定 ~60Hz 检查，实际帧由墙上时钟决定（慢了会丢帧而不是越播越慢）
        self.timer.timeout.connect(self._step_next)

        self.scrub_timer = QtCore.QTimer(self)
        self.scrub_timer.setSingleShot(True)
        self.scrub_timer.setInterval(16)
        self.scrub_timer.timeout.connect(self._flush_pending_seek)

        self.filter_timer = QtCore.QTimer(self)
        self.filter_timer.setSingleShot(True)
        self.filter_timer.setInterval(150)
        self.filter_timer.timeout.connect(self._apply_chan_filter)

    def _speed(self) -> float:
        return float(self.speed_combo.currentText().rstrip("x"))

    def _rebase(self):
        self._play_t0 = time.perf_counter()
        self._play_f0 = self.current_frame

    def toggle_play(self):
        if not self.data or self.data.total_frames == 0:
            return
        self.is_playing = not self.is_playing
        self.btn_play.setText("Pause" if self.is_playing else "Play")
        if self.is_playing:
            self._rebase()
            self.timer.start()
        else:
            self.timer.stop()

    def _step_next(self):
        d = self.data
        if not d or d.total_frames < 2:
            return
        target = self._play_f0 + int((time.perf_counter() - self._play_t0) * self._speed() / d.dt)
        if target >= d.total_frames:  # 循环播放
            target = 0
            self._play_t0 = time.perf_counter()
            self._play_f0 = 0
        if target != self.current_frame:
            self.seek_frame(target)

    def _user_seek(self, idx: int):
        self.seek_frame(idx)
        if self.is_playing:
            self._rebase()

    def _on_slider_value_changed(self, idx: int):
        if not self._ignore_slider_change:
            self._request_seek_frame(idx)

    def _request_seek_frame(self, idx: int):
        self.pending_frame = idx
        if not self.scrub_timer.isActive():
            self.scrub_timer.start()

    def _flush_pending_seek(self):
        if self.pending_frame is not None:
            target, self.pending_frame = self.pending_frame, None
            self._user_seek(target)

    def _on_cursor_dragged(self):
        if self._moving_cursor or not self.data or self.data.total_frames == 0:
            return
        idx = int(np.searchsorted(self.data.timestamps, self.cursor_line.value()))
        self._request_seek_frame(idx)

    def _on_labels_toggled(self, flag: bool):
        self.scene_3d.set_labels_enabled(flag)
        self.seek_frame(self.current_frame)

    # ================= 障碍物表头 =================
    def _toggle_obs_label_column(self, col_idx: int):
        if col_idx in self.selected_label_cols:
            self.selected_label_cols.remove(col_idx)
        else:
            self.selected_label_cols.append(col_idx)
        self._update_obs_headers()
        self.seek_frame(self.current_frame)

    def _update_obs_headers(self):
        labels = [f"[✓]{n}" if i in self.selected_label_cols else n for i, n in enumerate(self.obs_cols)]
        self.obs_table.setHorizontalHeaderLabels(labels)
        chosen = ", ".join(self.obs_cols[i] for i in self.selected_label_cols) or "None (Click column header to show on 3D)"
        self.lbl_label_hint.setText(f"3D Overlay Columns (click header to toggle): [ {chosen} ]")

    # ================= 文件加载 =================
    def _choose_file(self):
        fname, _ = QtWidgets.QFileDialog.getOpenFileName(
            self, "Select MF4 / ASC File", str((_read_last_file() or cfg.DEFAULT_MF4_PATH).parent), "MF4 / ASC Files (*.mf4 *.MF4 *.asc *.ASC)"
        )
        if fname:
            self.load_mf4(Path(fname))

    def _find_dbc(self, asc: Path):
        """DBC 查找顺序：命令行 --dbc 路径 > config.DBC_PATH > asc 同目录 *.dbc > 弹窗选择"""
        cands = []
        if "--dbc" in sys.argv:
            try:
                cands.append(Path(sys.argv[sys.argv.index("--dbc") + 1]))
            except IndexError:
                pass
        cands.append(Path(cfg.DBC_PATH))
        cands += sorted(asc.parent.glob("*.dbc"))
        for c in cands:
            if c.exists():
                return c
        fname, _ = QtWidgets.QFileDialog.getOpenFileName(
            self, f"找不到 DBC（{cfg.DBC_PATH}），请选择 {asc.name} 对应的 DBC", str(asc.parent), "DBC Files (*.dbc *.DBC)")
        return Path(fname) if fname else None

    def load_mf4(self, path: Path):
        if not path.exists():
            self.lbl_status.setText(f"File not found: {path}")
            return
        if self.is_playing:
            self.toggle_play()
        dbc = None
        if path.suffix.lower() == ".asc":
            dbc = self._find_dbc(path)
            if dbc is None:
                self.lbl_status.setText("已取消：.asc 需要指定 DBC 文件")
                return
        self.btn_open.setEnabled(False)
        self.slider.setEnabled(False)
        self.lbl_status.setText(f"Loading {path.name}...")
        _write_last_file(path)
        self.worker = MF4LoaderWorker(path, dt=cfg.BASE_DT, dbc_path=dbc)
        self.worker.progress.connect(self.lbl_status.setText)
        self.worker.loaded.connect(self._on_loaded)
        self.worker.failed.connect(self._on_failed)
        self.worker.start()

    def _on_failed(self, msg: str):
        self.btn_open.setEnabled(True)
        self.lbl_status.setText(f"Error: {msg}")
        print("[load failed]", msg, flush=True)
        QtWidgets.QMessageBox.warning(self, "加载失败", msg)

    def _on_loaded(self, data: MF4SceneData):
        self.btn_open.setEnabled(True)
        old = self.data
        self.data = data
        self.current_frame = 0            # 换文件：旧文件的帧号可能超出新文件范围
        if self.is_playing:               # 播放中换文件：先停掉
            self.is_playing = False
            self.timer.stop()
            self.btn_play.setText("Play")
        if old is not None:
            old.close()

        try:
            self.scene_3d.configure_for_data(data)   # 按文件里实际有的信号设置障碍物数据源 / 图层默认值
        except Exception:
            import traceback
            traceback.print_exc()

        # 重置曲线与观察列表
        self._drop_all_curves()
        self._color_map.clear()
        self.watch_names.clear()
        self.sig_table.setRowCount(0)

        self._restore_virtuals(data)        # 计算量：对新文件重新计算（先于通道浏览器/观察列表恢复）

        # 通道浏览器
        self._chan_lower = [c.lower() for c in data.all_channels]
        self.search_box.clear()
        self._apply_chan_filter()

        # 恢复上次的观察列表（没有保存文件就用 config.EXTRA_SIGNALS 作为默认）
        saved = self._read_watch_file()
        avail = set(data.all_channels)
        self._saved_missing = [e for e in saved if e["name"] not in avail]
        present = [e for e in saved if e["name"] in avail]
        if not WATCH_FILE.exists():    # 第一次使用：默认观察列表里前 4 个信号直接画曲线
            for k, e in enumerate(present):
                e["plot"] = k < 4
        if not present:    # 没有保存过观察列表（或里面的信号这个文件都没有）：用 config.EXTRA_SIGNALS，前 4 个直接画曲线
            present = [{"name": n, "plot": k < 4}
                       for k, n in enumerate(x for x in cfg.EXTRA_SIGNALS if x in avail)]
        self._add_watch([e["name"] for e in present],
                        {e["name"]: e["plot"] for e in present}, save=False)

        frames_with_obj = int(data.active_mask.sum())
        self.lbl_status.setText(
            f"Loaded: {data.mf4_path.name} | Frames: {data.total_frames} | "
            f"Obj Frames: {frames_with_obj} | Channels: {len(data.all_channels)} | {data.summary}"
        )
        self.lbl_status.setToolTip("\n".join(data.report))   # 信号解析诊断：哪些找到了、车道左右符号怎么判的

        self._ignore_slider_change = True
        self.slider.setMinimum(0)
        self.slider.setMaximum(max(0, data.total_frames - 1))
        self.slider.setEnabled(data.total_frames > 1)
        self._ignore_slider_change = False

        self._update_buttons()
        self._fit_view()
        first_idx = 0
        if frames_with_obj > 0 and not data.active_mask[0]:
            first_idx = int(np.argmax(data.active_mask))
        self.current_frame = first_idx
        self.seek_frame(first_idx)
        self._sync_video_context()          # 视频窗口开着时：换数据文件后自动恢复对应的视频 + offset

    def _jump_to_first_obj_frame(self):
        if not self.data or self.data.total_frames == 0:
            return
        mask = self.data.active_mask
        after = np.flatnonzero(mask[self.current_frame + 1:])
        if len(after) > 0:
            self._user_seek(self.current_frame + 1 + int(after[0]))
        elif mask.any():
            self._user_seek(int(np.argmax(mask)))

    # ================= 通道浏览 / 观察列表 =================
    def _flash(self, text: str):
        self.lbl_watch_msg.setText(text)

    def _selected_watch_rows(self) -> list[int]:
        return sorted({i.row() for i in self.sig_table.selectedIndexes()})

    def _update_buttons(self):
        """按钮是否可点完全由“有没有可操作的对象”决定，并把数量写在按钮上"""
        if not hasattr(self, "btn_defaults"):
            return
        has_data = self.data is not None
        n_sel = len(self.chan_view.selectionModel().selectedIndexes())
        self.btn_add_sel.setEnabled(has_data and n_sel > 0)
        self.btn_add_sel.setText(f"Add selected ({n_sel})" if n_sel else "Add selected")

        m = len(self._chan_matches)
        self.btn_add_all.setEnabled(has_data and m > 0)
        if m == 0:
            self.btn_add_all.setText("Add all matches")
        elif m <= ADD_ALL_LIMIT:
            self.btn_add_all.setText(f"Add all {m} matches")
        else:
            self.btn_add_all.setText(f"Add first {ADD_ALL_LIMIT} of {m} matches")

        k = len(self._selected_watch_rows())
        self.btn_remove_sel.setEnabled(k > 0)
        self.btn_remove_sel.setText(f"Remove selected ({k})" if k else "Remove selected")
        self.btn_plot_sel.setEnabled(k > 0)
        self.btn_remove_all.setEnabled(bool(self.watch_names))
        self.btn_hide_plots.setEnabled(bool(self.curves))
        self.btn_defaults.setEnabled(has_data)
        self.btn_calc.setEnabled(has_data)
        self.btn_export.setEnabled(has_data)
        sel = self._selected_watch_rows()
        self.btn_edit_calc.setEnabled(len(sel) == 1 and self.watch_names[sel[0]] in self._virtual_defs)

    def _apply_chan_filter(self):
        if not self.data:
            return
        names = self.data.all_channels
        tokens = self.search_box.text().strip().lower().split()
        if not tokens:
            matches = names
        elif len(tokens) == 1:
            t = tokens[0]
            matches = [n for n, s in zip(names, self._chan_lower) if t in s]
        else:
            matches = [n for n, s in zip(names, self._chan_lower) if all(t in s for t in tokens)]
        self._chan_matches = matches
        self.chan_model.setStringList(matches[:CHAN_LIST_LIMIT])
        extra = f"  (list shows first {CHAN_LIST_LIMIT}, refine search)" if len(matches) > CHAN_LIST_LIMIT else ""
        self.lbl_chan_count.setText(f"{len(matches)} / {len(names)} channels match{extra}  ·  double-click = add one")
        self._update_buttons()

    def _add_selected_channels(self):
        self._add_watch([i.data() for i in self.chan_view.selectedIndexes()])

    def _add_all_shown(self):
        self._add_watch(self._chan_matches[:ADD_ALL_LIMIT])

    def _add_default_watch(self):
        if self.data:
            avail = set(self.data.all_channels)
            names = [c for c in cfg.EXTRA_SIGNALS if c in avail]
            if not names:
                self._flash("config_3d.EXTRA_SIGNALS 里的信号在当前文件中都不存在")
                return
            self._add_watch(names)

    @staticmethod
    def _busy(on: bool):
        if on:
            QtWidgets.QApplication.setOverrideCursor(QtGui.QCursor(QtCore.Qt.CursorShape.WaitCursor))
        else:
            QtWidgets.QApplication.restoreOverrideCursor()

    def _add_watch(self, names, plot_flags: dict | None = None, save: bool = True):
        if not self.data:
            return
        names = list(dict.fromkeys(names))
        already = [n for n in names if n in self.watch_names]
        new = [n for n in names if n not in self.watch_names]
        if not new:
            if save:
                self._flash(f"这 {len(already)} 个信号已经在 Watch list 里了")
            return
        self._busy(True)
        try:
            self.data.ensure_signals(new)   # 批量读取，同组通道只读一次磁盘
        finally:
            self._busy(False)
        ok = [n for n in new if self.data.has_signal(n)]
        skipped = [n for n in new if n not in ok]

        auto_plot = len(ok) <= 3   # 一次只加 1~3 个信号时自动勾选画图
        mono = QtGui.QFontDatabase.systemFont(QtGui.QFontDatabase.SystemFont.FixedFont)
        right = QtCore.Qt.AlignmentFlag.AlignRight | QtCore.Qt.AlignmentFlag.AlignVCenter
        sel = QtCore.Qt.ItemFlag.ItemIsSelectable
        self.sig_table.blockSignals(True)
        for n in ok:
            r = self.sig_table.rowCount()
            self.sig_table.insertRow(r)
            chk = QtWidgets.QTableWidgetItem()
            chk.setFlags(QtCore.Qt.ItemFlag.ItemIsUserCheckable | QtCore.Qt.ItemFlag.ItemIsEnabled | sel)
            want = plot_flags.get(n, False) if plot_flags is not None else auto_plot
            chk.setCheckState(Checked if want else Unchecked)
            n_item = QtWidgets.QTableWidgetItem(n)
            n_item.setToolTip(n)
            if n in self._virtual_defs:
                n_item.setText("ƒ  " + n)
                f = n_item.font()
                f.setItalic(True)
                n_item.setFont(f)
                n_item.setForeground(QtGui.QBrush(QtGui.QColor("#4dd0e1")))
                n_item.setToolTip(f"{n}\nƒ = {self._virtual_defs[n]['expr']}\n" +
                                  "  ".join(f"{a}={c}" for a, c in self._virtual_defs[n]["vars"].items()))
            n_item.setFlags(QtCore.Qt.ItemFlag.ItemIsEnabled | sel)
            v_item = QtWidgets.QTableWidgetItem("-")
            v_item.setFont(mono)
            v_item.setTextAlignment(right)
            v_item.setFlags(QtCore.Qt.ItemFlag.ItemIsEnabled | sel)   # 整行都能点选（之前 Value/Plot 列点了选不中）
            if n in self._virtual_defs:
                for it_ in (chk, n_item, v_item):
                    it_.setBackground(QtGui.QBrush(QtGui.QColor(0, 90, 110, 70)))
            self.sig_table.setItem(r, 0, chk)
            self.sig_table.setItem(r, 1, n_item)
            self.sig_table.setItem(r, 2, v_item)
        self.sig_table.blockSignals(False)
        self.watch_names.extend(ok)
        if ok:
            self.sig_table.scrollToBottom()

        self._sync_curves()
        self._update_signal_values()
        self._update_tab_title()
        self._update_buttons()
        if save:
            parts = [f"已添加 {len(ok)} 个"]
            if already:
                parts.append(f"{len(already)} 个已存在")
            if skipped:
                parts.append(f"{len(skipped)} 个跳过(非数值/无法读取)")
            self._flash(" · ".join(parts))
            self._save_watch()

    def _remove_selected(self):
        rows = self._selected_watch_rows()
        if not rows:
            self._flash("先在 Watch list 里点选要删除的行")
            return
        for r in reversed(rows):
            name = self.watch_names.pop(r)
            self.sig_table.removeRow(r)
            self._drop_curve(name)
        self._fit_view()
        self._update_cursor_readout()
        self._flash(f"已删除 {len(rows)} 个")
        self._update_tab_title()
        self._update_buttons()
        self._save_watch()

    def _remove_all(self):
        if not self.watch_names:
            return
        ans = QtWidgets.QMessageBox.question(
            self, "Remove all", f"清空 Watch list（共 {len(self.watch_names)} 个信号）？",
            QtWidgets.QMessageBox.StandardButton.Yes | QtWidgets.QMessageBox.StandardButton.No,
        )
        if ans != QtWidgets.QMessageBox.StandardButton.Yes:
            return
        self._drop_all_curves()
        self.watch_names.clear()
        self._saved_missing = []
        self.sig_table.setRowCount(0)
        self._fit_view()
        self._update_cursor_readout()
        self._flash("Watch list 已清空")
        self._update_tab_title()
        self._update_buttons()
        self._save_watch()

    def _plot_selected(self):
        rows = self._selected_watch_rows()
        self.sig_table.blockSignals(True)
        for r in rows:
            self.sig_table.item(r, 0).setCheckState(Checked)
        self.sig_table.blockSignals(False)
        self._sync_curves()
        self._update_buttons()
        self._save_watch()

    def _update_tab_title(self):
        total = len(self.data.all_channels) if self.data else 0
        self.tabs.setTabText(2, f"Signals ({len(self.watch_names)} watched / {total} channels)")

    def _update_signal_values(self):
        if not self.data or not self.data.total_frames or not self.watch_names:
            return
        t = float(self.data.timestamps[min(self.current_frame, len(self.data.timestamps) - 1)])
        fmt = self.data.format_value
        self.sig_table.blockSignals(True)
        for r, name in enumerate(self.watch_names):
            s = fmt(name, self.data.value_at(name, t))
            it = self.sig_table.item(r, 2)
            if it.text() != s:
                it.setText(s)
        self.sig_table.blockSignals(False)

    # ================= 计算量（虚拟信号） =================
    @staticmethod
    def _read_virtuals() -> dict:
        try:
            raw = json.loads(VIRTUAL_FILE.read_text(encoding="utf-8"))
            return {e["name"]: {"name": e["name"], "expr": e["expr"], "vars": dict(e.get("vars", {}))}
                    for e in raw if isinstance(e, dict) and "name" in e and "expr" in e}
        except Exception:
            return {}

    def _save_virtuals(self):
        try:
            VIRTUAL_FILE.write_text(json.dumps(list(self._virtual_defs.values()), ensure_ascii=False, indent=1),
                                    encoding="utf-8")
        except Exception:
            pass

    def _restore_virtuals(self, data):
        """对新打开的文件重新计算所有已保存的计算量；这个文件里缺变量的会跳过（定义保留）。"""
        todo = dict(self._virtual_defs)
        for _ in range(3):                      # 计算量可以引用别的计算量，多轮解决先后顺序
            for name, d in list(todo.items()):
                try:
                    vals = calc_3d.evaluate(data, d["expr"], d["vars"])
                except calc_3d.CalcError:
                    continue
                data.register_virtual(name, vals, d["expr"], d["vars"])
                todo.pop(name)
        if todo:
            self._flash(f"{len(todo)} 个计算量在当前文件中缺少变量，已跳过（定义保留）")

    def _calc_selection(self) -> list[str]:
        """对话框里“从选中的信号添加”用：Watch list 选中行 + 通道浏览器选中项"""
        out = [self.watch_names[r] for r in self._selected_watch_rows()]
        out += [i.data() for i in self.chan_view.selectedIndexes()]
        return list(dict.fromkeys(out))

    def _open_calc(self, edit=False):
        if not self.data:
            return
        defn = None
        preset = None
        if edit:
            rows = self._selected_watch_rows()
            if len(rows) != 1 or self.watch_names[rows[0]] not in self._virtual_defs:
                self._flash("先选中一个计算量（蓝色斜体）再编辑")
                return
            defn = self._virtual_defs[self.watch_names[rows[0]]]
        else:
            preset = self._calc_selection()[:6]
        t = None
        if self.data.total_frames:
            t = float(self.data.timestamps[min(self.current_frame, self.data.total_frames - 1)])
        dlg = calc_3d.CalcDialog(self, self.data, preset_channels=preset, edit=defn,
                                 taken_names=set(self._virtual_defs), current_time=t)
        dlg.set_selection_provider(self._calc_selection)
        if dlg.exec() != QtWidgets.QDialog.DialogCode.Accepted:
            return
        r = dlg.result_def
        name = r["name"]
        if defn and defn["name"] != name:           # 改名：旧的先删掉
            self._remove_virtual(defn["name"], save=False)
        self._virtual_defs[name] = {"name": name, "expr": r["expr"], "vars": r["vars"]}
        self.data.register_virtual(name, r["values"], r["expr"], r["vars"])
        self._save_virtuals()
        self._chan_lower = [c.lower() for c in self.data.all_channels]
        self._apply_chan_filter()
        if name in self.watch_names:                # 已在 Watch list：刷新曲线 / 数值 / 提示
            row = self.watch_names.index(name)
            it = self.sig_table.item(row, 1)
            it.setToolTip(f"{name}\nƒ = {r['expr']}\n" + "  ".join(f"{a}={c}" for a, c in r["vars"].items()))
            self._drop_curve(name)
            self._sync_curves()
            self._update_signal_values()
        else:
            self._add_watch([name], {name: True})
        self._flash(f"计算量 {name} 已{'更新' if defn else '创建'}")
        self._update_tab_title()
        self._update_buttons()

    def _remove_virtual(self, name: str, save=True):
        if name in self.watch_names:
            row = self.watch_names.index(name)
            self.watch_names.pop(row)
            self.sig_table.removeRow(row)
            self._drop_curve(name)
        self.data.unregister_virtual(name)
        self._virtual_defs.pop(name, None)
        if save:
            self._save_virtuals()
            self._save_watch()
            self._chan_lower = [c.lower() for c in self.data.all_channels]
            self._apply_chan_filter()
            self._fit_view()
            self._update_cursor_readout()
            self._update_tab_title()
            self._update_buttons()

    def _watch_dbl(self, row, col):
        if 0 <= row < len(self.watch_names) and self.watch_names[row] in self._virtual_defs and col != 0:
            self.sig_table.selectRow(row)
            self._open_calc(edit=True)

    def _watch_menu(self, pos):
        row = self.sig_table.rowAt(pos.y())
        menu = QtWidgets.QMenu(self)
        if row >= 0:
            if row not in self._selected_watch_rows():
                self.sig_table.selectRow(row)
            name = self.watch_names[row]
            if name in self._virtual_defs:
                menu.addAction("编辑计算量…", lambda: self._open_calc(edit=True))
                menu.addAction("删除该计算量（定义也删除）", lambda: self._remove_virtual(name))
                menu.addSeparator()
            menu.addAction("用选中的信号新建计算量…", lambda: self._open_calc())
            menu.addAction("Remove selected", self._remove_selected)
        else:
            menu.addAction("新建计算量…", lambda: self._open_calc())
        menu.exec(self.sig_table.viewport().mapToGlobal(pos))

    # ---- 观察列表持久化 ----
    def _read_watch_file(self) -> list[dict]:
        try:
            raw = json.loads(WATCH_FILE.read_text(encoding="utf-8"))
            out = []
            for e in raw:
                if isinstance(e, str):
                    out.append({"name": e, "plot": False})
                elif isinstance(e, dict) and "name" in e:
                    out.append({"name": e["name"], "plot": bool(e.get("plot", False))})
            return out
        except Exception:
            return [{"name": n, "plot": False} for n in cfg.EXTRA_SIGNALS]

    def _save_watch(self):
        try:
            cur = [
                {"name": n, "plot": self.sig_table.item(r, 0).checkState() == Checked}
                for r, n in enumerate(self.watch_names)
            ]
            WATCH_FILE.write_text(
                json.dumps(cur + self._saved_missing, ensure_ascii=False, indent=1), encoding="utf-8"
            )
        except Exception:
            pass

    # ---- 曲线 ----
    def _on_sig_checked(self, item: QtWidgets.QTableWidgetItem):
        if item.column() == 0:
            self._sync_curves()
            self._update_buttons()
            self._save_watch()

    def _clear_all_checked_signals(self):
        self.sig_table.blockSignals(True)
        for r in range(self.sig_table.rowCount()):
            self.sig_table.item(r, 0).setCheckState(Unchecked)
        self.sig_table.blockSignals(False)
        self._sync_curves()
        self._update_buttons()
        self._save_watch()

    def eventFilter(self, obj, ev):
        if obj is self.wave_plot.viewport() and ev.type() == QtCore.QEvent.Type.Resize:
            self._place_readout()
        return super().eventFilter(obj, ev)

    def _place_readout(self):
        if not self.readout.isVisible():
            return
        self.readout.adjustSize()
        # 面板放在游标的“另一侧”：游标在右半边就放左上角，反之放右上角，避免盖住圆点标签
        (xa, xb), _ = self.wave_plot.getPlotItem().getViewBox().viewRange()
        cursor_right = (self.cursor_line.value() - xa) > 0.5 * max(xb - xa, 1e-12)
        if cursor_right:
            x = 58   # 让开 Y 轴刻度
        else:
            x = max(4, self.wave_plot.viewport().width() - self.readout.width() - 10)
        self.readout.move(x, 34)

    # ---- 曲线管理 ----
    def _drop_curve(self, name: str):
        c = self.curves.pop(name, None)
        if c is not None:
            self.wave_plot.removeItem(c)
        self.curve_meta.pop(name, None)
        lbl = self.dot_labels.pop(name, None)
        if lbl is not None:
            self.wave_plot.removeItem(lbl)

    def _drop_all_curves(self):
        for name in list(self.curves):
            self._drop_curve(name)

    def _rebuild_curves(self, *_):
        self._drop_all_curves()
        self._sync_curves()

    def _pick_color(self, name: str) -> str:
        if name not in self._color_map:
            used = {m["color"] for m in self.curve_meta.values()}
            free = [c for c in PALETTE if c not in used]
            self._color_map[name] = free[0] if free else PALETTE[len(self._color_map) % len(PALETTE)]
        return self._color_map[name]

    LAYOUT_FILE = Path(__file__).with_name(".layout_3d.json")

    def _apply_split_preset(self, ratio):
        self.main_split.setSizes([int(ratio[0] * 20), int(ratio[1] * 20)])
        self._save_layout()

    @staticmethod
    def _ratios(sp) -> list:
        sz = sp.sizes()
        tot = float(sum(sz)) or 1.0
        return [round(x / tot, 4) for x in sz]

    def _save_layout(self):
        try:
            self.LAYOUT_FILE.write_text(json.dumps({
                "main": self._ratios(self.main_split),
                "right": self._ratios(self.right_split),
                "stacked": self._is_stacked(),
            }), encoding="utf-8")
        except Exception:
            pass

    def _restore_layout(self):
        try:
            d = json.loads(self.LAYOUT_FILE.read_text(encoding="utf-8"))
            for sp, key in ((self.main_split, "main"), (self.right_split, "right")):
                r = d.get(key)
                if isinstance(r, list) and len(r) == 2 and sum(r) > 0:
                    sp.setSizes([int(x * 1000) for x in r])
            if d.get("stacked") is False:
                self.cmb_layout.setCurrentIndex(1)
        except Exception:
            pass

    STRIP_PAD = 0.10   # 分行模式：每行上下留白（行高=1）

    def _is_stacked(self) -> bool:
        return self.cmb_layout.currentIndex() == 0

    @staticmethod
    @staticmethod
    def _short_name(name: str, n: int = 36) -> str:
        if name.startswith(calc_3d.PREFIX):                  # 计算量：ƒ 标记 + 去掉 calc. 前缀
            r = name[len(calc_3d.PREFIX):]
            return "ƒ " + (r if len(r) <= n - 2 else "…" + r[-(n - 3):])
        s = name
        for pre in ("foton_socfunc_", "A2L_SOC_", "PP_"):
            if s.startswith(pre):
                s = s[len(pre):]
        for a, b in ((".Planning_Trajectory_BYTE_BUS.Planning_Trajectory_", ".Traj."), (".Estimn.", "."),
                     ("FusionLane.", "Lane."), ("FusionObj.", "Obj.")):
            s = s.replace(a, b)
        return s if len(s) <= n else "…" + s[-(n - 1):]

    def _on_layout_changed(self, *_):
        stacked = self._is_stacked()
        self.chk_readout.setEnabled(not stacked)
        self.chk_norm.setEnabled(not stacked)
        self.wave_plot.showGrid(x=True, y=not stacked, alpha=0.3)
        vb = self.wave_plot.getPlotItem().getViewBox()
        vb.setMouseEnabled(x=True, y=not stacked)
        ax = self.wave_plot.getAxis("left")
        if stacked:
            ax.setWidth(240)          # 先给个初值，随后按实际信号名长度自适应（_fit_left_axis）
            self._left_w = 0
            ax.setStyle(tickFont=QtGui.QFont("Consolas", 10), tickTextOffset=6,
                         textFillLimits=[(0, 10.0)])   # 不要自动丢弃“挤”的刻度文字
        else:
            ax.setTicks(None)
            ax.setWidth(None)
            ax.setStyle(tickFont=None, tickTextOffset=3,
                         textFillLimits=[(0, 0.8), (2, 0.6), (4, 0.4), (6, 0.2)])
        self._rebuild_curves()

    def _clear_sep_lines(self):
        for ln in self._sep_lines:
            self.wave_plot.removeItem(ln)
        self._sep_lines = []

    def _sync_curves(self):
        if not self.data:
            return
        checked = [
            self.watch_names[r] for r in range(self.sig_table.rowCount())
            if self.sig_table.item(r, 0).checkState() == Checked
        ]
        stacked = self._is_stacked()
        if stacked and [n for n in self.curves] != [n for n in checked if n in self.curves or self.data.get_series(n) is not None]:
            self._drop_all_curves()   # 分行模式下行号随勾选集合变化，整体重排
        changed = False
        for name in list(self.curves):
            if name not in checked:
                self._drop_curve(name)
                changed = True
        norm = self.chk_norm.isChecked() or stacked
        n_total = len([n for n in checked if n in self.curves or self.data.get_series(n) is not None])
        row = 0
        for name in checked:
            if name in self.curves:
                row += 1
                continue
            series = self.data.get_series(name)
            if series is None:
                continue
            ts, vals = series
            lo = hi = None
            plot_vals = vals
            off, base, k = 0.0, 0.0, 1.0
            if norm:
                lo, hi = float(np.nanmin(vals)), float(np.nanmax(vals))
                plot_vals = (vals - lo) / (hi - lo) if hi > lo else np.full_like(vals, 0.5)  # 常量信号画在中间
            if stacked:
                off = float(n_total - 1 - row)           # 第一个信号在最上面
                base, k = self.STRIP_PAD, 1.0 - 2 * self.STRIP_PAD
                plot_vals = off + base + k * plot_vals
            row += 1
            color = self._pick_color(name)
            # 阶梯(零阶保持)：值在“下一个样本到来之前”保持不变，和右侧数值栏/游标读数一致。
            # 否则样本稀疏的信号（几十秒才一个点的状态量）会被画成斜线，看起来像在渐变。
            t_end = float(self.data.timestamps[-1]) if self.data.total_frames else float(ts[-1])
            xs = np.repeat(ts, 2)[1:]
            ys = np.repeat(plot_vals, 2)[:-1]
            if t_end > xs[-1]:
                xs = np.append(xs, t_end)
                ys = np.append(ys, ys[-1])
            self.curves[name] = self.wave_plot.plot(
                xs, ys, pen=pg.mkPen(color, width=1.6 if stacked else 1.8,
                                            style=QtCore.Qt.PenStyle.DashLine if name in self._virtual_defs else QtCore.Qt.PenStyle.SolidLine),
                name=("ƒ " + name) if name in self._virtual_defs else name)
            self.curve_meta[name] = {
                "color": color, "brush": pg.mkBrush(color), "lo": lo, "hi": hi,
                "off": off, "base": base, "k": k,
                "tmin": float(ts[0]), "tmax": float(ts[-1]),
                "ymin": float(np.nanmin(plot_vals)), "ymax": float(np.nanmax(plot_vals)),
            }
            changed = True
        if stacked:
            self._clear_sep_lines()
            for y in range(1, len(self.curves)):
                ln = pg.InfiniteLine(pos=float(y), angle=0, pen=pg.mkPen((90, 100, 115, 160), width=1))
                self.wave_plot.addItem(ln, ignoreBounds=True)
                self._sep_lines.append(ln)
        else:
            self._clear_sep_lines()
        if changed:
            self._fit_view()   # 曲线集合变化（含切换 Normalize）后自动缩放到最佳视图
        self._update_cursor_readout()

    def _fit_view(self):
        """显式按数据范围设置视图。不用 autoRange：开了 clipToView 后 autoRange 只看当前可见部分，
        缩放过之后就再也“展不开”了，这正是 Normalize 后看不全曲线的原因。"""
        if not self.data:
            return
        vb = self.wave_plot.getPlotItem().getViewBox()
        metas = [self.curve_meta[n] for n in self.curves if n in self.curve_meta]
        if not metas:
            if self.data.total_frames:
                vb.setXRange(float(self.data.timestamps[0]), float(self.data.timestamps[-1]), padding=0.02)
            return
        x0 = min(m["tmin"] for m in metas)
        x1 = max(m["tmax"] for m in metas)
        if x1 > x0:
            vb.setXRange(x0, x1, padding=0.02)
        if self._is_stacked():
            vb.setYRange(0.0, float(len(metas)), padding=0.0)
            return
        ys0 = [m["ymin"] for m in metas if np.isfinite(m["ymin"])]
        ys1 = [m["ymax"] for m in metas if np.isfinite(m["ymax"])]
        if ys0 and ys1:
            y0, y1 = min(ys0), max(ys1)
            if y1 - y0 < 1e-12:
                d = max(abs(y0) * 0.1, 1.0)
                y0, y1 = y0 - d, y1 + d
            vb.setYRange(y0, y1, padding=0.08)

    # ---- 游标读数 ----
    @staticmethod
    def _plot_y(meta: dict, v: float) -> float:
        if meta["lo"] is None:
            return v
        n = (v - meta["lo"]) / (meta["hi"] - meta["lo"]) if meta["hi"] > meta["lo"] else 0.5
        return meta["off"] + meta["base"] + meta["k"] * n

    def _fit_left_axis(self, ax):
        """分行模式左轴宽度按“最长信号名 + 数值预留”自适应，避免写死 400 导致左侧大片留白。"""
        if not self.curves:
            return
        fm = QtGui.QFontMetrics(QtGui.QFont("Consolas", 10))
        cw = fm.horizontalAdvance("0")
        nmax = max(len(self._short_name(n)) for n in self.curves)
        w = int(cw * (nmax + 2 + 12) + 6 + 16)         # 名字 + 2 空格 + 数值预留 12 字符 + 刻度偏移/边距
        w = max(150, min(w, 560))
        if w != getattr(self, "_left_w", 0):
            ax.setWidth(w)
            self._left_w = w

    def _update_stacked_cursor(self):
        """分行模式：左轴每行显示 信号名 + 游标处真实值；圆点标在各自曲线上。"""
        ax = self.wave_plot.getAxis("left")
        self.readout.hide()
        if not self.curves:
            ax.setTicks([[]])
            self.cursor_dots.clear()
            self._dot_data = []
            self._layout_dot_labels()
            return
        t = float(self.data.timestamps[min(self.current_frame, len(self.data.timestamps) - 1)])
        xs, ys, brushes, ticks, dots = [], [], [], [], []
        for name in self.curves:
            meta = self.curve_meta[name]
            v = self.data.value_at(name, t)
            mid = meta["off"] + 0.5
            if v is None:
                ticks.append((mid, f"{self._short_name(name)}  --"))
                continue
            xs.append(t)
            ys.append(self._plot_y(meta, v))
            brushes.append(meta["brush"])
            vs = self.data.format_value(name, v)
            ticks.append((mid, f"{self._short_name(name)}  {vs}"))
            dots.append({"name": name, "x": t, "y": ys[-1], "color": meta["color"], "val": vs})
        self.cursor_dots.setData(x=xs, y=ys, brush=brushes)
        self._fit_left_axis(ax)
        ax.setTicks([ticks])
        self._dot_data = dots
        self._layout_dot_labels()

    def _update_cursor_readout(self):
        if not self.data or not self.data.total_frames:
            return
        if self._is_stacked():
            self._update_stacked_cursor()
            return
        want_panel = self.chk_readout.isChecked()
        want_labels = self.chk_dotlabels.isChecked()
        if not self.curves or not (want_panel or want_labels):
            self.readout.hide()
            self.cursor_dots.clear()
            self._dot_data = []
            self._last_readout = ""
            self._layout_dot_labels()
            return
        t = float(self.data.timestamps[min(self.current_frame, len(self.data.timestamps) - 1)])
        xs, ys, brushes, rows, dots = [], [], [], [], []
        for name in self.curves:
            meta = self.curve_meta[name]
            v = self.data.value_at(name, t)
            if v is None:
                continue
            y = self._plot_y(meta, v)
            vs = self.data.format_value(name, v)    # 显示的是真实值，不是归一化后的值
            xs.append(t)
            ys.append(y)
            brushes.append(meta["brush"])
            rows.append((meta["color"], name, vs))
            dots.append({"name": name, "x": t, "y": y, "color": meta["color"], "val": vs})
        self.cursor_dots.setData(x=xs, y=ys, brush=brushes)
        self._dot_data = dots
        self._layout_dot_labels()

        if not want_panel:
            self.readout.hide()
            return
        max_rows = max(3, (self.wave_plot.height() - 80) // 19)
        shown = rows[:max_rows]
        body = "".join(
            f'<tr><td><span style="color:{c};">&#9632;</span>&nbsp;{_html.escape(n)}</td>'
            f'<td align="right">&nbsp;&nbsp;<b style="color:#ffffff;">{_html.escape(v)}</b></td></tr>'
            for c, n, v in shown
        )
        more = f'<div style="color:#999999;">… +{len(rows) - len(shown)} more (enlarge the plot)</div>' if len(rows) > len(shown) else ""
        html = (
            '<div style="font-family:Consolas,\'Courier New\',monospace; font-size:12px;">'
            f'<div style="color:#ffff00;"><b>t = {t:.3f} s</b></div>'
            f'<table cellspacing="0" cellpadding="1">{body}</table>{more}</div>'
        )
        if html != self._last_readout:
            self._last_readout = html
            self.readout.setText(html)
        if not self.readout.isVisible():
            self.readout.show()
            self.readout.raise_()
        self._place_readout()

    MAX_DOT_LABELS = 60
    DOT_LABEL_SPACING_PX = 17

    def _get_dot_label(self, name: str, color: str) -> pg.TextItem:
        item = self.dot_labels.get(name)
        if item is None:
            item = pg.TextItem(anchor=(0.0, 0.5), border=pg.mkPen(color, width=1),
                               fill=pg.mkBrush(14, 17, 23, 215))
            item.setZValue(30)
            self.wave_plot.addItem(item, ignoreBounds=True)   # 标签不参与自动缩放范围
            item._html = ""
            item._flip = None
            self.dot_labels[name] = item
        return item

    def _layout_dot_labels(self):
        """每个圆点旁边放一个“字段名 数值”标签；按屏幕像素把上下挨得太近的标签错开，靠右时翻到圆点左侧。"""
        active = set()
        if self.chk_dotlabels.isChecked() and self._dot_data:
            vb = self.wave_plot.getPlotItem().getViewBox()
            (xa, xb), (ya, yb) = vb.viewRange()
            H = max(1.0, float(vb.height()))
            span = max(yb - ya, 1e-12)
            items = [[(yb - d["y"]) / span * H, d] for d in self._dot_data[:self.MAX_DOT_LABELS]]
            items.sort(key=lambda it: it[0])
            last = -1e9
            for it in items:
                if it[0] < last + self.DOT_LABEL_SPACING_PX:
                    it[0] = last + self.DOT_LABEL_SPACING_PX
                last = it[0]
            for ypix, d in items:
                item = self._get_dot_label(d["name"], d["color"])
                flip = d["x"] > xa + 0.6 * (xb - xa)
                name_html = _html.escape(d["name"] if not self._is_stacked() else self._short_name(d["name"], 28))
                val_html = _html.escape(d["val"])
                if self._is_stacked():   # 分行：信号名已在左轴，圆点旁只标数值，字号放大
                    core = f'<b style="color:#ffffff;">{val_html}</b>'
                else:
                    core = (f'<span style="color:{d["color"]};">{name_html}</span>'
                            f'&nbsp;<b style="color:#ffffff;">{val_html}</b>')
                html = (f'<div style="font-family:Consolas,\'Courier New\',monospace; font-size:{12 if self._is_stacked() else 11}px;">'
                        + (f'{core}&nbsp;&nbsp;' if flip else f'&nbsp;&nbsp;{core}') + '</div>')
                if item._html != html:
                    item._html = html
                    item.setHtml(html)
                if item._flip != flip:
                    item._flip = flip
                    item.setAnchor((1.0, 0.5) if flip else (0.0, 0.5))
                item.setPos(d["x"], yb - ypix / H * span)
                item.setVisible(True)
                active.add(d["name"])
        for name, item in self.dot_labels.items():
            if name not in active:
                item.setVisible(False)

    # ================= 每帧刷新 =================
    def _build_fusion_rows(self, objs):
        """障碍物表 / 3D 标签：只用 FusionObj.Obj[i]。Kind: obj = 有尺寸的目标，pt = 0.5x0.5、高度 0 的点目标。"""
        g = lambda k, i, fmt="{:.2f}": fmt.format(float(objs[k][i])) if k in objs else "-"
        gi = lambda k, i: str(int(round(float(objs[k][i])))) if k in objs else "-"
        rows = []
        labels: dict[int, str] = {}
        for i in np.flatnonzero(objs["f_act"]):
            i = int(i)
            is_pt = (objs["f_width"][i] <= cfg.POINT_OBJ_MAX_SIZE and objs["f_length"][i] <= cfg.POINT_OBJ_MAX_SIZE
                     and objs["f_hei"][i] <= cfg.POINT_OBJ_MAX_HEI)
            row = [f"F{i}", "pt" if is_pt else "obj", gi("f_id", i),
                   g("f_lgt", i), g("f_lat", i), g("f_width", i), g("f_length", i), g("f_hei", i),
                   g("f_vlgt", i), g("f_vlat", i), g("f_algt", i), g("f_alat", i), g("f_agdir", i),
                   gi("f_typ", i), gi("f_sts", i), gi("f_fusn", i), gi("f_side", i)]
            rows.append((float(objs["f_lgt"][i]), row))
            if self.selected_label_cols:
                labels[i] = ", ".join(row[c] for c in self.selected_label_cols)
        rows.sort(key=lambda it: (it[1][1] == "pt", it[0]))      # 真目标在前，点目标沉底
        return rows, labels

    def _refresh_obs_table(self, active_rows):
        n = len(active_rows)
        tbl = self.obs_table
        tbl.setUpdatesEnabled(False)
        for r in range(n):
            for c, s in enumerate(active_rows[r][1]):
                it = tbl.item(r, c)
                if it.text() != s:      # 只改变化的单元格
                    it.setText(s)
        prev = self._obs_shown
        for r in range(prev, n):        # 只在行数变化时才切换显隐
            tbl.setRowHidden(r, False)
        for r in range(n, prev):
            tbl.setRowHidden(r, True)
        self._obs_shown = n
        tbl.setUpdatesEnabled(True)

    def _refresh_lane_table(self, scalars, polys=None):
        fmt = self.data.format_value
        labels = list(cfg.LANE_GROUPS.keys())
        for r, attr in enumerate(self.lane_rows):
            for c_idx, label in enumerate(labels):
                name = self.data.lane_name_map.get((label, attr), "")
                text = fmt(name, scalars[name]) if name in scalars else "-"
                it = self.lane_table.item(r, c_idx + 1)
                if it.text() != text:
                    it.setText(text)

    # ================= 导出片段（export_3d.py） =================
    def _open_export_dialog(self):
        if not self.data or not self.data.total_frames:
            return
        try:
            import export_3d
        except Exception as e:
            QtWidgets.QMessageBox.warning(self, "导出", f"无法加载 export_3d.py: {e}")
            return
        ts = self.data.timestamps
        info = dict(src=str(self.data.mf4_path), t_min=float(ts[0]), t_max=float(ts[-1]),
                    t_cur=float(ts[min(self.current_frame, len(ts) - 1)]), dt=float(self.data.dt),
                    video=self._video_win.export_info() if self._video_win is not None else None)
        dlg = export_3d.ExportDialog(self, info)
        dlg.exported.connect(self._on_exported)
        dlg.exec()

    def _on_exported(self, res: dict):
        """导出带了视频片段：把它登记成新数据文件对应的视频（offset 已算好），用新文件打开视频窗口就是对齐的"""
        if "video_path" not in res:
            return
        try:
            import video_3d
            st = video_3d._load_state()
            st[str(res["data_path"])] = {"video": res["video_path"], "offset": float(res["video_offset"])}
            video_3d._save_state(st)
        except Exception:
            pass

    def _load_exported(self, path: Path):
        self.load_mf4(Path(path))

    # ================= 视频同步窗口（独立窗口，video_3d.py） =================
    def _open_video_window(self):
        if not self.data:
            self._flash("先打开 MF4 / ASC，再打开视频")
            return
        if self._video_win is None:
            try:
                import video_3d
            except Exception as e:
                QtWidgets.QMessageBox.warning(self, "视频窗口", f"无法加载 video_3d.py: {e}")
                return
            self._video_win = video_3d.VideoSyncWindow(self)
            self._video_win.seekDataTime.connect(self._seek_data_time)
            self.frameChanged.connect(lambda idx, t: self._video_win.on_data_time(t)
                                      if self._video_win is not None else None)
        self._sync_video_context()
        first = self._video_win._cap is None          # 还没有视频：直接弹出选择框，选完就自动对齐跟随
        self._video_win.show()
        self._video_win.raise_()
        self._video_win.activateWindow()
        if first:
            QtCore.QTimer.singleShot(0, self._video_win.choose_video)

    def _sync_video_context(self):
        """（换）数据文件后，把路径和起始时间交给视频窗口，它会自动恢复上次的视频 + offset"""
        if self._video_win is None or not self.data or not self.data.total_frames:
            return
        self._video_win.set_context(self.data.mf4_path, float(self.data.timestamps[0]))
        self._video_win.on_data_time(float(self.data.timestamps[min(self.current_frame, self.data.total_frames - 1)]))

    def _seek_data_time(self, t: float):
        """视频窗口逐帧时，数据跳到最接近的帧"""
        if not self.data or not self.data.total_frames:
            return
        ts = self.data.timestamps
        i = int(np.clip(np.searchsorted(ts, t), 0, len(ts) - 1))
        if i > 0 and abs(ts[i - 1] - t) <= abs(ts[i] - t):
            i -= 1
        self.seek_frame(i)

    def seek_frame(self, idx: int):
        if not self.data or self.data.total_frames == 0:
            return
        idx = int(np.clip(idx, 0, self.data.total_frames - 1))
        self.current_frame = idx
        t, objs, scalars = self.data.get_frame(idx)

        if self.slider.value() != idx:
            self._ignore_slider_change = True
            self.slider.setValue(idx)
            self._ignore_slider_change = False

        if abs(self.cursor_line.value() - t) > 1e-9:
            self._moving_cursor = True      # 不能 blockSignals，否则游标上的 t= 标签不会跟着更新
            self.cursor_line.setPos(t)
            self._moving_cursor = False

        self.lbl_time.setText(f"t = {t:.3f}s | Frame {idx} / {self.data.total_frames - 1}")
        self._update_cursor_readout()

        polys = self.data.get_polys(idx)
        if "f_act" in objs:
            active_rows, f_labels = self._build_fusion_rows(objs)
        else:
            active_rows, f_labels = [], {}
        tab_idx = self.tabs.currentIndex()
        if tab_idx == 0:
            self._refresh_obs_table(active_rows)
        elif tab_idx == 1:
            self._refresh_lane_table(scalars, polys)
        else:
            self._update_signal_values()

        try:
            self.scene_3d.update_scene(objs, scalars, {"fusion": f_labels}, polys)
        except Exception as e:   # PyQt6 里槽函数的未捕获异常会直接让程序退出，这里只报错不崩
            import traceback
            traceback.print_exc()
            self.lbl_status.setText(f"3D render error: {e!r}")
        self.frameChanged.emit(idx, t)

    # ===== 绝对时间 + 视频对齐 =====
    _seek_orig = seek_frame

    def seek_frame(self, idx: int):
        self._seek_orig(idx)
        if not self.data or self.data.total_frames == 0:
            return
        i = self.current_frame
        t = float(self.data.timestamps[i])
        ab = self.data.abs_str(t)
        self.lbl_time.setFixedWidth(430)
        self.lbl_time.setText(f"{ab} | t = {t:.3f}s | {i} / {self.data.total_frames - 1}")
        self.cursor_line.label.setFormat(f"t={t:.3f}s\n{ab}")

    _sync_orig = _sync_video_context

    def _sync_video_context(self):
        if self._video_win is not None and self.data:
            self._video_win.set_data(self.data)
        self._sync_orig()


_LAST_FILE = Path(__file__).with_name(".last_mf4.txt")


def _read_last_file():
    try:
        t = _LAST_FILE.read_text(encoding="utf-8").strip()
        return Path(t) if t else None
    except Exception:
        return None


def _write_last_file(p: Path):
    try:
        _LAST_FILE.write_text(str(p), encoding="utf-8")
    except Exception:
        pass


class Main3DWindow(QtWidgets.QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("3D Obstacle, 4-Lane & APL MF4 Analyzer")
        self.resize(1560, 900)
        self.setAcceptDrops(True)

        self.analyzer = Scene3DAnalyzerWidget(self)
        self.setCentralWidget(self.analyzer)

        # 启动时自动找文件：命令行参数 > 上次打开的 > config.DEFAULT_MF4_PATH > 弹出选择框
        # 先把窗口显示出来，再过 300ms 开始加载（加载本身在后台线程里）。
        self.analyzer.lbl_status.setText("窗口已就绪，正在准备加载文件 ...")
        QtCore.QTimer.singleShot(300, self._autoload)

    def _autoload(self):
        start = None
        for a in sys.argv[1:]:
            if a.lower().endswith((".mf4", ".asc")) and Path(a).exists():
                start = Path(a)
                break
        if start is None:
            last = _read_last_file()
            if last is not None and last.exists():
                start = last
            elif cfg.DEFAULT_MF4_PATH.exists():
                start = cfg.DEFAULT_MF4_PATH
        if start is not None:
            self.analyzer.load_mf4(start)
        else:
            self.analyzer.lbl_status.setText("未加载文件：点 Open MF4... 选择，或把 .MF4 / .asc 拖进窗口")
            QtCore.QTimer.singleShot(100, self.analyzer._choose_file)

    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event):
        for url in event.mimeData().urls():
            p = Path(url.toLocalFile())
            if p.suffix.lower() in (".mf4", ".asc"):
                self.analyzer.load_mf4(p)
                break


if __name__ == "__main__":
    app = QtWidgets.QApplication(sys.argv)
    win = Main3DWindow()
    win.show()
    sys.exit(app.exec())