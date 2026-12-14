"""Tests for in-place retry of failed batches (no new batch created, keep original date, email only newly succeeded)."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "runner"))

import mailer  # noqa: E402
import platform_db  # noqa: E402
import run_daily  # noqa: E402
import web_server  # noqa: E402


class InPlaceRetryTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.outdir = self.tmp / "output"
        self.workdir = self.tmp / "work"
        self.outdir.mkdir(parents=True)
        self.workdir.mkdir(parents=True)

        self.settings_path = self.tmp / "settings.json"
        self.settings_path.write_text(json.dumps({
            "workdir": str(self.workdir),
            "output_dir": str(self.outdir),
            "max_parallel": 2,
            "fast_mode": True,
            "agent": {"type": "deepseek-harness", "launcher": "local", "network": "bridge"},
            "summary": {"enabled": False},
        }, ensure_ascii=False), encoding="utf-8")

        self.projects_csv = self.tmp / "projects.csv"
        self.projects_csv.write_text(
            "project_id,project_name,git_url,branch,department,owner,status\n"
            "app-ok,正常应用,https://example.com/ok.git,main,工具研发,Alice,在研\n"
            "app-fail,失败应用,https://example.com/fail.git,main,工具研发,Bob,在研\n",
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _seed_partial_run(self, orig_date: str = "2026-12-10", run_id: str = "090000-oldbatch",
                          all_failed: bool = False) -> tuple[Path, Path]:
        res_dir = self.outdir / "results" / orig_date / run_id
        rep_dir = self.outdir / "reports" / orig_date / run_id
        res_dir.mkdir(parents=True, exist_ok=True)
        rep_dir.mkdir(parents=True, exist_ok=True)

        ok_md = rep_dir / "app-ok.md"
        if not all_failed:
            ok_md.write_text(
                "# 正常应用 代码审查报告\n\n## 执行摘要\n总评分：8.0 / 10，安全评分：8.0 / 10。\n",
                encoding="utf-8",
            )
            projects = [
                {
                    "project_id": "app-ok",
                    "project_name": "正常应用",
                    "department": "工具研发",
                    "owner": "Alice",
                    "date": orig_date,
                    "run_id": run_id,
                    "status": "ok",
                    "report_path": str(ok_md),
                    "report_scores": {"total": 8.0, "security_score": 8.0, "counts": {"P0": 0, "P1": 0, "P2": 1, "P3": 0}},
                },
                {
                    "project_id": "app-fail",
                    "project_name": "失败应用",
                    "department": "工具研发",
                    "owner": "Bob",
                    "date": orig_date,
                    "run_id": run_id,
                    "status": "error",
                    "error": "git clone timeout",
                },
            ]
            status = "partial"
        else:
            projects = [
                {
                    "project_id": "app-fail",
                    "project_name": "失败应用",
                    "department": "工具研发",
                    "owner": "Bob",
                    "date": orig_date,
                    "run_id": run_id,
                    "status": "error",
                    "error": "git clone timeout",
                },
            ]
            status = "failed"

        run_file = res_dir / "_run.json"
        run_file.write_text(json.dumps({
            "date": orig_date,
            "run_id": run_id,
            "started_at": f"{orig_date}T09:00:00+08:00",
            "finished_at": f"{orig_date}T09:10:00+08:00",
            "status": status,
            "report_mode": "fast",
            "projects": projects,
            "pending_projects": [],
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        return run_file, rep_dir

    def _setup_db_and_smtp(self) -> platform_db.PlatformDB:
        db = platform_db.PlatformDB(self.outdir / "state" / "platform.db")
        db.create_user(username="alice", password="Password123!", role="user",
                       display_name="Alice", email="alice@example.com")
        db.create_user(username="bob", password="Password123!", role="user",
                       display_name="Bob", email="bob@example.com")
        db.save_smtp_config({
            "enabled": True,
            "host": "smtp.example.com",
            "port": 465,
            "use_ssl": True,
            "username": "bot@example.com",
            "password": "secret",
            "from_email": "bot@example.com",
            "auto_send_on_batch": True,
            "summary_cc_emails": "boss@example.com",
        })
        return db

    def test_run_daily_inplace_retry_keeps_original_date_and_emails_only_newly_succeeded(self) -> None:
        orig_date = "2026-12-10"
        run_id = "090000-oldbatch"
        run_file, rep_dir = self._seed_partial_run(orig_date, run_id, all_failed=False)
        self._setup_db_and_smtp()

        def fake_scan_project(p, settings, run_date, args, snapshot_at=None):
            assert run_date == orig_date
            assert args.run_id == run_id
            rdir = Path(settings["output_dir"]) / "reports" / run_date / run_id
            rdir.mkdir(parents=True, exist_ok=True)
            md_path = rdir / f"{p['project_id']}.md"
            md_path.write_text(
                f"# {p['project_name']} 代码审查报告\n\n## 执行摘要\n总评分：7.5 / 10，安全评分：8.0 / 10。\n",
                encoding="utf-8",
            )
            return {
                "project_id": p["project_id"],
                "project_name": p["project_name"],
                "department": p["department"],
                "owner": p["owner"],
                "date": run_date,
                "run_id": run_id,
                "status": "ok",
                "report_path": str(md_path),
                "report_scores": {"total": 7.5, "security_score": 8.0, "counts": {"P0": 0, "P1": 1, "P2": 0, "P3": 0}},
            }

        sent_messages: list[str] = []

        class FakeSMTP:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def send_message(self, msg):
                sent_messages.append(str(msg["To"]))

        # 不传 --date 模拟跨天重跑，应自动定位并沿用原日期 2026-12-10
        argv = [
            "run_daily.py",
            "--settings", str(self.settings_path),
            "--projects", str(self.projects_csv),
            "--only", "app-fail",
            "--update-run-id", run_id,
        ]
        with mock.patch.object(sys, "argv", argv), \
             mock.patch.object(run_daily, "backend_problem", return_value=None), \
             mock.patch.object(run_daily, "network_problem", return_value=None), \
             mock.patch.object(run_daily, "scan_project", side_effect=fake_scan_project), \
             mock.patch.object(mailer, "_open_smtp", return_value=FakeSMTP()):
            rc = run_daily.main()

        self.assertEqual(rc, 0)
        # 确认没有新建其他日期或批次目录
        date_dirs = [p.name for p in (self.outdir / "results").iterdir() if p.is_dir()]
        self.assertEqual(date_dirs, [orig_date])
        run_dirs = [p.name for p in (self.outdir / "results" / orig_date).iterdir() if p.is_dir()]
        self.assertEqual(run_dirs, [run_id])

        # 确认 _run.json 原地合并并变为 ok
        updated = json.loads(run_file.read_text(encoding="utf-8"))
        self.assertEqual(updated["date"], orig_date)
        self.assertEqual(updated["run_id"], run_id)
        self.assertEqual(updated["status"], "complete")
        self.assertEqual(updated["started_at"], f"{orig_date}T09:00:00+08:00")
        self.assertEqual(updated["retry_count"], 1)
        self.assertTrue(updated.get("retried_at"))
        self.assertEqual([p["project_id"] for p in updated["projects"]], ["app-ok", "app-fail"])
        self.assertTrue(all(p["status"] == "ok" for p in updated["projects"]))
        self.assertTrue((rep_dir / "_summary.md").is_file())
        self.assertTrue((rep_dir / "app-fail.md").is_file())

        # 确认邮件仅补发给新成功的 Bob，未重复发给 Alice 和 boss
        self.assertEqual(len(sent_messages), 1)
        self.assertIn("bob@example.com", sent_messages[0])

    def test_all_failed_batch_retry_also_sends_summary_once(self) -> None:
        orig_date = "2026-12-09"
        run_id = "100000-allfail"
        self._seed_partial_run(orig_date, run_id, all_failed=True)
        self._setup_db_and_smtp()

        def fake_scan_project(p, settings, run_date, args, snapshot_at=None):
            rdir = Path(settings["output_dir"]) / "reports" / run_date / run_id
            rdir.mkdir(parents=True, exist_ok=True)
            md_path = rdir / f"{p['project_id']}.md"
            md_path.write_text("# 失败应用\n\n总评分：7.0 / 10\n", encoding="utf-8")
            return {
                "project_id": p["project_id"],
                "project_name": p["project_name"],
                "department": p["department"],
                "owner": p["owner"],
                "date": run_date,
                "run_id": run_id,
                "status": "ok",
                "report_path": str(md_path),
            }

        sent_messages: list[str] = []

        class FakeSMTP:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def send_message(self, msg):
                sent_messages.append(str(msg["To"]))

        argv = [
            "run_daily.py",
            "--settings", str(self.settings_path),
            "--projects", str(self.projects_csv),
            "--only", "app-fail",
            "--date", orig_date,
            "--update-run-id", run_id,
        ]
        with mock.patch.object(sys, "argv", argv), \
             mock.patch.object(run_daily, "backend_problem", return_value=None), \
             mock.patch.object(run_daily, "network_problem", return_value=None), \
             mock.patch.object(run_daily, "scan_project", side_effect=fake_scan_project), \
             mock.patch.object(mailer, "_open_smtp", return_value=FakeSMTP()):
            rc = run_daily.main()

        self.assertEqual(rc, 0)
        self.assertEqual(len(sent_messages), 2)
        self.assertTrue(any("bob@example.com" in m for m in sent_messages))
        self.assertTrue(any("boss@example.com" in m for m in sent_messages))

    def test_web_server_start_scan_passes_target_run_and_validates(self) -> None:
        orig_date = "2026-12-10"
        run_id = "090000-oldbatch"
        run_file, _ = self._seed_partial_run(orig_date, run_id)

        # 1. 不存在的批次应报错
        bad = web_server._start_scan_task(
            {"only": ["app-fail"], "target_date": orig_date, "target_run_id": "nonexistent"},
            ROOT, self.settings_path, self.projects_csv, output_dir=self.outdir,
        )
        self.assertTrue(bad.get("bad_request"))

        # 2. dry_run 与原地重跑互斥
        bad_dry = web_server._start_scan_task(
            {"only": ["app-fail"], "target_date": orig_date, "target_run_id": run_id, "dry_run": True},
            ROOT, self.settings_path, self.projects_csv, output_dir=self.outdir,
        )
        self.assertTrue(bad_dry.get("bad_request"))

        # 3. 正在运行的批次返回 conflict
        data = json.loads(run_file.read_text(encoding="utf-8"))
        data["status"] = "running"
        run_file.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        conf = web_server._start_scan_task(
            {"only": ["app-fail"], "target_date": orig_date, "target_run_id": run_id},
            ROOT, self.settings_path, self.projects_csv, output_dir=self.outdir,
        )
        self.assertTrue(conf.get("conflict"))

        # 4. 恢复 partial 后正常启动，命令包含 --date 和 --update-run-id，且任务绑定原批次
        data["status"] = "partial"
        run_file.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        with mock.patch.object(web_server.threading, "Thread") as fake_thread:
            with web_server.SCAN_LOCK:
                web_server.SCAN_TASKS.clear()
            res = web_server._start_scan_task(
                {"only": ["app-fail"], "target_date": orig_date, "target_run_id": run_id},
                ROOT, self.settings_path, self.projects_csv, output_dir=self.outdir,
            )
            fake_thread.assert_called_once()
            tid = res["task_id"]
            self.assertIn(f"--date {orig_date}", res["command"])
            self.assertIn(f"--update-run-id {run_id}", res["command"])
            with web_server.SCAN_LOCK:
                task = web_server.SCAN_TASKS.pop(tid)
                self.assertEqual(task.get("run_date"), orig_date)
                self.assertEqual(task.get("run_id"), run_id)


if __name__ == "__main__":
    unittest.main()
