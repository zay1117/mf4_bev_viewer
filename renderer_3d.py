# renderer_3d.py
import numpy as np
from qt_compat import QtWidgets, QtGui, QtCore, pg, gl, Signal
import config_3d as cfg

BOX_FACES = np.array([
    [0, 1, 2], [0, 2, 3],
    [4, 5, 6], [4, 6, 7],
    [0, 1, 5], [0, 5, 4],
    [2, 3, 7], [2, 7, 6],
    [1, 2, 6], [1, 6, 5],
    [3, 0, 4], [3, 4, 7],
], dtype=np.uint32)

BOX_EDGES = np.array([
    [0, 1], [1, 2], [2, 3], [3, 0],
    [4, 5], [5, 6], [6, 7], [7, 4],
    [0, 4], [1, 5], [2, 6], [3, 7],
], dtype=np.uint32)

_CORNERS = np.array([
    [1, 1, 0], [1, -1, 0], [-1, -1, 0], [-1, 1, 0],
    [1, 1, 1], [1, -1, 1], [-1, -1, 1], [-1, 1, 1],
], dtype=np.float32)

# 类别 0=普通 1=P0 2=P2/P3
# 类别 3 = 点目标（w=l≈0.5, h≈0）：灰青色
FACE_RGBA = np.array([[1.0, 0.85, 0.15, 0.42], [1.0, 0.2, 0.2, 0.6], [1.0, 0.55, 0.0, 0.5], [0.45, 0.75, 0.85, 0.55]], dtype=np.float32)
EDGE_RGBA = np.array([[1.0, 0.92, 0.25, 1.0], [1.0, 0.35, 0.35, 1.0], [1.0, 0.65, 0.1, 1.0], [0.55, 0.85, 0.95, 1.0]], dtype=np.float32)
TXT_RGBA = [(240, 248, 255, 255), (255, 110, 110, 255), (255, 190, 90, 255), (150, 200, 215, 255)]
YELLOW_LINE = (1.0, 0.82, 0.1, 0.95)


def build_boxes(cx, cy, length, width, height, yaw) -> np.ndarray:
    """向量化：一次生成 N 个长方体的 8 个顶点 -> (N, 8, 3)。(cx, cy) 是长方体底面中心。"""
    cx, cy, length, width, height, yaw = (np.asarray(a, dtype=np.float32) for a in (cx, cy, length, width, height, yaw))
    n = len(cx)
    pts = np.empty((n, 8, 3), dtype=np.float32)
    px = _CORNERS[None, :, 0] * (length / 2.0)[:, None]
    py = _CORNERS[None, :, 1] * (width / 2.0)[:, None]
    pts[..., 2] = _CORNERS[None, :, 2] * height[:, None]
    c, s = np.cos(yaw)[:, None], np.sin(yaw)[:, None]
    pts[..., 0] = px * c - py * s + cx[:, None]
    pts[..., 1] = px * s + py * c + cy[:, None]
    return pts


def poly_points(row, item_spec):
    """row = [range, c0, c1, c2, c3, colour]（c* 已经乘过左右符号，直接就是 GL 的 y）。
    返回 (pts(N,3) float32, color) 或 (None, None)。x 取 0 ~ range，和 gfx 的 MAX_DISTANCE 一致。"""
    rng = float(row[0])
    if not np.isfinite(rng) or rng <= 1.0:
        return None, None
    rng = min(rng, cfg.POLY_MAX_RANGE)
    x = np.linspace(0.0, rng, cfg.POLY_POINTS, dtype=np.float64)
    y = row[1] + row[2] * x + row[3] * x ** 2 + row[4] * x ** 3
    bad = np.flatnonzero(~np.isfinite(y) | (np.abs(y) > cfg.POLY_MAX_ABS_Y))
    if bad.size:                       # 三次项外推发散：在发散处截断
        cut = int(bad[0])
        if cut < 2:
            return None, None
        x, y = x[:cut], y[:cut]
    z = float(item_spec.get("z", 0.02))
    pts = np.column_stack([x, y, np.full_like(x, z)]).astype(np.float32)
    col = YELLOW_LINE if int(round(float(row[5]))) == 2 else tuple(item_spec.get("color", (1, 1, 1, 1)))
    return pts, col


class Scene3DWidget(QtWidgets.QWidget):
    MAX_LABELS = 16  # 3D 文字最耗性能，只给最近的 N 个目标画标签
    videoRequested = Signal()       # 点“视频”按钮：请主窗口打开 / 唤起视频同步窗口
    viewOptionsChanged = Signal()   # 切换数据源 / 图层 / 速度箭头后，请主窗口重画当前帧

    def __init__(self, parent=None):
        super().__init__(parent)
        self._vis: dict[int, bool] = {}
        self._poly_cache: dict[tuple, tuple] = {}
        self._last_info = ""
        self._lbl_used = 0
        self.show_labels = True
        self.show_points = bool(cfg.POINT_OBJ_DEFAULT_SHOW)
        self.obj_source = "fusion"       # 只使用 gfx 的 FusionObj
        self.has_fusion = False
        self.layer_on = {k: bool(v.get("default", True)) for k, v in cfg.POLY_LAYERS.items()}
        self._layer_actions: dict[str, QtGui.QAction] = {}
        self.show_ruler = True
        self.show_hover = True
        self._hover_objs = None      # 当前帧障碍物（用于悬停吸附）

        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)

        bar = QtWidgets.QHBoxLayout()
        layout.addLayout(bar)
        self.lbl_3d_info = QtWidgets.QLabel("<b>3D Scene | Objects: 0 | Lines: None</b>")
        bar.addWidget(self.lbl_3d_info)
        bar.addStretch(1)

        self.btn_layers = QtWidgets.QToolButton()
        self.btn_layers.setText("Layers")
        self.btn_layers.setPopupMode(QtWidgets.QToolButton.ToolButtonPopupMode.InstantPopup)
        self.btn_layers.setMenu(self._build_layer_menu())
        bar.addWidget(self.btn_layers)

        self.btn_video = QtWidgets.QPushButton("🎞 视频")
        self.btn_video.setToolTip("打开独立的视频窗口，把录制的 .avi 和当前数据按时间对齐，逐帧对照")
        self.btn_video.clicked.connect(self.videoRequested.emit)
        bar.addWidget(self.btn_video)

        for text, fn in (("3D 追尾视角", self.set_chase_view),
                         ("2D 俯视视角", self.set_top_view),
                         ("侧向剖面视角", self.set_side_view)):
            b = QtWidgets.QPushButton(text)
            b.clicked.connect(fn)
            bar.addWidget(b)

        self.gl_view = gl.GLViewWidget()
        self.gl_view.setBackgroundColor("#0e1117")
        layout.addWidget(self.gl_view, stretch=1)

        self._init_grid_and_ego()
        self._init_ruler()
        self._init_hover()
        self._init_polys()
        self._init_obstacle_pool()
        self.set_chase_view()

    # ---------- 菜单 / 选项 ----------
    def _build_layer_menu(self) -> QtWidgets.QMenu:
        menu = QtWidgets.QMenu(self)
        for key, spec in cfg.POLY_LAYERS.items():
            act = QtGui.QAction(spec["title"], menu)
            act.setCheckable(True)
            act.setChecked(self.layer_on[key])
            act.toggled.connect(lambda on, k=key: self._on_layer_toggled(k, on))
            menu.addAction(act)
            self._layer_actions[key] = act
        menu.addSeparator()
        self.act_pts = QtGui.QAction("Point targets (w=l=0.5, h=0)", menu)
        self.act_pts.setCheckable(True)
        self.act_pts.setChecked(self.show_points)
        self.act_pts.toggled.connect(self._on_pts_toggled)
        menu.addAction(self.act_pts)
        menu.addSeparator()
        self.act_ruler = QtGui.QAction("距离标尺 (纵向/横向刻度)", menu)
        self.act_ruler.setCheckable(True)
        self.act_ruler.setChecked(True)
        self.act_ruler.toggled.connect(self._on_ruler_toggled)
        menu.addAction(self.act_ruler)
        self.act_hover = QtGui.QAction("悬停测距 (鼠标指到哪量到哪)", menu)
        self.act_hover.setCheckable(True)
        self.act_hover.setChecked(True)
        self.act_hover.toggled.connect(self._on_hover_toggled)
        menu.addAction(self.act_hover)
        return menu

    def _on_ruler_toggled(self, on: bool):
        self.show_ruler = bool(on)
        for it in self._ruler_items:
            it.setVisible(self.show_ruler)
        self._cam_key = None

    def _on_hover_toggled(self, on: bool):
        self.show_hover = bool(on)
        if not on:
            self._hide_hover()

    def _on_pts_toggled(self, on: bool):
        self.show_points = bool(on)
        self.viewOptionsChanged.emit()

    def _on_layer_toggled(self, key: str, on: bool):
        self.layer_on[key] = bool(on)
        self.viewOptionsChanged.emit()

    def configure_for_data(self, data):
        """加载新文件后调用：根据文件里实际有哪些信号，设置数据源和图层默认值。"""
        self.has_fusion = bool(data.fobj_arrays)
        self.obj_source = "fusion"

        for key, spec in cfg.POLY_LAYERS.items():
            has = key in data.poly_arrays
            on = bool(spec.get("default", True))
            dep = spec.get("enable_if_missing")
            if dep and dep not in data.poly_arrays:
                on = True
            on = on and has
            act = self._layer_actions[key]
            act.blockSignals(True)
            act.setEnabled(has)
            act.setChecked(on)
            act.blockSignals(False)
            self.layer_on[key] = on
        self._poly_cache.clear()

    # ---------- 工具 ----------
    def _set_visible(self, item, flag: bool):
        key = id(item)
        if self._vis.get(key) != flag:
            self._vis[key] = flag
            item.setVisible(flag)

    def set_labels_enabled(self, flag: bool):
        self.show_labels = flag
        if not flag:
            for lbl in self.obj_labels:
                self._set_visible(lbl, False)
            self._lbl_used = 0

    # ---------- 视角 ----------
    def set_chase_view(self):
        self.gl_view.opts["center"] = pg.Vector(30.0, 0.0, 0.0)
        self.gl_view.setCameraPosition(distance=45, elevation=22, azimuth=180)

    def set_top_view(self):
        self.gl_view.opts["center"] = pg.Vector(45.0, 0.0, 0.0)
        self.gl_view.setCameraPosition(distance=110, elevation=89, azimuth=180)

    def set_side_view(self):
        self.gl_view.opts["center"] = pg.Vector(35.0, 0.0, 1.5)
        self.gl_view.setCameraPosition(distance=55, elevation=8, azimuth=-90)

    # ---------- 初始化静态元素 ----------
    def _init_grid_and_ego(self):
        grid = gl.GLGridItem()
        grid.setSize(x=240, y=60, z=0)
        grid.setSpacing(x=5, y=5, z=1)
        grid.translate(90, 0, -0.02)
        grid.setColor((255, 255, 255, 40))
        self.gl_view.addItem(grid)

        axis = gl.GLAxisItem()
        axis.setSize(x=6, y=6, z=3)
        self.gl_view.addItem(axis)

        # gfx 的自车框：车头在原点，向后延伸 Length
        eb = cfg.EGO_BOX
        ego = build_boxes([-eb["length"] / 2.0], [0.0], [eb["length"]], [eb["width"]], [eb["height"]], [0.0])[0]
        ego_mesh = gl.GLMeshItem(
            vertexes=ego, faces=BOX_FACES, color=(0.0, 0.9, 1.0, 0.45),
            smooth=False, drawEdges=True, edgeColor=(0.0, 0.95, 1.0, 1.0),
            glOptions="translucent",
        )
        self.gl_view.addItem(ego_mesh)

    # ---------- 距离标尺 ----------
    RULER_Y = 12          # 标尺横向半宽 (m)
    RULER_X_MAX = 200     # 纵向最远刻度 (m)

    def _init_ruler(self):
        """地面距离标尺：每 10 m 一条横线（50 m 加亮），自车前沿(x=0)处横向刻度每 1 m 一格、5 m 加长；
        两侧边线上标出纵向距离文字，x=0 线上标出左/右横向距离文字。"""
        Y = self.RULER_Y
        pts, cols = [], []

        def seg(a, b, c):
            pts.extend([a, b])
            cols.extend([c, c])

        for x in range(10, self.RULER_X_MAX + 1, 10):
            major = (x % 50 == 0)
            seg((x, -Y, 0.02), (x, Y, 0.02), (0.55, 0.85, 1.0, 0.75 if major else 0.38))
            for sgn in (-1, 1):                       # 两侧边线上的短刻度
                seg((x, sgn * Y, 0.02), (x, sgn * (Y - 0.8), 0.02), (0.55, 0.85, 1.0, 0.8))
        for sgn in (-1, 1):                           # 两侧边线
            seg((0, sgn * Y, 0.02), (self.RULER_X_MAX, sgn * Y, 0.02), (0.55, 0.85, 1.0, 0.30))
        seg((0, -Y, 0.02), (0, Y, 0.02), (1.0, 0.85, 0.2, 0.9))   # 自车前沿横向基线
        for y in range(-Y, Y + 1):
            if y == 0:
                continue
            L = 1.2 if y % 5 == 0 else 0.55
            seg((0, y, 0.02), (L, y, 0.02), (1.0, 0.85, 0.2, 0.9))
        for x in range(5, 101, 5):                    # 车道中心线(y=0)上的纵向小刻度
            seg((x, -0.35, 0.02), (x, 0.35, 0.02), (1.0, 1.0, 1.0, 0.55))

        self._ruler_items = []
        lines = gl.GLLinePlotItem(pos=np.array(pts, dtype=np.float32), color=np.array(cols, dtype=np.float32),
                                  width=1.0, antialias=True, mode="lines")
        self.gl_view.addItem(lines)
        self._ruler_items.append(lines)

        # 文字用“投影到屏幕的 QLabel”而不是 GLTextItem：不依赖显卡驱动对 GL 文字的支持，
        # 也不会被 3D 物体挡住，任何视角下字号固定、清晰。
        self._ruler_labels = []     # [(QLabel, (x, y, z))]

        def txt(pos, text, color):
            lb = QtWidgets.QLabel(text, self.gl_view)
            lb.setAttribute(QtCore.Qt.WidgetAttribute.WA_TransparentForMouseEvents)
            lb.setStyleSheet(
                f"color: rgb({color[0]},{color[1]},{color[2]}); background-color: rgba(14,17,23,150);"
                "font-family: Consolas, 'Courier New', monospace; font-size: 12px; font-weight: bold; padding: 0px 3px;")
            lb.adjustSize()
            lb.hide()
            self._ruler_labels.append((lb, pos))

        xs = [10, 20, 30, 40, 50, 60, 80, 100, 150, 200]
        for x in xs:
            for sgn in (-1, 1):
                txt((float(x), sgn * (Y + 1.2), 0.05), f"{x} m", (170, 225, 255))
        for y in (5, 10):
            txt((-1.6, float(y), 0.05), f"L{y}", (255, 215, 80))
            txt((-1.6, float(-y), 0.05), f"R{y}", (255, 215, 80))
        self._cam_key = None
        self._label_timer = QtCore.QTimer(self)
        self._label_timer.timeout.connect(self._relayout_ruler_labels)
        self._label_timer.start(40)

    def _project(self, x, y, z):
        v = self.gl_view
        w, h = max(1, v.width()), max(1, v.height())
        full = (0, 0, w, h)
        m = v.projectionMatrix(full, full) * v.viewMatrix()
        r = m.map(QtGui.QVector4D(float(x), float(y), float(z), 1.0))
        if r.w() <= 1e-9:
            return None
        nx, ny = r.x() / r.w(), r.y() / r.w()
        if abs(nx) > 1.0 or abs(ny) > 1.0:
            return None
        return (nx + 1.0) * 0.5 * w, (1.0 - ny) * 0.5 * h

    def _relayout_ruler_labels(self):
        v = self.gl_view
        o = v.opts
        key = (round(o["distance"], 3), round(o["elevation"], 3), round(o["azimuth"], 3),
               round(o["center"].x(), 3), round(o["center"].y(), 3), round(o["center"].z(), 3),
               v.width(), v.height(), self.show_ruler, v.isVisible())
        if key == self._cam_key:
            return
        self._cam_key = key
        for lb, pos in self._ruler_labels:
            sp = self._project(*pos) if (self.show_ruler and v.isVisible()) else None
            if sp is None:
                lb.hide()
                continue
            lb.move(int(sp[0] - lb.width() / 2), int(sp[1] - lb.height() / 2))
            lb.show()

    # ---------- 悬停测距 ----------
    def _init_hover(self):
        self.hover_lines = gl.GLLinePlotItem(
            pos=np.zeros((4, 3), dtype=np.float32), color=(1, 1, 1, 1), width=3.0, antialias=True, mode="lines")
        self.hover_pt = gl.GLScatterPlotItem(pos=np.zeros((1, 3), dtype=np.float32), size=14,
                                             color=(1.0, 0.25, 0.25, 1.0), pxMode=True)
        for it in (self.hover_lines, self.hover_pt):
            it.setVisible(False)
            self.gl_view.addItem(it)
        self.hover_lbl = QtWidgets.QLabel(self.gl_view)
        self.hover_lbl.setAttribute(QtCore.Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.hover_lbl.setTextFormat(QtCore.Qt.TextFormat.RichText)
        self.hover_lbl.setStyleSheet(
            "background-color: rgba(14,17,23,235); border: 1px solid #00e5ff; border-radius: 5px;"
            "padding: 5px 9px; color: #e8e8e8; font-family: Consolas, 'Courier New', monospace; font-size: 13px;")
        self.hover_lbl.hide()
        self.gl_view.setMouseTracking(True)
        self.gl_view.installEventFilter(self)

    def _hide_hover(self):
        self.hover_lines.setVisible(False)
        self.hover_pt.setVisible(False)
        self.hover_lbl.hide()

    def eventFilter(self, obj, ev):
        if obj is self.gl_view:
            et = ev.type()
            if et == QtCore.QEvent.Type.MouseMove and self.show_hover:
                if ev.buttons() == QtCore.Qt.MouseButton.NoButton:
                    pos = ev.position()
                    self._on_hover(pos.x(), pos.y())
                else:
                    self._hide_hover()      # 正在拖动旋转/平移视角时不显示
            elif et in (QtCore.QEvent.Type.Leave, QtCore.QEvent.Type.MouseButtonPress, QtCore.QEvent.Type.Wheel):
                self._hide_hover()
        return super().eventFilter(obj, ev)

    def _ground_point(self, px: float, py: float):
        """屏幕坐标 -> 与地面 z=0 的交点 (x, y)。"""
        v = self.gl_view
        w, h = max(1, v.width()), max(1, v.height())
        full = (0, 0, w, h)
        m = v.projectionMatrix(full, full) * v.viewMatrix()   # 新旧版 pyqtgraph 都接受这两个位置参数
        inv, ok = m.inverted()
        if not ok:
            return None
        pts = []
        for z in (-1.0, 1.0):
            r = inv.map(QtGui.QVector4D(2.0 * px / w - 1.0, 1.0 - 2.0 * py / h, z, 1.0))
            if abs(r.w()) < 1e-12:
                return None
            pts.append(np.array([r.x(), r.y(), r.z()]) / r.w())
        a, b = pts
        d = b - a
        if abs(d[2]) < 1e-9:
            return None
        t = -a[2] / d[2]
        if t < 0:
            return None
        p = a + t * d
        if not (-30 <= p[0] <= 320 and abs(p[1]) <= 70):
            return None
        return float(p[0]), float(p[1])

    def _on_hover(self, px: float, py: float):
        g = self._ground_point(px, py)
        if g is None:
            self._hide_hover()
            return
        x, y = g
        snap_txt = ""
        o = self._hover_objs
        if o is not None and len(o["cx"]):
            hit = (np.abs(x - o["cx"]) <= o["length"] / 2 + 0.6) & (np.abs(y - o["cy"]) <= o["w"] / 2 + 0.6)
            if hit.any():
                cand = np.flatnonzero(hit)
                k = cand[np.argmin(np.hypot(x - o["cx"][cand], y - o["cy"][cand]))]
                x, y = float(o["cx"][k] - o["length"][k] / 2.0), float(o["cy"][k])   # 吸附到目标后沿中心
                kind = "点目标" if o["is_pt"][k] else "目标"
                snap_txt = (f'<div style="color:#ffd54a;">{kind} ID {int(o["oid"][k])}'
                            f' &nbsp;{o["w"][k]:.2f}×{o["length"][k]:.2f} m</div>')
        z = 0.06
        self.hover_lines.setData(
            pos=np.array([[0, 0, z], [x, 0, z], [x, 0, z], [x, y, z]], dtype=np.float32),
            color=np.array([[0.0, 0.9, 1.0, 1.0]] * 2 + [[1.0, 0.85, 0.1, 1.0]] * 2, dtype=np.float32))
        self.hover_pt.setData(pos=np.array([[x, y, z]], dtype=np.float32))
        self.hover_lines.setVisible(True)
        self.hover_pt.setVisible(True)
        side = "左" if y > 0.005 else ("右" if y < -0.005 else "")
        dist = float(np.hypot(x, y))
        self.hover_lbl.setText(
            f'{snap_txt}'
            f'<div><span style="color:#00e5ff;">纵向</span> <b style="color:#fff;">{x:7.2f} m</b></div>'
            f'<div><span style="color:#ffd814;">横向</span> <b style="color:#fff;">{side}{abs(y):6.2f} m</b></div>'
            f'<div><span style="color:#aaa;">直线</span> <b style="color:#fff;">{dist:7.2f} m</b></div>')
        self.hover_lbl.adjustSize()
        lx = int(px + 18)
        ly = int(py + 18)
        if lx + self.hover_lbl.width() > self.gl_view.width() - 4:
            lx = int(px - 18 - self.hover_lbl.width())
        if ly + self.hover_lbl.height() > self.gl_view.height() - 4:
            ly = int(py - 18 - self.hover_lbl.height())
        self.hover_lbl.move(max(2, lx), max(2, ly))
        self.hover_lbl.show()
        self.hover_lbl.raise_()

    def _init_polys(self):
        """每条车道线 / 路沿 / 轨迹一个 GL 线条对象，样式取自 config_3d.POLY_LAYERS。"""
        dummy = np.array([[0, 0, 0], [1, 0, 0]], dtype=np.float32)
        self.poly_items: dict[tuple, gl.GLLinePlotItem] = {}
        for layer, spec in cfg.POLY_LAYERS.items():
            for label, it in spec["items"].items():
                item = gl.GLLinePlotItem(pos=dummy, color=tuple(it.get("color", (1, 1, 1, 1))),
                                         width=float(it.get("width", 2.0)), antialias=False)
                self._vis[id(item)] = False
                item.setVisible(False)
                self.gl_view.addItem(item)
                self.poly_items[(layer, label)] = item

    def _init_obstacle_pool(self):
        """所有障碍物合并成 1 个网格 + 1 个线条对象（原来是 32x4=128 个 GL 对象）。"""
        dummy = build_boxes([0.0], [0.0], [4.5], [2.0], [1.6], [0.0]).reshape(-1, 3)
        self.obj_mesh = gl.GLMeshItem(
            vertexes=dummy, faces=BOX_FACES,
            faceColors=np.tile(FACE_RGBA[0], (12, 1)),
            smooth=False, drawEdges=False, glOptions="translucent",
        )
        self._vis[id(self.obj_mesh)] = False
        self.obj_mesh.setVisible(False)
        self.gl_view.addItem(self.obj_mesh)

        self.obj_lines = gl.GLLinePlotItem(
            pos=np.zeros((2, 3), dtype=np.float32), color=(1, 1, 1, 1),
            width=2.0, antialias=False, mode="lines",
        )
        self._vis[id(self.obj_lines)] = False
        self.obj_lines.setVisible(False)
        self.gl_view.addItem(self.obj_lines)

        self.obj_labels = []
        if hasattr(gl, "GLTextItem"):
            for _ in range(self.MAX_LABELS):
                try:
                    txt = gl.GLTextItem(pos=(0.0, 0.0, 2.0), text="", color=(255, 255, 255, 255))
                    self._vis[id(txt)] = False
                    txt.setVisible(False)
                    self.gl_view.addItem(txt)
                    self.obj_labels.append(txt)
                except Exception:
                    break

    # ---------- 每帧更新 ----------
    def _update_polys(self, polys: dict) -> list[str]:
        drawn = []
        for layer, spec in cfg.POLY_LAYERS.items():
            rows = polys.get(layer) or {}
            on = self.layer_on.get(layer, False)
            cnt = 0
            for label, it in spec["items"].items():
                item = self.poly_items[(layer, label)]
                row = rows.get(label) if on else None
                pts = None
                if row is not None:
                    key = row.tobytes()
                    cached = self._poly_cache.get((layer, label))
                    if cached is not None and cached[0] == key:
                        pts = cached[1]
                    else:
                        pts, col = poly_points(row, it)
                        self._poly_cache[(layer, label)] = (key, pts)
                        if pts is not None:
                            item.setData(pos=pts, color=col)
                if pts is None:
                    self._set_visible(item, False)
                else:
                    self._set_visible(item, True)
                    cnt += 1
            if cnt:
                drawn.append(f"{spec.get('short', layer)}x{cnt}")
        return drawn

    def _collect_objects(self, objs: dict):
        """统一成同一种结构：底面中心 (cx, cy)、长宽高、朝向、ID、速度(可选)。"""
        if self.obj_source == "fusion" and "f_lat" in objs:
            # --- gfx 的 3D Rectangle：宽/长/高直接取 Info.Width/Length/Hei，朝向恒为 0 ---
            idx = np.flatnonzero(objs["f_act"])
            if idx.size == 0:
                return None
            wr, lr, hr = objs["f_width"][idx], objs["f_length"][idx], objs["f_hei"][idx]
            wr = np.nan_to_num(wr, nan=0.0); lr = np.nan_to_num(lr, nan=0.0); hr = np.nan_to_num(hr, nan=0.0)
            is_pt = (wr <= cfg.POINT_OBJ_MAX_SIZE) & (lr <= cfg.POINT_OBJ_MAX_SIZE) & (hr <= cfg.POINT_OBJ_MAX_HEI)
            # 与 gfx 一致：直接用信号里的宽/长/高；只有明显非法（负数/超大）才兜底
            w = np.where((wr > 0.05) & (wr < 6.0), wr, 2.0)
            length = np.where((lr > 0.05) & (lr < 30.0), lr, np.where(w < 1.0, 1.2, 4.6))
            h = np.where((hr >= 0.0) & (hr < 8.0), hr, 1.6)
            h = np.where(is_pt, cfg.POINT_OBJ_DRAW_HEIGHT, h)
            if not self.show_points:
                keep = ~is_pt
                idx, wr, w, length, h, is_pt = idx[keep], wr[keep], w[keep], length[keep], h[keep], is_pt[keep]
                if idx.size == 0:
                    return None
            lgt = objs["f_lgt"][idx]
            cx = lgt + length / 2.0 if cfg.OBJ_ANCHOR == "rear" else lgt
            return dict(src="fusion", idx=idx, cx=cx, cy=objs["f_lat"][idx], length=length, w=w, h=h,
                        yaw=np.zeros(idx.size), oid=np.rint(objs["f_id"][idx]).astype(np.int64),
                        is_pt=is_pt)

        return None

    def _update_obstacles(self, objs, scalars, labels) -> tuple[int, str]:
        o = self._collect_objects(objs)
        self._hover_objs = None
        if o is None:
            self._set_visible(self.obj_mesh, False)
            self._set_visible(self.obj_lines, False)
            self._hide_labels(0)
            return 0, "-"
        n = len(o["idx"])
        cx, cy, h, oid = o["cx"], o["cy"], o["h"], o["oid"]
        height = np.maximum(0.4, h)
        self._hover_objs = dict(cx=cx, cy=cy, length=o["length"], w=o["w"], oid=oid,
                                is_pt=o["is_pt"] if o.get("is_pt") is not None else np.zeros(len(cx), bool))

        cat = np.zeros(n, dtype=np.int32)
        if o.get("is_pt") is not None:
            cat[o["is_pt"]] = 3

        verts = build_boxes(cx, cy, o["length"], o["w"], height, o["yaw"])           # (n,8,3)
        off = (np.arange(n, dtype=np.uint32) * 8)[:, None, None]
        faces = (BOX_FACES[None] + off).reshape(-1, 3)
        face_col = np.repeat(FACE_RGBA[cat], 12, axis=0)
        self.obj_mesh.setMeshData(vertexes=verts.reshape(-1, 3), faces=faces, faceColors=face_col)
        self._set_visible(self.obj_mesh, True)

        flat = verts.reshape(-1, 3)
        edge_pos = flat[(BOX_EDGES[None] + off).reshape(-1)]           # (n*24,3)
        ecol = EDGE_RGBA[cat]
        pos = edge_pos
        col = np.repeat(ecol, 24, axis=0)
        self.obj_lines.setData(pos=pos, color=col)
        self._set_visible(self.obj_lines, True)

        # 文字标签：只给最近的 MAX_LABELS 个目标
        used = 0
        slot_labels = labels.get(o["src"], {})
        if self.show_labels and self.obj_labels:
            for k in np.argsort(cx):
                if cat[k] == 3:          # 点目标不打文字，避免满屏
                    continue
                text = slot_labels.get(int(o["idx"][k]), "")
                if not text:
                    continue
                lbl = self.obj_labels[used]
                lbl.setData(pos=(float(cx[k]), float(cy[k]), float(height[k]) + 0.55),
                            text=text, color=TXT_RGBA[int(cat[k])])
                self._set_visible(lbl, True)
                used += 1
                if used >= len(self.obj_labels):
                    break
        self._hide_labels(used)
        return n, o["src"]

    def _hide_labels(self, used: int):
        for lbl in self.obj_labels[used:self._lbl_used]:
            self._set_visible(lbl, False)
        self._lbl_used = used

    def update_scene(self, objs: dict, scalars: dict, labels: dict | None = None, polys: dict | None = None):
        """labels = {"fusion": {slot: text}}；polys 来自 MF4SceneData.get_polys()"""
        drawn = self._update_polys(polys or {})
        n, src = self._update_obstacles(objs, scalars, labels or {})
        src_txt = "Fusion" if src == "fusion" else "-"
        info = f"<b>3D Scene | Objects[{src_txt}]: {n} | Lines: {', '.join(drawn) if drawn else 'None'}</b>"
        if info != self._last_info:
            self._last_info = info
            self.lbl_3d_info.setText(info)