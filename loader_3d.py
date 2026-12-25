# loader_3d.py
import re
import numpy as np
from pathlib import Path
from asammdf import MDF
from qt_compat import QtCore, Signal
import config_3d as cfg

DEFAULT_SCENE_SCALARS = []      # 不再使用任何 A2L_* 辅助标量
SCENE_SCALARS = getattr(cfg, "SCENE_SCALARS", DEFAULT_SCENE_SCALARS)

_NORM_RE = re.compile(r"[^0-9a-z]")
_TAIL = 16   # 后缀模糊匹配时用末尾 16 个字符做桶


def _norm(s: str) -> str:
    """去掉所有非字母数字并转小写：Obj[0] / Obj_0_ / Obj0 归一成同一个串"""
    return _NORM_RE.sub("", s.lower())


def hold_resample(ts: np.ndarray, vals: np.ndarray, grid: np.ndarray) -> np.ndarray:
    """零阶保持重采样：取“不晚于 t 的最近一个样本”。
    比 np.interp 更快，且对 ID / 状态 / 类型这类离散量是正确的（线性插值会插出不存在的 ID）。"""
    idx = np.searchsorted(ts, grid, side="right") - 1
    np.clip(idx, 0, len(ts) - 1, out=idx)
    return vals[idx]


def _clean(a: np.ndarray) -> np.ndarray:
    return np.nan_to_num(a, nan=0.0, posinf=0.0, neginf=0.0)


class _MiniDbc:
    """自带的最小 DBC 解析器（不依赖 cantools）：BO_ / SG_（含 M、mN 多路复用、Intel/Motorola、有无符号、factor/offset）/ SIG_VALTYPE_(float/double)。"""
    _SG = re.compile(r"^\s*SG_\s+(\S+)\s*(M|m\d+M?)?\s*:\s*(\d+)\|(\d+)@([01])([+-])\s*\(([^,]+),([^)]+)\)")
    _BO = re.compile(r"^BO_\s+(\d+)\s+(\S+)\s*:\s*(\d+)")
    _LS = re.compile(r'^BA_\s+"SystemSignalLongSymbol"\s+SG_\s+(\d+)\s+(\S+)\s+"([^"]+)"')
    _VT = re.compile(r"^SIG_VALTYPE_\s+(\d+)\s+(\S+)\s*:\s*(\d+)")

    def __init__(self, path):
        import struct
        self._struct = struct
        self.msgs = {}
        cur = None
        vt = {}
        longn = {}
        sigs_by_msg = {}
        for line in open(path, "r", errors="ignore"):
            m = self._BO.match(line)
            if m:
                raw_id = int(m.group(1))
                key = (raw_id & 0x1FFFFFFF, raw_id >= 0x80000000)
                cur = sigs_by_msg.setdefault(key, [])
                continue
            m = self._SG.match(line)
            if m and cur is not None:
                name, mux, st, ln, order, sg, fac, off = m.groups()
                cur.append([name, mux, int(st), int(ln), order == "1", sg == "-", float(fac), float(off), False])
                continue
            m = self._VT.match(line)
            if m:
                vt[(int(m.group(1)), m.group(2))] = int(m.group(3))
                continue
            m = self._LS.match(line)
            if m:                      # 过长的信号名在 DBC 里被缩短，完整名放在 SystemSignalLongSymbol 属性里
                longn[(int(m.group(1)) & 0x1FFFFFFF, m.group(2))] = m.group(3)
        for key, sigs in sigs_by_msg.items():
            mux_sig = next((x for x in sigs if x[1] == "M"), None)
            rows = []
            for name, mux, st, ln, intel, signed, fac, off, _ in sigs:
                name = longn.get((key[0], name), name)
                mid = None
                if mux and mux != "M":
                    mid = int(mux[1:].rstrip("M"))
                rows.append((name, st, ln, intel, signed, fac, off, mid))
            self.msgs[key] = (mux_sig, rows)
        # float/double 标记（极少见）：按 raw_id 找回
        self._float = {}
        for (rid, sname), t in vt.items():
            if t in (1, 2):
                self._float[((rid & 0x1FFFFFFF, rid >= 0x80000000), sname)] = t

    @staticmethod
    def _raw(v_le, v_be, total, st, ln, intel):
        if intel:
            return (v_le >> st) & ((1 << ln) - 1)
        pos = (st // 8) * 8 + (7 - st % 8)
        return (v_be >> (total - pos - ln)) & ((1 << ln) - 1)

    def decode(self, key, data):
        ent = self.msgs.get(key)
        if ent is None:
            return None
        mux_sig, rows = ent
        v_le = int.from_bytes(data, "little")
        v_be = int.from_bytes(data, "big")
        total = len(data) * 8
        cur_mux = None
        if mux_sig is not None:
            cur_mux = self._raw(v_le, v_be, total, mux_sig[2], mux_sig[3], mux_sig[4])
        out = {}
        for name, st, ln, intel, signed, fac, off, mid in rows:
            if mid is not None and mid != cur_mux:
                continue
            if st + (ln if intel else 0) > total + 0 and intel and st + ln > total:
                continue
            raw = self._raw(v_le, v_be, total, st, ln, intel)
            ft = self._float.get((key, name))
            if ft == 1 and ln == 32:
                raw = self._struct.unpack("<f" if intel else ">f", raw.to_bytes(4, "little" if intel else "big"))[0]
            elif ft == 2 and ln == 64:
                raw = self._struct.unpack("<d" if intel else ">d", raw.to_bytes(8, "little" if intel else "big"))[0]
            elif signed and raw >= (1 << (ln - 1)):
                raw -= (1 << ln)
            out[name] = raw * fac + off
        return out


class _AscSig:
    __slots__ = ("name", "timestamps", "samples")

    def __init__(self, name, ts, vals):
        self.name, self.timestamps, self.samples = name, ts, vals


class _AscSource:
    """把 .asc（原始 CAN 报文）+ .dbc 解码成和 asammdf.MDF 同样的最小接口：channels_db / select / get / close。
    DBC 里的多路复用报文（MessageType）每个信号只在对应的复用值那一帧更新，这里按“更新时刻”存成稀疏序列，
    后面统一用零阶保持重采样，和 MF4 完全同一条处理链。"""

    def __init__(self, asc_path: Path, dbc_path: Path, tick=lambda m: None):
        dbc_path = Path(dbc_path)
        if not dbc_path.exists():
            raise FileNotFoundError(f"DBC 文件不存在: {dbc_path}")
        tick(f"loading DBC {dbc_path.name} ...")
        db = _MiniDbc(dbc_path)
        tick(f"DBC: {len(db.msgs)} messages; parsing ASC ...")
        base, relative = 16, False
        acc: dict[str, tuple[list, list]] = {}
        n_ok = n_unknown = n_fail = 0
        t_prev = 0.0
        with open(asc_path, "r", errors="ignore") as f:
            for line in f:
                p = line.split()
                if len(p) < 7:
                    if line.startswith("base") and "dec" in line.split():
                        base = 10
                    if "relative" in line:
                        relative = True
                    continue
                try:
                    t = float(p[0])
                    tok = p[2]
                    ext = tok[-1] in "xX"
                    fid = int(tok[:-1] if ext else tok, base)
                    if p[3] not in ("Rx", "Tx") or p[4].lower() != "d":
                        continue
                    dlc = int(p[5])
                    data = bytes(int(x, base) for x in p[6:6 + dlc])
                except (ValueError, IndexError):
                    continue
                if relative:
                    t += t_prev
                    t_prev = t
                try:
                    r = db.decode((fid, ext), data)
                except Exception:
                    n_fail += 1
                    continue
                if r is None:
                    n_unknown += 1
                    continue
                n_ok += 1
                for k, v in r.items():
                    e = acc.get(k)
                    if e is None:
                        e = acc[k] = ([], [])
                    e[0].append(t)
                    e[1].append(v)
        self._data = {}
        for k, (ts, vs) in acc.items():
            ts = np.asarray(ts, dtype=np.float64)
            try:
                vs = np.asarray(vs, dtype=np.float64)
            except (TypeError, ValueError):
                continue
            o = np.argsort(ts, kind="stable")
            self._data[k] = (ts[o], vs[o])
        self.channels_db = {k: None for k in self._data}
        self.info = f"{n_ok} frames decoded, {n_unknown} not in DBC, {n_fail} undecodable"
        tick(self.info)

    def select(self, names, ignore_value2text_conversions=True):
        return [_AscSig(n, *self._data[n]) for n in names if n in self._data]

    def get(self, name, raw=False):
        return _AscSig(name, *self._data[name])

    def close(self):
        self._data = {}


class MF4SceneData:
    """
    - 打开文件时只读通道目录（all_channels），任意通道都能浏览、搜索
    - 场景数据（32x15 A2L 障碍物、FusionObj 障碍物、车道/路沿/轨迹多项式）一次性重采样到统一帧网格
    - 其它任意通道：按需懒加载（ensure_signals），按原始时间戳存储，不重采样
    """

    def _tick(self, msg: str):
        import time as _t
        line = f"[load +{_t.time() - self._t0:5.1f}s] {msg}"
        print(line, flush=True)
        if self._progress is not None:
            try:
                self._progress(line)
            except Exception:
                pass

    def __init__(self, mf4_path: Path, dt: float = cfg.BASE_DT, progress=None, dbc_path=None):
        import time as _t
        self._t0 = _t.time()
        self._progress = progress
        self.mf4_path = Path(mf4_path)
        self.dt = dt
        self.is_asc = self.mf4_path.suffix.lower() == ".asc"
        if self.is_asc:
            self._tick("opening ASC ...")
            self.mdf = _AscSource(self.mf4_path, dbc_path or cfg.DBC_PATH, tick=self._tick)
        else:
            self._tick("opening MF4 ...")
            self.mdf = MDF(self.mf4_path)
        self._tick("opened")
        self._avail: set[str] = set(self.mdf.channels_db.keys())
        self.all_channels: list[str] = sorted(self._avail, key=str.lower)
        self._index_names()

        self._raw: dict[str, tuple[np.ndarray, np.ndarray]] = {}
        self._kind: dict[str, str] = {}   # 'int' / 'f32' / 'f64'：决定显示时保留多少位
        self._bad: set[str] = set()

        self.timestamps = np.array([], dtype=np.float64)
        self.obj_arrays: dict[str, np.ndarray] = {}      # A2L_Object_*  (n_frames, 32)
        self.obj_profile = ""
        self.virtual: dict[str, dict] = {}                # 计算量：name -> {"expr","vars"}（只在内存里）
        self.fobj_arrays: dict[str, np.ndarray] = {}     # FusionObj     (n_frames, 32)，含布尔矩阵 "act"
        self.poly_arrays: dict[str, dict[str, np.ndarray]] = {}   # layer -> label -> (n_frames, 6) [range,c0..c3,colour]，c* 已乘左右符号
        self.lane_signs: dict[str, int] = {}
        self.lane_names: list[str] = []
        self.lane_name_map: dict[tuple, str] = {}        # (车道标签, 字段) -> FusionLane 真实通道名
        self.core_names: list[str] = []
        self.core_matrix = np.zeros((0, 0), dtype=np.float64)
        self.active_mask = np.zeros(0, dtype=bool)
        self.report: list[str] = []
        self.obj_lat_sign = 1

        try:
            self._build_scene()
        except Exception:
            self.close()
            raise

    # ---------------- 通道名解析（容错） ----------------
    def _index_names(self):
        self._norm_map: dict[str, str] = {}
        self._tail_map: dict[str, list[tuple[str, str]]] = {}
        for n in self._avail:
            k = _norm(n)
            self._norm_map.setdefault(k, n)
            if len(k) >= _TAIL:
                self._tail_map.setdefault(k[-_TAIL:], []).append((k, n))

    @staticmethod
    def _variants(c: str) -> list[str]:
        out = []
        for p in cfg.SOC_PREFIXES:
            out.append(p + c)
        for p in cfg.SOC_PREFIXES:
            if p and c.startswith(p):
                out.append(c[len(p):])
        return list(dict.fromkeys(out))

    def resolve(self, cands) -> str | None:
        """候选名（str 或 list）-> MF4 里真实存在的通道名；找不到返回 None。"""
        if cands is None:
            return None
        if isinstance(cands, str):
            cands = [cands]
        for c in cands:                                   # 1. 精确
            for v in self._variants(c):
                if v in self._avail:
                    return v
        for c in cands:                                   # 2. 归一化精确
            for v in self._variants(c):
                r = self._norm_map.get(_norm(v))
                if r:
                    return r
        if getattr(cfg, "FUZZY_NAME_MATCH", False):       # 3. 后缀模糊（MF4 里的名字前面多了别的前缀）
            for c in cands:
                core = c
                for p in cfg.SOC_PREFIXES:
                    if p and c.startswith(p):
                        core = c[len(p):]
                k = _norm(core)
                if len(k) < _TAIL:
                    continue
                best = None
                for kn, n in self._tail_map.get(k[-_TAIL:], ()):
                    if kn.endswith(k) and (best is None or len(kn) < len(best[0])):
                        best = (kn, n)
                if best:
                    return best[1]
        return None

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

    # ---------------- 计算量（虚拟信号）：不写入文件，只在内存里和真实通道一样被使用 ----------------
    def register_virtual(self, name: str, values, expr: str, variables: dict):
        self._raw[name] = (self.timestamps.copy(), np.asarray(values, dtype=np.float64))
        self._kind[name] = "f64"
        self._bad.discard(name)
        self._avail.add(name)
        if name not in self.virtual:
            self.all_channels.append(name)
            self.all_channels.sort(key=str.lower)
        self.virtual[name] = {"expr": expr, "vars": dict(variables)}

    def unregister_virtual(self, name: str):
        if name in self.virtual:
            del self.virtual[name]
            self._raw.pop(name, None)
            self._kind.pop(name, None)
            self._avail.discard(name)
            if name in self.all_channels:
                self.all_channels.remove(name)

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

    def _resample(self, name):
        item = self._raw.get(name) if name else None
        if item is None:
            return None
        return hold_resample(item[0], item[1], self.timestamps)

    # ---------------- 场景数据 ----------------
    def _a2l_unit_scales(self, arrays) -> dict:
        """A2L_Object_* 的位置/尺寸信号在不少文件里是“厘米”（DX=3000 表示 30m，Width=50 表示 0.5m），不是米。
        cfg.A2L_OBJ_UNIT = "auto"：最大 |DX| 超过有效范围，或典型宽度 >= 20，就判为厘米；"cm" / "m" 可强制。"""
        mode = getattr(cfg, "A2L_OBJ_UNIT", "auto")
        if mode == "auto":
            mx = float(np.nanmax(np.abs(arrays["lgt"]))) if arrays["lgt"].size else 0.0
            w = arrays["width"][arrays["width"] > 0]
            wm = float(np.median(w)) if w.size else 0.0
            mode = "cm" if (mx > cfg.OBJ_MAX_LGT or wm >= 20) else "m"
            self.report.append(f"  A2L_Object unit: {mode}  (auto: max|DX|={mx:.1f}, median width={wm:.2f})")
        else:
            self.report.append(f"  A2L_Object unit: {mode}  (forced by config)")
        if mode != "cm":
            return {}
        sc = dict(getattr(cfg, "A2L_OBJ_CM_SCALES", {}))
        for f_, v in sc.items():
            arrays[f_] = arrays[f_] * v
        return sc

    def _resolve_fusion_objects(self) -> dict[str, list]:
        """逐套尝试 cfg.OBJ_PROFILES（FusionObj / A2L_Object ...），选能解析到位置通道最多的一套。"""
        profiles = list(getattr(cfg, "OBJ_PROFILES", None) or [
            {"name": "FusionObj", "template": cfg.FUSION_OBJ_TEMPLATE, "base": 0, "fields": cfg.FUSION_OBJ_FIELDS}])
        forced = getattr(cfg, "OBJ_SOURCE", "auto")
        if forced != "auto":
            profiles = [p for p in profiles if p["name"] == forced] or profiles
        best, best_score, scores = None, 0, []
        for pf in profiles:
            base = pf.get("base", 0)
            names = {field: [self.resolve(pf["template"].format(i=i + base, field=suffix))
                             for i in range(cfg.MAX_OBJECTS)]
                     for field, suffix in pf["fields"].items()}
            score = sum(1 for a, b in zip(names.get("lat", []), names.get("lgt", [])) if a and b)
            scores.append(f"{pf['name']}={score}")
            if score > best_score:
                best, best_score = (pf, names), score
        self.report.append("object source candidates: " + ", ".join(scores))
        if not best:
            return {}
        self.obj_profile = best[0]["name"]
        return best[1]

    def _resolve_polys(self) -> dict[str, dict[str, dict]]:
        """每条曲线的 c0..c3/range/exist 都可以是候选列表（第 0 个 = gfx/Fusion 命名，后面是备用命名）。
        先按 c0 判定“用哪一套”，其余系数尽量取同一套，避免把两套信号混在一条曲线里。"""
        out: dict[str, dict[str, dict]] = {}
        for layer, spec in cfg.POLY_LAYERS.items():
            items = {}
            for label, it in spec["items"].items():
                c0 = it.get("c0")
                src = None
                if isinstance(c0, (list, tuple)):
                    src = next((i for i, c in enumerate(c0) if self.resolve(c)), None)
                nm = {}
                for k in ("range", "c0", "c1", "c2", "c3", "exist", "colour"):
                    cand = it.get(k)
                    got = None
                    if src is not None and isinstance(cand, (list, tuple)) and src < len(cand):
                        got = self.resolve(cand[src])
                    nm[k] = got or self.resolve(cand)
                if nm["c0"] and (nm["range"] or "default_range" in it):
                    items[label] = nm
            if items:
                out[layer] = items
        return out

    def _build_scene(self):
        avail = self._avail
        obj_tpl = {
            f: [tmpl.format(i=i) for i in range(1, cfg.MAX_OBJECTS + 1)]
            for f, tmpl in cfg.OBJ_FIELDS.items()
        }
        obj_channels = [c for cols in obj_tpl.values() for c in cols if c in avail]

        # Lane Lines 页：FusionLane 的各字段（按 gfx 的通道名解析，前缀 foton_socfunc_ 有没有都行）
        self.lane_names = []
        self.lane_name_map = {}
        for label, prefix in cfg.LANE_GROUPS.items():
            for attr in cfg.LANE_ATTRS:
                cands = [f"{prefix}.{attr}"]
                alt_p = getattr(cfg, "LANE_ALT_PREFIX", {}).get(label)
                alt_s = getattr(cfg, "LANE_ALT_ATTRS", {}).get(attr)
                if alt_p and alt_s:
                    cands.append(f"{alt_p}_{alt_s}")
                real = self.resolve(cands)
                if real:
                    self.lane_names.append(real)
                    self.lane_name_map[(label, attr)] = real

        try:
            fobj_names = self._resolve_fusion_objects()
        except Exception as e:      # 新增的 gfx 解析出任何问题都不影响打开文件
            fobj_names = {}
            self.report.append(f"FusionObj resolve FAILED: {e!r}")
        try:
            poly_names = self._resolve_polys()
        except Exception as e:
            poly_names = {}
            self.report.append(f"lane/traj resolve FAILED: {e!r}")
        fusion_channels = [n for lst in fobj_names.values() for n in lst if n]
        poly_channels = [n for items in poly_names.values() for nm in items.values() for n in nm.values() if n]

        scene_extra = [c for c in SCENE_SCALARS if c in avail]
        self.core_names = list(dict.fromkeys(self.lane_names + scene_extra))

        wanted = obj_channels + fusion_channels + poly_channels + self.core_names
        self._tick(f"reading {len(set(wanted))} channels ...")
        self.ensure_signals(wanted)
        self._tick("channels read")
        loaded = [self._raw[n] for n in dict.fromkeys(wanted) if n in self._raw]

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
        
        # grid = np.arange(t_min, t_max, self.dt, dtype=np.float64)
        if not self.is_asc:                      # 时间轴覆盖整段视频
            for gi, g in enumerate(self.mdf.groups):
                if any(ch.channel_type == 4 for ch in g.channels):
                    vt = self.mdf.get_master(gi)
                    if len(vt):
                        t_min, t_max = min(t_min, float(vt[0])), max(t_max, float(vt[-1]))
                    break
        grid = np.arange(t_min, t_max + self.dt, self.dt, dtype=np.float64)

        self.timestamps = grid if len(grid) else np.array([t_min], dtype=np.float64)
        n_frames = len(self.timestamps)

        # --- A2L_Object（障碍物明细表 / 3D 回退数据源） ---
        for field, cols in obj_tpl.items():
            scale = cfg.OBJ_SCALES.get(field, 1.0)
            mat = np.zeros((n_frames, cfg.MAX_OBJECTS), dtype=np.float64)
            for i, col in enumerate(cols):
                r = self._resample(col)
                if r is not None:
                    mat[:, i] = r * scale
            self.obj_arrays[field] = _clean(mat)

        # --- FusionObj（gfx 的 3D Rectangle） ---
        try:
            if fobj_names:
                arrays = {}
                for field in fobj_names:
                    scale = cfg.FUSION_OBJ_SCALES.get(field, 1.0)
                    mat = np.zeros((n_frames, cfg.MAX_OBJECTS), dtype=np.float64)
                    for i, nm in enumerate(fobj_names[field]):
                        r = self._resample(nm)
                        if r is not None:
                            mat[:, i] = r * scale
                    arrays[field] = _clean(mat)
                for field in cfg.FUSION_OBJ_FIELDS:         # 这套信号里没有的字段补 0，保证下游表格/3D 不缺键
                    arrays.setdefault(field, np.zeros((n_frames, cfg.MAX_OBJECTS)))
                asc_sc = {}
                if self.obj_profile == "A2L_Object":
                    asc_sc = self._a2l_unit_scales(arrays)
                if "length" not in fobj_names:              # 没有长度信号（A2L_Object）：点目标用 width，其余用默认车长
                    w = arrays["width"]
                    arrays["length"] = np.where(w <= cfg.POINT_OBJ_MAX_SIZE, w,
                                                float(getattr(cfg, "OBJ_DEFAULT_LENGTH", 4.5)))
                    # 这套信号的高度经常是 0：普通目标补一个默认高度，否则画出来是一张看不见的“纸片”
                    big = w > cfg.POINT_OBJ_MAX_SIZE
                    arrays["hei"] = np.where(big & (arrays["hei"] <= cfg.POINT_OBJ_MAX_HEI),
                                             float(getattr(cfg, "OBJ_DEFAULT_HEIGHT", 1.6)), arrays["hei"])
                lat, lgt = arrays["lat"], arrays["lgt"]
                arrays["act"] = (
                    ((np.abs(lat) >= cfg.OBJ_MIN_POS) | (np.abs(lgt) >= cfg.OBJ_MIN_POS))
                    & (np.abs(lgt) <= cfg.OBJ_MAX_LGT) & (np.abs(lat) <= cfg.OBJ_MAX_LAT)
                )
                if asc_sc:                                   # DBC 里取值范围两端的值 = 无效标记（raw=0 / 满量程），不当真实目标
                    for fld, bad in getattr(cfg, "A2L_OBJ_CM_INVALID", {}).items():
                        for v in bad:
                            arrays["act"] &= ~np.isclose(arrays[fld], v, atol=0.006)
                if getattr(cfg, "OBJ_REQUIRE_ID", False) or (
                        self.obj_profile == "A2L_Object" and getattr(cfg, "OBJ_A2L_REQUIRE_ID", True)):
                    arrays["act"] &= np.abs(arrays["id"]) > 0.5
                self.fobj_arrays = arrays
        except Exception as e:
            self.fobj_arrays = {}
            self.report.append(f"FusionObj build FAILED: {e!r}")

        # --- 车道 / 路沿 / 轨迹多项式 ---
        try:
            self._build_polys(poly_names, n_frames)
        except Exception as e:
            self.poly_arrays = {}
            self.lane_signs = {}
            self.report.append(f"lane/traj build FAILED: {e!r}")

        try:
            self._apply_obj_sign()
        except Exception as e:
            self.report.append(f"object sign check FAILED: {e!r}")

        # --- 标量矩阵（车道表 + 场景辅助量） ---
        cols = []
        kept = []
        for n in self.core_names:
            r = self._resample(n)
            if r is not None:
                cols.append(r)
                kept.append(n)
        self.core_names = kept
        self.core_matrix = np.column_stack(cols) if cols else np.zeros((n_frames, 0))

        # --- 有目标的帧 ---
        mask = np.zeros(n_frames, dtype=bool)
        if "dx" in self.obj_arrays:
            mask |= np.any((np.abs(self.obj_arrays["dx"]) > 0.1) | (np.abs(self.obj_arrays["dy"]) > 0.1), axis=1)
        if self.fobj_arrays:
            mask |= np.any(self.fobj_arrays["act"], axis=1)
        self.active_mask = mask

        self._tick("resampled, building report")
        self._make_report(fobj_names, poly_names)
        self._tick("done")

    # ---------------- 多项式 ----------------
    def _build_polys(self, poly_names, n_frames):
        for layer, items in poly_names.items():
            layer_out = {}
            for label, nm in items.items():
                spec = cfg.POLY_LAYERS[layer]["items"][label]
                arr = np.zeros((n_frames, 6), dtype=np.float64)
                rng = self._resample(nm["range"])
                if rng is None:
                    rng = np.full(n_frames, float(spec.get("default_range", 0.0)))
                exist = self._resample(nm["exist"])
                if exist is not None:
                    rng = np.where(exist > 0.5, rng, 0.0)
                arr[:, 0] = rng
                for k in range(4):
                    c = self._resample(nm[f"c{k}"])
                    if c is not None:
                        arr[:, 1 + k] = c
                colour = self._resample(nm["colour"])
                if colour is not None:
                    arr[:, 5] = colour
                layer_out[label] = _clean(arr)
            self.poly_arrays[layer] = layer_out
        self._apply_lane_signs()

    @staticmethod
    def _detect_sign(items, pair):
        """左线 C0 − 右线 C0 的中位数 > 0 说明系数“左为正”(= GL 的 y 方向)，否则“右为正”。"""
        if cfg.LANE_Y_SIGN in (1, -1):
            return int(cfg.LANE_Y_SIGN), "forced by config"
        if pair and pair[0] in items and pair[1] in items:
            L, R = items[pair[0]], items[pair[1]]
            ok = (L[:, 0] > 1.0) & (R[:, 0] > 1.0)
            d = (L[:, 1] - R[:, 1])[ok]
            d = d[np.abs(d) > 0.2]
            if d.size >= 5:
                med = float(np.median(d))
                return (1 if med > 0 else -1), f"auto: median(left C0 - right C0) = {med:+.2f} m over {d.size} frames"
        return None, "no usable left/right pair"

    def _apply_lane_signs(self):
        detected = {layer: self._detect_sign(items, cfg.POLY_LAYERS[layer].get("lr_pair"))
                    for layer, items in self.poly_arrays.items()}
        global_sign = next((s for s, _ in detected.values() if s is not None), None)
        for layer, items in self.poly_arrays.items():
            s, how = detected[layer]
            if s is None:
                if global_sign is not None:
                    s, how = global_sign, f"{how}; use sign of other lane layer"
                else:
                    s, how = int(cfg.LANE_Y_SIGN_DEFAULT), f"{how}; fallback LANE_Y_SIGN_DEFAULT"
            self.lane_signs[layer] = s
            for arr in items.values():
                arr[:, 1:5] *= s
            self.report.append(f"  lane sign [{layer}]: y_gl = {s:+d} * poly  ({how})")

    def _apply_obj_sign(self):
        """障碍物 PosnLat 的左右符号。校验方法：取本车道内的障碍物(|lat|<2m)，看它的横向位置和"该纵向距离处的车道中心线"
        是同向还是反向变化（弯道/自车偏离车道中心时二者必然同向）。中心线已经是 GL 坐标(左为正)。
        证据不充分(样本少或相关性弱)时保持默认 +1，不乱翻。"""
        f = self.fobj_arrays
        if not f:
            return
        forced = getattr(cfg, "OBJ_LAT_SIGN", 1)
        if forced in (1, -1):
            s, how = int(forced), "forced by config"
        else:
            s, how = 1, "default (no usable evidence)"
            items = self.poly_arrays.get("fusion_lane", {})
            if "ClsLe" in items and "ClsRi" in items:
                L, R = items["ClsLe"], items["ClsRi"]
                x = np.clip(f["lgt"], 0.0, None)

                def poly(A):
                    return A[:, 1:2] + A[:, 2:3] * x + A[:, 3:4] * x ** 2 + A[:, 4:5] * x ** 3

                left, right = poly(L), poly(R)
                width = left - right
                center = (left + right) / 2.0
                reach = np.minimum(L[:, 0], R[:, 0])[:, None]
                ok = (f["act"] & (x > 3.0) & (x < reach) & (np.abs(f["lat"]) < 2.0)
                      & (width > 2.5) & (width < 5.5) & (np.abs(center) < 4.0))
                n = int(ok.sum())
                if n >= 300:
                    prod = (f["lat"] * center)[ok]
                    ratio = float(prod.sum() / max(np.abs(prod).sum(), 1e-9))
                    if abs(ratio) > 0.4:
                        s = 1 if ratio > 0 else -1
                        how = f"auto: corr(lat, lane center) ratio={ratio:+.2f} over {n} samples"
                    else:
                        how = f"auto: evidence weak (ratio={ratio:+.2f}, n={n}) -> keep +1"
                else:
                    how = f"auto: too few in-lane samples (n={n}) -> keep +1"
        self.obj_lat_sign = s
        if s == -1:
            f["lat"] = -f["lat"]
        self.report.append(f"  object lat sign: y_gl = {s:+d} * PosnLat  ({how})")

    # ---------------- 诊断 ----------------
    def _make_report(self, fobj_names, poly_names):
        rep = []
        if fobj_names:
            parts = []
            for field, lst in fobj_names.items():
                parts.append(f"{field} {sum(1 for n in lst if n)}/{cfg.MAX_OBJECTS}")
            rep.append(f"Objects [{self.obj_profile}]: " + ", ".join(parts))
            fa = self.fobj_arrays
            if fa:
                act = fa["act"]
                n_act = int(np.any(act, axis=1).sum())
                line = f"  object frames with active targets: {n_act}/{self.total_frames}"
                if act.any():
                    line += (f" | lgt {fa['lgt'][act].min():.1f}~{fa['lgt'][act].max():.1f} m"
                             f" lat {fa['lat'][act].min():.1f}~{fa['lat'][act].max():.1f} m"
                             f" width~{np.median(fa['width'][act]):.2f} hei~{np.median(fa['hei'][act]):.2f}")
                else:
                    raw_l = np.nanmax(np.abs(fa['lgt'])) if fa['lgt'].size else 0
                    raw_a = np.nanmax(np.abs(fa['lat'])) if fa['lat'].size else 0
                    line += (f"  !! 没有任何“有效目标”：max|DX|={raw_l:.2f} max|DY|={raw_a:.2f}"
                             f"（有效范围 |lgt|<={cfg.OBJ_MAX_LGT}, |lat|<={cfg.OBJ_MAX_LAT}, 位置>={cfg.OBJ_MIN_POS}；"
                             "全是 0 说明这个文件里障碍物信号本身没有值）")
                rep.append(line)
            sample = next((n for n in fobj_names["lat"] if n), None)
            if sample:
                rep.append(f"  e.g. channel name in file: {sample}")
        else:
            rep.append("Objects: NOT FOUND in this MF4 -> no obstacles drawn "
                       f"(expected e.g. {cfg.FUSION_OBJ_TEMPLATE.format(i=0, field=cfg.FUSION_OBJ_FIELDS['lat'])} "
                       "or A2L_Object_DY_1 / A2L_Object_DX_1)")
        for layer, spec in cfg.POLY_LAYERS.items():
            got = list(poly_names.get(layer, {}))
            miss = [k for k in spec["items"] if k not in got]
            line = f"{layer}: {len(got)}/{len(spec['items'])} lines"
            if got:
                line += f"  [source: {poly_names[layer][got[0]]['c0']}]"
            if miss:
                line += f"  (missing: {', '.join(miss)})"
            rep.append(line)
        self.report = rep + self.report
        for ln in self.report:
            print("[MF4SceneData]", ln)

    @property
    def summary(self) -> str:
        fo = f"Obj[{self.obj_profile}] ✓" if self.fobj_arrays else "Obj ✗"
        lanes = " ".join(f"{k}:{len(v)}" for k, v in self.poly_arrays.items()) or "no lane polys"
        return f"{fo} | {lanes}"

    # ---------------- 帧访问 ----------------
    @property
    def total_frames(self) -> int:
        return len(self.timestamps)

    def get_frame(self, idx: int):
        idx = int(np.clip(idx, 0, max(0, self.total_frames - 1)))
        t = float(self.timestamps[idx])
        objs = {k: v[idx] for k, v in self.obj_arrays.items()}
        objs.update({"f_" + k: v[idx] for k, v in self.fobj_arrays.items()})
        scalars = dict(zip(self.core_names, self.core_matrix[idx].tolist()))
        return t, objs, scalars

    def get_polys(self, idx: int) -> dict:
        idx = int(np.clip(idx, 0, max(0, self.total_frames - 1)))
        return {layer: {label: arr[idx] for label, arr in items.items()}
                for layer, items in self.poly_arrays.items()}

    def close(self):
        try:
            self.mdf.close()
        except Exception:
            pass
    # ===== 绝对时间 + 视频帧时间 =====
    _init_orig = __init__

    def __init__(self, *args, **kwargs):
        self._init_orig(*args, **kwargs)
        from datetime import datetime
        self.start_time, self.video_t = None, None
        if not self.is_asc:
            try:
                st = self.mdf.header.start_time
                self.start_time = (st.astimezone() if st.tzinfo else st).replace(tzinfo=None)
                for gi, g in enumerate(self.mdf.groups):
                    if any(ch.channel_type == 4 for ch in g.channels):   # 视频同步通道
                        self.video_t = np.asarray(self.mdf.get_master(gi), float)
                        break
            except Exception as e:
                print("读取时间信息失败:", e)
        if self.start_time is None:                                     # ASC：用文件名时间
            m = re.search(r"\d{4}-\d\d-\d\d_\d\d-\d\d-\d\d", self.mf4_path.name)
            if m:
                self.start_time = datetime.strptime(m.group(), "%Y-%m-%d_%H-%M-%S")

    def abs_str(self, t):
        from datetime import timedelta
        if self.start_time is None:
            return ""
        return (self.start_time + timedelta(seconds=float(t))).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
    

class MF4LoaderWorker(QtCore.QThread):
    loaded = Signal(object)
    failed = Signal(str)
    progress = Signal(str)

    def __init__(self, path: Path, dt: float = cfg.BASE_DT, dbc_path=None):
        super().__init__()
        self.path = Path(path)
        self.dt = dt
        self.dbc_path = dbc_path

    def run(self):
        try:
            self.loaded.emit(MF4SceneData(self.path, self.dt, progress=self.progress.emit, dbc_path=self.dbc_path))
        except Exception as e:
            self.failed.emit(str(e))