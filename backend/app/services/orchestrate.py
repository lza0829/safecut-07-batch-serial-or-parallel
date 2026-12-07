from __future__ import annotations

import json
import math
import threading
import time
from datetime import datetime
from typing import Any

from app.db import db, rows, one, log
from app.services.motion import _policy, _estop, _interlocks_ok

# ---- dual-wave-jia 的固定结构：肩转 J1 + 肘折 J2，各一笔；腕滚 J3 不参与 ----
WAVE_CODE = "dual-wave-jia"
WAVE_AXES = ("J1", "J2")
WRIST_AXIS = "J3"

MODE_SERIAL = "serial"
MODE_PARALLEL = "parallel"
MODE_NAMES = {MODE_SERIAL: "串行", MODE_PARALLEL: "并行"}
MODE_RULE = {
    MODE_SERIAL: "一轴成功终态后，另一轴才许进入运动；同一时刻不得两轴都运动中",
    MODE_PARALLEL: "两轴可同时运动或同时完成，不必互等；第二笔不得被当成等第一笔成功后才准发",
}
_MODE_ALIASES = {
    "serial": MODE_SERIAL,
    "串行": MODE_SERIAL,
    "chuánxíng": MODE_SERIAL,
    "parallel": MODE_PARALLEL,
    "并行": MODE_PARALLEL,
    "bìngxíng": MODE_PARALLEL,
}

DEFAULT_TARGETS = {"J1": 60.0, "J2": 90.0}

# 进程内在途波集合 + 提交临界锁（检查在途与建波必须同临界区，防两波并发开账）
_active_waves: set[int] = set()
_active_lock = threading.Lock()
_submit_lock = threading.Lock()


def now_ms() -> str:
    return datetime.now().isoformat(timespec="milliseconds")


def _parse_ts(s: str | None):
    if not s:
        return None
    try:
        return datetime.fromisoformat(s)
    except ValueError:
        return None


# ---------------------------------------------------------------- 编排口权威
def authority_row(con) -> dict:
    con.execute(
        "INSERT OR IGNORE INTO orchestration(id, mode, updated_by) VALUES (1, 'serial', 'seed')"
    )
    return one(con, "SELECT * FROM orchestration WHERE id=1")


def authority_view() -> dict:
    with db() as con:
        a = authority_row(con)
        mode = a["mode"]
        return {
            "mode": mode,
            "编排档": MODE_NAMES[mode],
            "规则": MODE_RULE[mode],
            "updated_at": a["updated_at"],
            "updated_by": a["updated_by"],
        }


def normalize_mode(raw: Any) -> str | None:
    if raw is None:
        return None
    key = str(raw).strip()
    return _MODE_ALIASES.get(key) or _MODE_ALIASES.get(key.lower())


def set_mode(raw: Any, by: str = "多轴编排页") -> dict:
    mode = normalize_mode(raw)
    if mode is None:
        return {"结果": "拒拨", "说明": f"编排口只许 serial/parallel（串行/并行），收到 {raw!r}"}
    with db() as con:
        a = authority_row(con)
        old = a["mode"] if a else MODE_SERIAL
        con.execute(
            "UPDATE orchestration SET mode=?, updated_at=?, updated_by=? WHERE id=1",
            (mode, now_ms(), by),
        )
        if old != mode:
            log(
                con,
                "orch_mode",
                f"编排口拨到 {MODE_NAMES[mode]}（{mode}）：{MODE_RULE[mode]}。"
                f"之后发的 {WAVE_CODE} 只认这一档（旧档 {MODE_NAMES.get(old, old)}）。",
                at=now_ms(),
            )
        return {
            "结果": "编排口已拨",
            "说明": f"编排口现为{MODE_NAMES[mode]}（{mode}）：{MODE_RULE[mode]}。",
            "mode": mode,
            "编排档": MODE_NAMES[mode],
            "规则": MODE_RULE[mode],
            "翻转": old != mode,
        }


# ---------------------------------------------------------------- 波单开账
def _normalize_targets(body: dict) -> dict[str, float]:
    out: dict[str, float] = {}
    raw = body.get("targets")
    if isinstance(raw, dict):
        for ax in WAVE_AXES:
            for k in (ax, ax.lower()):
                if k in raw and raw[k] is not None:
                    out[ax] = float(raw[k])
                    break
    for ax in WAVE_AXES:
        if body.get(ax) is not None:
            out[ax] = float(body[ax])
        if body.get(ax.lower()) is not None:
            out[ax] = float(body[ax.lower()])
    return out


def send_wave(body: dict | None) -> dict:
    body = body or {}
    code = str(body.get("code") or WAVE_CODE).strip() or WAVE_CODE
    try:
        wanted = _normalize_targets(body)
    except (TypeError, ValueError):
        return {"结果": "拒发", "说明": "波单目标角必须是数字"}
    targets = {ax: float(wanted.get(ax, DEFAULT_TARGETS[ax])) for ax in WAVE_AXES}
    for ax, t in targets.items():
        if not math.isfinite(t):
            return {"结果": "拒发", "说明": f"{ax} 目标角不是有限数"}

    with _submit_lock:
        job = None
        with db() as con:
            axes = {a["id"]: a for a in rows(con, "SELECT * FROM axes")}
            missing = [ax for ax in WAVE_AXES if ax not in axes]
            if missing:
                return {"结果": "失败", "说明": f"轴册缺轴：{','.join(missing)}"}

            e = _estop(con)
            if e and e["engaged"]:
                return {"结果": "拒动", "说明": "急停柱按下，编排波不发；先松急停并合互锁"}
            if not _interlocks_ok(con):
                return {"结果": "拒动", "说明": "互锁环未全部闭合，编排波不发"}

            running = rows(con, "SELECT id FROM waves WHERE status='running'")
            with _active_lock:
                active = sorted(_active_waves)
            if running or active:
                busy = [w["id"] for w in running] or active
                return {"结果": "拒发", "说明": f"上一波 #{busy} 尚未收口，忙轴不插令；等本波终态再发"}

            p = _policy(con)
            clamp_notes: list[str] = []
            final_targets: dict[str, float] = {}
            for ax in WAVE_AXES:
                a = axes[ax]
                t = targets[ax]
                if p["soft_limit"] == "reject" and (t < a["soft_min"] or t > a["soft_max"]):
                    log(con, "reject",
                        f"{WAVE_CODE} {ax} {a['name']} 目标 {t:.1f} 越软限 [{a['soft_min']},{a['soft_max']}]，整波拒发")
                    return {
                        "结果": "拒发",
                        "说明": f"{a['name']} {ax} 目标 {t:.1f} 越出软限 [{a['soft_min']}, {a['soft_max']}]，整波不发",
                    }
                if p["soft_limit"] == "clamp":
                    ct = min(max(t, a["soft_min"]), a["soft_max"])
                    if abs(ct - t) > 1e-9:
                        clamp_notes.append(f"{ax} 夹到 {ct:.1f}")
                        t = ct
                final_targets[ax] = t

            # 权威只听编排口当前档：请求体里即使带 mode 也一律忽略，杜绝旁路顶替。
            mode = authority_row(con)["mode"]

            before = {
                "J1": float(axes["J1"]["pos"]),
                "J2": float(axes["J2"]["pos"]),
                "J3": float(axes[WRIST_AXIS]["pos"]) if WRIST_AXIS in axes else None,
            }
            cur = con.execute(
                "INSERT INTO waves(code, mode, status, created_at, before_j1, before_j2, before_j3, targets, note) "
                "VALUES (?,?, 'running', ?, ?, ?, ?, ?, ?)",
                (
                    code, mode, now_ms(),
                    before["J1"], before["J2"], before["J3"],
                    json.dumps(final_targets, ensure_ascii=False),
                    "；".join(clamp_notes),
                ),
            )
            wid = cur.lastrowid
            cids: list[int] = []
            for seq, ax in enumerate(WAVE_AXES, start=1):
                a = axes[ax]
                t = final_targets[ax]
                cnote = f"{code} · 波#{wid} · 第{seq}笔 {a['name']}"
                if clamp_notes:
                    cnote += "（" + "；".join(clamp_notes) + "）"
                cc = con.execute(
                    "INSERT INTO commands(axis_id, kind, target, speed, status, note, wave_id, wave_seq) "
                    "VALUES (?,?,?,?, 'queued', ?, ?, ?)",
                    (ax, "dual-wave", t, a["vel_limit"], cnote, wid, seq),
                )
                cids.append(cc.lastrowid)

            log(
                con, "wave_start",
                f"波#{wid} {code} 发波 · 编排口={MODE_NAMES[mode]}（{mode}）· "
                f"两笔同波指令 #{cids[0]} J1肩转→{final_targets['J1']:.1f}、"
                f"#{cids[1]} J2肘折→{final_targets['J2']:.1f} · "
                f"批前角 J1={before['J1']:.1f} J2={before['J2']:.1f} "
                f"J3={'-' if before['J3'] is None else format(before['J3'], '.1f')}",
                wave_id=wid, at=now_ms(),
            )
            job = (wid, cids, mode, code, final_targets, before)

        # 事务已提交后再放工人线程，保证工人读得到波账与两笔指令。
        wid, cids, mode, code, ft, before = job
        with _active_lock:
            _active_waves.add(wid)
        worker = threading.Thread(target=_wave_worker, args=(wid,), name=f"dual-wave-{wid}", daemon=True)
        worker.start()

    return {
        "结果": "波已发",
        "说明": (
            f"{code} 已落波 #{wid}：编排口={MODE_NAMES[mode]}（{mode}）；"
            f"两笔同波指令 #{cids[0]}（J1 肩转→{ft['J1']:.1f}）、#{cids[1]}（J2 肘折→{ft['J2']:.1f}）。"
        ),
        "wave_id": wid,
        "波号": wid,
        "code": code,
        "mode": mode,
        "编排档": MODE_NAMES[mode],
        "command_ids": cids,
        "指令号": cids,
        "指令": [
            {"id": cids[0], "axis_id": "J1", "wave_seq": 1, "target": ft["J1"]},
            {"id": cids[1], "axis_id": "J2", "wave_seq": 2, "target": ft["J2"]},
        ],
        "axes": list(WAVE_AXES),
        "轴": list(WAVE_AXES),
        "before_angles": before,
        "重叠运动": None,
    }


# ---------------------------------------------------------------- 运动工人
def _axis_duration(ax: dict, start_pos: float, target: float) -> float:
    dist = abs(target - start_pos)
    vel = max(float(ax.get("vel_limit") or 1.0), 1.0)
    # 真实时间窗：至少 1s 保证轮询/迹可抄，至多 2s 控制验收时长。
    return min(2.0, max(1.0, dist / vel))


def _run_axis(wid: int, cmd: dict, ax: dict, next_rank) -> str:
    cid = cmd["id"]
    aid = cmd["axis_id"]
    target = float(cmd["target"])

    with db() as con:
        e = _estop(con)
        if e and e["engaged"]:
            return "estop"
        if not _interlocks_ok(con):
            return "blocked"
        row = one(con, "SELECT pos FROM axes WHERE id=?", (aid,))
        start_pos = float(row["pos"]) if row else target
        dur = _axis_duration(ax, start_pos, target)
        started = now_ms()
        con.execute("UPDATE commands SET status='running', started_at=? WHERE id=?", (started, cid))
        con.execute("UPDATE axes SET state='moving' WHERE id=?", (aid,))
        log(
            con, "wave_axis_start",
            f"波#{wid} 第{cmd['wave_seq']}笔 {aid} {ax['name']} 起步：{start_pos:.1f}→{target:.1f}，"
            f"运动窗约 {dur:.1f}s（指令 #{cid}）",
            wave_id=wid, at=started,
        )

    # 用单调时钟按目标窗配速：即便某次提交/查询在慢盘上耗时，整笔运动仍贴近设计时长，
    # 不会按“固定步数 × 每拍开销”把窗口越拖越长。
    t0 = time.monotonic()
    last_pos = start_pos
    interrupted: str | None = None
    while True:
        elapsed = time.monotonic() - t0
        if elapsed >= dur:
            break
        time.sleep(min(0.1, max(0.0, dur - elapsed)))
        frac = min(1.0, (time.monotonic() - t0) / dur)
        pos = start_pos + (target - start_pos) * frac
        with db() as con:
            e = _estop(con)
            if e and e["engaged"]:
                interrupted = "estop"
                break
            cstat = one(con, "SELECT status FROM commands WHERE id=?", (cid,))
            if not cstat or cstat["status"] != "running":
                interrupted = cstat["status"] if cstat else "missing"
                break
            # 轴位插值落账（攒到变化 ≥0.25° 或末拍才写），减少慢盘上的提交次数。
            if abs(pos - last_pos) >= 0.25 or frac >= 1.0:
                con.execute("UPDATE axes SET pos=? WHERE id=?", (pos, aid))
                last_pos = pos

    if interrupted:
        # 急停/外部改令已经接管指令与轴态，工人绝不复活终态。
        return interrupted

    finished = now_ms()
    rank = next_rank()
    with db() as con:
        e = _estop(con)
        if e and e["engaged"]:
            return "estop"
        cstat = one(con, "SELECT status FROM commands WHERE id=?", (cid,))
        if not cstat or cstat["status"] != "running":
            return cstat["status"] if cstat else "missing"
        con.execute("UPDATE axes SET pos=?, state='idle' WHERE id=?", (target, aid))
        con.execute(
            "UPDATE commands SET status='done', finished_at=?, move_ms=? WHERE id=?",
            (finished, int(dur * 1000), cid),
        )
        log(
            con, "wave_axis_done",
            f"波#{wid} 第{cmd['wave_seq']}笔 {aid} {ax['name']} 到位完成 {target:.1f}° · "
            f"本波完成序第 {rank}（指令 #{cid}）",
            wave_id=wid, at=finished,
        )
    return "done"


def _wave_worker(wid: int) -> None:
    try:
        with db() as con:
            w = one(con, "SELECT * FROM waves WHERE id=?", (wid,))
            if not w:
                return
            cmds = rows(con, "SELECT * FROM commands WHERE wave_id=? ORDER BY wave_seq", (wid,))
            axes = {a["id"]: a for a in rows(con, "SELECT * FROM axes")}

        if len(cmds) != 2:
            _finalize_wave(wid, force_status="failed")
            return

        rank_lock = threading.Lock()
        rank_box = {"n": 0}

        def next_rank() -> int:
            with rank_lock:
                rank_box["n"] += 1
                return rank_box["n"]

        if w["mode"] == MODE_SERIAL:
            # 串行权威：严格一笔收口（成功终态落账）后，下一笔才允许起步。
            for c in cmds:
                rc = _run_axis(wid, c, axes[c["axis_id"]], next_rank)
                if rc != "done":
                    break
        else:
            # 并行权威：两笔同时进入运动，各自收口，互不等待；第二笔不会被拒发。
            threads: list[threading.Thread] = []

            def run_one(c: dict) -> None:
                _run_axis(wid, c, axes[c["axis_id"]], next_rank)

            for c in cmds:
                th = threading.Thread(target=run_one, args=(c,), name=f"wave{wid}-axis{c['id']}", daemon=True)
                threads.append(th)
                th.start()
            for th in threads:
                th.join()

        _finalize_wave(wid)
    except Exception as exc:  # 工人异常也要给波一个终态，不许永久 running
        try:
            with db() as con:
                con.execute(
                    "UPDATE waves SET status='failed', finished_at=? WHERE id=? AND status='running'",
                    (now_ms(), wid),
                )
                log(con, "wave_error", f"波#{wid} 编排工人异常：{exc!r}", wave_id=wid, at=now_ms())
        except Exception:
            pass
    finally:
        with _active_lock:
            _active_waves.discard(wid)


def _trace_from_cmds(cmds: list[dict]) -> tuple[float, list[dict], list[str]]:
    intervals = []
    for c in cmds:
        intervals.append({
            "axis_id": c["axis_id"],
            "seq": c.get("wave_seq"),
            "command_id": c["id"],
            "start": c.get("started_at"),
            "end": c.get("finished_at"),
            "move_ms": c.get("move_ms"),
        })
    timed = []
    for c in cmds:
        s, e = _parse_ts(c.get("started_at")), _parse_ts(c.get("finished_at"))
        if s and e:
            timed.append((c["axis_id"], s, e))
    overlap = 0.0
    if len(timed) == 2:
        (_, s1, e1), (_, s2, e2) = timed
        overlap = max(0.0, (min(e1, e2) - max(s1, s2)).total_seconds())
    ordered = sorted(
        [c for c in cmds if c.get("finished_at")],
        key=lambda c: c["finished_at"],
    )
    order = [c["axis_id"] for c in ordered]
    return round(overlap, 3), intervals, order


def _finalize_wave(wid: int, force_status: str | None = None) -> None:
    with db() as con:
        w = one(con, "SELECT * FROM waves WHERE id=?", (wid,))
        if not w:
            return
        cmds = rows(con, "SELECT * FROM commands WHERE wave_id=? ORDER BY wave_seq", (wid,))
        axes = {a["id"]: a for a in rows(con, "SELECT * FROM axes")}
        overlap, intervals, order = _trace_from_cmds(cmds)
        overlap_flag = 1 if overlap > 0.05 else 0

        done_cmds = [c for c in cmds if c["status"] == "done"]
        if force_status:
            status = force_status
        elif cmds and len(done_cmds) == len(cmds):
            status = "done"
        elif any(c["status"] in ("cut", "aborted") for c in cmds):
            status = "aborted"
        else:
            status = "failed"

        # 把波终态两轴（含腕滚）角钉进波账，之后单轴改动也不改这本账。
        after = {
            "J1": axes["J1"]["pos"] if "J1" in axes else None,
            "J2": axes["J2"]["pos"] if "J2" in axes else None,
            "J3": axes[WRIST_AXIS]["pos"] if WRIST_AXIS in axes else None,
        }
        finished = now_ms()
        con.execute(
            "UPDATE waves SET status=?, finished_at=?, overlap=?, overlap_seconds=?, "
            "completion_order=?, after_j1=?, after_j2=?, after_j3=? WHERE id=?",
            (
                status, finished, overlap_flag, overlap, ",".join(order),
                after["J1"], after["J2"], after["J3"], wid,
            ),
        )

        if status == "done":
            order_zh = "→".join(order) if order else "同拍"
            if w["mode"] == MODE_SERIAL:
                detail = (
                    f"波#{wid} {w['code']} 串行收口：严格先后，完成序 {order_zh}；"
                    f"两运动窗不相交（重叠 {overlap:.2f}s），提交后同一时刻无双轴运动；"
                    f"两轴终角 J1={after['J1']:.1f} J2={after['J2']:.1f}，均到位。"
                )
            else:
                detail = (
                    f"波#{wid} {w['code']} 并行收口：两轴重叠运动 {overlap:.2f}s"
                    f"（允许同时运动/同时完成，互不等待，第二笔未被拒）；"
                    f"完成迹 {order_zh}；两轴终角 J1={after['J1']:.1f} J2={after['J2']:.1f}，均到位。"
                )
            log(con, "wave_done", detail, wave_id=wid, at=finished)
        else:
            breakdown = "；".join(f"#{c['id']} {c['axis_id']}={c['status']}" for c in cmds)
            log(
                con, "wave_abort",
                f"波#{wid} {w['code']} 未完整收口（{status}）：{breakdown}",
                wave_id=wid, at=finished,
            )


# ---------------------------------------------------------------- 读账
def _wave_dict(w: dict) -> dict:
    d = dict(w)
    try:
        d["targets_obj"] = json.loads(w.get("targets") or "{}")
    except (TypeError, ValueError):
        d["targets_obj"] = {}
    d["mode_name"] = MODE_NAMES.get(w["mode"], w["mode"])
    d["order_list"] = [x for x in (w.get("completion_order") or "").split(",") if x]
    d["order_zh"] = "→".join(d["order_list"]) if d["order_list"] else ""
    return d


def wave_detail(wid: int) -> dict | None:
    with db() as con:
        w = one(con, "SELECT * FROM waves WHERE id=?", (wid,))
        if not w:
            return None
        cmds = rows(con, "SELECT * FROM commands WHERE wave_id=? ORDER BY wave_seq", (wid,))
        axes = rows(con, "SELECT * FROM axes ORDER BY id")
        evs = rows(con, "SELECT * FROM events WHERE wave_id=? ORDER BY id ASC", (wid,))
        auth = authority_row(con)

    wd = _wave_dict(w)
    overlap, intervals, order = _trace_from_cmds(cmds)
    axis_map = {a["id"]: a for a in axes}
    moving_now = [a["id"] for a in axes if a["state"] == "moving" and a["id"] in WAVE_AXES]
    serial_held = (w["mode"] != MODE_SERIAL) or (overlap <= 0.05)
    before_j3 = w.get("before_j3")
    after_j3 = w.get("after_j3")
    wrist_untouched = (
        before_j3 is None or after_j3 is None or abs(float(after_j3) - float(before_j3)) < 1e-9
    )
    return {
        "wave": wd,
        "authority": {"mode": auth["mode"], "编排档": MODE_NAMES[auth["mode"]]},
        "mode": w["mode"],
        "编排档": MODE_NAMES[w["mode"]],
        "commands": cmds,
        "指令槽两笔": cmds,
        "axes": axes,
        "events": evs,
        "事记": evs,
        "trace": {
            "overlap": bool(overlap > 0.05),
            "重叠运动": bool(overlap > 0.05),
            "overlap_seconds": overlap,
            "重叠秒": overlap,
            "completion_order": order,
            "完成序": "→".join(order) if order else None,
            "intervals": intervals,
            "运动窗": intervals,
            "serial_invariant_held": serial_held,
            "串行无重叠": serial_held if w["mode"] == MODE_SERIAL else None,
            "parallel_overlap_observed": (w["mode"] == MODE_PARALLEL and overlap > 0.05),
            "moving_now": moving_now,
            "当前运动轴": moving_now,
            "dual_moving_now": len(moving_now) >= 2,
        },
        "final_angles": {
            "J1": w.get("after_j1"),
            "J2": w.get("after_j2"),
            "J3": w.get("after_j3"),
        },
        "两轴终角": {"J1": w.get("after_j1"), "J2": w.get("after_j2")},
        "wrist": {
            "axis_id": WRIST_AXIS,
            "name": axis_map.get(WRIST_AXIS, {}).get("name", "腕滚"),
            "before": before_j3,
            "after": after_j3,
            "untouched": wrist_untouched,
        },
    }


def list_waves() -> list[dict]:
    with db() as con:
        ws = rows(con, "SELECT * FROM waves ORDER BY id DESC LIMIT 50")
        out = []
        for w in ws:
            cmds = rows(con, "SELECT id, axis_id, status, wave_seq FROM commands WHERE wave_id=? ORDER BY wave_seq", (w["id"],))
            wd = _wave_dict(w)
            wd["command_ids"] = [c["id"] for c in cmds]
            wd["指令号"] = [c["id"] for c in cmds]
            wd["command_status"] = {c["axis_id"]: c["status"] for c in cmds}
            out.append(wd)
        return out


def latest_wave() -> dict | None:
    with db() as con:
        w = one(con, "SELECT id FROM waves ORDER BY id DESC LIMIT 1")
    if not w:
        return None
    return wave_detail(w["id"])


# ---------------------------------------------------------------- 合缝与冷加载
def wave_seam() -> tuple[list[str], int, int]:
    bad: list[str] = []
    with db() as con:
        waves = rows(con, "SELECT * FROM waves")
        running = rows(con, "SELECT id FROM waves WHERE status='running'")
        for w in waves:
            cmds = rows(con, "SELECT * FROM commands WHERE wave_id=? ORDER BY wave_seq", (w["id"],))
            if len(cmds) != 2:
                continue
            overlap, _, order = _trace_from_cmds(cmds)
            if w["status"] == "done":
                if any(c["status"] != "done" for c in cmds):
                    bad.append(f"波#{w['id']} 标记 done 但指令未全 done")
                if w["mode"] == MODE_SERIAL and overlap > 0.05:
                    bad.append(f"波#{w['id']} 串行档却出现双轴运动窗重叠 {overlap:.2f}s")
                if w["mode"] == MODE_PARALLEL and overlap <= 0.05:
                    bad.append(f"波#{w['id']} 并行档却无重叠运动迹，疑似第二笔被等拒")
                if not order:
                    bad.append(f"波#{w['id']} 缺两轴完成序")
                if w.get("after_j1") is None or w.get("after_j2") is None:
                    bad.append(f"波#{w['id']} 缺两轴终角账")
            elif w["status"] == "running":
                # 在途波允许存在（工人活着）；这里只查指令/轴态硬矛盾交给 verify 既有检查。
                pass
    return bad, len(waves), len(running)


def reconcile_on_startup() -> None:
    """冷加载后旧进程的在途工人已死：把残留 running 波账收口为 aborted，不留假 running。"""
    with db() as con:
        stale = rows(con, "SELECT id FROM waves WHERE status='running'")
        for w in stale:
            wid = w["id"]
            con.execute(
                "UPDATE waves SET status='aborted', finished_at=? WHERE id=? AND status='running'",
                (now_ms(), wid),
            )
            con.execute(
                "UPDATE commands SET status='aborted', note=COALESCE(note,'') || ' · 冷加载中断' "
                "WHERE wave_id=? AND status IN ('queued','running')",
                (wid,),
            )
            log(con, "wave_recover", f"冷加载：波#{wid} 在途工人随旧进程退出，编排账记 aborted",
                wave_id=wid, at=now_ms())
