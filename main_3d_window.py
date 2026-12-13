# main_3d_window.py
import sys
import json
import time
import numpy as np
from pathlib import Path
from qt_compat import QtWidgets, QtCore, QtGui, pg, Signal
import config_3d as cfg
from loader_3d import MF4SceneData, MF4LoaderWorker
from renderer_3d import Scene3DWidget

pg.setConfigOptions(antialias=False)  # 曲线抗锯齿很吃 CPU，波形图不需要

WATCH_FILE = Path(getattr(cfg, "WATCH_FILE", Path.home() / ".mf4_viewer_watch.json"))
CHAN_LIST_LIMIT = 5000   # 通道列表最多显示条数（继续输入关键字缩小范围即可）
ADD_ALL_LIMIT = 200      # “Add all shown” 一次最多添加的数量
PALETTE = ["#00e5ff", "#ffaa00", "#ff4d4d", "#66ff66", "#cc66ff", "#ffff66", "#ff66b2", "#66d9ff"]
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
        self._color_i = 0
        self.curves: dict[str, pg.PlotDataItem] = {}
        self.watch_names: list[str] = []      # 与 sig_table 行一一对应
        self._saved_missing: list[dict] = []  # 保存文件里、当前 MF4 没有的信号（保存时原样保留）
        self._chan_lower: list[str] = []
        self._chan_matches: list[str] = []

        self.obs_cols = [
            "Slot", "Role", "ID", "DX(m)", "DY(m)", "VX(m/s)", "VY(m/s)",
            "AX", "AY", "Width", "Hei", "Heading", "Type", "Sts", "Lane", "FusnSrc", "SideNear"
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

        self.chk_labels = QtWidgets.QCheckBox("3D labels")
        self.chk_labels.setChecked(True)
        top.addWidget(self.chk_labels)

        self.lbl_status = QtWidgets.QLabel("Click 'Open MF4...' or drag & drop an .mf4 file here.")
        top.addWidget(self.lbl_status, stretch=1)

        main_split = QtWidgets.QSplitter(QtCore.Qt.Orientation.Horizontal)
        root.addWidget(main_split, stretch=1)

        self.scene_3d = Scene3DWidget(self)
        main_split.addWidget(self.scene_3d)
        self.chk_labels.toggled.connect(self._on_labels_toggled)

        right_split = QtWidgets.QSplitter(QtCore.Qt.Orientation.Vertical)
        main_split.addWidget(right_split)

        self.tabs = QtWidgets.QTabWidget()
        self.tabs.currentChanged.connect(lambda _: self.seek_frame(self.current_frame))
        right_split.addWidget(self.tabs)

        self._build_obstacle_tab()
        self._build_lane_tab()
        self.tabs.addTab(self._build_signal_tab(), "Signals")

        # 波形图
        self.wave_plot = pg.PlotWidget(title="Time-Series Overview (Drag Yellow Line to Seek)")
        self.wave_plot.showGrid(x=True, y=True, alpha=0.3)
        self.wave_plot.addLegend()
        self.wave_plot.setDownsampling(auto=True, mode="peak")  # 长数据自动抽稀
        self.wave_plot.setClipToView(True)                      # 只画可见区间
        self.cursor_line = pg.InfiniteLine(pos=0.0, angle=90, movable=True, pen=pg.mkPen("#ffff00", width=2))
        self.cursor_line.sigPositionChanged.connect(self._on_cursor_dragged)
        self.wave_plot.addItem(self.cursor_line)
        right_split.addWidget(self.wave_plot)

        right_split.setSizes([520, 320])
        main_split.setSizes([640, 900])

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
        self.tabs.addTab(obs_panel, "Active Obstacles (15-Dim A2L)")

    def _build_lane_tab(self):
        lane_headers = ["Attribute"] + list(cfg.LANE_GROUPS.keys())
        self.lane_table = QtWidgets.QTableWidget(len(cfg.LANE_ATTRS), len(lane_headers))
        self.lane_table.setHorizontalHeaderLabels(lane_headers)
        self.lane_table.verticalHeader().setVisible(False)
        self.lane_table.horizontalHeader().setSectionResizeMode(QtWidgets.QHeaderView.ResizeMode.Stretch)
        for r, attr in enumerate(cfg.LANE_ATTRS):
            attr_item = QtWidgets.QTableWidgetItem(attr)
            attr_item.setFlags(QtCore.Qt.ItemFlag.ItemIsEnabled)
            self.lane_table.setItem(r, 0, attr_item)
            for c in range(1, len(lane_headers)):
                val_item = QtWidgets.QTableWidgetItem("0.0")
                val_item.setFlags(QtCore.Qt.ItemFlag.ItemIsEnabled)
                self.lane_table.setItem(r, c, val_item)
        self.tabs.addTab(self.lane_table, "Lane Lines (4-Lane Matrix)")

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
        for b in (self.btn_remove_sel, self.btn_remove_all, self.btn_plot_sel, self.btn_hide_plots):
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
        if not self.data or self.data.total_frames == 0:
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
            self, "Select MF4 File", str(cfg.DEFAULT_MF4_PATH.parent), "MF4 Files (*.mf4 *.MF4)"
        )
        if fname:
            self.load_mf4(Path(fname))

    def load_mf4(self, path: Path):
        if not path.exists():
            self.lbl_status.setText(f"File not found: {path}")
            return
        if self.is_playing:
            self.toggle_play()
        self.btn_open.setEnabled(False)
        self.slider.setEnabled(False)
        self.lbl_status.setText(f"Loading {path.name}...")
        self.worker = MF4LoaderWorker(path, dt=cfg.BASE_DT)
        self.worker.loaded.connect(self._on_loaded)
        self.worker.failed.connect(self._on_failed)
        self.worker.start()

    def _on_failed(self, msg: str):
        self.btn_open.setEnabled(True)
        self.lbl_status.setText(f"Error: {msg}")

    def _on_loaded(self, data: MF4SceneData):
        self.btn_open.setEnabled(True)
        old = self.data
        self.data = data
        if old is not None:
            old.close()

        # 重置曲线与观察列表
        for c in self.curves.values():
            self.wave_plot.removeItem(c)
        self.curves.clear()
        self.watch_names.clear()
        self.sig_table.setRowCount(0)
        self._color_i = 0

        # 通道浏览器
        self._chan_lower = [c.lower() for c in data.all_channels]
        self.search_box.clear()
        self._apply_chan_filter()

        # 恢复上次的观察列表（没有保存文件就用 config.EXTRA_SIGNALS 作为默认）
        saved = self._read_watch_file()
        avail = set(data.all_channels)
        self._saved_missing = [e for e in saved if e["name"] not in avail]
        present = [e for e in saved if e["name"] in avail]
        self._add_watch([e["name"] for e in present],
                        {e["name"]: e["plot"] for e in present}, save=False)

        frames_with_obj = int(data.active_mask.sum())
        self.lbl_status.setText(
            f"Loaded: {data.mf4_path.name} | Frames: {data.total_frames} | "
            f"Obj Frames: {frames_with_obj} | Channels: {len(data.all_channels)}"
        )

        self._ignore_slider_change = True
        self.slider.setMinimum(0)
        self.slider.setMaximum(max(0, data.total_frames - 1))
        self.slider.setEnabled(data.total_frames > 1)
        self._ignore_slider_change = False

        self._update_buttons()
        first_idx = 0
        if frames_with_obj > 0 and not data.active_mask[0]:
            first_idx = int(np.argmax(data.active_mask))
        self.current_frame = first_idx
        self.seek_frame(first_idx)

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
            n_item.setFlags(QtCore.Qt.ItemFlag.ItemIsEnabled | sel)
            v_item = QtWidgets.QTableWidgetItem("-")
            v_item.setFont(mono)
            v_item.setTextAlignment(right)
            v_item.setFlags(QtCore.Qt.ItemFlag.ItemIsEnabled | sel)   # 整行都能点选（之前 Value/Plot 列点了选不中）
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
            c = self.curves.pop(name, None)
            if c is not None:
                self.wave_plot.removeItem(c)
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
        for c in self.curves.values():
            self.wave_plot.removeItem(c)
        self.curves.clear()
        self.watch_names.clear()
        self._saved_missing = []
        self.sig_table.setRowCount(0)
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
        t = float(self.data.timestamps[self.current_frame])
        fmt = self.data.format_value
        self.sig_table.blockSignals(True)
        for r, name in enumerate(self.watch_names):
            s = fmt(name, self.data.value_at(name, t))
            it = self.sig_table.item(r, 2)
            if it.text() != s:
                it.setText(s)
        self.sig_table.blockSignals(False)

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

    def _rebuild_curves(self, *_):
        for c in self.curves.values():
            self.wave_plot.removeItem(c)
        self.curves.clear()
        self._sync_curves()

    def _sync_curves(self):
        if not self.data:
            return
        checked = [
            self.watch_names[r] for r in range(self.sig_table.rowCount())
            if self.sig_table.item(r, 0).checkState() == Checked
        ]
        for name in list(self.curves):
            if name not in checked:
                self.wave_plot.removeItem(self.curves.pop(name))
        for name in checked:
            if name in self.curves:
                continue
            series = self.data.get_series(name)
            if series is None:
                continue
            ts, vals = series
            if self.chk_norm.isChecked():
                lo, hi = float(np.nanmin(vals)), float(np.nanmax(vals))
                vals = (vals - lo) / (hi - lo) if hi > lo else vals * 0.0
            color = PALETTE[self._color_i % len(PALETTE)]
            self._color_i += 1
            self.curves[name] = self.wave_plot.plot(ts, vals, pen=pg.mkPen(color, width=1.5), name=name)

    # ================= 每帧刷新 =================
    def _build_obstacle_rows_and_labels(self, objs, scalars):
        p0_id = int(round(scalars.get("A2L_P0_ID", 0)))
        p0_exist = scalars.get("A2L_APL_ACC_targetExistP0", 0.0) > 0.5
        p0_dist = scalars.get("A2L_APL_ACC_DistTargRel", -999.0)
        idp2 = int(round(scalars.get("A2L_APL_ACC_IDP2", -1)))
        idp3 = int(round(scalars.get("A2L_APL_ACC_IDP3", -1)))

        active_rows: list[tuple[float, list[str]]] = []
        slot_labels: dict[int, str] = {}
        for i in range(cfg.MAX_OBJECTS):
            oid = int(round(objs["id"][i]))
            dx, dy = float(objs["dx"][i]), float(objs["dy"][i])
            if abs(dx) < 0.1 and abs(dy) < 0.1:
                continue
            is_p0 = (p0_id > 0 and oid == p0_id) or (p0_exist and abs(dx - p0_dist) < 2.5 and abs(dy) < 2.2)
            role = "P0" if is_p0 else ("P2/3" if (oid > 0 and oid in (idp2, idp3)) else "-")
            row_vals = [
                f"#{i+1}", role, str(oid),
                f"{dx:.2f}", f"{dy:.2f}",
                f"{objs['vx'][i]:.2f}", f"{objs['vy'][i]:.2f}",
                f"{objs['ax'][i]:.2f}", f"{objs['ay'][i]:.2f}",
                f"{objs['width'][i]:.2f}", f"{objs['hei'][i]:.2f}",
                f"{objs['heading'][i]:.2f}",
                str(int(round(objs["type"][i]))),
                str(int(round(objs["sts"][i]))),
                str(int(round(objs["lane"][i]))),
                str(int(round(objs["fusn_src"][i]))),
                str(int(round(objs["side_near"][i]))),
            ]
            active_rows.append((dx, row_vals))
            if self.selected_label_cols:
                slot_labels[i] = ", ".join(row_vals[c] for c in self.selected_label_cols)
        active_rows.sort(key=lambda it: it[0])
        return active_rows, slot_labels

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

    def _refresh_lane_table(self, scalars):
        fmt = self.data.format_value
        prefixes = list(cfg.LANE_GROUPS.values())
        for r, attr in enumerate(cfg.LANE_ATTRS):
            for c_idx, prefix in enumerate(prefixes):
                name = f"{prefix}.{attr}"
                text = fmt(name, scalars[name]) if name in scalars else "-"
                it = self.lane_table.item(r, c_idx + 1)
                if it.text() != text:
                    it.setText(text)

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
            self.cursor_line.blockSignals(True)
            self.cursor_line.setPos(t)
            self.cursor_line.blockSignals(False)

        self.lbl_time.setText(f"t = {t:.3f}s | Frame {idx} / {self.data.total_frames - 1}")

        active_rows, slot_labels = self._build_obstacle_rows_and_labels(objs, scalars)
        tab_idx = self.tabs.currentIndex()
        if tab_idx == 0:
            self._refresh_obs_table(active_rows)
        elif tab_idx == 1:
            self._refresh_lane_table(scalars)
        else:
            self._update_signal_values()

        self.scene_3d.update_scene(objs, scalars, slot_labels)
        self.frameChanged.emit(idx, t)


class Main3DWindow(QtWidgets.QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("3D Obstacle, 4-Lane & APL MF4 Analyzer")
        self.resize(1560, 900)
        self.setAcceptDrops(True)

        self.analyzer = Scene3DAnalyzerWidget(self)
        self.setCentralWidget(self.analyzer)

        if cfg.DEFAULT_MF4_PATH.exists():
            self.analyzer.load_mf4(cfg.DEFAULT_MF4_PATH)

    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event):
        for url in event.mimeData().urls():
            p = Path(url.toLocalFile())
            if p.suffix.lower() == ".mf4":
                self.analyzer.load_mf4(p)
                break


if __name__ == "__main__":
    app = QtWidgets.QApplication(sys.argv)
    win = Main3DWindow()
    win.show()
    sys.exit(app.exec())