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
    "A2L_HWA_VSM_ModeSts",                    # 1. HWA状态
    "A2L_ACC_VSM_ModeSts",                    # 2. ACC状态
    "A2L_APL_ACC_axvCvAim",                   # 3. APL下发加速度
    "A2L_PP_OutPut_ExtlAccelerationDemand",   # 4. ADU下发减速度
    "A2L_PP_OutPut_EngRqedTorque_TorqueLimit",# 5. ADU下发油门
    "A2L_P0_Dx",                              # 6. 与P0的相对纵向距离
    "A2L_APL_OBJexpdis",                      # 7. 与P0的期望跟车距离
    "A2L_P0_ID",                              # 8. P0的ID
    "A2L_P0_Vx",                              # 9. 与P0的相对车速
    "A2L_APL_OBJVEHSPD",                      # 10. P0的绝对车速
    "A2L_APL_ACC_UOM_SetSpeedNoUnit",         # 11. 按键巡航设速
    "A2L_APL_spdSetValueDurLCAccel",          # 12. 与PACC仲裁后的巡航设速
    "A2L_VCAN_IP_VehSpd_kmh",                 # 13. 仪表车速
    "A2L_YHVCAN_TachographVehicleSpeed",      # 14. 底盘车速
    "A2L_APL_LongCtrlArbFlag",                # 15. APL下发加速度仲裁位
    "A2L_YHVCAN_LongitudinalAcceleration",    # 16. 底盘反馈加速度
    "A2L_YHVCAN_RoadSlope",                   # 17. 道路坡度/°
    "A2L_SWC3_PP_VehicleWeigh_kg",            # 18. 车重
    "A2L_LONGC_VLC_InternalAcc2",             # 19. 纵向控制输入加速度
    "A2L_Lane_L1_C2_DstLatSecCoeff",          # 20. 传感器输入左车道线C2
    "A2L_Lane_R1_C2_DstLatSecCoeff",          # 21. 传感器输入右车道线C2
    "A2L_APL_ICVehSpdLimit",                  # 22. 弯道限速值
    "A2L_APL_CurvatureOfRoad",                # 23. 当前道路曲率
    "A2L_APL_SlopeDecel",                     # 24. 下坡超设速状态位
    "A2L_APL_FollowCtrl.accelFollow",         # 25. FollowCtrl计算加速度
    "A2L_APL_ACC_P0_FilterAccel_Flag1",        # 26. PACC滑行状态位
]