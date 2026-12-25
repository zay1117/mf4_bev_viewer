# video_3d.py —— 独立的“视频同步窗口”：把录制的 .avi 等视频和 MF4/ASC 的时间轴对齐，逐帧对照查看
#
#  时间关系： 视频时刻 = 数据时刻 − offset        （offset 单位秒）
#  APE 里 MF4 / AVI 是同一次录制、同一个零点，所以默认 offset = 0：打开就是对齐的，什么都不用设置。
#  视频会自动按文件名里的时间戳（Recorder_2026-12-16_15-03-43）在数据文件同目录里找；找到多个（多路摄像头）可在窗口里切换。
#  主窗口拖进度条 / Play / +1 / -1，视频同步；本窗口拖进度条或按 ←/→ 逐视频帧（Shift=±10 帧），数据反向跟随。
#  只有在录制确实有固定延迟时，才需要展开“高级：时间微调”调整 offset（按数据文件记住，~/.mf4_viewer_video.json）。
#  需要：pip install opencv-python
import json
import threading
from pathlib import Path

import numpy as np
from qt_compat import QtWidgets, QtCore, QtGui, Signal

try:
    import cv2
    _CV2_ERR = ""
except Exception as _e:          # noqa
    cv2 = None
    _CV2_ERR = repr(_e)

STATE_FILE = Path.home() / ".mf4_viewer_video.json"
VIDEO_EXTS = (".avi", ".mp4", ".mov", ".mkv", ".wmv", ".mpg", ".mpeg", ".h264", ".mjpg")


_TS_RE = None


def _stamp(name: str) -> str:
    """从文件名里取 14 位时间戳 YYYYMMDDhhmmss（2026-12-16_15-03-43 / 20261216_150343 都行），没有则返回空串"""
    import re
    global _TS_RE
    if _TS_RE is None:
        _TS_RE = re.compile(r"(\d{4})\D?(\d{2})\D?(\d{2})\D?(\d{2})\D?(\d{2})\D?(\d{2})")
    m = _TS_RE.search(name)
    return "".join(m.groups()) if m else ""


def find_videos_for(data_path) -> list:
    """数据文件同目录（及其一级子目录）下，和它同名或时间戳相同的视频，按“同名优先”排序"""
    dp = Path(data_path)
    stem, stamp = dp.stem.lower(), _stamp(dp.stem)
    found = []
    folders = [dp.parent] + [d for d in sorted(dp.parent.iterdir()) if d.is_dir()] if dp.parent.exists() else []
    for d in folders:
        try:
            for f in sorted(d.iterdir()):
                if f.suffix.lower() in VIDEO_EXTS and f.is_file():
                    fs = f.stem.lower()
                    score = 0 if fs == stem else (1 if stem in fs else (2 if stamp and _stamp(f.stem) == stamp else None))
                    if score is not None:
                        found.append((score, str(f)))
        except Exception:
            pass
    return [Path(p) for _, p in sorted(found)]


def _load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_state(st: dict):
    try:
        STATE_FILE.write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception:
        pass


# ----------------------------------------------------------------------------------
#  解码线程：只保留“最新一次请求”，拖得再快也不会积压；顺序读取时不 seek，跳转才 seek
# ----------------------------------------------------------------------------------
class _Decoder(QtCore.QThread):
    frame_ready = Signal(int, object)        # (帧号, QImage)

    def __init__(self, cap, parent=None):
        super().__init__(parent)
        self._cap = cap
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._want = None
        self._stop = False
        self._last = -10

    def request(self, idx: int):
        with self._cond:
            self._want = int(idx)
            self._cond.notify()

    def stop(self):
        with self._cond:
            self._stop = True
            self._cond.notify()
        self.wait(2000)

    def run(self):
        while True:
            with self._cond:
                while self._want is None and not self._stop:
                    self._cond.wait()
                if self._stop:
                    break
                idx, self._want = self._want, None
            img = self._decode(idx)
            if img is not None:
                self.frame_ready.emit(idx, img)

    def _decode(self, idx):
        cap = self._cap
        try:
            if idx != self._last + 1:
                cap.set(cv2.CAP_PROP_POS_FRAMES, idx)
            ok, frame = cap.read()
            if not ok:
                self._last = -10
                return None
            self._last = idx
            frame = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
            h, w = frame.shape[:2]
            return QtGui.QImage(frame.data, w, h, 3 * w, QtGui.QImage.Format.Format_RGB888).copy()
        except Exception:
            return None


class _FrameView(QtWidgets.QWidget):
    """按比例居中缩放显示一帧；视频范围之外时盖一层提示"""

    def __init__(self):
        super().__init__()
        self.setMinimumSize(320, 200)
        self.setSizePolicy(QtWidgets.QSizePolicy.Policy.Expanding, QtWidgets.QSizePolicy.Policy.Expanding)
        self._img = None
        self._msg = "未打开视频"
        self._dim = False

    def set_image(self, img, dim=False, msg=""):
        self._img, self._dim, self._msg = img, dim, msg
        self.update()

    def paintEvent(self, _):
        p = QtGui.QPainter(self)
        p.fillRect(self.rect(), QtGui.QColor("#000000"))
        if self._img is not None:
            s = self._img.size()
            k = min(self.width() / s.width(), self.height() / s.height())
            w, h = int(s.width() * k), int(s.height() * k)
            r = QtCore.QRect((self.width() - w) // 2, (self.height() - h) // 2, w, h)
            p.setRenderHint(QtGui.QPainter.RenderHint.SmoothPixmapTransform, True)
            p.drawImage(r, self._img)
            if self._dim:
                p.fillRect(r, QtGui.QColor(0, 0, 0, 150))
        if self._msg:
            p.setPen(QtGui.QColor("#ffcc00" if self._img is not None else "#888888"))
            f = p.font()
            f.setPointSize(14)
            p.setFont(f)
            p.drawText(self.rect(), QtCore.Qt.AlignmentFlag.AlignCenter, self._msg)
        p.end()


class VideoSyncWindow(QtWidgets.QWidget):
    seekDataTime = Signal(float)         # 在本窗口里逐帧时，请主窗口把数据跳到这个时刻

    def __init__(self, parent=None):
        super().__init__(parent, QtCore.Qt.WindowType.Window)
        self.setWindowTitle("Video Sync  (视频同步)")
        self.resize(900, 640)
        self._cap = None
        self._dec = None
        self._path = None
        self._fps = 25.0
        self._n = 0
        self._cur = 0                    # 当前显示的视频帧号
        self._offset = 0.0
        self._data_t = 0.0
        self._data_t0 = 0.0
        self._data_key = ""
        self._cands = []
        self._follow = True
        self._busy_echo = False
        self._state = _load_state()
        self._build_ui()
        self.setFocusPolicy(QtCore.Qt.FocusPolicy.StrongFocus)

    # ---------------------------------------------------------------- UI
    def _build_ui(self):
        lay = QtWidgets.QVBoxLayout(self)
        top = QtWidgets.QHBoxLayout()
        self.btn_open = QtWidgets.QPushButton("Open video…")
        self.btn_open.clicked.connect(self.choose_video)
        self.lbl_file = QtWidgets.QLabel("（未打开）")
        self.lbl_file.setStyleSheet("color:#9aa;")
        top.addWidget(self.btn_open)
        self.cmb_video = QtWidgets.QComboBox()
        self.cmb_video.setToolTip("同一次录制找到多个视频（多路摄像头）时在这里切换")
        self.cmb_video.activated.connect(self._on_pick_video)
        self.cmb_video.setVisible(False)
        top.addWidget(self.cmb_video)
        top.addWidget(self.lbl_file, 1)
        lay.addLayout(top)

        self.view = _FrameView()
        lay.addWidget(self.view, 1)

        self.lbl_info = QtWidgets.QLabel("")
        self.lbl_info.setStyleSheet("font-family:Consolas,monospace;")
        lay.addWidget(self.lbl_info)

        self.slider = QtWidgets.QSlider(QtCore.Qt.Orientation.Horizontal)
        
        self.slider.sliderMoved.connect(self._on_slider_moved)
        lay.addWidget(self.slider)

        row = QtWidgets.QHBoxLayout()
        for text, d_frames, tip in (("◀◀ −1s", "-1s", ""), ("◀ −1帧", -1, "快捷键 ←"),
                                    ("+1帧 ▶", 1, "快捷键 →"), ("+1s ▶▶", "+1s", "")):
            b = QtWidgets.QPushButton(text)
            b.setToolTip(tip)
            b.clicked.connect(lambda _=False, d=d_frames: self.step(d))
            row.addWidget(b)
        row.addStretch(1)
        self.chk_follow = QtWidgets.QCheckBox("跟随数据 (Follow)")
        self.chk_follow.setChecked(True)
        self.chk_follow.toggled.connect(self._on_follow_toggled)
        row.addWidget(self.chk_follow)
        lay.addLayout(row)

        box = QtWidgets.QGroupBox("高级：时间微调（一般不用——MF4 和视频是同一次录制，默认已对齐）")
        box.setCheckable(True)
        box.setChecked(False)
        self.box_adv = box
        inner = QtWidgets.QWidget()
        g = QtWidgets.QGridLayout(inner)
        g.setContentsMargins(0, 0, 0, 0)
        bl = QtWidgets.QVBoxLayout(box)
        bl.addWidget(inner)
        inner.setVisible(False)
        box.toggled.connect(inner.setVisible)
        g.addWidget(QtWidgets.QLabel("offset (s):"), 0, 0)
        self.spin = QtWidgets.QDoubleSpinBox()
        self.spin.setRange(-100000, 100000)
        self.spin.setDecimals(3)
        self.spin.setSingleStep(0.01)
        self.spin.setMinimumWidth(110)
        self.spin.valueChanged.connect(self._on_offset_changed)
        g.addWidget(self.spin, 0, 1)
        col = 2
        for text, d in (("−1帧", "-f"), ("+1帧", "+f"), ("−0.1s", -0.1), ("+0.1s", 0.1)):
            b = QtWidgets.QPushButton(text)
            b.setToolTip("微调 offset：视频相对数据提前 / 滞后" if d in ("-f", "+f") else "")
            b.clicked.connect(lambda _=False, d=d: self._nudge(d))
            g.addWidget(b, 0, col)
            col += 1
        self.btn_sync = QtWidgets.QPushButton("🎯 对齐：当前数据时刻 = 当前视频帧")
        self.btn_sync.setStyleSheet("font-weight:bold;")
        self.btn_sync.clicked.connect(self.sync_here)
        g.addWidget(self.btn_sync, 1, 0, 1, 3)
        b0 = QtWidgets.QPushButton("offset 归零（同一零点）")
        b0.clicked.connect(self.reset_offset)
        g.addWidget(b0, 1, 3, 1, 2)
        self.lbl_hint = QtWidgets.QLabel(
            "只有录制确实存在固定延迟时才需要：展开本面板后，拖视频进度条会变成“自由查看”（数据不动），"
            "找到标志性事件 → 在主窗口把数据拖到同一事件 → 点“🎯 对齐”。")
        self.lbl_hint.setStyleSheet("color:#9aa; font-size:11px;")
        self.lbl_hint.setWordWrap(True)
        g.addWidget(self.lbl_hint, 2, 0, 1, 6)
        lay.addWidget(box)

        if cv2 is None:
            self.view.set_image(None, msg="未安装 OpenCV\n在终端运行：pip install opencv-python")
            self.btn_open.setEnabled(False)

    # ---------------------------------------------------------------- 与主窗口的接口
    def set_context(self, data_path, data_t0: float = 0.0):
        """主窗口加载（或换了）数据文件时调用。这个数据文件上次选过视频的话自动恢复（offset 默认 0，录制时是同一个零点）；
        否则等用户自己点 Open video 选择。"""
        self._data_key = str(data_path)
        self._data_t0 = float(data_t0)
        self._state = _load_state()                 # 其他地方（如“导出片段”）可能刚登记过新记录
        rec = self._state.get(self._data_key)
        self._cands = find_videos_for(data_path)
        self._fill_cands()
        if rec and Path(rec.get("video", "")).exists() and cv2 is not None:
            self.open_video(Path(rec["video"]), offset=float(rec.get("offset", 0.0)), save=False)
        else:
            self._set_offset(0.0, save=False)
            if self._cap is not None and self._follow:
                self._show_video_time(self._data_t - self._offset)

    def export_info(self):
        """给“导出片段”用：当前打开的视频（没有则 None）"""
        if self._cap is None or self._path is None:
            return None
        return {"path": str(self._path), "fps": self._fps, "offset": self._offset}

    def _fill_cands(self):
        self.cmb_video.blockSignals(True)
        self.cmb_video.clear()
        for c in self._cands:
            self.cmb_video.addItem(c.name, str(c))
        self.cmb_video.setVisible(len(self._cands) > 1)
        self.cmb_video.blockSignals(False)

    def _on_pick_video(self, i):
        if 0 <= i < len(self._cands):
            self.open_video(self._cands[i], offset=0.0, save=True)

    def on_data_time(self, t: float):
        """主窗口数据帧变化（拖动 / 播放 / ±1）时调用"""
        self._data_t = float(t)
        if self._busy_echo:
            self._refresh_info()
            return
        if self._cap is not None and self._follow:
            self._show_video_time(t - self._offset)
        self._refresh_info()

    # ---------------------------------------------------------------- 打开视频
    def choose_video(self):
        """弹出选择框：默认定位到数据文件所在目录，并预选文件名/时间戳最匹配的视频；选中后 offset=0（同一零点）直接跟随"""
        start = ""
        rec = self._state.get(self._data_key)
        if rec and Path(rec.get("video", "")).exists():
            start = rec["video"]
        elif self._cands:
            start = str(self._cands[0])
        elif self._data_key:
            start = str(Path(self._data_key).parent)
        fn, _ = QtWidgets.QFileDialog.getOpenFileName(
            self, "选择与当前数据对应的视频（APE 同时录制，时间零点一致）", start,
            "Video (*.avi *.mp4 *.mov *.mkv *.wmv *.mpg *.mpeg);;All files (*.*)")
        if fn:
            self.open_video(Path(fn), offset=0.0, save=True)

    def open_video(self, path: Path, offset=None, save=True):
        if cv2 is None:
            return
        self._close_video()
        cap = cv2.VideoCapture(str(path))
        if not cap.isOpened():
            QtWidgets.QMessageBox.warning(self, "打开失败", f"无法打开视频：{path}\n（编码不被 OpenCV 支持时，可用 ffmpeg 转成 mp4/H.264）")
            return
        fps = cap.get(cv2.CAP_PROP_FPS)
        self._fps = fps if fps and 1.0 < fps < 500 else 25.0
        n = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        if n <= 0:                                  # 少数 AVI 读不到总帧数：手动数一遍
            n = 0
            while cap.grab():
                n += 1
            cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
        self._n = n
        self._cap, self._path = cap, Path(path)
        self._w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
        self._h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
        self._dec = _Decoder(cap, self)
        self._dec.frame_ready.connect(self._on_frame)
        self._dec.start()
        self.slider.setRange(0, max(0, n - 1))
        self.lbl_file.setText(f"{path.name}   {self._w}x{self._h}  {self._fps:.2f} fps  {n} 帧  ({n / self._fps:.1f} s)")
        self.lbl_file.setToolTip(str(path))
        self._set_offset(0.0 if offset is None else offset, save=save)
        self.setWindowTitle(f"Video Sync — {path.name}")
        self._follow = True
        self.chk_follow.blockSignals(True)
        self.chk_follow.setChecked(True)
        self.chk_follow.blockSignals(False)
        self._show_video_time(self._data_t - self._offset)

    def _close_video(self):
        if self._dec is not None:
            self._dec.stop()
            self._dec = None
        if self._cap is not None:
            self._cap.release()
            self._cap = None

    def closeEvent(self, e):
        self._close_video()
        super().closeEvent(e)

    # ---------------------------------------------------------------- 显示
    def _video_idx_of(self, vt: float) -> int:
        return int(round(vt * self._fps))

    def _show_video_time(self, vt: float):
        raw = self._video_idx_of(vt)
        self._request(min(max(raw, 0), max(self._n - 1, 0)), outside=(raw < 0 or raw > self._n - 1))

    def _request(self, idx: int, outside=False):
        self._cur = idx
        self._outside = outside
        if self._dec is not None:
            self._dec.request(idx)
        self.slider.blockSignals(True)
        self.slider.setValue(idx)
        self.slider.blockSignals(False)
        self._refresh_info()

    def _on_frame(self, idx, img):
        if idx != self._cur:
            return                                  # 已经过期的帧
        self.view.set_image(img, dim=getattr(self, "_outside", False),
                            msg="（超出视频范围）" if getattr(self, "_outside", False) else "")

    def _refresh_info(self):
        if self._cap is None:
            self.lbl_info.setText(f"数据 t = {self._data_t:.3f} s")
            return
        vt = self._cur / self._fps
        self.lbl_info.setText(
            f"数据 t = {self._data_t:9.3f} s │ 视频 t = {vt:8.3f} s  (帧 {self._cur}/{self._n - 1}) │ "
            f"offset = {self._offset:+.3f} s │ 跟随: {'开' if self._follow else '关（自由查看）'}")

    # ---------------------------------------------------------------- 操作
    def _on_slider_moved(self, idx):
        """默认：像播放器一样拖，数据跟着走。展开“高级”面板后：自由查看，暂停跟随（用于找事件做手动对齐）"""
        if not self.box_adv.isChecked():
            self._request(int(idx))
            self._busy_echo = True
            try:
                self.seekDataTime.emit(int(idx) / self._fps + self._offset)
            finally:
                self._busy_echo = False
            return
        if self._follow:
            self._follow = False
            self.chk_follow.blockSignals(True)
            self.chk_follow.setChecked(False)
            self.chk_follow.blockSignals(False)
        self._request(int(idx))

    def _on_follow_toggled(self, on):
        self._follow = bool(on)
        if on and self._cap is not None:
            self._show_video_time(self._data_t - self._offset)
        self._refresh_info()

    def step(self, d):
        if self._cap is None:
            return
        n = {"-1s": -int(round(self._fps)), "+1s": int(round(self._fps))}.get(d, d)
        idx = min(max(self._cur + n, 0), self._n - 1)
        self._request(idx)
        if self._follow:                            # 数据跟着视频走（吸附到最近的数据帧）
            self._busy_echo = True
            try:
                self.seekDataTime.emit(idx / self._fps + self._offset)
            finally:
                self._busy_echo = False

    def sync_here(self):
        if self._cap is None:
            return
        self._set_offset(self._data_t - self._cur / self._fps)
        self._follow = True
        self.chk_follow.blockSignals(True)
        self.chk_follow.setChecked(True)
        self.chk_follow.blockSignals(False)
        self._show_video_time(self._data_t - self._offset)

    def reset_offset(self):
        self._set_offset(0.0)
        if self._follow:
            self._show_video_time(self._data_t - self._offset)

    def _nudge(self, d):
        step = (1.0 / self._fps) if d in ("-f", "+f") else abs(d)
        sign = -1 if (d == "-f" or (not isinstance(d, str) and d < 0)) else 1
        self._set_offset(self._offset + sign * step)
        if self._follow:
            self._show_video_time(self._data_t - self._offset)

    def _on_offset_changed(self, v):
        self._offset = float(v)
        self._save_record()
        if self._follow and self._cap is not None:
            self._show_video_time(self._data_t - self._offset)
        self._refresh_info()

    def _set_offset(self, v, save=True):
        self.spin.blockSignals(True)
        self.spin.setValue(float(v))
        self.spin.blockSignals(False)
        self._offset = float(v)
        if save:
            self._save_record()
        self._refresh_info()

    def _save_record(self):
        if self._data_key and self._path is not None:
            self._state = _load_state()
            self._state[self._data_key] = {"video": str(self._path), "offset": self._offset}
            _save_state(self._state)

    def keyPressEvent(self, e):
        k = e.key()
        mult = 10 if (e.modifiers() & QtCore.Qt.KeyboardModifier.ShiftModifier) else 1
        if k == QtCore.Qt.Key.Key_Left:
            self.step(-mult)
        elif k == QtCore.Qt.Key.Key_Right:
            self.step(mult)
        else:
            super().keyPressEvent(e)
    
    # ===== 按 MF4 逐帧时间对齐 =====
    def set_data(self, data):
        # 导出的片段（文件名带 _cut_）用导出时记录的 offset
        self._vt = None if "_cut_" in data.mf4_path.name else data.video_t
        self._abs = data.abs_str

    def _t_of(self, idx):
        vt = getattr(self, "_vt", None)
        if vt is not None and len(vt) == self._n:
            return float(vt[idx]) + self._offset
        return idx / self._fps + self._offset

    def _show_video_time(self, x):          # x = 数据时刻 - offset
        vt = getattr(self, "_vt", None)
        if vt is not None and len(vt) == self._n:
            i = min(int(np.searchsorted(vt, x)), self._n - 1)
            if i > 0 and x - vt[i - 1] <= vt[i] - x:
                i -= 1
            outside = bool(x < vt[0] - 0.05 or x > vt[-1] + 0.05)
        else:
            raw = int(round(x * self._fps))
            i = min(max(raw, 0), max(self._n - 1, 0))
            outside = raw != i
        self._request(i, outside=outside)

    def _emit_frame(self, idx):
        self._busy_echo = True
        try:
            self.seekDataTime.emit(self._t_of(idx))
        finally:
            self._busy_echo = False

    def _on_slider_moved(self, idx):
        if self.box_adv.isChecked():
            self.chk_follow.setChecked(False)
            self._request(int(idx))
        else:
            self._request(int(idx))
            self._emit_frame(int(idx))

    def step(self, d):
        if self._cap is None:
            return
        n = {"-1s": -int(round(self._fps)), "+1s": int(round(self._fps))}.get(d, d)
        idx = min(max(self._cur + n, 0), self._n - 1)
        self._request(idx)
        if self._follow:
            self._emit_frame(idx)

    def sync_here(self):
        if self._cap is None:
            return
        self._set_offset(self._data_t - (self._t_of(self._cur) - self._offset))
        self.chk_follow.setChecked(True)
        self._show_video_time(self._data_t - self._offset)

    def _refresh_info(self):
        ab = getattr(self, "_abs", lambda t: "")(self._data_t)
        text = f"{ab} │ 数据 t = {self._data_t:.3f} s"
        if self._cap is not None:
            text += (f"\n视频帧 {self._cur}/{self._n - 1} │ 帧时刻 {self._t_of(self._cur):.3f} s │ "
                     f"offset {self._offset:+.3f} s │ 跟随: {'开' if self._follow else '关'}")
        self.lbl_info.setText(text)

    def export_info(self):
        if self._cap is None or self._path is None:
            return None
        return {"path": str(self._path), "fps": self._fps, "offset": self._offset,
                "ft": np.array([self._t_of(i) for i in range(self._n)])}