#!/usr/bin/env python3
"""八性代码质量审查平台 · Web API 与静态前端服务。

零外部依赖（仅用 Python 标准库 + 项目内 report_validate / scoring），支持：
- 质量看板总览（KPI、历史趋势、8 维度均分、项目排行）
- 批次与运行记录浏览（results/<date>/<run_id>/_run.json）
- Markdown 报告在线阅读与结构化解析（单项目报告 + _summary.md）
- 项目清单查看、触发扫描任务（run_daily.py）与实时日志轮询
- 生产模式下自动托管 frontend/dist 静态资源

用法：
    python3 runner/web_server.py --port 8787
    python3 runner/web_server.py --data-dir /data/ai-audit/output --port 8787
"""
from __future__ import annotations

import argparse
import base64
import calendar
import concurrent.futures as cf
import csv
import datetime as dt
import io
try:
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore[assignment]
import hmac
import json
import mimetypes
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import traceback
import urllib.parse
import uuid
import zipfile
from collections import deque
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RUNNER_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(RUNNER_DIR))

import doctor  # noqa: E402
import docx_export  # noqa: E402
import mailer  # noqa: E402
import platform_db  # noqa: E402
import report_validate  # noqa: E402
import scoring  # noqa: E402
import vcs  # noqa: E402
import xlsx_export  # noqa: E402
from adapters import summary as summary_adapter  # noqa: E402

SAFE_SEG_RE = re.compile(r"^[A-Za-z0-9._-]+$")
LEVELS = ("P0", "P1", "P2", "P3")
SCAN_TASKS: dict[str, dict] = {}
SCAN_LOCK = threading.Lock()
REPORT_CACHE: dict[tuple[str, int, str], dict] = {}
REPORT_CACHE_LOCK = threading.Lock()
REPORT_CACHE_MAX = 256
AUTH_COOKIE_NAME = "audit_session"
SESSION_TTL_SEC = 24 * 3600
LOGIN_WINDOW_SEC = 300
LOGIN_MAX_FAILURES = 10
AUTH_LOCK = threading.Lock()
SESSIONS: dict[str, float] = {}
LOGIN_FAILURES: dict[str, deque[float]] = {}
SCHEDULE_LOCK = threading.Lock()
TIME_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
ACTIVE_PROJECT_SEEN: dict[str, float] = {}
ACTIVE_SEEN_LOCK = threading.Lock()


def _default_schedule(plan_id: str = "default", name: str = "默认定时计划") -> dict:
    return {
        "id": plan_id,
        "name": name,
        "enabled": False,
        "time": "02:00",
        "weekdays": [1, 2, 3, 4, 5, 6, 7],
        "fast": True,
        "resume": True,
        "force_full": False,
        "departments": [],
        "only": [],
        "last_triggered_slot": None,
        "last_triggered_at": None,
        "last_task_id": None,
        "last_error": None,
    }


def _schedule_file(output_dir: Path) -> Path:
    return output_dir / "state" / "schedule.json"


def _normalize_plan(raw: dict, fallback_id: str = "default", fallback_name: str = "默认定时计划") -> dict:
    base = _default_schedule(plan_id=fallback_id, name=fallback_name)
    if isinstance(raw, dict):
        for k in base:
            if k in raw:
                base[k] = raw[k]
    pid = str(base.get("id") or fallback_id).strip()
    if not _is_safe_segment(pid):
        pid = fallback_id
    base["id"] = pid
    base["name"] = str(base.get("name") or fallback_name).strip()[:60] or fallback_name
    base["enabled"] = bool(base.get("enabled", False))
    base["time"] = str(base.get("time") or "02:00").strip()
    raw_days = base.get("weekdays")
    if isinstance(raw_days, list):
        base["weekdays"] = sorted({int(d) for d in raw_days if str(d).isdigit() and 1 <= int(d) <= 7}) or [1, 2, 3, 4, 5, 6, 7]
    else:
        base["weekdays"] = [1, 2, 3, 4, 5, 6, 7]
    base["fast"] = bool(base.get("fast", True))
    base["resume"] = bool(base.get("resume", True))
    base["force_full"] = bool(base.get("force_full", False))
    raw_depts = base.get("departments")
    base["departments"] = [str(x).strip() for x in raw_depts if str(x).strip()] if isinstance(raw_depts, list) else []
    raw_only = base.get("only")
    base["only"] = [str(x).strip() for x in raw_only if _is_safe_segment(str(x).strip())] if isinstance(raw_only, list) else []
    return base


def _default_auto_stop() -> dict:
    return {
        "enabled": True,
        "time": "08:30",
        "weekdays": [1, 2, 3, 4, 5],
        "last_triggered_slot": None,
        "last_triggered_at": None,
        "last_stopped_tasks": [],
        "last_note": None,
    }


def _normalize_auto_stop(raw: dict | None) -> dict:
    base = _default_auto_stop()
    if isinstance(raw, dict):
        for k in base:
            if k in raw:
                base[k] = raw[k]
    base["enabled"] = bool(base.get("enabled", True))
    t = str(base.get("time") or "08:30").strip()
    base["time"] = t if TIME_HHMM_RE.fullmatch(t) else "08:30"
    raw_days = base.get("weekdays")
    if isinstance(raw_days, list):
        base["weekdays"] = sorted({int(d) for d in raw_days if str(d).isdigit() and 1 <= int(d) <= 7}) or [1, 2, 3, 4, 5]
    else:
        base["weekdays"] = [1, 2, 3, 4, 5]
    if not isinstance(base.get("last_stopped_tasks"), list):
        base["last_stopped_tasks"] = []
    return base


def _load_schedule_state(output_dir: Path) -> tuple[list[dict], dict]:
    """读取多计划 schedule.json 与工作时间自动停止策略；自动兼容旧单计划格式。"""
    raw = _read_json(_schedule_file(output_dir))
    if isinstance(raw, dict):
        auto_stop = _normalize_auto_stop(raw.get("auto_stop"))
        if isinstance(raw.get("plans"), list):
            plans = [
                _normalize_plan(p, fallback_id=f"plan-{idx + 1}", fallback_name=f"定时计划 {idx + 1}")
                for idx, p in enumerate(raw["plans"])
                if isinstance(p, dict)
            ]
            return plans, auto_stop
        # 兼容旧单条格式
        return [_normalize_plan(raw, fallback_id="default", fallback_name="默认定时计划")], auto_stop
    return [_default_schedule()], _default_auto_stop()


def _load_schedule_plans(output_dir: Path) -> list[dict]:
    plans, _ = _load_schedule_state(output_dir)
    return plans


def _load_schedule(output_dir: Path) -> dict:
    plans = _load_schedule_plans(output_dir)
    return plans[0] if plans else _default_schedule()


def _save_schedule_state(output_dir: Path, plans: list[dict], auto_stop: dict | None = None) -> None:
    target = _schedule_file(output_dir)
    target.parent.mkdir(parents=True, exist_ok=True)
    if auto_stop is None:
        _, auto_stop = _load_schedule_state(output_dir)
    payload = {"version": 2, "plans": plans, "auto_stop": _normalize_auto_stop(auto_stop)}
    tmp = target.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, target)


def _save_schedule_plans(output_dir: Path, plans: list[dict]) -> None:
    _save_schedule_state(output_dir, plans, None)


def _next_run_at(schedule: dict, now_dt: dt.datetime | None = None) -> str | None:
    if not schedule.get("enabled"):
        return None
    m = TIME_HHMM_RE.fullmatch(str(schedule.get("time") or ""))
    weekdays = set(schedule.get("weekdays") or [])
    if not m or not weekdays:
        return None
    hour, minute = int(m.group(1)), int(m.group(2))
    now = now_dt or dt.datetime.now()
    for offset in range(0, 8):
        cand_date = now.date() + dt.timedelta(days=offset)
        if cand_date.isoweekday() not in weekdays:
            continue
        cand = dt.datetime.combine(cand_date, dt.time(hour, minute))
        slot = cand.strftime("%Y-%m-%d %H:%M")
        if cand >= now.replace(second=0, microsecond=0) and slot != schedule.get("last_triggered_slot"):
            if cand > now or (cand.strftime("%Y-%m-%d %H:%M") == now.strftime("%Y-%m-%d %H:%M")):
                return slot
    return None


def _build_schedule_response(plans: list[dict], now_dt: dt.datetime | None = None,
                             auto_stop: dict | None = None) -> dict:
    now = now_dt or dt.datetime.now()
    enriched: list[dict] = []
    earliest_slot: str | None = None
    earliest_name: str | None = None
    for p in plans:
        item = dict(p)
        nxt = _next_run_at(item, now)
        item["next_run_at"] = nxt
        enriched.append(item)
        if nxt and (earliest_slot is None or nxt < earliest_slot):
            earliest_slot = nxt
            earliest_name = item.get("name") or item.get("id")
    primary = enriched[0] if enriched else _default_schedule()
    as_cfg = _normalize_auto_stop(auto_stop)
    as_cfg["next_stop_at"] = _next_run_at(as_cfg, now)
    return {
        "plans": enriched,
        "schedule": primary,
        "auto_stop": as_cfg,
        "next_run_at": earliest_slot,
        "next_plan_name": earliest_name,
        "server_time": now.strftime("%Y-%m-%d %H:%M:%S"),
    }


def _validate_single_plan(payload: dict, existing: dict | None, idx: int) -> tuple[dict | None, str | None]:
    cur = existing or _default_schedule(plan_id=f"plan-{uuid.uuid4().hex[:8]}", name=f"定时计划 {idx + 1}")
    raw_id = str(payload.get("id") or cur["id"]).strip()
    pid = raw_id if _is_safe_segment(raw_id) else f"plan-{uuid.uuid4().hex[:8]}"
    name = str(payload.get("name", cur["name"]) or "").strip()[:60] or f"定时计划 {idx + 1}"
    enabled = bool(payload.get("enabled", cur["enabled"]))
    time_str = str(payload.get("time", cur["time"])).strip()
    if not TIME_HHMM_RE.fullmatch(time_str):
        return None, f"计划「{name}」的执行时间格式必须为 HH:MM（24 小时制，例如 21:30）"
    raw_days = payload.get("weekdays", cur["weekdays"])
    if not isinstance(raw_days, list):
        return None, f"计划「{name}」的 weekdays 必须为 1–7 的整数列表"
    try:
        weekdays = sorted({int(d) for d in raw_days if 1 <= int(d) <= 7})
    except (TypeError, ValueError):
        return None, f"计划「{name}」的 weekdays 必须为 1–7 的整数列表"
    if enabled and not weekdays:
        return None, f"启用计划「{name}」时至少需要选择一个星期"
    fast = bool(payload.get("fast", cur["fast"]))
    resume = bool(payload.get("resume", cur["resume"]))
    force_full = bool(payload.get("force_full", cur["force_full"]))
    if resume and force_full:
        return None, f"计划「{name}」中 --resume 不能与 --force-full 同时启用"
    raw_only = payload.get("only", cur["only"])
    if not isinstance(raw_only, list):
        return None, f"计划「{name}」的 only 必须为项目 ID 列表"
    only = list(dict.fromkeys(str(x).strip() for x in raw_only if _is_safe_segment(str(x).strip())))
    raw_depts = payload.get("departments", cur.get("departments", []))
    if not isinstance(raw_depts, list):
        return None, f"计划「{name}」的 departments 必须为板块名称列表"
    departments = list(dict.fromkeys(str(x).strip()[:80] for x in raw_depts if str(x).strip()))
    merged = dict(cur)
    merged.update({
        "id": pid,
        "name": name,
        "enabled": enabled,
        "time": time_str,
        "weekdays": weekdays or [1, 2, 3, 4, 5, 6, 7],
        "fast": fast,
        "resume": resume,
        "force_full": force_full,
        "departments": departments,
        "only": only,
    })
    return merged, None


def _validate_auto_stop(raw: dict, existing: dict) -> tuple[dict | None, str | None]:
    enabled = bool(raw.get("enabled", existing["enabled"]))
    time_str = str(raw.get("time", existing["time"])).strip()
    if not TIME_HHMM_RE.fullmatch(time_str):
        return None, "自动停止时间格式必须为 HH:MM（24 小时制，例如 08:30）"
    raw_days = raw.get("weekdays", existing["weekdays"])
    if not isinstance(raw_days, list):
        return None, "自动停止的 weekdays 必须为 1–7 的整数列表"
    try:
        weekdays = sorted({int(d) for d in raw_days if 1 <= int(d) <= 7})
    except (TypeError, ValueError):
        return None, "自动停止的 weekdays 必须为 1–7 的整数列表"
    if enabled and not weekdays:
        return None, "启用自动停止时至少需要选择一个星期"
    merged = dict(existing)
    merged.update({
        "enabled": enabled,
        "time": time_str,
        "weekdays": weekdays or [1, 2, 3, 4, 5],
    })
    return merged, None


def _update_schedule(output_dir: Path, payload: dict) -> dict:
    with SCHEDULE_LOCK:
        cur_plans, cur_auto_stop = _load_schedule_state(output_dir)
        next_auto_stop = dict(cur_auto_stop)
        has_auto_stop = isinstance(payload.get("auto_stop"), dict)
        if has_auto_stop:
            validated_as, err_as = _validate_auto_stop(payload["auto_stop"], cur_auto_stop)
            if err_as or validated_as is None:
                return {"bad_request": True, "error": err_as or "自动停止配置无效"}
            next_auto_stop = validated_as

        by_id = {p["id"]: p for p in cur_plans}
        if isinstance(payload.get("plans"), list):
            raw_list = payload["plans"]
            if len(raw_list) > 50:
                return {"bad_request": True, "error": "定时计划最多支持配置 50 条"}
            next_plans: list[dict] = []
            seen_ids: set[str] = set()
            for idx, item in enumerate(raw_list):
                if not isinstance(item, dict):
                    return {"bad_request": True, "error": "plans 列表中每项必须为 JSON 对象"}
                existing = by_id.get(str(item.get("id") or "").strip())
                validated, err = _validate_single_plan(item, existing, idx)
                if err or validated is None:
                    return {"bad_request": True, "error": err or "定时计划参数无效"}
                if validated["id"] in seen_ids:
                    validated["id"] = f"plan-{uuid.uuid4().hex[:8]}"
                seen_ids.add(validated["id"])
                next_plans.append(validated)
            _save_schedule_state(output_dir, next_plans, next_auto_stop)
            return _build_schedule_response(next_plans, auto_stop=next_auto_stop)

        if has_auto_stop and not any(k in payload for k in ("enabled", "time", "weekdays", "fast", "resume", "force_full", "only")):
            _save_schedule_state(output_dir, cur_plans, next_auto_stop)
            return _build_schedule_response(cur_plans, auto_stop=next_auto_stop)

        # 向后兼容单条定时配置 payload
        first = cur_plans[0] if cur_plans else _default_schedule()
        validated, err = _validate_single_plan(payload, first, 0)
        if err or validated is None:
            return {"bad_request": True, "error": err or "定时计划参数无效"}
        next_plans = [validated, *cur_plans[1:]]
        _save_schedule_state(output_dir, next_plans, next_auto_stop)
        return _build_schedule_response(next_plans, auto_stop=next_auto_stop)


def _resolve_plan_only_targets(plan: dict, cfg: dict) -> tuple[list[str] | None, str | None]:
    """将计划的 departments + only 解析为 run_daily.py 的 --only 列表；全量返回 (None, None)。"""
    only_ids = [str(x) for x in (plan.get("only") or []) if _is_safe_segment(str(x))]
    depts = [str(x).strip() for x in (plan.get("departments") or []) if str(x).strip()]
    if not only_ids and not depts:
        return None, None
    resolved: list[str] = list(only_ids)
    if depts:
        dept_set = set(depts)
        scan_statuses = set(cfg.get("scan_statuses") or ["在研"])
        catalog = _load_catalog(_effective_projects_csv(cfg), db=cfg.get("db"))
        for p in catalog:
            p_dept = str(p.get("department") or "").strip() or "未分组"
            p_stat = str(p.get("status") or "").strip()
            if p_dept in dept_set and (not scan_statuses or p_stat in scan_statuses):
                resolved.append(str(p["project_id"]))
    resolved = list(dict.fromkeys(resolved))
    if not resolved:
        return [], f"指定板块（{'、'.join(depts)}）当前没有处于在研状态的项目"
    return resolved, None


def _schedule_tick(cfg: dict, now_dt: dt.datetime | None = None) -> dict | None:
    """检查当前分钟是否命中自动停止点或定时扫描计划；自动停止优先于启动，避免工作时间占用算力。"""
    output_dir: Path = cfg["output_dir"]
    now = now_dt or dt.datetime.now()
    slot = now.strftime("%Y-%m-%d %H:%M")
    hhmm = now.strftime("%H:%M")
    weekday = now.isoweekday()
    with SCHEDULE_LOCK:
        plans, auto_stop = _load_schedule_state(output_dir)

        # 1. 工作时间自动停止检查（如工作日 08:30）：自动终止仍在运行的扫描任务并保留已完成项目报告
        if (
            auto_stop.get("enabled")
            and auto_stop.get("time") == hhmm
            and weekday in (auto_stop.get("weekdays") or [])
            and auto_stop.get("last_triggered_slot") != slot
        ):
            auto_stop["last_triggered_slot"] = slot
            auto_stop["last_triggered_at"] = now.isoformat(timespec="seconds")
            with SCAN_LOCK:
                running_tids = [tid for tid, t in SCAN_TASKS.items() if t.get("status") == "running"]
            stopped_tids: list[str] = []
            stop_msg = f"到达工作时间自动停止点（{hhmm}），系统自动终止未完成扫描并保留已完成报告，晚间定时任务将自动续扫。"
            for tid in running_tids:
                cres = _cancel_scan_task(tid, reason=stop_msg)
                if not cres.get("not_found") and not cres.get("conflict"):
                    stopped_tids.append(tid)
            # 若存在挂起暂停标志一并解除，并把当前运行中批次安全收敛为已完成/部分失败态（保留所有已完成报告）
            if _get_pause_state(output_dir).get("paused"):
                _set_pause_state(output_dir, False, actor={"username": "auto-stop"})
            marked_runs: list[str] = []
            if stopped_tids:
                for r in _discover_runs(output_dir):
                    if r.get("status") == "running":
                        mres = _mark_run_aborted(output_dir, r["date"], r["run_id"])
                        if mres.get("ok"):
                            marked_runs.append(f"{r['date']}/{r['run_id']}")
            auto_stop["last_stopped_tasks"] = stopped_tids
            if stopped_tids:
                auto_stop["last_note"] = f"已自动停止 {len(stopped_tids)} 个运行中任务（保留已完成报告）"
            else:
                auto_stop["last_note"] = "到点巡检时无运行中扫描任务"
            _save_schedule_state(output_dir, plans, auto_stop)
            db: platform_db.PlatformDB | None = cfg.get("db")
            if db is not None and stopped_tids:
                try:
                    db.record_audit(
                        {"username": "system", "role": "superadmin"},
                        "auto_stop_scan",
                        target=",".join(stopped_tids),
                        detail={"slot": slot, "stopped_tasks": stopped_tids, "marked_runs": marked_runs},
                        client_ip="scheduler",
                    )
                except Exception:
                    pass
            return {
                "auto_stopped": True,
                "stopped_tasks": stopped_tids,
                "marked_runs": marked_runs,
                "note": auto_stop["last_note"],
            }

        # 2. 检查是否命中定时启动计划
        matched_idx: int | None = None
        for idx, sched in enumerate(plans):
            if not sched.get("enabled"):
                continue
            if sched.get("time") != hhmm or weekday not in (sched.get("weekdays") or []):
                continue
            if sched.get("last_triggered_slot") == slot:
                continue
            matched_idx = idx
            break
        if matched_idx is None:
            return None

        sched = plans[matched_idx]
        sched["last_triggered_slot"] = slot
        sched["last_triggered_at"] = now.isoformat(timespec="seconds")
        only_targets, resolve_err = _resolve_plan_only_targets(sched, cfg)
        if resolve_err:
            sched["last_error"] = resolve_err
            _save_schedule_state(output_dir, plans, auto_stop)
            return {"error": resolve_err, "plan_id": sched["id"]}

        payload = {
            "only": only_targets,
            "fast": bool(sched.get("fast", True)),
            "resume": bool(sched.get("resume", True)),
            "force_full": bool(sched.get("force_full", False)),
            "dry_run": False,
            "summary_only": False,
        }
        res = _start_scan_task(
            payload, ROOT, cfg["settings_path"], _effective_projects_csv(cfg),
            trigger="schedule", output_dir=output_dir,
            triggered_by=f"schedule:{sched.get('name') or sched['id']}",
        )
        if res.get("task_id"):
            sched["last_task_id"] = res["task_id"]
            sched["last_error"] = None
        else:
            sched["last_error"] = res.get("error") or "定时触发失败"
        _save_schedule_state(output_dir, plans, auto_stop)
        return res


def _is_project_actively_scanning(workdir: Path | None, pid: str) -> tuple[bool, float | None]:
    """通过非阻塞检查 <workdir>/.locks/<pid>.lock 判断项目是否正在扫描，并估算其开始时间戳。"""
    if not workdir or fcntl is None:
        return False, None
    lock_path = workdir / ".locks" / f"{pid}.lock"
    if not lock_path.is_file():
        return False, None
    locked = False
    try:
        with lock_path.open("r+") as fh:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(fh, fcntl.LOCK_UN)
            except BlockingIOError:
                locked = True
    except OSError:
        return False, None
    if not locked:
        with ACTIVE_SEEN_LOCK:
            ACTIVE_PROJECT_SEEN.pop(pid, None)
        return False, None

    now_ts = time.time()
    # 优先使用最近重建的 <workdir>/<pid>/context 目录时间作为该项目的扫描开始时间
    started_ts: float | None = None
    ctx_dir = workdir / pid / "context"
    try:
        if ctx_dir.exists():
            st = ctx_dir.stat().st_mtime
            if 0 <= now_ts - st <= 86400:
                started_ts = st
    except OSError:
        pass
    with ACTIVE_SEEN_LOCK:
        if started_ts is not None:
            ACTIVE_PROJECT_SEEN[pid] = started_ts
        else:
            started_ts = ACTIVE_PROJECT_SEEN.setdefault(pid, now_ts)
    return True, started_ts


def _project_duration_seconds(rec: dict) -> float | None:
    metrics = rec.get("metrics") or {}
    total = metrics.get("total_seconds")
    if isinstance(total, (int, float)) and total >= 0:
        return float(total)
    stages = metrics.get("stages_seconds") or {}
    vals = [float(v) for v in stages.values() if isinstance(v, (int, float)) and v >= 0]
    return sum(vals) if vals else None


def _parse_iso_ts(raw: str | None) -> float | None:
    if not raw:
        return None
    try:
        return dt.datetime.fromisoformat(str(raw).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _is_real_model_scan(rec: dict, dur: float | None) -> bool:
    """只把真正进入模型审查的项目计入耗时样本，剔除秒级 clone 失败与 resume 复用。"""
    if dur is None or dur < 15.0:
        return False
    if rec.get("scan_type") == "resume" or rec.get("status") == "dry-run":
        return False
    stages = (rec.get("metrics") or {}).get("stages_seconds") or {}
    model_sec = stages.get("model")
    if isinstance(model_sec, (int, float)):
        return model_sec >= 10.0
    return rec.get("status") == "ok"


def _build_run_progress(date_str: str, run_id: str, data: dict,
                        catalog: dict[str, dict] | None = None,
                        workdir: Path | None = None,
                        settings: dict | None = None,
                        hist_by_pid: dict[str, float] | None = None,
                        hist_global_avg: float | None = None,
                        output_dir: Path | None = None) -> dict:
    cat = catalog or {}
    cfg_settings = settings or {}
    pid_hist = hist_by_pid or {}
    projects = data.get("projects") or []
    pending = [str(p) for p in (data.get("pending_projects") or [])]
    completed_count = len(projects)
    total_count = completed_count + len(pending)
    ok_count = sum(1 for p in projects if p.get("status") == "ok")
    error_count = sum(1 for p in projects if p.get("status") != "ok")
    percent = round(completed_count * 100 / total_count) if total_count > 0 else (100 if data.get("status") != "running" else 0)

    now_ts = time.time()
    started_ts = _parse_iso_ts(data.get("started_at"))
    finished_ts = _parse_iso_ts(data.get("finished_at"))
    elapsed_seconds = (
        max(0, round((finished_ts or now_ts) - started_ts))
        if started_ts is not None else None
    )

    # 只使用真实跑过模型的项目耗时作为均值样本（剔除几秒钟的 clone 失败和 resume 缓存命中）
    real_durations = []
    for p in projects:
        d = _project_duration_seconds(p)
        if _is_real_model_scan(p, d):
            assert d is not None
            real_durations.append(d)
    configured_parallel = max(1, int(cfg_settings.get("max_parallel", 2) or 2))
    per_project_timeout = float(cfg_settings.get("per_project_timeout_sec", 3600) or 3600)

    # 检查 pending 项目中哪些正在扫描（持锁）
    scanning_map: dict[str, float | None] = {}
    if data.get("status") == "running" and pending:
        for pid in pending:
            active, proj_start = _is_project_actively_scanning(workdir, pid)
            if active:
                scanning_map[pid] = proj_start

    effective_parallel = max(1, len(scanning_map) or configured_parallel)
    avg_project_sec: float | None = None
    if real_durations:
        avg_project_sec = sum(real_durations) / len(real_durations)
    elif hist_global_avg is not None:
        avg_project_sec = hist_global_avg

    items: list[dict] = []
    res_dir = _resolve_run_file(output_dir, date_str, run_id).parent if output_dir else None
    for p in projects:
        pid = p.get("project_id", "")
        meta = cat.get(pid, {})
        dur = _project_duration_seconds(p)
        v_probs = (p.get("report_validation") or {}).get("problems") or []
        s_pats = (p.get("secret_scan") or {}).get("patterns") or []
        has_rej = bool(res_dir and _is_safe_segment(pid) and (res_dir / f"{pid}.rejected.md").is_file())
        items.append({
            "project_id": pid,
            "project_name": p.get("project_name") or meta.get("project_name") or pid,
            "app_name": str(meta.get("app_name") or "").strip(),
            "app_code": str(meta.get("app_code") or "").strip(),
            "department": (p.get("department") or meta.get("department") or "").strip() or "未分组",
            "owner": p.get("owner") or meta.get("owner") or "",
            "state": "ok" if p.get("status") == "ok" else "error",
            "status": p.get("status", "unknown"),
            "total": report_validate.normalize_score((p.get("report_scores") or {}).get("total")),
            "error": p.get("error"),
            "validation_problems": v_probs,
            "secret_patterns": s_pats,
            "has_rejected_draft": has_rej,
            "duration_seconds": round(dur) if dur is not None else None,
            "elapsed_seconds": None,
            "eta_seconds": None,
            "timeout_remaining_seconds": None,
        })

    scanning_etas: list[float] = []
    queued_etas: list[float] = []
    queued_count = 0
    for pid in pending:
        meta = cat.get(pid, {})
        is_scanning = pid in scanning_map
        proj_elapsed = None
        proj_eta = None
        timeout_rem = None
        # 优先取该项目的历史真实耗时，否则回退到当前/历史全局均耗
        expected_dur = pid_hist.get(pid) if pid in pid_hist else avg_project_sec
        if is_scanning:
            p_start = scanning_map[pid]
            proj_elapsed = max(0, round(now_ts - p_start)) if p_start is not None else 0
            timeout_rem = max(0, round(per_project_timeout - proj_elapsed))
            if expected_dur is not None:
                proj_eta = max(0, round(expected_dur - proj_elapsed))
                scanning_etas.append(float(proj_eta))
        else:
            queued_count += 1
            if expected_dur is not None:
                queued_etas.append(float(expected_dur))
        items.append({
            "project_id": pid,
            "project_name": meta.get("project_name") or pid,
            "app_name": str(meta.get("app_name") or "").strip(),
            "app_code": str(meta.get("app_code") or "").strip(),
            "department": (meta.get("department") or "").strip() or "未分组",
            "owner": meta.get("owner") or "",
            "state": "scanning" if is_scanning else "queued",
            "status": "scanning" if is_scanning else "queued",
            "total": None,
            "error": None,
            "duration_seconds": None,
            "elapsed_seconds": proj_elapsed,
            "eta_seconds": proj_eta,
            "timeout_remaining_seconds": timeout_rem,
        })

    estimated_remaining_seconds: int | None = None
    if data.get("status") == "running" and pending and (scanning_etas or queued_etas):
        # 整体耗时至少不小于当前最慢的并行扫描项，同时计入排队项目按并发折算的时间
        max_scanning = max(scanning_etas) if scanning_etas else 0.0
        total_work = sum(scanning_etas) + sum(queued_etas)
        estimated_remaining_seconds = max(0, round(max(max_scanning, total_work / effective_parallel)))

    return {
        "date": data.get("date") or date_str,
        "run_id": data.get("run_id") or run_id,
        "status": data.get("status", "unknown"),
        "report_mode": data.get("report_mode", ""),
        "started_at": data.get("started_at"),
        "finished_at": data.get("finished_at"),
        "snapshot_at": data.get("snapshot_at"),
        "summary_status": data.get("summary_status"),
        "elapsed_seconds": elapsed_seconds,
        "avg_project_seconds": round(avg_project_sec) if avg_project_sec is not None else None,
        "estimated_remaining_seconds": estimated_remaining_seconds,
        "parallelism": effective_parallel,
        "total_count": total_count,
        "completed_count": completed_count,
        "ok_count": ok_count,
        "error_count": error_count,
        "scanning_count": len(scanning_map),
        "queued_count": queued_count,
        "pending_count": len(pending),
        "percent": percent,
        "items": items,
        "completed_projects": [
            {
                "project_id": p.get("project_id", ""),
                "project_name": p.get("project_name") or p.get("project_id", ""),
                "status": p.get("status", "unknown"),
                "total": report_validate.normalize_score((p.get("report_scores") or {}).get("total")),
                "error": p.get("error"),
            }
            for p in projects
        ],
        "pending_projects": pending,
    }


def _resolve_workdir(output_dir: Path, settings: dict) -> Path:
    env_data_dir = os.environ.get("AUDIT_DATA_DIR", "").strip()
    if env_data_dir:
        return (Path(env_data_dir) / "work").resolve()
    if settings.get("workdir"):
        cand = Path(settings["workdir"]).resolve()
        if cand.exists():
            return cand
    return (output_dir.parent / "work").resolve()


def _managed_projects_csv(output_dir: Path) -> Path:
    return output_dir / "state" / "projects.managed.csv"


def _prompts_dir(output_dir: Path) -> Path:
    return output_dir / "state" / "prompts"


def _runtime_model_env_file(output_dir: Path) -> Path:
    return output_dir / "state" / "model.runtime.env"


def _runtime_overrides_file(output_dir: Path) -> Path:
    return output_dir / "state" / "runtime_overrides.json"


def _runtime_git_creds_file(output_dir: Path) -> Path:
    return output_dir / "state" / "git-credentials.runtime"


def _base_model_env_file(settings_path: Path | None) -> Path | None:
    env_p = os.environ.get("AUDIT_MODEL_ENV_PATH", "").strip()
    if env_p and Path(env_p).is_file():
        return Path(env_p)
    settings = (_read_json(settings_path) if settings_path else None) or {}
    ag_env = (settings.get("agent") or {}).get("env_file") if isinstance(settings, dict) else None
    if ag_env and Path(str(ag_env)).is_file():
        return Path(str(ag_env))
    cand = Path("/run/secrets/model.env")
    return cand if cand.is_file() else None


def _base_git_creds_file() -> Path | None:
    cand = Path(os.environ.get("AUDIT_GIT_CREDENTIAL_FILE", "/run/secrets/git-credentials"))
    return cand if cand.is_file() else None


def _default_prompt_content(prompt_key: str) -> str:
    if prompt_key == "skill_md":
        p = ROOT / "skill" / "eight-quality-audit" / "SKILL.md"
        return p.read_text(encoding="utf-8", errors="replace") if p.is_file() else ""
    if prompt_key == "summary_prompt":
        return summary_adapter.DEFAULT_SUMMARY_PROMPT
    return ""


def _build_prompts_payload(db: platform_db.PlatformDB) -> list[dict]:
    meta_map = [
        (
            "skill_md",
            "Harness 核心审查规范 (SKILL.md)",
            "每次启动扫描容器时热挂载覆盖 /opt/audit/skills/eight-quality-code-audit/SKILL.md，即时生效、免重构建镜像。",
        ),
        (
            "dispatch_extra",
            "单项目调度补充提示词",
            "追加到每个项目的 Harness 调度指令末尾，适合添加公司专项审查要求、框架规范或临时审查口径。",
        ),
        (
            "summary_prompt",
            "批次整体汇总提示词",
            "供汇总 Agent 深度撰写管理层报告第四、五章使用，支持 {compact_digest} 统计摘要占位符。",
        ),
    ]
    out: list[dict] = []
    for key, title, desc in meta_map:
        default_text = _default_prompt_content(key)
        active = db.get_active_prompt(key)
        is_custom = bool(active and (key != "dispatch_extra" or str(active.get("content") or "").strip()))
        out.append({
            "key": key,
            "title": title,
            "description": desc,
            "is_custom": is_custom,
            "active_version": active["version"] if active else 0,
            "updated_by": active["updated_by"] if active else "builtin",
            "updated_at": active["created_at"] if active else None,
            "content": active["content"] if active else default_text,
            "default_content": default_text,
            "versions": db.list_prompt_versions(key, limit=20),
        })
    return out


def _read_effective_model_env(output_dir: Path, settings_path: Path | None) -> tuple[dict[str, str], str]:
    base_file = _base_model_env_file(settings_path)
    base_data = platform_db.parse_env_file(base_file) if base_file else {}
    rt_file = _runtime_model_env_file(output_dir)
    if rt_file.is_file():
        merged = dict(base_data)
        merged.update(platform_db.parse_env_file(rt_file))
        return merged, "runtime_override"
    return base_data, ("mounted_env" if base_file else "unconfigured")


def _build_ops_config(output_dir: Path, settings_path: Path | None, db: platform_db.PlatformDB) -> dict:
    raw_model, model_source = _read_effective_model_env(output_dir, settings_path)
    known_model_keys = (
        "OPENAI_BASE_URL", "OPENAI_MODEL", "OPENAI_API_KEY",
        "OPENAI_CONTEXT_WINDOW", "OPENAI_MAX_OUTPUT_TOKENS",
        "DEEPSEEK_BASE_URL", "DEEPSEEK_API_KEY", "DEEPSEEK_MODEL",
    )
    extra_env = {}
    for k, v in raw_model.items():
        if k in known_model_keys:
            continue
        is_secret = any(tok in k.upper() for tok in ("KEY", "SECRET", "TOKEN", "PASS"))
        extra_env[k] = platform_db.mask_secret(v) if is_secret else v

    model_view = {
        "source": model_source,
        "OPENAI_BASE_URL": raw_model.get("OPENAI_BASE_URL", ""),
        "OPENAI_MODEL": raw_model.get("OPENAI_MODEL", ""),
        "OPENAI_API_KEY_SET": bool(raw_model.get("OPENAI_API_KEY")),
        "OPENAI_API_KEY_MASKED": platform_db.mask_secret(raw_model.get("OPENAI_API_KEY", "")),
        "OPENAI_CONTEXT_WINDOW": raw_model.get("OPENAI_CONTEXT_WINDOW", "131072"),
        "OPENAI_MAX_OUTPUT_TOKENS": raw_model.get("OPENAI_MAX_OUTPUT_TOKENS", "8192"),
        "DEEPSEEK_BASE_URL": raw_model.get("DEEPSEEK_BASE_URL", ""),
        "DEEPSEEK_MODEL": raw_model.get("DEEPSEEK_MODEL", ""),
        "DEEPSEEK_API_KEY_SET": bool(raw_model.get("DEEPSEEK_API_KEY")),
        "DEEPSEEK_API_KEY_MASKED": platform_db.mask_secret(raw_model.get("DEEPSEEK_API_KEY", "")),
        "extra_env": extra_env,
    }

    settings = (_read_json(settings_path) if settings_path else None) or {}
    if not isinstance(settings, dict):
        settings = {}
    scale = settings.get("scale_timeouts") if isinstance(settings.get("scale_timeouts"), dict) else {}
    ag = settings.get("agent") if isinstance(settings.get("agent"), dict) else {}
    summ = settings.get("summary") if isinstance(settings.get("summary"), dict) else {}

    def _env_int(env_k: str, fallback: int) -> int:
        raw = os.environ.get(env_k, "").strip()
        try:
            return int(raw) if raw else fallback
        except ValueError:
            return fallback

    def _env_bool_val(env_k: str, fallback: bool) -> bool:
        raw = os.environ.get(env_k, "").strip().lower()
        if raw in ("1", "true", "yes", "on"):
            return True
        if raw in ("0", "false", "no", "off"):
            return False
        return fallback

    runtime = {
        "max_parallel": _env_int("AUDIT_MAX_PARALLEL", int(settings.get("max_parallel", 6))),
        "max_model_concurrency": _env_int("AUDIT_MAX_MODEL_CONCURRENCY", int(settings.get("max_model_concurrency", 3))),
        "per_project_timeout_sec": _env_int("AUDIT_PER_PROJECT_TIMEOUT_SEC", int(settings.get("per_project_timeout_sec", 3600))),
        "timeout_small_sec": _env_int("AUDIT_TIMEOUT_SMALL_SEC", int(scale.get("small", 2700))),
        "timeout_medium_sec": _env_int("AUDIT_TIMEOUT_MEDIUM_SEC", int(scale.get("medium", 3600))),
        "timeout_large_sec": _env_int("AUDIT_TIMEOUT_LARGE_SEC", int(scale.get("large", 7200))),
        "batch_timeout_sec": _env_int("AUDIT_BATCH_TIMEOUT_SEC", int(settings.get("batch_timeout_sec", 129600))),
        "fast_mode": _env_bool_val("AUDIT_FAST_MODE", bool(settings.get("fast_mode", False))),
        "fast_skip_lizard": _env_bool_val("AUDIT_FAST_SKIP_LIZARD", bool(settings.get("fast_skip_lizard", True))),
        "adaptive_timeout": _env_bool_val("AUDIT_ADAPTIVE_TIMEOUT", bool(settings.get("adaptive_timeout", True))),
        "validation_mode": (os.environ.get("AUDIT_VALIDATION_MODE") or settings.get("validation_mode") or "lenient").strip(),
        "summary_enabled": _env_bool_val("AUDIT_SUMMARY_ENABLED", bool(summ.get("enabled", True))),
        "scanner_image": (os.environ.get("AUDIT_SCANNER_IMAGE") or ag.get("image") or "").strip(),
        "model_network": (os.environ.get("AUDIT_MODEL_NETWORK") or ag.get("network") or "").strip(),
        "semgrep_rules_dir": (os.environ.get("AUDIT_SEMGREP_RULES_DIR") or settings.get("semgrep_rules_dir") or "").strip(),
    }
    ov_file = _runtime_overrides_file(output_dir)
    ov = _read_json(ov_file) if ov_file.is_file() else None
    if isinstance(ov, dict):
        for k in runtime:
            if k in ov and ov[k] is not None:
                runtime[k] = ov[k]

    return {
        "model": model_view,
        "runtime": runtime,
        "runtime_overridden": ov_file.is_file(),
        "git_credentials": db.list_git_credentials(include_secret=False),
        "base_git_creds_present": _base_git_creds_file() is not None,
    }


def _effective_projects_csv(cfg: dict) -> Path:
    managed = _managed_projects_csv(cfg["output_dir"])
    return managed if managed.is_file() else cfg["projects_csv"]


def _pause_flag_path(output_dir: Path) -> Path:
    return output_dir / "state" / "pause.flag"


def _get_pause_state(output_dir: Path) -> dict:
    flag = _pause_flag_path(output_dir)
    if not flag.is_file():
        return {"paused": False, "paused_at": None, "paused_by": "", "reason": ""}
    data = _read_json(flag)
    if isinstance(data, dict):
        return {
            "paused": True,
            "paused_at": data.get("paused_at"),
            "paused_by": data.get("paused_by") or "",
            "reason": data.get("reason") or "",
        }
    return {"paused": True, "paused_at": None, "paused_by": "", "reason": ""}


def _set_pause_state(output_dir: Path, paused: bool, actor: dict | None = None, reason: str = "") -> dict:
    flag = _pause_flag_path(output_dir)
    flag.parent.mkdir(parents=True, exist_ok=True)
    if paused:
        info = {
            "paused": True,
            "paused_at": dt.datetime.now().isoformat(timespec="seconds"),
            "paused_by": (actor or {}).get("username", ""),
            "reason": str(reason or "").strip()[:200],
        }
        tmp = flag.with_suffix(".flag.tmp")
        tmp.write_text(json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, flag)
        return info
    try:
        flag.unlink(missing_ok=True)
    except OSError:
        pass
    return {"paused": False, "paused_at": None, "paused_by": "", "reason": ""}


def _merge_project_code_metrics(meta: dict, st: dict, thresholds: dict[str, int]) -> dict:
    """合并 SQLite 项目元数据与 state/<pid>.json 的代码量、近 7 天修改量与最后提交时间，计算长期未维护预警。"""
    cs = st.get("code_stats") if isinstance(st.get("code_stats"), dict) else {}
    loc_total = cs.get("loc_total") if cs.get("loc_total") is not None else meta.get("loc_total")
    file_count = cs.get("file_count") if cs.get("file_count") is not None else meta.get("file_count")
    languages = cs.get("languages") or meta.get("languages") or {}
    last_commit_at = cs.get("last_commit_at") or meta.get("last_commit_at") or None
    last_commit_author = cs.get("last_commit_author") or meta.get("last_commit_author") or ""
    last_commit_subject = cs.get("last_commit_subject") or meta.get("last_commit_subject") or ""
    # 周修改量在扫描落盘与手动刷新指标时均会更新，取时间较新的一侧
    use_meta_weekly = (
        meta.get("weekly_churn_lines") is not None
        and (
            cs.get("weekly_churn_lines") is None
            or str(meta.get("metrics_updated_at") or "")[:10] >= str(st.get("last_scan_date") or "")
        )
    )
    weekly_src = meta if use_meta_weekly else (cs if cs.get("weekly_churn_lines") is not None else meta)
    inactive_days, stale_level = platform_db.compute_stale_info(
        last_commit_at,
        warn_days=thresholds.get("warn_days", 90),
        critical_days=thresholds.get("critical_days", 180),
    )
    return {
        "loc_total": loc_total,
        "file_count": file_count,
        "languages": languages if isinstance(languages, dict) else {},
        "last_commit_at": last_commit_at,
        "last_commit_author": last_commit_author,
        "last_commit_subject": last_commit_subject,
        "weekly_churn_lines": weekly_src.get("weekly_churn_lines"),
        "weekly_added_lines": weekly_src.get("weekly_added_lines"),
        "weekly_deleted_lines": weekly_src.get("weekly_deleted_lines"),
        "weekly_commits": weekly_src.get("weekly_commits"),
        "inactive_days": inactive_days,
        "stale_level": stale_level,
    }


def _is_git_or_branch_error(raw: str | None) -> bool:
    s = (raw or "").lower()
    if not s:
        return False
    return any(tok in s for tok in (
        "clone", "branch", "git", "svn", "subversion", "not found", "repository", "remote ref",
        "authentication", "could not read", "could not resolve", "permission denied",
        "unable to connect", "e170000", "e170013", "e215004",
        "权限", "分支", "仓库", "无法访问", "连接失败",
    ))


def _latest_run_git_errors(output_dir: Path) -> dict[str, str]:
    """从最近一次扫描批次中提取因 Git/SVN 地址/分支/鉴权失败的项目报错映射。"""
    runs = _discover_runs(output_dir)
    if not runs:
        return {}
    latest = runs[0]
    data = _read_json(_resolve_run_file(output_dir, latest["date"], latest["run_id"]))
    if not isinstance(data, dict):
        return {}
    out: dict[str, str] = {}
    for rec in data.get("projects") or []:
        if rec.get("status") != "ok" and _is_git_or_branch_error(rec.get("error")):
            pid = str(rec.get("project_id") or "")
            if pid:
                out[pid] = str(rec.get("error") or "")[:300]
    return out


def _compute_git_health(proj: dict, st: dict | None, run_git_err: str | None) -> tuple[str, str]:
    """综合 URL 校验、主动探测结果、最近扫描报错与成功基线判定 Git/SVN 地址与分支健康度。"""
    url = str(proj.get("git_url") or "").strip()
    vtype = vcs.detect_vcs_type(url, str(proj.get("vcs_type") or "") or None)
    branch = str(proj.get("branch") or "").strip()
    if not url:
        return "error", "缺少仓库地址"
    if vtype != "svn" and not branch:
        return "error", "缺少 Git 分支名"
    try:
        platform_db.validate_git_url(url, vcs_type=vtype)
        if vtype == "svn" and branch:
            vcs.compose_svn_url(url, branch)
    except ValueError as exc:
        return "error", str(exc)
    if vtype != "svn" and (branch.startswith("-") or any(ch.isspace() for ch in branch) or ".." in branch):
        return "error", f"分支名格式非法：{branch}"
    chk = proj.get("git_check_ok")
    if chk is True:
        return "ok", ""
    if chk is False:
        return "error", str(proj.get("git_check_error") or "仓库连通或分支校验失败")
    if run_git_err:
        return "error", f"最近扫描报错：{run_git_err}"
    if isinstance(st, dict) and st.get("last_commit"):
        st_vtype = st.get("vcs_type") or vcs.detect_vcs_type(str(st.get("git_url") or ""))
        st_branch = (st.get("branch") or "").strip() if st_vtype == "svn" else ((st.get("branch") or "main").strip() or "main")
        if st_vtype == vtype and st.get("git_url") == url and st_branch == branch:
            return "ok", ""
    return "unknown", ""


def _probe_all_projects_git(output_dir: Path, db: platform_db.PlatformDB,
                            project_ids: list[str] | None = None,
                            only_active: bool = True) -> dict:
    """并发批量探测项目 Git/SVN 地址与分支是否存在，并持久化健康状态。"""
    rt_creds = _runtime_git_creds_file(output_dir)
    cred_file = rt_creds if rt_creds.is_file() else _base_git_creds_file()
    projects = db.list_projects()
    target_set = set(project_ids) if project_ids else None
    targets = [
        p for p in projects
        if (target_set is None or p["project_id"] in target_set)
        and (not only_active or target_set is not None or p.get("status") == "在研")
    ]
    if not targets:
        return {"total": 0, "ok": 0, "failed": 0, "failed_items": []}

    def _one(p: dict) -> tuple[dict, bool, str]:
        pid = p["project_id"]
        url = str(p.get("git_url") or "")
        vtype = vcs.detect_vcs_type(url, str(p.get("vcs_type") or "") or None)
        branch = str(p.get("branch") or "").strip()
        if vtype != "svn":
            branch = branch or "main"
        try:
            res = platform_db.probe_git_remote(
                url, branch=branch, timeout_sec=10, credential_file=cred_file, vcs_type=vtype
            )
        except ValueError as exc:
            db.update_project_git_check(pid, ok=False, error=str(exc))
            return p, False, str(exc)
        if not res["ok"]:
            err = res["error"] or "仓库连通失败"
            db.update_project_git_check(pid, ok=False, error=err)
            return p, False, err
        if not res["branch_exists"]:
            err = f"远端未找到分支「{branch}」"
            if res.get("default_branch"):
                err += f"（默认分支：{res['default_branch']}）"
            db.update_project_git_check(pid, ok=False, error=err)
            return p, False, err
        db.update_project_git_check(pid, ok=True, error="")
        return p, True, ""

    ok_cnt = 0
    failed_items: list[dict] = []
    with cf.ThreadPoolExecutor(max_workers=min(8, max(1, len(targets)))) as pool:
        for p, is_ok, err in pool.map(_one, targets):
            if is_ok:
                ok_cnt += 1
            else:
                failed_items.append({
                    "project_id": p["project_id"],
                    "project_name": p.get("project_name") or p["project_id"],
                    "branch": p.get("branch") or "",
                    "error": err,
                })
    return {"total": len(targets), "ok": ok_cnt, "failed": len(failed_items), "failed_items": failed_items}


def _refresh_projects_metrics(output_dir: Path, settings_path: Path | None,
                              db: platform_db.PlatformDB,
                              project_ids: list[str] | None = None) -> dict:
    """扫描 workdir/<pid>/repo 已有本地仓库，刷新代码量、语言分布与最后提交时间（不调用模型）。"""
    settings = (_read_json(settings_path) if settings_path else None) or {}
    workdir = _resolve_workdir(output_dir, settings if isinstance(settings, dict) else {})
    projects = db.list_projects()
    target_set = set(project_ids) if project_ids else None
    scanned, updated, missing_repo = 0, 0, 0
    for p in projects:
        pid = p["project_id"]
        if target_set is not None and pid not in target_set:
            continue
        scanned += 1
        repo_dir = workdir / pid / "repo"
        if not repo_dir.is_dir():
            missing_repo += 1
            continue
        cloc_cand = workdir / pid / "context" / "prescan" / "cloc.json"
        metrics = platform_db.collect_repo_metrics(repo_dir, cloc_cand if cloc_cand.is_file() else None)
        if (
            metrics.get("loc_total") is not None
            or metrics.get("last_commit_at")
            or metrics.get("weekly_churn_lines") is not None
        ):
            db.update_project_metrics(
                pid,
                loc_total=metrics.get("loc_total"),
                file_count=metrics.get("file_count"),
                languages=metrics.get("languages"),
                last_commit_at=metrics.get("last_commit_at"),
                last_commit_author=metrics.get("last_commit_author") or "",
                last_commit_subject=metrics.get("last_commit_subject") or "",
                weekly_churn_lines=metrics.get("weekly_churn_lines"),
                weekly_added_lines=metrics.get("weekly_added_lines"),
                weekly_deleted_lines=metrics.get("weekly_deleted_lines"),
                weekly_commits=metrics.get("weekly_commits"),
            )
            updated += 1
    return {"scanned": scanned, "updated": updated, "missing_repo": missing_repo}


def _parse_code_change_period(report_type: str, period: str | None) -> tuple[str, dt.date, dt.date]:
    """解析周报（YYYY-Www）或月报（YYYY-MM）统计周期，返回 (规范化周期字符串, 开始日期, 结束日期)。"""
    today = dt.date.today()
    raw = (period or "").strip()
    if report_type == "weekly":
        if raw:
            m = re.fullmatch(r"(\d{4})-W(\d{1,2})", raw, flags=re.IGNORECASE)
            if not m:
                raise ValueError("周报周期格式应为 YYYY-Www（例如 2026-W49）")
            year, week = int(m.group(1)), int(m.group(2))
            try:
                start = dt.date.fromisocalendar(year, week, 1)
                end = dt.date.fromisocalendar(year, week, 7)
            except ValueError as exc:
                raise ValueError(f"无效的周报周期：{raw}") from exc
            return f"{year:04d}-W{week:02d}", start, end
        iso = today.isocalendar()
        start = dt.date.fromisocalendar(iso.year, iso.week, 1)
        end = dt.date.fromisocalendar(iso.year, iso.week, 7)
        return f"{iso.year:04d}-W{iso.week:02d}", start, end

    if report_type == "monthly":
        if raw:
            m = re.fullmatch(r"(\d{4})-(\d{1,2})", raw)
            if not m:
                raise ValueError("月报周期格式应为 YYYY-MM（例如 2026-12）")
            year, month = int(m.group(1)), int(m.group(2))
            if not (1 <= month <= 12):
                raise ValueError(f"无效的月份：{raw}")
        else:
            year, month = today.year, today.month
        last_day = calendar.monthrange(year, month)[1]
        start = dt.date(year, month, 1)
        end = dt.date(year, month, last_day)
        return f"{year:04d}-{month:02d}", start, end

    raise ValueError("报告类型仅支持 weekly 或 monthly")


def _fmt_int_loc(v: int) -> str:
    return f"{int(v):,}"


def _esc_md_cell(text: str) -> str:
    return str(text or "").replace("|", "\\|").replace("\r", " ").replace("\n", " ").strip() or "—"


def _aggregate_code_change_rows(
    items: list[dict],
    key_fn,
    *,
    multi_key: bool = False,
) -> list[dict]:
    buckets: dict[str, dict] = {}
    for it in items:
        keys = key_fn(it) if multi_key else [key_fn(it)]
        for k in keys:
            name = str(k or "").strip() or "未分组"
            b = buckets.get(name)
            if b is None:
                b = {
                    "name": name,
                    "opening_loc": 0,
                    "added_lines": 0,
                    "deleted_lines": 0,
                    "closing_loc": 0,
                    "app_count": 0,
                }
                buckets[name] = b
            b["opening_loc"] += int(it["opening_loc"])
            b["added_lines"] += int(it["added_lines"])
            b["deleted_lines"] += int(it["deleted_lines"])
            b["closing_loc"] += int(it["closing_loc"])
            b["app_count"] += 1
    rows = list(buckets.values())
    rows.sort(
        key=lambda r: (
            -(r["added_lines"] + r["deleted_lines"]),
            -r["closing_loc"],
            r["name"],
        )
    )
    return rows


def _render_code_change_md_table(dim_label: str, rows: list[dict], *, totals: dict | None = None) -> list[str]:
    lines = [
        f"| {dim_label} | 期初代码量 | 新增代码量 | 删除代码量 | 期末代码量 |",
        "|---|---:|---:|---:|---:|",
    ]
    if not rows:
        lines.append("| 暂无数据 | 0 | 0 | 0 | 0 |")
        return lines
    for r in rows:
        lines.append(
            f"| {_esc_md_cell(r['name'])} | {_fmt_int_loc(r['opening_loc'])} | "
            f"{_fmt_int_loc(r['added_lines'])} | {_fmt_int_loc(r['deleted_lines'])} | "
            f"{_fmt_int_loc(r['closing_loc'])} |"
        )
    if totals is not None:
        lines.append(
            f"| **合计** | **{_fmt_int_loc(totals['opening_loc'])}** | "
            f"**{_fmt_int_loc(totals['added_lines'])}** | **{_fmt_int_loc(totals['deleted_lines'])}** | "
            f"**{_fmt_int_loc(totals['closing_loc'])}** |"
        )
    return lines


def _build_code_change_report(
    output_dir: Path,
    settings_path: Path | None,
    db: platform_db.PlatformDB,
    user: dict | None,
    *,
    report_type: str,
    period: str | None = None,
) -> dict:
    """生成周代码变更报告（项目维度）或月代码变更报告（板块/项目名称/应用/项目经理四维度）。"""
    norm_type = (report_type or "weekly").strip().lower()
    norm_period, start_date, end_date = _parse_code_change_period(norm_type, period)
    start_str = start_date.isoformat()
    end_str = end_date.isoformat()
    today = dt.date.today()

    settings = (_read_json(settings_path) if settings_path else None) or {}
    workdir = _resolve_workdir(output_dir, settings if isinstance(settings, dict) else {})

    all_projects = db.list_projects()
    visible = [
        p for p in all_projects
        if user is None or platform_db.user_owns_project(user, p)
    ]

    since_ts = f"{start_str} 00:00:00"
    until_ts = f"{end_str} 23:59:59"
    need_after_rollback = end_date < today
    is_recent_week = norm_type == "weekly" and end_date >= (today - dt.timedelta(days=7))

    def _compute_one(p: dict) -> dict:
        pid = str(p.get("project_id") or "")
        pname = str(p.get("project_name") or pid).strip()
        dept = str(p.get("department") or "").strip() or "未分组"
        owner = str(p.get("owner") or "").strip()
        git_url = str(p.get("git_url") or "")
        proj_group = platform_db.extract_project_group(pname) or "未归属"
        app_short = platform_db.derive_app_name(pname, git_url, pid, app_name=str(p.get("app_name") or "")) or pname
        app_code = str(p.get("app_code") or "").strip()
        repo_dir = workdir / pid / "repo"

        current_loc = p.get("loc_total")
        if current_loc is None and repo_dir.is_dir():
            cloc_cand = workdir / pid / "context" / "prescan" / "cloc.json"
            m = platform_db.collect_repo_metrics(repo_dir, cloc_cand if cloc_cand.is_file() else None)
            current_loc = m.get("loc_total")
        cur_loc_int = max(0, int(current_loc or 0))

        period_churn = platform_db.collect_git_churn_range(repo_dir, since=since_ts, until=until_ts)
        if period_churn is not None:
            added = int(period_churn["added"])
            deleted = int(period_churn["deleted"])
            commits = int(period_churn["commits"])
            after_net = 0
            if need_after_rollback:
                after_churn = platform_db.collect_git_churn_range(repo_dir, since=until_ts)
                if after_churn is not None:
                    after_net = int(after_churn["added"]) - int(after_churn["deleted"])
            closing_loc = max(0, cur_loc_int - after_net)
            opening_loc = max(0, closing_loc - (added - deleted))
            source = "git"
        elif is_recent_week and (
            p.get("weekly_added_lines") is not None or p.get("weekly_deleted_lines") is not None
        ):
            added = max(0, int(p.get("weekly_added_lines") or 0))
            deleted = max(0, int(p.get("weekly_deleted_lines") or 0))
            commits = max(0, int(p.get("weekly_commits") or 0))
            closing_loc = cur_loc_int
            opening_loc = max(0, closing_loc - (added - deleted))
            source = "cached_weekly"
        else:
            added = 0
            deleted = 0
            commits = 0
            closing_loc = cur_loc_int
            opening_loc = cur_loc_int
            source = "snapshot"

        return {
            "project_id": pid,
            "project_name": pname,
            "project_group": proj_group,
            "app_name": app_short,
            "app_code": app_code,
            "app_short": app_short,
            "department": dept,
            "owner": owner,
            "opening_loc": opening_loc,
            "added_lines": added,
            "deleted_lines": deleted,
            "closing_loc": closing_loc,
            "commits": commits,
            "source": source,
        }

    items: list[dict] = []
    if visible:
        with cf.ThreadPoolExecutor(max_workers=min(8, len(visible))) as pool:
            items = list(pool.map(_compute_one, visible))

    # 若不同项目下存在同名短应用名，则展示完整 `项目名 / 应用名` 以避免混淆
    short_counts: dict[str, int] = {}
    for it in items:
        short_counts[it["app_short"]] = short_counts.get(it["app_short"], 0) + 1
    for it in items:
        it["app_label"] = it["project_name"] if short_counts.get(it["app_short"], 0) > 1 else it["app_short"]

    totals = {
        "opening_loc": sum(it["opening_loc"] for it in items),
        "added_lines": sum(it["added_lines"] for it in items),
        "deleted_lines": sum(it["deleted_lines"] for it in items),
        "closing_loc": sum(it["closing_loc"] for it in items),
        "commits": sum(it["commits"] for it in items),
    }
    totals["net_change"] = totals["added_lines"] - totals["deleted_lines"]
    git_count = sum(1 for it in items if it["source"] == "git")
    cached_count = sum(1 for it in items if it["source"] == "cached_weekly")
    snapshot_count = sum(1 for it in items if it["source"] == "snapshot")
    generated_at = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    by_project = _aggregate_code_change_rows(items, lambda it: it["project_group"])

    sections: list[dict] = []
    md_lines: list[str] = []

    if norm_type == "weekly":
        title = f"周代码变更报告（{norm_period}）"
        sections = [{"key": "project", "title": "项目维度", "dim_label": "项目名称", "rows": by_project}]
        md_lines.extend([
            f"# {title}",
            "",
            "## 报告概览",
            "",
            "| 统计指标 | 数值 |",
            "|---|---|",
            f"| 统计周期 | {start_str} ~ {end_str}（{norm_period}） |",
            f"| 报告生成时间 | {generated_at} |",
            f"| 覆盖范围 | {len(by_project)} 个项目（共 {len(items)} 个应用） |",
            f"| 期初总代码量 | {_fmt_int_loc(totals['opening_loc'])} 行 |",
            f"| 本周新增代码量 | +{_fmt_int_loc(totals['added_lines'])} 行 |",
            f"| 本周删除代码量 | -{_fmt_int_loc(totals['deleted_lines'])} 行 |",
            f"| 本周净变更 | {'+' if totals['net_change'] >= 0 else ''}{_fmt_int_loc(totals['net_change'])} 行 |",
            f"| 期末总代码量 | {_fmt_int_loc(totals['closing_loc'])} 行 |",
            "",
            "## 一、按项目维度统计",
            "",
            *_render_code_change_md_table("项目名称", by_project, totals=totals),
            "",
        ])
    else:
        title = f"月代码变更报告（{norm_period}）"
        by_dept = _aggregate_code_change_rows(items, lambda it: it["department"])
        by_app = _aggregate_code_change_rows(items, lambda it: it["app_label"])
        by_owner = _aggregate_code_change_rows(
            items,
            lambda it: platform_db.split_owners(it["owner"]) or ["未指定"],
            multi_key=True,
        )
        owner_totals = {
            "opening_loc": sum(r["opening_loc"] for r in by_owner),
            "added_lines": sum(r["added_lines"] for r in by_owner),
            "deleted_lines": sum(r["deleted_lines"] for r in by_owner),
            "closing_loc": sum(r["closing_loc"] for r in by_owner),
        }
        has_multi_owner = any(len(platform_db.split_owners(it["owner"])) > 1 for it in items)
        sections = [
            {"key": "department", "title": "板块维度", "dim_label": "板块", "rows": by_dept},
            {"key": "project", "title": "项目名称维度", "dim_label": "项目名称", "rows": by_project},
            {"key": "app", "title": "应用维度", "dim_label": "应用", "rows": by_app},
            {"key": "owner", "title": "项目经理维度", "dim_label": "项目经理", "rows": by_owner},
        ]
        md_lines.extend([
            f"# {title}",
            "",
            "## 报告概览",
            "",
            "| 统计指标 | 数值 |",
            "|---|---|",
            f"| 统计周期 | {start_str} ~ {end_str}（{norm_period}） |",
            f"| 报告生成时间 | {generated_at} |",
            f"| 覆盖范围 | {len(by_dept)} 个板块 · {len(by_project)} 个项目 · {len(by_app)} 个应用 · {len(by_owner)} 位项目经理 |",
            f"| 期初总代码量 | {_fmt_int_loc(totals['opening_loc'])} 行 |",
            f"| 本月新增代码量 | +{_fmt_int_loc(totals['added_lines'])} 行 |",
            f"| 本月删除代码量 | -{_fmt_int_loc(totals['deleted_lines'])} 行 |",
            f"| 本月净变更 | {'+' if totals['net_change'] >= 0 else ''}{_fmt_int_loc(totals['net_change'])} 行 |",
            f"| 期末总代码量 | {_fmt_int_loc(totals['closing_loc'])} 行 |",
            "",
            "## 一、按板块维度统计",
            "",
            *_render_code_change_md_table("板块", by_dept, totals=totals),
            "",
            "## 二、按项目名称维度统计",
            "",
            *_render_code_change_md_table("项目名称", by_project, totals=totals),
            "",
            "## 三、按应用维度统计",
            "",
            *_render_code_change_md_table("应用", by_app, totals=totals),
            "",
            "## 四、按项目经理维度统计",
            "",
            *_render_code_change_md_table("项目经理", by_owner, totals=owner_totals),
            "",
        ])
        if has_multi_owner:
            md_lines.append("> 注：多人共管的应用会分别计入对应项目经理名下，因此「项目经理」维度合计可能高于全量去重总计。")
            md_lines.append("")

    md_lines.extend([
        "## 口径说明",
        "",
        "- **新增代码量 / 删除代码量**：基于各应用本地 Git 仓库在统计周期内的非合并提交（`git log --no-merges --numstat`）统计，自动跳过二进制文件、依赖锁文件及压缩产物。",
        "- **期末代码量 / 期初代码量**：基于当前有效代码量（LOC）结合周期后及周期内净变更倒推还原，满足 `期初代码量 + 新增代码量 - 删除代码量 ≈ 期末代码量`（下限为 0）。",
        f"- **数据采集覆盖**：共统计 {len(items)} 个应用，其中 {git_count} 个直接读取本地 Git 提交历史"
        + (f"、{cached_count} 个使用最近周缓存指标" if cached_count else "")
        + (f"、{snapshot_count} 个尚未拉取本地仓库（变更计为 0，仅展示当前代码量快照）" if snapshot_count else "")
        + "。",
    ])

    return {
        "report_type": norm_type,
        "period": norm_period,
        "start_date": start_str,
        "end_date": end_str,
        "title": title,
        "generated_at": generated_at,
        "summary": {
            "app_count": len(items),
            "project_count": len(by_project),
            "git_count": git_count,
            "cached_count": cached_count,
            "snapshot_count": snapshot_count,
            **totals,
        },
        "sections": sections,
        "markdown": "\n".join(md_lines),
    }


def _fmt_wow_delta_int(cur: int | None, prev: int | None, *, inline: bool = False) -> str:
    if cur is None or prev is None:
        return "" if inline else "—"
    diff = int(cur) - int(prev)
    if diff > 0:
        return f" ↑{diff}" if inline else f"↑{diff}"
    if diff < 0:
        return f" ↓{abs(diff)}" if inline else f"↓{abs(diff)}"
    return "" if inline else "持平"


def _fmt_wow_delta_float(cur: float | None, prev: float | None, digits: int = 2, *, inline: bool = False) -> str:
    if cur is None or prev is None:
        return "" if inline else "—"
    diff = round(float(cur) - float(prev), digits)
    if diff > 0:
        s = f"↑{diff:.{digits}f}"
        return f" {s}" if inline else s
    if diff < 0:
        s = f"↓{abs(diff):.{digits}f}"
        return f" {s}" if inline else s
    return "" if inline else "持平"


def _collect_week_analyses(
    output_dir: Path,
    checklist: dict,
    catalog: dict[str, dict],
    start_str: str,
    end_str: str,
    *,
    allowed_pids: set[str] | None = None,
) -> dict:
    """跨批次收集指定自然周（start_str..end_str）内每个应用的最新成功扫描报告并解析八性指标。"""
    import adapters.summary as summary_adapter

    runs = _discover_runs(output_dir)
    latest_by_pid: dict[str, dict] = {}
    batch_tags: list[str] = []

    for r in runs:
        d_str = str(r.get("date") or "")
        rid = str(r.get("run_id") or "")
        if not d_str or not rid:
            continue
        if d_str < start_str or d_str > end_str:
            continue
        run_data = _read_json(_resolve_run_file(output_dir, d_str, rid))
        if not isinstance(run_data, dict):
            continue
        rep_dir = _resolve_report_dir(output_dir, d_str, rid)
        hit_any = False
        for rec in run_data.get("projects") or []:
            if rec.get("status") != "ok":
                continue
            pid = str(rec.get("project_id") or "")
            if not pid:
                continue
            if allowed_pids is not None and pid not in allowed_pids:
                continue
            hit_any = True
            if pid in latest_by_pid:
                continue
            meta = catalog.get(pid, {})
            rec_copy = dict(rec)
            if meta.get("project_name"):
                rec_copy["project_name"] = meta["project_name"]
            if meta.get("department"):
                rec_copy["department"] = meta["department"]
            if meta.get("owner"):
                rec_copy["owner"] = meta["owner"]
            if not rec_copy.get("report_path"):
                cand = rep_dir / f"{pid}.md"
                if cand.is_file():
                    rec_copy["report_path"] = str(cand)
            analysis = summary_adapter._analyze_ok_report(rec_copy, checklist)
            if sum(analysis["level_counts"].values()) == 0:
                rs = rec_copy.get("report_scores") or {}
                fb_counts = rs.get("counts") or rs.get("issue_counts") or {}
                if isinstance(fb_counts, dict):
                    for lv in ("P0", "P1", "P2", "P3"):
                        if fb_counts.get(lv) is not None:
                            analysis["level_counts"][lv] = int(fb_counts.get(lv) or 0)
            analysis["project_name"] = str(rec_copy.get("project_name") or pid)
            analysis["project_group"] = platform_db.extract_project_group(analysis["project_name"]) or "未归属"
            analysis["app_name"] = platform_db.derive_app_name(
                analysis["project_name"],
                str(meta.get("git_url") or rec_copy.get("git_url") or ""),
                pid,
                app_name=str(meta.get("app_name") or ""),
            )
            analysis["app_code"] = str(meta.get("app_code") or "").strip()
            analysis["owner"] = str(rec_copy.get("owner") or "").strip() or "未指定"
            analysis["scan_date"] = d_str
            analysis["run_id"] = rid
            latest_by_pid[pid] = analysis
        if hit_any:
            batch_tags.append(f"{d_str}/{rid}")

    analyses = list(latest_by_pid.values())
    totals = [a["total"] for a in analyses if a["total"] is not None]
    secs = [a["security_score"] for a in analyses if a["security_score"] is not None]
    avg_total = (sum(totals) / len(totals)) if totals else None
    avg_sec = (sum(secs) / len(secs)) if secs else None
    high_risk = sum(1 for x in totals if x < 5.0)
    med_risk = sum(1 for x in totals if 5.0 <= x < 7.0)
    good_cnt = sum(1 for x in totals if x >= 7.0)
    lv_totals = {lv: sum(a["level_counts"][lv] for a in analyses) for lv in ("P0", "P1", "P2", "P3")}
    all_issues = sum(lv_totals.values())

    dim_stats: dict[str, dict] = {}
    for d in checklist["dimensions"]:
        did = str(d["id"])
        vals = [a["dim_scores"][did] for a in analyses if a["dim_scores"].get(did) is not None]
        dim_stats[did] = {
            "id": did,
            "name": d["name"],
            "avg": (sum(vals) / len(vals)) if vals else None,
            "sample": len(vals),
            "low": sum(1 for v in vals if v < 5.0),
            "zero": sum(1 for v in vals if v == 0.0),
        }

    def _agg_bucket(key_fn) -> dict[str, dict]:
        buckets: dict[str, list[dict]] = {}
        for a in analyses:
            buckets.setdefault(key_fn(a), []).append(a)
        out: dict[str, dict] = {}
        for k, grp in buckets.items():
            t_vals = [x["total"] for x in grp if x["total"] is not None]
            s_vals = [x["security_score"] for x in grp if x["security_score"] is not None]
            lvs = {lv: sum(x["level_counts"][lv] for x in grp) for lv in ("P0", "P1", "P2", "P3")}
            depts = sorted({x["department"] for x in grp if x.get("department")})
            out[k] = {
                "name": k,
                "departments": "、".join(depts) or "未分组",
                "count": len(grp),
                "avg": (sum(t_vals) / len(t_vals)) if t_vals else None,
                "avg_sec": (sum(s_vals) / len(s_vals)) if s_vals else None,
                "lv": lvs,
                "issues_total": sum(lvs.values()),
                "high_risk": sum(1 for x in t_vals if x < 5.0),
                "hr_pct": round(sum(1 for x in t_vals if x < 5.0) * 100 / len(t_vals)) if t_vals else 0,
            }
        return out

    return {
        "analyses": analyses,
        "by_pid": latest_by_pid,
        "batch_tags": batch_tags,
        "batch_count": len(batch_tags),
        "app_count": len(analyses),
        "dept_count": len({a["department"] for a in analyses}),
        "project_count": len({a["project_group"] for a in analyses}),
        "avg_total": avg_total,
        "avg_sec": avg_sec,
        "high_risk": high_risk,
        "med_risk": med_risk,
        "good_cnt": good_cnt,
        "scored_count": len(totals),
        "lv_totals": lv_totals,
        "all_issues": all_issues,
        "dim_stats": dim_stats,
        "by_dept": _agg_bucket(lambda a: a["department"] or "未分组"),
        "by_project": _agg_bucket(lambda a: a["project_group"] or "未归属"),
    }


def _collect_initial_level_counts(
    output_dir: Path,
    checklist: dict,
    catalog: dict[str, dict],
    end_str: str,
    target_pids: set[str],
    *,
    cur_by_pid: dict[str, dict] | None = None,
    prev_by_pid: dict[str, dict] | None = None,
) -> dict[str, dict[str, int]]:
    """按应用各自首次成功扫描所在自然周（<= end_str，周内取最新成功批次）收集初始各等级问题数。"""
    import adapters.summary as summary_adapter

    if not target_pids:
        return {}
    runs = _discover_runs(output_dir)
    # _discover_runs 按时间倒序，反转后按正序（最早 -> 最晚）扫描，找到每个 pid 的最早成功自然周及该周最新成功批次
    first_week_by_pid: dict[str, tuple[int, int]] = {}
    chosen_by_pid: dict[str, tuple[str, str, dict]] = {}

    for r in reversed(runs):
        d_str = str(r.get("date") or "")
        rid = str(r.get("run_id") or "")
        if not d_str or not rid or d_str > end_str:
            continue
        try:
            iso = dt.date.fromisoformat(d_str).isocalendar()
            wk_key = (iso.year, iso.week)
        except ValueError:
            continue
        run_data = _read_json(_resolve_run_file(output_dir, d_str, rid))
        if not isinstance(run_data, dict):
            continue
        for rec in run_data.get("projects") or []:
            if rec.get("status") != "ok":
                continue
            pid = str(rec.get("project_id") or "")
            if pid not in target_pids:
                continue
            prev_wk = first_week_by_pid.get(pid)
            if prev_wk is None:
                first_week_by_pid[pid] = wk_key
                chosen_by_pid[pid] = (d_str, rid, rec)
            elif wk_key == prev_wk:
                chosen_by_pid[pid] = (d_str, rid, rec)

    cur_map = cur_by_pid or {}
    prev_map = prev_by_pid or {}
    out: dict[str, dict[str, int]] = {}
    for pid in target_pids:
        chosen = chosen_by_pid.get(pid)
        if not chosen:
            out[pid] = {"P0": 0, "P1": 0, "P2": 0, "P3": 0}
            continue
        d_str, rid, rec = chosen
        cur_a = cur_map.get(pid)
        if cur_a and cur_a.get("scan_date") == d_str and cur_a.get("run_id") == rid:
            out[pid] = dict(cur_a["level_counts"])
            continue
        prev_a = prev_map.get(pid)
        if prev_a and prev_a.get("scan_date") == d_str and prev_a.get("run_id") == rid:
            out[pid] = dict(prev_a["level_counts"])
            continue

        meta = catalog.get(pid, {})
        rec_copy = dict(rec)
        for k in ("project_name", "department", "owner"):
            if meta.get(k):
                rec_copy[k] = meta[k]
        if not rec_copy.get("report_path"):
            cand = _resolve_report_dir(output_dir, d_str, rid) / f"{pid}.md"
            if cand.is_file():
                rec_copy["report_path"] = str(cand)
        analysis = summary_adapter._analyze_ok_report(rec_copy, checklist)
        lv_counts = dict(analysis["level_counts"])
        if sum(lv_counts.values()) == 0:
            rs = rec_copy.get("report_scores") or {}
            fb_counts = rs.get("counts") or rs.get("issue_counts") or {}
            if isinstance(fb_counts, dict):
                for lv in ("P0", "P1", "P2", "P3"):
                    if fb_counts.get(lv) is not None:
                        lv_counts[lv] = int(fb_counts.get(lv) or 0)
        out[pid] = lv_counts
    return out


def _compile_kw_matcher(kw: str):
    """纯 ASCII 字母数字词使用非字母数字边界匹配，避免 'ip' 误命中 'JavaScript'/'zip'、'des' 误命中 'design'。"""
    if kw.isascii() and kw.isalnum():
        pat = re.compile(rf"(?<![a-z0-9]){re.escape(kw)}(?![a-z0-9])")
        return lambda text: bool(pat.search(text))
    return lambda text, _k=kw: _k in text


def _aggregate_high_freq_issues(
    analyses: list[dict],
    dim_name_map: dict[str, str],
) -> dict[tuple[str, str, str], dict]:
    """按 (等级, 维度, 高频问题) 三元组聚合统计，每条问题仅归入首个命中的高频类别。"""
    import adapters.summary as summary_adapter

    # 单主类归类：避免泛词“硬编码”抢占更具体的“配置/环境硬编码”
    rules = list(summary_adapter.COMMON_ISSUE_RULES)
    cred_rule = next((r for r in rules if r[0] == "硬编码/明文凭据"), None)
    cfg_rule = next((r for r in rules if r[0] == "配置/环境硬编码"), None)
    raw_matchers: list[tuple[str, tuple[str, ...], str]] = []
    if cred_rule is not None:
        specific_cred_kws = tuple(kw for kw in cred_rule[1] if kw != "硬编码")
        raw_matchers.append((cred_rule[0], specific_cred_kws, cred_rule[2]))
    if cfg_rule is not None:
        raw_matchers.append(cfg_rule)
    if cred_rule is not None:
        raw_matchers.append((cred_rule[0], ("硬编码",), cred_rule[2]))
    for r in rules:
        if r[0] not in ("硬编码/明文凭据", "配置/环境硬编码"):
            raw_matchers.append(r)

    ordered_matchers = [
        (cat_name, tuple(_compile_kw_matcher(kw) for kw in kws), desc)
        for cat_name, kws, desc in raw_matchers
    ]

    buckets: dict[tuple[str, str, str], dict] = {}
    valid_levels = {"P0", "P1", "P2", "P3"}
    for a in analyses:
        for iss in a.get("issues") or []:
            lv = str(iss.get("level") or "").upper()
            if lv not in valid_levels:
                continue
            title = str(iss.get("title") or "").strip()
            if not title:
                continue
            title_lower = title.lower()
            matched_rule = None
            for cat_name, matchers, desc in ordered_matchers:
                if any(fn(title_lower) for fn in matchers):
                    matched_rule = (cat_name, desc)
                    break
            if matched_rule is None:
                continue
            cat_name, desc = matched_rule
            item_id = str(iss.get("item_id") or "").strip()
            dim_id = item_id.split(".", 1)[0].strip() if item_id else ""
            dim_name = dim_name_map.get(dim_id) or "其他"
            key = (lv, dim_name, cat_name)
            entry = buckets.get(key)
            if entry is None:
                buckets[key] = {
                    "level": lv,
                    "dimension": dim_name,
                    "category": cat_name,
                    "description": desc,
                    "count": 1,
                }
            else:
                entry["count"] += 1
    return buckets


def _build_weekly_cross_batch_summary(
    output_dir: Path,
    checklist: dict,
    projects_csv: Path | None,
    db: platform_db.PlatformDB | None,
    *,
    week: str | None = None,
    allowed_pids: set[str] | None = None,
) -> dict:
    """生成跨批次每周汇总报告（含与上周逐项指标的 ↑/↓ 环比对比）。"""
    import adapters.summary as summary_adapter

    norm_week, start_date, end_date = _parse_code_change_period("weekly", week)
    prev_start = start_date - dt.timedelta(days=7)
    prev_end = end_date - dt.timedelta(days=7)
    prev_iso = prev_start.isocalendar()
    prev_week = f"{prev_iso.year:04d}-W{prev_iso.week:02d}"

    start_str, end_str = start_date.isoformat(), end_date.isoformat()
    prev_start_str, prev_end_str = prev_start.isoformat(), prev_end.isoformat()

    catalog = {p["project_id"]: p for p in _load_catalog(projects_csv, db=db)}
    cur = _collect_week_analyses(output_dir, checklist, catalog, start_str, end_str, allowed_pids=allowed_pids)
    prev = _collect_week_analyses(output_dir, checklist, catalog, prev_start_str, prev_end_str, allowed_pids=allowed_pids)
    has_prev = prev["app_count"] > 0

    def pct(part: int, whole: int) -> str:
        return f"{round(part * 100 / whole)}%" if whole > 0 else "0%"

    def pct1(part: int, whole: int) -> str:
        return f"{part * 100 / whole:.1f}%" if whole > 0 else "0.0%"

    def fscore(v: float | None, digits: int = 2) -> str:
        return f"{v:.{digits}f}" if v is not None else "—"

    title = f"跨批次每周质量汇总报告（{norm_week}）"
    generated_at = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    md: list[str] = [
        f"# {title}",
        "",
        f"> **统计周期**：本周 `{start_str} ~ {end_str}`（{norm_week}，覆盖 {cur['batch_count']} 个批次、{cur['app_count']} 个应用）"
        f" · 对比上周 `{prev_start_str} ~ {prev_end_str}`（{prev_week}，覆盖 {prev['batch_count']} 个批次、{prev['app_count']} 个应用） · 生成时间：{generated_at}",
        "",
    ]

    if cur["app_count"] == 0:
        md.extend([
            "## 暂无本周扫描数据",
            "",
            f"在 `{start_str} ~ {end_str}`（{norm_week}）内未找到已完成的成功扫描批次，请切换其他周次查看。",
        ])
        return {
            "type": "weekly_summary",
            "week": norm_week,
            "start_date": start_str,
            "end_date": end_str,
            "prev_week": prev_week,
            "prev_start_date": prev_start_str,
            "prev_end_date": prev_end_str,
            "title": title,
            "batch_count": 0,
            "prev_batch_count": prev["batch_count"],
            "app_count": 0,
            "prev_app_count": prev["app_count"],
            "markdown": "\n".join(md),
        }

    # ---------- 一、总体概览（本周 vs 上周） ----------
    prev_scope_str = f"{prev['dept_count']} 板块 / {prev['project_count']} 项目" if has_prev else "—"
    prev_hr_str = f"{prev['high_risk']} 份" if has_prev else "—"
    prev_mr_str = f"{prev['med_risk']} 份" if has_prev else "—"
    prev_good_str = f"{prev['good_cnt']} 份" if has_prev else "—"
    prev_issues_str = f"{prev['all_issues']} 项" if has_prev else "—"
    md.extend([
        "## 一、总体概览（本周 vs 上周）",
        "",
        "### 1.1 核心质量指标环比",
        "",
        "| 指标 | 本周数值 | 上周数值 | 较上周变化 |",
        "|---|---:|---:|:---:|",
        f"| 覆盖批次数 | {cur['batch_count']} 批 | {prev['batch_count'] if has_prev else '—'} | {_fmt_wow_delta_int(cur['batch_count'], prev['batch_count'] if has_prev else None)} |",
        f"| 覆盖应用数（去重） | {cur['app_count']} 个 | {prev['app_count'] if has_prev else '—'} | {_fmt_wow_delta_int(cur['app_count'], prev['app_count'] if has_prev else None)} |",
        f"| 覆盖板块 / 项目 | {cur['dept_count']} 板块 / {cur['project_count']} 项目 | {prev_scope_str} | 板块 {_fmt_wow_delta_int(cur['dept_count'], prev['dept_count'] if has_prev else None)} · 项目 {_fmt_wow_delta_int(cur['project_count'], prev['project_count'] if has_prev else None)} |",
        f"| 平均总评分 | {fscore(cur['avg_total'])} / 10 | {fscore(prev['avg_total']) if has_prev else '—'} | {_fmt_wow_delta_float(cur['avg_total'], prev['avg_total'] if has_prev else None, 2)} |",
        f"| 平均安全评分 | {fscore(cur['avg_sec'])} / 10 | {fscore(prev['avg_sec']) if has_prev else '—'} | {_fmt_wow_delta_float(cur['avg_sec'], prev['avg_sec'] if has_prev else None, 2)} |",
        f"| 高风险（<5.0） | {cur['high_risk']} 份（{pct(cur['high_risk'], cur['scored_count'])}） | {prev_hr_str} | {_fmt_wow_delta_int(cur['high_risk'], prev['high_risk'] if has_prev else None)} |",
        f"| 存在明显风险（5.0–6.9） | {cur['med_risk']} 份（{pct(cur['med_risk'], cur['scored_count'])}） | {prev_mr_str} | {_fmt_wow_delta_int(cur['med_risk'], prev['med_risk'] if has_prev else None)} |",
        f"| 良好（≥7.0） | {cur['good_cnt']} 份（{pct(cur['good_cnt'], cur['scored_count'])}） | {prev_good_str} | {_fmt_wow_delta_int(cur['good_cnt'], prev['good_cnt'] if has_prev else None)} |",
        f"| 风险问题总数 | {cur['all_issues']} 项 | {prev_issues_str} | {_fmt_wow_delta_int(cur['all_issues'], prev['all_issues'] if has_prev else None)} |",
        "",
        "### 1.2 风险问题等级分布（环比）",
        "",
        "| 等级 | 本周数量 | 上周数量 | 较上周变化 | 本周占比 | 处置建议 |",
        "|---|---:|---:|:---:|---:|---|",
    ])
    for lv, lv_label, advice in summary_adapter.LEVEL_META:
        c_v = cur["lv_totals"][lv]
        p_v = prev["lv_totals"][lv] if has_prev else None
        md.append(
            f"| {lv_label} | {c_v} | {p_v if p_v is not None else '—'} | {_fmt_wow_delta_int(c_v, p_v)} | "
            f"{pct1(c_v, cur['all_issues'])} | {advice} |"
        )
    md.append(
        f"| **合计** | **{cur['all_issues']}** | **{prev['all_issues'] if has_prev else '—'}** | "
        f"**{_fmt_wow_delta_int(cur['all_issues'], prev['all_issues'] if has_prev else None)}** | 100% | — |"
    )

    # 1.3 八维横向评分（环比）
    cur_dims_list = list(cur["dim_stats"].values())
    ranked_ids = [
        ds["id"]
        for ds in sorted(cur_dims_list, key=lambda x: (x["avg"] is None, x["avg"] if x["avg"] is not None else 99.0))
    ]
    rank_map = {did: idx for idx, did in enumerate(ranked_ids, 1)}
    md.extend([
        "",
        "### 1.3 八个质量维度横向评分（环比）",
        "",
        "| 维度 | 本周均分 | 上周均分 | 较上周变化 | 排名 | 低分(<5)/样本 | 0分 |",
        "|---|---:|---:|:---:|:---:|:---:|---:|",
    ])
    for d in checklist["dimensions"]:
        did = str(d["id"])
        cds = cur["dim_stats"][did]
        pds = prev["dim_stats"][did] if has_prev else None
        rank_str = f"{rank_map[did]}/8" if cds["avg"] is not None else "—"
        low_delta = _fmt_wow_delta_int(cds["low"], pds["low"] if pds else None, inline=True)
        zero_delta = _fmt_wow_delta_int(cds["zero"], pds["zero"] if pds else None, inline=True)
        md.append(
            f"| {cds['name']} | {fscore(cds['avg'])} | {fscore(pds['avg']) if pds else '—'} | "
            f"{_fmt_wow_delta_float(cds['avg'], pds['avg'] if pds else None, 2)} | {rank_str} | "
            f"{cds['low']}/{cds['sample']}{low_delta} | {cds['zero']}{zero_delta} |"
        )

    # ---------- 二、板块维度汇总（环比） ----------
    initial_lv_by_pid = _collect_initial_level_counts(
        output_dir,
        checklist,
        catalog,
        end_str,
        set(cur["by_pid"].keys()),
        cur_by_pid=cur["by_pid"],
        prev_by_pid=prev["by_pid"],
    )
    levels_order = ("P0", "P1", "P2", "P3")
    dept_apps: dict[str, list[dict]] = {}
    proj_apps: dict[str, list[dict]] = {}
    for a in cur["analyses"]:
        dept_apps.setdefault(a["department"] or "未分组", []).append(a)
        proj_apps.setdefault(a["project_group"] or "未归属", []).append(a)

    sorted_depts = sorted(cur["by_dept"].values(), key=lambda x: (-x["count"], x["name"]))
    md.extend([
        "",
        "## 二、板块维度汇总",
        "",
        "### 2.1 板块质量指标汇总（较上周变化）",
        "",
        "| 板块 | 应用数 | 平均总分 | 平均安全分 | P0 | P1 | P2 | P3 | 问题合计 | 高风险占比 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ])
    for dr in sorted_depts:
        pr = prev["by_dept"].get(dr["name"]) if has_prev else None
        md.append(
            f"| {_esc_md_cell(dr['name'])} "
            f"| {dr['count']}{_fmt_wow_delta_int(dr['count'], pr['count'] if pr else None, inline=True)} "
            f"| {fscore(dr['avg'])}{_fmt_wow_delta_float(dr['avg'], pr['avg'] if pr else None, 2, inline=True)} "
            f"| {fscore(dr['avg_sec'])}{_fmt_wow_delta_float(dr['avg_sec'], pr['avg_sec'] if pr else None, 2, inline=True)} "
            f"| {dr['lv']['P0']}{_fmt_wow_delta_int(dr['lv']['P0'], pr['lv']['P0'] if pr else None, inline=True)} "
            f"| {dr['lv']['P1']}{_fmt_wow_delta_int(dr['lv']['P1'], pr['lv']['P1'] if pr else None, inline=True)} "
            f"| {dr['lv']['P2']}{_fmt_wow_delta_int(dr['lv']['P2'], pr['lv']['P2'] if pr else None, inline=True)} "
            f"| {dr['lv']['P3']}{_fmt_wow_delta_int(dr['lv']['P3'], pr['lv']['P3'] if pr else None, inline=True)} "
            f"| {dr['issues_total']}{_fmt_wow_delta_int(dr['issues_total'], pr['issues_total'] if pr else None, inline=True)} "
            f"| {dr['hr_pct']}%{_fmt_wow_delta_int(dr['hr_pct'], pr['hr_pct'] if pr else None, inline=True)} |"
        )

    md.extend([
        "",
        "### 2.2 板块维度各等级问题解决情况",
        "",
        "| 业务板块 | 问题等级 | 初始问题数 | 解决问题总数 | 剩余问题数 |",
        "|---|:---:|---:|---:|---:|",
    ])
    dept_tot_init = 0
    dept_tot_rem = 0
    for dr in sorted_depts:
        grp = dept_apps.get(dr["name"], [])
        for idx_lv, lv in enumerate(levels_order):
            init_c = sum(initial_lv_by_pid.get(a["project_id"], {}).get(lv, 0) for a in grp)
            rem_c = sum(a["level_counts"][lv] for a in grp)
            solved_c = init_c - rem_c
            dept_tot_init += init_c
            dept_tot_rem += rem_c
            dept_cell = _esc_md_cell(dr["name"]) if idx_lv == 0 else ""
            md.append(f"| {dept_cell} | {lv} | {init_c} | {solved_c} | {rem_c} |")
    md.append(f"| **合计** | — | **{dept_tot_init}** | **{dept_tot_init - dept_tot_rem}** | **{dept_tot_rem}** |")

    # ---------- 三、项目维度汇总（环比） ----------
    sorted_projects = sorted(
        cur["by_project"].values(),
        key=lambda x: (x["avg"] is None, x["avg"] if x["avg"] is not None else 99.0, x["name"]),
    )
    md.extend([
        "",
        "## 三、项目维度汇总",
        "",
        "### 3.1 项目质量指标汇总（较上周变化）",
        "",
        "| 项目名称 | 所属板块 | 应用数 | 平均总分 | P0 | P1 | P2 | P3 | 问题合计 |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|",
    ])
    for prj in sorted_projects:
        p_prj = prev["by_project"].get(prj["name"]) if has_prev else None
        md.append(
            f"| {_esc_md_cell(prj['name'])} | {_esc_md_cell(prj['departments'])} "
            f"| {prj['count']}{_fmt_wow_delta_int(prj['count'], p_prj['count'] if p_prj else None, inline=True)} "
            f"| {fscore(prj['avg'])}{_fmt_wow_delta_float(prj['avg'], p_prj['avg'] if p_prj else None, 2, inline=True)} "
            f"| {prj['lv']['P0']}{_fmt_wow_delta_int(prj['lv']['P0'], p_prj['lv']['P0'] if p_prj else None, inline=True)} "
            f"| {prj['lv']['P1']}{_fmt_wow_delta_int(prj['lv']['P1'], p_prj['lv']['P1'] if p_prj else None, inline=True)} "
            f"| {prj['lv']['P2']}{_fmt_wow_delta_int(prj['lv']['P2'], p_prj['lv']['P2'] if p_prj else None, inline=True)} "
            f"| {prj['lv']['P3']}{_fmt_wow_delta_int(prj['lv']['P3'], p_prj['lv']['P3'] if p_prj else None, inline=True)} "
            f"| {prj['issues_total']}{_fmt_wow_delta_int(prj['issues_total'], p_prj['issues_total'] if p_prj else None, inline=True)} |"
        )

    md.extend([
        "",
        "### 3.2 项目维度各等级问题解决情况",
        "",
        "| 业务板块 | 项目名称 | 问题等级 | 初始问题数 | 解决问题数 | 剩余问题数 |",
        "|---|---|:---:|---:|---:|---:|",
    ])
    proj_tot_init = 0
    proj_tot_rem = 0
    for prj in sorted_projects:
        grp = proj_apps.get(prj["name"], [])
        for lv in levels_order:
            init_c = sum(initial_lv_by_pid.get(a["project_id"], {}).get(lv, 0) for a in grp)
            rem_c = sum(a["level_counts"][lv] for a in grp)
            solved_c = init_c - rem_c
            proj_tot_init += init_c
            proj_tot_rem += rem_c
            md.append(
                f"| {_esc_md_cell(prj['departments'])} | {_esc_md_cell(prj['name'])} "
                f"| {lv} | {init_c} | {solved_c} | {rem_c} |"
            )
    md.append(f"| **合计** | — | — | **{proj_tot_init}** | **{proj_tot_init - proj_tot_rem}** | **{proj_tot_rem}** |")

    # ---------- 四、高频风险问题周度变化 TOP 10 ----------
    dim_name_map = {str(d["id"]): str(d["name"]) for d in checklist["dimensions"]}
    cur_hf = _aggregate_high_freq_issues(cur["analyses"], dim_name_map)
    prev_hf = _aggregate_high_freq_issues(prev["analyses"], dim_name_map) if has_prev else {}
    lv_rank = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}

    dec_rows: list[dict] = []
    inc_rows: list[dict] = []
    if has_prev:
        for key in set(cur_hf.keys()) | set(prev_hf.keys()):
            c_ent = cur_hf.get(key)
            p_ent = prev_hf.get(key)
            ref = c_ent or p_ent
            assert ref is not None
            p_cnt = p_ent["count"] if p_ent else 0
            c_cnt = c_ent["count"] if c_ent else 0
            delta = c_cnt - p_cnt
            if delta < 0:
                dec_rows.append({
                    "level": ref["level"],
                    "dimension": ref["dimension"],
                    "category": ref["category"],
                    "description": ref["description"],
                    "prev_count": p_cnt,
                    "cur_count": c_cnt,
                    "delta": delta,
                })
            elif delta > 0:
                inc_rows.append({
                    "level": ref["level"],
                    "dimension": ref["dimension"],
                    "category": ref["category"],
                    "description": ref["description"],
                    "prev_count": p_cnt,
                    "cur_count": c_cnt,
                    "delta": delta,
                })
        dec_rows.sort(key=lambda r: (r["delta"], -r["prev_count"], lv_rank.get(r["level"], 9), r["dimension"], r["category"]))
        inc_rows.sort(key=lambda r: (-r["delta"], -r["cur_count"], lv_rank.get(r["level"], 9), r["dimension"], r["category"]))
        dec_rows = dec_rows[:10]
        inc_rows = inc_rows[:10]

    md.extend([
        "",
        "## 四、高频风险问题周度变化 TOP 10",
        "",
        "### 4.1 较上周减少较多的前 10 名问题明细",
        "",
    ])
    if not has_prev:
        md.append("> 上周暂无扫描数据，无法生成较上周减少 TOP 10。")
    elif not dec_rows:
        md.append("> 本周无较上周减少的高频问题。")
    else:
        md.extend([
            "| 等级 | 维度 | 高频问题 | 说明 | 上周数量 | 本周数量 | 较上周增减 | 趋势 |",
            "|:---:|---|---|---|---:|---:|---:|:---:|",
        ])
        for row in dec_rows:
            md.append(
                f"| {row['level']} | {_esc_md_cell(row['dimension'])} | {_esc_md_cell(row['category'])} "
                f"| {_esc_md_cell(row['description'])} | {row['prev_count']} | {row['cur_count']} "
                f"| {row['delta']} | 减少↓ |"
            )

    md.extend([
        "",
        "### 4.2 较上周增加较多的前 10 名问题明细",
        "",
    ])
    if not has_prev:
        md.append("> 上周暂无扫描数据，无法生成较上周增加 TOP 10。")
    elif not inc_rows:
        md.append("> 本周无较上周增加的高频问题。")
    else:
        md.extend([
            "| 等级 | 维度 | 高频问题 | 说明 | 上周数量 | 本周数量 | 较上周增减 | 趋势 |",
            "|:---:|---|---|---|---:|---:|---:|:---:|",
        ])
        for row in inc_rows:
            md.append(
                f"| {row['level']} | {_esc_md_cell(row['dimension'])} | {_esc_md_cell(row['category'])} "
                f"| {_esc_md_cell(row['description'])} | {row['prev_count']} | {row['cur_count']} "
                f"| {row['delta']} | 上升⬆ |"
            )

    # ---------- 五、应用明细对比（环比） ----------
    md.extend([
        "",
        "## 五、应用质量明细对比（较上周变化）",
        "",
        "| 应用 | 项目 | 板块 | 项目经理 | 总评分 | 安全评分 | P0 | P1 | P2 | P3 | 本周最新批次 |",
        "|---|---|---|---|---:|---:|---:|---:|---:|---:|---|",
    ])
    sorted_apps = sorted(
        cur["analyses"],
        key=lambda a: (a["total"] is None, a["total"] if a["total"] is not None else 99.0, a["project_name"]),
    )
    for a in sorted_apps:
        pa = prev["by_pid"].get(a["project_id"]) if has_prev else None
        md.append(
            f"| {_esc_md_cell(a['app_name'])} | {_esc_md_cell(a['project_group'])} "
            f"| {_esc_md_cell(a['department'])} | {_esc_md_cell(a['owner'])} "
            f"| {fscore(a['total'], 1)}{_fmt_wow_delta_float(a['total'], pa['total'] if pa else None, 1, inline=True)} "
            f"| {fscore(a['security_score'], 1)}{_fmt_wow_delta_float(a['security_score'], pa['security_score'] if pa else None, 1, inline=True)} "
            f"| {a['level_counts']['P0']}{_fmt_wow_delta_int(a['level_counts']['P0'], pa['level_counts']['P0'] if pa else None, inline=True)} "
            f"| {a['level_counts']['P1']}{_fmt_wow_delta_int(a['level_counts']['P1'], pa['level_counts']['P1'] if pa else None, inline=True)} "
            f"| {a['level_counts']['P2']}{_fmt_wow_delta_int(a['level_counts']['P2'], pa['level_counts']['P2'] if pa else None, inline=True)} "
            f"| {a['level_counts']['P3']}{_fmt_wow_delta_int(a['level_counts']['P3'], pa['level_counts']['P3'] if pa else None, inline=True)} "
            f"| {a['scan_date']} / {a['run_id']} |"
        )

    md.extend([
        "",
        "## 六、口径说明",
        "",
        f"- **跨批次去重规则**：汇总本周（`{start_str} ~ {end_str}`）内所有成功扫描批次（共 {cur['batch_count']} 批），同一应用若本周多次扫描，取最新一次成功报告。",
        f"- **环比对比规则**：与上周（`{prev_start_str} ~ {prev_end_str}`，共 {prev['batch_count']} 批）同口径数据逐项对比，`↑数字` 表示较上周上升，`↓数字` 表示较上周下降，无箭头或「持平」表示无变化。",
        "- **各等级问题解决情况口径**：仅统计本周已覆盖应用；各应用「初始问题数」取其历史上首次成功扫描所在自然周（不晚于本周，周内取最新成功报告）的各等级问题数，「剩余问题数」为本周问题数，「解决问题数 = 初始问题数 - 剩余问题数」（若问题净增则显示负数，保证合计行 `初始 - 解决 = 剩余` 自洽）。",
        "- **高频风险问题周度变化口径**：按 `(等级, 质量维度, 高频问题类别)` 三元组统计本周与上周风险条目数，每条风险仅归入首个命中的高频类别，避免重复计数；减少 TOP 10 按减少数量降序排列，增加 TOP 10 按增加数量降序排列。",
    ])

    return {
        "type": "weekly_summary",
        "week": norm_week,
        "start_date": start_str,
        "end_date": end_str,
        "prev_week": prev_week,
        "prev_start_date": prev_start_str,
        "prev_end_date": prev_end_str,
        "title": title,
        "batch_count": cur["batch_count"],
        "prev_batch_count": prev["batch_count"],
        "app_count": cur["app_count"],
        "prev_app_count": prev["app_count"],
        "markdown": "\n".join(md),
    }


def _dir_size_bytes(path: Path) -> int:
    if not path.exists():
        return 0
    if path.is_file():
        try:
            return path.stat().st_size
        except OSError:
            return 0
    total = 0
    stack = [path]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(Path(entry.path))
                        else:
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return total


def _has_running_scan() -> bool:
    with SCAN_LOCK:
        return any(t.get("status") == "running" for t in SCAN_TASKS.values())


def _build_storage_overview(output_dir: Path, settings_path: Path | None, db: platform_db.PlatformDB) -> dict:
    """统计宿主机磁盘容量、各数据目录体积、可清理残留仓库以及历史批次保留策略。"""
    settings = (_read_json(settings_path) if settings_path else None) or {}
    workdir = _resolve_workdir(output_dir, settings if isinstance(settings, dict) else {})
    reports_dir = output_dir / "reports"
    results_dir = output_dir / "results"
    logs_dir = output_dir / "logs"
    state_dir = output_dir / "state"
    db_file = db.db_path

    disk_target = output_dir if output_dir.exists() else Path("/")
    try:
        du = shutil.disk_usage(disk_target)
        disk = {
            "total_bytes": du.total,
            "used_bytes": du.used,
            "free_bytes": du.free,
            "used_percent": round(du.used / du.total * 100, 1) if du.total else 0.0,
        }
    except OSError:
        disk = {"total_bytes": 0, "used_bytes": 0, "free_bytes": 0, "used_percent": 0.0}

    projects = db.list_projects()
    status_by_pid = {p["project_id"]: p.get("status") or "" for p in projects}
    active_pids = {pid for pid, st in status_by_pid.items() if st == "在研"}

    reclaimable_repos: list[dict] = []
    workdir_bytes = 0
    if workdir.is_dir():
        try:
            for entry in sorted(workdir.iterdir(), key=lambda p: p.name):
                if entry.name.startswith(".") or not entry.is_dir():
                    continue
                sz = _dir_size_bytes(entry)
                workdir_bytes += sz
                if entry.name not in active_pids:
                    reason = "已从清册移除" if entry.name not in status_by_pid else f"项目已{status_by_pid[entry.name]}"
                    reclaimable_repos.append({
                        "project_id": entry.name,
                        "reason": reason,
                        "size_bytes": sz,
                    })
        except OSError:
            pass
    reclaimable_repos.sort(key=lambda x: x["size_bytes"], reverse=True)

    runs = _discover_runs(output_dir)
    policy = db.get_retention_policy()

    return {
        "disk": disk,
        "directories": {
            "workdir": {"path": str(workdir), "bytes": workdir_bytes},
            "reports": {"path": str(reports_dir), "bytes": _dir_size_bytes(reports_dir)},
            "results": {"path": str(results_dir), "bytes": _dir_size_bytes(results_dir)},
            "logs": {"path": str(logs_dir), "bytes": _dir_size_bytes(logs_dir)},
            "state": {"path": str(state_dir), "bytes": _dir_size_bytes(state_dir)},
            "platform_db": {"path": str(db_file), "bytes": _dir_size_bytes(db_file)},
        },
        "reclaimable_repos": {
            "count": len(reclaimable_repos),
            "total_bytes": sum(r["size_bytes"] for r in reclaimable_repos),
            "items": reclaimable_repos[:50],
        },
        "runs_summary": {
            "total_runs": len(runs),
            "oldest_date": runs[-1]["date"] if runs else None,
            "newest_date": runs[0]["date"] if runs else None,
        },
        "retention_policy": policy,
        "scan_running": _has_running_scan(),
    }


def _cleanup_inactive_repos(output_dir: Path, settings_path: Path | None, db: platform_db.PlatformDB) -> dict:
    """清理已停用、已归档或已移除项目残留在 workdir 下的本地仓库克隆目录。"""
    if _has_running_scan():
        raise ValueError("当前有正在执行的扫描任务，请待扫描结束或暂停后再清理本地仓库")
    settings = (_read_json(settings_path) if settings_path else None) or {}
    workdir = _resolve_workdir(output_dir, settings if isinstance(settings, dict) else {})
    active_pids = {p["project_id"] for p in db.list_projects() if p.get("status") == "在研"}
    removed: list[str] = []
    freed_bytes = 0
    if workdir.is_dir():
        root_res = workdir.resolve()
        for entry in list(workdir.iterdir()):
            if entry.name.startswith(".") or not entry.is_dir():
                continue
            if entry.name in active_pids:
                continue
            try:
                resolved = entry.resolve()
                if not resolved.is_relative_to(root_res) or resolved == root_res:
                    continue
                sz = _dir_size_bytes(resolved)
                shutil.rmtree(resolved)
                removed.append(entry.name)
                freed_bytes += sz
            except OSError:
                continue
    return {"removed_count": len(removed), "freed_bytes": freed_bytes, "removed_projects": removed[:30]}


def _prune_old_runs(output_dir: Path, keep_days: int, keep_latest: int) -> dict:
    """按保留天数与最少保留批次数清理过期历史批次，自动保护最新基线引用的批次。"""
    if _has_running_scan():
        raise ValueError("当前有正在执行的扫描任务，请待扫描结束后再清理历史批次")
    keep_days = max(7, min(3650, int(keep_days)))
    keep_latest = max(5, min(500, int(keep_latest)))
    runs = _discover_runs(output_dir)
    if len(runs) <= keep_latest:
        return {"removed_count": 0, "freed_bytes": 0, "skipped_protected": 0, "removed_runs": []}

    # 保护任意项目最新 state 引用的批次，防止破坏基线对比
    protected: set[tuple[str, str]] = set()
    state_dir = output_dir / "state"
    reports_root = (output_dir / "reports").resolve()
    if state_dir.is_dir():
        for sf in state_dir.glob("*.json"):
            st = _read_json(sf)
            if isinstance(st, dict) and st.get("last_report"):
                try:
                    rp = Path(str(st["last_report"])).resolve()
                    if rp.is_relative_to(reports_root):
                        parts = rp.relative_to(reports_root).parts
                        if len(parts) >= 3:
                            protected.add((parts[0], parts[1]))
                except (OSError, ValueError):
                    pass

    cutoff_date = (dt.date.today() - dt.timedelta(days=keep_days)).isoformat()
    removed_runs: list[str] = []
    skipped_protected = 0
    freed_bytes = 0
    for idx, r in enumerate(runs):
        if idx < keep_latest:
            continue
        if r.get("status") == "running":
            continue
        rdate, rid = str(r.get("date") or ""), str(r.get("run_id") or "")
        if not rdate or not rid or rdate >= cutoff_date:
            continue
        if (rdate, rid) in protected:
            skipped_protected += 1
            continue
        if not (_is_safe_segment(rdate) and _is_safe_segment(rid)):
            continue
        for base_name in ("results", "reports"):
            target_dir = output_dir / base_name / rdate / rid
            if target_dir.is_dir():
                freed_bytes += _dir_size_bytes(target_dir)
                shutil.rmtree(target_dir, ignore_errors=True)
            parent_date_dir = output_dir / base_name / rdate
            try:
                if parent_date_dir.is_dir() and not any(parent_date_dir.iterdir()):
                    parent_date_dir.rmdir()
            except OSError:
                pass
        removed_runs.append(f"{rdate}/{rid}")

    return {
        "removed_count": len(removed_runs),
        "freed_bytes": freed_bytes,
        "skipped_protected": skipped_protected,
        "removed_runs": removed_runs[:30],
    }


def _allowed_pids_for_user(user: dict | None, projects_csv: Path | None,
                           db: platform_db.PlatformDB | None = None) -> set[str] | None:
    """superadmin/admin 返回 None（不限）；普通用户返回其负责的 project_id 集合。"""
    if not user or user.get("role") in ("superadmin", "admin"):
        return None
    catalog = _load_catalog(projects_csv, db=db)
    return {p["project_id"] for p in catalog if platform_db.user_owns_project(user, p)}


def _filter_run_progress(item: dict, allowed_pids: set[str]) -> dict:
    filtered_items = [x for x in (item.get("items") or []) if x.get("project_id") in allowed_pids]
    filtered_completed = [x for x in (item.get("completed_projects") or []) if x.get("project_id") in allowed_pids]
    filtered_pending = [pid for pid in (item.get("pending_projects") or []) if pid in allowed_pids]
    ok_count = sum(1 for x in filtered_items if x.get("state") == "ok")
    err_count = sum(1 for x in filtered_items if x.get("state") == "error")
    scanning_count = sum(1 for x in filtered_items if x.get("state") == "scanning")
    queued_count = sum(1 for x in filtered_items if x.get("state") == "queued")
    completed_count = ok_count + err_count
    total_count = len(filtered_items)
    percent = round(completed_count * 100 / total_count) if total_count > 0 else 0
    out = dict(item)
    out.update({
        "total_count": total_count,
        "completed_count": completed_count,
        "ok_count": ok_count,
        "error_count": err_count,
        "scanning_count": scanning_count,
        "queued_count": queued_count,
        "pending_count": len(filtered_pending),
        "percent": percent,
        "items": filtered_items,
        "completed_projects": filtered_completed,
        "pending_projects": filtered_pending,
    })
    return out


_RUN_ID_LOG_RE = re.compile(r"运行编号\s+([A-Za-z0-9._-]+)")


def _parse_iso_ts(raw: str | None) -> float | None:
    s = str(raw or "").strip()
    if not s:
        return None
    try:
        d = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
        if d.tzinfo is not None:
            d = d.astimezone().replace(tzinfo=None)
        return d.timestamp()
    except ValueError:
        return None


def _resolve_task_run(task: dict, output_dir: Path, runs: list[dict]) -> tuple[str, str] | None:
    """将 Web / 定时触发任务精准关联到对应的 (date, run_id) 批次目录。"""
    # 1. 任务元信息已记录 run_date / run_id
    rdate = str(task.get("run_date") or "").strip()
    rid = str(task.get("run_id") or "").strip()
    if rdate and rid and _resolve_run_file(output_dir, rdate, rid).is_file():
        return rdate, rid

    run_by_id = {str(r.get("run_id") or ""): str(r.get("date") or "") for r in runs if r.get("run_id")}
    # 2. 从任务日志（内存或持久化 .log 头部）提取 run_daily.py 输出的「运行编号 <run_id>」
    log_lines: list[str] = list(task.get("logs") or [])
    if not log_lines and task.get("task_id"):
        lf = _web_tasks_dir(output_dir) / f"{task['task_id']}.log"
        if lf.is_file():
            try:
                log_lines = lf.read_text(encoding="utf-8", errors="replace").splitlines()[:60]
            except OSError:
                log_lines = []
    for line in log_lines[:80]:
        m = _RUN_ID_LOG_RE.search(line)
        if m:
            found_rid = m.group(1)
            found_date = run_by_id.get(found_rid) or str(task.get("started_at") or "")[:10]
            if found_date and _resolve_run_file(output_dir, found_date, found_rid).is_file():
                task["run_date"] = found_date
                task["run_id"] = found_rid
                return found_date, found_rid

    # 3. 兜底：按 started_at 时间窗口（-5s ~ +45s）匹配最近启动的批次
    t_ts = _parse_iso_ts(task.get("started_at"))
    if t_ts is None:
        return None
    best: tuple[float, str, str] | None = None
    t_user = str(task.get("triggered_by") or "").strip().lower()
    for r in runs:
        r_ts = _parse_iso_ts(r.get("started_at"))
        if r_ts is None:
            continue
        delta = r_ts - t_ts
        if -5.0 <= delta <= 45.0:
            r_user = str(r.get("triggered_by") or "").strip().lower()
            if t_user and r_user and t_user != r_user:
                continue
            score = abs(delta)
            if best is None or score < best[0]:
                best = (score, str(r["date"]), str(r["run_id"]))
    if best is not None:
        task["run_date"] = best[1]
        task["run_id"] = best[2]
        return best[1], best[2]
    return None


def _build_live_progress(output_dir: Path, projects_csv: Path | None = None,
                         settings_path: Path | None = None,
                         user: dict | None = None,
                         db: platform_db.PlatformDB | None = None,
                         task_id: str | None = None) -> dict:
    allowed_pids = _allowed_pids_for_user(user, projects_csv, db=db)
    catalog = {p["project_id"]: p for p in _load_catalog(projects_csv, db=db)}
    settings = (_read_json(settings_path) if settings_path else None) or {}
    if not isinstance(settings, dict):
        settings = {}
    workdir = _resolve_workdir(output_dir, settings)
    runs = _discover_runs(output_dir)
    loaded_runs: list[tuple[dict, dict]] = []
    hist_by_pid_mode: dict[tuple[str, str], float] = {}
    hist_by_pid_any: dict[str, float] = {}
    hist_by_mode: dict[str, list[float]] = {}
    hist_all: list[float] = []
    for r in runs[:10]:
        data = _read_json(_resolve_run_file(output_dir, r["date"], r["run_id"]))
        if not isinstance(data, dict):
            continue
        loaded_runs.append((r, data))
        mode = str(data.get("report_mode") or "")
        for p in data.get("projects") or []:
            d = _project_duration_seconds(p)
            if _is_real_model_scan(p, d):
                assert d is not None
                pid = str(p.get("project_id") or "")
                if pid:
                    hist_by_pid_mode.setdefault((pid, mode), d)
                    hist_by_pid_any.setdefault(pid, d)
                hist_by_mode.setdefault(mode, []).append(d)
                hist_all.append(d)

    def _make_progress_item(rdate: str, rid: str, rdata: dict) -> dict:
        mode = str(rdata.get("report_mode") or "")
        mode_samples = hist_by_mode.get(mode) or hist_all
        hist_avg = (sum(mode_samples) / len(mode_samples)) if mode_samples else None
        pid_hist = dict(hist_by_pid_any)
        for (pid, m), val in hist_by_pid_mode.items():
            if m == mode:
                pid_hist[pid] = val
        item = _build_run_progress(
            rdate, rid, rdata,
            catalog=catalog, workdir=workdir, settings=settings,
            hist_by_pid=pid_hist, hist_global_avg=hist_avg,
            output_dir=output_dir,
        )
        if allowed_pids is not None:
            item = _filter_run_progress(item, allowed_pids)
        return item

    active_runs: list[dict] = []
    latest_run: dict | None = None
    built_by_key: dict[tuple[str, str], dict] = {}
    for r, data in loaded_runs:
        item = _make_progress_item(r["date"], r["run_id"], data)
        if allowed_pids is not None and item["total_count"] == 0:
            continue
        built_by_key[(r["date"], r["run_id"])] = item
        if latest_run is None:
            latest_run = item
        if item["status"] == "running":
            active_runs.append(item)

    uname = (user or {}).get("username")
    is_admin = not user or user.get("role") in ("superadmin", "admin")
    selected_task_obj: dict | None = None
    with SCAN_LOCK:
        visible_tasks = [
            t for t in reversed(list(SCAN_TASKS.values()))
            if is_admin or t.get("triggered_by") == uname
        ]
        for t in visible_tasks:
            _resolve_task_run(t, output_dir, runs)
            if task_id and t.get("task_id") == task_id:
                selected_task_obj = t
        all_tasks = [_serialize_task(t, include_logs=False) for t in visible_tasks]
        running_task = next(
            (_serialize_task(t, include_logs=True) for t in visible_tasks if t["status"] == "running"),
            None,
        )

    selected_run: dict | None = None
    if task_id and selected_task_obj is not None:
        ref = _resolve_task_run(selected_task_obj, output_dir, runs)
        if ref is not None:
            rdate, rid = ref
            if (rdate, rid) in built_by_key:
                selected_run = built_by_key[(rdate, rid)]
            else:
                rdata = _read_json(_resolve_run_file(output_dir, rdate, rid))
                if isinstance(rdata, dict):
                    cand = _make_progress_item(rdate, rid, rdata)
                    if allowed_pids is None or cand["total_count"] > 0:
                        selected_run = cand

    return {
        "active_runs": active_runs,
        "latest_run": latest_run,
        "selected_task_id": task_id if selected_task_obj is not None else None,
        "selected_run": selected_run,
        "running_task": running_task,
        "tasks": all_tasks,
        "pause_state": _get_pause_state(output_dir),
    }


def _prune_sessions(now_ts: float) -> None:
    expired = [sid for sid, exp in SESSIONS.items() if exp <= now_ts]
    for sid in expired:
        del SESSIONS[sid]


def _issue_session() -> str:
    now_ts = time.time()
    sid = secrets.token_hex(32)
    with AUTH_LOCK:
        _prune_sessions(now_ts)
        if len(SESSIONS) >= 512:
            SESSIONS.clear()
        SESSIONS[sid] = now_ts + SESSION_TTL_SEC
    return sid


def _valid_session(sid: str | None) -> bool:
    if not sid:
        return False
    now_ts = time.time()
    with AUTH_LOCK:
        exp = SESSIONS.get(sid)
        if exp is None:
            return False
        if exp <= now_ts:
            del SESSIONS[sid]
            return False
        return True


def _revoke_session(sid: str | None) -> None:
    if not sid:
        return
    with AUTH_LOCK:
        SESSIONS.pop(sid, None)


def _login_rate_limited(client_ip: str) -> bool:
    now_ts = time.monotonic()
    with AUTH_LOCK:
        bucket = LOGIN_FAILURES.get(client_ip)
        if not bucket:
            return False
        while bucket and now_ts - bucket[0] > LOGIN_WINDOW_SEC:
            bucket.popleft()
        return len(bucket) >= LOGIN_MAX_FAILURES


def _record_login_failure(client_ip: str) -> None:
    now_ts = time.monotonic()
    with AUTH_LOCK:
        bucket = LOGIN_FAILURES.setdefault(client_ip, deque())
        while bucket and now_ts - bucket[0] > LOGIN_WINDOW_SEC:
            bucket.popleft()
        bucket.append(now_ts)


def _clear_login_failures(client_ip: str) -> None:
    with AUTH_LOCK:
        LOGIN_FAILURES.pop(client_ip, None)


def _is_safe_segment(value: str) -> bool:
    return bool(value) and value not in {".", ".."} and bool(SAFE_SEG_RE.fullmatch(value))


def _read_json(path: Path) -> dict | list | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return None


def _default_projects_csv(root: Path) -> Path:
    local = root / "config" / "projects.local.csv"
    return local if local.is_file() else (root / "config" / "projects.csv")


def _load_projects(projects_csv: Path) -> list[dict]:
    if not projects_csv.is_file():
        return []
    with projects_csv.open(encoding="utf-8-sig") as f:
        return [dict(r) for r in csv.DictReader(f) if r.get("project_id")]


def _load_catalog(projects_csv: Path | None, db: platform_db.PlatformDB | None = None) -> list[dict]:
    """优先从 SQLite 管理端读取项目清册，否则回退到 CSV 文件。"""
    if db is not None:
        db_projs = db.list_projects()
        if db_projs:
            return db_projs
    if projects_csv and projects_csv.is_file():
        return _load_projects(projects_csv)
    return []


def _project_weights(meta: dict | None, checklist: dict) -> tuple[dict[str, float] | None, str]:
    raw = (meta or {}).get("weights") or ""
    if not str(raw).strip():
        return None, ""
    try:
        return scoring.parse_weights(raw, checklist, (meta or {}).get("project_id", "")), str(raw).strip()
    except ValueError:
        return None, ""


def _parse_markdown_report(md_path: Path, checklist: dict, weights: dict | None = None,
                           weights_key: str = "") -> dict:
    """解析 Markdown 报告，提取 8 维度得分、问题清单与摘要（带 mtime 内存缓存）。"""
    resolved = md_path.resolve()
    try:
        mtime_ns = resolved.stat().st_mtime_ns
    except OSError:
        mtime_ns = 0
    cache_key = (str(resolved), mtime_ns, weights_key)
    with REPORT_CACHE_LOCK:
        cached = REPORT_CACHE.get(cache_key)
        if cached is not None:
            return dict(cached)

    raw_text = resolved.read_text(encoding="utf-8", errors="replace")
    text = report_validate.unwrap_outer_markdown_fence(raw_text)
    items, _ = report_validate._parse_items(text)
    issues = report_validate._parse_issues(text)
    overview, _ = report_validate._parse_overview(text)

    # 若风险问题清单为空但逐项检查表存在 WARN/FAIL，按与汇总报告一致的规则兜底提取问题
    if not issues and items:
        fb_idx = 0
        for item in items:
            if item.get("result") in ("WARN", "FAIL"):
                lv = str(item.get("risk") or "").upper()
                if lv not in ("P0", "P1", "P2", "P3"):
                    lv = "P1" if item.get("result") == "FAIL" else "P2"
                fb_idx += 1
                concl = str(item.get("conclusion") or "").strip()
                ev_refs = item.get("evidence") or []
                ev_txt = "；".join(str(r) for r in ev_refs) if isinstance(ev_refs, list) else str(ev_refs or "")
                issues.append({
                    "issue_id": f"Q{fb_idx:03d}",
                    "item_id": str(item.get("id") or ""),
                    "level": lv,
                    "title": concl[:120],
                    "evidence": ev_refs if isinstance(ev_refs, list) else [],
                    "evidence_text": ev_txt or concl,
                    "impact": "",
                    "suggestion": "",
                    "effort": "M",
                })

    rich_issues: list[dict] = []
    for idx, parsed in enumerate(issues):
        rich_issues.append({
            "issue_id": parsed.get("issue_id", f"Q{idx + 1:03d}"),
            "item_id": parsed.get("item_id", ""),
            "level": parsed.get("level", "P3"),
            "title": parsed.get("title", ""),
            "evidence": parsed.get("evidence", []),
            "evidence_text": parsed.get("evidence_text", ""),
            "impact": parsed.get("impact", ""),
            "suggestion": parsed.get("suggestion", ""),
            "effort": parsed.get("effort", ""),
        })

    # 计算 8 维度得分（优先使用 scoring.score_result，回退到表格解析的 overview 并做 0–10 规范化）
    dims_out: list[dict] = []
    computed_scores = None
    fallback_scores: dict | None = None
    w = weights or {d["id"]: float(d["weight"]) for d in checklist["dimensions"]}
    if items:
        result = report_validate.build_result(items, issues)
        computed_scores = scoring.score_result(result, checklist, w)
        for d in checklist["dimensions"]:
            did = str(d["id"])
            cd = computed_scores["dimensions"][did]
            dims_out.append({
                "id": did,
                "name": d["name"],
                "score": cd["score"],
                "coverage": cd["coverage"],
                "counts": cd["counts"],
                "top_risk": cd["top_risk"],
            })
    else:
        scored_dims: dict[str, float] = {}
        cov_vals: list[float] = []
        for d in checklist["dimensions"]:
            did = str(d["id"])
            ov = overview.get(did)
            ov_counts = ov.get("counts") if isinstance(ov, dict) else None
            dim_score = report_validate.normalize_score(ov.get("score")) if isinstance(ov, dict) else None
            if dim_score is not None:
                scored_dims[did] = dim_score
            if isinstance(ov, dict) and ov.get("coverage") is not None:
                cov_vals.append(float(ov["coverage"]))
            dims_out.append({
                "id": did,
                "name": d["name"],
                "score": dim_score,
                "coverage": (ov["coverage"] / 100.0) if ov and ov.get("coverage") is not None else None,
                "counts": {
                    "PASS": ov_counts[0], "WARN": ov_counts[1],
                    "FAIL": ov_counts[2], "N/A": ov_counts[3],
                    "NEED_INFO": ov_counts[4],
                } if isinstance(ov_counts, list) and len(ov_counts) == 5 else None,
                "top_risk": "-",
            })
        if scored_dims:
            fb_total: float | None = None
            if len(scored_dims) >= scoring.MIN_SCORED_DIMENSIONS:
                w_sum = sum(w.get(did, 0.0) for did in scored_dims)
                if w_sum > 0:
                    fb_total = round(sum(scored_dims[did] * w.get(did, 0.0) for did in scored_dims) / w_sum, 1)
            fallback_scores = {
                "total": fb_total,
                "grade": scoring.grade(fb_total, checklist),
                "scored_dimensions": len(scored_dims),
                "coverage": round(sum(cov_vals) / len(cov_vals) / 100.0, 3) if cov_vals else None,
                "security_score": scored_dims.get("6"),
            }

    issue_counts = {lv: 0 for lv in LEVELS}
    for iss in rich_issues:
        lv = iss.get("level")
        if lv in issue_counts:
            issue_counts[lv] += 1

    parsed_result = {
        "markdown": text,
        "dimensions": dims_out,
        "issues": rich_issues,
        "issue_counts": issue_counts,
        "scores": report_validate.summarize_scores(computed_scores) if computed_scores else fallback_scores,
    }
    if mtime_ns:
        with REPORT_CACHE_LOCK:
            if len(REPORT_CACHE) >= REPORT_CACHE_MAX:
                REPORT_CACHE.pop(next(iter(REPORT_CACHE)))
            REPORT_CACHE[cache_key] = parsed_result
    return dict(parsed_result)


def _can_delete_run(user: dict | None, run_data: dict) -> bool:
    """判断用户是否可删除该批次：运行中批次仅允许管理员清理 0 项目空僵尸记录；非运行批次管理员可删任意、普通用户仅可删自己触发的。"""
    if not user:
        return False
    is_admin = user.get("role") in ("superadmin", "admin")
    if run_data.get("status") == "running":
        is_empty_ghost = (
            len(run_data.get("projects") or []) == 0
            and len(run_data.get("pending_projects") or []) == 0
        )
        return bool(is_admin and is_empty_ghost and not _has_running_scan())
    if is_admin:
        return True
    triggered_by = str(run_data.get("triggered_by") or "").strip().lower()
    username = str(user.get("username") or "").strip().lower()
    return bool(triggered_by and username and triggered_by == username)


def _discover_runs(output_dir: Path, allowed_pids: set[str] | None = None,
                   user: dict | None = None) -> list[dict]:
    """扫描 results/<date>/<run_id>/_run.json 与旧格式 results/<date>/_run.json，按时间倒序排列。"""
    results_dir = output_dir / "results"
    runs: list[dict] = []
    if not results_dir.is_dir():
        return runs

    def _add(date_str: str, run_id: str, data: dict) -> None:
        item = _summarize_run(date_str, run_id, data, output_dir, allowed_pids=allowed_pids, user=user)
        if allowed_pids is not None and item["total_projects"] == 0 and item["pending_count"] == 0:
            return
        runs.append(item)

    for date_dir in sorted(results_dir.iterdir(), reverse=True):
        if not date_dir.is_dir() or not _is_safe_segment(date_dir.name):
            continue
        date_str = date_dir.name
        # 新格式: results/<date>/<run_id>/_run.json
        for child in sorted(date_dir.iterdir(), reverse=True):
            if child.is_dir() and _is_safe_segment(child.name):
                run_file = child / "_run.json"
                data = _read_json(run_file)
                if isinstance(data, dict):
                    _add(date_str, child.name, data)
        # 兼容旧格式: results/<date>/_run.json
        legacy_file = date_dir / "_run.json"
        if legacy_file.is_file():
            data = _read_json(legacy_file)
            if isinstance(data, dict):
                _add(date_str, "default", data)

    runs.sort(key=lambda r: (r.get("date", ""), r.get("started_at") or r.get("run_id", "")), reverse=True)
    return runs


def _summarize_run(date_str: str, run_id: str, data: dict, output_dir: Path,
                   allowed_pids: set[str] | None = None, user: dict | None = None) -> dict:
    projects = data.get("projects") or []
    pending = data.get("pending_projects") or []
    if allowed_pids is not None:
        projects = [p for p in projects if p.get("project_id") in allowed_pids]
        pending = [pid for pid in pending if pid in allowed_pids]
    ok_count = sum(1 for p in projects if p.get("status") == "ok")
    err_count = sum(1 for p in projects if p.get("status") != "ok")
    rep_dir = _resolve_report_dir(output_dir, date_str, run_id)
    summary_exists = (rep_dir / "_summary.md").is_file() and allowed_pids is None
    return {
        "date": date_str,
        "run_id": run_id,
        "status": data.get("status", "unknown"),
        "report_mode": data.get("report_mode", ""),
        "triggered_by": data.get("triggered_by") or "",
        "trigger": data.get("trigger") or "",
        "can_delete": _can_delete_run(user, data),
        "started_at": data.get("started_at"),
        "finished_at": data.get("finished_at"),
        "snapshot_at": data.get("snapshot_at"),
        "summary_status": data.get("summary_status"),
        "has_summary": summary_exists,
        "total_projects": len(projects),
        "ok_count": ok_count,
        "error_count": err_count,
        "pending_count": len(pending),
    }


def _resolve_report_dir(output_dir: Path, date_str: str, run_id: str) -> Path:
    sub = output_dir / "reports" / date_str / run_id
    if run_id == "default":
        if sub.is_dir() or (output_dir / "results" / date_str / "default" / "_run.json").is_file():
            return sub
        return output_dir / "reports" / date_str
    return sub


def _resolve_run_file(output_dir: Path, date_str: str, run_id: str) -> Path:
    sub = output_dir / "results" / date_str / run_id / "_run.json"
    if sub.is_file():
        return sub
    if run_id == "default":
        return output_dir / "results" / date_str / "_run.json"
    return sub


def _build_overview(output_dir: Path, projects_csv: Path, checklist: dict,
                    user: dict | None = None, db: platform_db.PlatformDB | None = None) -> dict:
    allowed_pids = _allowed_pids_for_user(user, projects_csv, db=db)
    runs = _discover_runs(output_dir, allowed_pids=allowed_pids)
    catalog = {p["project_id"]: p for p in _load_catalog(projects_csv, db=db)}
    thresholds = db.get_stale_thresholds() if db is not None else {"warn_days": 90, "critical_days": 180}
    exempted_counts = db.count_exempted_by_project() if db is not None else {}

    # 读取所有 state/<pid>.json 作为项目最新基线
    state_dir = output_dir / "state"
    states: dict[str, dict] = {}
    if state_dir.is_dir():
        for f in sorted(state_dir.glob("*.json")):
            if f.stem == "schedule":
                continue
            data = _read_json(f)
            if isinstance(data, dict):
                states[f.stem] = data

    # 按日期聚合趋势，同时记录每个项目最近两次有效评分以便计算较上次变化
    trend_by_date: dict[str, dict] = {}
    proj_history: dict[str, list[dict]] = {}
    for run in reversed(runs):  # 从早到晚遍历，同日后批次覆盖前批次
        run_data = _read_json(_resolve_run_file(output_dir, run["date"], run["run_id"]))
        if not isinstance(run_data, dict):
            continue
        totals, secs = [], []
        for p in run_data.get("projects") or []:
            if allowed_pids is not None and p.get("project_id") not in allowed_pids:
                continue
            if p.get("status") != "ok":
                continue
            sc = p.get("report_scores") or {}
            t_val = report_validate.normalize_score(sc.get("total"))
            s_val = report_validate.normalize_score(sc.get("security_score"))
            if t_val is not None:
                totals.append(t_val)
            if s_val is not None:
                secs.append(s_val)
            if t_val is not None or s_val is not None:
                proj_history.setdefault(p["project_id"], []).append({
                    "date": run["date"],
                    "run_id": run["run_id"],
                    "total": t_val,
                    "security": s_val,
                })
        if totals or secs:
            trend_by_date[run["date"]] = {
                "date": run["date"],
                "run_id": run["run_id"],
                "total": round(sum(totals) / len(totals), 2) if totals else None,
                "security": round(sum(secs) / len(secs), 2) if secs else None,
                "count": len(totals),
            }

    # 构建项目排行表：优先取最新一次运行的结果，合并 state 与 projects.csv 元信息
    latest_run = runs[0] if runs else None
    latest_run_data = _read_json(_resolve_run_file(output_dir, latest_run["date"], latest_run["run_id"])) if latest_run else None
    latest_projects = {p["project_id"]: p for p in (latest_run_data or {}).get("projects", [])}

    all_pids = sorted(set(catalog) | set(states) | set(latest_projects))
    if allowed_pids is not None:
        all_pids = [pid for pid in all_pids if pid in allowed_pids]
    rows: list[dict] = []
    dim_buckets: dict[str, list[float]] = {str(d["id"]): [] for d in checklist["dimensions"]}

    for pid in all_pids:
        meta = catalog.get(pid, {})
        st = states.get(pid, {})
        rec = latest_projects.get(pid, {})
        scores = dict(rec.get("report_scores") or st.get("scores") or {})
        run_date = (latest_run["date"] if pid in latest_projects else None) or st.get("last_scan_date") or ""
        run_id = (latest_run["run_id"] if pid in latest_projects else None)
        report_path = rec.get("report_path") or st.get("last_report")

        # 尝试解析报告获取 8 维度均分与 P0-P3 计数（仅读取 output_dir/reports 内的文件）
        issue_counts = {"P0": 0, "P1": 0, "P2": 0, "P3": 0}
        dim_scores = {}
        reports_root = (output_dir / "reports").resolve()
        safe_report: Path | None = None
        if report_path:
            try:
                cand = Path(report_path).resolve()
                if cand.is_relative_to(reports_root) and cand.is_file():
                    safe_report = cand
            except OSError:
                safe_report = None
        if safe_report is None and run_date and run_id and _is_safe_segment(pid):
            try:
                cand = (_resolve_report_dir(output_dir, run_date, run_id) / f"{pid}.md").resolve()
                if cand.is_relative_to(reports_root) and cand.is_file():
                    safe_report = cand
            except OSError:
                safe_report = None
        if safe_report is not None:
            try:
                proj_weights, weights_key = _project_weights(meta, checklist)
                parsed = _parse_markdown_report(safe_report, checklist, proj_weights, weights_key)
                issue_counts = parsed["issue_counts"]
                for d in parsed["dimensions"]:
                    d_norm = report_validate.normalize_score(d["score"])
                    dim_scores[d["id"]] = d_norm
                    if d_norm is not None:
                        dim_buckets[d["id"]].append(d_norm)
                p_scores = parsed.get("scores") or {}
                if p_scores:
                    raw_total = scores.get("total")
                    raw_sec = scores.get("security_score")
                    bad_total = raw_total is None or not isinstance(raw_total, (int, float)) or isinstance(raw_total, bool) or not (0.0 <= float(raw_total) <= 10.0)
                    bad_sec = raw_sec is None or not isinstance(raw_sec, (int, float)) or isinstance(raw_sec, bool) or not (0.0 <= float(raw_sec) <= 10.0)
                    if not scores:
                        scores = dict(p_scores)
                    else:
                        if bad_total and p_scores.get("total") is not None:
                            scores["total"] = p_scores["total"]
                            scores["grade"] = p_scores.get("grade") or scoring.grade(p_scores["total"], checklist)
                        if bad_sec and p_scores.get("security_score") is not None:
                            scores["security_score"] = p_scores["security_score"]
            except OSError:
                pass

        # 若没有 run_id，尝试从 report_path 推断 (reports/<date>/<run_id>/<pid>.md)
        if not run_id and safe_report is not None:
            parts = safe_report.parts
            if len(parts) >= 3 and parts[-1] == f"{pid}.md":
                run_id = parts[-2]
                if not run_date:
                    run_date = parts[-3]

        status = rec.get("status") or ("ok" if st.get("last_report") else "pending")
        hist = proj_history.get(pid, [])
        prev_entry = None
        for entry in reversed(hist):
            if entry["date"] != run_date or entry["run_id"] != run_id:
                prev_entry = entry
                break
        cur_total = report_validate.normalize_score(scores.get("total"))
        cur_sec = report_validate.normalize_score(scores.get("security_score"))
        effective_grade = (
            scoring.grade(cur_total, checklist)
            if cur_total is not None
            else (scores.get("grade") or ("扫描失败" if status == "error" else "暂未扫描"))
        )
        delta_total = (
            round(float(cur_total) - float(prev_entry["total"]), 1)
            if prev_entry and cur_total is not None and prev_entry.get("total") is not None
            else None
        )
        delta_security = (
            round(float(cur_sec) - float(prev_entry["security"]), 1)
            if prev_entry and cur_sec is not None and prev_entry.get("security") is not None
            else None
        )
        code_metrics = _merge_project_code_metrics(meta, st, thresholds)
        exempted_cnt = exempted_counts.get(pid, 0)
        pname = meta.get("project_name") or rec.get("project_name") or pid
        git_url = str(meta.get("git_url") or rec.get("git_url") or "")
        rows.append({
            "project_id": pid,
            "project_name": pname,
            "app_name": platform_db.derive_app_name(pname, git_url, pid, app_name=str(meta.get("app_name") or "")),
            "app_code": str(meta.get("app_code") or "").strip(),
            "department": meta.get("department") or rec.get("department") or "",
            "owner": meta.get("owner") or rec.get("owner") or "",
            "tech_stack": meta.get("tech_stack") or "",
            "branch": meta.get("branch") or st.get("branch") or "",
            "catalog_status": meta.get("status") or "",
            "status": status,
            "error": rec.get("error"),
            "scan_type": rec.get("scan_type") or "",
            "report_mode": rec.get("report_mode") or st.get("report_mode") or "",
            "commit": (rec.get("commit") or st.get("last_commit") or "")[:10],
            "date": run_date,
            "run_id": run_id,
            "total": cur_total,
            "delta_total": delta_total,
            "delta_security": delta_security,
            "prev_date": prev_entry["date"] if prev_entry else None,
            "grade": effective_grade,
            "security": cur_sec,
            "coverage": scores.get("coverage"),
            "scored_dimensions": scores.get("scored_dimensions"),
            "security_p0": scores.get("security_p0", 0),
            "security_p1": scores.get("security_p1", 0),
            "exempted_issues": exempted_cnt,
            **issue_counts,
            **code_metrics,
            "dim_scores": dim_scores,
        })

    dims_avg = []
    for d in checklist["dimensions"]:
        did = str(d["id"])
        vals = dim_buckets[did]
        dims_avg.append({
            "id": did,
            "name": d["name"],
            "avg": round(sum(vals) / len(vals), 2) if vals else None,
            "count": len(vals),
        })

    return {
        "latest_run": latest_run,
        "runs_count": len(runs),
        "rows": rows,
        "trend": list(trend_by_date.values()),
        "dims": dims_avg,
        "stale_thresholds": thresholds,
    }


def _web_tasks_dir(output_dir: Path) -> Path:
    return output_dir / "results" / "_web_tasks"


def _persist_task_meta(output_dir: Path | None, task: dict) -> None:
    if not output_dir:
        return
    try:
        tdir = _web_tasks_dir(output_dir)
        tdir.mkdir(parents=True, exist_ok=True)
        meta = _serialize_task(task, include_logs=False)
        target = tdir / f"{task['task_id']}.json"
        tmp = target.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, target)
    except OSError:
        pass


def _append_task_log(output_dir: Path | None, task_id: str, line: str) -> None:
    if not output_dir:
        return
    try:
        tdir = _web_tasks_dir(output_dir)
        tdir.mkdir(parents=True, exist_ok=True)
        with (tdir / f"{task_id}.log").open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


def _hydrate_persisted_tasks(output_dir: Path) -> None:
    """服务启动时从 results/_web_tasks/ 恢复最近 30 条 Web/定时任务记录与日志。"""
    tdir = _web_tasks_dir(output_dir)
    if not tdir.is_dir():
        return
    files = sorted(tdir.glob("*.json"), key=lambda p: p.stat().st_mtime)[-30:]
    with SCAN_LOCK:
        for mf in files:
            meta = _read_json(mf)
            if not isinstance(meta, dict) or not meta.get("task_id"):
                continue
            tid = str(meta["task_id"])
            if tid in SCAN_TASKS:
                continue
            if meta.get("status") == "running":
                meta["status"] = "interrupted"
                if not meta.get("finished_at"):
                    meta["finished_at"] = dt.datetime.now().isoformat()
            log_file = tdir / f"{tid}.log"
            logs: deque[str] = deque(maxlen=500)
            if log_file.is_file():
                try:
                    for raw in log_file.read_text(encoding="utf-8", errors="replace").splitlines()[-500:]:
                        logs.append(raw)
                except OSError:
                    pass
            meta["logs"] = logs
            meta["_proc"] = None
            meta["_cancelled"] = False
            SCAN_TASKS[tid] = meta


def _mark_run_aborted(output_dir: Path, date_str: str, run_id: str,
                      settings_path: Path | None = None) -> dict:
    """将已滞留且无活跃进程持锁的 running 批次收尾标记为已中断。"""
    run_file = _resolve_run_file(output_dir, date_str, run_id)
    data = _read_json(run_file)
    if not isinstance(data, dict):
        return {"not_found": True, "error": "未找到该批次运行记录"}
    if data.get("status") != "running":
        return {"conflict": True, "error": f"该批次当前状态为 {data.get('status')}，无需标记中断"}

    settings = (_read_json(settings_path) if settings_path else None) or {}
    workdir = _resolve_workdir(output_dir, settings if isinstance(settings, dict) else {})
    pending = [str(p) for p in (data.get("pending_projects") or [])]
    active_pids = [pid for pid in pending if _is_project_actively_scanning(workdir, pid)[0]]
    if active_pids:
        return {
            "conflict": True,
            "error": f"检测到项目 {', '.join(active_pids[:3])} 仍持有扫描锁，请先等待或中止扫描进程",
        }

    projects = data.get("projects") or []
    ok_count = sum(1 for p in projects if p.get("status") == "ok")
    data["status"] = "partial_failed" if ok_count > 0 else "failed"
    data["finished_at"] = dt.datetime.now().isoformat()
    data["aborted_manually"] = True
    tmp = run_file.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, run_file)
    return {"ok": True, "date": date_str, "run_id": run_id, "status": data["status"]}


def _rollback_states_for_deleted_run(output_dir: Path, deleted_rep_dir: Path, deleted_pids: set[str]) -> tuple[list[str], list[str]]:
    """批次删除后，若 state/<pid>.json 的 last_report 指向已被删除的目录，自动回退到最近一次有效历史批次；无历史则移除。"""
    state_dir = output_dir / "state"
    if not state_dir.is_dir():
        return [], []
    deleted_rep_resolved = deleted_rep_dir.resolve()
    affected_pids: list[str] = []
    for sf in sorted(state_dir.glob("*.json")):
        if sf.stem == "schedule":
            continue
        st = _read_json(sf)
        if not isinstance(st, dict):
            continue
        last_rep = str(st.get("last_report") or "").strip()
        if not last_rep:
            continue
        try:
            rep_p = Path(last_rep).resolve()
            if rep_p.is_relative_to(deleted_rep_resolved) or (sf.stem in deleted_pids and not rep_p.is_file()):
                affected_pids.append(sf.stem)
        except OSError:
            if sf.stem in deleted_pids:
                affected_pids.append(sf.stem)
    if not affected_pids:
        return [], []

    remaining_runs = _discover_runs(output_dir)
    rebuilt: list[str] = []
    cleared: list[str] = []
    reports_root = (output_dir / "reports").resolve()

    # 外层仅遍历一次历史批次，避免 O(项目数 × 历史批次数) 反复读盘导致删除卡顿；
    # 全部受影响项目找到最新可用历史记录后立刻提前终止。
    need_pids = set(affected_pids)
    found_map: dict[str, tuple[dict, dict, Path]] = {}
    for r in remaining_runs:
        if not need_pids:
            break
        rdata = _read_json(_resolve_run_file(output_dir, r["date"], r["run_id"]))
        if not isinstance(rdata, dict):
            continue
        rrep_dir = _resolve_report_dir(output_dir, r["date"], r["run_id"])
        for rec in rdata.get("projects") or []:
            pid = str(rec.get("project_id") or "")
            if pid not in need_pids or rec.get("status") != "ok":
                continue
            cand_raw = str(rec.get("report_path") or "").strip()
            cand = Path(cand_raw) if cand_raw else (rrep_dir / f"{pid}.md")
            if not cand.is_file():
                cand = rrep_dir / f"{pid}.md"
            try:
                cand_res = cand.resolve()
            except OSError:
                continue
            if not cand_res.is_relative_to(reports_root) or not cand_res.is_file():
                continue
            found_map[pid] = (r, rec, cand_res)
            need_pids.discard(pid)

    for pid in affected_pids:
        sf = state_dir / f"{pid}.json"
        old_st = _read_json(sf) or {}
        hit = found_map.get(pid)
        if hit is not None:
            r, rec, cand_res = hit
            found_state = dict(old_st) if isinstance(old_st, dict) else {}
            found_state.update({
                "last_commit": rec.get("commit") or found_state.get("last_commit") or "",
                "last_report": str(cand_res),
                "last_scan_date": r["date"],
                "report_mode": rec.get("report_mode") or r.get("report_mode") or "standard",
                "scores": rec.get("report_scores"),
            })
            if "incremental_streak" in rec:
                found_state["incremental_streak"] = rec["incremental_streak"]
            if "last_full_date" in rec:
                found_state["last_full_date"] = rec["last_full_date"]
            tmp = sf.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(found_state, ensure_ascii=False, indent=2), encoding="utf-8")
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, sf)
            rebuilt.append(pid)
        else:
            try:
                sf.unlink(missing_ok=True)
                cleared.append(pid)
            except OSError:
                pass
    return rebuilt, cleared


def _delete_run(output_dir: Path, date_str: str, run_id: str,
                settings_path: Path | None, user: dict) -> dict:
    """删除冗余/测试扫描批次（含权限校验、运行中保护、目录清理与 state 基线回退）。"""
    run_file = _resolve_run_file(output_dir, date_str, run_id)
    data = _read_json(run_file)
    if not isinstance(data, dict):
        return {"not_found": True, "error": "未找到该批次运行记录"}

    is_admin = user.get("role") in ("superadmin", "admin")
    triggered_by = str(data.get("triggered_by") or "").strip()
    if not is_admin:
        uname = str(user.get("username") or "").strip().lower()
        if not triggered_by or triggered_by.lower() != uname:
            return {"forbidden": True, "error": "普通用户仅可删除自己触发的扫描批次"}

    is_empty_ghost = (len(data.get("projects") or []) == 0 and len(data.get("pending_projects") or []) == 0)
    if data.get("status") == "running" and not (is_admin and is_empty_ghost and not _has_running_scan()):
        return {"conflict": True, "error": "该批次正在运行中，请先中止或标记为已中断后再删除"}

    settings = (_read_json(settings_path) if settings_path else None) or {}
    workdir = _resolve_workdir(output_dir, settings if isinstance(settings, dict) else {})
    pending = [str(p) for p in (data.get("pending_projects") or [])]
    active_pids = [pid for pid in pending if _is_project_actively_scanning(workdir, pid)[0]]
    if active_pids:
        return {"conflict": True, "error": f"检测到项目 {', '.join(active_pids[:3])} 仍持有扫描锁，无法删除"}

    deleted_pids = {str(p.get("project_id") or "") for p in (data.get("projects") or []) if p.get("project_id")}
    results_root = (output_dir / "results").resolve()
    reports_root = (output_dir / "reports").resolve()
    res_dir = run_file.parent.resolve()
    rep_dir = _resolve_report_dir(output_dir, date_str, run_id).resolve()

    if not res_dir.is_relative_to(results_root) or not rep_dir.is_relative_to(reports_root):
        return {"conflict": True, "error": "批次目录路径越界，已拒绝删除"}

    is_legacy_flat = (run_file.resolve() == (results_root / date_str / "_run.json").resolve())
    if is_legacy_flat:
        for f in (run_file, res_dir / "summary.events.jsonl"):
            try:
                f.unlink(missing_ok=True)
            except OSError:
                pass
        for rf in res_dir.glob("*.rejected.md"):
            try:
                rf.unlink(missing_ok=True)
            except OSError:
                pass
        if rep_dir.is_dir():
            for mf in rep_dir.glob("*.md"):
                try:
                    mf.unlink(missing_ok=True)
                except OSError:
                    pass
    else:
        if res_dir.is_dir() and res_dir != results_root:
            shutil.rmtree(res_dir, ignore_errors=True)
        if rep_dir.is_dir() and rep_dir != reports_root:
            shutil.rmtree(rep_dir, ignore_errors=True)

    # 清理空日期目录
    for parent in (results_root / date_str, reports_root / date_str):
        try:
            if parent.is_dir() and not any(parent.iterdir()):
                parent.rmdir()
        except OSError:
            pass

    # 清理内存报告解析缓存
    rep_prefix = str(rep_dir)
    with REPORT_CACHE_LOCK:
        stale_keys = [k for k in REPORT_CACHE if str(k[0]).startswith(rep_prefix)]
        for k in stale_keys:
            REPORT_CACHE.pop(k, None)

    rebuilt, cleared = _rollback_states_for_deleted_run(output_dir, rep_dir, deleted_pids)
    return {
        "ok": True,
        "date": date_str,
        "run_id": run_id,
        "triggered_by": triggered_by,
        "rebuilt_states": rebuilt,
        "cleared_states": cleared,
    }


def _start_scan_task(payload: dict, root: Path, settings_path: Path, projects_csv: Path,
                     trigger: str = "manual", output_dir: Path | None = None,
                     triggered_by: str = "") -> dict:
    task_id = dt.datetime.now().strftime("%H%M%S") + "-" + uuid.uuid4().hex[:8]
    compose_ep = root / "docker" / "compose_entrypoint.py"
    use_compose = bool(os.environ.get("AUDIT_DATA_DIR", "").strip()) and compose_ep.is_file()
    sub_env = dict(os.environ)
    sub_env["AUDIT_TRIGGER"] = trigger
    if triggered_by:
        sub_env["AUDIT_TRIGGERED_BY"] = triggered_by
    if output_dir is not None:
        rt_git_creds = _runtime_git_creds_file(output_dir)
        if rt_git_creds.is_file():
            sub_env["AUDIT_GIT_CREDENTIAL_FILE"] = str(rt_git_creds)
    if use_compose:
        cmd = [sys.executable, str(compose_ep)]
        sub_env["AUDIT_SETTINGS_FILE"] = str(settings_path)
        sub_env["AUDIT_PROJECTS_FILE"] = str(projects_csv)
    else:
        cmd = [sys.executable, str(RUNNER_DIR / "run_daily.py"),
               "--settings", str(settings_path), "--projects", str(projects_csv)]
    only = payload.get("only")
    if isinstance(only, list) and only:
        safe_only = [str(x) for x in only if _is_safe_segment(str(x))]
        if safe_only:
            cmd.extend(["--only", *safe_only])
    if payload.get("fast") is True:
        cmd.append("--fast")
    elif payload.get("fast") is False:
        cmd.append("--no-fast")
    if payload.get("resume") and payload.get("force_full"):
        return {"bad_request": True, "error": "--resume 不能与 --force-full 同时使用"}
    if payload.get("summary_only") and payload.get("dry_run"):
        return {"bad_request": True, "error": "--summary-only 不能与 --dry-run 同时使用"}
    if payload.get("force_full"):
        cmd.append("--force-full")
    if payload.get("resume"):
        cmd.append("--resume")
    if payload.get("dry_run"):
        cmd.append("--dry-run")
    if payload.get("summary_only"):
        cmd.append("--summary-only")
    snapshot_at = str(payload.get("snapshot_at") or "").strip()
    if snapshot_at:
        try:
            dt.datetime.fromisoformat(snapshot_at.replace("Z", "+00:00"))
        except ValueError:
            return {"bad_request": True, "error": "snapshot_at 必须是合法的 ISO-8601 时间，例如 2026-11-24T00:00:00+08:00"}
        cmd.extend(["--snapshot-at", snapshot_at])

    target_run_id = str(payload.get("target_run_id") or "").strip()
    target_date = str(payload.get("target_date") or "").strip()
    if target_run_id:
        if payload.get("dry_run"):
            return {"bad_request": True, "error": "原地重跑已有批次不能与 --dry-run 同时使用"}
        if not _is_safe_segment(target_run_id):
            return {"bad_request": True, "error": "target_run_id 格式非法"}
        if target_date:
            try:
                dt.date.fromisoformat(target_date)
            except ValueError:
                return {"bad_request": True, "error": "target_date 必须是合法的 YYYY-MM-DD 日期"}
        elif output_dir is not None:
            matched = next(
                (str(r.get("date") or "") for r in _discover_runs(output_dir) if str(r.get("run_id") or "") == target_run_id),
                "",
            )
            if not matched:
                return {"bad_request": True, "error": f"未找到待重跑的批次：{target_run_id}"}
            target_date = matched
        else:
            return {"bad_request": True, "error": "原地重跑已有批次必须提供 target_date"}
        if output_dir is not None:
            run_file = _resolve_run_file(output_dir, target_date, target_run_id)
            if not run_file.is_file():
                return {"bad_request": True, "error": f"未找到待重跑的批次记录：{target_date}/{target_run_id}"}
            existing_data = _read_json(run_file)
            if isinstance(existing_data, dict) and existing_data.get("status") == "running":
                return {"conflict": True, "error": f"批次 {target_date}/{target_run_id} 正在运行中，无法重复触发"}
        cmd.extend(["--date", target_date, "--update-run-id", target_run_id])

    task = {
        "task_id": task_id,
        "trigger": trigger,
        "triggered_by": triggered_by,
        "command": " ".join(cmd),
        "status": "running",
        "started_at": dt.datetime.now().isoformat(),
        "finished_at": None,
        "returncode": None,
        "logs": deque(maxlen=500),
        "_proc": None,
        "_cancelled": False,
    }
    if target_run_id:
        task["run_id"] = target_run_id
        task["run_date"] = target_date

    def runner_thread():
        try:
            proc = subprocess.Popen(
                cmd, cwd=str(root), env=sub_env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, bufsize=1, encoding="utf-8", errors="replace",
            )
            with SCAN_LOCK:
                task["_proc"] = proc
                if task["_cancelled"]:
                    proc.terminate()
            assert proc.stdout is not None
            for line in proc.stdout:
                clean = line.rstrip("\n")
                m_rid = _RUN_ID_LOG_RE.search(clean)
                with SCAN_LOCK:
                    task["logs"].append(clean)
                    if m_rid and not task.get("run_id"):
                        task["run_id"] = m_rid.group(1)
                        task["run_date"] = str(task.get("started_at") or "")[:10]
                        _persist_task_meta(output_dir, task)
                _append_task_log(output_dir, task_id, clean)
            rc = proc.wait()
            with SCAN_LOCK:
                task["_proc"] = None
                task["returncode"] = rc
                if task["_cancelled"]:
                    task["status"] = "cancelled"
                else:
                    task["status"] = "completed" if rc == 0 else "failed"
                task["finished_at"] = dt.datetime.now().isoformat()
                _persist_task_meta(output_dir, task)
        except Exception as exc:
            msg = f"[web_server] 启动失败: {exc}"
            with SCAN_LOCK:
                task["_proc"] = None
                task["logs"].append(msg)
                task["returncode"] = -1
                task["status"] = "failed"
                task["finished_at"] = dt.datetime.now().isoformat()
                _persist_task_meta(output_dir, task)
            _append_task_log(output_dir, task_id, msg)

    with SCAN_LOCK:
        if any(t["status"] == "running" for t in SCAN_TASKS.values()):
            return {"conflict": True, "error": "已有扫描任务正在运行中，请等待当前任务完成"}
        SCAN_TASKS[task_id] = task
        _persist_task_meta(output_dir, task)
    threading.Thread(target=runner_thread, daemon=True).start()
    return {"task_id": task_id, "status": "running", "command": task["command"]}


def _cancel_scan_task(task_id: str, reason: str | None = None) -> dict:
    with SCAN_LOCK:
        task = SCAN_TASKS.get(task_id)
        if not task:
            return {"not_found": True, "error": "未找到任务"}
        if task["status"] != "running":
            return {"conflict": True, "error": f"任务当前状态为 {task['status']}，无法中止"}
        task["_cancelled"] = True
        msg = f"[web_server] {reason}" if reason else "[web_server] 收到中止请求，正在停止扫描进程…"
        task["logs"].append(msg)
        proc = task.get("_proc")
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass

            def _force_kill_if_stuck(p=proc) -> None:
                time.sleep(8.0)
                if p.poll() is None:
                    try:
                        p.kill()
                    except OSError:
                        pass

            threading.Thread(target=_force_kill_if_stuck, daemon=True).start()
        return {"task_id": task_id, "status": "cancelling"}


def _level_group_spec(raw_level: str) -> tuple[str, set[str], str]:
    """解析问题等级筛选（支持 P0 / P1 / P2_P3 / P2/P3 / P2 / P3 / 空=全部）。"""
    lv = (raw_level or "").strip().upper().replace(" ", "")
    if lv == "P0":
        return "P0", {"P0"}, "P0 致命问题"
    if lv == "P1":
        return "P1", {"P1"}, "P1 严重问题"
    if lv in ("P2_P3", "P2/P3", "P2-P3", "P2P3"):
        return "P2_P3", {"P2", "P3"}, "P2/P3 一般与优化问题"
    if lv == "P2":
        return "P2", {"P2"}, "P2 一般问题"
    if lv == "P3":
        return "P3", {"P3"}, "P3 优化建议"
    return "ALL", {"P0", "P1", "P2", "P3"}, "全部等级 (P0–P3)"


def _checklist_lookups(checklist: dict) -> tuple[dict[str, str], dict[str, str]]:
    dim_map = {str(d["id"]): str(d["name"]) for d in (checklist.get("dimensions") or [])}
    item_map = {str(it["id"]): str(it["name"]) for it in (checklist.get("items") or [])}
    return dim_map, item_map


def _md_cell(val: object) -> str:
    return str(val or "").replace("|", "｜").replace("\r", " ").replace("\n", " ").strip()


def _safe_zip_part(name: str, fallback: str = "unnamed", max_len: int = 80) -> str:
    """清洗 ZIP 目录/文件名片段，防止路径穿越和 Windows/macOS 非法字符。"""
    cleaned = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", str(name or "").strip())
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    cleaned = cleaned.replace("..", "_")
    if not cleaned:
        cleaned = fallback
    return cleaned[:max_len].rstrip(" .") or fallback


def _collect_exportable_reports(
    output_dir: Path,
    projects_csv: Path | None,
    db: platform_db.PlatformDB | None,
    *,
    scope: str = "batch",
    date_str: str = "",
    run_id: str = "",
    allowed_pids: set[str] | None = None,
) -> tuple[list[dict], str | None]:
    """收集可批量导出的报告清单（支持单批次或跨批次取最新成功报告）。"""
    norm_scope = (scope or "batch").strip().lower()
    if norm_scope not in ("batch", "latest"):
        return [], "scope 仅支持 batch 或 latest"

    catalog = {p["project_id"]: p for p in _load_catalog(projects_csv, db=db)}
    items: list[dict] = []

    def _make_item(rec: dict, d_str: str, rid: str, md_path: Path) -> dict:
        pid = str(rec.get("project_id") or "")
        meta = catalog.get(pid, {})
        pname = str(meta.get("project_name") or rec.get("project_name") or pid).strip()
        git_url = str(meta.get("git_url") or rec.get("git_url") or "")
        proj_group = platform_db.extract_project_group(pname) or "未归属"
        app_name = platform_db.derive_app_name(pname, git_url, pid, app_name=str(meta.get("app_name") or ""))
        app_code = str(meta.get("app_code") or "").strip()
        dept = str(meta.get("department") or rec.get("department") or "").strip() or "未分组"
        owner = str(meta.get("owner") or rec.get("owner") or "").strip()
        return {
            "project_id": pid,
            "project_name": pname,
            "project_group": proj_group,
            "app_name": app_name,
            "app_code": app_code,
            "department": dept,
            "owner": owner,
            "date": d_str,
            "run_id": rid,
            "md_path": md_path,
        }

    if norm_scope == "batch":
        if not date_str or not run_id or not (_is_safe_segment(date_str) and _is_safe_segment(run_id)):
            return [], "当前批次模式需要提供有效的 date 与 run_id"
        run_data = _read_json(_resolve_run_file(output_dir, date_str, run_id))
        if not isinstance(run_data, dict):
            return [], f"未找到批次 {date_str}/{run_id}"
        rep_dir = _resolve_report_dir(output_dir, date_str, run_id)
        for rec in run_data.get("projects") or []:
            if rec.get("status") != "ok":
                continue
            pid = str(rec.get("project_id") or "")
            if not pid or not _is_safe_segment(pid):
                continue
            if allowed_pids is not None and pid not in allowed_pids:
                continue
            md_path = rep_dir / f"{pid}.md"
            if not md_path.is_file():
                continue
            items.append(_make_item(rec, date_str, run_id, md_path))
    else:
        seen_pids: set[str] = set()
        for run_meta in _discover_runs(output_dir, allowed_pids=allowed_pids):
            d_str = str(run_meta.get("date") or "")
            rid = str(run_meta.get("run_id") or "")
            if not d_str or not rid:
                continue
            run_data = _read_json(_resolve_run_file(output_dir, d_str, rid))
            if not isinstance(run_data, dict):
                continue
            rep_dir = _resolve_report_dir(output_dir, d_str, rid)
            for rec in run_data.get("projects") or []:
                if rec.get("status") != "ok":
                    continue
                pid = str(rec.get("project_id") or "")
                if not pid or not _is_safe_segment(pid) or pid in seen_pids:
                    continue
                if allowed_pids is not None and pid not in allowed_pids:
                    continue
                md_path = rep_dir / f"{pid}.md"
                if not md_path.is_file():
                    continue
                seen_pids.add(pid)
                items.append(_make_item(rec, d_str, rid, md_path))

    return items, None


def _build_batch_export_options(
    output_dir: Path,
    projects_csv: Path | None,
    db: platform_db.PlatformDB | None,
    *,
    scope: str = "batch",
    date_str: str = "",
    run_id: str = "",
    allowed_pids: set[str] | None = None,
) -> tuple[dict | None, str | None]:
    """按所属项目分组返回可批量导出的报告选项。"""
    items, err = _collect_exportable_reports(
        output_dir, projects_csv, db,
        scope=scope, date_str=date_str, run_id=run_id, allowed_pids=allowed_pids,
    )
    if err:
        return None, err

    grouped: dict[str, list[dict]] = {}
    for it in items:
        grouped.setdefault(it["project_group"], []).append(it)

    projects_out: list[dict] = []
    for grp_name in sorted(grouped.keys()):
        grp_items = sorted(grouped[grp_name], key=lambda x: (x["app_name"], x["project_id"]))
        depts = sorted({x["department"] for x in grp_items if x["department"]})
        owners: set[str] = set()
        for x in grp_items:
            for o in re.split(r"[、,，/;；]+", x["owner"]):
                o = o.strip()
                if o:
                    owners.add(o)
        projects_out.append({
            "project_group": grp_name,
            "departments": depts,
            "owners": sorted(owners),
            "app_count": len(grp_items),
            "apps": [
                {
                    "project_id": x["project_id"],
                    "app_name": x["app_name"],
                    "app_code": x["app_code"],
                    "department": x["department"],
                    "owner": x["owner"],
                    "date": x["date"],
                    "run_id": x["run_id"],
                }
                for x in grp_items
            ],
        })

    return {
        "scope": (scope or "batch").strip().lower(),
        "date": date_str,
        "run_id": run_id,
        "total_projects": len(projects_out),
        "total_apps": len(items),
        "projects": projects_out,
    }, None


def _build_batch_export_zip(
    output_dir: Path,
    checklist: dict,
    projects_csv: Path | None,
    db: platform_db.PlatformDB | None,
    *,
    scope: str = "batch",
    date_str: str = "",
    run_id: str = "",
    project_groups: list[str] | None = None,
    project_ids: list[str] | None = None,
    fmt: str = "docx",
    level_raw: str = "",
    allowed_pids: set[str] | None = None,
) -> tuple[bytes | None, dict, str | None]:
    """按项目分文件夹将所选报告打包为 ZIP（不生成额外汇总文档）。"""
    norm_fmt = (fmt or "docx").strip().lower()
    if norm_fmt not in ("docx", "md"):
        return None, {}, "format 仅支持 docx 或 md"

    lv_norm = (level_raw or "").strip().upper().replace("/", "_").replace("-", "_")
    if lv_norm in ("", "ALL", "FULL"):
        lv_norm = ""
    elif lv_norm not in ("P0", "P1", "P2_P3"):
        return None, {}, "level 仅支持空(完整报告) / P0 / P1 / P2_P3"

    sel_groups = {str(g).strip() for g in (project_groups or []) if str(g).strip()}
    sel_pids = {str(p).strip() for p in (project_ids or []) if str(p).strip()}
    if not sel_groups and not sel_pids:
        return None, {}, "请至少选择一个项目或应用"

    items, err = _collect_exportable_reports(
        output_dir, projects_csv, db,
        scope=scope, date_str=date_str, run_id=run_id, allowed_pids=allowed_pids,
    )
    if err:
        return None, {}, err

    selected = [
        it for it in items
        if (it["project_id"] in sel_pids) or (it["project_group"] in sel_groups)
    ]
    if not selected:
        return None, {}, "所选项目暂无可导出的成功审查报告"

    def _render_one(it: dict) -> tuple[dict, bytes | None]:
        if lv_norm:
            built = _build_filtered_batch_report(
                output_dir, it["date"], it["run_id"], checklist, projects_csv, db,
                allowed_pids=allowed_pids,
                level_raw=lv_norm,
                project_id_filter=it["project_id"],
            )
            if built.get("not_found") or int(built.get("matched_project_count") or 0) == 0:
                return it, None
            md_text = str(built.get("markdown") or "")
        else:
            md_text = it["md_path"].read_text(encoding="utf-8", errors="replace")

        if norm_fmt == "docx":
            title_txt = f"{it['project_group']} - {it['app_name']}"
            data_bytes = docx_export.markdown_to_docx_bytes(md_text, title=title_txt)
        else:
            data_bytes = md_text.encode("utf-8")
        return it, data_bytes

    rendered: list[tuple[dict, bytes]] = []
    if len(selected) == 1:
        it0, b0 = _render_one(selected[0])
        if b0 is not None:
            rendered.append((it0, b0))
    else:
        with cf.ThreadPoolExecutor(max_workers=min(4, len(selected))) as pool:
            for it, b in pool.map(_render_one, selected):
                if b is not None:
                    rendered.append((it, b))

    if not rendered:
        return None, {}, "所选项目在当前等级筛选下无可导出的问题报告"

    ext = "docx" if norm_fmt == "docx" else "md"
    buf = io.BytesIO()
    used_arcnames: set[str] = set()
    exported_groups: set[str] = set()

    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for it, data_bytes in rendered:
            folder = _safe_zip_part(it["project_group"], fallback="未归属项目")
            exported_groups.add(it["project_group"])
            app_part = _safe_zip_part(it["app_name"], fallback=it["project_id"])
            code_part = _safe_zip_part(it["app_code"] or it["project_id"], fallback=it["project_id"])
            if app_part.lower() == code_part.lower():
                base_name = app_part
            else:
                base_name = f"{app_part}_{code_part}"
            if lv_norm:
                base_name = f"{base_name}_{lv_norm.replace('_', '-')}"
            arcname = f"{folder}/{base_name}.{ext}"
            if arcname.lower() in used_arcnames:
                arcname = f"{folder}/{base_name}_{_safe_zip_part(it['project_id'])}.{ext}"
            idx = 2
            while arcname.lower() in used_arcnames:
                arcname = f"{folder}/{base_name}_{idx}.{ext}"
                idx += 1
            used_arcnames.add(arcname.lower())
            zf.writestr(arcname, data_bytes)

    meta_out = {
        "scope": (scope or "batch").strip().lower(),
        "format": norm_fmt,
        "level": lv_norm or "ALL",
        "project_count": len(exported_groups),
        "file_count": len(rendered),
        "skipped_count": len(selected) - len(rendered),
    }
    return buf.getvalue(), meta_out, None


def _build_filtered_batch_report(
    output_dir: Path,
    date_str: str,
    run_id: str,
    checklist: dict,
    projects_csv: Path | None,
    db: platform_db.PlatformDB | None,
    allowed_pids: set[str] | None = None,
    level_raw: str = "",
    project_id_filter: str = "",
    project_query: str = "",
) -> dict:
    """按「批次 + 等级（P0 / P1 / P2/P3）」与「批次 + 项目」跨项目聚合生成《AI代码质量审查报告》。"""
    run_file = _resolve_run_file(output_dir, date_str, run_id)
    run_data = _read_json(run_file)
    if not isinstance(run_data, dict):
        return {"not_found": True, "error": "未找到该批次运行记录"}

    rep_dir = _resolve_report_dir(output_dir, date_str, run_id)
    catalog = {p["project_id"]: p for p in _load_catalog(projects_csv, db=db)}
    dim_map, item_map = _checklist_lookups(checklist)
    level_key, allowed_levels, level_label = _level_group_spec(level_raw)
    pid_filter = (project_id_filter or "").strip()
    pq = (project_query or "").strip().lower()

    proj_summaries: list[dict] = []
    all_issues: list[dict] = []
    total_counts = {lv: 0 for lv in LEVELS}

    for rec in run_data.get("projects") or []:
        if rec.get("status") != "ok":
            continue
        pid = str(rec.get("project_id") or "")
        if not pid or not _is_safe_segment(pid):
            continue
        if allowed_pids is not None and pid not in allowed_pids:
            continue
        meta = catalog.get(pid, {})
        pname = str(meta.get("project_name") or rec.get("project_name") or pid)
        dept = str(meta.get("department") or rec.get("department") or "")
        owner = str(meta.get("owner") or rec.get("owner") or "")

        if pid_filter and pid != pid_filter:
            continue
        if pq and pq not in f"{pid} {pname} {dept} {owner}".lower():
            continue

        md_file = rep_dir / f"{pid}.md"
        if not md_file.is_file():
            continue
        proj_weights, weights_key = _project_weights(meta, checklist)
        parsed_rep = _parse_markdown_report(md_file, checklist, proj_weights, weights_key)
        triages = db.list_project_triages(pid) if db is not None else {}

        matched_for_proj: list[dict] = []
        proj_lv_counts = {lv: 0 for lv in LEVELS}
        for iss in parsed_rep.get("issues") or []:
            lv = str(iss.get("level") or "P3").upper()
            if lv not in allowed_levels:
                continue
            item_id = str(iss.get("item_id") or "")
            dim_id = item_id.split(".")[0] if "." in item_id else ""
            dim_name = dim_map.get(dim_id, "其他")
            item_name = item_map.get(item_id, "")
            fp = platform_db.compute_issue_fingerprint(
                item_id, str(iss.get("title") or ""), str(iss.get("evidence_text") or "")
            )
            tr = triages.get(fp)
            st_val = tr["status"] if tr else "open"
            enriched = {
                "project_id": pid,
                "project_name": pname,
                "department": dept,
                "owner": owner,
                "issue_id": str(iss.get("issue_id") or ""),
                "item_id": item_id,
                "item_name": item_name,
                "dimension": dim_name,
                "level": lv,
                "title": str(iss.get("title") or ""),
                "evidence_text": str(iss.get("evidence_text") or ""),
                "impact": str(iss.get("impact") or ""),
                "suggestion": str(iss.get("suggestion") or ""),
                "effort": str(iss.get("effort") or ""),
                "fingerprint": fp,
                "triage_status": st_val,
                "triage_reason": tr["reason"] if tr else "",
            }
            matched_for_proj.append(enriched)
            all_issues.append(enriched)
            if lv in proj_lv_counts:
                proj_lv_counts[lv] += 1
                total_counts[lv] += 1

        sc = rec.get("report_scores") or parsed_rep.get("scores") or {}
        proj_summaries.append({
            "project_id": pid,
            "project_name": pname,
            "department": dept,
            "owner": owner,
            "total": report_validate.normalize_score(sc.get("total")),
            "security": report_validate.normalize_score(sc.get("security_score")),
            "matched_count": len(matched_for_proj),
            "counts": proj_lv_counts,
            "issues": matched_for_proj,
        })

    # 按命中问题数降序排列，便于先看最严重的项目
    proj_summaries.sort(key=lambda x: (-x["matched_count"], -(x["counts"]["P0"]), x["project_name"]))
    hit_projects = [p for p in proj_summaries if p["matched_count"] > 0]

    scope_desc_parts = [f"问题等级：**{level_label}**"]
    if pid_filter:
        hit_name = proj_summaries[0]["project_name"] if proj_summaries else pid_filter
        scope_desc_parts.append(f"指定项目：**{hit_name}**（`{pid_filter}`）")
    elif pq:
        scope_desc_parts.append(f"项目关键词：**{project_query.strip()}**")
    else:
        scope_desc_parts.append("项目范围：**该批次全部已检项目**")

    lines: list[str] = [
        "# AI代码质量审查报告",
        "",
        "## 报告概览",
        f"- **检查批次号**：`{date_str} / {run_id}`",
        f"- **筛选条件**：{'；'.join(scope_desc_parts)}",
        f"- **覆盖项目数**：共 {len(proj_summaries)} 个项目，其中命中问题 {len(hit_projects)} 个项目",
        f"- **命中问题总数**：**{len(all_issues)}** 条（P0：{total_counts['P0']}，P1：{total_counts['P1']}，P2：{total_counts['P2']}，P3：{total_counts['P3']}）",
        "",
    ]

    if hit_projects:
        lines.extend([
            "## 项目问题汇总",
            "| 序号 | 项目名称 | 板块 | 项目经理 | 总评分 | 安全评分 | 命中问题数 | P0 | P1 | P2 | P3 |",
            "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
        ])
        for idx, ps in enumerate(hit_projects, 1):
            t_str = f"{ps['total']:.1f}" if ps["total"] is not None else "—"
            s_str = f"{ps['security']:.1f}" if ps["security"] is not None else "—"
            c = ps["counts"]
            lines.append(
                f"| {idx} | {_md_cell(ps['project_name'])} | {_md_cell(ps['department'] or '—')} | "
                f"{_md_cell(ps['owner'] or '—')} | {t_str} | {s_str} | **{ps['matched_count']}** | "
                f"{c['P0']} | {c['P1']} | {c['P2']} | {c['P3']} |"
            )
        lines.append("")
        lines.append("## 风险问题明细")
        lines.append("")
        for idx, ps in enumerate(hit_projects, 1):
            lines.append(
                f"### {idx}. {ps['project_name']}（{ps['department'] or '未分组'} · 项目经理：{ps['owner'] or '未指定'} · 共 {ps['matched_count']} 项）"
            )
            lines.append("")
            lines.append("| 序号 | 编号 | 等级 | 质量八性 | 检查项 | 问题标题 | 证据位置 | 影响 | 修复建议 | 工作量 |")
            lines.append("| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |")
            for j, iss in enumerate(ps["issues"], 1):
                item_disp = f"{iss['item_id']} {iss['item_name']}".strip()
                lines.append(
                    f"| {j} | {_md_cell(iss['issue_id'])} | **{iss['level']}** | {_md_cell(iss['dimension'])} | "
                    f"{_md_cell(item_disp)} | {_md_cell(iss['title'])} | {_md_cell(iss['evidence_text'] or '—')} | "
                    f"{_md_cell(iss['impact'] or '—')} | {_md_cell(iss['suggestion'] or '—')} | {_md_cell(iss['effort'] or '—')} |"
                )
            lines.append("")
    else:
        lines.extend([
            "## 审查结论",
            "",
            "当前筛选条件下未检出符合条件的风险问题。",
            "",
        ])

    return {
        "type": "filtered",
        "date": date_str,
        "run_id": run_id,
        "level_group": level_key,
        "level_label": level_label,
        "project_id": pid_filter or None,
        "project_query": project_query.strip(),
        "project_count": len(proj_summaries),
        "matched_project_count": len(hit_projects),
        "issue_count": len(all_issues),
        "issue_counts": total_counts,
        "markdown": "\n".join(lines),
        "issues": all_issues,
    }


LEDGER_HEADERS: list[str] = [
    "序号",
    "检查批次号",
    "项目ID",
    "项目名称",
    "应用",
    "代码地址",
    "分支",
    "项目经理",
    "质量八性",
    "检查项",
    "问题等级",
    "问题标题",
    "证据",
    "影响",
    "是否需整改",
    "整改计划完成时间",
    "是否整改完成",
    "整改实际完成时间",
    "备注",
]
LEDGER_COL_WIDTHS: list[float] = [8, 25, 22, 24, 18, 38, 13, 12, 13, 22, 10, 32, 42, 34, 12, 16, 13, 16, 28]

_LEDGER_SYNC_LOCK = threading.Lock()
_LEDGER_DISK_SIG_CACHE: dict[tuple[str, str], tuple[tuple[str, str, int], ...]] = {}


def _ledger_disk_signature(output_dir: Path) -> tuple[tuple[str, str, int], ...]:
    """轻量级磁盘签名（仅 stat _run.json 的 mtime_ns），用于跳过无变化的重复台账同步。"""
    results_dir = output_dir / "results"
    if not results_dir.is_dir():
        return ()
    sig: list[tuple[str, str, int]] = []
    try:
        for ddir in sorted(results_dir.iterdir()):
            if not ddir.is_dir():
                continue
            dname = ddir.name
            legacy = ddir / "_run.json"
            if legacy.is_file():
                try:
                    sig.append((dname, "default", legacy.stat().st_mtime_ns))
                except OSError:
                    pass
            for rdir in sorted(ddir.iterdir()):
                if not rdir.is_dir():
                    continue
                rf = rdir / "_run.json"
                if rf.is_file():
                    try:
                        sig.append((dname, rdir.name, rf.stat().st_mtime_ns))
                    except OSError:
                        pass
    except OSError:
        return ()
    return tuple(sig)


def _sync_runs_to_ledger(
    output_dir: Path,
    checklist: dict,
    projects_csv: Path | None,
    db: platform_db.PlatformDB,
    *,
    force: bool = False,
) -> dict:
    """将磁盘扫描批次报告中的风险问题按时间顺序同步至 audit_ledger 表（自动继承跨批次同指纹填报）。"""
    sig_key = (str(output_dir.resolve()), str(db.db_path.resolve()))
    cur_sig = _ledger_disk_signature(output_dir)
    if not force:
        with _LEDGER_SYNC_LOCK:
            if _LEDGER_DISK_SIG_CACHE.get(sig_key) == cur_sig and cur_sig:
                return {"synced_batches": 0, "inserted": 0, "inherited": 0, "updated": 0, "pruned": 0, "skipped_cadence": 0, "skipped_deleted": 0}

    runs = _discover_runs(output_dir)
    if not runs:
        return {"synced_batches": 0, "inserted": 0, "inherited": 0, "updated": 0, "pruned": 0}
    synced_markers = {} if force else db.synced_ledger_batch_markers()
    already_synced = set() if force else db.synced_ledger_batches()
    catalog = {p["project_id"]: p for p in _load_catalog(projects_csv, db=db)}
    dim_map, item_map = _checklist_lookups(checklist)

    total_batches = 0
    total_inserted = 0
    total_inherited = 0
    total_updated = 0
    total_pruned = 0
    total_skipped_cadence = 0
    total_skipped_deleted = 0
    has_running = False

    # 按时间从早到晚遍历，确保早期批次的人工填报可被后续批次同指纹问题正确继承
    for r in reversed(runs):
        date_str, run_id = str(r.get("date") or ""), str(r.get("run_id") or "")
        if not date_str or not run_id:
            continue
        is_running = r.get("status") == "running"
        if is_running:
            has_running = True
        run_data = _read_json(_resolve_run_file(output_dir, date_str, run_id))
        if not isinstance(run_data, dict):
            continue
        ok_cnt = sum(1 for rec in (run_data.get("projects") or []) if rec.get("status") == "ok")
        run_marker = f"{run_data.get('status') or ''}|{run_data.get('finished_at') or ''}|{run_data.get('retried_at') or ''}|{ok_cnt}"
        prev_marker = synced_markers.get((date_str, run_id))
        marker_changed = (prev_marker is not None and prev_marker != "" and prev_marker != run_marker)
        if not force and not is_running and not marker_changed and (date_str, run_id) in already_synced:
            continue
        rep_dir = _resolve_report_dir(output_dir, date_str, run_id)
        entries: list[dict] = []
        for rec in run_data.get("projects") or []:
            if rec.get("status") != "ok":
                continue
            pid = str(rec.get("project_id") or "")
            if not pid or not _is_safe_segment(pid):
                continue
            md_file = rep_dir / f"{pid}.md"
            if not md_file.is_file():
                continue
            meta = catalog.get(pid, {})
            pname = str(meta.get("project_name") or rec.get("project_name") or pid)
            git_url = str(meta.get("git_url") or rec.get("git_url") or "")
            branch = str(meta.get("branch") or rec.get("branch") or "")
            app_name = platform_db.derive_app_name(pname, git_url, pid, app_name=str(meta.get("app_name") or ""))
            dept = str(meta.get("department") or rec.get("department") or "")
            owner = str(meta.get("owner") or rec.get("owner") or "")
            proj_weights, weights_key = _project_weights(meta, checklist)
            parsed_rep = _parse_markdown_report(md_file, checklist, proj_weights, weights_key)
            seen_fp_counts: dict[str, int] = {}
            for iss in parsed_rep.get("issues") or []:
                item_id = str(iss.get("item_id") or "").strip()
                dim_id = item_id.split(".")[0] if "." in item_id else ""
                dim_name = dim_map.get(dim_id, "其他")
                item_name = item_map.get(item_id, "")
                title = str(iss.get("title") or "").strip()
                evidence_txt = str(iss.get("evidence_text") or "").strip()
                impact = str(iss.get("impact") or "").strip()
                suggestion = str(iss.get("suggestion") or "").strip()
                detail_parts = [title] if title else []
                if evidence_txt and evidence_txt != title:
                    detail_parts.append(f"证据：{evidence_txt}")
                if impact:
                    detail_parts.append(f"影响：{impact}")
                if suggestion:
                    detail_parts.append(f"建议：{suggestion}")
                detail_str = "；".join(detail_parts) or title
                base_fp = platform_db.compute_issue_fingerprint(item_id, title, evidence_txt or impact)
                occ = seen_fp_counts.get(base_fp, 0) + 1
                seen_fp_counts[base_fp] = occ
                fp = base_fp if occ == 1 else f"{base_fp}#{occ}"
                entries.append({
                    "project_id": pid,
                    "project_name": pname,
                    "app_name": app_name,
                    "git_url": git_url,
                    "branch": branch,
                    "department": dept,
                    "owner": owner,
                    "dimension": dim_name,
                    "item_id": item_id,
                    "item_name": item_name,
                    "level": str(iss.get("level") or "P3").upper(),
                    "issue_id": str(iss.get("issue_id") or ""),
                    "title": title,
                    "evidence_text": evidence_txt,
                    "impact": impact,
                    "detail": detail_str,
                    "fingerprint": fp,
                })
        if entries or force or marker_changed:
            res = db.sync_ledger_entries(
                date_str,
                run_id,
                entries,
                mark_synced=not is_running,
                run_marker=run_marker,
                prune_stale=bool(force or marker_changed),
            )
            total_batches += 1
            total_inserted += res["inserted"]
            total_inherited += res["inherited"]
            total_updated += res["updated"]
            total_pruned += res.get("pruned", 0)
            total_skipped_cadence += res.get("skipped_cadence", 0)
            total_skipped_deleted += res.get("skipped_deleted", 0)
    if not has_running:
        with _LEDGER_SYNC_LOCK:
            _LEDGER_DISK_SIG_CACHE[sig_key] = cur_sig
    return {
        "synced_batches": total_batches,
        "inserted": total_inserted,
        "inherited": total_inherited,
        "updated": total_updated,
        "pruned": total_pruned,
        "skipped_cadence": total_skipped_cadence,
        "skipped_deleted": total_skipped_deleted,
    }


def _ledger_filter_kwargs(qs: dict[str, list[str]], allowed_pids: set[str] | None) -> dict:
    return {
        "allowed_pids": allowed_pids,
        "batch": qs.get("batch", [""])[0].strip(),
        "level": qs.get("level", [""])[0].strip(),
        "project": qs.get("project", [""])[0].strip(),
        "dimension": qs.get("dimension", [""])[0].strip(),
        "item": qs.get("item", [""])[0].strip(),
        "q": qs.get("q", [""])[0].strip(),
        "planned_from": qs.get("planned_from", [""])[0].strip(),
        "planned_to": qs.get("planned_to", [""])[0].strip(),
        "overdue": qs.get("overdue", [""])[0].strip().lower() in ("1", "true", "yes"),
        "is_fixed": qs.get("is_fixed", [""])[0].strip(),
        "need_fix": qs.get("need_fix", [""])[0].strip(),
        "actual_from": qs.get("actual_from", [""])[0].strip(),
        "actual_to": qs.get("actual_to", [""])[0].strip(),
    }


def _enrich_ledger_repo_fields(items: list[dict], projects_csv: Path | None,
                               db: platform_db.PlatformDB | None) -> list[dict]:
    """为历史已同步的台账记录按最新项目清册补齐应用名、代码地址与分支（避免旧数据为空）。"""
    catalog = {p["project_id"]: p for p in _load_catalog(projects_csv, db=db)}
    out: list[dict] = []
    for it in items:
        row = dict(it)
        meta = catalog.get(str(row.get("project_id") or ""), {})
        if meta.get("project_name"):
            row["project_name"] = str(meta["project_name"])
        if not row.get("git_url") and meta.get("git_url"):
            row["git_url"] = str(meta["git_url"])
        if not row.get("branch") and meta.get("branch"):
            row["branch"] = str(meta["branch"])
        if meta.get("app_name"):
            row["app_name"] = str(meta["app_name"])
        elif not row.get("app_name"):
            row["app_name"] = platform_db.derive_app_name(
                str(row.get("project_name") or ""),
                str(row.get("git_url") or ""),
                str(row.get("project_id") or ""),
            )
        out.append(row)
    return out


def _ledger_rows_for_export(items: list[dict]) -> list[list[object]]:
    out: list[list[object]] = []
    for idx, it in enumerate(items, 1):
        item_label = f"{it.get('item_id', '')} {it.get('item_name', '')}".strip()
        title_val = it.get("title", "") or ""
        ev_val = it.get("evidence_text", "") or ""
        imp_val = it.get("impact", "") or ""
        if not title_val and not ev_val and not imp_val and it.get("detail"):
            title_val = str(it.get("detail") or "")
        out.append([
            idx,
            it.get("batch_key", ""),
            it.get("project_id", ""),
            it.get("project_name", ""),
            it.get("app_name", ""),
            it.get("git_url", ""),
            it.get("branch", ""),
            it.get("owner", ""),
            it.get("dimension", ""),
            item_label,
            it.get("level", ""),
            title_val,
            ev_val,
            imp_val,
            it.get("need_fix", "是"),
            it.get("planned_due_date", ""),
            it.get("is_fixed", "否"),
            it.get("actual_fix_date", ""),
            it.get("remark", ""),
        ])
    return out


def _generate_batch_summary_now(output_dir: Path, date_str: str, run_id: str, projects_csv: Path) -> dict:
    """按最新 Word 汇报模板即时生成/刷新指定批次的 _summary.md（不调用 LLM，秒级完成）。"""
    run_file = _resolve_run_file(output_dir, date_str, run_id)
    data = _read_json(run_file)
    if not isinstance(data, dict):
        return {"not_found": True, "error": "未找到该批次运行记录"}
    rep_dir = _resolve_report_dir(output_dir, date_str, run_id)
    catalog = {p["project_id"]: p for p in _load_projects(projects_csv)}
    enriched: list[dict] = []
    ok_count = 0
    for orig in data.get("projects") or []:
        rec = dict(orig)
        pid = str(rec.get("project_id") or "")
        meta = catalog.get(pid, {})
        if not rec.get("department") and meta.get("department"):
            rec["department"] = meta["department"]
        if not rec.get("owner") and meta.get("owner"):
            rec["owner"] = meta["owner"]
        if not rec.get("project_name") and meta.get("project_name"):
            rec["project_name"] = meta["project_name"]
        if not rec.get("weights") and meta.get("weights"):
            rec["weights"] = meta["weights"]
        if rec.get("status") == "ok":
            ok_count += 1
            cand = Path(str(rec.get("report_path") or ""))
            if not cand.is_file():
                local_md = rep_dir / f"{pid}.md"
                if local_md.is_file():
                    rec["report_path"] = str(local_md)
        enriched.append(rec)

    res = summary_adapter.generate_batch(enriched, rep_dir, {"summary": {"enabled": False}}, run_id)
    md_text = str(res.get("text") or "")
    rep_dir.mkdir(parents=True, exist_ok=True)
    summary_file = rep_dir / "_summary.md"
    tmp_md = rep_dir / f"._summary.{uuid.uuid4().hex[:8]}.tmp"
    tmp_md.write_text(md_text, encoding="utf-8")
    try:
        os.chmod(tmp_md, 0o600)
    except OSError:
        pass
    os.replace(tmp_md, summary_file)

    # 若批次未在运行，顺带回写 _run.json 的 summary_status（运行中则避免与 run_daily.py 竞争写 _run.json）
    if data.get("status") != "running":
        data["summary_status"] = "generated"
        data["summary_path"] = str(summary_file)
        tmp_json = run_file.with_name(f"._run.{uuid.uuid4().hex[:8]}.tmp")
        tmp_json.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp_json, run_file)

    return {
        "ok": True,
        "date": date_str,
        "run_id": run_id,
        "ok_count": ok_count,
        "markdown": md_text,
    }


def _serialize_task(task: dict, include_logs: bool) -> dict:
    out = {}
    for k, v in task.items():
        if k.startswith("_"):
            continue
        if k == "logs":
            if include_logs:
                out[k] = list(v)
            out["latest_log"] = v[-1] if v else ""
        else:
            out[k] = v
    return out


class AuditHandler(BaseHTTPRequestHandler):
    server_version = "AuditWebServer/1.0"

    @property
    def cfg(self) -> dict:
        return self.server.cfg  # type: ignore[attr-defined]

    def log_message(self, format: str, *args) -> None:
        # 仅在出错或调试时打印，避免刷屏
        pass

    def _send_json(self, code: int, payload: object, extra_headers: list[tuple[str, str]] | None = None) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if not self.cfg.get("auth_token"):
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
        for k, v in (extra_headers or []):
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _session_id_from_cookie(self) -> str | None:
        raw = self.headers.get("Cookie")
        if not raw:
            return None
        cookie = SimpleCookie()
        try:
            cookie.load(raw)
        except Exception:
            return None
        morsel = cookie.get(AUTH_COOKIE_NAME)
        return morsel.value if morsel else None

    def _current_user(self) -> dict | None:
        db: platform_db.PlatformDB | None = self.cfg.get("db")
        # 1. Cookie 会话优先（SQLite 持久化）
        sid = self._session_id_from_cookie()
        if db is not None and sid:
            user = db.get_session_user(sid)
            if user is not None:
                return user
        # 2. 兼容脚本/CI 通过 Authorization: Bearer <AUDIT_WEB_TOKEN> 调用
        expected = self.cfg.get("auth_token") or ""
        if expected:
            auth_header = (self.headers.get("Authorization") or "").strip()
            if auth_header.startswith("Bearer "):
                candidate = auth_header[7:].strip()
                if candidate and hmac.compare_digest(candidate, expected):
                    return {
                        "id": 0,
                        "username": "api-token",
                        "display_name": "API 令牌",
                        "role": "superadmin",
                        "email": "",
                        "must_change_password": False,
                        "email_notify": "off",
                        "is_active": True,
                    }
        return None

    def _is_authenticated(self) -> bool:
        return self._current_user() is not None

    def _client_ip(self) -> str:
        return self.client_address[0] if self.client_address else "unknown"

    def _require_role(self, user: dict, roles: tuple[str, ...]) -> bool:
        if user.get("role") not in roles:
            self._send_json(403, {"error": "当前账号无权执行此操作"})
            return False
        return True

    def _cookie_header(self, sid: str, max_age: int) -> tuple[str, str]:
        parts = [f"{AUTH_COOKIE_NAME}={sid}", "Path=/", "HttpOnly", "SameSite=Lax", f"Max-Age={max_age}"]
        if self.headers.get("X-Forwarded-Proto", "").lower() == "https":
            parts.append("Secure")
        return ("Set-Cookie", "; ".join(parts))

    def _read_json_body(self, max_bytes: int = 1_048_576) -> dict | None:
        try:
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length > max_bytes:
                return None
            raw = self.rfile.read(length) if length > 0 else b"{}"
            payload = json.loads(raw.decode("utf-8"))
            return payload if isinstance(payload, dict) else {}
        except (ValueError, UnicodeDecodeError):
            return None

    def _send_file(self, path: Path) -> None:
        mime, _ = mimetypes.guess_type(str(path))
        data = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", mime or "application/octet-stream")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _send_binary(self, data: bytes, content_type: str, download_name: str) -> None:
        encoded = urllib.parse.quote(download_name)
        ascii_fallback = re.sub(r"[^A-Za-z0-9._-]+", "_", download_name).strip("_") or "report.docx"
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header(
            "Content-Disposition",
            f'attachment; filename="{ascii_fallback}"; filename*=UTF-8\'\'{encoded}',
        )
        self.end_headers()
        self.wfile.write(data)

    def do_OPTIONS(self) -> None:
        self._send_json(204, {})

    def do_GET(self) -> None:
        try:
            self._handle_get()
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            try:
                self._send_json(500, {"error": f"服务器内部错误：{type(exc).__name__}: {exc}"})
            except OSError:
                pass

    def _handle_get(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        output_dir: Path = self.cfg["output_dir"]
        projects_csv: Path = self.cfg["projects_csv"]
        checklist: dict = self.cfg["checklist"]

        if path == "/api/health":
            return self._send_json(200, {
                "ok": True,
                "auth_required": True,
                "has_frontend": self.cfg["dist_dir"].is_dir(),
            })

        if path == "/api/auth/status":
            cur_user = self._current_user()
            return self._send_json(200, {
                "auth_required": True,
                "authenticated": cur_user is not None,
                "user": cur_user,
            })

        cur_user = self._current_user() if path.startswith("/api/") else None
        if path.startswith("/api/") and cur_user is None:
            return self._send_json(401, {"error": "未登录或会话已过期，请先登录"})

        db: platform_db.PlatformDB = self.cfg["db"]
        effective_csv = _effective_projects_csv(self.cfg)
        allowed_pids = _allowed_pids_for_user(cur_user, effective_csv, db=db) if cur_user else None

        if path == "/api/me":
            return self._send_json(200, {"user": cur_user})

        if path == "/api/users":
            assert cur_user is not None
            qs = urllib.parse.parse_qs(parsed.query)
            if not self._require_role(cur_user, ("superadmin", "admin")):
                return
            if qs.get("scope", [""])[0] == "owners":
                users = [
                    {"id": u["id"], "username": u["username"], "display_name": u["display_name"],
                     "role": u["role"], "email": u["email"], "is_active": u["is_active"]}
                    for u in db.list_users() if u["is_active"]
                ]
                return self._send_json(200, {"users": users})
            return self._send_json(200, {"users": db.list_users()})

        if path == "/api/audit-logs":
            assert cur_user is not None
            if not self._require_role(cur_user, ("superadmin",)):
                return
            qs = urllib.parse.parse_qs(parsed.query)
            try:
                limit = int(qs.get("limit", ["150"])[0])
            except ValueError:
                limit = 150
            return self._send_json(200, {"logs": db.list_audit_logs(limit=limit)})

        if path == "/api/overview":
            return self._send_json(200, _build_overview(output_dir, effective_csv, checklist, user=cur_user, db=db))

        if path == "/api/runs":
            return self._send_json(200, {"runs": _discover_runs(output_dir, allowed_pids=allowed_pids, user=cur_user)})

        if path.startswith("/api/runs/"):
            segs = [urllib.parse.unquote(s) for s in path[len("/api/runs/"):].split("/") if s]
            # GET /api/runs/<date>/<run_id>/<project_id>/rejected -> 查看被校验拦截的原始草稿
            if len(segs) == 4 and segs[3] == "rejected" and all(_is_safe_segment(s) for s in segs[:3]):
                date_str, run_id, pid = segs[0], segs[1], segs[2]
                if allowed_pids is not None and pid not in allowed_pids:
                    return self._send_json(403, {"error": "无权查看其他项目经理的项目草稿"})
                res_dir = _resolve_run_file(output_dir, date_str, run_id).parent
                rej_file = (res_dir / f"{pid}.rejected.md").resolve()
                if not rej_file.is_relative_to(res_dir.resolve()) or not rej_file.is_file():
                    return self._send_json(404, {"error": "未找到被拦截的原始草稿（仅新版本拦截落盘且无密钥泄露时保留）"})
                return self._send_json(200, {
                    "date": date_str,
                    "run_id": run_id,
                    "project_id": pid,
                    "markdown": rej_file.read_text(encoding="utf-8", errors="replace"),
                })
            if len(segs) != 2 or not all(_is_safe_segment(s) for s in segs):
                return self._send_json(400, {"error": "无效的批次路径"})
            date_str, run_id = segs
            run_file = _resolve_run_file(output_dir, date_str, run_id)
            data = _read_json(run_file)
            if not isinstance(data, dict):
                return self._send_json(404, {"error": "未找到该批次运行记录"})
            rep_dir = _resolve_report_dir(output_dir, date_str, run_id)
            res_dir = run_file.parent
            # 始终以实际目录路径段作为 date / run_id，避免重命名目录（如 2026-11-24.interrupted）
            # 内旧 JSON 的 date 与真实目录不一致导致标记中断/删除接口 404。
            data["date"] = date_str
            data["run_id"] = run_id
            data["has_summary"] = (rep_dir / "_summary.md").is_file() and allowed_pids is None
            data["can_delete"] = _can_delete_run(cur_user, data)
            data.setdefault("triggered_by", "")
            data.setdefault("trigger", "")
            catalog = {p["project_id"]: p for p in _load_catalog(effective_csv, db=db)}
            visible_projects = []
            for p in data.get("projects") or []:
                pid = str(p.get("project_id") or "")
                if allowed_pids is not None and pid not in allowed_pids:
                    continue
                meta = catalog.get(pid, {})
                if not p.get("department") and meta.get("department"):
                    p["department"] = meta["department"]
                if not p.get("owner") and meta.get("owner"):
                    p["owner"] = meta["owner"]
                if meta.get("project_name"):
                    p["project_name"] = meta["project_name"]
                elif not p.get("project_name"):
                    p["project_name"] = pid
                p["app_name"] = platform_db.derive_app_name(
                    str(p.get("project_name") or pid),
                    str(meta.get("git_url") or p.get("git_url") or ""),
                    pid,
                    app_name=str(meta.get("app_name") or ""),
                )
                p["app_code"] = str(meta.get("app_code") or "").strip()
                p["has_rejected_draft"] = bool(_is_safe_segment(pid) and (res_dir / f"{pid}.rejected.md").is_file())
                if isinstance(p.get("report_scores"), dict):
                    rs = dict(p["report_scores"])
                    rs["total"] = report_validate.normalize_score(rs.get("total"))
                    rs["security_score"] = report_validate.normalize_score(rs.get("security_score"))
                    p["report_scores"] = rs
                visible_projects.append(p)
            data["projects"] = visible_projects
            if allowed_pids is not None:
                data["pending_projects"] = [pid for pid in (data.get("pending_projects") or []) if pid in allowed_pids]
            return self._send_json(200, data)

        if path == "/api/reports/batch-export/options":
            qs = urllib.parse.parse_qs(parsed.query)
            scope_param = (qs.get("scope", ["batch"])[0] or "batch").strip().lower()
            d_param = (qs.get("date", [""])[0] or "").strip()
            r_param = (qs.get("run_id", [""])[0] or "").strip()
            res_opt, err_opt = _build_batch_export_options(
                output_dir, effective_csv, db,
                scope=scope_param, date_str=d_param, run_id=r_param, allowed_pids=allowed_pids,
            )
            if err_opt:
                return self._send_json(400, {"error": err_opt})
            return self._send_json(200, res_opt)

        if path in ("/api/reports/weekly-summary", "/api/reports/weekly-summary/docx"):
            qs = urllib.parse.parse_qs(parsed.query)
            week_param = (qs.get("week", [""])[0] or "").strip() or None
            try:
                built = _build_weekly_cross_batch_summary(
                    output_dir,
                    checklist,
                    effective_csv,
                    db,
                    week=week_param,
                    allowed_pids=allowed_pids,
                )
            except ValueError as exc:
                return self._send_json(400, {"error": str(exc)})
            if path.endswith("/docx"):
                docx_bytes = docx_export.markdown_to_docx_bytes(built["markdown"], title=built["title"])
                return self._send_binary(
                    docx_bytes,
                    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                    f"{built['title']}.docx",
                )
            return self._send_json(200, built)

        if path.startswith("/api/reports/"):
            segs = [urllib.parse.unquote(s) for s in path[len("/api/reports/"):].split("/") if s]
            # GET /api/reports/<date>/<run_id>/_filtered/docx -> 按批次+等级/项目导出《AI代码质量审查报告》Word
            if len(segs) == 4 and segs[2] == "_filtered" and segs[3] == "docx" and all(_is_safe_segment(s) for s in segs[:2]):
                date_str, run_id = segs[0], segs[1]
                qs = urllib.parse.parse_qs(parsed.query)
                lv = qs.get("level", [""])[0]
                pid_f = qs.get("project_id", [""])[0]
                pq = qs.get("q", [""])[0]
                built = _build_filtered_batch_report(
                    output_dir, date_str, run_id, checklist, effective_csv, db,
                    allowed_pids=allowed_pids, level_raw=lv, project_id_filter=pid_f, project_query=pq,
                )
                if built.get("not_found"):
                    return self._send_json(404, {"error": built["error"]})
                suffix_parts = [date_str, run_id]
                if pid_f:
                    suffix_parts.append(pid_f)
                elif pq.strip():
                    suffix_parts.append(pq.strip()[:24])
                if built["level_group"] != "ALL":
                    suffix_parts.append(built["level_group"].replace("_", "-"))
                docx_bytes = docx_export.markdown_to_docx_bytes(built["markdown"], title="AI代码质量审查报告")
                return self._send_binary(
                    docx_bytes,
                    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                    f"AI代码质量审查报告_{'_'.join(suffix_parts)}.docx",
                )
            # GET /api/reports/<date>/<run_id>/_filtered -> 按批次+等级/项目聚合报告 JSON+Markdown
            if len(segs) == 3 and segs[2] == "_filtered" and all(_is_safe_segment(s) for s in segs[:2]):
                date_str, run_id = segs[0], segs[1]
                qs = urllib.parse.parse_qs(parsed.query)
                lv = qs.get("level", [""])[0]
                pid_f = qs.get("project_id", [""])[0]
                pq = qs.get("q", [""])[0]
                built = _build_filtered_batch_report(
                    output_dir, date_str, run_id, checklist, effective_csv, db,
                    allowed_pids=allowed_pids, level_raw=lv, project_id_filter=pid_f, project_query=pq,
                )
                if built.get("not_found"):
                    return self._send_json(404, {"error": built["error"]})
                return self._send_json(200, built)
            # GET /api/reports/<date>/<run_id>/<target>/docx -> 导出 Word (.docx)
            if len(segs) == 4 and segs[3] == "docx" and all(_is_safe_segment(s) for s in segs[:3]):
                date_str, run_id, target = segs[0], segs[1], segs[2]
                if allowed_pids is not None and (target == "_summary" or target not in allowed_pids):
                    return self._send_json(403, {"error": "无权导出该报告"})
                qs = urllib.parse.parse_qs(parsed.query)
                force_refresh = qs.get("refresh", ["0"])[0] in ("1", "true", "yes")
                rep_dir = _resolve_report_dir(output_dir, date_str, run_id)
                if target == "_summary":
                    summary_file = rep_dir / "_summary.md"
                    if force_refresh or not summary_file.is_file():
                        gen = _generate_batch_summary_now(output_dir, date_str, run_id, projects_csv)
                        if gen.get("not_found"):
                            return self._send_json(404, {"error": gen["error"]})
                        md_text = gen["markdown"]
                    else:
                        md_text = summary_file.read_text(encoding="utf-8", errors="replace")
                    docx_bytes = docx_export.markdown_to_docx_bytes(md_text, title="代码检查分析报告汇总")
                    return self._send_binary(
                        docx_bytes,
                        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                        f"代码检查分析报告汇总_{date_str}_{run_id}.docx",
                    )
                md_file = rep_dir / f"{target}.md"
                if not md_file.is_file():
                    return self._send_json(404, {"error": f"未找到项目报告 {target}.md"})
                md_text = md_file.read_text(encoding="utf-8", errors="replace")
                docx_bytes = docx_export.markdown_to_docx_bytes(md_text, title=target)
                return self._send_binary(
                    docx_bytes,
                    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                    f"{date_str}_{target}.docx",
                )
            if len(segs) != 3 or not all(_is_safe_segment(s) for s in segs):
                return self._send_json(400, {"error": "无效的报告路径"})
            date_str, run_id, target = segs
            if allowed_pids is not None and (target == "_summary" or target not in allowed_pids):
                return self._send_json(403, {"error": "无权查看该报告"})
            rep_dir = _resolve_report_dir(output_dir, date_str, run_id)
            if target == "_summary":
                summary_file = rep_dir / "_summary.md"
                if not summary_file.is_file():
                    return self._send_json(404, {"error": "未找到汇总报告 _summary.md"})
                return self._send_json(200, {
                    "type": "summary",
                    "date": date_str,
                    "run_id": run_id,
                    "markdown": summary_file.read_text(encoding="utf-8", errors="replace"),
                })
            md_file = rep_dir / f"{target}.md"
            if not md_file.is_file():
                return self._send_json(404, {"error": f"未找到项目报告 {target}.md"})
            catalog = {p["project_id"]: p for p in _load_catalog(effective_csv, db=db)}
            proj_weights, weights_key = _project_weights(catalog.get(target), checklist)
            parsed_report = _parse_markdown_report(md_file, checklist, proj_weights, weights_key)
            # 合并项目问题整改与误报豁免状态，生成稳定指纹及排除豁免后的有效问题计数
            triages = db.list_project_triages(target) if db is not None else {}
            triage_summary = {"open": 0, "planned": 0, "fixed": 0, "exempted": 0}
            eff_counts = {lv: 0 for lv in LEVELS}
            enriched_issues = []
            for iss in parsed_report.get("issues") or []:
                item = dict(iss)
                fp = platform_db.compute_issue_fingerprint(
                    str(item.get("item_id") or ""),
                    str(item.get("title") or ""),
                    str(item.get("evidence_text") or ""),
                )
                tr = triages.get(fp)
                st_val = tr["status"] if tr else "open"
                item["fingerprint"] = fp
                item["triage_status"] = st_val
                item["triage_reason"] = tr["reason"] if tr else ""
                item["triage_updated_by"] = tr["updated_by"] if tr else ""
                item["triage_updated_at"] = tr["updated_at"] if tr else None
                triage_summary[st_val] = triage_summary.get(st_val, 0) + 1
                lv = str(item.get("level") or "")
                if st_val != "exempted" and lv in eff_counts:
                    eff_counts[lv] += 1
                enriched_issues.append(item)
            parsed_report["issues"] = enriched_issues
            parsed_report["triage_summary"] = triage_summary
            parsed_report["effective_issue_counts"] = eff_counts
            parsed_report.update({
                "type": "project",
                "date": date_str,
                "run_id": run_id,
                "project_id": target,
            })
            return self._send_json(200, parsed_report)

        if path in ("/api/projects/code-change-report", "/api/projects/code-change-report/docx"):
            assert cur_user is not None
            qs = urllib.parse.parse_qs(parsed.query)
            report_type = (qs.get("type", ["weekly"])[0] or "weekly").strip().lower()
            period = (qs.get("period", [""])[0] or "").strip() or None
            try:
                built = _build_code_change_report(
                    output_dir,
                    self.cfg["settings_path"],
                    db,
                    cur_user,
                    report_type=report_type,
                    period=period,
                )
            except ValueError as exc:
                return self._send_json(400, {"error": str(exc)})
            if path.endswith("/docx"):
                docx_bytes = docx_export.markdown_to_docx_bytes(built["markdown"], title=built["title"])
                fname = f"{built['title']}.docx"
                return self._send_binary(
                    docx_bytes,
                    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                    fname,
                )
            return self._send_json(200, built)

        if path == "/api/projects/export":
            assert cur_user is not None
            if not self._require_role(cur_user, ("superadmin", "admin")):
                return
            import io as _io
            qs = urllib.parse.parse_qs(parsed.query)
            status_f = (qs.get("status", [""])[0] or "").strip()
            dept_f = (qs.get("department", [""])[0] or "").strip()
            owner_f = (qs.get("owner", [""])[0] or "").strip()
            stale_f = (qs.get("stale", [""])[0] or "").strip()
            gh_f = (qs.get("git_health", [""])[0] or "").strip()
            q_f = (qs.get("q", [""])[0] or "").strip().lower()

            projects = _load_catalog(effective_csv, db=db)
            thresholds = db.get_stale_thresholds()
            run_git_errors = _latest_run_git_errors(output_dir)
            state_dir = output_dir / "state"
            gh_label_map = {"ok": "正常", "error": "地址/分支异常", "unknown": "尚未校验"}
            stale_label_map = {"critical": "严重停滞", "warning": "久未更新", "active": "维护活跃", "unknown": "待采集"}

            export_rows = []
            for p in projects:
                item = dict(p)
                pid = item["project_id"]
                st = _read_json(state_dir / f"{pid}.json") if state_dir.is_dir() else None
                item.update(_merge_project_code_metrics(item, st if isinstance(st, dict) else {}, thresholds))
                gh, gh_reason = _compute_git_health(item, st if isinstance(st, dict) else None, run_git_errors.get(pid))
                item["git_health"] = gh
                item["git_health_reason"] = gh_reason

                if status_f and item.get("status") != status_f:
                    continue
                if dept_f and (item.get("department") or "").strip() != dept_f:
                    continue
                if owner_f:
                    owners_list = [s.strip() for s in re.split(r"[、,，/;；]+", str(item.get("owner") or "")) if s.strip()]
                    if owner_f not in owners_list:
                        continue
                if stale_f == "stale" and item.get("stale_level") not in ("warning", "critical"):
                    continue
                if stale_f and stale_f != "stale" and item.get("stale_level") != stale_f:
                    continue
                if gh_f and gh != gh_f:
                    continue
                if q_f:
                    hay = " ".join(str(item.get(k) or "") for k in (
                        "project_id", "project_name", "app_name", "app_code", "department", "owner", "git_url", "branch", "tech_stack", "git_health_reason"
                    )).lower()
                    if q_f not in hay:
                        continue
                export_rows.append(item)

            extra_cols = (
                "仓库状态", "仓库/分支异常原因", "最近校验时间",
                "代码量(LOC)", "周代码修改量", "周新增行", "周删除行", "周提交次数",
                "最后提交时间", "维护活跃度",
            )
            fieldnames = list(platform_db.PROJECT_CSV_FIELDS) + list(extra_cols)
            buf = _io.StringIO()
            writer = csv.DictWriter(buf, fieldnames=fieldnames, extrasaction="ignore")
            writer.writeheader()
            for it in export_rows:
                row_out = {k: it.get(k, "") for k in platform_db.PROJECT_CSV_FIELDS}
                sl = str(it.get("stale_level") or "unknown")
                days = it.get("inactive_days")
                stale_txt = stale_label_map.get(sl, sl)
                if days is not None and sl in ("critical", "warning", "active"):
                    stale_txt = f"{stale_txt}({days}天)"
                row_out["仓库状态"] = gh_label_map.get(str(it.get("git_health") or "unknown"), "尚未校验")
                row_out["仓库/分支异常原因"] = it.get("git_health_reason") or ""
                row_out["最近校验时间"] = (str(it.get("git_checked_at") or "")[:19].replace("T", " "))
                row_out["代码量(LOC)"] = "" if it.get("loc_total") is None else str(it.get("loc_total"))
                row_out["周代码修改量"] = "" if it.get("weekly_churn_lines") is None else str(it.get("weekly_churn_lines"))
                row_out["周新增行"] = "" if it.get("weekly_added_lines") is None else str(it.get("weekly_added_lines"))
                row_out["周删除行"] = "" if it.get("weekly_deleted_lines") is None else str(it.get("weekly_deleted_lines"))
                row_out["周提交次数"] = "" if it.get("weekly_commits") is None else str(it.get("weekly_commits"))
                row_out["最后提交时间"] = str(it.get("last_commit_at") or "")[:10]
                row_out["维护活跃度"] = stale_txt
                writer.writerow(row_out)
            data_bytes = ("\ufeff" + buf.getvalue()).encode("utf-8")
            fname = "projects_filtered.csv" if any((status_f, dept_f, owner_f, stale_f, gh_f, q_f)) else "projects.csv"
            return self._send_binary(data_bytes, "text/csv; charset=utf-8", fname)

        if path == "/api/projects":
            projects = _load_catalog(effective_csv, db=db)
            if allowed_pids is not None:
                projects = [p for p in projects if p["project_id"] in allowed_pids]
            thresholds = db.get_stale_thresholds()
            run_git_errors = _latest_run_git_errors(output_dir)
            state_dir = output_dir / "state"
            enriched_projects = []
            for p in projects:
                item = dict(p)
                pid = item["project_id"]
                st = _read_json(state_dir / f"{pid}.json") if state_dir.is_dir() else None
                if isinstance(st, dict):
                    item["state"] = st
                    last_rep_raw = str(st.get("last_report") or "").strip()
                    if last_rep_raw:
                        try:
                            rep_path = Path(last_rep_raw).resolve()
                            reports_root = (output_dir / "reports").resolve()
                            if rep_path.is_file() and rep_path.is_relative_to(reports_root):
                                rel_parts = rep_path.relative_to(reports_root).parts
                                if len(rel_parts) >= 3:
                                    item["latest_report"] = {"date": rel_parts[0], "run_id": rel_parts[1]}
                        except (OSError, ValueError):
                            pass
                item.update(_merge_project_code_metrics(item, st if isinstance(st, dict) else {}, thresholds))
                gh, gh_reason = _compute_git_health(item, st if isinstance(st, dict) else None, run_git_errors.get(pid))
                item["git_health"] = gh
                item["git_health_reason"] = gh_reason
                enriched_projects.append(item)
            return self._send_json(200, {
                "projects": enriched_projects,
                "stale_thresholds": thresholds,
                "scan_statuses": self.cfg.get("scan_statuses", ["在研"]),
                "checklist_dimensions": checklist["dimensions"],
            })

        if path == "/api/ledger/export":
            qs = urllib.parse.parse_qs(parsed.query)
            _sync_runs_to_ledger(output_dir, checklist, effective_csv, db, force=False)
            items = _enrich_ledger_repo_fields(
                db.list_ledger_entries(**_ledger_filter_kwargs(qs, allowed_pids)), effective_csv, db
            )
            rows = _ledger_rows_for_export(items)
            fmt = (qs.get("format", ["xlsx"])[0] or "xlsx").strip().lower()
            today_str = dt.date.today().isoformat()
            if fmt == "csv":
                import io as _io
                buf = _io.StringIO()
                writer = csv.writer(buf)
                writer.writerow(LEDGER_HEADERS)
                writer.writerows(rows)
                data_bytes = ("\ufeff" + buf.getvalue()).encode("utf-8")
                return self._send_binary(
                    data_bytes,
                    "text/csv; charset=utf-8",
                    f"代码检查记录台账_{today_str}.csv",
                )
            xlsx_bytes = xlsx_export.build_xlsx_bytes(
                LEDGER_HEADERS,
                rows,
                sheet_name="代码检查记录台账",
                col_widths=LEDGER_COL_WIDTHS,
            )
            return self._send_binary(
                xlsx_bytes,
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                f"代码检查记录台账_{today_str}.xlsx",
            )

        if path == "/api/ledger":
            qs = urllib.parse.parse_qs(parsed.query)
            _sync_runs_to_ledger(output_dir, checklist, effective_csv, db, force=False)
            today_str = dt.date.today().isoformat()
            raw_page = (qs.get("page", [""])[0] or "").strip()
            raw_ps = (qs.get("page_size", [""])[0] or "").strip()
            try:
                page_num = max(1, int(raw_page)) if raw_page else 1
            except ValueError:
                page_num = 1
            try:
                # 若未显式传 page_size（兼容旧调用方），默认返回 200 条；前端分页请求会显式传 20/50/100/200
                page_size = int(raw_ps) if raw_ps else 200
            except ValueError:
                page_size = 200
            paged = db.query_ledger_page(
                page=page_num,
                page_size=page_size,
                today_str=today_str,
                **_ledger_filter_kwargs(qs, allowed_pids),
            )
            items = _enrich_ledger_repo_fields(paged["items"], effective_csv, db)
            return self._send_json(200, {
                "items": items,
                "summary": paged["summary"],
                "page": paged["page"],
                "page_size": paged["page_size"],
                "total": paged["total"],
                "total_pages": paged["total_pages"],
                "filter_options": db.ledger_filter_options(allowed_pids=allowed_pids),
                "today": today_str,
            })

        if path == "/api/scans/pause":
            return self._send_json(200, _get_pause_state(output_dir))

        if path == "/api/prompts":
            assert cur_user is not None
            if not self._require_role(cur_user, ("superadmin", "admin")):
                return
            return self._send_json(200, {"prompts": _build_prompts_payload(db)})

        if path == "/api/ops/config":
            assert cur_user is not None
            if not self._require_role(cur_user, ("superadmin",)):
                return
            return self._send_json(200, _build_ops_config(output_dir, self.cfg["settings_path"], db))

        if path == "/api/ops/storage":
            assert cur_user is not None
            if not self._require_role(cur_user, ("superadmin",)):
                return
            return self._send_json(200, _build_storage_overview(output_dir, self.cfg["settings_path"], db))

        if path == "/api/ops/db-backup":
            assert cur_user is not None
            if not self._require_role(cur_user, ("superadmin",)):
                return
            stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
            tmp_bak = output_dir / "state" / f".backup_{stamp}_{uuid.uuid4().hex[:8]}.db"
            try:
                sz = db.create_hot_backup(tmp_bak)
                raw_bytes = tmp_bak.read_bytes()
            except OSError as exc:
                return self._send_json(500, {"error": f"生成数据库热备份失败：{exc}"})
            finally:
                try:
                    tmp_bak.unlink(missing_ok=True)
                except OSError:
                    pass
            db.record_audit(cur_user, "download_db_backup", target=f"platform_backup_{stamp}.db",
                            detail={"size_bytes": sz}, client_ip=self._client_ip())
            return self._send_binary(raw_bytes, "application/x-sqlite3", f"platform_backup_{stamp}.db")

        if path == "/api/ops/smtp":
            assert cur_user is not None
            if not self._require_role(cur_user, ("superadmin",)):
                return
            return self._send_json(200, {"smtp": db.get_smtp_config(include_password=False)})

        if path == "/api/email-logs":
            assert cur_user is not None
            if not self._require_role(cur_user, ("superadmin", "admin")):
                return
            qs = urllib.parse.parse_qs(parsed.query)
            try:
                limit = int(qs.get("limit", ["100"])[0])
            except ValueError:
                limit = 100
            return self._send_json(200, {"logs": db.list_email_logs(limit=limit)})

        if path == "/api/doctor":
            assert cur_user is not None
            if not self._require_role(cur_user, ("superadmin", "admin")):
                return
            return self._send_json(200, doctor.run_checks(
                ROOT, output_dir=output_dir, projects_csv=effective_csv, settings_path=self.cfg["settings_path"]
            ))

        if path == "/api/schedule":
            assert cur_user is not None
            if not self._require_role(cur_user, ("superadmin", "admin")):
                return
            with SCHEDULE_LOCK:
                plans, auto_stop = _load_schedule_state(output_dir)
                now = dt.datetime.now()
            return self._send_json(200, _build_schedule_response(plans, now, auto_stop=auto_stop))

        if path == "/api/scans/progress":
            qs = urllib.parse.parse_qs(parsed.query)
            req_tid = (qs.get("task_id", [""])[0] or "").strip() or None
            return self._send_json(200, _build_live_progress(
                output_dir, effective_csv, self.cfg["settings_path"],
                user=cur_user, db=db, task_id=req_tid,
            ))

        if path == "/api/scans":
            assert cur_user is not None
            is_admin = cur_user.get("role") in ("superadmin", "admin")
            with SCAN_LOCK:
                tasks = [
                    _serialize_task(t, include_logs=False)
                    for t in reversed(list(SCAN_TASKS.values()))
                    if is_admin or t.get("triggered_by") == cur_user.get("username")
                ]
            return self._send_json(200, {"tasks": tasks})

        if path.startswith("/api/scans/"):
            assert cur_user is not None
            is_admin = cur_user.get("role") in ("superadmin", "admin")
            task_id = urllib.parse.unquote(path[len("/api/scans/"):])
            with SCAN_LOCK:
                t = SCAN_TASKS.get(task_id)
                if not t:
                    return self._send_json(404, {"error": "未找到任务"})
                if not is_admin and t.get("triggered_by") != cur_user.get("username"):
                    return self._send_json(403, {"error": "无权查看其他用户触发的扫描日志"})
                snap = _serialize_task(t, include_logs=True)
            return self._send_json(200, snap)

        # 托管静态前端 (frontend/dist)
        dist_dir: Path = self.cfg["dist_dir"]
        if dist_dir.is_dir():
            rel = path.lstrip("/") or "index.html"
            candidate = (dist_dir / rel).resolve()
            if candidate.is_relative_to(dist_dir.resolve()) and candidate.is_file():
                return self._send_file(candidate)
            index = dist_dir / "index.html"
            if index.is_file() and not path.startswith("/api/"):
                return self._send_file(index)

        return self._send_json(404, {"error": "Not Found"})

    def do_POST(self) -> None:
        try:
            self._handle_post()
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            try:
                self._send_json(500, {"error": f"服务器内部错误：{type(exc).__name__}: {exc}"})
            except OSError:
                pass

    def _handle_post(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        db: platform_db.PlatformDB = self.cfg["db"]
        client_ip = self._client_ip()

        if path == "/api/auth/login":
            if _login_rate_limited(client_ip):
                return self._send_json(429, {"error": "认证失败次数过多，请 5 分钟后再试"})
            payload = self._read_json_body()
            if payload is None:
                return self._send_json(400, {"error": "无效的 JSON 请求体"})
            username = str(payload.get("username") or "").strip()
            password = str(payload.get("password") or "")
            user = db.authenticate(username, password)
            if not user:
                _record_login_failure(client_ip)
                return self._send_json(401, {"error": "用户名或密码不正确，或账号已停用"})
            _clear_login_failures(client_ip)
            sid = db.create_session(user["id"], ttl_sec=SESSION_TTL_SEC)
            db.record_audit(user, "login", target=user["username"], client_ip=client_ip)
            return self._send_json(
                200,
                {"authenticated": True, "auth_required": True, "user": user},
                extra_headers=[self._cookie_header(sid, SESSION_TTL_SEC)],
            )

        if path == "/api/auth/logout":
            sid = self._session_id_from_cookie()
            cur_user = self._current_user()
            db.revoke_session(sid)
            if cur_user:
                db.record_audit(cur_user, "logout", target=cur_user["username"], client_ip=client_ip)
            return self._send_json(
                200,
                {"authenticated": False},
                extra_headers=[self._cookie_header("", 0)],
            )

        cur_user = self._current_user() if path.startswith("/api/") else None
        if path.startswith("/api/") and cur_user is None:
            return self._send_json(401, {"error": "未登录或会话已过期，请先登录"})
        assert cur_user is not None

        # 个人资料与改密（所有已登录真实账号可用）
        if path == "/api/me/profile":
            if cur_user["id"] == 0:
                return self._send_json(400, {"error": "API 令牌不支持修改个人资料"})
            payload = self._read_json_body()
            if payload is None:
                return self._send_json(400, {"error": "无效的 JSON 请求体"})
            try:
                can_edit_name = cur_user.get("role") != "user"
                updated = db.update_user(
                    cur_user["id"],
                    display_name=payload.get("display_name") if (can_edit_name and "display_name" in payload) else None,
                    email=payload.get("email") if "email" in payload else None,
                    email_notify=payload.get("email_notify") if "email_notify" in payload else None,
                )
            except (ValueError, KeyError) as exc:
                return self._send_json(400, {"error": str(exc)})
            db.record_audit(cur_user, "update_profile", target=cur_user["username"],
                            detail={"email": updated["email"], "email_notify": updated["email_notify"]},
                            client_ip=client_ip)
            return self._send_json(200, {"user": updated})

        if path == "/api/me/password":
            if cur_user["id"] == 0:
                return self._send_json(400, {"error": "API 令牌不支持修改密码"})
            payload = self._read_json_body()
            if payload is None:
                return self._send_json(400, {"error": "无效的 JSON 请求体"})
            try:
                db.change_password(
                    cur_user["id"],
                    str(payload.get("new_password") or ""),
                    old_password=str(payload.get("old_password") or ""),
                    must_change_password=False,
                )
            except (ValueError, KeyError) as exc:
                return self._send_json(400, {"error": str(exc)})
            db.record_audit(cur_user, "change_password", target=cur_user["username"], client_ip=client_ip)
            return self._send_json(200, {"ok": True, "user": db.get_user(cur_user["id"])})

        # 用户管理（superadmin 管理全部角色；admin 仅可管理普通用户 user，禁止创建/修改/删除管理员或超管）
        if path == "/api/users":
            if not self._require_role(cur_user, ("superadmin", "admin")):
                return
            payload = self._read_json_body()
            if payload is None:
                return self._send_json(400, {"error": "无效的 JSON 请求体"})
            req_role = str(payload.get("role") or "user")
            if cur_user.get("role") == "admin" and req_role != "user":
                return self._send_json(403, {"error": "管理员仅可创建普通用户（项目经理）账号"})
            try:
                created = db.create_user(
                    username=str(payload.get("username") or ""),
                    display_name=str(payload.get("display_name") or ""),
                    role=req_role,
                    password=str(payload.get("password") or ""),
                    email=str(payload.get("email") or ""),
                    must_change_password=bool(payload.get("must_change_password", True)),
                    email_notify=str(payload.get("email_notify") or "batch"),
                )
            except ValueError as exc:
                return self._send_json(400, {"error": str(exc)})
            db.record_audit(cur_user, "create_user", target=created["username"],
                            detail={"role": created["role"], "email": created["email"]}, client_ip=client_ip)
            return self._send_json(201, {"user": created})

        if path == "/api/users/preview-from-projects":
            if not self._require_role(cur_user, ("superadmin", "admin")):
                return
            payload = self._read_json_body() or {}
            domain = str(payload.get("email_domain") or "shineyue.com").strip()
            owners = [p.get("owner", "") for p in _load_catalog(_effective_projects_csv(self.cfg), db=db)]
            items = db.preview_users_from_owners(owners, email_domain=domain)
            return self._send_json(200, {"items": items, "email_domain": domain})

        if path == "/api/users/batch-create":
            if not self._require_role(cur_user, ("superadmin", "admin")):
                return
            payload = self._read_json_body()
            if payload is None:
                return self._send_json(400, {"error": "无效的 JSON 请求体"})
            items = payload.get("items") or []
            default_password = str(payload.get("default_password") or "")
            if not isinstance(items, list) or not items:
                return self._send_json(400, {"error": "请至少选择一位要生成的项目经理"})
            if len(default_password) < 6:
                return self._send_json(400, {"error": "初始密码长度不能少于 6 位"})
            if cur_user.get("role") == "admin":
                if any(isinstance(it, dict) and str(it.get("role") or "user") != "user" for it in items):
                    return self._send_json(403, {"error": "管理员仅可批量创建普通用户（项目经理）账号"})
            created_list, skipped_list = [], []
            for entry in items:
                if not isinstance(entry, dict):
                    continue
                try:
                    u = db.create_user(
                        username=str(entry.get("username") or ""),
                        display_name=str(entry.get("display_name") or ""),
                        role=str(entry.get("role") or "user"),
                        password=default_password,
                        email=str(entry.get("email") or ""),
                        must_change_password=True,
                    )
                    created_list.append(u)
                except ValueError as exc:
                    skipped_list.append({"username": entry.get("username"), "display_name": entry.get("display_name"), "reason": str(exc)})
            db.record_audit(cur_user, "batch_create_users", target=f"{len(created_list)} users",
                            detail={"created": [u["username"] for u in created_list], "skipped": len(skipped_list)},
                            client_ip=client_ip)
            return self._send_json(200, {"created": created_list, "skipped": skipped_list})

        if path.startswith("/api/users/"):
            if not self._require_role(cur_user, ("superadmin", "admin")):
                return
            segs = [urllib.parse.unquote(s) for s in path[len("/api/users/"):].split("/") if s]
            if len(segs) != 2 or not segs[0].isdigit():
                return self._send_json(400, {"error": "无效的用户操作路径"})
            target_uid = int(segs[0])
            action = segs[1]
            payload = self._read_json_body() or {}
            target_u = db.get_user(target_uid)
            if not target_u:
                return self._send_json(404, {"error": "用户不存在"})
            if cur_user.get("role") == "admin":
                if target_u.get("role") != "user":
                    return self._send_json(403, {"error": "管理员无权操作超级管理员或其他管理员账号"})
                if action == "update" and "role" in payload and payload.get("role") != "user":
                    return self._send_json(403, {"error": "管理员无权将普通用户提权为管理员或超级管理员"})
            try:
                if action == "update":
                    updated = db.update_user(
                        target_uid,
                        display_name=payload.get("display_name") if "display_name" in payload else None,
                        role=payload.get("role") if "role" in payload else None,
                        email=payload.get("email") if "email" in payload else None,
                        is_active=payload.get("is_active") if "is_active" in payload else None,
                        email_notify=payload.get("email_notify") if "email_notify" in payload else None,
                    )
                    db.record_audit(cur_user, "update_user", target=updated["username"],
                                    detail={"role": updated["role"], "is_active": updated["is_active"], "email": updated["email"]},
                                    client_ip=client_ip)
                    return self._send_json(200, {"user": updated})
                if action == "reset-password":
                    db.change_password(
                        target_uid,
                        str(payload.get("new_password") or ""),
                        must_change_password=bool(payload.get("must_change_password", True)),
                    )
                    db.revoke_user_sessions(target_uid)
                    db.record_audit(cur_user, "reset_password", target=target_u["username"], client_ip=client_ip)
                    return self._send_json(200, {"ok": True})
                if action == "delete":
                    db.delete_user(target_uid, actor_id=cur_user["id"])
                    db.record_audit(cur_user, "delete_user", target=target_u["username"],
                                    client_ip=client_ip)
                    return self._send_json(200, {"ok": True})
            except KeyError as exc:
                return self._send_json(404, {"error": str(exc)})
            except ValueError as exc:
                return self._send_json(400, {"error": str(exc)})
            return self._send_json(404, {"error": "未知的用户操作"})

        # 项目管理 CRUD / Git 分支探测 / CSV 导入 / 代码量刷新 / 长期未维护阈值（superadmin + admin）
        if path == "/api/projects":
            if not self._require_role(cur_user, ("superadmin", "admin")):
                return
            payload = self._read_json_body()
            if payload is None:
                return self._send_json(400, {"error": "无效的 JSON 请求体"})
            managed_csv = _managed_projects_csv(self.cfg["output_dir"])
            try:
                created = db.upsert_project(payload, create_only=True, managed_csv=managed_csv)
            except ValueError as exc:
                return self._send_json(400, {"error": str(exc)})
            db.record_audit(cur_user, "create_project", target=created["project_id"],
                            detail={"branch": created["branch"], "owner": created["owner"]}, client_ip=client_ip)
            return self._send_json(201, {"project": created})

        if path == "/api/projects/probe-git":
            if not self._require_role(cur_user, ("superadmin", "admin")):
                return
            payload = self._read_json_body()
            if payload is None:
                return self._send_json(400, {"error": "无效的 JSON 请求体"})
            try:
                rt_creds = _runtime_git_creds_file(self.cfg["output_dir"])
                branch_str = str(payload.get("branch") or "").strip()
                vcs_type_str = str(payload.get("vcs_type") or "").strip()
                res = platform_db.probe_git_remote(
                    str(payload.get("git_url") or ""),
                    branch=branch_str,
                    credential_file=rt_creds if rt_creds.is_file() else _base_git_creds_file(),
                    vcs_type=vcs_type_str,
                )
            except ValueError as exc:
                return self._send_json(400, {"error": str(exc)})
            pid_opt = str(payload.get("project_id") or "").strip()
            if pid_opt and _is_safe_segment(pid_opt) and db.get_project(pid_opt):
                is_ok = bool(res["ok"] and res["branch_exists"])
                err_msg = "" if is_ok else (res["error"] or f"远端未找到分支「{branch_str}」")
                db.update_project_git_check(pid_opt, ok=is_ok, error=err_msg)
            return self._send_json(200, res)

        if path == "/api/projects/batch-status":
            if not self._require_role(cur_user, ("superadmin", "admin")):
                return
            payload = self._read_json_body()
            if payload is None:
                return self._send_json(400, {"error": "无效的 JSON 请求体"})
            raw_ids = payload.get("project_ids")
            if not isinstance(raw_ids, list) or not raw_ids:
                return self._send_json(400, {"error": "请至少选择一个项目"})
            pid_list = [str(x).strip() for x in raw_ids if _is_safe_segment(str(x).strip())]
            managed_csv = _managed_projects_csv(self.cfg["output_dir"])
            try:
                res = db.batch_update_project_status(
                    pid_list, str(payload.get("status") or ""), managed_csv=managed_csv
                )
            except ValueError as exc:
                return self._send_json(400, {"error": str(exc)})
            db.record_audit(cur_user, "batch_update_project_status", target=f"{res['updated']}个->{res['status']}",
                            detail={"project_ids": res["project_ids"][:20]}, client_ip=client_ip)
            return self._send_json(200, res)

        if path == "/api/projects/batch-update":
            if not self._require_role(cur_user, ("superadmin", "admin")):
                return
            payload = self._read_json_body()
            if payload is None:
                return self._send_json(400, {"error": "无效的 JSON 请求体"})
            raw_ids = payload.get("project_ids")
            if not isinstance(raw_ids, list) or not raw_ids:
                return self._send_json(400, {"error": "请至少选择一个项目"})
            pid_list = [str(x).strip() for x in raw_ids if _is_safe_segment(str(x).strip())]
            dept = str(payload["department"]) if "department" in payload and payload["department"] is not None else None
            owner = str(payload["owner"]) if "owner" in payload and payload["owner"] is not None else None
            owner_mode = str(payload.get("owner_mode") or "replace").strip()
            managed_csv = _managed_projects_csv(self.cfg["output_dir"])
            try:
                res = db.batch_update_projects_meta(
                    pid_list,
                    department=dept,
                    owner=owner,
                    owner_mode=owner_mode,
                    managed_csv=managed_csv,
                )
            except ValueError as exc:
                return self._send_json(400, {"error": str(exc)})
            db.record_audit(
                cur_user,
                "batch_update_projects_meta",
                target=f"{res['updated']}个项目",
                detail={"department": dept, "owner": owner, "owner_mode": owner_mode},
                client_ip=client_ip,
            )
            return self._send_json(200, res)

        if path == "/api/issues/triage":
            payload = self._read_json_body()
            if payload is None:
                return self._send_json(400, {"error": "无效的 JSON 请求体"})
            pid = str(payload.get("project_id") or "").strip()
            if not pid or not _is_safe_segment(pid):
                return self._send_json(400, {"error": "无效的 project_id"})
            allowed_pids = _allowed_pids_for_user(cur_user, _effective_projects_csv(self.cfg), db=db)
            if allowed_pids is not None and pid not in allowed_pids:
                return self._send_json(403, {"error": "无权操作非本人负责项目的问题状态"})
            fp = str(payload.get("fingerprint") or "").strip()
            if not fp:
                fp = platform_db.compute_issue_fingerprint(
                    str(payload.get("item_id") or ""),
                    str(payload.get("title") or ""),
                    str(payload.get("evidence_text") or ""),
                )
            try:
                saved = db.upsert_issue_triage(
                    project_id=pid,
                    fingerprint=fp,
                    status=str(payload.get("status") or "open"),
                    reason=str(payload.get("reason") or ""),
                    item_id=str(payload.get("item_id") or ""),
                    level=str(payload.get("level") or ""),
                    title=str(payload.get("title") or ""),
                    evidence_text=str(payload.get("evidence_text") or ""),
                    actor=cur_user,
                )
            except ValueError as exc:
                return self._send_json(400, {"error": str(exc)})
            db.record_audit(
                cur_user,
                "triage_issue",
                target=f"{pid}:{saved['item_id'] or fp}",
                detail={"status": saved["status"], "reason": saved["reason"][:120]},
                client_ip=client_ip,
            )
            return self._send_json(200, {"triage": saved})

        if path == "/api/projects/probe-all":
            if not self._require_role(cur_user, ("superadmin", "admin")):
                return
            payload = self._read_json_body() or {}
            pids = payload.get("project_ids")
            pid_list = [str(x) for x in pids if _is_safe_segment(str(x))] if isinstance(pids, list) and pids else None
            only_active = bool(payload.get("only_active", True))
            res = _probe_all_projects_git(self.cfg["output_dir"], db, project_ids=pid_list, only_active=only_active)
            db.record_audit(cur_user, "probe_all_projects_git", target=f"{res['ok']}/{res['total']}",
                            detail={"failed": res["failed"]}, client_ip=client_ip)
            return self._send_json(200, res)

        if path == "/api/projects/import":
            if not self._require_role(cur_user, ("superadmin", "admin")):
                return
            payload = self._read_json_body()
            if payload is None:
                return self._send_json(400, {"error": "无效的 JSON 请求体"})
            managed_csv = _managed_projects_csv(self.cfg["output_dir"])
            try:
                res = db.import_projects_csv(
                    str(payload.get("csv_text") or ""),
                    mode=str(payload.get("mode") or "upsert"),
                    managed_csv=managed_csv,
                )
            except ValueError as exc:
                return self._send_json(400, {"error": str(exc)})
            db.record_audit(cur_user, "import_projects", target=str(payload.get("mode") or "upsert"),
                            detail={"created": res["created"], "updated": res["updated"], "errors": len(res["errors"])},
                            client_ip=client_ip)
            return self._send_json(200, res)

        if path == "/api/projects/refresh-metrics":
            if not self._require_role(cur_user, ("superadmin", "admin")):
                return
            payload = self._read_json_body() or {}
            pids = payload.get("project_ids")
            pid_list = [str(x) for x in pids if _is_safe_segment(str(x))] if isinstance(pids, list) and pids else None
            res = _refresh_projects_metrics(self.cfg["output_dir"], self.cfg["settings_path"], db, project_ids=pid_list)
            db.record_audit(cur_user, "refresh_metrics", target=f"{res['updated']}/{res['scanned']}",
                            detail=res, client_ip=client_ip)
            return self._send_json(200, res)

        if path == "/api/projects/stale-thresholds":
            if not self._require_role(cur_user, ("superadmin", "admin")):
                return
            payload = self._read_json_body()
            if payload is None:
                return self._send_json(400, {"error": "无效的 JSON 请求体"})
            try:
                saved = db.set_stale_thresholds(payload.get("warn_days", 90), payload.get("critical_days", 180))
            except ValueError as exc:
                return self._send_json(400, {"error": str(exc)})
            db.record_audit(cur_user, "update_stale_thresholds", target="stale_thresholds",
                            detail=saved, client_ip=client_ip)
            return self._send_json(200, {"stale_thresholds": saved})

        if path.startswith("/api/projects/"):
            if not self._require_role(cur_user, ("superadmin", "admin")):
                return
            segs = [urllib.parse.unquote(s) for s in path[len("/api/projects/"):].split("/") if s]
            if len(segs) != 2 or not _is_safe_segment(segs[0]):
                return self._send_json(400, {"error": "无效的项目操作路径"})
            target_pid, action = segs[0], segs[1]
            managed_csv = _managed_projects_csv(self.cfg["output_dir"])
            try:
                if action == "update":
                    payload = self._read_json_body()
                    if payload is None:
                        return self._send_json(400, {"error": "无效的 JSON 请求体"})
                    existing = db.get_project(target_pid)
                    if not existing:
                        return self._send_json(404, {"error": f"项目不存在：{target_pid}"})
                    merged = dict(existing)
                    merged.update({k: v for k, v in payload.items() if k in platform_db.PROJECT_CSV_FIELDS})
                    merged["project_id"] = target_pid
                    updated = db.upsert_project(merged, create_only=False, managed_csv=managed_csv)
                    db.record_audit(cur_user, "update_project", target=target_pid,
                                    detail={"branch": updated["branch"], "owner": updated["owner"], "status": updated["status"]},
                                    client_ip=client_ip)
                    return self._send_json(200, {"project": updated})
                if action == "delete":
                    deleted = db.delete_project(target_pid, managed_csv=managed_csv)
                    db.record_audit(cur_user, "delete_project", target=target_pid,
                                    detail={"project_name": deleted.get("project_name")}, client_ip=client_ip)
                    return self._send_json(200, {"ok": True, "project_id": target_pid})
            except KeyError as exc:
                return self._send_json(404, {"error": str(exc)})
            except ValueError as exc:
                return self._send_json(400, {"error": str(exc)})
            return self._send_json(404, {"error": "未知的项目操作"})

        # 提示词在线配置与版本回滚（superadmin + admin）
        if path == "/api/ledger/sync":
            if not self._require_role(cur_user, ("superadmin", "admin")):
                return
            sync_res = _sync_runs_to_ledger(
                self.cfg["output_dir"], self.cfg["checklist"], _effective_projects_csv(self.cfg), db, force=True
            )
            db.record_audit(cur_user, "sync_ledger", target="audit_ledger", detail=sync_res, client_ip=client_ip)
            return self._send_json(200, sync_res)

        if path == "/api/ledger/import":
            if not self._require_role(cur_user, ("superadmin", "admin")):
                return
            payload = self._read_json_body(max_bytes=12_582_912)
            if payload is None:
                return self._send_json(400, {"error": "无效的导入请求或文件超过 10MB 限制"})
            target_batch = str(payload.get("batch") or "").strip()
            if not target_batch:
                return self._send_json(400, {"error": "请先选择要批量修改的目标检查批次"})
            filename = str(payload.get("filename") or "").strip()
            content_b64 = str(payload.get("content_base64") or "").strip()
            csv_text = payload.get("csv_text")
            headers: list[str] = []
            rows: list[list[str]] = []
            try:
                if content_b64:
                    if "," in content_b64 and content_b64.startswith("data:"):
                        content_b64 = content_b64.split(",", 1)[1]
                    raw_bytes = base64.b64decode(content_b64)
                    if filename.lower().endswith(".xlsx") or raw_bytes[:2] == b"PK":
                        headers, rows = xlsx_export.parse_xlsx_bytes(raw_bytes)
                    else:
                        text_decoded = None
                        for enc in ("utf-8-sig", "gb18030", "utf-8"):
                            try:
                                text_decoded = raw_bytes.decode(enc)
                                break
                            except UnicodeDecodeError:
                                continue
                        if text_decoded is None:
                            raise ValueError("无法识别 CSV 文件编码，请使用 UTF-8 或 GBK/Excel 格式")
                        parsed = list(csv.reader(io.StringIO(text_decoded)))
                        if parsed:
                            headers, rows = parsed[0], parsed[1:]
                elif isinstance(csv_text, str) and csv_text.strip():
                    parsed = list(csv.reader(io.StringIO(csv_text.lstrip("\ufeff"))))
                    if parsed:
                        headers, rows = parsed[0], parsed[1:]
                else:
                    return self._send_json(400, {"error": "请上传 .xlsx 或 .csv 台账文件"})
            except ValueError as exc:
                return self._send_json(400, {"error": str(exc)})
            except Exception as exc:
                return self._send_json(400, {"error": f"解析导入文件失败：{exc}"})

            if not headers or not rows:
                return self._send_json(400, {"error": "导入文件为空或缺少有效数据行"})

            effective_csv = _effective_projects_csv(self.cfg)
            _sync_runs_to_ledger(self.cfg["output_dir"], self.cfg["checklist"], effective_csv, db, force=False)
            post_allowed_pids = _allowed_pids_for_user(cur_user, effective_csv, db=db)
            try:
                res = db.bulk_import_ledger_batch(
                    headers,
                    rows,
                    target_batch=target_batch,
                    allowed_pids=post_allowed_pids,
                    updated_by=cur_user.get("display_name") or cur_user.get("username", ""),
                )
            except ValueError as exc:
                return self._send_json(400, {"error": str(exc)})
            db.record_audit(
                cur_user,
                "import_ledger",
                target=f"batch:{target_batch}",
                detail={"filename": filename, "updated": res["updated"], "unchanged": res["unchanged"], "skipped": res["skipped"]},
                client_ip=client_ip,
            )
            return self._send_json(200, res)

        if path == "/api/ledger/batch-delete":
            if not self._require_role(cur_user, ("superadmin", "admin")):
                return
            payload = self._read_json_body()
            if payload is None or not isinstance(payload.get("ids"), list):
                return self._send_json(400, {"error": "请提供要删除的台账记录 ID 列表"})
            raw_ids = payload.get("ids") or []
            try:
                entry_ids = [int(x) for x in raw_ids]
            except (TypeError, ValueError):
                return self._send_json(400, {"error": "台账记录 ID 格式无效"})
            if not entry_ids:
                return self._send_json(400, {"error": "请至少选择一条台账记录"})
            res = db.delete_ledger_entries(
                entry_ids,
                deleted_by=cur_user.get("display_name") or cur_user.get("username", ""),
            )
            db.record_audit(
                cur_user,
                "batch_delete_ledger",
                target=f"audit_ledger:{len(res['ids'])}",
                detail=res,
                client_ip=client_ip,
            )
            return self._send_json(200, res)

        if path.startswith("/api/ledger/"):
            segs = [urllib.parse.unquote(s) for s in path[len("/api/ledger/"):].split("/") if s]
            if len(segs) == 2 and segs[1] == "delete":
                if not self._require_role(cur_user, ("superadmin", "admin")):
                    return
                try:
                    entry_id = int(segs[0])
                except ValueError:
                    return self._send_json(400, {"error": "无效的台账记录 ID"})
                existing = db.get_ledger_entry(entry_id)
                if existing is None:
                    return self._send_json(404, {"error": "未找到该台账记录"})
                res = db.delete_ledger_entries(
                    [entry_id],
                    deleted_by=cur_user.get("display_name") or cur_user.get("username", ""),
                )
                db.record_audit(
                    cur_user,
                    "delete_ledger",
                    target=f"ledger#{entry_id}:{existing['project_id']}",
                    detail={"project_id": existing["project_id"], "level": existing["level"], "title": existing["title"]},
                    client_ip=client_ip,
                )
                return self._send_json(200, {"ok": True, **res})
            if len(segs) == 2 and segs[1] == "update":
                if not self._require_role(cur_user, ("superadmin", "admin")):
                    return
                try:
                    entry_id = int(segs[0])
                except ValueError:
                    return self._send_json(400, {"error": "无效的台账记录 ID"})
                existing = db.get_ledger_entry(entry_id)
                if existing is None:
                    return self._send_json(404, {"error": "未找到该台账记录"})
                post_allowed_pids = _allowed_pids_for_user(cur_user, _effective_projects_csv(self.cfg), db=db)
                if post_allowed_pids is not None and existing["project_id"] not in post_allowed_pids:
                    return self._send_json(403, {"error": "普通用户仅可维护自己负责项目的台账记录"})
                payload = self._read_json_body()
                if payload is None:
                    return self._send_json(400, {"error": "无效的 JSON 请求体"})
                try:
                    updated = db.update_ledger_entry(
                        entry_id,
                        need_fix=payload.get("need_fix") if "need_fix" in payload else None,
                        planned_due_date=payload.get("planned_due_date") if "planned_due_date" in payload else None,
                        is_fixed=payload.get("is_fixed") if "is_fixed" in payload else None,
                        actual_fix_date=payload.get("actual_fix_date") if "actual_fix_date" in payload else None,
                        remark=payload.get("remark") if "remark" in payload else None,
                        updated_by=cur_user.get("display_name") or cur_user.get("username", ""),
                    )
                except ValueError as exc:
                    return self._send_json(400, {"error": str(exc)})
                db.record_audit(
                    cur_user,
                    "update_ledger",
                    target=f"ledger#{entry_id}:{existing['project_id']}",
                    detail={k: payload.get(k) for k in ("need_fix", "planned_due_date", "is_fixed", "actual_fix_date", "remark") if k in payload},
                    client_ip=client_ip,
                )
                return self._send_json(200, {"item": updated})
            return self._send_json(404, {"error": "未知的台账操作"})

        if path.startswith("/api/prompts/"):
            if not self._require_role(cur_user, ("superadmin", "admin")):
                return
            segs = [urllib.parse.unquote(s) for s in path[len("/api/prompts/"):].split("/") if s]
            if len(segs) != 2 or segs[0] not in platform_db.PROMPT_KEYS:
                return self._send_json(400, {"error": "无效的提示词操作路径"})
            pkey, action = segs[0], segs[1]
            pdir = _prompts_dir(self.cfg["output_dir"])
            payload = self._read_json_body() or {}
            try:
                if action == "save":
                    saved = db.save_prompt(
                        pkey,
                        str(payload.get("content") or ""),
                        updated_by=cur_user.get("username", ""),
                        note=str(payload.get("note") or ""),
                        prompts_dir=pdir,
                    )
                    db.record_audit(cur_user, "save_prompt", target=f"{pkey}@v{saved['version']}",
                                    detail={"note": saved["note"], "length": len(saved["content"])},
                                    client_ip=client_ip)
                    return self._send_json(200, {"prompts": _build_prompts_payload(db)})
                if action == "rollback":
                    vid = int(payload.get("version_id") or 0)
                    saved = db.rollback_prompt(pkey, vid, updated_by=cur_user.get("username", ""), prompts_dir=pdir)
                    db.record_audit(cur_user, "rollback_prompt", target=f"{pkey}@v{saved['version']}",
                                    detail={"source_version_id": vid}, client_ip=client_ip)
                    return self._send_json(200, {"prompts": _build_prompts_payload(db)})
                if action == "reset":
                    db.reset_prompt(pkey, prompts_dir=pdir)
                    db.record_audit(cur_user, "reset_prompt", target=pkey, client_ip=client_ip)
                    return self._send_json(200, {"prompts": _build_prompts_payload(db)})
            except KeyError as exc:
                return self._send_json(404, {"error": str(exc)})
            except (ValueError, TypeError) as exc:
                return self._send_json(400, {"error": str(exc)})
            return self._send_json(404, {"error": "未知的提示词操作"})

        # 超级管理员（运维）专属配置：模型 / 运行环境变量 / Git 账号凭据
        if path == "/api/ops/model":
            if not self._require_role(cur_user, ("superadmin",)):
                return
            payload = self._read_json_body()
            if payload is None:
                return self._send_json(400, {"error": "无效的 JSON 请求体"})
            existing_env, _ = _read_effective_model_env(self.cfg["output_dir"], self.cfg["settings_path"])
            next_env = dict(existing_env)
            for k in ("OPENAI_BASE_URL", "OPENAI_MODEL", "OPENAI_CONTEXT_WINDOW", "OPENAI_MAX_OUTPUT_TOKENS",
                      "DEEPSEEK_BASE_URL", "DEEPSEEK_MODEL"):
                if k in payload:
                    val = str(payload.get(k) or "").strip()
                    if val:
                        next_env[k] = val
                    else:
                        next_env.pop(k, None)
            # 密钥字段留空表示保持原有密钥不变；传入明确值则覆盖
            for secret_k in ("OPENAI_API_KEY", "DEEPSEEK_API_KEY"):
                val = str(payload.get(secret_k) or "").strip()
                if val:
                    next_env[secret_k] = val
                elif payload.get(f"clear_{secret_k}"):
                    next_env.pop(secret_k, None)
            try:
                platform_db.write_env_file(_runtime_model_env_file(self.cfg["output_dir"]), next_env)
            except ValueError as exc:
                return self._send_json(400, {"error": str(exc)})
            db.record_audit(cur_user, "update_model_config", target="model.runtime.env",
                            detail={"OPENAI_BASE_URL": next_env.get("OPENAI_BASE_URL", ""),
                                    "OPENAI_MODEL": next_env.get("OPENAI_MODEL", "")},
                            client_ip=client_ip)
            return self._send_json(200, _build_ops_config(self.cfg["output_dir"], self.cfg["settings_path"], db))

        if path == "/api/ops/test-model":
            if not self._require_role(cur_user, ("superadmin",)):
                return
            payload = self._read_json_body() or {}
            existing_env, _ = _read_effective_model_env(self.cfg["output_dir"], self.cfg["settings_path"])
            base_url = str(payload.get("OPENAI_BASE_URL") or existing_env.get("OPENAI_BASE_URL") or "").strip()
            model = str(payload.get("OPENAI_MODEL") or existing_env.get("OPENAI_MODEL") or "").strip()
            api_key = str(payload.get("OPENAI_API_KEY") or "").strip() or existing_env.get("OPENAI_API_KEY", "")
            try:
                res = platform_db.test_openai_endpoint(base_url, model, api_key)
            except ValueError as exc:
                return self._send_json(400, {"error": str(exc)})
            return self._send_json(200, res)

        if path == "/api/ops/runtime":
            if not self._require_role(cur_user, ("superadmin",)):
                return
            payload = self._read_json_body()
            if payload is None:
                return self._send_json(400, {"error": "无效的 JSON 请求体"})
            validated: dict = {}
            int_limits = {
                "max_parallel": (1, 32),
                "max_model_concurrency": (1, 32),
                "per_project_timeout_sec": (60, 28800),
                "timeout_small_sec": (60, 28800),
                "timeout_medium_sec": (60, 28800),
                "timeout_large_sec": (60, 28800),
                "batch_timeout_sec": (300, 604800),
            }
            for k, (lo, hi) in int_limits.items():
                if k in payload and payload[k] is not None and str(payload[k]).strip() != "":
                    try:
                        v = int(payload[k])
                    except (TypeError, ValueError):
                        return self._send_json(400, {"error": f"{k} 必须为整数"})
                    if v < lo or v > hi:
                        return self._send_json(400, {"error": f"{k} 需在 {lo}–{hi} 之间"})
                    validated[k] = v
            for k in ("fast_mode", "fast_skip_lizard", "adaptive_timeout", "summary_enabled"):
                if k in payload:
                    validated[k] = bool(payload[k])
            if "validation_mode" in payload:
                vm = str(payload["validation_mode"] or "lenient").strip().lower()
                if vm not in ("lenient", "strict"):
                    return self._send_json(400, {"error": "validation_mode 仅支持 lenient 或 strict"})
                validated["validation_mode"] = vm
            for k in ("scanner_image", "model_network", "semgrep_rules_dir"):
                if k in payload:
                    val = str(payload[k] or "").strip()
                    if any(ch.isspace() for ch in val):
                        return self._send_json(400, {"error": f"{k} 不能包含空白字符"})
                    if k == "semgrep_rules_dir" and val and not Path(val).is_absolute():
                        return self._send_json(400, {"error": "semgrep_rules_dir 必须为容器内绝对路径"})
                    validated[k] = val
            ov_file = _runtime_overrides_file(self.cfg["output_dir"])
            ov_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = ov_file.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(validated, ensure_ascii=False, indent=2), encoding="utf-8")
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, ov_file)
            db.record_audit(cur_user, "update_runtime_config", target="runtime_overrides.json",
                            detail=validated, client_ip=client_ip)
            return self._send_json(200, _build_ops_config(self.cfg["output_dir"], self.cfg["settings_path"], db))

        if path == "/api/ops/git-credentials":
            if not self._require_role(cur_user, ("superadmin",)):
                return
            payload = self._read_json_body()
            if payload is None:
                return self._send_json(400, {"error": "无效的 JSON 请求体"})
            try:
                created = db.upsert_git_credential(
                    payload,
                    runtime_file=_runtime_git_creds_file(self.cfg["output_dir"]),
                    base_file=_base_git_creds_file(),
                )
            except ValueError as exc:
                return self._send_json(400, {"error": str(exc)})
            db.record_audit(cur_user, "create_git_credential", target=f"{created['protocol']}://{created['host']}{created['path_prefix']}",
                            detail={"username": created["username"], "label": created["label"]}, client_ip=client_ip)
            return self._send_json(201, {"credential": created, "git_credentials": db.list_git_credentials(include_secret=False)})

        if path.startswith("/api/ops/git-credentials/"):
            if not self._require_role(cur_user, ("superadmin",)):
                return
            segs = [urllib.parse.unquote(s) for s in path[len("/api/ops/git-credentials/"):].split("/") if s]
            if len(segs) != 2 or not segs[0].isdigit():
                return self._send_json(400, {"error": "无效的 Git 账号操作路径"})
            cid, action = int(segs[0]), segs[1]
            rt_file = _runtime_git_creds_file(self.cfg["output_dir"])
            base_file = _base_git_creds_file()
            try:
                if action == "update":
                    payload = self._read_json_body()
                    if payload is None:
                        return self._send_json(400, {"error": "无效的 JSON 请求体"})
                    updated = db.upsert_git_credential(payload, cred_id=cid, runtime_file=rt_file, base_file=base_file)
                    db.record_audit(cur_user, "update_git_credential", target=f"{updated['protocol']}://{updated['host']}{updated['path_prefix']}",
                                    detail={"username": updated["username"], "is_active": updated["is_active"]}, client_ip=client_ip)
                    return self._send_json(200, {"credential": updated, "git_credentials": db.list_git_credentials(include_secret=False)})
                if action == "delete":
                    deleted = db.delete_git_credential(cid, runtime_file=rt_file, base_file=base_file)
                    db.record_audit(cur_user, "delete_git_credential", target=f"{deleted['protocol']}://{deleted['host']}{deleted['path_prefix']}",
                                    detail={"username": deleted["username"]}, client_ip=client_ip)
                    return self._send_json(200, {"ok": True, "git_credentials": db.list_git_credentials(include_secret=False)})
            except KeyError as exc:
                return self._send_json(404, {"error": str(exc)})
            except ValueError as exc:
                return self._send_json(400, {"error": str(exc)})
            return self._send_json(404, {"error": "未知的 Git 账号操作"})

        if path == "/api/ops/storage/cleanup":
            if not self._require_role(cur_user, ("superadmin",)):
                return
            payload = self._read_json_body()
            if payload is None:
                return self._send_json(400, {"error": "无效的 JSON 请求体"})
            action = str(payload.get("action") or "").strip()
            try:
                if action == "clean_inactive_repos":
                    result = _cleanup_inactive_repos(self.cfg["output_dir"], self.cfg["settings_path"], db)
                    db.record_audit(cur_user, "cleanup_inactive_repos", target=f"{result['removed_count']}个仓库",
                                    detail={"freed_bytes": result["freed_bytes"]}, client_ip=client_ip)
                elif action == "prune_runs":
                    policy = db.get_retention_policy()
                    kd = int(payload.get("keep_days", policy["keep_days"]))
                    kl = int(payload.get("keep_latest", policy["keep_latest"]))
                    result = _prune_old_runs(self.cfg["output_dir"], kd, kl)
                    db.record_audit(cur_user, "prune_old_runs", target=f"{result['removed_count']}个批次",
                                    detail={"keep_days": kd, "keep_latest": kl, "freed_bytes": result["freed_bytes"]},
                                    client_ip=client_ip)
                elif action == "save_policy":
                    saved_policy = db.set_retention_policy(
                        int(payload.get("keep_days", 90)),
                        int(payload.get("keep_latest", 30)),
                    )
                    result = {"retention_policy": saved_policy}
                    db.record_audit(cur_user, "update_retention_policy", target="storage_retention_policy",
                                    detail=saved_policy, client_ip=client_ip)
                else:
                    return self._send_json(400, {"error": "未知的存储操作类型"})
            except (ValueError, TypeError) as exc:
                return self._send_json(400, {"error": str(exc)})
            overview_st = _build_storage_overview(self.cfg["output_dir"], self.cfg["settings_path"], db)
            return self._send_json(200, {"result": result, "storage": overview_st})

        # SMTP 邮件投递配置（仅 superadmin）
        if path == "/api/ops/smtp":
            if not self._require_role(cur_user, ("superadmin",)):
                return
            payload = self._read_json_body()
            if payload is None:
                return self._send_json(400, {"error": "无效的 JSON 请求体"})
            try:
                saved = db.save_smtp_config(payload)
            except ValueError as exc:
                return self._send_json(400, {"error": str(exc)})
            db.record_audit(cur_user, "update_smtp_config", target=saved.get("host", ""),
                            detail={"enabled": saved["enabled"], "port": saved["port"],
                                    "security": saved["security"], "attachment_format": saved["attachment_format"]},
                            client_ip=client_ip)
            return self._send_json(200, {"smtp": saved})

        if path == "/api/ops/smtp/test":
            if not self._require_role(cur_user, ("superadmin",)):
                return
            payload = self._read_json_body()
            if payload is None:
                return self._send_json(400, {"error": "无效的 JSON 请求体"})
            to_email = str(payload.get("to_email") or "").strip()
            override = {k: v for k, v in payload.items() if k != "to_email"}
            try:
                res = mailer.send_test_email(db, to_email, override_cfg=override or None)
            except ValueError as exc:
                return self._send_json(400, {"error": str(exc)})
            db.record_audit(cur_user, "test_smtp_email", target=to_email,
                            detail={"ok": res["ok"], "elapsed_ms": res["elapsed_ms"]}, client_ip=client_ip)
            return self._send_json(200, res)

        # 邮件失败一键重试（superadmin + admin）
        if path.startswith("/api/email-logs/") and path.endswith("/retry"):
            if not self._require_role(cur_user, ("superadmin", "admin")):
                return
            raw_id = path[len("/api/email-logs/"):-len("/retry")].strip("/")
            if not raw_id.isdigit():
                return self._send_json(400, {"error": "无效的邮件日志 ID"})
            log_item = db.get_email_log(int(raw_id))
            if not log_item:
                return self._send_json(404, {"error": "未找到该邮件投递记录"})
            if log_item["recipient_type"] == "test":
                try:
                    t_res = mailer.send_test_email(db, log_item["recipient_email"])
                except ValueError as exc:
                    return self._send_json(400, {"error": str(exc)})
                return self._send_json(200, {
                    "ok": t_res["ok"], "sent": 1 if t_res["ok"] else 0,
                    "failed": 0 if t_res["ok"] else 1, "skipped": 0, "details": [],
                    "skipped_reason": t_res.get("error", ""),
                })
            res = mailer.dispatch_batch_emails(
                self.cfg["output_dir"], log_item["run_date"], log_item["run_id"], db,
                force=True, only_email=log_item["recipient_email"], only_type=log_item["recipient_type"],
            )
            db.record_audit(cur_user, "retry_email", target=log_item["recipient_email"],
                            detail={"run": f"{log_item['run_date']}/{log_item['run_id']}", "sent": res["sent"], "failed": res["failed"]},
                            client_ip=client_ip)
            return self._send_json(200, res)

        # 扫描暂停 / 恢复（superadmin + admin）
        if path == "/api/scans/pause":
            if not self._require_role(cur_user, ("superadmin", "admin")):
                return
            payload = self._read_json_body() or {}
            st = _set_pause_state(self.cfg["output_dir"], True, actor=cur_user, reason=str(payload.get("reason") or ""))
            db.record_audit(cur_user, "pause_scan", target="pause.flag",
                            detail={"reason": st.get("reason")}, client_ip=client_ip)
            return self._send_json(200, st)

        if path == "/api/scans/resume":
            if not self._require_role(cur_user, ("superadmin", "admin")):
                return
            st = _set_pause_state(self.cfg["output_dir"], False, actor=cur_user)
            db.record_audit(cur_user, "resume_scan", target="pause.flag", client_ip=client_ip)
            return self._send_json(200, st)

        if path == "/api/schedule":
            if not self._require_role(cur_user, ("superadmin", "admin")):
                return
            payload = self._read_json_body()
            if payload is None:
                return self._send_json(400, {"error": "无效的 JSON 请求体"})
            res = _update_schedule(self.cfg["output_dir"], payload)
            if res.get("bad_request"):
                return self._send_json(400, {"error": res["error"]})
            db.record_audit(
                cur_user,
                "update_schedule",
                target="schedule.json",
                detail={"plan_count": len(res.get("plans") or []), "next_run_at": res.get("next_run_at")},
                client_ip=client_ip,
            )
            return self._send_json(200, res)

        if path.startswith("/api/runs/") and path.endswith("/delete"):
            inner = path[len("/api/runs/"):-len("/delete")]
            segs = [urllib.parse.unquote(s) for s in inner.split("/") if s]
            if len(segs) != 2 or not all(_is_safe_segment(s) for s in segs):
                return self._send_json(400, {"error": "无效的批次路径"})
            res = _delete_run(self.cfg["output_dir"], segs[0], segs[1], self.cfg["settings_path"], cur_user)
            if res.get("not_found"):
                return self._send_json(404, {"error": res["error"]})
            if res.get("forbidden"):
                return self._send_json(403, {"error": res["error"]})
            if res.get("conflict"):
                return self._send_json(409, {"error": res["error"]})
            db.record_audit(cur_user, "delete_run", target=f"{segs[0]}/{segs[1]}",
                            detail={"triggered_by": res.get("triggered_by"),
                                    "rebuilt_states": res.get("rebuilt_states"),
                                    "cleared_states": res.get("cleared_states")},
                            client_ip=client_ip)
            return self._send_json(200, res)

        if path.startswith("/api/runs/") and path.endswith("/mark-aborted"):
            if not self._require_role(cur_user, ("superadmin", "admin")):
                return
            inner = path[len("/api/runs/"):-len("/mark-aborted")]
            segs = [urllib.parse.unquote(s) for s in inner.split("/") if s]
            if len(segs) != 2 or not all(_is_safe_segment(s) for s in segs):
                return self._send_json(400, {"error": "无效的批次路径"})
            res = _mark_run_aborted(self.cfg["output_dir"], segs[0], segs[1], self.cfg["settings_path"])
            if res.get("not_found"):
                return self._send_json(404, {"error": res["error"]})
            if res.get("conflict"):
                return self._send_json(409, {"error": res["error"]})
            db.record_audit(cur_user, "mark_run_aborted", target=f"{segs[0]}/{segs[1]}", client_ip=client_ip)
            return self._send_json(200, res)

        if path.startswith("/api/runs/") and path.endswith("/send-emails"):
            if not self._require_role(cur_user, ("superadmin", "admin")):
                return
            inner = path[len("/api/runs/"):-len("/send-emails")]
            segs = [urllib.parse.unquote(s) for s in inner.split("/") if s]
            if len(segs) != 2 or not all(_is_safe_segment(s) for s in segs):
                return self._send_json(400, {"error": "无效的批次路径"})
            payload = self._read_json_body() or {}
            res = mailer.dispatch_batch_emails(
                self.cfg["output_dir"], segs[0], segs[1], db,
                force=True,
                only_email=str(payload.get("recipient_email") or "").strip() or None,
            )
            if res.get("skipped_reason") and res["sent"] == 0 and res["failed"] == 0:
                return self._send_json(400, {"error": res["skipped_reason"]})
            db.record_audit(cur_user, "send_batch_emails", target=f"{segs[0]}/{segs[1]}",
                            detail={"sent": res["sent"], "failed": res["failed"], "skipped": res["skipped"]},
                            client_ip=client_ip)
            return self._send_json(200, res)

        if path == "/api/reports/batch-export":
            payload = self._read_json_body()
            if payload is None:
                return self._send_json(400, {"error": "无效的 JSON 请求体"})
            effective_csv = _effective_projects_csv(self.cfg)
            allowed_pids = _allowed_pids_for_user(cur_user, effective_csv, db=db)
            scope_p = str(payload.get("scope") or "batch").strip().lower()
            d_p = str(payload.get("date") or "").strip()
            r_p = str(payload.get("run_id") or "").strip()
            fmt_p = str(payload.get("format") or "docx").strip().lower()
            lv_p = str(payload.get("level") or "").strip()
            pg_list = payload.get("project_groups") if isinstance(payload.get("project_groups"), list) else []
            pid_list = payload.get("project_ids") if isinstance(payload.get("project_ids"), list) else []
            zip_bytes, meta_out, err_msg = _build_batch_export_zip(
                self.cfg["output_dir"],
                self.cfg["checklist"],
                effective_csv,
                db,
                scope=scope_p,
                date_str=d_p,
                run_id=r_p,
                project_groups=[str(x) for x in pg_list],
                project_ids=[str(x) for x in pid_list],
                fmt=fmt_p,
                level_raw=lv_p,
                allowed_pids=allowed_pids,
            )
            if err_msg or zip_bytes is None:
                return self._send_json(400, {"error": err_msg or "批量导出失败"})
            tag = f"{d_p}_{r_p}" if scope_p == "batch" and d_p and r_p else f"最新报告_{dt.date.today().isoformat()}"
            if meta_out.get("level") and meta_out["level"] != "ALL":
                tag = f"{tag}_{meta_out['level'].replace('_', '-')}"
            fname = f"AI代码审查报告_按项目批量导出_{tag}.zip"
            db.record_audit(cur_user, "batch_export_reports", target=tag, detail=meta_out, client_ip=client_ip)
            return self._send_binary(zip_bytes, "application/zip", fname)

        if path.startswith("/api/runs/") and path.endswith("/summary"):
            if not self._require_role(cur_user, ("superadmin", "admin")):
                return
            inner = path[len("/api/runs/"):-len("/summary")]
            segs = [urllib.parse.unquote(s) for s in inner.split("/") if s]
            if len(segs) != 2 or not all(_is_safe_segment(s) for s in segs):
                return self._send_json(400, {"error": "无效的批次路径"})
            res = _generate_batch_summary_now(
                self.cfg["output_dir"], segs[0], segs[1], _effective_projects_csv(self.cfg)
            )
            if res.get("not_found"):
                return self._send_json(404, {"error": res["error"]})
            db.record_audit(cur_user, "generate_summary", target=f"{segs[0]}/{segs[1]}", client_ip=client_ip)
            return self._send_json(200, res)

        if path.startswith("/api/scans/") and path.endswith("/cancel"):
            task_id = urllib.parse.unquote(path[len("/api/scans/"):-len("/cancel")])
            if cur_user.get("role") == "user":
                with SCAN_LOCK:
                    t = SCAN_TASKS.get(task_id)
                    if not t or t.get("triggered_by") != cur_user.get("username"):
                        return self._send_json(403, {"error": "无权中止其他用户触发的扫描任务"})
            res = _cancel_scan_task(task_id)
            if res.get("not_found"):
                return self._send_json(404, {"error": res["error"]})
            if res.get("conflict"):
                return self._send_json(409, {"error": res["error"]})
            db.record_audit(cur_user, "cancel_scan", target=task_id, client_ip=client_ip)
            return self._send_json(200, res)

        if path != "/api/scans":
            return self._send_json(404, {"error": "Not Found"})
        payload = self._read_json_body()
        if payload is None:
            return self._send_json(400, {"error": "无效的 JSON 请求体"})

        # 普通用户仅允许触发自己负责的项目，禁止全量触发与全局汇总
        effective_csv = _effective_projects_csv(self.cfg)
        if cur_user.get("role") == "user":
            if payload.get("summary_only"):
                return self._send_json(403, {"error": "普通用户无权生成全局汇总报告"})
            only = payload.get("only")
            if not isinstance(only, list) or not only:
                return self._send_json(403, {"error": "普通用户必须勾选指定自己负责的项目进行扫描"})
            allowed = _allowed_pids_for_user(cur_user, effective_csv, db=db) or set()
            forbidden = [str(pid) for pid in only if str(pid) not in allowed]
            if forbidden:
                return self._send_json(403, {"error": f"无权扫描非本人负责的项目：{', '.join(forbidden[:5])}"})
            req_rid = str(payload.get("target_run_id") or "").strip()
            if req_rid:
                req_date = str(payload.get("target_date") or "").strip()
                if not _is_safe_segment(req_rid):
                    return self._send_json(400, {"error": "target_run_id 格式非法"})
                if not req_date:
                    req_date = next(
                        (str(r.get("date") or "") for r in _discover_runs(output_dir) if str(r.get("run_id") or "") == req_rid),
                        "",
                    )
                if not req_date:
                    return self._send_json(400, {"error": f"未找到待重跑的批次：{req_rid}"})
                try:
                    dt.date.fromisoformat(req_date)
                except ValueError:
                    return self._send_json(400, {"error": "target_date 必须是合法的 YYYY-MM-DD 日期"})
                target_file = _resolve_run_file(output_dir, req_date, req_rid)
                target_data = _read_json(target_file) if target_file.is_file() else None
                if not isinstance(target_data, dict):
                    return self._send_json(400, {"error": f"未找到待重跑的批次记录：{req_date}/{req_rid}"})
                existing_pids = {
                    str(rec.get("project_id") or "")
                    for rec in (target_data.get("projects") or [])
                    if isinstance(rec, dict) and rec.get("project_id")
                }
                not_in_batch = [str(pid) for pid in only if str(pid) not in existing_pids]
                if not_in_batch:
                    return self._send_json(403, {"error": f"无权向目标批次注入原本不存在的项目：{', '.join(not_in_batch[:5])}"})

        res = _start_scan_task(
            payload, ROOT, self.cfg["settings_path"], effective_csv,
            output_dir=self.cfg["output_dir"],
            triggered_by=cur_user.get("username", ""),
        )
        if res.get("bad_request"):
            return self._send_json(400, {"error": res["error"]})
        if res.get("conflict"):
            return self._send_json(409, {"error": res["error"]})
        db.record_audit(cur_user, "start_scan", target=res.get("task_id", ""),
                        detail={
                            "only_count": len(payload.get("only") or []),
                            "fast": payload.get("fast"),
                            "target_date": payload.get("target_date") or None,
                            "target_run_id": payload.get("target_run_id") or None,
                        },
                        client_ip=client_ip)
        return self._send_json(202, res)


def main() -> int:
    ap = argparse.ArgumentParser(description="八性代码质量审查平台 · Web API 服务")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8787)
    ap.add_argument("--settings", default=str(ROOT / "config" / "settings.json"))
    ap.add_argument("--projects", default=str(_default_projects_csv(ROOT)))
    ap.add_argument("--data-dir", help="覆盖 output_dir（即包含 reports/ results/ state/ 的目录）")
    ap.add_argument("--token", help="访问认证令牌（也可用环境变量 AUDIT_WEB_TOKEN 设置；留空表示免密）")
    args = ap.parse_args()

    settings_path = Path(args.settings).resolve()
    settings = _read_json(settings_path) or {}
    env_data_dir = os.environ.get("AUDIT_DATA_DIR", "").strip()
    default_output = (
        args.data_dir
        or os.environ.get("AUDIT_OUTPUT_DIR", "").strip()
        or (str(Path(env_data_dir) / "output") if env_data_dir else "")
        or settings.get("output_dir")
        or str(ROOT / "audit-data" / "output")
    )
    output_dir = Path(default_output).resolve()
    projects_csv = Path(args.projects).resolve()
    checklist = scoring.load_checklist()
    dist_dir = (ROOT / "frontend" / "dist").resolve()
    auth_token = (args.token if args.token is not None else os.environ.get("AUDIT_WEB_TOKEN", "")).strip()
    db = platform_db.PlatformDB(output_dir / "state" / "platform.db")
    seeded = db.seed_projects_from_csv(projects_csv, _managed_projects_csv(output_dir))
    if seeded:
        print(f"[web_server] 已从 {projects_csv.name} 初始化导入 {seeded} 个项目到管理端数据库", flush=True)
    db.sync_all_active_prompts(_prompts_dir(output_dir))
    if db.list_git_credentials():
        db.export_git_credentials_file(_runtime_git_creds_file(output_dir), base_file=_base_git_creds_file())
    init_admin = db.ensure_initial_superadmin(legacy_token=auth_token)
    if init_admin:
        init_user, init_pass = init_admin
        if auth_token and not os.environ.get("AUDIT_INIT_ADMIN_PASS"):
            print(
                f"[web_server] 首次初始化超级管理员：用户名={init_user}，初始密码沿用 AUDIT_WEB_TOKEN（请登录后及时修改密码）",
                flush=True,
            )
        elif os.environ.get("AUDIT_INIT_ADMIN_PASS"):
            print(f"[web_server] 首次初始化超级管理员：用户名={init_user}（密码来自 AUDIT_INIT_ADMIN_PASS）", flush=True)
        else:
            print(
                f"[web_server] 首次初始化超级管理员：用户名={init_user}，初始密码={init_pass}（请登录后立即修改密码）",
                flush=True,
            )

    server = ThreadingHTTPServer((args.host, args.port), AuditHandler)
    server.cfg = {  # type: ignore[attr-defined]
        "output_dir": output_dir,
        "settings_path": settings_path,
        "projects_csv": projects_csv,
        "scan_statuses": list(settings.get("scan_statuses", ["在研"])),
        "checklist": checklist,
        "dist_dir": dist_dir,
        "auth_token": auth_token,
        "db": db,
    }
    _hydrate_persisted_tasks(output_dir)
    stop_event = threading.Event()

    def scheduler_worker() -> None:
        while not stop_event.wait(15.0):
            try:
                _schedule_tick(server.cfg)  # type: ignore[attr-defined]
            except Exception as exc:
                print(f"[web_server] scheduler tick error: {exc}", file=sys.stderr, flush=True)

    threading.Thread(target=scheduler_worker, daemon=True, name="audit-scheduler").start()
    auth_mode = "rbac+api-token" if auth_token else "rbac"
    print(f"[web_server] Listening on http://{args.host}:{args.port} (output_dir={output_dir}, auth={auth_mode})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop_event.set()
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
