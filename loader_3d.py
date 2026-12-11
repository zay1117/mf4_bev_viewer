# loader_3d.py
import numpy as np
from pathlib import Path
from asammdf import MDF
from qt_compat import QtCore, Signal
import config_3d as cfg


class MF4SceneData:
    """加载障碍物(32x15)、4条车道线、自车轨迹/参考线及 config_3d.EXTRA_SIGNALS 核心信号"""

    def __init__(self, mf4_path: Path, dt: float = cfg.BASE_DT):
        self.mf4_path = Path(mf4_path)
        self.dt = dt
        self.timestamps = np.array([], dtype=np.float64)
        self.obj_arrays: dict[str, np.ndarray] = {}
        self.lane_names: list[str] = []
        self.path_names: list[str] = []
        self.extra_names: list[str] = []
        self.scalar_names: list[str] = []
        self.scalar_matrix = np.array([], dtype=np.float64)
        self._scalar_idx_map: dict[str, int] = {}

        self._load()

    def _load(self):
        with MDF(self.mf4_path) as mdf:
            avail_set = set(mdf.channels_db.keys())

            # 1. 32 * 15 障碍物通道
            obj_channels = [
                tmpl.format(i=i)
                for tmpl in cfg.OBJ_FIELDS.values()
                for i in range(1, cfg.MAX_OBJECTS + 1)
                if tmpl.format(i=i) in avail_set
            ]

            # 2. 四条车道线属性通道
            self.lane_names = [
                f"{prefix}.{attr}"
                for prefix in cfg.LANE_GROUPS.values()
                for attr in cfg.LANE_ATTRS
                if f"{prefix}.{attr}" in avail_set
            ]

            # 3. 自车目标轨迹 / 参考线通道（仅供 3D 场景渲染）
            self.path_names = [
                sig
                for grp in cfg.PATH_GROUPS.values()
                for sig in grp.values()
                if sig in avail_set
            ]

            # 4. 核心观测量（仅此部分进入第 3 个菜单列表）
            self.extra_names = [c for c in cfg.EXTRA_SIGNALS if c in avail_set]

            self.scalar_names = list(dict.fromkeys(self.lane_names + self.path_names + self.extra_names))
            needed = list(dict.fromkeys(obj_channels + self.scalar_names))
            if not needed:
                raise ValueError("未在 MF4 文件中找到匹配的 A2L 障碍物、车道线、轨迹或核心观测量。")

            signals = mdf.select(needed, ignore_value2text_conversions=True)
            sig_map = {
                s.name: (np.asarray(s.timestamps, dtype=np.float64), np.asarray(s.samples, dtype=np.float64))
                for s in signals
                if len(s.timestamps) > 0 and len(s.samples) > 0
            }

            t_min = min(float(ts[0]) for ts, _ in sig_map.values())
            t_max = max(float(ts[-1]) for ts, _ in sig_map.values())
            self.timestamps = np.arange(t_min, t_max, self.dt, dtype=np.float64)
            n_frames = len(self.timestamps)

            def interp_one(name: str, scale: float = 1.0) -> np.ndarray:
                item = sig_map.get(name)
                if item is None:
                    return np.zeros(n_frames, dtype=np.float64)
                ts, vals = item
                vals = vals * scale
                if len(vals) == 1:
                    return np.full(n_frames, vals[0], dtype=np.float64)
                return np.interp(self.timestamps, ts, vals)

            for field, tmpl in cfg.OBJ_FIELDS.items():
                scale = cfg.OBJ_SCALES.get(field, 1.0)
                mat = np.zeros((n_frames, cfg.MAX_OBJECTS), dtype=np.float64)
                for i in range(1, cfg.MAX_OBJECTS + 1):
                    col = tmpl.format(i=i)
                    if col in sig_map:
                        mat[:, i - 1] = interp_one(col, scale)
                self.obj_arrays[field] = mat

            if self.scalar_names:
                self.scalar_matrix = np.column_stack([interp_one(c, 1.0) for c in self.scalar_names])
                self._scalar_idx_map = {name: i for i, name in enumerate(self.scalar_names)}

    @property
    def total_frames(self) -> int:
        return len(self.timestamps)

    def get_scalar_series(self, name: str) -> np.ndarray | None:
        idx = self._scalar_idx_map.get(name)
        return self.scalar_matrix[:, idx] if idx is not None else None

    def get_frame(self, idx: int):
        idx = int(np.clip(idx, 0, max(0, self.total_frames - 1)))
        t = float(self.timestamps[idx])
        objs = {k: v[idx] for k, v in self.obj_arrays.items()}
        row = self.scalar_matrix[idx]
        scalars = {name: float(row[i]) for i, name in enumerate(self.scalar_names)}
        return t, objs, scalars


class MF4LoaderWorker(QtCore.QThread):
    loaded = Signal(object)
    failed = Signal(str)

    def __init__(self, path: Path, dt: float = cfg.BASE_DT):
        super().__init__()
        self.path = Path(path)
        self.dt = dt

    def run(self):
        try:
            self.loaded.emit(MF4SceneData(self.path, self.dt))
        except Exception as e:
            self.failed.emit(str(e))