import io
import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "runner"))

import platform_db  # noqa: E402
import web_server  # noqa: E402


class TestBatchExportReports(unittest.TestCase):
    def _setup_fixture(self, td: Path):
        out_dir = td / "out"
        out_dir.mkdir()
        db = platform_db.PlatformDB(td / "platform.db")
        managed_csv = td / "projects.csv"

        projects = [
            {
                "project_id": "app-a1",
                "project_name": "示例项目甲",
                "app_name": "前端门户",
                "app_code": "portal-fe",
                "department": "工具研发",
                "owner": "张经理",
                "git_url": "https://git.example.com/demo/portal-fe.git",
                "branch": "main",
                "status": "在研",
            },
            {
                "project_id": "app-a2",
                "project_name": "示例项目甲",
                "app_name": "后端服务",
                "app_code": "portal-be",
                "department": "工具研发",
                "owner": "张经理",
                "git_url": "https://git.example.com/demo/portal-be.git",
                "branch": "main",
                "status": "在研",
            },
            {
                "project_id": "app-b1",
                "project_name": "示例项目乙",
                "app_name": "数据同步",
                "app_code": "sync-svc",
                "department": "数据研发",
                "owner": "李经理",
                "git_url": "https://git.example.com/demo/sync-svc.git",
                "branch": "release",
                "status": "在研",
            },
        ]
        for p in projects:
            db.upsert_project(p, managed_csv=managed_csv)

        # Older batch: 2026-12-09 / run-old (contains app-a1 old + app-b1)
        self._write_run(
            out_dir, "2026-12-09", "run-old",
            [
                {"project_id": "app-a1", "status": "ok"},
                {"project_id": "app-b1", "status": "ok"},
            ],
            {
                "app-a1": "# 旧版前端门户报告\n\n旧批次内容",
                "app-b1": "# 数据同步报告\n\n项目乙内容",
            },
        )
        # Newer batch: 2026-12-10 / run-new (contains app-a1 new + app-a2)
        self._write_run(
            out_dir, "2026-12-10", "run-new",
            [
                {"project_id": "app-a1", "status": "ok"},
                {"project_id": "app-a2", "status": "ok"},
            ],
            {
                "app-a1": "# 新版前端门户报告\n\n新批次内容",
                "app-a2": "# 后端服务报告\n\n后端内容",
            },
        )
        checklist = {"dimensions": [], "grades": []}
        return out_dir, managed_csv, db, checklist

    @staticmethod
    def _write_run(out_dir: Path, date_str: str, run_id: str, projects: list[dict], reports: dict[str, str]) -> None:
        res_dir = out_dir / "results" / date_str / run_id
        rep_dir = out_dir / "reports" / date_str / run_id
        res_dir.mkdir(parents=True, exist_ok=True)
        rep_dir.mkdir(parents=True, exist_ok=True)
        (res_dir / "_run.json").write_text(
            json.dumps({"date": date_str, "run_id": run_id, "status": "completed", "projects": projects}),
            encoding="utf-8",
        )
        for pid, md in reports.items():
            (rep_dir / f"{pid}.md").write_text(md, encoding="utf-8")

    def test_options_batch_vs_latest_and_permissions(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out_dir, managed_csv, db, _ = self._setup_fixture(Path(td))

            opt_batch, err = web_server._build_batch_export_options(
                out_dir, managed_csv, db, scope="batch", date_str="2026-12-10", run_id="run-new"
            )
            self.assertIsNone(err)
            assert opt_batch is not None
            self.assertEqual(opt_batch["total_projects"], 1)
            self.assertEqual(opt_batch["total_apps"], 2)
            self.assertEqual(opt_batch["projects"][0]["project_group"], "示例项目甲")

            opt_latest, err2 = web_server._build_batch_export_options(
                out_dir, managed_csv, db, scope="latest"
            )
            self.assertIsNone(err2)
            assert opt_latest is not None
            self.assertEqual(opt_latest["total_projects"], 2)
            self.assertEqual(opt_latest["total_apps"], 3)

            # Permission filter: only app-b1 allowed
            opt_perm, err3 = web_server._build_batch_export_options(
                out_dir, managed_csv, db, scope="latest", allowed_pids={"app-b1"}
            )
            self.assertIsNone(err3)
            assert opt_perm is not None
            self.assertEqual(opt_perm["total_projects"], 1)
            self.assertEqual(opt_perm["projects"][0]["project_group"], "示例项目乙")

    def test_zip_export_docx_and_latest_md_no_summary(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out_dir, managed_csv, db, checklist = self._setup_fixture(Path(td))

            # 1) DOCX batch export for 示例项目甲
            zip_bytes, meta, err = web_server._build_batch_export_zip(
                out_dir, checklist, managed_csv, db,
                scope="batch", date_str="2026-12-10", run_id="run-new",
                project_groups=["示例项目甲"], fmt="docx",
            )
            self.assertIsNone(err)
            assert zip_bytes is not None
            self.assertEqual(meta["project_count"], 1)
            self.assertEqual(meta["file_count"], 2)
            with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
                names = sorted(zf.namelist())
                self.assertEqual(
                    names,
                    [
                        "示例项目甲/前端门户_portal-fe.docx",
                        "示例项目甲/后端服务_portal-be.docx",
                    ],
                )
                for n in names:
                    self.assertTrue(zf.read(n).startswith(b"PK"))

            # 2) Latest MD export across both projects — app-a1 must come from newer batch
            zip_md, meta_md, err_md = web_server._build_batch_export_zip(
                out_dir, checklist, managed_csv, db,
                scope="latest",
                project_groups=["示例项目甲", "示例项目乙"],
                fmt="md",
            )
            self.assertIsNone(err_md)
            assert zip_md is not None
            self.assertEqual(meta_md["project_count"], 2)
            self.assertEqual(meta_md["file_count"], 3)
            with zipfile.ZipFile(io.BytesIO(zip_md)) as zf:
                names = sorted(zf.namelist())
                self.assertEqual(
                    set(names),
                    {
                        "示例项目甲/前端门户_portal-fe.md",
                        "示例项目甲/后端服务_portal-be.md",
                        "示例项目乙/数据同步_sync-svc.md",
                    },
                )
                self.assertIn("新批次内容", zf.read("示例项目甲/前端门户_portal-fe.md").decode("utf-8"))
                self.assertIn("项目乙内容", zf.read("示例项目乙/数据同步_sync-svc.md").decode("utf-8"))

    def test_safe_zip_part_sanitizes_traversal(self) -> None:
        s = web_server._safe_zip_part("../../etc/passwd:test*")
        self.assertNotIn("..", s)
        self.assertNotIn("/", s)
        self.assertNotIn(":", s)
        self.assertNotIn("*", s)


if __name__ == "__main__":
    unittest.main()
