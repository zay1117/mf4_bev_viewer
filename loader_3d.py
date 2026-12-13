# loader_3d.py
import numpy as np
from pathlib import Path
from asammdf import MDF
from qt_compat import QtCore, Signal
import config_3d as cfg

# 3D 场景渲染必须的辅助标量（P0/P2/P3 识别），自动加载，不需要放进 EXTRA_SIGNALS
DEFAULT_SCENE_SCALARS = [
    "A2L_P0_ID",
    "A2L_APL_ACC_IDP2",
    "A2L_APL_ACC_IDP3",
    "A2L_APL_ACC_targetExistP0",
    "A2L_APL_ACC_DistTargRel",
]
SCENE_SCALARS = getattr(cfg, "SCENE_SCALARS", DEFAULT_SCENE_SCALARS)


def hold_resample(ts: np.ndarray, vals: np.ndarray, grid: np.ndarray) -> np.ndarray:
    """零阶保持重采样：取“不晚于 t 的最近一个样本”。
    比 np.interp 更快，且对 ID / 状态 / 类型这类离散量是正确的（线性插值会插出不存在的 ID）。"""
    idx = np.searchsorted(ts, grid, side="right") - 1
    np.clip(idx, 0, len(ts) - 1, out=idx)
    return vals[idx]


class MF4SceneData:
    """
    - 打开文件时只读通道目录（all_channels），任意通道都能浏览、搜索
    - 场景数据（32x15 障碍物、车道线、轨迹）一次性重采样到统一帧网格
    - 其它任意通道：按需懒加载（ensure_signals），按原始时间戳存储，不重采样
    """

    def __init__(self, mf4_path: Path, dt: float = cfg.BASE_DT):
        self.mf4_path = Path(mf4_path)
        self.dt = dt
        self.mdf = MDF(self.mf4_path)
        self._avail: set[str] = set(self.mdf.channels_db.keys())
        self.all_channels: list[str] = sorted(self._avail, key=str.lower)

        self._raw: dict[str, tuple[np.ndarray, np.ndarray]] = {}
        self._kind: dict[str, str] = {}   # 'int' / 'f32' / 'f64'：决定显示时保留多少位
        self._bad: set[str] = set()

        self.timestamps = np.array([], dtype=np.float64)
        self.obj_arrays: dict[str, np.ndarray] = {}
        self.lane_names: list[str] = []
        self.path_names: list[str] = []
        self.core_names: list[str] = []
        self.core_matrix = np.zeros((0, 0), dtype=np.float64)
        self.active_mask = np.zeros(0, dtype=bool)

        try:
            self._build_scene()
        except Exception:
            self.close()
            raise

    # ---------------- 通道读取 ----------------
    @staticmethod
    def _to_numeric(sig):
        if sig is None:
            return None
        ts = np.asarray(sig.timestamps, dtype=np.float64)
        sm = np.asarray(sig.samples)
        if sm.ndim != 1 or sm.dtype.kind not in "biuf" or len(ts) == 0 or len(ts) != len(sm):
            return None
        if sm.dtype.kind in "biu":
            kind = "int"
        elif sm.dtype.itemsize <= 4:
            kind = "f32"
        else:
            kind = "f64"
        return ts, sm.astype(np.float64, copy=False), kind

    def ensure_signals(self, names):
        """批量加载尚未读取的通道（同一通道组只读一次磁盘）。非数值/不存在的通道记入 _bad。"""
        todo = [n for n in dict.fromkeys(names)
                if n in self._avail and n not in self._raw and n not in self._bad]
        if not todo:
            return
        sigs = {}
        try:
            for s in self.mdf.select(todo, ignore_value2text_conversions=True):
                sigs[s.name] = s
        except Exception:
            for n in todo:
                try:
                    sigs[n] = self.mdf.get(n)
                except Exception:
                    pass
        for n in todo:
            item = self._to_numeric(sigs.get(n))
            if item is None:  # 可能是带文本转换的枚举量，退回原始值再试一次
                try:
                    item = self._to_numeric(self.mdf.get(n, raw=True))
                except Exception:
                    item = None
            if item is None:
                self._bad.add(n)
            else:
                self._raw[n] = (item[0], item[1])
                self._kind[n] = item[2]

    def format_value(self, name: str, v) -> str:
        """永不使用科学计数法：整数原样显示，浮点用定点小数、去掉多余的 0。
        float32 源数据保留 7 位有效数字，其余保留 12 位（避免 0.35000000000000003 这种浮点噪声）。"""
        if v is None:
            return "-"
        v = float(v)
        if not np.isfinite(v):
            return str(v)
        if v == 0.0:
            return "0"
        kind = self._kind.get(name, "f64")
        if kind == "int":
            return str(int(round(v)))
        if kind == "f32":
            return np.format_float_positional(np.float32(v), precision=7, unique=True, fractional=False, trim="-")
        return np.format_float_positional(v, precision=12, unique=True, fractional=False, trim="-")

    def has_signal(self, name: str) -> bool:
        return name in self._raw

    def get_series(self, name: str):
        return self._raw.get(name)

    def value_at(self, name: str, t: float):
        item = self._raw.get(name)
        if item is None:
            return None
        ts, vals = item
        i = int(np.searchsorted(ts, t, side="right")) - 1
        return float(vals[max(i, 0)])

    # ---------------- 场景数据 ----------------
    def _build_scene(self):
        avail = self._avail
        obj_tpl = {
            f: [tmpl.format(i=i) for i in range(1, cfg.MAX_OBJECTS + 1)]
            for f, tmpl in cfg.OBJ_FIELDS.items()
        }
        obj_channels = [c for cols in obj_tpl.values() for c in cols if c in avail]

        self.lane_names = [
            f"{prefix}.{attr}"
            for prefix in cfg.LANE_GROUPS.values()
            for attr in cfg.LANE_ATTRS
            if f"{prefix}.{attr}" in avail
        ]
        self.path_names = [
            sig for grp in cfg.PATH_GROUPS.values() for sig in grp.values() if sig in avail
        ]
        scene_extra = [c for c in SCENE_SCALARS if c in avail]
        self.core_names = list(dict.fromkeys(self.lane_names + self.path_names + scene_extra))

        self.ensure_signals(obj_channels + self.core_names)
        loaded = [self._raw[n] for n in obj_channels + self.core_names if n in self._raw]

        if not loaded:  # 非标准文件：随便找一个数值通道来确定时间轴，仍可当通用信号查看器用
            for n in self.all_channels[:50]:
                self.ensure_signals([n])
                if n in self._raw:
                    loaded = [self._raw[n]]
                    break
        if not loaded:
            raise ValueError("MF4 文件中没有可读取的数值通道。")

        t_min = min(float(ts[0]) for ts, _ in loaded)
        t_max = max(float(ts[-1]) for ts, _ in loaded)
        grid = np.arange(t_min, t_max, self.dt, dtype=np.float64)
        self.timestamps = grid if len(grid) else np.array([t_min], dtype=np.float64)
        n_frames = len(self.timestamps)

        for field, cols in obj_tpl.items():
            scale = cfg.OBJ_SCALES.get(field, 1.0)
            mat = np.zeros((n_frames, cfg.MAX_OBJECTS), dtype=np.float64)
            for i, col in enumerate(cols):
                item = self._raw.get(col)
                if item is not None:
                    mat[:, i] = hold_resample(item[0], item[1], self.timestamps) * scale
            self.obj_arrays[field] = mat

        cols = []
        kept = []
        for n in self.core_names:
            item = self._raw.get(n)
            if item is not None:
                cols.append(hold_resample(item[0], item[1], self.timestamps))
                kept.append(n)
        self.core_names = kept
        self.core_matrix = np.column_stack(cols) if cols else np.zeros((n_frames, 0))

        if "dx" in self.obj_arrays:
            self.active_mask = np.any(
                (np.abs(self.obj_arrays["dx"]) > 0.1) | (np.abs(self.obj_arrays["dy"]) > 0.1), axis=1
            )
        else:
            self.active_mask = np.zeros(n_frames, dtype=bool)

    @property
    def total_frames(self) -> int:
        return len(self.timestamps)

    def get_frame(self, idx: int):
        idx = int(np.clip(idx, 0, max(0, self.total_frames - 1)))
        t = float(self.timestamps[idx])
        objs = {k: v[idx] for k, v in self.obj_arrays.items()}
        scalars = dict(zip(self.core_names, self.core_matrix[idx].tolist()))
        return t, objs, scalars

    def close(self):
        try:
            self.mdf.close()
        except Exception:
            pass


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