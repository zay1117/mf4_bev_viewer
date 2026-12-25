# export_3d.py —— 截取一段数据（MF4 / ASC）导出成新文件，可同时导出对应的视频片段，方便分段分析
#
#  MF4 ：用 asammdf 的 cut() 按时间裁剪，全部通道都保留（不只是 Watch list 里的）。
#  ASC ：按时间过滤报文行，文件头原样保留。
#  视频：如果视频窗口里已经打开了视频，可勾选“同时导出视频片段”（OpenCV 重新编码为 MJPG 的 avi）。
#  时间轴：默认“保持原时间轴”（导出文件里的时间还是原来的 t，方便和原文件互相对照）；
#          勾选“时间从 0 开始”则导出文件从 0 起。无论哪种，导出的视频片段会自动登记为新文件对应的视频（offset 已算好），
#          用新文件打开视频窗口时直接是对齐的。
import json
import os
import re
import subprocess
import sys
from pathlib import Path
import cv2

import numpy as np
from qt_compat import QtWidgets, QtCore, QtGui, Signal

SETTINGS_FILE = Path.home() / ".mf4_viewer_export.json"


def _settings() -> dict:
    try:
        return json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_settings(d: dict):
    try:
        SETTINGS_FILE.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception:
        pass


def _fmt_t(x: float) -> str:
    return f"{x:.2f}".rstrip("0").rstrip(".").replace("-", "m")


# ----------------------------------------------------------------------------------
class ExportWorker(QtCore.QThread):
    progress = Signal(int, str)          # 百分比, 文字
    done = Signal(object)                # dict(result)
    failed = Signal(str)

    def __init__(self, job: dict):
        super().__init__()
        self.job = job
        self._cancel = False

    def cancel(self):
        self._cancel = True

    def run(self):
        try:
            j = self.job
            res = {"data_path": j["dst"]}
            if j["src"].suffix.lower() == ".asc":
                self._export_asc(j)
            else:
                self._export_mf4(j)
            if self._cancel:
                self._cleanup(j)
                self.failed.emit("已取消")
                return
            if j.get("video"):
                clip = self._export_video(j)
                if clip:
                    res["video_path"] = str(clip)
                    res["video_offset"] = j["t0"] if j["keep_time"] else 0.0
            if self._cancel:
                self._cleanup(j)
                self.failed.emit("已取消")
                return
            res["size"] = os.path.getsize(j["dst"])
            self.done.emit(res)
        except Exception as e:
            import traceback
            traceback.print_exc()
            self._cleanup(self.job)
            self.failed.emit(f"{type(e).__name__}: {e}")

    @staticmethod
    def _cleanup(j):
        try:
            Path(j["dst"]).unlink(missing_ok=True)
        except Exception:
            pass

    # ---- MF4 ----
    def _export_mf4(self, j):
        from asammdf import MDF
        self.progress.emit(3, "打开源文件 ...")
        with MDF(j["src"]) as mdf:
            self.progress.emit(10, "按时间裁剪（所有通道）...")
            cut = mdf.cut(start=j["t0"], stop=j["t1"], whence=0, include_ends=True,
                          time_from_zero=not j["keep_time"])
            self.progress.emit(60, "写入新文件 ...")
            try:
                saved = cut.save(str(j["dst"]), overwrite=True)
            finally:
                cut.close()
        saved = Path(saved) if saved else Path(j["dst"])
        if saved != Path(j["dst"]) and saved.exists():        # asammdf 可能改了扩展名大小写，统一成用户指定的名字
            os.replace(saved, j["dst"])
        self.progress.emit(85 if j.get("video") else 100, "MF4 已写出")

    # ---- ASC ----
    _TS = re.compile(r"^(\s*)(\d+\.\d+)(\s.*)$")

    def _export_asc(self, j):
        t0, t1, keep = j["t0"], j["t1"], j["keep_time"]
        total = max(1, os.path.getsize(j["src"]))
        read = 0
        n = 0
        with open(j["src"], "r", errors="ignore") as fi, open(j["dst"], "w", newline="") as fo:
            for line in fi:
                read += len(line) + 1
                m = self._TS.match(line)
                if m is None:
                    fo.write(line if line.endswith("\n") else line + "\n")      # 文件头 / 注释行原样保留
                    continue
                t = float(m.group(2))
                if t < t0:
                    continue
                if t > t1:
                    break
                if not keep:
                    line = f"{m.group(1)}{t - t0:.6f}{m.group(3)}\n"
                fo.write(line if line.endswith("\n") else line + "\n")
                n += 1
                if n % 5000 == 0:
                    self.progress.emit(min(85, int(read * 85 / total)), f"已写出 {n} 行报文 ...")
        self.progress.emit(85 if j.get("video") else 100, f"ASC 已写出（{n} 行报文）")

    # ---- 视频 ----
    def _export_video(self, j):
        import cv2
        v = j["video"]
        cap = cv2.VideoCapture(str(v["path"]))
        if not cap.isOpened():
            raise RuntimeError(f"无法打开视频 {v['path']}")
        fps = v["fps"]
        n_total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        f0 = max(0, int(np.floor((j["t0"] - v["offset"]) * fps)))
        f1 = int(np.ceil((j["t1"] - v["offset"]) * fps))
        if n_total:
            f1 = min(f1, n_total - 1)
        if f1 < f0:
            cap.release()
            self.progress.emit(100, "所选时间段不在视频范围内，未导出视频")
            return None
        w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
        h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
        clip = Path(j["dst"]).with_name(Path(j["dst"]).stem + "_" + Path(v["path"]).stem + ".avi")
        wr = cv2.VideoWriter(str(clip), cv2.VideoWriter_fourcc(*"MJPG"), fps, (w, h))
        if not wr.isOpened():
            cap.release()
            raise RuntimeError("无法创建视频文件（编码器不可用）")
        cap.set(cv2.CAP_PROP_POS_FRAMES, f0)
        cnt = f1 - f0 + 1
        for k in range(cnt):
            if self._cancel:
                break
            ok, frame = cap.read()
            if not ok:
                break
            wr.write(frame)
            if k % 20 == 0:
                self.progress.emit(85 + int(14 * k / cnt), f"导出视频 {k}/{cnt} 帧 ...")
        wr.release()
        cap.release()
        # 新视频第 0 帧 = 原视频第 f0 帧，对应原数据时刻 f0/fps + offset（可能略早于 t0，不超过 1 帧）
        # 登记给新数据文件的 offset 要用这个精确值，保证帧对帧不偏
        j["t0_video_exact"] = f0 / fps + v["offset"]
        return clip

    def _export_video(self, j):
        v = j["video"]
        ft = v["ft"]
        f0 = int(np.searchsorted(ft, j["t0"]))
        f1 = int(np.searchsorted(ft, j["t1"], side="right")) - 1
        if f1 <= f0:
            return None
        cap = cv2.VideoCapture(str(v["path"]))
        size = (int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)), int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT)))
        clip = Path(j["dst"]).with_name(Path(j["dst"]).stem + "_" + Path(v["path"]).stem + ".avi")
        fps = (f1 - f0) / (ft[f1] - ft[f0])
        wr = cv2.VideoWriter(str(clip), cv2.VideoWriter_fourcc(*"MJPG"), fps, size)
        cap.set(cv2.CAP_PROP_POS_FRAMES, f0)
        for k in range(f1 - f0 + 1):
            ok, frame = cap.read()
            if not ok or self._cancel:
                break
            wr.write(frame)
        wr.release()
        cap.release()
        j["t0_video_exact"] = float(ft[f0])
        return clip


# ----------------------------------------------------------------------------------
class ExportDialog(QtWidgets.QDialog):
    """info: dict(src, t_min, t_max, t_cur, dt, video=None|{path,fps,offset})"""
    exported = Signal(object)

    def __init__(self, parent, info: dict):
        super().__init__(parent)
        self.info = info
        self.src = Path(info["src"])
        self._worker = None
        self.setWindowTitle("截取并导出一段数据 (Export segment)")
        self.resize(640, 0)
        S = _settings()
        lay = QtWidgets.QVBoxLayout(self)
        lay.addWidget(QtWidgets.QLabel(f"<b>源文件：</b>{self.src.name}　　时间范围 {info['t_min']:.3f} ~ {info['t_max']:.3f} s"))

        g = QtWidgets.QGridLayout()
        self.sp0 = self._spin(info["t_min"], info["t_max"], info["t_cur"])
        self.sp1 = self._spin(info["t_min"], info["t_max"], min(info["t_max"], info["t_cur"] + 10.0))
        g.addWidget(QtWidgets.QLabel("起点 (s):"), 0, 0)
        g.addWidget(self.sp0, 0, 1)
        b = QtWidgets.QPushButton("＝ 当前帧")
        b.clicked.connect(lambda: self.sp0.setValue(info["t_cur"]))
        g.addWidget(b, 0, 2)
        g.addWidget(QtWidgets.QLabel("终点 (s):"), 1, 0)
        g.addWidget(self.sp1, 1, 1)
        b = QtWidgets.QPushButton("＝ 当前帧")
        b.clicked.connect(lambda: self.sp1.setValue(info["t_cur"]))
        g.addWidget(b, 1, 2)
        row = QtWidgets.QHBoxLayout()
        for text, fn in (("当前 前后 5 s", lambda: self._around(5)), ("当前 前后 15 s", lambda: self._around(15)),
                         ("当前起 +30 s", lambda: self._from_cur(30)), ("全部", self._all)):
            bb = QtWidgets.QPushButton(text)
            bb.clicked.connect(fn)
            row.addWidget(bb)
        row.addStretch(1)
        g.addLayout(row, 2, 0, 1, 3)
        lay.addLayout(g)
        self.lbl_range = QtWidgets.QLabel("")
        lay.addWidget(self.lbl_range)

        self.chk_zero = QtWidgets.QCheckBox("时间从 0 开始（默认保持原来的时间轴，便于和原文件对照）")
        self.chk_zero.setChecked(bool(S.get("zero", False)))
        lay.addWidget(self.chk_zero)
        v = info.get("video")
        self.chk_video = QtWidgets.QCheckBox(
            f"同时导出对应的视频片段（{Path(v['path']).name}，重新编码为 MJPG .avi）" if v else
            "同时导出视频片段（先在“🎞 视频”窗口打开视频后可用）")
        self.chk_video.setEnabled(bool(v))
        self.chk_video.setChecked(bool(v) and bool(S.get("video", True)))
        lay.addWidget(self.chk_video)

        r = QtWidgets.QHBoxLayout()
        r.addWidget(QtWidgets.QLabel("保存到："))
        self.ed_path = QtWidgets.QLineEdit()
        r.addWidget(self.ed_path, 1)
        bb = QtWidgets.QPushButton("浏览…")
        bb.clicked.connect(self._browse)
        r.addWidget(bb)
        lay.addLayout(r)

        self.bar = QtWidgets.QProgressBar()
        self.bar.setVisible(False)
        lay.addWidget(self.bar)
        self.lbl_status = QtWidgets.QLabel("")
        self.lbl_status.setWordWrap(True)
        lay.addWidget(self.lbl_status)

        row = QtWidgets.QHBoxLayout()
        row.addStretch(1)
        self.btn_go = QtWidgets.QPushButton("导出")
        self.btn_go.setStyleSheet("font-weight:bold; padding:4px 24px;")
        self.btn_go.clicked.connect(self._go)
        self.btn_close = QtWidgets.QPushButton("关闭")
        self.btn_close.clicked.connect(self._close_or_cancel)
        row.addWidget(self.btn_go)
        row.addWidget(self.btn_close)
        lay.addLayout(row)

        self._dir = Path(S.get("dir") or self.src.parent)
        self.sp0.valueChanged.connect(self._on_range)
        self.sp1.valueChanged.connect(self._on_range)
        self.chk_zero.toggled.connect(lambda *_: None)
        self._on_range()

    def _spin(self, lo, hi, val):
        s = QtWidgets.QDoubleSpinBox()
        s.setRange(lo, hi)
        s.setDecimals(3)
        s.setSingleStep(0.5)
        s.setValue(min(max(val, lo), hi))
        s.setMinimumWidth(120)
        return s

    def _around(self, d):
        c = self.info["t_cur"]
        self.sp0.setValue(c - d)
        self.sp1.setValue(c + d)

    def _from_cur(self, d):
        self.sp0.setValue(self.info["t_cur"])
        self.sp1.setValue(self.info["t_cur"] + d)

    def _all(self):
        self.sp0.setValue(self.info["t_min"])
        self.sp1.setValue(self.info["t_max"])

    def _default_name(self):
        t0, t1 = self.sp0.value(), self.sp1.value()
        return self._dir / f"{self.src.stem}_cut_{_fmt_t(t0)}-{_fmt_t(t1)}s{self.src.suffix}"

    def _on_range(self):
        t0, t1 = self.sp0.value(), self.sp1.value()
        span = t1 - t0
        if span <= 0:
            self.lbl_range.setText("<span style='color:#ff6e6e'>终点必须大于起点</span>")
            self.btn_go.setEnabled(False)
        else:
            tot = max(self.info["t_max"] - self.info["t_min"], 1e-9)
            try:
                est = os.path.getsize(self.src) * span / tot / 1e6
                est_s = f"，预计约 {est:.1f} MB"
            except OSError:
                est_s = ""
            frames = int(round(span / max(self.info["dt"], 1e-6)))
            self.lbl_range.setText(f"时长 <b>{span:.3f} s</b>（约 {frames} 个数据帧{est_s}）")
            self.btn_go.setEnabled(self._worker is None)
        if not getattr(self, "_path_edited", False):
            self.ed_path.setText(str(self._default_name()))

    def _browse(self):
        fn, _ = QtWidgets.QFileDialog.getSaveFileName(
            self, "导出到", self.ed_path.text(),
            "ASC (*.asc)" if self.src.suffix.lower() == ".asc" else "MF4 (*.mf4 *.MF4)")
        if fn:
            self._path_edited = True
            self.ed_path.setText(fn)

    # ---- 导出 ----
    def _go(self):
        t0, t1 = self.sp0.value(), self.sp1.value()
        dst = Path(self.ed_path.text().strip())
        if not dst.name:
            return
        if dst.resolve() == self.src.resolve():
            QtWidgets.QMessageBox.warning(self, "导出", "不能覆盖源文件，请换一个文件名")
            return
        if dst.exists():
            if QtWidgets.QMessageBox.question(self, "导出", f"{dst.name} 已存在，覆盖吗？") != \
                    QtWidgets.QMessageBox.StandardButton.Yes:
                return
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
        except Exception as e:
            QtWidgets.QMessageBox.warning(self, "导出", f"无法创建目录：{e}")
            return
        video = self.info.get("video") if self.chk_video.isChecked() else None
        job = dict(src=self.src, dst=dst, t0=t0, t1=t1, keep_time=not self.chk_zero.isChecked(), video=video)
        self._job = job
        _save_settings({"dir": str(dst.parent), "zero": self.chk_zero.isChecked(),
                        "video": self.chk_video.isChecked()})
        self._dir = dst.parent
        self._worker = ExportWorker(job)
        self._worker.progress.connect(lambda p, m: (self.bar.setValue(p), self.lbl_status.setText(m)))
        self._worker.done.connect(self._on_done)
        self._worker.failed.connect(self._on_failed)
        self.bar.setVisible(True)
        self.bar.setValue(0)
        self.btn_go.setEnabled(False)
        self.btn_close.setText("取消")
        for w in (self.sp0, self.sp1, self.chk_zero, self.chk_video, self.ed_path):
            w.setEnabled(False)
        self._worker.start()

    def _unlock(self):
        self._worker = None
        self.btn_close.setText("关闭")
        for w in (self.sp0, self.sp1, self.chk_zero, self.ed_path):
            w.setEnabled(True)
        self.chk_video.setEnabled(bool(self.info.get("video")))
        self._on_range()

    def _on_failed(self, msg):
        self.lbl_status.setText(f"<span style='color:#ff6e6e'>✗ {msg}</span>")
        self.bar.setVisible(False)
        self._unlock()

    def _on_done(self, res):
        job = self._job
        if "video_path" in res:
            exact = job.get("t0_video_exact", job["t0"])
            res["video_offset"] = exact if job["keep_time"] else exact - job["t0"]
        self.bar.setValue(100)
        txt = f"✓ 已导出：{res['data_path']}  ({res['size'] / 1e6:.1f} MB)"
        if "video_path" in res:
            txt += f"\n   视频片段：{res['video_path']}"
        self.lbl_status.setText(f"<span style='color:#69f0ae'>{txt}</span>")
        self._unlock()
        self.exported.emit(res)
        self._after(res)

    def _after(self, res):
        box = QtWidgets.QMessageBox(self)
        box.setWindowTitle("导出完成")
        box.setText(f"已导出：\n{res['data_path']}" + (f"\n\n视频片段：\n{res['video_path']}" if "video_path" in res else ""))
        b_open = box.addButton("用新文件继续分析", QtWidgets.QMessageBox.ButtonRole.AcceptRole)
        b_dir = box.addButton("打开所在文件夹", QtWidgets.QMessageBox.ButtonRole.ActionRole)
        box.addButton("关闭", QtWidgets.QMessageBox.ButtonRole.RejectRole)
        box.exec()
        if box.clickedButton() is b_open:
            self.accept()
            self.parent()._load_exported(Path(res["data_path"]))
        elif box.clickedButton() is b_dir:
            _reveal(Path(res["data_path"]))

    def _close_or_cancel(self):
        if self._worker is not None:
            self._worker.cancel()
            self.lbl_status.setText("正在取消 ...")
            return
        self.reject()

    def closeEvent(self, e):
        if self._worker is not None:
            self._worker.cancel()
            self._worker.wait(3000)
        super().closeEvent(e)


def _reveal(path: Path):
    try:
        if sys.platform.startswith("win"):
            subprocess.Popen(["explorer", "/select,", str(path)])
        elif sys.platform == "darwin":
            subprocess.Popen(["open", "-R", str(path)])
        else:
            subprocess.Popen(["xdg-open", str(path.parent)])
    except Exception:
        pass