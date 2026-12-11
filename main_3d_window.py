# main_3d_window.py
import sys
import numpy as np
from pathlib import Path
from qt_compat import QtWidgets, QtCore, pg, Signal
import config_3d as cfg
from loader_3d import MF4SceneData, MF4LoaderWorker
from renderer_3d import Scene3DWidget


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
        self.curves: dict[str, pg.PlotDataItem] = {}
        self.extra_signal_names: list[str] = []

        self.obs_cols = [
            "Slot", "Role", "ID", "DX(m)", "DY(m)", "VX(m/s)", "VY(m/s)",
            "AX", "AY", "Width", "Hei", "Heading", "Type", "Sts", "Lane", "FusnSrc", "SideNear"
        ]
        self.selected_label_cols: list[int] = [2]  # 默认在 3D 障碍物顶部显示 ID

        self._init_ui()
        self._init_timers()

    def _init_ui(self):
        root = QtWidgets.QVBoxLayout(self)
        root.setContentsMargins(6, 6, 6, 6)

        # 顶部文件加载与快速定位栏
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

        self.lbl_status = QtWidgets.QLabel("Click 'Open MF4...' or drag & drop an .mf4 file here.")
        top.addWidget(self.lbl_status, stretch=1)

        # 主分割区
        main_split = QtWidgets.QSplitter(QtCore.Qt.Orientation.Horizontal)
        root.addWidget(main_split, stretch=1)

        self.scene_3d = Scene3DWidget(self)
        main_split.addWidget(self.scene_3d)

        right_split = QtWidgets.QSplitter(QtCore.Qt.Orientation.Vertical)
        main_split.addWidget(right_split)

        self.tabs = QtWidgets.QTabWidget()
        self.tabs.currentChanged.connect(lambda _: self.seek_frame(self.current_frame))
        right_split.addWidget(self.tabs)

        # --- Tab 0: 障碍物全字段表 ---
        obs_panel = QtWidgets.QWidget()
        obs_layout = QtWidgets.QVBoxLayout(obs_panel)
        obs_layout.setContentsMargins(2, 2, 2, 2)

        self.lbl_label_hint = QtWidgets.QLabel()
        self.lbl_label_hint.setStyleSheet("color: #00e5ff; font-weight: bold;")
        obs_layout.addWidget(self.lbl_label_hint)

        self.obs_table = QtWidgets.QTableWidget(cfg.MAX_OBJECTS, len(self.obs_cols))
        self.obs_table.verticalHeader().setVisible(False)
        header = self.obs_table.horizontalHeader()
        header.setSectionResizeMode(QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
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

        # --- Tab 1: 纯车道线 4 列对比矩阵 ---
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

        # --- Tab 2: 核心观测量与 P_ 标定量 (仅显示 config_3d.EXTRA_SIGNALS) ---
        sig_panel = QtWidgets.QWidget()
        sig_layout = QtWidgets.QVBoxLayout(sig_panel)
        sig_layout.setContentsMargins(2, 2, 2, 2)

        filter_bar = QtWidgets.QHBoxLayout()
        self.search_box = QtWidgets.QLineEdit()
        self.search_box.setPlaceholderText("Quick filter EXTRA_SIGNALS (e.g. P_, Follow, Arbitrate, Dist, Trajectory)...")
        self.search_box.textChanged.connect(self._filter_sig_table)
        filter_bar.addWidget(self.search_box, stretch=1)

        btn_clear_plot = QtWidgets.QPushButton("Clear Plots")
        btn_clear_plot.setFixedWidth(82)
        btn_clear_plot.clicked.connect(self._clear_all_checked_signals)
        filter_bar.addWidget(btn_clear_plot)
        sig_layout.addLayout(filter_bar)

        self.sig_table = QtWidgets.QTableWidget(0, 3)
        self.sig_table.setHorizontalHeaderLabels(["Plot", "Core APL Signal / P_ Calibration", "Value"])
        self.sig_table.verticalHeader().setVisible(False)
        self.sig_table.horizontalHeader().setSectionResizeMode(0, QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
        self.sig_table.horizontalHeader().setSectionResizeMode(1, QtWidgets.QHeaderView.ResizeMode.Stretch)
        self.sig_table.horizontalHeader().setSectionResizeMode(2, QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
        self.sig_table.itemChanged.connect(self._on_sig_checked)
        sig_layout.addWidget(self.sig_table)
        self.tabs.addTab(sig_panel, f"APL & Calibrations ({len(cfg.EXTRA_SIGNALS)})")

        # 右下：时序波形图
        self.wave_plot = pg.PlotWidget(title="Time-Series Overview (Drag Yellow Line to Seek)")
        self.wave_plot.showGrid(x=True, y=True, alpha=0.3)
        self.wave_plot.addLegend()
        self.cursor_line = pg.InfiniteLine(pos=0.0, angle=90, movable=True, pen=pg.mkPen("#ffff00", width=2))
        self.cursor_line.sigPositionChanged.connect(self._on_cursor_dragged)
        self.wave_plot.addItem(self.cursor_line)
        right_split.addWidget(self.wave_plot)

        right_split.setSizes([520, 320])
        main_split.setSizes([820, 680])

        # 底部控制栏
        ctrl = QtWidgets.QHBoxLayout()
        root.addLayout(ctrl)

        self.btn_play = QtWidgets.QPushButton("Play")
        self.btn_play.setFixedWidth(70)
        self.btn_play.clicked.connect(self.toggle_play)
        ctrl.addWidget(self.btn_play)

        btn_prev = QtWidgets.QPushButton("< -1")
        btn_prev.setFixedWidth(48)
        btn_prev.clicked.connect(lambda: self.seek_frame(self.current_frame - 1))
        ctrl.addWidget(btn_prev)

        btn_next = QtWidgets.QPushButton("+1 >")
        btn_next.setFixedWidth(48)
        btn_next.clicked.connect(lambda: self.seek_frame(self.current_frame + 1))
        ctrl.addWidget(btn_next)

        ctrl.addWidget(QtWidgets.QLabel("FPS:"))
        self.fps_combo = QtWidgets.QComboBox()
        self.fps_combo.addItems(["10", "20", "50", "100"])
        self.fps_combo.setCurrentText("20")
        self.fps_combo.currentTextChanged.connect(self._update_fps)
        ctrl.addWidget(self.fps_combo)

        self.slider = ClickableSlider(QtCore.Qt.Orientation.Horizontal)
        self.slider.setMinimum(0)
        self.slider.setMaximum(0)
        self.slider.setEnabled(False)
        self.slider.valueChanged.connect(self._on_slider_value_changed)
        ctrl.addWidget(self.slider, stretch=1)

        self.lbl_time = QtWidgets.QLabel("t = 0.000s | Frame 0 / 0")
        self.lbl_time.setFixedWidth(220)
        ctrl.addWidget(self.lbl_time)

    def _toggle_obs_label_column(self, col_idx: int):
        if col_idx in self.selected_label_cols:
            self.selected_label_cols.remove(col_idx)
        else:
            self.selected_label_cols.append(col_idx)
        self._update_obs_headers()
        self.seek_frame(self.current_frame)

    def _update_obs_headers(self):
        labels = [
            f"[✓]{name}" if idx in self.selected_label_cols else name
            for idx, name in enumerate(self.obs_cols)
        ]
        self.obs_table.setHorizontalHeaderLabels(labels)
        chosen = ", ".join(self.obs_cols[i] for i in self.selected_label_cols) or "None (Click column header to show on 3D)"
        self.lbl_label_hint.setText(f"3D Overlay Columns (click header to toggle): [ {chosen} ]")

    def _init_timers(self):
        self.timer = QtCore.QTimer(self)
        self.timer.timeout.connect(self._step_next)
        self._update_fps(self.fps_combo.currentText())

        self.scrub_timer = QtCore.QTimer(self)
        self.scrub_timer.setSingleShot(True)
        self.scrub_timer.setInterval(16)
        self.scrub_timer.timeout.connect(self._flush_pending_seek)

    def _on_slider_value_changed(self, idx: int):
        if self._ignore_slider_change:
            return
        self._request_seek_frame(idx)

    def _request_seek_frame(self, idx: int):
        self.pending_frame = idx
        if not self.scrub_timer.isActive():
            self.scrub_timer.start()

    def _flush_pending_seek(self):
        if self.pending_frame is not None:
            target = self.pending_frame
            self.pending_frame = None
            self.seek_frame(target)

    def _update_fps(self, fps_str: str):
        self.timer.setInterval(max(1, int(1000 / int(fps_str))))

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

    def _on_loaded(self, data: MF4SceneData):
        self.btn_open.setEnabled(True)
        self.data = data

        dx_mat = data.obj_arrays.get("dx", np.zeros((1, 1)))
        dy_mat = data.obj_arrays.get("dy", np.zeros((1, 1)))
        valid_mask = (np.abs(dx_mat) > 0.1) | (np.abs(dy_mat) > 0.1)
        frames_with_obj = int(np.any(valid_mask, axis=1).sum())

        self.extra_signal_names = list(data.extra_names)
        self.tabs.setTabText(2, f"APL & Calibrations ({len(self.extra_signal_names)})")
        self.lbl_status.setText(
            f"Loaded: {data.mf4_path.name} | Frames: {data.total_frames} | "
            f"Obj Frames: {frames_with_obj} | EXTRA_SIGNALS: {len(self.extra_signal_names)}"
        )

        default_checked = {}
        self.sig_table.blockSignals(True)
        self.sig_table.setRowCount(len(self.extra_signal_names))
        for r, name in enumerate(self.extra_signal_names):
            chk = QtWidgets.QTableWidgetItem()
            chk.setFlags(QtCore.Qt.ItemFlag.ItemIsUserCheckable | QtCore.Qt.ItemFlag.ItemIsEnabled)
            chk.setCheckState(QtCore.Qt.CheckState.Checked if name in default_checked else QtCore.Qt.CheckState.Unchecked)

            n_item = QtWidgets.QTableWidgetItem(name)
            n_item.setFlags(QtCore.Qt.ItemFlag.ItemIsEnabled | QtCore.Qt.ItemFlag.ItemIsSelectable)

            v_item = QtWidgets.QTableWidgetItem("0.0000")
            v_item.setFlags(QtCore.Qt.ItemFlag.ItemIsEnabled)

            self.sig_table.setItem(r, 0, chk)
            self.sig_table.setItem(r, 1, n_item)
            self.sig_table.setItem(r, 2, v_item)
        self.sig_table.blockSignals(False)

        for c in self.curves.values():
            self.wave_plot.removeItem(c)
        self.curves.clear()
        self._sync_curves()

        self._ignore_slider_change = True
        self.slider.setMinimum(0)
        self.slider.setMaximum(max(0, data.total_frames - 1))
        self.slider.setEnabled(data.total_frames > 1)
        self._ignore_slider_change = False

        first_idx = 0
        if frames_with_obj > 0 and not np.any(valid_mask[0]):
            first_idx = int(np.argmax(np.any(valid_mask, axis=1)))
        self.seek_frame(first_idx)

    def _filter_sig_table(self, text: str):
        tokens = [tok for tok in text.strip().lower().split() if tok]
        for r in range(self.sig_table.rowCount()):
            low_name = self.sig_table.item(r, 1).text().lower()
            self.sig_table.setRowHidden(r, not all(tok in low_name for tok in tokens))

    def _clear_all_checked_signals(self):
        self.sig_table.blockSignals(True)
        for r in range(self.sig_table.rowCount()):
            if self.sig_table.item(r, 0).checkState() == QtCore.Qt.CheckState.Checked:
                self.sig_table.item(r, 0).setCheckState(QtCore.Qt.CheckState.Unchecked)
        self.sig_table.blockSignals(False)
        self._sync_curves()

    def _on_sig_checked(self, item: QtWidgets.QTableWidgetItem):
        if item.column() == 0:
            self._sync_curves()

    def _sync_curves(self):
        if not self.data:
            return
        palette = ["#00e5ff", "#ffaa00", "#ff4d4d", "#66ff66", "#cc66ff", "#ffff66", "#ff66b2", "#66d9ff"]
        checked = [
            self.sig_table.item(r, 1).text()
            for r in range(self.sig_table.rowCount())
            if self.sig_table.item(r, 0).checkState() == QtCore.Qt.CheckState.Checked
        ]
        for name in list(self.curves.keys()):
            if name not in checked:
                self.wave_plot.removeItem(self.curves.pop(name))
        for name in checked:
            if name not in self.curves:
                series = self.data.get_scalar_series(name)
                if series is not None:
                    color = palette[len(self.curves) % len(palette)]
                    self.curves[name] = self.wave_plot.plot(
                        self.data.timestamps, series, pen=pg.mkPen(color, width=1.6), name=name
                    )

    def _jump_to_first_obj_frame(self):
        if not self.data or self.data.total_frames == 0:
            return
        dx_mat = self.data.obj_arrays["dx"]
        dy_mat = self.data.obj_arrays["dy"]
        has_obj = np.any((np.abs(dx_mat) > 0.1) | (np.abs(dy_mat) > 0.1), axis=1)
        after = np.where(has_obj[self.current_frame + 1:])[0]
        if len(after) > 0:
            self.seek_frame(self.current_frame + 1 + int(after[0]))
        elif np.any(has_obj):
            self.seek_frame(int(np.argmax(has_obj)))

    def _on_failed(self, msg: str):
        self.btn_open.setEnabled(True)
        self.lbl_status.setText(f"Error: {msg}")

    def toggle_play(self):
        if not self.data or self.data.total_frames == 0:
            return
        self.is_playing = not self.is_playing
        self.btn_play.setText("Pause" if self.is_playing else "Play")
        if self.is_playing:
            self.timer.start()
        else:
            self.timer.stop()

    def _step_next(self):
        if self.data and self.data.total_frames > 0:
            self.seek_frame((self.current_frame + 1) % self.data.total_frames)

    def _on_cursor_dragged(self):
        if not self.data or self.data.total_frames == 0:
            return
        idx = int(np.searchsorted(self.data.timestamps, self.cursor_line.value()))
        self._request_seek_frame(idx)

    def _build_obstacle_rows_and_labels(
        self, objs: dict[str, np.ndarray], scalars: dict[str, float]
    ) -> tuple[list[tuple[float, list[str]]], dict[int, str]]:
        p0_exist = scalars.get("A2L_APL_ACC_targetExistP0", 0.0) > 0.5
        p0_dist = scalars.get("A2L_APL_ACC_DistTargRel", -999.0)
        idp2 = int(round(scalars.get("A2L_APL_ACC_IDP2", -1)))
        idp3 = int(round(scalars.get("A2L_APL_ACC_IDP3", -1)))

        active_rows: list[tuple[float, list[str]]] = []
        slot_labels: dict[int, str] = {}

        for i in range(cfg.MAX_OBJECTS):
            oid = int(round(objs["id"][i]))
            dx, dy = float(objs["dx"][i]), float(objs["dy"][i])
            sts = int(round(objs["sts"][i]))
            if abs(dx) < 0.1 and abs(dy) < 0.1:
                continue

            is_p0 = p0_exist and abs(dx - p0_dist) < 2.5 and abs(dy) < 2.2
            role = "P0" if is_p0 else ("P2/3" if (oid > 0 and oid in (idp2, idp3)) else "-")

            row_vals = [
                f"#{i+1}", role, str(oid),
                f"{dx:.2f}", f"{dy:.2f}",
                f"{objs['vx'][i]:.2f}", f"{objs['vy'][i]:.2f}",
                f"{objs['ax'][i]:.2f}", f"{objs['ay'][i]:.2f}",
                f"{objs['width'][i]:.2f}", f"{objs['hei'][i]:.2f}",
                f"{objs['heading'][i]:.2f}",
                str(int(round(objs["type"][i]))),
                str(sts),
                str(int(round(objs["lane"][i]))),
                str(int(round(objs["fusn_src"][i]))),
                str(int(round(objs["side_near"][i]))),
            ]
            active_rows.append((dx, row_vals))

            if self.selected_label_cols:
                slot_labels[i] = ", ".join(row_vals[c] for c in self.selected_label_cols)

        active_rows.sort(key=lambda item: item[0])
        return active_rows, slot_labels

    def _refresh_lane_table(self, scalars: dict[str, float]):
        prefixes = list(cfg.LANE_GROUPS.values())
        for r, attr in enumerate(cfg.LANE_ATTRS):
            for c_idx, prefix in enumerate(prefixes):
                sig_name = f"{prefix}.{attr}"
                val = scalars.get(sig_name, 0.0)
                text = f"{int(round(val))}" if attr in ("blsLineExist", "Colour", "LineType", "FuType") else f"{val:.4f}"
                self.lane_table.item(r, c_idx + 1).setText(text)

    def seek_frame(self, idx: int):
        if not self.data or self.data.total_frames == 0:
            return
        idx = int(np.clip(idx, 0, self.data.total_frames - 1))
        self.current_frame = idx
        t, objs, scalars = self.data.get_frame(idx)

        self._ignore_slider_change = True
        self.slider.setValue(idx)
        self._ignore_slider_change = False

        self.cursor_line.blockSignals(True)
        self.cursor_line.setPos(t)
        self.cursor_line.blockSignals(False)

        self.lbl_time.setText(f"t = {t:.3f}s | Frame {idx} / {self.data.total_frames - 1}")

        active_rows, slot_labels = self._build_obstacle_rows_and_labels(objs, scalars)

        tab_idx = self.tabs.currentIndex()
        if tab_idx == 0:
            n_active = len(active_rows)
            for r in range(cfg.MAX_OBJECTS):
                if r < n_active:
                    self.obs_table.setRowHidden(r, False)
                    vals = active_rows[r][1]
                    for c, val_str in enumerate(vals):
                        self.obs_table.item(r, c).setText(val_str)
                else:
                    self.obs_table.setRowHidden(r, True)
        elif tab_idx == 1:
            self._refresh_lane_table(scalars)
        else:
            # 仅刷新 EXTRA_SIGNALS (~29 行)，播放与拖动零延迟
            self.sig_table.blockSignals(True)
            for r, name in enumerate(self.extra_signal_names):
                if not self.sig_table.isRowHidden(r):
                    self.sig_table.item(r, 2).setText(f"{scalars[name]:.4f}")
            self.sig_table.blockSignals(False)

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