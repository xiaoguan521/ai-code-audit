"""专项集成测试：问题整改与误报豁免、批量改负责人/部门、磁盘观测与清理、SQLite 热备份下载。"""
from __future__ import annotations

import datetime as dt
import json
import os
import sqlite3
import subprocess
import tempfile
import threading
import unittest
from unittest import mock
import urllib.error
import urllib.request
from http.cookiejar import CookieJar
from http.server import ThreadingHTTPServer
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "runner"))

import platform_db  # noqa: E402
import report_validate  # noqa: E402
import scoring  # noqa: E402
import web_server  # noqa: E402


SAMPLE_REPORT_MD = """# proj-a 八性代码质量审查报告

## 综合评估
- **总评分**：7.8 / 10
- **安全评分**：7.5 / 10

## 维度得分
| 维度 | 得分 | 覆盖率 | 判定统计 | 主要风险 |
| --- | --- | --- | --- | --- |
| 1. 架构合理性 | 8.0 | 100% | PASS 8 | 无 |
| 2. 功能正确性 | 8.0 | 100% | PASS 8 | 无 |
| 3. 健壮性 | 8.0 | 100% | PASS 8 | 无 |
| 4. 安全性 | 7.0 | 100% | FAIL 1, WARN 1 | 鉴权校验 |
| 5. 性能与资源 | 8.0 | 100% | PASS 8 | 无 |
| 6. 可维护性 | 8.0 | 100% | PASS 8 | 无 |
| 7. 可测试性 | 8.0 | 100% | PASS 8 | 无 |
| 8. 可观测性 | 8.0 | 100% | PASS 8 | 无 |

## 风险问题清单
| ID | 等级 | 检查项 | 标题 | 证据 | 影响 | 修复建议 | 工作量 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| ISS-1 | P0 | 4.1 | 内网接口缺少鉴权注解 | `src/Api.java:42` | 越权访问风险 | 补充鉴权拦截器 | 0.5d |
| ISS-2 | P1 | 4.3 | 日志打印疑似敏感参数 | `src/Auth.java:88` | 信息泄露 | 脱敏后输出 | 0.5d |
"""


class _Client:
    def __init__(self, base_url: str) -> None:
        self.base_url = base_url.rstrip("/")
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(CookieJar()))

    def request_raw(self, method: str, path: str, body: dict | None = None) -> tuple[int, bytes]:
        data = None
        headers: dict[str, str] = {}
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base_url + path, data=data, headers=headers, method=method)
        try:
            with self.opener.open(req, timeout=15) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as err:
            return err.code, err.read()

    def request(self, method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
        code, raw = self.request_raw(method, path, body)
        return code, (json.loads(raw.decode("utf-8")) if raw else {})


class OpsTriageStorageTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.output_dir = self.root / "output"
        self.workdir = self.root / "workdir"
        self.output_dir.mkdir(parents=True)
        self.workdir.mkdir(parents=True)

        self.settings_path = self.root / "settings.json"
        self.settings_path.write_text(
            json.dumps({"workdir": str(self.workdir), "output_dir": str(self.output_dir)}),
            encoding="utf-8",
        )
        self.projects_csv = self.root / "projects.csv"
        self.projects_csv.write_text(
            "project_id,project_name,department,owner,vcs_type,git_url,branch,status\n"
            "proj-a,项目A,研发一部,王秀丽,git,https://git.example.com/a.git,main,在研\n"
            "proj-b,项目B,研发二部,李明,git,https://git.example.com/b.git,main,在研\n"
            "proj-stopped,停用项目,研发一部,王秀丽,git,https://git.example.com/old.git,main,停用\n",
            encoding="utf-8",
        )

        # 构造本地工作副本（含活跃、停用与孤儿目录）
        for name, size in (("proj-a", 1200), ("proj-stopped", 2400), ("proj-orphan", 3600)):
            d = self.workdir / name / "repo"
            d.mkdir(parents=True)
            (d / "blob.bin").write_bytes(b"x" * size)

        # 构造多个历史批次与报告，其中最新批次及 state 引用批次受保护，老批次可被清理
        self._seed_run("2025-01-01", "old1", include_report=True)
        self._seed_run("2025-01-02", "old2", include_report=True)
        self._seed_run("2026-11-20", "cur1", include_report=True)
        self._seed_run("2026-11-21", "cur2", include_report=True)
        self._seed_run("2026-11-22", "cur3", include_report=True)
        self._seed_run("2026-11-23", "cur4", include_report=True)
        self._seed_run("2026-11-24", "cur5", include_report=True)

        # state 引用 old2（应受保护），old1 应被 prune 清理
        state_dir = self.output_dir / "state"
        state_dir.mkdir(parents=True, exist_ok=True)
        (state_dir / "proj-b.json").write_text(
            json.dumps({"last_report": str(self.output_dir / "reports" / "2025-01-02" / "old2" / "proj-a.md")}),
            encoding="utf-8",
        )

        self.db = platform_db.PlatformDB(state_dir / "platform.db")
        self.db.create_user(username="admin", password="SuperPassword123", display_name="超管", role="superadmin", email="admin@shineyue.com")
        self.db.create_user(username="mgr", password="AdminPass123", display_name="管理员", role="admin", email="mgr@shineyue.com")
        self.db.create_user(username="wangxiuli", password="UserPass123", display_name="王秀丽", role="user", email="wangxiuli@shineyue.com")
        self.db.seed_projects_from_csv(self.projects_csv, self.output_dir / "state" / "projects.managed.csv")

        checklist = json.loads((ROOT / "config" / "checklist.json").read_text(encoding="utf-8"))
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), web_server.AuditHandler)
        self.server.cfg = {  # type: ignore[attr-defined]
            "output_dir": self.output_dir,
            "projects_csv": self.projects_csv,
            "settings_path": self.settings_path,
            "checklist": checklist,
            "dist_dir": self.root / "empty-dist",
            "auth_token": "",
            "scan_statuses": ["在研"],
            "db": self.db,
        }
        self.port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def _seed_run(self, date_str: str, run_id: str, include_report: bool = False) -> None:
        res_dir = self.output_dir / "results" / date_str / run_id
        rep_dir = self.output_dir / "reports" / date_str / run_id
        res_dir.mkdir(parents=True, exist_ok=True)
        rep_dir.mkdir(parents=True, exist_ok=True)
        if include_report:
            (rep_dir / "proj-a.md").write_text(SAMPLE_REPORT_MD, encoding="utf-8")
        run_meta = {
            "date": date_str,
            "run_id": run_id,
            "status": "complete",
            "projects": [
                {
                    "project_id": "proj-a",
                    "project_name": "项目A",
                    "department": "研发一部",
                    "owner": "王秀丽",
                    "status": "ok",
                    "report_scores": {"total": 7.8, "security_score": 7.5, "grade": "良好", "security_p0": 1},
                }
            ],
        }
        (res_dir / "_run.json").write_text(json.dumps(run_meta, ensure_ascii=False), encoding="utf-8")

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def test_issue_triage_exemption_and_rbac(self) -> None:
        # 稳定指纹忽略行号偏移
        fp1 = platform_db.compute_issue_fingerprint("4.1", "内网接口缺少鉴权注解", "`src/Api.java:42`")
        fp2 = platform_db.compute_issue_fingerprint("4.1", "内网接口缺少鉴权注解", "`src/Api.java:99-105`")
        self.assertEqual(fp1, fp2)

        user = _Client(self.base_url)
        self.assertEqual(user.request("POST", "/api/auth/login", {"username": "wangxiuli", "password": "UserPass123"})[0], 200)

        code, rep = user.request("GET", "/api/reports/2026-11-24/cur5/proj-a")
        self.assertEqual(code, 200)
        self.assertEqual(len(rep["issues"]), 2)
        iss1 = rep["issues"][0]
        self.assertEqual(iss1["triage_status"], "open")

        # 豁免未填原因应返回 400
        code, _ = user.request("POST", "/api/issues/triage", {
            "project_id": "proj-a",
            "fingerprint": iss1["fingerprint"],
            "status": "exempted",
            "reason": "",
        })
        self.assertEqual(code, 400)

        # 普通用户不能处置非本人负责项目
        code, _ = user.request("POST", "/api/issues/triage", {
            "project_id": "proj-b",
            "fingerprint": iss1["fingerprint"],
            "status": "planned",
            "reason": "排期",
        })
        self.assertEqual(code, 403)

        # 标记 ISS-1 为误报豁免
        code, saved = user.request("POST", "/api/issues/triage", {
            "project_id": "proj-a",
            "fingerprint": iss1["fingerprint"],
            "item_id": iss1["item_id"],
            "level": iss1["level"],
            "title": iss1["title"],
            "evidence_text": iss1["evidence_text"],
            "status": "exempted",
            "reason": "内网定时回调接口由网关统一鉴权",
        })
        self.assertEqual(code, 200)
        self.assertEqual(saved["triage"]["status"], "exempted")

        # 重新读取报告：有效 P0 降为 0，triage_summary.exempted == 1
        code, rep2 = user.request("GET", "/api/reports/2026-11-24/cur5/proj-a")
        self.assertEqual(code, 200)
        self.assertEqual(rep2["triage_summary"]["exempted"], 1)
        self.assertEqual(rep2["effective_issue_counts"]["P0"], 0)
        self.assertEqual(rep2["effective_issue_counts"]["P1"], 1)

        code, ov = user.request("GET", "/api/overview")
        self.assertEqual(code, 200)
        row_a = next(r for r in ov["rows"] if r["project_id"] == "proj-a")
        self.assertEqual(row_a["exempted_issues"], 1)

    def test_batch_update_owner_and_department(self) -> None:
        mgr = _Client(self.base_url)
        user = _Client(self.base_url)
        self.assertEqual(mgr.request("POST", "/api/auth/login", {"username": "mgr", "password": "AdminPass123"})[0], 200)
        self.assertEqual(user.request("POST", "/api/auth/login", {"username": "wangxiuli", "password": "UserPass123"})[0], 200)

        # 普通用户禁止批量修改
        code, _ = user.request("POST", "/api/projects/batch-update", {
            "project_ids": ["proj-a"], "owner": "张三", "owner_mode": "replace"
        })
        self.assertEqual(code, 403)

        # 追加负责人 + 修改部门
        code, res = mgr.request("POST", "/api/projects/batch-update", {
            "project_ids": ["proj-a", "proj-b"],
            "department": "平台研发部",
            "owner": "张三",
            "owner_mode": "append",
        })
        self.assertEqual(code, 200)
        self.assertEqual(res["updated"], 2)
        pa = self.db.get_project("proj-a")
        self.assertEqual(pa["department"], "平台研发部")
        self.assertEqual(pa["owner"], "王秀丽、张三")

        # 移除原负责人（模拟离职交接）
        code, res2 = mgr.request("POST", "/api/projects/batch-update", {
            "project_ids": ["proj-a"],
            "owner": "王秀丽",
            "owner_mode": "remove",
        })
        self.assertEqual(code, 200)
        self.assertEqual(self.db.get_project("proj-a")["owner"], "张三")

    def test_storage_overview_cleanup_and_hot_backup(self) -> None:
        sa = _Client(self.base_url)
        mgr = _Client(self.base_url)
        self.assertEqual(sa.request("POST", "/api/auth/login", {"username": "admin", "password": "SuperPassword123"})[0], 200)
        self.assertEqual(mgr.request("POST", "/api/auth/login", {"username": "mgr", "password": "AdminPass123"})[0], 200)

        # 非超管禁止访问存储与热备份接口
        self.assertEqual(mgr.request("GET", "/api/ops/storage")[0], 403)
        self.assertEqual(mgr.request_raw("GET", "/api/ops/db-backup")[0], 403)

        # 超管查看存储统计：应识别 proj-stopped 与 proj-orphan 为可清理仓库
        code, st = sa.request("GET", "/api/ops/storage")
        self.assertEqual(code, 200)
        reclaim_ids = {it["project_id"] for it in st["reclaimable_repos"]["items"]}
        self.assertEqual(reclaim_ids, {"proj-stopped", "proj-orphan"})
        self.assertEqual(st["runs_summary"]["total_runs"], 7)

        # 清理残留仓库：不删除活跃 proj-a
        code, cl = sa.request("POST", "/api/ops/storage/cleanup", {"action": "clean_inactive_repos"})
        self.assertEqual(code, 200)
        self.assertEqual(cl["result"]["removed_count"], 2)
        self.assertTrue((self.workdir / "proj-a").is_dir())
        self.assertFalse((self.workdir / "proj-stopped").exists())
        self.assertFalse((self.workdir / "proj-orphan").exists())

        # 保存保留策略并清理过期批次：保留最新 5 个，old1 清理，old2 因 state 引用被保护
        code, pol = sa.request("POST", "/api/ops/storage/cleanup", {
            "action": "save_policy", "keep_days": 30, "keep_latest": 5
        })
        self.assertEqual(code, 200)
        self.assertEqual(pol["storage"]["retention_policy"], {"keep_days": 30, "keep_latest": 5})

        code, pr = sa.request("POST", "/api/ops/storage/cleanup", {
            "action": "prune_runs", "keep_days": 30, "keep_latest": 5
        })
        self.assertEqual(code, 200)
        self.assertEqual(pr["result"]["removed_count"], 1)
        self.assertEqual(pr["result"]["skipped_protected"], 1)
        self.assertFalse((self.output_dir / "results" / "2025-01-01" / "old1").exists())
        self.assertTrue((self.output_dir / "results" / "2025-01-02" / "old2").is_dir())

        # 下载 SQLite 在线热备份并校验文件头与表完整性
        code, raw_db = sa.request_raw("GET", "/api/ops/db-backup")
        self.assertEqual(code, 200)
        self.assertTrue(raw_db.startswith(b"SQLite format 3\x00"))
        bak_path = self.root / "downloaded.db"
        bak_path.write_bytes(raw_db)
        conn = sqlite3.connect(str(bak_path))
        try:
            cnt = conn.execute("SELECT COUNT(*) FROM projects").fetchone()[0]
            self.assertEqual(cnt, 3)
        finally:
            conn.close()

    def test_delete_empty_running_default_subdir_run(self) -> None:
        """验证 results/<date>/default/_run.json 子目录型空 running 僵尸批次能被正常读取与删除。"""
        ghost_dir = self.output_dir / "results" / "2026-11-24" / "default"
        ghost_dir.mkdir(parents=True, exist_ok=True)
        (ghost_dir / "_run.json").write_text(
            json.dumps({
                "date": "2026-11-24",
                "run_id": "default",
                "status": "running",
                "report_mode": "standard",
                "projects": [],
                "pending_projects": [],
            }),
            encoding="utf-8",
        )
        sa = _Client(self.base_url)
        self.assertEqual(sa.request("POST", "/api/auth/login", {"username": "admin", "password": "SuperPassword123"})[0], 200)

        code, det = sa.request("GET", "/api/runs/2026-11-24/default")
        self.assertEqual(code, 200)
        self.assertEqual(det["run_id"], "default")
        self.assertEqual(det["status"], "running")

        code, res = sa.request("POST", "/api/runs/2026-11-24/default/delete")
        self.assertEqual(code, 200)
        self.assertTrue(res["ok"])
        self.assertFalse(ghost_dir.exists())

        # 同时验证重命名目录（如 2026-11-24.interrupted/_run.json，内部 date 仍是 2026-11-24）
        # 的 can_delete、详情、标记中断与删除均按真实目录名工作
        renamed_dir = self.output_dir / "results" / "2026-11-24.interrupted"
        renamed_dir.mkdir(parents=True, exist_ok=True)
        (renamed_dir / "_run.json").write_text(
            json.dumps({
                "date": "2026-11-24",
                "status": "running",
                "report_mode": "standard",
                "projects": [],
                "pending_projects": [],
            }),
            encoding="utf-8",
        )
        code, runs_res = sa.request("GET", "/api/runs")
        self.assertEqual(code, 200)
        hit = next(r for r in runs_res["runs"] if r["date"] == "2026-11-24.interrupted")
        self.assertTrue(hit["can_delete"])

        code, det2 = sa.request("GET", "/api/runs/2026-11-24.interrupted/default")
        self.assertEqual(code, 200)
        self.assertEqual(det2["date"], "2026-11-24.interrupted")
        self.assertEqual(det2["run_id"], "default")
        self.assertTrue(det2["can_delete"])

        code, ab = sa.request("POST", "/api/runs/2026-11-24.interrupted/default/mark-aborted")
        self.assertEqual(code, 200)
        self.assertIn(ab["status"], ("failed", "partial_failed", "aborted"))

        code, del2 = sa.request("POST", "/api/runs/2026-11-24.interrupted/default/delete")
        self.assertEqual(code, 200)
        self.assertFalse(renamed_dir.exists())

    def test_progress_switches_by_task_id_and_filtered_projects_csv_export(self) -> None:
        """验证实时进度按 task_id 切换历史批次，及项目管理导出 CSV 按筛选条件并附带异常原因。"""
        sa = _Client(self.base_url)
        self.assertEqual(sa.request("POST", "/api/auth/login", {"username": "admin", "password": "SuperPassword123"})[0], 200)

        # 1. 在 SCAN_TASKS 中注入两条历史触发记录，分别通过日志运行编号匹配 cur3 与 cur5
        t_old = {
            "task_id": "210001-oldtask1",
            "trigger": "manual",
            "triggered_by": "admin",
            "command": "python3 run_daily.py",
            "status": "completed",
            "started_at": "2026-11-22T21:00:01",
            "finished_at": "2026-11-22T21:05:00",
            "returncode": 0,
            "logs": ["[21:00:02] 启动扫描，运行编号 cur3"],
        }
        t_new = {
            "task_id": "210002-newtask2",
            "trigger": "schedule",
            "triggered_by": "schedule",
            "command": "python3 run_daily.py",
            "status": "completed",
            "started_at": "2026-11-24T21:00:02",
            "finished_at": "2026-11-24T21:05:00",
            "returncode": 0,
            "logs": ["[21:00:03] 启动扫描，运行编号 cur5"],
        }
        with web_server.SCAN_LOCK:
            web_server.SCAN_TASKS[t_old["task_id"]] = t_old
            web_server.SCAN_TASKS[t_new["task_id"]] = t_new
        try:
            code, p_old = sa.request("GET", "/api/scans/progress?task_id=210001-oldtask1")
            self.assertEqual(code, 200)
            self.assertEqual(p_old["selected_task_id"], "210001-oldtask1")
            self.assertIsNotNone(p_old["selected_run"])
            self.assertEqual(p_old["selected_run"]["run_id"], "cur3")
            self.assertEqual(p_old["latest_run"]["run_id"], "cur5")

            code, p_new = sa.request("GET", "/api/scans/progress?task_id=210002-newtask2")
            self.assertEqual(code, 200)
            self.assertEqual(p_new["selected_run"]["run_id"], "cur5")
        finally:
            with web_server.SCAN_LOCK:
                web_server.SCAN_TASKS.pop("210001-oldtask1", None)
                web_server.SCAN_TASKS.pop("210002-newtask2", None)

        # 2. 标记 proj-b 仓库探测异常，验证 /api/projects/export?git_health=error 只导出异常项且含异常原因
        self.db.update_project_git_check("proj-a", ok=True, error="")
        self.db.update_project_git_check("proj-b", ok=False, error="远端未找到分支「main」")
        code, raw_csv = sa.request_raw("GET", "/api/projects/export?git_health=error")
        self.assertEqual(code, 200)
        text = raw_csv.decode("utf-8-sig")
        self.assertIn("仓库状态", text)
        self.assertIn("仓库/分支异常原因", text)
        self.assertIn("proj-b", text)
        self.assertIn("远端未找到分支「main」", text)
        self.assertNotIn("proj-a", text)

    def test_multi_plan_schedule_crud_migration_and_weekday_dispatch(self) -> None:
        """验证定时扫描支持多条独立计划（周一/周二按项目或按部门分批）、兼容旧版配置迁移与精准触发。"""
        sa = _Client(self.base_url)
        self.assertEqual(sa.request("POST", "/api/auth/login", {"username": "admin", "password": "SuperPassword123"})[0], 200)

        # 1. 写入旧版单计划 schedule.json，验证 GET /api/schedule 自动无损迁移到 plans 列表
        sched_path = self.output_dir / "state" / "schedule.json"
        sched_path.write_text(
            json.dumps({
                "enabled": True,
                "time": "21:30",
                "weekdays": [1, 2, 3, 4, 5],
                "fast": True,
                "resume": True,
                "force_full": False,
                "only": ["proj-a"],
            }, ensure_ascii=False),
            encoding="utf-8",
        )
        code, migrated = sa.request("GET", "/api/schedule")
        self.assertEqual(code, 200)
        self.assertEqual(len(migrated["plans"]), 1)
        self.assertEqual(migrated["plans"][0]["time"], "21:30")
        self.assertEqual(migrated["plans"][0]["only"], ["proj-a"])
        self.assertEqual(migrated["plans"][0]["departments"], [])

        # 2. 保存多条独立计划：周一扫指定项目 proj-a，周二按部门动态扫研发二部（解析为 proj-b）
        code, saved = sa.request("POST", "/api/schedule", {
            "plans": [
                {
                    "id": "plan-mon",
                    "name": "周一指定项目",
                    "enabled": True,
                    "time": "21:30",
                    "weekdays": [1],
                    "fast": True,
                    "resume": True,
                    "force_full": False,
                    "departments": [],
                    "only": ["proj-a"],
                },
                {
                    "id": "plan-tue",
                    "name": "周二研发二部",
                    "enabled": True,
                    "time": "22:00",
                    "weekdays": [2],
                    "fast": False,
                    "resume": False,
                    "force_full": True,
                    "departments": ["研发二部"],
                    "only": [],
                },
            ]
        })
        self.assertEqual(code, 200)
        self.assertEqual(len(saved["plans"]), 2)
        self.assertIsNotNone(saved["next_run_at"])
        self.assertIn(saved["next_plan_name"], ("周一指定项目", "周二研发二部"))

        # 3. 验证 _schedule_tick 在周一 21:30 仅触发 proj-a，在周二 22:00 动态解析研发二部触发 proj-b
        calls: list[tuple[dict, str]] = []

        def fake_start_scan(payload, root, settings_path, projects_csv,
                            trigger="manual", output_dir=None, triggered_by=""):
            calls.append((dict(payload), triggered_by))
            return {"task_id": f"task-{len(calls)}", "status": "running", "command": "fake"}

        mon_dt = dt.datetime(2026, 11, 30, 21, 30, 5)  # 2026-11-30 为周一
        tue_dt = dt.datetime(2026, 12, 1, 22, 0, 5)    # 2026-12-01 为周二
        self.assertEqual(mon_dt.isoweekday(), 1)
        self.assertEqual(tue_dt.isoweekday(), 2)

        with mock.patch.object(web_server, "_start_scan_task", side_effect=fake_start_scan):
            r_mon = web_server._schedule_tick(self.server.cfg, now_dt=mon_dt)
            self.assertIsNotNone(r_mon)
            self.assertEqual(r_mon["task_id"], "task-1")
            # 同一分钟幂等不重复触发
            self.assertIsNone(web_server._schedule_tick(self.server.cfg, now_dt=mon_dt))
            # 周二 21:30 不应命中周一计划
            self.assertIsNone(web_server._schedule_tick(self.server.cfg, now_dt=dt.datetime(2026, 12, 1, 21, 30, 5)))
            # 周二 22:00 命中周二部门计划
            r_tue = web_server._schedule_tick(self.server.cfg, now_dt=tue_dt)
            self.assertIsNotNone(r_tue)
            self.assertEqual(r_tue["task_id"], "task-2")

        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][0]["only"], ["proj-a"])
        self.assertTrue(calls[0][0]["fast"])
        self.assertTrue(calls[0][0]["resume"])
        self.assertEqual(calls[0][1], "schedule:周一指定项目")

        self.assertEqual(calls[1][0]["only"], ["proj-b"])
        self.assertFalse(calls[1][0]["fast"])
        self.assertTrue(calls[1][0]["force_full"])
        self.assertEqual(calls[1][1], "schedule:周二研发二部")

        # 4. 验证触发状态已持久化回各条计划
        code, after = sa.request("GET", "/api/schedule")
        self.assertEqual(code, 200)
        by_id = {p["id"]: p for p in after["plans"]}
        self.assertEqual(by_id["plan-mon"]["last_task_id"], "task-1")
        self.assertEqual(by_id["plan-tue"]["last_task_id"], "task-2")

    def test_score_bounds_normalization_and_dashboard_self_healing(self) -> None:
        """验证评分解析严格限制在 0–10 区间（防止算式分子/加权得分/百分制/模型超分）及看板历史脏分自愈。"""
        # 1. normalize_score 边界单元测试
        self.assertEqual(report_validate.normalize_score(8.2), 8.2)
        self.assertEqual(report_validate.normalize_score(78), 7.8)
        self.assertEqual(report_validate.normalize_score(100), 10.0)
        self.assertEqual(report_validate.normalize_score(9, raw_text="9 / 100"), 0.9)
        self.assertIsNone(report_validate.normalize_score(10.5))
        self.assertIsNone(report_validate.normalize_score(12.0))
        self.assertIsNone(report_validate.normalize_score(720.0))
        self.assertIsNone(report_validate.normalize_score(-1.0))

        # 2. 模拟 fast 模式无 64 项表格、且包含“加权得分”列和“项目评分 = 720 / 100 = 7.2”的报告
        checklist = scoring.load_checklist()
        weights = {d["id"]: float(d["weight"]) for d in checklist["dimensions"]}
        tricky_md = """# demo 八性代码质量审查报告

## 评分总览
| 维度 | 权重 | 加权得分 | 得分 | 覆盖率 | 评分说明 |
| --- | --- | --- | --- | --- | --- |
| 1. 功能适合性 | 15% | 120.0 | 8.0 | 80% | 80分 |
| 2. 性能效率 | 12% | 84.0 | 7.0 | 80% | 良好 |
| 3. 可靠性 | 14% | 98.0 | 7.0 | 80% | 良好 |
| 4. 稳定性 | 12% | 84.0 | 7.0 | 80% | 良好 |
| 5. 易用性 | 8% | 64.0 | 8.0 | 80% | 良好 |
| 6. 安全性 | 18% | 117.0 | 65 | 80% | 百分制示例 |
| 7. 兼容性 | 9% | 63.0 | 7.0 | 80% | 良好 |
| 8. 可维护性 | 12% | 84.0 | 7.0 | 80% | 良好 |

项目评分 = 720 / 100 = 7.2（基于 8/8 个维度）
安全评分：65
"""
        val = report_validate.validate_report(tricky_md, self.workdir, checklist, weights, "fast")
        self.assertIsNotNone(val["scores"])
        self.assertLessEqual(val["scores"]["total"], 10.0)
        self.assertGreaterEqual(val["scores"]["total"], 0.0)
        self.assertEqual(val["scores"]["security_score"], 6.5)

        # 3. 模拟仅 4 个维度且声明超 10 分的报告：不得产出 >10 分
        over_ten_md = """# demo2 八性代码质量审查报告

## 评分总览
| 维度 | 得分 | 覆盖率 |
| --- | --- | --- |
| 1. 功能适合性 | 11.5 | 80% |
| 2. 性能效率 | 8.0 | 80% |
| 3. 可靠性 | 8.0 | 80% |
| 4. 稳定性 | 8.0 | 80% |

总评分：12.5
安全评分：15.0
"""
        val2 = report_validate.validate_report(over_ten_md, self.workdir, checklist, weights, "fast")
        self.assertIsNone(val2["scores"]["total"])
        self.assertIsNone(val2["scores"]["security_score"])
        self.assertTrue(any("超出有效范围" in p for p in val2["problems"]))

        # 4. 注入已落盘的脏分数（total=720, security=65），验证 /api/overview 与 /api/runs 自动自愈
        dirty_run_file = self.output_dir / "results" / "2026-11-24" / "cur5" / "_run.json"
        dirty_data = json.loads(dirty_run_file.read_text(encoding="utf-8"))
        dirty_data["projects"][0]["report_scores"] = {
            "total": 720.0,
            "security_score": 65.0,
            "grade": "良好",
            "coverage": 1.0,
        }
        dirty_run_file.write_text(json.dumps(dirty_data, ensure_ascii=False), encoding="utf-8")

        sa = _Client(self.base_url)
        self.assertEqual(sa.request("POST", "/api/auth/login", {"username": "admin", "password": "SuperPassword123"})[0], 200)
        code, ov = sa.request("GET", "/api/overview")
        self.assertEqual(code, 200)
        row_a = next(r for r in ov["rows"] if r["project_id"] == "proj-a")
        self.assertIsNotNone(row_a["total"])
        self.assertLessEqual(row_a["total"], 10.0)
        self.assertLessEqual(row_a["security"], 10.0)
        for pt in ov["trend"]:
            if pt["total"] is not None:
                self.assertLessEqual(pt["total"], 10.0)
            if pt["security"] is not None:
                self.assertLessEqual(pt["security"], 10.0)

        code, run_det = sa.request("GET", "/api/runs/2026-11-24/cur5")
        self.assertEqual(code, 200)
        rs = run_det["projects"][0]["report_scores"]
        self.assertIsNone(rs["total"])
        self.assertEqual(rs["security_score"], 6.5)

    def test_weekly_code_churn_collection_api_and_csv_export(self) -> None:
        """验证本地 Git 近 7 天代码修改量采集（跳过历史提交与锁文件）、/api/projects 返回及 CSV 导出。"""
        repo = self.workdir / "proj-a" / "repo"
        # 在临时目录初始化真实 Git 仓库：1 条 20 天前提交 + 1 条今天的提交（含锁文件噪音）
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.name", "Tester"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.email", "tester@example.com"], cwd=repo, check=True)

        old_date = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=20)).isoformat(timespec="seconds")
        old_env = {**os.environ, "GIT_AUTHOR_DATE": old_date, "GIT_COMMITTER_DATE": old_date}
        (repo / "app.py").write_text("line1\nline2\nline3\n", encoding="utf-8")
        subprocess.run(["git", "add", "app.py"], cwd=repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "initial old commit"], cwd=repo, env=old_env, check=True)

        # 近 7 天内的提交：app.py 删 1 行增 3 行（修改量 4），package-lock.json 增 50 行（应被过滤）
        (repo / "app.py").write_text("line1\nline2_mod\nline3\nline4\nline5\n", encoding="utf-8")
        (repo / "package-lock.json").write_text("\n".join(f"lock-{i}" for i in range(50)) + "\n", encoding="utf-8")
        subprocess.run(["git", "add", "app.py", "package-lock.json"], cwd=repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "recent feature update"], cwd=repo, check=True)

        sa = _Client(self.base_url)
        self.assertEqual(sa.request("POST", "/api/auth/login", {"username": "admin", "password": "SuperPassword123"})[0], 200)

        code, ref = sa.request("POST", "/api/projects/refresh-metrics", {"project_ids": ["proj-a"]})
        self.assertEqual(code, 200)
        self.assertEqual(ref["updated"], 1)

        code, pres = sa.request("GET", "/api/projects")
        self.assertEqual(code, 200)
        proj_a = next(p for p in pres["projects"] if p["project_id"] == "proj-a")
        self.assertEqual(proj_a["weekly_commits"], 1)
        self.assertEqual(proj_a["weekly_added_lines"], 3)
        self.assertEqual(proj_a["weekly_deleted_lines"], 1)
        self.assertEqual(proj_a["weekly_churn_lines"], 4)

        code, raw_csv = sa.request_raw("GET", "/api/projects/export?q=proj-a")
        self.assertEqual(code, 200)
        csv_text = raw_csv.decode("utf-8-sig")
        for col in ("周代码修改量", "周新增行", "周删除行", "周提交次数"):
            self.assertIn(col, csv_text)
        self.assertIn(",4,3,1,1,", csv_text)

    def test_auto_stop_filtered_reports_and_audit_ledger_workflow(self) -> None:
        """验证 08:30 自动停止、按批次+等级/项目导出审查报告、代码检查台账工作日时限/继承/筛选/xlsx 导出。"""
        import io as _io
        import zipfile as _zipfile

        sa = _Client(self.base_url)
        self.assertEqual(sa.request("POST", "/api/auth/login", {"username": "admin", "password": "SuperPassword123"})[0], 200)

        # 1. 验证工作日自动停止配置与 08:30 自动终止运行中扫描
        code, sc = sa.request("POST", "/api/schedule", {
            "auto_stop": {"enabled": True, "time": "08:30", "weekdays": [1, 2, 3, 4, 5]},
        })
        self.assertEqual(code, 200)
        self.assertTrue(sc["auto_stop"]["enabled"])
        self.assertEqual(sc["auto_stop"]["time"], "08:30")

        fake_task = {
            "task_id": "220001-overnight",
            "trigger": "schedule",
            "triggered_by": "schedule:晚间扫描",
            "command": "python3 run_daily.py --resume",
            "status": "running",
            "started_at": "2026-11-30T22:00:01",
            "finished_at": None,
            "returncode": None,
            "logs": [],
            "_proc": None,
            "_cancelled": False,
        }
        with web_server.SCAN_LOCK:
            web_server.SCAN_TASKS[fake_task["task_id"]] = fake_task
        try:
            # 周日 08:30 不应触发工作日自动停止
            sun_dt = dt.datetime(2026, 11, 29, 8, 30, 5)
            self.assertEqual(sun_dt.isoweekday(), 7)
            self.assertIsNone(web_server._schedule_tick(self.server.cfg, now_dt=sun_dt))
            self.assertFalse(fake_task["_cancelled"])

            # 周一 08:30 触发自动停止，取消运行中任务并幂等不重复触发
            mon_dt = dt.datetime(2026, 11, 30, 8, 30, 5)
            self.assertEqual(mon_dt.isoweekday(), 1)
            res_stop = web_server._schedule_tick(self.server.cfg, now_dt=mon_dt)
            self.assertIsNotNone(res_stop)
            self.assertTrue(res_stop["auto_stopped"])
            self.assertIn("220001-overnight", res_stop["stopped_tasks"])
            self.assertTrue(fake_task["_cancelled"])
            self.assertIsNone(web_server._schedule_tick(self.server.cfg, now_dt=mon_dt))
        finally:
            with web_server.SCAN_LOCK:
                web_server.SCAN_TASKS.pop("220001-overnight", None)

        # 2. 验证按批次 + 等级 / 项目聚合输出《AI代码质量审查报告》及 Word 导出
        code, filt_p0 = sa.request("GET", "/api/reports/2026-11-24/cur5/_filtered?level=P0")
        self.assertEqual(code, 200)
        self.assertEqual(filt_p0["type"], "filtered")
        self.assertEqual(filt_p0["issue_count"], 1)
        self.assertEqual(filt_p0["issues"][0]["level"], "P0")
        self.assertIn("# AI代码质量审查报告", filt_p0["markdown"])
        self.assertIn("内网接口缺少鉴权注解", filt_p0["markdown"])
        self.assertNotIn("日志打印疑似敏感参数", filt_p0["markdown"])

        code, docx_raw = sa.request_raw("GET", "/api/reports/2026-11-24/cur5/_filtered/docx?level=P0&project_id=proj-a")
        self.assertEqual(code, 200)
        self.assertTrue(docx_raw.startswith(b"PK\x03\x04"))

        # 3. 验证代码检查记录台账：按应用相对周次周期生成、单行合并累加出现次数/日期、18列导出、按批次导入及墓碑软删除
        self.assertEqual(platform_db.calc_planned_due_date("2026-11-30", "P0"), "2026-12-07")
        self.assertEqual(platform_db.calc_planned_due_date("2026-11-30", "P1"), "2026-12-14")
        self.assertEqual(platform_db.calc_planned_due_date("2026-11-30", "P2"), "2026-12-21")

        # setUp 写入了 3 个不同自然周的批次：2025-01-01(W1)、2026-11-20(W99 奇)、2026-11-23(W100 偶)
        # 同周多批次自动去重：P0 命中 3 周(occ=2)，P1 仅在奇数周 W1/W99 命中(occ=1)
        code, led = sa.request("GET", "/api/ledger")
        self.assertEqual(code, 200)
        self.assertEqual(len(led["items"]), 2)
        p0_row = next(x for x in led["items"] if x["level"] == "P0")
        p1_row = next(x for x in led["items"] if x["level"] == "P1")
        self.assertEqual(p0_row["dimension"], "稳定性")  # 4.1 属于维度 4 稳定性
        self.assertEqual(p0_row["app_name"], "a")
        self.assertEqual(p0_row["git_url"], "https://git.example.com/a.git")
        self.assertEqual(p0_row["branch"], "main")
        self.assertEqual(p0_row["occurrence_count"], 2)
        self.assertEqual(p0_row["occurrence_dates"], "2025-01-01、2026-11-20、2026-11-23")
        self.assertEqual(p1_row["occurrence_count"], 1)
        self.assertEqual(p1_row["occurrence_dates"], "2025-01-01、2026-11-20")
        self.assertEqual(p0_row["need_fix"], "是")
        self.assertEqual(p0_row["is_fixed"], "否")

        # 人工修改计划时间、标记完成与备注
        code, upd = sa.request("POST", f"/api/ledger/{p0_row['id']}/update", {
            "planned_due_date": "2026-12-05",
            "is_fixed": "是",
            "actual_fix_date": "2026-12-01",
            "remark": "已补充鉴权注解并通过复测",
        })
        self.assertEqual(code, 200)
        self.assertEqual(upd["item"]["is_fixed"], "是")
        self.assertEqual(upd["item"]["planned_due_date"], "2026-12-05")

        # 写入相对第 101 周（奇数周）批次 2026-12-01 / cur6：P0 与 P1 均命中单行合并并累加次数，P0 保留人工填报
        self._seed_run("2026-12-01", "cur6", include_report=True)
        code, led_w101 = sa.request("GET", "/api/ledger")
        self.assertEqual(code, 200)
        self.assertEqual(len(led_w101["items"]), 2)
        p0_w101 = next(x for x in led_w101["items"] if x["level"] == "P0")
        p1_w101 = next(x for x in led_w101["items"] if x["level"] == "P1")
        self.assertEqual(p0_w101["batch_key"], "2026-12-01 / cur6")
        self.assertEqual(p0_w101["occurrence_count"], 3)
        self.assertEqual(p0_w101["occurrence_dates"], "2025-01-01、2026-11-20、2026-11-23、2026-12-01")
        self.assertEqual(p0_w101["planned_due_date"], "2026-12-05")
        self.assertEqual(p0_w101["is_fixed"], "是")
        self.assertEqual(p0_w101["actual_fix_date"], "2026-12-01")
        self.assertEqual(p0_w101["remark"], "已补充鉴权注解并通过复测")
        self.assertEqual(p1_w101["batch_key"], "2026-12-01 / cur6")
        self.assertEqual(p1_w101["occurrence_count"], 2)
        self.assertEqual(p1_w101["occurrence_dates"], "2025-01-01、2026-11-20、2026-12-01")

        # 写入相对第 102 周（偶数周）批次 2026-12-08 / cur7：P0 累加至 4，P1 偶数周不记录（保持 2 且批次仍为 cur6）
        self._seed_run("2026-12-08", "cur7", include_report=True)
        code, led_w102 = sa.request("GET", "/api/ledger")
        self.assertEqual(code, 200)
        p0_w3 = next(x for x in led_w102["items"] if x["level"] == "P0")
        p1_w3 = next(x for x in led_w102["items"] if x["level"] == "P1")
        self.assertEqual(p0_w3["occurrence_count"], 4)
        self.assertEqual(p0_w3["occurrence_dates"], "2025-01-01、2026-11-20、2026-11-23、2026-12-01、2026-12-08")
        self.assertEqual(p1_w3["batch_key"], "2026-12-01 / cur6")
        self.assertEqual(p1_w3["occurrence_count"], 2)

        # 导出 Excel (.xlsx) 并核对 18 列模板表头完全一致（含问题出现次数与问题出现日期）
        code, xlsx_raw = sa.request_raw("GET", "/api/ledger/export?format=xlsx&batch=2026-12-08%20/%20cur7&level=P0")
        self.assertEqual(code, 200)
        self.assertTrue(xlsx_raw.startswith(b"PK\x03\x04"))
        with _zipfile.ZipFile(_io.BytesIO(xlsx_raw)) as xz:
            sheet_xml = xz.read("xl/worksheets/sheet1.xml").decode("utf-8")
            for header in (
                "序号", "检查批次号", "项目名称", "应用", "代码地址", "分支", "项目经理", "质量八性", "检查项",
                "问题等级", "问题明细", "问题出现次数", "问题出现日期", "是否需整改", "整改计划完成时间",
                "是否整改完成", "整改实际完成时间", "备注",
            ):
                self.assertIn(header, sheet_xml)
            self.assertIn("https://git.example.com/a.git", sheet_xml)
            self.assertIn("已补充鉴权注解并通过复测", sheet_xml)
            self.assertIn("2025-01-01、2026-11-20、2026-11-23、2026-12-01、2026-12-08", sheet_xml)

        # 4. 验证按批次导入（.xlsx + Excel 序列号日期 & .csv + 斜杠日期）批量修改台账
        import base64
        import xlsx_export

        xlsx_headers, xlsx_rows = xlsx_export.parse_xlsx_bytes(xlsx_raw)
        self.assertEqual(len(xlsx_rows), 1)
        # 构造一个修改后的 .xlsx（批量修改 P1 行，测试 Excel 日期序列号 46365 -> 2026-12-09）
        mod_xlsx = xlsx_export.build_xlsx_bytes(
            xlsx_headers,
            [[
                1,
                "2026-12-01 / cur6",
                p1_w3["project_name"],
                p1_w3["app_name"],
                p1_w3["git_url"],
                p1_w3["branch"],
                p1_w3["owner"],
                p1_w3["dimension"],
                f"{p1_w3['item_id']} {p1_w3['item_name']}".strip(),
                "P1",
                p1_w3["detail"],
                p1_w3["occurrence_count"],
                p1_w3["occurrence_dates"],
                "是",
                "46365",
                "是",
                "2026/12/3",
                "Excel按批次导入已整改",
            ]],
            sheet_name="代码检查记录台账",
        )
        code, imp_xlsx = sa.request("POST", "/api/ledger/import", {
            "batch": "2026-12-01 / cur6",
            "filename": "ledger_batch_edit.xlsx",
            "content_base64": base64.b64encode(mod_xlsx).decode("ascii"),
        })
        self.assertEqual(code, 200)
        self.assertEqual(imp_xlsx["updated"], 1)
        self.assertEqual(imp_xlsx["skipped"], 0)

        code, after_xlsx = sa.request("GET", "/api/ledger?batch=2026-12-01%20/%20cur6&level=P1")
        self.assertEqual(code, 200)
        p1_after = after_xlsx["items"][0]
        self.assertEqual(p1_after["planned_due_date"], "2026-12-09")
        self.assertEqual(p1_after["is_fixed"], "是")
        self.assertEqual(p1_after["actual_fix_date"], "2026-12-03")
        self.assertEqual(p1_after["remark"], "Excel按批次导入已整改")

        # 测试 CSV 导入批量修改备注（空计划时间不清空原有日期）
        csv_body = (
            "检查批次号,项目名称,检查项,问题等级,问题明细,是否需整改,整改计划完成时间,是否整改完成,整改实际完成时间,备注\n"
            f"2026-12-01 / cur6,{p1_w3['project_name']},{p1_w3['item_id']},P1,{p1_w3['detail']},否,,是,2026-12-04,CSV二次修订备注\n"
        )
        code, imp_csv = sa.request("POST", "/api/ledger/import", {
            "batch": "2026-12-01 / cur6",
            "filename": "ledger_edit.csv",
            "csv_text": csv_body,
        })
        self.assertEqual(code, 200)
        self.assertEqual(imp_csv["updated"], 1)
        code, after_csv = sa.request("GET", "/api/ledger?batch=2026-12-01%20/%20cur6&level=P1")
        self.assertEqual(code, 200)
        p1_csv = after_csv["items"][0]
        self.assertEqual(p1_csv["need_fix"], "否")
        self.assertEqual(p1_csv["planned_due_date"], "2026-12-09")  # 空值不覆盖
        self.assertEqual(p1_csv["actual_fix_date"], "2026-12-04")
        self.assertEqual(p1_csv["remark"], "CSV二次修订备注")

        # 5. 验证单条删除、批量删除、墓碑标记（后续新批次同步不再拉回）与普通用户 403 鉴权
        code, del1 = sa.request("POST", f"/api/ledger/{p0_w3['id']}/delete", {})
        self.assertEqual(code, 200)
        self.assertEqual(del1["deleted"], 1)
        # 写入第 4 周新批次 2026-12-15 / cur8 并强制同步，已删除的 P0 不应重新出现
        self._seed_run("2026-12-15", "cur8", include_report=True)
        code, sync_res = sa.request("POST", "/api/ledger/sync", {})
        self.assertEqual(code, 200)
        self.assertGreaterEqual(sync_res["skipped_deleted"], 1)
        code, after_del = sa.request("GET", "/api/ledger")
        self.assertEqual(code, 200)
        self.assertEqual([x["level"] for x in after_del["items"]], ["P1"])

        # 批量删除剩余 P1
        code, del_batch = sa.request("POST", "/api/ledger/batch-delete", {"ids": [p1_w3["id"]]})
        self.assertEqual(code, 200)
        self.assertEqual(del_batch["deleted"], 1)
        code, after_batch_del = sa.request("GET", "/api/ledger")
        self.assertEqual(code, 200)
        self.assertEqual(len(after_batch_del["items"]), 0)

        # 6. 端到端 HTTP 验证周/月代码变更报告与跨批次每周汇总报告（含 Word .docx 下载）
        code, w_chg = sa.request("GET", "/api/projects/code-change-report?type=weekly&period=2026-W49")
        self.assertEqual(code, 200)
        self.assertIn("周代码变更报告", w_chg["markdown"])
        code, m_docx = sa.request_raw("GET", "/api/projects/code-change-report/docx?type=monthly&period=2026-12")
        self.assertEqual(code, 200)
        self.assertTrue(m_docx.startswith(b"PK\x03\x04"))

        code, w_sum = sa.request("GET", "/api/reports/weekly-summary?week=2026-W49")
        self.assertEqual(code, 200)
        self.assertIn("跨批次每周质量汇总报告", w_sum["markdown"])
        code, w_sum_docx = sa.request_raw("GET", "/api/reports/weekly-summary/docx?week=2026-W49")
        self.assertEqual(code, 200)
        self.assertTrue(w_sum_docx.startswith(b"PK\x03\x04"))


if __name__ == "__main__":
    unittest.main()
