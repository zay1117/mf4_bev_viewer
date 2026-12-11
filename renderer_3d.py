# renderer_3d.py
import numpy as np
from qt_compat import QtWidgets, QtCore, pg, gl
import config_3d as cfg

BOX_FACES = np.array([
    [0, 1, 2], [0, 2, 3],
    [4, 5, 6], [4, 6, 7],
    [0, 1, 5], [0, 5, 4],
    [2, 3, 7], [2, 7, 6],
    [1, 2, 6], [1, 6, 5],
    [3, 0, 4], [3, 4, 7],
], dtype=np.uint32)

EDGE_ORDER = [0, 1, 2, 3, 0, 4, 5, 6, 7, 4, 5, 1, 2, 6, 7, 3]


def build_3d_box_vertices(cx: float, cy: float, length: float, width: float, height: float, yaw: float) -> np.ndarray:
    hl, hw = length / 2.0, width / 2.0
    z0, z1 = 0.0, max(0.4, height)
    local_pts = np.array([
        [ hl,  hw, z0], [ hl, -hw, z0], [-hl, -hw, z0], [-hl,  hw, z0],
        [ hl,  hw, z1], [ hl, -hw, z1], [-hl, -hw, z1], [-hl,  hw, z1],
    ], dtype=np.float32)

    c, s = np.cos(yaw), np.sin(yaw)
    rot = np.array([[c, -s, 0.0], [s, c, 0.0], [0.0, 0.0, 1.0]], dtype=np.float32)
    return local_pts @ rot.T + np.array([cx, cy, 0.0], dtype=np.float32)


class Scene3DWidget(QtWidgets.QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)

        bar = QtWidgets.QHBoxLayout()
        layout.addLayout(bar)
        self.lbl_3d_info = QtWidgets.QLabel("<b>3D Scene | Active Objects: 0 | Path: None</b>")
        bar.addWidget(self.lbl_3d_info)
        bar.addStretch(1)

        btn_chase = QtWidgets.QPushButton("3D 追尾视角")
        btn_chase.clicked.connect(self.set_chase_view)
        bar.addWidget(btn_chase)

        btn_top = QtWidgets.QPushButton("2D 俯视视角")
        btn_top.clicked.connect(self.set_top_view)
        bar.addWidget(btn_top)

        btn_side = QtWidgets.QPushButton("侧向剖面视角")
        btn_side.clicked.connect(self.set_side_view)
        bar.addWidget(btn_side)

        self.gl_view = gl.GLViewWidget()
        self.gl_view.setBackgroundColor("#0e1117")
        layout.addWidget(self.gl_view, stretch=1)

        self._init_grid_and_ego()
        self._init_lanes_and_traj()
        self._init_obstacle_pool()
        self.set_chase_view()

    def set_chase_view(self):
        self.gl_view.opts["center"] = pg.Vector(30.0, 0.0, 0.0)
        self.gl_view.setCameraPosition(distance=45, elevation=22, azimuth=180)

    def set_top_view(self):
        self.gl_view.opts["center"] = pg.Vector(45.0, 0.0, 0.0)
        self.gl_view.setCameraPosition(distance=110, elevation=89, azimuth=180)

    def set_side_view(self):
        self.gl_view.opts["center"] = pg.Vector(35.0, 0.0, 1.5)
        self.gl_view.setCameraPosition(distance=55, elevation=8, azimuth=-90)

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

        ego_verts = build_3d_box_vertices(cx=-3.4, cy=0.0, length=6.8, width=2.55, height=3.2, yaw=0.0)
        ego_mesh = gl.GLMeshItem(
            vertexes=ego_verts,
            faces=BOX_FACES,
            color=(0.0, 0.9, 1.0, 0.45),
            smooth=False,
            drawEdges=True,
            edgeColor=(0.0, 0.95, 1.0, 1.0),
        )
        self.gl_view.addItem(ego_mesh)

    def _init_lanes_and_traj(self):
        lane_styles = {
            "L2 (左左侧)":    (0.45, 0.75, 1.0, 0.75, 1.8),
            "Left (当前左)":  (1.0,  1.0,  1.0, 0.95, 2.8),
            "Right (当前右)": (1.0,  1.0,  1.0, 0.95, 2.8),
            "R2 (右右侧)":    (0.45, 0.75, 1.0, 0.75, 1.8),
        }
        self.lane_items = {}
        for label, (r, g, b, a, w) in lane_styles.items():
            item = gl.GLLinePlotItem(
                pos=np.array([[0, 0, 0], [1, 0, 0]], dtype=np.float32),
                color=(r, g, b, a),
                width=w,
                antialias=True,
            )
            item.setVisible(False)
            self.gl_view.addItem(item)
            self.lane_items[label] = item

        self.traj_item = gl.GLLinePlotItem(
            pos=np.array([[0, 0, 0], [1, 0, 0]], dtype=np.float32),
            color=(0.0, 1.0, 0.55, 0.95),
            width=3.5,
            antialias=True,
        )
        self.traj_item.setVisible(False)
        self.gl_view.addItem(self.traj_item)

    def _init_obstacle_pool(self):
        self.obj_meshes = []
        self.obj_mesh_datas = []
        self.obj_edges = []
        self.obj_vel_lines = []
        self.obj_labels = []
        init_verts = build_3d_box_vertices(0.0, 0.0, 4.5, 2.0, 1.6, 0.0)
        has_gl_text = hasattr(gl, "GLTextItem")

        for _ in range(cfg.MAX_OBJECTS):
            md = gl.MeshData(vertexes=init_verts.copy(), faces=BOX_FACES)
            mesh = gl.GLMeshItem(meshdata=md, color=(1.0, 0.85, 0.1, 0.45), smooth=False, drawEdges=False)
            mesh.setVisible(False)
            self.gl_view.addItem(mesh)

            edge = gl.GLLinePlotItem(pos=init_verts[EDGE_ORDER], color=(1.0, 0.9, 0.2, 1.0), width=2.0, antialias=True)
            edge.setVisible(False)
            self.gl_view.addItem(edge)

            vel = gl.GLLinePlotItem(
                pos=np.array([[0, 0, 1], [1, 0, 1]], dtype=np.float32),
                color=(0.0, 1.0, 0.5, 1.0),
                width=2.5,
                antialias=True,
            )
            vel.setVisible(False)
            self.gl_view.addItem(vel)

            txt = None
            if has_gl_text:
                try:
                    txt = gl.GLTextItem(pos=(0.0, 0.0, 2.0), text="", color=(255, 255, 255, 255))
                    txt.setVisible(False)
                    self.gl_view.addItem(txt)
                except Exception:
                    txt = None

            self.obj_meshes.append(mesh)
            self.obj_mesh_datas.append(md)
            self.obj_edges.append(edge)
            self.obj_vel_lines.append(vel)
            self.obj_labels.append(txt)

    def _try_draw_path_group(self, grp_key: str, scalars: dict[str, float], color: tuple) -> bool:
        grp = cfg.PATH_GROUPS.get(grp_key)
        if not grp or scalars.get(grp["valid"], 0.0) <= 0.5:
            return False
        t_rng = min(float(scalars.get(grp["range"], 80.0)), 140.0)
        if t_rng <= 1.0:
            return False
        tx = np.linspace(0.0, t_rng, 35, dtype=np.float32)
        ty = (
            scalars.get(grp["c0"], 0.0)
            + scalars.get(grp["c1"], 0.0) * tx
            + scalars.get(grp["c2"], 0.0) * (tx ** 2)
            + scalars.get(grp["c3"], 0.0) * (tx ** 3)
        ).astype(np.float32)
        self.traj_item.setData(pos=np.column_stack([tx, ty, np.full_like(tx, 0.05)]), color=color)
        self.traj_item.setVisible(True)
        return True

    def update_scene(
        self,
        objs: dict[str, np.ndarray],
        scalars: dict[str, float],
        slot_labels: dict[int, str] | None = None,
    ):
        slot_labels = slot_labels or {}

        # 1. 渲染四条车道线
        for label, prefix in cfg.LANE_GROUPS.items():
            exist = scalars.get(f"{prefix}.blsLineExist", 0.0)
            rng = scalars.get(f"{prefix}.Range", 0.0)
            colour_code = int(round(scalars.get(f"{prefix}.Colour", 1)))
            if exist < 0.5 or rng <= 1.0:
                self.lane_items[label].setVisible(False)
                continue

            x = np.linspace(0.0, min(float(rng), 140.0), 40, dtype=np.float32)
            c0 = scalars.get(f"{prefix}.C0", 0.0)
            c1 = scalars.get(f"{prefix}.C1", 0.0)
            c2 = scalars.get(f"{prefix}.C2", 0.0)
            c3 = scalars.get(f"{prefix}.C3", 0.0)
            y = (c0 + c1 * x + c2 * (x ** 2) + c3 * (x ** 3)).astype(np.float32)
            z = np.full_like(x, 0.02)

            if colour_code == 2:
                line_color = (1.0, 0.82, 0.1, 0.95)
            elif "Left" in label or "Right" in label:
                line_color = (1.0, 1.0, 1.0, 0.95)
            else:
                line_color = (0.45, 0.78, 1.0, 0.8)

            self.lane_items[label].setData(pos=np.column_stack([x, y, z]), color=line_color)
            self.lane_items[label].setVisible(True)

        # 2. 渲染自车目标轨迹（优先 DP 输出轨迹[绿色]，无效时兜底显示 TLS 中心参考线[青色]）
        if self._try_draw_path_group("dp_traj", scalars, color=(0.0, 1.0, 0.55, 0.95)):
            path_mode = "<span style='color:#00ff88;'>DP Trajectory</span>"
        elif self._try_draw_path_group("tls_center", scalars, color=(0.0, 0.85, 1.0, 0.9)):
            path_mode = "<span style='color:#00d9ff;'>TLS CenterRef</span>"
        else:
            self.traj_item.setVisible(False)
            path_mode = "None"

        # 3. 渲染 32 个障碍物
        p0_id = int(round(scalars.get("A2L_P0_ID", 0)))
        idp2 = int(round(scalars.get("A2L_APL_ACC_IDP2", -1)))
        idp3 = int(round(scalars.get("A2L_APL_ACC_IDP3", -1)))

        active_count = 0
        for i in range(cfg.MAX_OBJECTS):
            oid = int(round(objs["id"][i]))
            dx, dy = float(objs["dx"][i]), float(objs["dy"][i])

            if abs(dx) < 0.1 and abs(dy) < 0.1:
                self.obj_meshes[i].setVisible(False)
                self.obj_edges[i].setVisible(False)
                self.obj_vel_lines[i].setVisible(False)
                if self.obj_labels[i] is not None:
                    self.obj_labels[i].setVisible(False)
                continue

            active_count += 1
            w = float(objs["width"][i]) if 0.3 < objs["width"][i] < 4.5 else 2.0
            h = float(objs["hei"][i]) if 0.3 < objs["hei"][i] < 5.0 else 1.6
            otype = int(round(objs["type"][i]))
            if otype in (2, 3) or h > 2.3:
                length = 10.5
            elif otype in (4, 5) or w < 1.0:
                length = 1.2
            else:
                length = 4.6

            yaw = float(objs["heading"][i])
            if abs(yaw) > 6.3:
                yaw = np.deg2rad(yaw)

            is_p0 = (p0_id > 0 and oid == p0_id)
            if is_p0:
                face_rgba = (1.0, 0.2, 0.2, 0.6)
                edge_rgba = (1.0, 0.35, 0.35, 1.0)
                txt_rgba = (255, 110, 110, 255)
            elif oid > 0 and oid in (idp2, idp3):
                face_rgba = (1.0, 0.55, 0.0, 0.5)
                edge_rgba = (1.0, 0.65, 0.1, 1.0)
                txt_rgba = (255, 190, 90, 255)
            else:
                face_rgba = (1.0, 0.85, 0.15, 0.42)
                edge_rgba = (1.0, 0.92, 0.25, 1.0)
                txt_rgba = (240, 248, 255, 255)

            verts = build_3d_box_vertices(dx, dy, length, w, h, yaw)
            self.obj_mesh_datas[i].setVertexes(verts)
            self.obj_meshes[i].setColor(face_rgba)
            self.obj_meshes[i].meshDataChanged()
            self.obj_meshes[i].setVisible(True)

            self.obj_edges[i].setData(pos=verts[EDGE_ORDER], color=edge_rgba)
            self.obj_edges[i].setVisible(True)

            vx, vy = float(objs["vx"][i]), float(objs["vy"][i])
            z_mid = max(0.2, h * 0.5)
            vel_pts = np.array([[dx, dy, z_mid], [dx + vx, dy + vy, z_mid]], dtype=np.float32)
            self.obj_vel_lines[i].setData(pos=vel_pts, color=edge_rgba)
            self.obj_vel_lines[i].setVisible(True)

            lbl_item = self.obj_labels[i]
            if lbl_item is not None:
                text_str = slot_labels.get(i, "")
                if text_str:
                    lbl_item.setData(pos=(dx, dy, max(0.5, h) + 0.55), text=text_str, color=txt_rgba)
                    lbl_item.setVisible(True)
                else:
                    lbl_item.setVisible(False)

        self.lbl_3d_info.setText(f"<b>3D Scene | Active Objects: {active_count} | Path: {path_mode}</b>")