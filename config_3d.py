# config_3d.py
from pathlib import Path

DEFAULT_MF4_PATH = Path(r"e:\Foton_Work\HWA\mf4_file\Recorder_2026-10-30_13-28-48.MF4")
BASE_DT = 0.05       # 20Hz 基准步长（可改为 0.02 获得 50Hz）
MAX_OBJECTS = 32     # A2L_Object_*_1 ~ 32

# 1. 单个障碍物的全部 15 个 A2L 字段（专属用于 3D 渲染与障碍物明细表）
OBJ_FIELDS = {
    "id":        "A2L_Object_ID_{i}",
    "dx":        "A2L_Object_DX_{i}",
    "dy":        "A2L_Object_DY_{i}",
    "vx":        "A2L_Object_VX_{i}",
    "vy":        "A2L_Object_VY_{i}",
    "ax":        "A2L_Object_AX_{i}",
    "ay":        "A2L_Object_AY_{i}",
    "width":     "A2L_Object_Width_{i}",
    "hei":       "A2L_Object_Hei_{i}",
    "heading":   "A2L_Object_HeadingAng_{i}",
    "type":      "A2L_Object_Type_{i}",
    "sts":       "A2L_Object_Sts_{i}",
    "lane":      "A2L_Object_LaneAssignment_{i}",
    "fusn_src":  "A2L_Object_Object_FusnSrc_{i}",
    "side_near": "A2L_Object_SideNear_{i}",
}

# 2. 各字段物理缩放系数（2字节定点数均为 0.01 分辨率，VX 为 4字节浮点保持 1.0）
OBJ_SCALES = {
    "dx":      0.01,   # cm -> m
    "dy":      0.01,   # cm -> m
    "vx":      1.0,    # 已经是 m/s
    "vy":      0.01,   # 0.01 m/s -> m/s
    "ax":      0.01,   # 0.01 m/s² -> m/s²
    "ay":      0.01,   # 0.01 m/s² -> m/s²
    "width":   0.01,   # cm -> m
    "hei":     0.01,   # cm -> m
    "heading": 0.01,
}

# 3. 四条车道线配置（专属用于 3D 渲染与 Lane Lines 菜单）
LANE_GROUPS = {
    "L2 (左左侧)":    "A2L_SCM_VSM_L2LineMsg",
    "Left (当前左)":  "A2L_SCM_VSM_LeftLineMsg",
    "Right (当前右)": "A2L_SCM_VSM_RightLineMsg",
    "R2 (右右侧)":    "A2L_SCM_VSM_R2LineMsg",
}
LANE_ATTRS = ["blsLineExist", "Range", "C0", "C1", "C2", "C3", "Colour", "LineType", "FuType"]

# 4. 自车目标轨迹 / 参考线配置（专属用于 3D 场景渲染，不混入观测量表）
PATH_GROUPS = {
    "dp_traj": {
        "valid": "A2L_DP_Output_Trajectory_Valid",
        "range": "A2L_DP_Output_Trajectory_Range",
        "c0":    "A2L_DP_Output_Trajectory_C0",
        "c1":    "A2L_DP_Output_Trajectory_C1",
        "c2":    "A2L_DP_Output_Trajectory_C2",
        "c3":    "A2L_DP_Output_Trajectory_C3",
    },
    "tls_center": {
        "valid": "A2L_LATC_TLS_CenterLaneLine_Valid",
        "range": "A2L_LATC_TLS_CenterLaneLine_Range",
        "c0":    "A2L_LATC_TLS_CenterLaneLine_A0",
        "c1":    "A2L_LATC_TLS_CenterLaneLine_A1",
        "c2":    "A2L_LATC_TLS_CenterLaneLine_A2",
        "c3":    "A2L_LATC_TLS_CenterLaneLine_A3",
    },
}

# 5. 核心观测量（26 个，专属显示在第 3 个菜单列表）
EXTRA_SIGNALS = [
    "A2L_HWA_VSM_ModeSts",
    "A2L_ACC_VSM_ModeSts",
    "A2L_APL_ACC_axvCvAim",
    "A2L_PP_OutPut_ExtlAccelerationDemand",
    "A2L_PP_OutPut_EngRqedTorque_TorqueLimit",
    "A2L_P0_Dx",
    "A2L_APL_OBJexpdis",
    "A2L_P0_ID",
    "A2L_P0_Vx",
    "A2L_APL_OBJVEHSPD",
    "A2L_APL_ACC_UOM_SetSpeedNoUnit",
    "A2L_APL_spdSetValueDurLCAccel",
    "A2L_VCAN_IP_VehSpd_kmh",
    "A2L_YHVCAN_TachographVehicleSpeed",
    "A2L_APL_LongCtrlArbFlag",
    "A2L_YHVCAN_LongitudinalAcceleration",
    "A2L_YHVCAN_RoadSlope",
    "A2L_SWC3_PP_VehicleWeigh_kg",
    "A2L_LONGC_VLC_InternalAcc2",
    "A2L_Lane_L1_C2_DstLatSecCoeff",
    "A2L_Lane_R1_C2_DstLatSecCoeff",
    "A2L_APL_ICVehSpdLimit",
    "A2L_APL_CurvatureOfRoad",
    "A2L_APL_SlopeDecel",
    "A2L_APL_FollowCtrl.accelFollow",
    "A2L_APL_ACC_P0_FilterAccel_Flag",
    "A2L_APL_LongCtrlArbFlag",
]