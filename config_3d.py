# config_3d.py
from pathlib import Path

DEFAULT_MF4_PATH = Path(r"E:\HWA\APE\mf4_data\20261216\Recorder_2026-12-16_15-03-43.MF4")
BASE_DT = 0.05       # 20Hz 基准步长（可改为 0.02 获得 50Hz）
MAX_OBJECTS = 32     # FusionObj.Obj[0] ~ [31]

# ---------------------------------------------------------------------
# 本程序的可视化 / 表格 / 默认曲线，只使用 gfx 里画的这几组信号（不再使用任何独立的 A2L_* 信号）：
#   FusionObj.Obj[i]  /  FusionLane.{ClsLe,ClsRi,SecClsLe,SecClsRi}  /  RoadEdge.{Left,Right}[0]
#   OUT_DP.Planning_Trajectory_BYTE_BUS.Planning_Trajectory_*
# 通道名前缀 foton_socfunc_ 有没有都能自动识别。
# ---------------------------------------------------------------------
OBJ_FIELDS = {}          # 旧的 A2L_Object_* 已停用
OBJ_SCALES = {}
SCENE_SCALARS = []       # 旧的 A2L_P0_ID / A2L_APL_* 已停用

# Lane Lines 页：四条车道线的信息表（FusionLane）
LANE_GROUPS = {
    "SecClsLe (左左)": "A2L_SOC_PP_FusionLane.SecClsLe",
    "ClsLe (当前左)":  "A2L_SOC_PP_FusionLane.ClsLe",
    "ClsRi (当前右)":  "A2L_SOC_PP_FusionLane.ClsRi",
    "SecClsRi (右右)": "A2L_SOC_PP_FusionLane.SecClsRi",
}
LANE_ATTRS = [
    "Estimn.DstLgtToEnd", "Estimn.ConstCoeff", "Estimn.FirstOrderCoeff", "Estimn.SecondOrderCoeff", "Estimn.ThirdOrderCoeff",
    "Estimn.StartPointPosX", "Estimn.Width", "Estimn.ParseConfi", "Estimn.TraceStatus", "Estimn.RMSE", "Estimn.ObstacleFlag",
    "Info.LaneColor", "Info.LaneMkrType", "Ppty.Confi", "Ppty.ID", "Ppty.LifeTime",
]

# Signals 页默认观察的信号（全部来自 gfx 用到的这几组，完整通道名）
EXTRA_SIGNALS = [
    "foton_socfunc_A2L_SOC_PP_FusionLane.ClsLe.Estimn.ConstCoeff",
    "foton_socfunc_A2L_SOC_PP_FusionLane.ClsRi.Estimn.ConstCoeff",
    "foton_socfunc_A2L_SOC_PP_FusionLane.ClsLe.Estimn.DstLgtToEnd",
    "foton_socfunc_A2L_SOC_PP_FusionLane.ClsRi.Estimn.DstLgtToEnd",
    "foton_socfunc_A2L_SOC_PP_RoadEdge.Left[0].Estimn.ConstCoeff",
    "foton_socfunc_A2L_SOC_PP_RoadEdge.Right[0].Estimn.ConstCoeff",
    "foton_socfunc_A2L_SOC_OUT_DP.Planning_Trajectory_BYTE_BUS.Planning_Trajectory_C0",
    "foton_socfunc_A2L_SOC_OUT_DP.Planning_Trajectory_BYTE_BUS.Planning_Trajectory_C1",
    "foton_socfunc_A2L_SOC_OUT_DP.Planning_Trajectory_BYTE_BUS.Planning_Trajectory_C2",
    "foton_socfunc_A2L_SOC_OUT_DP.Planning_Trajectory_BYTE_BUS.Planning_Trajectory_C3",
    "foton_socfunc_A2L_SOC_OUT_DP.Planning_Trajectory_BYTE_BUS.Planning_Trajectory_Range",
    "foton_socfunc_A2L_SOC_OUT_DP.Planning_Trajectory_BYTE_BUS.Planning_Trajectory_Valid",
]


# =====================================================================
#  以下全部对齐 APE 可视化文件 DA_HWA_TWO_SOC_1130.gfx
# =====================================================================

# ---- 通道名解析 ----
# gfx 里 SOC 信号两种写法都出现过：foton_socfunc_A2L_SOC_PP_xxx 和 A2L_SOC_PP_xxx。
# 解析顺序：精确名 -> 去掉标点/大小写后的归一化精确匹配(Obj[0] / Obj_0_ / Obj0 视为同一个) -> 后缀模糊匹配
SOC_PREFIXES = ["", "foton_socfunc_"]
FUZZY_NAME_MATCH = True

# ---- 障碍物：gfx 的 3D Rectangle ----
# gfx: X1 = -Obj[i].Estimn.PosnLat, Y1 = Obj[i].Estimn.PosnLgt, Value = Obj[i].Ppty.Idn
#      SIZE_X = Info.Width, SIZE_Y = Info.Length, SIZE_Z = Info.Hei, RotationAngle = 0
# 其中 X1 取负只是 APE 屏幕"右为正"的换算；本程序 3D 坐标是 x 向前、y 向左，所以 y = +PosnLat。
FUSION_OBJ_TEMPLATE = "A2L_SOC_PP_FusionObj.Obj[{i}].{field}"
FUSION_OBJ_FIELDS = {
    "id":     "Ppty.Idn",
    "lat":    "Estimn.PosnLat",
    "lgt":    "Estimn.PosnLgt",
    "width":  "Info.Width",
    "length": "Info.Length",
    "hei":    "Info.Hei",
    # 下面这些只用于障碍物表（3D 里不用），文件里没有也没关系
    "vlgt":   "Estimn.VLgt",
    "vlat":   "Estimn.VLat",
    "algt":   "Estimn.ALgt",
    "alat":   "Estimn.ALat",
    "agdir":  "Estimn.AgDir",
    "typ":    "Info.Typ",
    "sts":    "Ppty.Sts",
    "fusn":   "Ppty.FusnSrc",
    "side":   "Info.SideNear",
}
FUSION_OBJ_SCALES = {}          # 字段 -> 缩放，缺省 1.0（gfx 里这些信号的转换规则都是 1;0，即单位已是 m）

# 长方体锚点。gfx 里自车是 Y1=0、SIZE_Y=-15（向后延伸 15m），说明 Y1 是长方体的一条边而不是中心。
#   "rear"   : PosnLgt 是目标车尾，长方体从 PosnLgt 向前延伸 Length（按 gfx 约定，默认）
#   "center" : PosnLgt 是几何中心
# 如果发现目标框整体前后偏了半个车长，把这里改成 "center" 即可。
OBJ_ANCHOR = "rear"

# 障碍物横向符号（PosnLat 左为正 = 1）。"auto"：用障碍物和本车道中心线做一致性校验，证据充分才翻转，否则按 1。
# 发现障碍物和车道左右镜像时，直接改成 1 或 -1 强制指定。
OBJ_LAT_SIGN = "auto"
# True：只显示 Ppty.Idn != 0 的目标（槽位里一堆 ID=0 的残影目标时打开）
OBJ_REQUIRE_ID = False

# 活动目标判定：位置不全为 0，且不是未初始化的垃圾值
OBJ_MIN_POS = 0.05
OBJ_MAX_LGT = 400.0
OBJ_MAX_LAT = 60.0

# 自车框：gfx 的 GRAFX_OBJECT_1（X=2.5 宽，Y=-15 长，Z=3 高；车头在原点，向后延伸）
# FusionObj 里大量目标是 w=l=0.5、h=0 的"点目标"（护栏/锥桶/雷达点之类），gfx 里画成贴地小方块。
# 这里单独分类：灰色、低矮、不显示文字标签，可在 Layers 菜单里整体开关。
POINT_OBJ_MAX_SIZE = 0.8        # 宽、长都不超过它
POINT_OBJ_MAX_HEI = 0.05        # 高度不超过它（几乎为 0）
POINT_OBJ_DRAW_HEIGHT = 0.35    # 点目标画出来的高度 (m)
POINT_OBJ_DEFAULT_SHOW = True
EGO_BOX = {"width": 2.5, "length": 15.0, "height": 3.0}

# ---- 车道线 / 路沿 / 轨迹：gfx 的 3D Polynomial ----
# y(x) = C0 + C1*x + C2*x² + C3*x³，x 取 0 ~ DstLgtToEnd（gfx: MAX_DISTANCE），NUMBER_OF_POINTS=100
# gfx 里多项式没有取负，而障碍物横向位置取了负 —— 说明车道系数和 PosnLat 左右符号相反。
# 这里默认"自动判定"：用同一组里左线 C0 − 右线 C0 的中位数判断左右方向，保证车道和障碍物不会左右镜像。
#   "auto" 自动判定；1 = 系数左为正（直接当 y）；-1 = 系数右为正（取负当 y）
LANE_Y_SIGN = "auto"
LANE_Y_SIGN_DEFAULT = -1        # 自动判定拿不到数据时的取值（按 gfx 推断）
POLY_POINTS = 60
POLY_MAX_RANGE = 200.0          # 单条曲线最远画到多少米
POLY_MAX_ABS_Y = 60.0           # 外推发散（|y| 超过该值）时，在发散处截断


def _poly(base, **style):
    """FusionLane / RoadEdge 命名：Estimn.ConstCoeff / FirstOrderCoeff / SecondOrderCoeff / ThirdOrderCoeff / DstLgtToEnd"""
    d = {
        "c0": f"{base}.ConstCoeff",
        "c1": f"{base}.FirstOrderCoeff",
        "c2": f"{base}.SecondOrderCoeff",
        "c3": f"{base}.ThirdOrderCoeff",
        "range": f"{base}.DstLgtToEnd",
    }
    d.update(style)
    return d


_WHITE = (1.0, 1.0, 1.0, 0.95)
_SKY = (0.45, 0.78, 1.0, 0.85)

# 图层按顺序绘制；每个 item 是一条曲线。lr_pair = (左线名, 右线名)，用来自动判定左右符号。
# default / enable_if_missing：图层默认是否显示；enable_if_missing="xxx" 表示当图层 xxx 在文件里没有数据时自动打开。
POLY_LAYERS = {
    "fusion_lane": {
        "title": "Fusion lanes  (FusionLane.ClsLe/ClsRi/SecClsLe/SecClsRi)",
        "short": "Fusion lanes",
        "default": True,
        "lr_pair": ("ClsLe", "ClsRi"),
        "items": {
            "ClsLe":    _poly("A2L_SOC_PP_FusionLane.ClsLe.Estimn",    color=_WHITE, width=3.0, z=0.02),
            "ClsRi":    _poly("A2L_SOC_PP_FusionLane.ClsRi.Estimn",    color=_WHITE, width=3.0, z=0.02),
            "SecClsLe": _poly("A2L_SOC_PP_FusionLane.SecClsLe.Estimn", color=_SKY,   width=2.0, z=0.02),
            "SecClsRi": _poly("A2L_SOC_PP_FusionLane.SecClsRi.Estimn", color=_SKY,   width=2.0, z=0.02),
        },
    },
    "road_edge": {
        "title": "Road edges  (RoadEdge.Left[0] / Right[0])",
        "short": "Road edge",
        "default": True,
        "lr_pair": ("Left", "Right"),
        "items": {
            "Left":  _poly("A2L_SOC_PP_RoadEdge.Left[0].Estimn",  color=(0.25, 0.5, 1.0, 0.95), width=3.0, z=0.03),
            "Right": _poly("A2L_SOC_PP_RoadEdge.Right[0].Estimn", color=(0.25, 0.5, 1.0, 0.95), width=3.0, z=0.03),
        },
    },
    "plan_traj": {
        "title": "Planning trajectory  (Planning_Trajectory_C0~C3)",
        "short": "Plan traj",
        "default": True,
        "items": {
            "Plan": {
                "c0": "A2L_SOC_OUT_DP.Planning_Trajectory_BYTE_BUS.Planning_Trajectory_C0",
                "c1": "A2L_SOC_OUT_DP.Planning_Trajectory_BYTE_BUS.Planning_Trajectory_C1",
                "c2": "A2L_SOC_OUT_DP.Planning_Trajectory_BYTE_BUS.Planning_Trajectory_C2",
                "c3": "A2L_SOC_OUT_DP.Planning_Trajectory_BYTE_BUS.Planning_Trajectory_C3",
                "range": "A2L_SOC_OUT_DP.Planning_Trajectory_BYTE_BUS.Planning_Trajectory_Range",
                "exist": "A2L_SOC_OUT_DP.Planning_Trajectory_BYTE_BUS.Planning_Trajectory_Valid",
                "color": (0.0, 1.0, 0.55, 0.95), "width": 3.5, "z": 0.05,
            },
        },
    },
}