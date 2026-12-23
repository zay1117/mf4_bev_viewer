# calc_3d.py —— Watch list 的“计算量 / 虚拟信号”：表达式引擎 + 编辑对话框
# 计算量只存在于内存（和一个 json 定义文件里），不会写入 MF4 / ASC。
import ast
import builtins
import numpy as np
from qt_compat import QtWidgets, QtCore, QtGui, pg
import config_3d as cfg

PREFIX = "calc."                    # 计算量的通道名前缀（方便在通道浏览器里搜 calc. 找到全部）


class CalcError(Exception):
    pass


# --------------------------------------------------------------------------------------
#  表达式引擎
#  所有变量统一重采样到“帧网格”(data.timestamps，默认 20Hz) 上，所以 prev(x) 就是“上一帧的 x”。
# --------------------------------------------------------------------------------------
def _prev(x, n=1):
    x = np.asarray(x, dtype=np.float64)
    n = int(n)
    if n <= 0 or x.size == 0:
        return x.copy()
    n = min(n, x.size)
    out = np.empty_like(x)
    out[:n] = x[0]
    out[n:] = x[:-n]
    return out


def _ma(x, n=5):
    """移动平均（窗口 n 帧，因果：只用当前和之前的帧）"""
    x = np.asarray(x, dtype=np.float64)
    n = max(1, int(n))
    c = np.cumsum(np.insert(x, 0, 0.0))
    idx = np.arange(1, x.size + 1)
    lo = np.maximum(idx - n, 0)
    return (c[idx] - c[lo]) / (idx - lo)


def _make_env(dt, t):
    n = t.size

    def diff(x):
        x = np.asarray(x, dtype=np.float64)
        return x - _prev(x)

    def d(x):
        return diff(x) / dt

    def integ(x):
        return np.cumsum(np.asarray(x, dtype=np.float64)) * dt

    def lpf(x, tau=0.5):
        x = np.asarray(x, dtype=np.float64)
        a = dt / (float(tau) + dt)
        y = np.empty_like(x)
        acc = x[0] if x.size else 0.0
        for i in range(x.size):
            acc += a * (x[i] - acc)
            y[i] = acc
        return y

    def rising(x):
        x = np.asarray(x, dtype=np.float64)
        return ((x > 0.5) & (_prev(x) <= 0.5)).astype(np.float64)

    def falling(x):
        x = np.asarray(x, dtype=np.float64)
        return ((x <= 0.5) & (_prev(x) > 0.5)).astype(np.float64)

    def hold_nonzero(x):
        """遇到 0 时保持上一个非 0 值"""
        x = np.asarray(x, dtype=np.float64)
        idx = np.where(x != 0, np.arange(x.size), 0)
        np.maximum.accumulate(idx, out=idx)
        return x[idx]

    env = dict(
        t=t, dt=dt, n=n, idx=np.arange(n, dtype=np.float64), pi=np.pi, nan=np.nan, inf=np.inf, np=np,
        prev=_prev, diff=diff, d=d, integ=integ, ma=_ma, lpf=lpf,
        rising=rising, falling=falling, hold_nonzero=hold_nonzero,
        abs=np.abs, sqrt=np.sqrt, sin=np.sin, cos=np.cos, tan=np.tan, atan=np.arctan, atan2=np.arctan2,
        hypot=np.hypot, exp=np.exp, log=np.log, log10=np.log10, sign=np.sign, floor=np.floor, ceil=np.ceil,
        round=np.round, power=np.power, minimum=np.minimum, maximum=np.maximum, clip=np.clip, where=np.where,
        deg=np.degrees, rad=np.radians, mean=np.mean, zeros=np.zeros, ones=np.ones,
        isnan=np.isnan,
    )
    return env


_SAFE_BUILTINS = {k: getattr(builtins, k)
                  for k in ("range", "len", "float", "int", "bool", "enumerate", "zip", "sum", "list", "tuple")}
_BAD_NODES = (ast.Import, ast.ImportFrom, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Global,
              ast.Nonlocal, ast.Delete, ast.With, ast.Try, ast.While, ast.Lambda, ast.AsyncFor, ast.Await,
              ast.Raise, ast.Assert)


def _check_ast(tree):
    for node in ast.walk(tree):
        if isinstance(node, _BAD_NODES):
            raise CalcError(f"不支持的语法: {type(node).__name__}（只支持赋值 / 表达式 / if / for）")
        if isinstance(node, ast.Attribute) and node.attr.startswith("_"):
            raise CalcError("不允许访问以 _ 开头的属性")
        if isinstance(node, ast.Name) and node.id.startswith("__"):
            raise CalcError("不允许使用以 __ 开头的名字")


def evaluate(data, expr: str, variables: dict[str, str]) -> np.ndarray:
    """expr：一行表达式，或多行代码（最后一行是表达式，或把结果赋给 result）。
    variables：别名 -> 通道名。返回长度 == data.total_frames 的 float64 数组。"""
    if data is None or data.total_frames == 0:
        raise CalcError("还没有加载数据")
    expr = (expr or "").strip()
    if not expr:
        raise CalcError("表达式为空")
    t = data.timestamps
    env = _make_env(float(data.dt), t)

    names = {}
    for alias, ch in variables.items():
        alias, ch = alias.strip(), (ch or "").strip()
        if not alias:
            continue
        if not alias.isidentifier() or alias in env:
            raise CalcError(f"变量名 “{alias}” 不合法或和内置函数重名")
        if not ch:
            raise CalcError(f"变量 {alias} 还没有选择通道")
        real = data.resolve(ch)
        if real is None:
            raise CalcError(f"变量 {alias}：文件里找不到通道 “{ch}”")
        names[alias] = real
    data.ensure_signals(list(names.values()))
    for alias, real in names.items():
        arr = data._resample(real)
        if arr is None:
            raise CalcError(f"变量 {alias}：通道 “{real}” 不是数值信号")
        env[alias] = arr

    def s(name):                     # s("通道名")：不用声明变量，直接按名字取
        real = data.resolve(name)
        if real is None:
            raise CalcError(f"s(): 找不到通道 “{name}”")
        data.ensure_signals([real])
        arr = data._resample(real)
        if arr is None:
            raise CalcError(f"s(): “{real}” 不是数值信号")
        return arr
    env["s"] = s

    try:
        tree = ast.parse(expr, mode="exec")
    except SyntaxError as e:
        raise CalcError(f"语法错误（第 {e.lineno} 行）: {e.msg}")
    _check_ast(tree)
    body = tree.body
    if not body:
        raise CalcError("表达式为空")
    last = body[-1]
    final_expr = None
    if isinstance(last, ast.Expr):
        final_expr = ast.Expression(last.value)
        body = body[:-1]
    g = {"__builtins__": _SAFE_BUILTINS}
    g.update(env)
    try:
        with np.errstate(all="ignore"):
            if body:
                exec(compile(ast.Module(body, type_ignores=[]), "<calc>", "exec"), g)
            if final_expr is not None:
                res = eval(compile(final_expr, "<calc>", "eval"), g)
            elif "result" in g:
                res = g["result"]
            else:
                raise CalcError("最后一行请写成表达式，或把结果赋给变量 result")
    except CalcError:
        raise
    except Exception as e:
        raise CalcError(f"{type(e).__name__}: {e}")

    try:
        res = np.asarray(res, dtype=np.float64)
    except Exception:
        raise CalcError("结果不是数值（或数组）")
    if res.ndim == 0:
        res = np.full(t.size, float(res))
    if res.shape != t.shape:
        raise CalcError(f"结果长度 {res.shape} 与帧数 {t.shape} 不一致")
    res = np.where(np.isfinite(res), res, np.nan)
    return res


# --------------------------------------------------------------------------------------
#  编辑对话框
# --------------------------------------------------------------------------------------
TEMPLATES = [
    ("— 常用模板 —", None, None),
    ("相加  a + b", "a + b", 2),
    ("相减  a - b", "a - b", 2),
    ("按比例缩放  a * 0.01", "a * 0.01", 1),
    ("单位换算  m/s → km/h", "a * 3.6", 1),
    ("与上一帧的差  a - prev(a)", "a - prev(a)", 1),
    ("变化率  d(a)  (单位/秒)", "d(a)", 1),
    ("累积积分  integ(a)", "integ(a)", 1),
    ("移动平均  ma(a, 5)", "ma(a, 5)", 1),
    ("一阶低通  lpf(a, 0.5)", "lpf(a, 0.5)", 1),
    ("两点距离  hypot(a, b)", "hypot(a, b)", 2),
    ("碰撞时间 TTC  纵向距离/接近速度", "where(b < -0.1, a / -b, nan)", 2),
    ("条件  a>10 且 b<0", "((a > 10) & (b < 0)) * 1.0", 2),
    ("上升沿  rising(a)", "rising(a)", 1),
    ("多行代码示例", "k = 0.01\nbase = a * k\nbase - prev(base)", 1),
]

HELP = (
    "<b>变量</b>：上表每行 别名=通道，表达式里直接写别名；也可 s(\"通道名\")。 "
    "<b>内置</b>：t(时间数组) dt(帧间隔秒) n(总帧数) idx(帧号数组) pi nan<br>"
    "<b>函数</b>：prev(x,n=1)上n帧 diff(x)与上帧差 d(x)变化率 integ(x)积分 ma(x,n)滑动平均 lpf(x,tau)低通 "
    "rising/falling(x)边沿 hold_nonzero(x) abs sqrt sin cos atan2 hypot exp log sign floor round "
    "minimum maximum clip where deg rad<br>"
    "<b>多行</b>：支持赋值/if/for，最后一行写表达式，或把结果赋给 result。计算在 {hz:.0f}Hz 帧网格上进行，结果不写入文件。"
)


class _ChannelDelegate(QtWidgets.QStyledItemDelegate):
    def __init__(self, names, parent=None):
        super().__init__(parent)
        self._names = names

    def createEditor(self, parent, option, index):
        ed = QtWidgets.QLineEdit(parent)
        comp = QtWidgets.QCompleter(self._names, ed)
        comp.setCaseSensitivity(QtCore.Qt.CaseSensitivity.CaseInsensitive)
        comp.setFilterMode(QtCore.Qt.MatchFlag.MatchContains)
        comp.setMaxVisibleItems(15)
        ed.setCompleter(comp)
        return ed


class CalcDialog(QtWidgets.QDialog):
    def __init__(self, parent, data, preset_channels=None, edit=None, taken_names=(), current_time=None):
        super().__init__(parent)
        self.data = data
        self.edit_name = edit["name"] if edit else None
        self._taken = set(taken_names)
        self._values = None
        self._cur_t = current_time
        self.setWindowTitle("计算量 (Calculated signal)" + (" - 编辑" if edit else " - 新建"))
        self.resize(820, 700)
        lay = QtWidgets.QVBoxLayout(self)

        # ---- 名称 ----
        r = QtWidgets.QHBoxLayout()
        r.addWidget(QtWidgets.QLabel("名称："))
        self.ed_name = QtWidgets.QLineEdit()
        self.ed_name.setPlaceholderText(f"例如 ttc_front   （自动加前缀 {PREFIX}）")
        r.addWidget(self.ed_name, 1)
        lay.addLayout(r)

        # ---- 变量表 ----
        lay.addWidget(QtWidgets.QLabel("<b>① 变量</b>（别名 → 通道；通道格可输入搜索，也可用下面按钮从列表选中的信号添加）"))
        self.tbl = QtWidgets.QTableWidget(0, 2)
        self.tbl.setHorizontalHeaderLabels(["别名", "通道"])
        self.tbl.verticalHeader().setVisible(False)
        self.tbl.horizontalHeader().setSectionResizeMode(1, QtWidgets.QHeaderView.ResizeMode.Stretch)
        self.tbl.setColumnWidth(0, 80)
        self.tbl.setMaximumHeight(170)
        names = list(data.all_channels)
        self.tbl.setItemDelegateForColumn(1, _ChannelDelegate(names, self.tbl))
        self.tbl.itemChanged.connect(lambda *_: self._schedule())
        lay.addWidget(self.tbl)
        r = QtWidgets.QHBoxLayout()
        b_sel = QtWidgets.QPushButton("＋ 从当前选中的信号添加")
        b_sel.setToolTip("把通道浏览器 / Watch list 里高亮选中的信号依次加成变量 a, b, c ...")
        b_sel.clicked.connect(self._add_from_parent_selection)
        b_add = QtWidgets.QPushButton("＋ 空变量")
        b_add.clicked.connect(lambda: self._add_var())
        b_del = QtWidgets.QPushButton("－ 删除选中变量")
        b_del.clicked.connect(self._del_var)
        for b in (b_sel, b_add, b_del):
            r.addWidget(b)
        r.addStretch(1)
        lay.addLayout(r)

        # ---- 表达式 ----
        r = QtWidgets.QHBoxLayout()
        r.addWidget(QtWidgets.QLabel("<b>② 表达式 / 代码</b>"))
        self.cmb_tpl = QtWidgets.QComboBox()
        for label, _, _ in TEMPLATES:
            self.cmb_tpl.addItem(label)
        self.cmb_tpl.activated.connect(self._apply_template)
        r.addWidget(self.cmb_tpl)
        r.addStretch(1)
        lay.addLayout(r)
        self.ed_expr = QtWidgets.QPlainTextEdit()
        self.ed_expr.setFont(QtGui.QFontDatabase.systemFont(QtGui.QFontDatabase.SystemFont.FixedFont))
        self.ed_expr.setPlaceholderText("a - prev(a)        # 与上一帧的差\n或多行代码，最后一行是表达式 / 赋给 result")
        self.ed_expr.setFixedHeight(110)
        self.ed_expr.textChanged.connect(self._schedule)
        lay.addWidget(self.ed_expr)
        hl = QtWidgets.QLabel(HELP.format(hz=1.0 / max(float(data.dt), 1e-6)))
        hl.setWordWrap(True)
        hl.setStyleSheet("color:#9aa; font-size:11px;")
        lay.addWidget(hl)

        # ---- 预览 ----
        lay.addWidget(QtWidgets.QLabel("<b>③ 实时预览</b>"))
        self.lbl_status = QtWidgets.QLabel("")
        self.lbl_status.setWordWrap(True)
        lay.addWidget(self.lbl_status)
        self.plot = pg.PlotWidget()
        self.plot.setMinimumHeight(170)
        self.plot.showGrid(x=True, y=True, alpha=0.25)
        self.curve = self.plot.plot(pen=pg.mkPen("#00e5ff", width=1.6), connect="finite")
        self.tline = pg.InfiniteLine(angle=90, pen=pg.mkPen("#ffcc00", width=1))
        self.plot.addItem(self.tline)
        lay.addWidget(self.plot, 1)

        # ---- 按钮 ----
        bb = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.StandardButton.Ok |
                                        QtWidgets.QDialogButtonBox.StandardButton.Cancel)
        self.btn_ok = bb.button(QtWidgets.QDialogButtonBox.StandardButton.Ok)
        self.btn_ok.setText("确定并加入 Watch")
        bb.accepted.connect(self._accept)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)

        self._timer = QtCore.QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(250)
        self._timer.timeout.connect(self._refresh)

        if edit:
            self.ed_name.setText(edit["name"][len(PREFIX):] if edit["name"].startswith(PREFIX) else edit["name"])
            for a, ch in edit["vars"].items():
                self._add_var(a, ch)
            self.ed_expr.setPlainText(edit["expr"])
        else:
            for ch in (preset_channels or []):
                self._add_var(None, ch)
            if self.tbl.rowCount() == 0:
                self._add_var()
            self.ed_expr.setPlainText("a" if self.tbl.rowCount() == 1 else "a + b")
        self._parent_selection = None
        self._refresh()

    # ----- 变量表 -----
    def _next_alias(self):
        used = {self.tbl.item(r, 0).text() for r in range(self.tbl.rowCount()) if self.tbl.item(r, 0)}
        for c in "abcdefghijklmnopqrstuvwxyz":
            if c not in used and c not in ("t", "n", "d", "s"):
                return c
        i = 1
        while f"v{i}" in used:
            i += 1
        return f"v{i}"

    def _add_var(self, alias=None, channel=""):
        self.tbl.blockSignals(True)
        r = self.tbl.rowCount()
        self.tbl.insertRow(r)
        self.tbl.setItem(r, 0, QtWidgets.QTableWidgetItem(alias or self._next_alias()))
        it = QtWidgets.QTableWidgetItem(channel)
        it.setToolTip(channel)
        self.tbl.setItem(r, 1, it)
        self.tbl.blockSignals(False)
        self._schedule()

    def _del_var(self):
        for r in sorted({i.row() for i in self.tbl.selectedIndexes()}, reverse=True):
            self.tbl.removeRow(r)
        self._schedule()

    def set_selection_provider(self, fn):
        self._parent_selection = fn

    def _add_from_parent_selection(self):
        chans = self._parent_selection() if self._parent_selection else []
        have = {self.tbl.item(r, 1).text() for r in range(self.tbl.rowCount())}
        added = 0
        for ch in chans:
            if ch in have:
                continue
            # 优先填到空行
            empty = next((r for r in range(self.tbl.rowCount()) if not self.tbl.item(r, 1).text().strip()), None)
            if empty is not None:
                self.tbl.blockSignals(True)
                self.tbl.item(empty, 1).setText(ch)
                self.tbl.item(empty, 1).setToolTip(ch)
                self.tbl.blockSignals(False)
            else:
                self._add_var(None, ch)
            added += 1
        if not added:
            self.lbl_status.setText("<span style='color:#ffb74d'>没有可添加的选中信号：先在通道浏览器或 Watch list 里点选信号</span>")
        self._schedule()

    def _apply_template(self, idx):
        label, expr, need = TEMPLATES[idx]
        if expr is None:
            return
        self.ed_expr.setPlainText(expr)
        while self.tbl.rowCount() < (need or 1):
            self._add_var()
        self.cmb_tpl.setCurrentIndex(0)

    # ----- 计算 / 预览 -----
    def _schedule(self):
        if hasattr(self, "_timer"):
            self._timer.start()

    def variables(self) -> dict:
        out = {}
        for r in range(self.tbl.rowCount()):
            a = self.tbl.item(r, 0).text().strip()
            c = self.tbl.item(r, 1).text().strip()
            if a or c:
                out[a] = c
        return out

    def _refresh(self):
        self._values = None
        try:
            vals = evaluate(self.data, self.ed_expr.toPlainText(), self.variables())
        except CalcError as e:
            self.lbl_status.setText(f"<span style='color:#ff6e6e'>✗ {e}</span>")
            self.curve.setData([], [])
            self.btn_ok.setEnabled(False)
            return
        self._values = vals
        fin = vals[np.isfinite(vals)]
        if fin.size:
            msg = (f"<span style='color:#69f0ae'>✓ 通过</span>  帧数 {vals.size}，有效 {fin.size}  |  "
                   f"min {fin.min():.6g}  max {fin.max():.6g}  mean {fin.mean():.6g}")
            if self._cur_t is not None:
                i = int(np.clip(np.searchsorted(self.data.timestamps, self._cur_t) - 0, 0, vals.size - 1))
                msg += f"  |  当前帧值 {vals[i]:.6g}"
        else:
            msg = "<span style='color:#ffb74d'>✓ 语法通过，但结果全是 NaN / 空（检查变量是否都有数据）</span>"
        self.lbl_status.setText(msg)
        self.curve.setData(self.data.timestamps, vals)
        if self._cur_t is not None:
            self.tline.setValue(self._cur_t)
        self.btn_ok.setEnabled(True)

    def _accept(self):
        raw = self.ed_name.text().strip()
        if not raw:
            self.lbl_status.setText("<span style='color:#ff6e6e'>✗ 请先填写名称</span>")
            self.ed_name.setFocus()
            return
        name = raw if raw.startswith(PREFIX) else PREFIX + raw
        if name != self.edit_name and name in self._taken:
            self.lbl_status.setText(f"<span style='color:#ff6e6e'>✗ 名称 {name} 已存在</span>")
            return
        if name in self.data._avail and name not in getattr(self.data, "virtual", {}):
            self.lbl_status.setText(f"<span style='color:#ff6e6e'>✗ 名称 {name} 和文件里的通道重名</span>")
            return
        self._refresh()
        if self._values is None:
            return
        self.result_def = dict(name=name, expr=self.ed_expr.toPlainText().strip(),
                               vars={a: c for a, c in self.variables().items() if a},
                               values=self._values)
        self.accept()