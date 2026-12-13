# renderer_3d.py
import numpy as np
from qt_compat import QtWidgets, pg, gl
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
FACE_RGBA = np.array([[1.0, 0.85, 0.15, 0.42], [1.0, 0.2, 0.2, 0.6], [1.0, 0.55, 0.0, 0.5]], dtype=np.float32)
EDGE_RGBA = np.array([[1.0, 0.92, 0.25, 1.0], [1.0, 0.35, 0.35, 1.0], [1.0, 0.65, 0.1, 1.0]], dtype=np.float32)
TXT_RGBA = [(240, 248, 255, 255), (255, 110, 110, 255), (255, 190, 90, 255)]


def build_boxes(cx, cy, length, width, height, yaw) -> np.ndarray:
    """向量化：一次生成 N 个长方体的 8 个顶点 -> (N, 8, 3)"""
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


class Scene3DWidget(QtWidgets.QWidget):
    MAX_LABELS = 16  # 3D 文字最耗性能，只给最近的 N 个目标画标签

    def __init__(self, parent=None):
        super().__init__(parent)
        self._vis: dict[int, bool] = {}
        self._lane_key: dict[str, tuple] = {}
        self._traj_key: tuple | None = None
        self._last_info = ""
        self._lbl_used = 0
        self.show_labels = True

        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)

        bar = QtWidgets.QHBoxLayout()
        layout.addLayout(bar)
        self.lbl_3d_info = QtWidgets.QLabel("<b>3D Scene | Active Objects: 0 | Path: None</b>")
        bar.addWidget(self.lbl_3d_info)
        bar.addStretch(1)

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
        self._init_lanes_and_traj()
        self._init_obstacle_pool()
        self.set_chase_view()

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

        ego = build_boxes([-3.4], [0.0], [6.8], [2.55], [3.2], [0.0])[0]
        ego_mesh = gl.GLMeshItem(
            vertexes=ego, faces=BOX_FACES, color=(0.0, 0.9, 1.0, 0.45),
            smooth=False, drawEdges=True, edgeColor=(0.0, 0.95, 1.0, 1.0),
            glOptions="translucent",
        )
        self.gl_view.addItem(ego_mesh)

    def _init_lanes_and_traj(self):
        lane_styles = {
            "L2 (左左侧)": 1.8, "Left (当前左)": 2.8, "Right (当前右)": 2.8, "R2 (右右侧)": 1.8,
        }
        dummy = np.array([[0, 0, 0], [1, 0, 0]], dtype=np.float32)
        self.lane_items = {}
        for label, w in lane_styles.items():
            item = gl.GLLinePlotItem(pos=dummy, color=(1, 1, 1, 1), width=w, antialias=False)
            self._vis[id(item)] = False
            item.setVisible(False)
            self.gl_view.addItem(item)
            self.lane_items[label] = item

        self.traj_item = gl.GLLinePlotItem(pos=dummy, color=(0.0, 1.0, 0.55, 0.95), width=3.5, antialias=False)
        self._vis[id(self.traj_item)] = False
        self.traj_item.setVisible(False)
        self.gl_view.addItem(self.traj_item)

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
    def _update_lanes(self, scalars: dict):
        for label, prefix in cfg.LANE_GROUPS.items():
            item = self.lane_items[label]
            exist = scalars.get(f"{prefix}.blsLineExist", 0.0)
            rng = scalars.get(f"{prefix}.Range", 0.0)
            if exist < 0.5 or rng <= 1.0:
                self._set_visible(item, False)
                continue
            colour = int(round(scalars.get(f"{prefix}.Colour", 1)))
            coef = tuple(scalars.get(f"{prefix}.C{k}", 0.0) for k in range(4))
            key = (min(float(rng), 140.0), colour, coef)
            if self._lane_key.get(label) != key:
                self._lane_key[label] = key
                x = np.linspace(0.0, key[0], 40, dtype=np.float32)
                y = (coef[0] + coef[1] * x + coef[2] * x ** 2 + coef[3] * x ** 3).astype(np.float32)
                if colour == 2:
                    col = (1.0, 0.82, 0.1, 0.95)
                elif "Left" in label or "Right" in label:
                    col = (1.0, 1.0, 1.0, 0.95)
                else:
                    col = (0.45, 0.78, 1.0, 0.8)
                item.setData(pos=np.column_stack([x, y, np.full_like(x, 0.02)]), color=col)
            self._set_visible(item, True)

    def _update_path(self, scalars: dict) -> str:
        for key, color, tag in (
            ("dp_traj", (0.0, 1.0, 0.55, 0.95), "<span style='color:#00ff88;'>DP Trajectory</span>"),
            ("tls_center", (0.0, 0.85, 1.0, 0.9), "<span style='color:#00d9ff;'>TLS CenterRef</span>"),
        ):
            grp = cfg.PATH_GROUPS.get(key)
            if not grp or scalars.get(grp["valid"], 0.0) <= 0.5:
                continue
            rng = min(float(scalars.get(grp["range"], 80.0)), 140.0)
            if rng <= 1.0:
                continue
            coef = tuple(scalars.get(grp[f"c{k}"], 0.0) for k in range(4))
            ck = (key, rng, coef)
            if ck != self._traj_key:
                self._traj_key = ck
                x = np.linspace(0.0, rng, 35, dtype=np.float32)
                y = (coef[0] + coef[1] * x + coef[2] * x ** 2 + coef[3] * x ** 3).astype(np.float32)
                self.traj_item.setData(pos=np.column_stack([x, y, np.full_like(x, 0.05)]), color=color)
            self._set_visible(self.traj_item, True)
            return tag
        self._set_visible(self.traj_item, False)
        return "None"

    def _update_obstacles(self, objs, scalars, slot_labels) -> int:
        dx_all, dy_all = objs["dx"], objs["dy"]
        idx = np.flatnonzero((np.abs(dx_all) >= 0.1) | (np.abs(dy_all) >= 0.1))
        n = len(idx)
        if n == 0:
            self._set_visible(self.obj_mesh, False)
            self._set_visible(self.obj_lines, False)
            self._hide_labels(0)
            return 0

        dx, dy = dx_all[idx], dy_all[idx]
        wr, hr = objs["width"][idx], objs["hei"][idx]
        w = np.where((wr > 0.3) & (wr < 4.5), wr, 2.0)
        h = np.where((hr > 0.3) & (hr < 5.0), hr, 1.6)
        otype = np.rint(objs["type"][idx]).astype(np.int32)
        length = np.where((otype == 2) | (otype == 3) | (h > 2.3), 10.5,
                          np.where((otype == 4) | (otype == 5) | (w < 1.0), 1.2, 4.6))
        yaw = objs["heading"][idx]
        yaw = np.where(np.abs(yaw) > 6.3, np.deg2rad(yaw), yaw)
        height = np.maximum(0.4, h)

        oid = np.rint(objs["id"][idx]).astype(np.int64)
        p0_id = int(round(scalars.get("A2L_P0_ID", 0)))
        idp2 = int(round(scalars.get("A2L_APL_ACC_IDP2", -1)))
        idp3 = int(round(scalars.get("A2L_APL_ACC_IDP3", -1)))
        is_p0 = (p0_id > 0) & (oid == p0_id)
        is_p23 = (oid > 0) & ((oid == idp2) | (oid == idp3))
        cat = np.zeros(n, dtype=np.int32)
        cat[is_p23] = 2
        cat[is_p0] = 1

        verts = build_boxes(dx, dy, length, w, height, yaw)           # (n,8,3)
        off = (np.arange(n, dtype=np.uint32) * 8)[:, None, None]
        faces = (BOX_FACES[None] + off).reshape(-1, 3)
        face_col = np.repeat(FACE_RGBA[cat], 12, axis=0)
        self.obj_mesh.setMeshData(vertexes=verts.reshape(-1, 3), faces=faces, faceColors=face_col)
        self._set_visible(self.obj_mesh, True)

        flat = verts.reshape(-1, 3)
        edge_pos = flat[(BOX_EDGES[None] + off).reshape(-1)]           # (n*24,3)
        z_mid = np.maximum(0.2, h * 0.5)
        vel = np.empty((n, 2, 3), dtype=np.float32)
        vel[:, 0, 0], vel[:, 0, 1], vel[:, :, 2] = dx, dy, z_mid[:, None]
        vel[:, 1, 0] = dx + objs["vx"][idx]
        vel[:, 1, 1] = dy + objs["vy"][idx]
        ecol = EDGE_RGBA[cat]
        self.obj_lines.setData(
            pos=np.concatenate([edge_pos, vel.reshape(-1, 3)]),
            color=np.concatenate([np.repeat(ecol, 24, axis=0), np.repeat(ecol, 2, axis=0)]),
        )
        self._set_visible(self.obj_lines, True)

        # 文字标签：只给最近的 MAX_LABELS 个目标
        used = 0
        if self.show_labels and self.obj_labels:
            for k in np.argsort(dx):
                text = slot_labels.get(int(idx[k]), "")
                if not text:
                    continue
                lbl = self.obj_labels[used]
                lbl.setData(pos=(float(dx[k]), float(dy[k]), float(height[k]) + 0.55),
                            text=text, color=TXT_RGBA[int(cat[k])])
                self._set_visible(lbl, True)
                used += 1
                if used >= len(self.obj_labels):
                    break
        self._hide_labels(used)
        return n

    def _hide_labels(self, used: int):
        for lbl in self.obj_labels[used:self._lbl_used]:
            self._set_visible(lbl, False)
        self._lbl_used = used

    def update_scene(self, objs: dict, scalars: dict, slot_labels: dict | None = None):
        self._update_lanes(scalars)
        path_mode = self._update_path(scalars)
        n = self._update_obstacles(objs, scalars, slot_labels or {})
        info = f"<b>3D Scene | Active Objects: {n} | Path: {path_mode}</b>"
        if info != self._last_info:
            self._last_info = info
            self.lbl_3d_info.setText(info)