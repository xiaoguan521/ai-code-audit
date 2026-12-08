import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "runner"))

import platform_db  # noqa: E402
import web_server  # noqa: E402


class TestAppMetaFields(unittest.TestCase):
    def test_upsert_and_csv_roundtrip_with_app_fields(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            db = platform_db.PlatformDB(td_path / "platform.db")
            managed_csv = td_path / "projects.managed.csv"

            proj = db.upsert_project(
                {
                    "project_id": "demo-web-feature-preview-20b95aa3",
                    "project_name": "示例研发项目",
                    "app_name": "预览",
                    "app_code": "preview-pc-demo",
                    "department": "工具研发",
                    "owner": "张经理",
                    "git_url": "https://git.example.com/demo/frontEnd/demo-web.git",
                    "branch": "feature/preview",
                    "status": "在研",
                },
                managed_csv=managed_csv,
            )
            self.assertEqual(proj["project_name"], "示例研发项目")
            self.assertEqual(proj["app_name"], "预览")
            self.assertEqual(proj["app_code"], "preview-pc-demo")

            # Exported CSV must contain app_name and app_code and round-trip cleanly
            csv_text = managed_csv.read_text(encoding="utf-8")
            self.assertIn("app_name", csv_text)
            self.assertIn("app_code", csv_text)

            db2 = platform_db.PlatformDB(td_path / "platform2.db")
            res = db2.import_projects_csv(csv_text, mode="upsert")
            self.assertEqual(res["created"], 1)
            p2 = db2.get_project("demo-web-feature-preview-20b95aa3")
            assert p2 is not None
            self.assertEqual(p2["project_name"], "示例研发项目")
            self.assertEqual(p2["app_name"], "预览")
            self.assertEqual(p2["app_code"], "preview-pc-demo")

    def test_legacy_db_migration_extracts_app_meta_and_cleans_project_name(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "legacy.db"
            # Construct a legacy projects table without app_name / app_code
            conn = sqlite3.connect(db_path)
            conn.executescript(
                """
                CREATE TABLE projects (
                    project_id TEXT PRIMARY KEY,
                    project_name TEXT NOT NULL DEFAULT '',
                    department TEXT NOT NULL DEFAULT '',
                    owner TEXT NOT NULL DEFAULT '',
                    git_url TEXT NOT NULL DEFAULT '',
                    branch TEXT NOT NULL DEFAULT 'main',
                    status TEXT NOT NULL DEFAULT '在研',
                    tech_stack TEXT NOT NULL DEFAULT '',
                    project_type TEXT NOT NULL DEFAULT '',
                    core_flows TEXT NOT NULL DEFAULT '',
                    scope_out TEXT NOT NULL DEFAULT '',
                    materials_dir TEXT NOT NULL DEFAULT '',
                    weights TEXT NOT NULL DEFAULT '',
                    notes TEXT NOT NULL DEFAULT '',
                    loc_total INTEGER,
                    file_count INTEGER,
                    languages_json TEXT NOT NULL DEFAULT '{}',
                    last_commit_at TEXT,
                    last_commit_author TEXT NOT NULL DEFAULT '',
                    last_commit_subject TEXT NOT NULL DEFAULT '',
                    metrics_updated_at TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                INSERT INTO projects (
                    project_id, project_name, department, owner, git_url, branch, status, notes, created_at, updated_at
                ) VALUES (
                    'demo-web-feature-preview-20b95aa3',
                    '示例研发项目 / demo-web',
                    '工具研发',
                    '张经理',
                    'https://git.example.com/demo/frontEnd/demo-web.git',
                    'feature/preview',
                    '在研',
                    '应用: 预览 应用标识: preview-pc-demo | 源Excel行: 18; 来源项目: 示例研发项目',
                    '2026-12-01T00:00:00Z',
                    '2026-12-01T00:00:00Z'
                );
                """
            )
            conn.commit()
            conn.close()

            # Opening with PlatformDB should migrate schema & backfill cleanly
            db = platform_db.PlatformDB(db_path)
            proj = db.get_project("demo-web-feature-preview-20b95aa3")
            assert proj is not None
            self.assertEqual(proj["project_name"], "示例研发项目")
            self.assertEqual(proj["app_name"], "预览")
            self.assertEqual(proj["app_code"], "preview-pc-demo")

    def test_derive_app_name_prefers_explicit_app_name(self) -> None:
        self.assertEqual(
            platform_db.derive_app_name(
                "示例研发项目",
                "https://git.example.com/demo/frontEnd/demo-web.git",
                "demo-web-feature-email",
                app_name="邮箱-前端",
            ),
            "邮箱-前端",
        )
        self.assertEqual(
            platform_db.derive_app_name(
                "示例研发项目 / demo-web",
                "https://git.example.com/demo/frontEnd/demo-web.git",
                "demo-web-feature-email",
            ),
            "demo-web",
        )

    def test_overview_includes_app_name_and_app_code(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            out_dir = td_path / "out"
            out_dir.mkdir()
            db = platform_db.PlatformDB(td_path / "platform.db")
            managed_csv = td_path / "projects.csv"
            db.upsert_project(
                {
                    "project_id": "email-pc-demo-id",
                    "project_name": "示例研发项目",
                    "app_name": "邮箱-前端",
                    "app_code": "email-pc-demo",
                    "department": "工具研发",
                    "owner": "张经理",
                    "git_url": "https://git.example.com/demo/frontEnd/demo-web.git",
                    "branch": "feature/email",
                    "status": "在研",
                },
                managed_csv=managed_csv,
            )
            checklist = {"dimensions": [], "grades": []}
            ov = web_server._build_overview(out_dir, managed_csv, checklist, db=db)
            self.assertEqual(len(ov["rows"]), 1)
            row = ov["rows"][0]
            self.assertEqual(row["project_name"], "示例研发项目")
            self.assertEqual(row["app_name"], "邮箱-前端")
            self.assertEqual(row["app_code"], "email-pc-demo")


if __name__ == "__main__":
    unittest.main()
