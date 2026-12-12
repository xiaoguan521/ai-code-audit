"""周/月代码变更报告集成测试：验证期初/新增/删除/期末代码量计算、四维度聚合及 Markdown/Word 导出。"""
from __future__ import annotations

import io
import os
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "runner"))

import docx_export  # noqa: E402
import platform_db  # noqa: E402
import web_server  # noqa: E402


def _git(repo: Path, *args: str, date_iso: str | None = None) -> None:
    env = os.environ.copy()
    env.update({
        "GIT_AUTHOR_NAME": "Tester",
        "GIT_AUTHOR_EMAIL": "tester@example.com",
        "GIT_COMMITTER_NAME": "Tester",
        "GIT_COMMITTER_EMAIL": "tester@example.com",
    })
    if date_iso:
        env["GIT_AUTHOR_DATE"] = date_iso
        env["GIT_COMMITTER_DATE"] = date_iso
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    _ = proc


class CodeChangeReportTest(unittest.TestCase):
    def test_weekly_and_monthly_reports_with_git_history_and_docx(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            out_dir = base / "output"
            work_dir = base / "work"
            out_dir.mkdir(parents=True, exist_ok=True)
            db = platform_db.PlatformDB(out_dir / "state" / "platform.db")

            # 创建 2 个属于同一项目「手机公积金研发项目」的 Git 仓库 + 1 个另一项目仓库
            repo_a = work_dir / "app-a" / "repo"
            repo_a.mkdir(parents=True)
            _git(repo_a, "init", "-b", "main")
            # 11 月期初 10 行（2026-10-20 提交）
            (repo_a / "main.py").write_text("\n".join(f"x{i} = {i}" for i in range(10)) + "\n", encoding="utf-8")
            _git(repo_a, "add", "main.py")
            _git(repo_a, "commit", "-m", "init", date_iso="2026-10-20T10:00:00+08:00")
            # 2026-11-10（2026-W46 / 2026-11）新增 5 行、删除 2 行 -> 变为 13 行
            lines = [f"x{i} = {i}" for i in range(2, 10)] + [f"n{i} = {i}" for i in range(5)]
            (repo_a / "main.py").write_text("\n".join(lines) + "\n", encoding="utf-8")
            _git(repo_a, "add", "main.py")
            _git(repo_a, "commit", "-m", "nov feature", date_iso="2026-11-10T14:00:00+08:00")
            # 2026-12-02（周期之后）再新增 3 行 -> 当前 16 行
            lines.extend(["a = 1", "b = 2", "c = 3"])
            (repo_a / "main.py").write_text("\n".join(lines) + "\n", encoding="utf-8")
            _git(repo_a, "add", "main.py")
            _git(repo_a, "commit", "-m", "dec feature", date_iso="2026-12-02T11:00:00+08:00")

            # 写入项目台账
            db.upsert_project({
                "project_id": "app-a",
                "project_name": "手机公积金研发项目 / app-a",
                "department": "数字住建应用模型研发",
                "owner": "张三、李四",
                "git_url": "https://git.example.com/a/app-a.git",
                "branch": "main",
                "status": "在研",
            })
            db.update_project_metrics("app-a", loc_total=16, file_count=1, languages={"Python": 16}, last_commit_at="2026-12-02T11:00:00+08:00")

            db.upsert_project({
                "project_id": "app-b",
                "project_name": "手机公积金研发项目 / app-b",
                "department": "数字住建应用模型研发",
                "owner": "张三",
                "git_url": "https://git.example.com/a/app-b.git",
                "branch": "main",
                "status": "在研",
            })
            db.update_project_metrics("app-b", loc_total=100, file_count=2, languages={"Python": 100}, last_commit_at=None)

            db.upsert_project({
                "project_id": "tool-c",
                "project_name": "工具平台项目 / tool-c",
                "department": "工具研发",
                "owner": "王五",
                "git_url": "https://git.example.com/t/tool-c.git",
                "branch": "main",
                "status": "在研",
            })
            db.update_project_metrics("tool-c", loc_total=50, file_count=1, languages={"Python": 50}, last_commit_at=None)

            # 1. 周代码变更报告（2026-W46: 2026-11-09 ~ 2026-11-15）
            weekly = web_server._build_code_change_report(
                out_dir, None, db, None, report_type="weekly", period="2026-W46"
            )
            self.assertEqual(weekly["period"], "2026-W46")
            self.assertEqual(weekly["start_date"], "2026-11-09")
            self.assertEqual(weekly["end_date"], "2026-11-15")
            self.assertEqual(len(weekly["sections"]), 1)
            proj_rows = {r["name"]: r for r in weekly["sections"][0]["rows"]}
            # app-a: 期初 10, 新增 5, 删除 2, 期末 13; app-b: 期初 100, 期末 100 -> 合计 期初 110, 新增 5, 删除 2, 期末 113
            self.assertEqual(proj_rows["手机公积金研发项目"]["opening_loc"], 110)
            self.assertEqual(proj_rows["手机公积金研发项目"]["added_lines"], 5)
            self.assertEqual(proj_rows["手机公积金研发项目"]["deleted_lines"], 2)
            self.assertEqual(proj_rows["手机公积金研发项目"]["closing_loc"], 113)
            self.assertIn("| 项目名称 | 期初代码量 | 新增代码量 | 删除代码量 | 期末代码量 |", weekly["markdown"])

            # 验证周报 Word (.docx) 导出
            w_docx = docx_export.markdown_to_docx_bytes(weekly["markdown"], title=weekly["title"])
            self.assertTrue(w_docx.startswith(b"PK\x03\x04"))
            with zipfile.ZipFile(io.BytesIO(w_docx)) as zf:
                doc_xml = zf.read("word/document.xml").decode("utf-8")
                self.assertIn("手机公积金研发项目", doc_xml)
                self.assertIn("期初代码量", doc_xml)

            # 2. 月代码变更报告（2026-11）—— 四个维度
            monthly = web_server._build_code_change_report(
                out_dir, None, db, None, report_type="monthly", period="2026-11"
            )
            self.assertEqual(monthly["period"], "2026-11")
            self.assertEqual(monthly["start_date"], "2026-11-01")
            self.assertEqual(monthly["end_date"], "2026-11-30")
            sec_keys = [s["key"] for s in monthly["sections"]]
            self.assertEqual(sec_keys, ["department", "project", "app", "owner"])

            dept_map = {r["name"]: r for r in monthly["sections"][0]["rows"]}
            self.assertEqual(dept_map["数字住建应用模型研发"]["opening_loc"], 110)
            self.assertEqual(dept_map["数字住建应用模型研发"]["added_lines"], 5)
            self.assertEqual(dept_map["数字住建应用模型研发"]["deleted_lines"], 2)
            self.assertEqual(dept_map["数字住建应用模型研发"]["closing_loc"], 113)

            owner_map = {r["name"]: r for r in monthly["sections"][3]["rows"]}
            # 李四只管 app-a（多人共管拆分生效）
            self.assertEqual(owner_map["李四"]["opening_loc"], 10)
            self.assertEqual(owner_map["李四"]["added_lines"], 5)
            self.assertEqual(owner_map["李四"]["deleted_lines"], 2)
            self.assertEqual(owner_map["李四"]["closing_loc"], 13)
            self.assertIn("按板块维度统计", monthly["markdown"])
            self.assertIn("按项目名称维度统计", monthly["markdown"])
            self.assertIn("按应用维度统计", monthly["markdown"])
            self.assertIn("按项目经理维度统计", monthly["markdown"])

            m_docx = docx_export.markdown_to_docx_bytes(monthly["markdown"], title=monthly["title"])
            self.assertTrue(m_docx.startswith(b"PK\x03\x04"))

            # 3. 非法周期格式校验
            with self.assertRaises(ValueError):
                web_server._parse_code_change_period("weekly", "2026-99")
            with self.assertRaises(ValueError):
                web_server._parse_code_change_period("monthly", "2026-13")

    def test_cross_batch_weekly_summary_wow_comparison(self) -> None:
        import json

        checklist = json.loads((ROOT / "config" / "checklist.json").read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td) / "output"
            db = platform_db.PlatformDB(out_dir / "state" / "platform.db")
            db.upsert_project({
                "project_id": "app-a",
                "project_name": "手机公积金研发项目 / app-a",
                "department": "数字住建应用模型研发",
                "owner": "张三",
                "git_url": "https://git.example.com/a/app-a.git",
                "branch": "main",
                "status": "在研",
            })
            db.upsert_project({
                "project_id": "app-b",
                "project_name": "工具平台项目 / app-b",
                "department": "工具研发",
                "owner": "李四",
                "git_url": "https://git.example.com/b/app-b.git",
                "branch": "main",
                "status": "在研",
            })

            def _write_run(date_str: str, run_id: str, projects: list[dict]) -> None:
                run_dir = out_dir / "results" / date_str / run_id
                run_dir.mkdir(parents=True, exist_ok=True)
                (run_dir / "_run.json").write_text(
                    json.dumps({"date": date_str, "run_id": run_id, "projects": projects}, ensure_ascii=False),
                    encoding="utf-8",
                )

            # 上周（2026-W48: 2026-11-23 ~ 2026-11-29）
            _write_run("2026-11-25", "run-prev", [
                {
                    "project_id": "app-a", "project_name": "手机公积金研发项目 / app-a",
                    "department": "数字住建应用模型研发", "owner": "张三", "status": "ok",
                    "report_scores": {"total": 6.0, "security_score": 5.0, "counts": {"P0": 3, "P1": 5, "P2": 2, "P3": 1}},
                },
                {
                    "project_id": "app-b", "project_name": "工具平台项目 / app-b",
                    "department": "工具研发", "owner": "李四", "status": "ok",
                    "report_scores": {"total": 8.0, "security_score": 7.0, "counts": {"P0": 0, "P1": 2, "P2": 1, "P3": 0}},
                },
            ])

            # 本周（2026-W49: 2026-11-30 ~ 2026-12-06）跨 2 个批次，app-a 扫描 2 次应取最新一次
            _write_run("2026-12-01", "run-cur-1", [
                {
                    "project_id": "app-a", "project_name": "手机公积金研发项目 / app-a",
                    "department": "数字住建应用模型研发", "owner": "张三", "status": "ok",
                    "report_scores": {"total": 6.2, "security_score": 5.5, "counts": {"P0": 2, "P1": 4, "P2": 2, "P3": 1}},
                },
            ])
            _write_run("2026-12-03", "run-cur-2", [
                {
                    "project_id": "app-a", "project_name": "手机公积金研发项目 / app-a",
                    "department": "数字住建应用模型研发", "owner": "张三", "status": "ok",
                    "report_scores": {"total": 7.0, "security_score": 6.5, "counts": {"P0": 1, "P1": 3, "P2": 2, "P3": 1}},
                },
                {
                    "project_id": "app-b", "project_name": "工具平台项目 / app-b",
                    "department": "工具研发", "owner": "李四", "status": "ok",
                    "report_scores": {"total": 8.2, "security_score": 7.5, "counts": {"P0": 0, "P1": 1, "P2": 1, "P3": 0}},
                },
            ])

            res = web_server._build_weekly_cross_batch_summary(
                out_dir, checklist, None, db, week="2026-W49"
            )
            self.assertEqual(res["week"], "2026-W49")
            self.assertEqual(res["prev_week"], "2026-W48")
            self.assertEqual(res["batch_count"], 2)
            self.assertEqual(res["app_count"], 2)
            md = res["markdown"]
            # 平均总分：上周 7.00 -> 本周 7.60（↑0.60）
            self.assertIn("↑0.60", md)
            # P0：上周 3 -> 本周 1（↓2）
            self.assertIn("↓2", md)
            # P1：上周 7 -> 本周 4（↓3）
            self.assertIn("↓3", md)
            # Word 导出
            docx_bytes = docx_export.markdown_to_docx_bytes(md, title=res["title"])
            self.assertTrue(docx_bytes.startswith(b"PK\x03\x04"))

    def test_ledger_per_batch_sync_no_weekly_cadence_skip(self) -> None:
        """每个批次忠实记录全部等级问题（不做 1/2/3 周频次跳过），新批次自动继承历史人工填报。"""
        with tempfile.TemporaryDirectory() as td:
            db = platform_db.PlatformDB(Path(td) / "platform.db")

            def _entries() -> list[dict]:
                return [
                    {"project_id": "app-1", "project_name": "项目A", "app_name": "应用1", "level": "P0", "item_id": "1.1", "title": "p0 issue", "fingerprint": "fp-p0"},
                    {"project_id": "app-1", "project_name": "项目A", "app_name": "应用1", "level": "P1", "item_id": "2.1", "title": "p1 issue", "fingerprint": "fp-p1"},
                    {"project_id": "app-1", "project_name": "项目A", "app_name": "应用1", "level": "P2", "item_id": "3.1", "title": "p2 issue", "fingerprint": "fp-p2"},
                    {"project_id": "app-1", "project_name": "项目A", "app_name": "应用1", "level": "P3", "item_id": "4.1", "title": "p3 issue", "fingerprint": "fp-p3"},
                ]

            r1 = db.sync_ledger_entries("2026-11-02", "w1-a", _entries())
            r2 = db.sync_ledger_entries("2026-11-05", "w1-b", _entries())
            r3 = db.sync_ledger_entries("2026-11-09", "w2", _entries())
            self.assertEqual(r1["inserted"], 4)
            self.assertEqual(r1["skipped_cadence"], 0)
            self.assertEqual(r2["inserted"], 4)
            self.assertEqual(r2["inherited"], 4)
            self.assertEqual(r3["inserted"], 4)
            self.assertEqual(r3["skipped_cadence"], 0)
            self.assertEqual(len(db.list_ledger_entries()), 12)
            self.assertEqual(len(db.list_ledger_entries(batch="2026-11-09 / w2")), 4)

    def test_ledger_same_fingerprint_different_level_no_unique_conflict(self) -> None:
        """同批次出现同指纹但不同等级的问题时，不应触发 UNIQUE 约束冲突，并保留更高风险等级。"""
        with tempfile.TemporaryDirectory() as td:
            db = platform_db.PlatformDB(Path(td) / "platform.db")

            # 1. 同批次内同一 (project_id, fingerprint) 同时出现 P2 与 P1（以及 P3 与 P2）
            res1 = db.sync_ledger_entries(
                "2026-11-02",
                "w1",
                [
                    {"project_id": "app-1", "project_name": "项目A", "level": "P2", "item_id": "1.1", "title": "dup issue", "fingerprint": "fp-same"},
                    {"project_id": "app-1", "project_name": "项目A", "level": "P1", "item_id": "1.1", "title": "dup issue", "fingerprint": "fp-same"},
                    {"project_id": "app-1", "project_name": "项目A", "level": "P3", "item_id": "2.1", "title": "dup p2p3", "fingerprint": "fp-p2p3"},
                    {"project_id": "app-1", "project_name": "项目A", "level": "P2", "item_id": "2.1", "title": "dup p2p3", "fingerprint": "fp-p2p3"},
                ],
            )
            self.assertEqual(res1["inserted"], 2)
            rows = {r["fingerprint"]: r for r in db.list_ledger_entries(batch="2026-11-02 / w1")}
            self.assertEqual(rows["fp-same"]["level"], "P1")
            self.assertEqual(rows["fp-p2p3"]["level"], "P2")

            # 2. 新批次同指纹等级变化（W2 中 fp-same 变为 P0）：独立记录为新批次行并继承历史填报
            res2 = db.sync_ledger_entries(
                "2026-11-09",
                "w2",
                [
                    {"project_id": "app-1", "project_name": "项目A", "level": "P0", "item_id": "1.1", "title": "dup issue", "fingerprint": "fp-same"},
                ],
            )
            self.assertEqual(res2["inserted"], 1)
            self.assertEqual(res2["inherited"], 1)
            rows_w2 = {r["fingerprint"]: r for r in db.list_ledger_entries(batch="2026-11-09 / w2")}
            self.assertEqual(rows_w2["fp-same"]["level"], "P0")

            # 3. 软删除某批次记录后，重新同步该批次不会再次拉回
            db.delete_ledger_entries([rows_w2["fp-same"]["id"]], deleted_by="admin")
            res3 = db.sync_ledger_entries(
                "2026-11-09",
                "w2",
                [
                    {"project_id": "app-1", "project_name": "项目A", "level": "P0", "item_id": "1.1", "title": "dup issue", "fingerprint": "fp-same"},
                ],
            )
            self.assertEqual(res3["skipped_deleted"], 1)
            self.assertEqual(len(db.list_ledger_entries(batch="2026-11-09 / w2")), 0)


if __name__ == "__main__":
    unittest.main()
