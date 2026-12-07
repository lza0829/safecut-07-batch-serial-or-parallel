import React, { useCallback, useEffect, useRef, useState } from "react";
import { api } from "../api";
import { stateZh } from "../format";

const MODE_LABEL = { serial: "串行", parallel: "并行" };
const WAVE_CODE = "dual-wave-jia";
const MODE_CONTRACT = {
  serial: "提交后同一时刻不得两轴都运动中；一笔成功终态后另一笔才起步，完成序可抄。",
  parallel: "两轴可同时运动或同时完成，互不等待；第二笔同发，不得被当成等第一笔成功而永久拒。",
};
const CMD_STATUS_ZH = {
  queued: "待发",
  running: "运动中",
  done: "到位",
  cut: "急停切断",
  held: "急停冻结",
  aborted: "中止",
};
const WAVE_STATUS_ZH = { running: "在途", done: "收口", aborted: "未收口", failed: "失败" };

function shortTs(s) {
  if (!s) return "—";
  const m = String(s).match(/T(\d{2}:\d{2}:\d{2})(?:\.(\d{1,3}))?/);
  if (!m) return String(s);
  return m[2] ? `${m[1]}.${m[2].padEnd(3, "0")}` : m[1];
}

function angle(a) {
  return a == null ? "—" : Number(a).toFixed(1);
}

export default function Orchestrate() {
  const [mode, setMode] = useState("");
  const [switching, setSwitching] = useState("");
  const [modeMsg, setModeMsg] = useState(null);
  const [axes, setAxes] = useState([]);
  const [estop, setEstop] = useState(null);
  const [interlocks, setInterlocks] = useState([]);
  const [tJ1, setTJ1] = useState("60");
  const [tJ2, setTJ2] = useState("90");
  const [sending, setSending] = useState(false);
  const [msg, setMsg] = useState(null);
  const [detail, setDetail] = useState(null);
  const [currentId, setCurrentId] = useState(null);
  const [waves, setWaves] = useState([]);
  const [samples, setSamples] = useState([]);
  const [dualHits, setDualHits] = useState(0);
  const pollRef = useRef(null);
  const sampleCount = useRef(0);

  const stopPoll = useCallback(() => {
    if (pollRef.current) {
      clearTimeout(pollRef.current);
      pollRef.current = null;
    }
  }, []);

  const refreshSafety = useCallback(async () => {
    const [es, il, ax] = await Promise.all([
      api.estop().catch(() => null),
      api.interlocks().catch(() => []),
      api.axes().catch(() => []),
    ]);
    setEstop(es);
    setInterlocks(Array.isArray(il) ? il : []);
    setAxes(Array.isArray(ax) ? ax : []);
  }, []);

  const loadWaves = useCallback(async () => {
    const w = await api.orchWaves().catch(() => []);
    setWaves(Array.isArray(w) ? w : []);
  }, []);

  const pollWave = useCallback((id) => {
    stopPoll();
    const tick = async () => {
      try {
        const d = await api.orchWave(id);
        setDetail(d);
        if (d && d.trace) {
          const moving = d.trace.moving_now || [];
          sampleCount.current += 1;
          setSamples((prev) => [...prev.slice(-23), { n: sampleCount.current, moving }]);
          if (d.trace.dual_moving_now) setDualHits((n) => n + 1);
        }
        if (d && d.wave && d.wave.status === "running") {
          pollRef.current = setTimeout(tick, 200);
        } else {
          setSending(false);
          await loadWaves();
          await refreshSafety();
        }
      } catch (e) {
        setMsg({ text: `抄波账失败：${String(e.message || e)}`, bad: true });
        pollRef.current = setTimeout(tick, 600);
      }
    };
    pollRef.current = setTimeout(tick, 120);
  }, [loadWaves, refreshSafety, stopPoll]);

  useEffect(() => {
    let cancelled = false;
    (async () => {
      const [m, ax, es, il, latest, wl] = await Promise.all([
        api.orchMode().catch(() => null),
        api.axes().catch(() => []),
        api.estop().catch(() => null),
        api.interlocks().catch(() => []),
        api.orchLatest().catch(() => null),
        api.orchWaves().catch(() => []),
      ]);
      if (cancelled) return;
      if (m && m.mode) setMode(m.mode);
      setAxes(Array.isArray(ax) ? ax : []);
      setEstop(es);
      setInterlocks(Array.isArray(il) ? il : []);
      setWaves(Array.isArray(wl) ? wl : []);
      if (latest && latest.wave) {
        setDetail(latest);
        setCurrentId(latest.wave.id);
        if (latest.wave.status === "running") pollWave(latest.wave.id);
      }
    })();
    return () => {
      cancelled = true;
      stopPoll();
    };
  }, [pollWave, stopPoll]);

  const axisById = (id) => axes.find((a) => a.id === id);
  const axisPos = (id) => {
    const a = axisById(id);
    return a ? Number(a.pos) : null;
  };

  const safetyReady =
    !!estop && !estop.engaged && interlocks.length > 0 && interlocks.every((i) => i.closed);
  const closedCount = interlocks.filter((i) => i.closed).length;

  const switchMode = async (m) => {
    if (switching || m === mode) return;
    setSwitching(m);
    setModeMsg(null);
    try {
      const r = await api.setOrchMode(m);
      setMode(r.mode || m);
      setModeMsg({ text: r.说明 || `编排口已拨到${MODE_LABEL[m]}`, bad: false });
    } catch (e) {
      setModeMsg({ text: `拨口被拒：${String(e.message || e)}`, bad: true });
    } finally {
      setSwitching("");
    }
  };

  const sendWave = async () => {
    if (sending) return;
    const j1 = Number(tJ1);
    const j2 = Number(tJ2);
    if (!Number.isFinite(j1) || !Number.isFinite(j2)) {
      setMsg({ text: "两轴目标角必须是数字", bad: true });
      return;
    }
    setSending(true);
    setMsg(null);
    setSamples([]);
    setDualHits(0);
    try {
      const r = await api.orchSendWave({ code: WAVE_CODE, targets: { J1: j1, J2: j2 } });
      if (String(r.结果 || "").includes("拒") || String(r.结果 || "").includes("失败")) {
        setMsg({ text: r.说明 || r.结果 || "发波被拒", bad: true });
        setSending(false);
        return;
      }
      setMsg({ text: r.说明 || "波已发", bad: false });
      setCurrentId(r.wave_id);
      const d = await api.orchWave(r.wave_id);
      setDetail(d);
      pollWave(r.wave_id);
    } catch (e) {
      setMsg({ text: `发波失败：${String(e.message || e)}`, bad: true });
      setSending(false);
    }
  };

  const openWave = async (id) => {
    stopPoll();
    setCurrentId(id);
    const d = await api.orchWave(id).catch(() => null);
    if (d) {
      setDetail(d);
      if (d.wave && d.wave.status === "running") {
        setSending(true);
        pollWave(id);
      }
    }
  };

  const trace = detail?.trace;
  const wave = detail?.wave;
  const modeDrift = wave && mode && wave.mode !== mode;
  const doneText = wave && wave.status === "done"
    ? wave.mode === "serial"
      ? `串行波 #${wave.id} 已收口：两笔严格先后，完成序 ${trace?.完成序 || wave.order_zh || "—"}；运动窗不相交，无两轴同时运动，两轴终角已钉账。`
      : `并行波 #${wave.id} 已收口：两笔重叠运动 ${trace?.overlap_seconds ?? wave.overlap_seconds ?? 0}s，第二笔同发未被拒；完成迹 ${trace?.完成序 || wave.order_zh || "同拍"}，两轴终角已钉账。`
    : null;

  return (
    <div className="page" data-page="orchestrate" id="orch-page">
      <h2>多轴编排</h2>
      <p className="sub">
        一次落 <code>dual-wave-jia</code>：肩转 J1、肘折 J2 各一笔到位，两笔同属一波；腕滚 J3 不参与。
        同波怎么跑只听这一页新开的<b>编排口</b>——串行还是并行，同一时刻只有一种权威档。
      </p>

      {/* 编排口：唯一权威开关 */}
      <div className="panel orch-authority">
        <div className="row" style={{ justifyContent: "space-between" }}>
          <div>
            <div className="orch-kicker">编排口 · 唯一权威（后端单行持久化，整页重进/冷加载都在）</div>
            <div id="orch-mode-current" className="mode-readout" data-current-mode={mode}>
              当前编排口：{mode ? `${MODE_LABEL[mode]}（${mode}）` : "读取中…"}
            </div>
          </div>
          <div
            className="seg-switch"
            id="orch-mode-switch"
            role="group"
            aria-label="编排口串行或并行"
            data-authority="orch-mode"
          >
            <button
              type="button"
              id="orch-mode-serial"
              data-mode="serial"
              aria-pressed={mode === "serial"}
              className={"seg-btn" + (mode === "serial" ? " on serial" : "")}
              disabled={switching !== ""}
              onClick={() => switchMode("serial")}
            >
              <span className="seg-main">串行</span>
              <span className="seg-sub">严格先后</span>
            </button>
            <button
              type="button"
              id="orch-mode-parallel"
              data-mode="parallel"
              aria-pressed={mode === "parallel"}
              className={"seg-btn" + (mode === "parallel" ? " on parallel" : "")}
              disabled={switching !== ""}
              onClick={() => switchMode("parallel")}
            >
              <span className="seg-main">并行</span>
              <span className="seg-sub">重叠运动</span>
            </button>
          </div>
        </div>
        <div className="orch-contract">
          <span className={"contract-tag " + (mode === "serial" ? "on" : "")}>串行契约</span>
          <span>{MODE_CONTRACT.serial}</span>
          <span className={"contract-tag " + (mode === "parallel" ? "on" : "")}>并行契约</span>
          <span>{MODE_CONTRACT.parallel}</span>
        </div>
        {modeMsg && <div className={"flash" + (modeMsg.bad ? " bad" : "")}>{modeMsg.text}</div>}
      </div>

      {/* 安全前提 + 抄角 + 波单 */}
      <div className="panel">
        <div className="row safety-row">
          <span className={"safety-chip " + (estop && !estop.engaged ? "ok" : "bad")}>
            急停柱：{estop ? (estop.engaged ? `按下·${estop.reason || ""}` : "松开") : "…"}
          </span>
          <span className={"safety-chip " + (closedCount === interlocks.length && interlocks.length ? "ok" : "bad")}>
            互锁环：{closedCount}/{interlocks.length || "?"} 闭合
          </span>
          <span className={"safety-chip " + (safetyReady ? "ok" : "warn")}>
            {safetyReady ? "安切合缝前提满足，可发波" : "前提未满足，发波会被后端回绝"}
          </span>
          <button type="button" className="ghost" onClick={refreshSafety}>刷新安全态/抄角</button>
        </div>

        <div className="orch-angles">
          {axes.map((a) => (
            <div key={a.id} className={"angle-card" + (a.id === "J3" ? " wrist" : "")}>
              <div className="angle-head"><strong>{a.id}</strong> {a.name}</div>
              <div className="angle-val">{Number(a.pos).toFixed(1)}°</div>
              <div className="angle-meta">软限 [{a.soft_min}, {a.soft_max}] · {stateZh(a.state)}</div>
              {a.id === "J3" && <div className="wrist-note">腕滚 · 本波不发令、不允许被误动</div>}
            </div>
          ))}
        </div>

        <div className="row orch-form">
          <label htmlFor="orch-target-j1">J1 肩转目标(°)</label>
          <input id="orch-target-j1" value={tJ1} onChange={(e) => setTJ1(e.target.value)} inputMode="decimal" />
          <label htmlFor="orch-target-j2">J2 肘折目标(°)</label>
          <input id="orch-target-j2" value={tJ2} onChange={(e) => setTJ2(e.target.value)} inputMode="decimal" />
          <button
            type="button"
            className="ghost"
            onClick={() => { setTJ1("60"); setTJ2("90"); }}
          >
            标准波单 J1=60 / J2=90
          </button>
          <button
            type="button"
            id="orch-send"
            className="orch-send-btn"
            disabled={sending}
            onClick={sendWave}
          >
            {sending ? "波在途…" : "发波 · dual-wave-jia"}
          </button>
        </div>
        <p className="sub" style={{ marginBottom: 0 }}>
          目标均取轴册软限内值；后端按限幅钉处置越界。提交即开波账并落两笔指令，返回两个指令号。
        </p>
        {msg && <div className={"flash" + (msg.bad ? " bad" : "")}>{msg.text}</div>}
      </div>

      {/* 本波五处同窗：口档 / 两指令号 / 重叠迹 / 两轴终角 / 事记 */}
      <div className="panel" id="orch-trace">
        <div className="row" style={{ justifyContent: "space-between" }}>
          <h3 style={{ margin: 0 }}>本波账 · 五处同窗核对</h3>
          <button type="button" className="ghost" onClick={() => currentId && openWave(currentId)}>刷新本波</button>
        </div>

        {!detail && (
          <div className="flash">还没有波账：先在上方抄两轴角，拨定编排口，再发 dual-wave-jia。</div>
        )}

        {detail && wave && (
          <div className="wave-board" data-wave-id={wave.id}>
            <div className="row wave-head-row">
              <span className="wave-id">波 #{wave.id}</span>
              <code className="wave-code">{wave.code}</code>
              <span className={"tag mode-tag " + (wave.mode === "serial" ? "serial" : "parallel")}>
                本波口档：{detail.编排档}（{wave.mode}）
              </span>
              <span className={"tag wave-status " + wave.status}>{WAVE_STATUS_ZH[wave.status] || wave.status}</span>
              <span className="sub" style={{ margin: 0 }}>
                当前权威口：{detail.authority?.编排档}（{detail.authority?.mode}）
                {modeDrift ? ` · 口已拨到${MODE_LABEL[mode]}，旧波账快照仍为${detail.编排档}` : " · 与本波口档一致"}
              </span>
            </div>

            <div className="cmd-slots">
              {(detail.commands || []).map((c) => {
                const ax = axisById(c.axis_id);
                return (
                  <div key={c.id} className={"cmd-card status-" + c.status} data-command-id={c.id}>
                    <div className="cmd-card-head">
                      <span className="cmd-id">指令 #{c.id}</span>
                      <span className="cmd-axis">{c.axis_id} {ax ? ax.name : ""}</span>
                      <span className={"tag cmd-status " + c.status}>{CMD_STATUS_ZH[c.status] || c.status}</span>
                    </div>
                    <div className="cmd-target">到位目标：{angle(c.target)}° · 速度 {c.speed ?? "—"}</div>
                    <div className="cmd-window">
                      运动窗：{shortTs(c.started_at)} → {shortTs(c.finished_at)}
                      {c.move_ms != null ? `（${(c.move_ms / 1000).toFixed(1)}s 窗）` : ""}
                    </div>
                    <div className="cmd-note">{c.note}</div>
                  </div>
                );
              })}
            </div>

            <div className="trace-badges">
              <span className={"badge " + (trace?.重叠运动 ? "warn" : "ok")} id="orch-overlap" data-overlap={trace?.重叠运动 ? "1" : "0"}>
                重叠运动迹：{trace?.重叠运动 ? `是 · ${trace.overlap_seconds}s` : "否 · 两运动窗不相交"}
              </span>
              {wave.mode === "serial" && (
                <span className={"badge " + (trace?.serial_invariant_held ? "ok" : "bad")} id="orch-serial-guard">
                  串行同一时刻无双轴 moving：{trace?.serial_invariant_held ? "成立" : "矛盾"}
                </span>
              )}
              {wave.mode === "parallel" && (
                <span className={"badge " + (trace?.parallel_overlap_observed ? "ok" : "bad")} id="orch-parallel-guard">
                  并行重叠已观测且第二笔未拒：{trace?.parallel_overlap_observed ? "成立" : "未成立"}
                </span>
              )}
              <span className="badge steel" id="orch-order" data-order={trace?.完成序 || ""}>
                两轴完成序：{trace?.完成序 || (wave.status === "running" ? "在途待定" : "—")}
              </span>
              <span className="badge steel">页面轮询抓到双轴同动样本：{dualHits} 次</span>
            </div>

            <div className="sample-strip" aria-label="运动采样">
              {samples.length === 0 && <span className="sub">轮询采样将显示每拍哪些轴在运动。</span>}
              {samples.map((s) => {
                const set = new Set(s.moving);
                const cls = set.size >= 2 ? "chip dual" : set.size === 1 ? "chip single" : "chip idle";
                const txt = set.size >= 2 ? `${[...set].join("+")} 同动`
                  : set.size === 1 ? `${[...set][0]} 动` : "全闲";
                return <span key={s.n} className={cls} title={`第 ${s.n} 拍`}>{txt}</span>;
              })}
            </div>

            <table className="final-table" id="orch-final-angles">
              <thead><tr><th>轴</th><th>名称</th><th>发波前角（批前抄）</th><th>波终角</th><th>当前轴态灯角</th><th>核对</th></tr></thead>
              <tbody>
                {["J1", "J2", "J3"].map((aid) => {
                  const ax = (detail.axes || []).find((a) => a.id === aid);
                  const before = aid === "J1" ? wave.before_j1 : aid === "J2" ? wave.before_j2 : wave.before_j3;
                  const after = detail.final_angles?.[aid];
                  const isWrist = aid === "J3";
                  const untouched = isWrist ? detail.wrist?.untouched : Math.abs(Number(after) - Number(wave.targets_obj?.[aid] ?? after)) < 0.05 || wave.status !== "done";
                  return (
                    <tr key={aid} className={isWrist ? "wrist-row" : ""}>
                      <td>{aid}</td>
                      <td>{ax?.name || "—"}</td>
                      <td>{angle(before)}°</td>
                      <td><strong>{angle(after)}°</strong></td>
                      <td>{ax ? `${Number(ax.pos).toFixed(1)}° · ${stateZh(ax.state)}` : "—"}</td>
                      <td>
                        {isWrist
                          ? (detail.wrist?.untouched ? <span className="badge ok">腕滚未误动 ✓</span> : <span className="badge bad">腕滚被改动 ✗</span>)
                          : (wave.status === "done" ? <span className="badge ok">终态到位 ✓</span> : <span className="badge steel">在途</span>)}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>

            <div className="event-timeline" id="orch-events">
              <div className="timeline-title">事记时间线（按时间序，两轴完成事件分开成条）</div>
              {(detail.events || []).length === 0 && <div className="sub">本波暂无事记。</div>}
              {(detail.events || []).map((e) => (
                <div key={e.id} className={"timeline-item kind-" + e.kind}>
                  <span className="timeline-at">{shortTs(e.at)}</span>
                  <span className="timeline-kind">{e.kind}</span>
                  <span className="timeline-detail">{e.detail}</span>
                </div>
              ))}
            </div>

            {doneText && <div className={"flash " + (wave.status === "done" ? "" : "bad")}>{doneText}</div>}
          </div>
        )}
      </div>

      {/* 波账历史：离开本页去轴册再回来，账还在 */}
      <div className="panel">
        <div className="row" style={{ justifyContent: "space-between" }}>
          <h3 style={{ margin: 0 }}>dual-wave 波账（近 50 波）</h3>
          <button type="button" className="ghost" onClick={loadWaves}>刷新波账</button>
        </div>
        <table className="wave-history">
          <thead>
            <tr><th>波号</th><th>代号</th><th>口档</th><th>状态</th><th>两指令号</th><th>重叠迹</th><th>完成序</th><th>终角 J1/J2</th><th>开波时间</th></tr>
          </thead>
          <tbody>
            {waves.length === 0 && <tr><td colSpan={9} className="sub">尚无波账。</td></tr>}
            {waves.map((w) => (
              <tr
                key={w.id}
                data-wave-id={w.id}
                className={currentId === w.id ? "row-selected" : ""}
                onClick={() => openWave(w.id)}
                style={{ cursor: "pointer" }}
                title="点开看本波五处同窗"
              >
                <td>#{w.id}</td>
                <td><code>{w.code}</code></td>
                <td><span className={"tag mode-tag " + w.mode}>{w.mode_name || MODE_LABEL[w.mode]}</span></td>
                <td>{WAVE_STATUS_ZH[w.status] || w.status}</td>
                <td>{(w.command_ids || []).map((c) => `#${c}`).join(" / ")}</td>
                <td>{w.overlap ? `重叠 ${w.overlap_seconds}s` : "不重叠"}</td>
                <td>{w.order_zh || "—"}</td>
                <td>{angle(w.after_j1)} / {angle(w.after_j2)}</td>
                <td>{shortTs(w.created_at)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}
