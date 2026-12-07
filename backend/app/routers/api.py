from __future__ import annotations
from fastapi import APIRouter, Body
from app.services import motion as m
from app.services import orchestrate as orch

router = APIRouter()


@router.get("/轴册")
def axes():
    return m.list_axes()


@router.get("/指令槽")
def commands():
    return m.list_commands()


@router.get("/轨迹段")
def segments():
    return m.list_segments()


@router.get("/限幅钉")
def policy_get():
    return m.get_policy()


@router.post("/限幅钉")
def policy_set(body: dict = Body(...)):
    return m.set_policy(
        str(body.get("soft_limit", "clamp")),
        str(body.get("speed_cap", "cap")),
        bool(body.get("estop_clears_queue", True)),
        bool(body.get("require_interlock", True)),
    )


@router.get("/互锁环")
def interlocks():
    return m.list_interlocks()


@router.post("/互锁环/{iid}")
def interlock_set(iid: str, body: dict = Body(...)):
    return m.set_interlock(iid, bool(body.get("closed", True)))


@router.get("/急停柱")
def estop_get():
    return m.get_estop()


@router.post("/急停柱/按下")
def estop_on(body: dict = Body(default={})):
    return m.engage_estop(str(body.get("reason", "手动急停")))


@router.post("/恢复钥")
def estop_off():
    return m.clear_estop()


@router.post("/点动手")
def jog(body: dict = Body(...)):
    return m.enqueue_jog(str(body["axis_id"]), float(body.get("delta", 5)), body.get("speed"))


@router.post("/到位令")
def goto(body: dict = Body(...)):
    return m.enqueue_goto(str(body["axis_id"]), float(body["target"]), body.get("speed"))


@router.post("/半截令/起")
def half_start(body: dict = Body(...)):
    return m.start_half(str(body["axis_id"]), float(body["target"]))


@router.post("/半截令/收")
def half_finish(body: dict = Body(...)):
    return m.finish_half(bool(body.get("commit", True)))


@router.get("/半截令")
def half_list():
    return m.list_half()


@router.post("/轨迹段")
def seg_add(body: dict = Body(...)):
    return m.add_segment(str(body["name"]), str(body["axis_id"]), str(body["waypoints"]))


@router.post("/轨迹段/{sid}/跑")
def seg_run(sid: int):
    return m.run_segment(sid)


@router.get("/事记卷")
def events():
    return m.list_events()


@router.get("/安切合缝")
def verify():
    return m.verify()


# ===================== 多轴编排：唯一权威口 + dual-wave-jia 波账 =====================
# 权威只认编排口这一枚开关（orchestration 单行表）；发波只快照当前档，不收 mode 入参。

@router.get("/编排口")
def orch_mode_get():
    return orch.authority_view()


@router.post("/编排口")
def orch_mode_set(body: dict = Body(...)):
    return orch.set_mode(body.get("mode", body.get("编排档", "")))


@router.post("/编排/发波")
def orch_send_wave(body: dict = Body(default={})):
    return orch.send_wave(body)


@router.get("/编排/波/latest")
def orch_wave_latest():
    return orch.latest_wave()


@router.get("/编排/波")
def orch_wave_list():
    return orch.list_waves()


@router.get("/编排/波/{wid}")
def orch_wave_detail(wid: int):
    detail = orch.wave_detail(wid)
    if detail is None:
        return {"结果": "无此波", "说明": f"波 #{wid} 不存在"}
    return detail


# ---- ASCII 别名：同一权威、同一波账，供脚本化验收与 OpenAPI 发现 ----
@router.get("/orchestration/mode")
def orch_mode_get_alias():
    return orch.authority_view()


@router.post("/orchestration/mode")
def orch_mode_set_alias(body: dict = Body(...)):
    return orch.set_mode(body.get("mode", body.get("编排档", "")))


@router.post("/orchestrate/wave")
def orch_send_wave_alias(body: dict = Body(default={})):
    return orch.send_wave(body)


@router.get("/orchestrate/wave/latest")
def orch_wave_latest_alias():
    return orch.latest_wave()


@router.get("/orchestrate/waves")
def orch_wave_list_alias():
    return orch.list_waves()


@router.get("/orchestrate/wave/{wid}")
def orch_wave_detail_alias(wid: int):
    detail = orch.wave_detail(wid)
    if detail is None:
        return {"结果": "无此波", "说明": f"wave #{wid} not found"}
    return detail
