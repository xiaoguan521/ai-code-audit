"""Tests for 2026-12-16 ledger requirements, defect fixes, and SQLite performance upgrades."""
from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "runner"))

import platform_db  # noqa: E402
import report_validate  # noqa: E402
import scoring  # noqa: E402
import web_server  # noqa: E402
import xlsx_export  # noqa: E402


class LedgerFixesAndPerfTests(unittest.TestCase):
    def test_parse_issues_filters_ips_and_prevents_column_or_row_shift(self) -> None:
        """回归缺陷1 & 缺陷2：过滤 IP/三段版本号，多检查项拆行不串行，6列表格按列名精准提取不丢证据不错位。"""
        md = """# 智能客服客户端 代码审查报告

## 风险问题清单

| 序号 | 级别 | 维度与检查项 | 问题描述与代码证据 | 影响 | 修复建议 |
|---|---|---|---|---|---|
| 1 | P0 | 安全性 6.1、6.2 | 硬编码内网地址 192.168.1.10 与 10.100.2.3，XStream 1.4.9 反序列化风险 | 可导致远程代码执行 | 升级组件并外置配置 |
| 2 | P2 | 稳定性 4.6 | src/pages/store.js 达 1954 行、69KB，另存在 store copy.js 遗留副本 | 巨型状态类难以维护与排错，修改影响面不可控 | 按领域拆分 store 并删除 copy 遗留文件 |
"""
        issues = report_validate._parse_issues(md)
        # 第一行拆成 6.1 和 6.2 两条，第二行是 4.6，共 3 条；绝不包含 192.168 / 10.100 / 1.4
        self.assertEqual([i["item_id"] for i in issues], ["6.1", "6.2", "4.6"])
        # 验证第 3 条（原报告第 2 行）等级、检查项、标题、证据、影响、建议全部精准对应，绝不串行或错列
        third = issues[2]
        self.assertEqual(third["level"], "P2")
        self.assertEqual(third["item_id"], "4.6")
        self.assertIn("store.js", third["title"])
        self.assertIn("1954", third["evidence_text"])
        self.assertIn("巨型状态类难以维护", third["impact"])
        self.assertIn("按领域拆分 store", third["suggestion"])

    def test_fenced_report_and_items_fallback_and_1to1_correspondence(self) -> None:
        """回归缺陷3 & 需求1/3/4：外层围栏解包、逐项表兜底、原地重跑自动再同步、导出含台账ID与三列、与报告导出 1:1 对应。"""
        checklist = scoring.load_checklist()
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td) / "output"
            db = platform_db.PlatformDB(out_dir / "state" / "platform.db")
            date_str = "2026-12-14"
            run_id = "173433-batch1"
            res_dir = out_dir / "results" / date_str / run_id
            rep_dir = out_dir / "reports" / date_str / run_id
            res_dir.mkdir(parents=True, exist_ok=True)
            rep_dir.mkdir(parents=True, exist_ok=True)

            # 1) 外层包 ```markdown 代码块的报告
            fenced_md = (
                "```markdown\n"
                "# 新疆公积金软件开发项目 代码审查报告\n\n"
                "## 风险问题清单\n\n"
                "| 编号 | 检查项 | 风险等级 | 问题标题 | 证据 | 影响 | 修复建议 |\n"
                "|---|---|---|---|---|---|---|\n"
                "| Q001 | 6.1 | P0 | SQL 字符串拼接 | src/Login.java:42 | 任意数据泄露 | 改用参数化查询 |\n"
                "| Q002 | 6.2 | P1 | 认证过滤器停用 | web.xml:15 | 未授权访问 | 恢复认证过滤器 |\n"
                "```\n"
            )
            (rep_dir / "app-xj").with_suffix(".md").write_text(fenced_md, encoding="utf-8")

            # 2) 无风险问题清单表格、但逐项检查表有 FAIL/WARN 的报告
            fallback_md = (
                "# 逐项兜底项目 代码审查报告\n\n"
                "## 分维度检查结果\n\n"
                "| 检查项 | 结论 | 风险等级 | 证据 | 说明 |\n"
                "|---|---|---|---|---|\n"
                "| 3.1 | FAIL | P1 | src/Job.java:10 | 空 catch 吞异常 |\n"
                "| 8.1 | WARN | P2 | tests/ | 缺少核心单元测试 |\n"
            )
            (rep_dir / "app-fb.md").write_text(fallback_md, encoding="utf-8")

            run_file = res_dir / "_run.json"
            run_file.write_text(json.dumps({
                "date": date_str,
                "run_id": run_id,
                "status": "partial",
                "finished_at": "2026-12-14T18:00:00+08:00",
                "projects": [
                    {"project_id": "app-xj", "project_name": "新疆公积金软件开发项目", "department": "住建", "owner": "程丽勉", "status": "ok"},
                    {"project_id": "app-fb", "project_name": "逐项兜底项目", "department": "住建", "owner": "张三", "status": "error", "error": "timeout"},
                ],
            }, ensure_ascii=False), encoding="utf-8")

            # 首次同步：只同步已成功的 app-xj（2条）
            s1 = web_server._sync_runs_to_ledger(out_dir, checklist, None, db, force=False)
            self.assertEqual(s1["inserted"], 2)

            # 模拟原地重跑补跑成功 app-fb，更新 _run.json（ensure mtime changes）
            time.sleep(0.02)
            run_file.write_text(json.dumps({
                "date": date_str,
                "run_id": run_id,
                "status": "complete",
                "finished_at": "2026-12-14T19:00:00+08:00",
                "retried_at": "2026-12-14T18:50:00+08:00",
                "projects": [
                    {"project_id": "app-xj", "project_name": "新疆公积金软件开发项目", "department": "住建", "owner": "程丽勉", "status": "ok"},
                    {"project_id": "app-fb", "project_name": "逐项兜底项目", "department": "住建", "owner": "张三", "status": "ok"},
                ],
            }, ensure_ascii=False), encoding="utf-8")

            # 非 force 常规同步应自动检测到 marker/mtime 变化，将 app-fb 的 2 条兜底问题同步入台账
            s2 = web_server._sync_runs_to_ledger(out_dir, checklist, None, db, force=False)
            self.assertEqual(s2["inserted"], 2)

            # 验证台账与「报告阅读 → 导出问题 CSV」数据源 1:1 对应（共 4 条）
            filtered_rep = web_server._build_filtered_batch_report(
                out_dir, date_str, run_id, checklist, None, db=db, level_raw="all"
            )
            paged = db.query_ledger_page(page=1, page_size=2, batch=f"{date_str} / {run_id}")
            self.assertEqual(paged["total"], 4)
            self.assertEqual(len(filtered_rep["issues"]), 4)
            self.assertEqual(len(paged["items"]), 2)
            self.assertEqual(paged["total_pages"], 2)
            self.assertEqual(paged["summary"]["p0"], 1)
            self.assertEqual(paged["summary"]["p1"], 2)
            self.assertEqual(paged["summary"]["p2_p3"], 1)

            # 验证导出表头含「台账ID」及「问题标题 / 证据 / 影响」三列，且每条记录台账ID唯一、可回传导入更新
            all_items = db.list_ledger_entries(batch=f"{date_str} / {run_id}")
            export_rows = web_server._ledger_rows_for_export(all_items)
            self.assertIn("台账ID", web_server.LEDGER_HEADERS)
            self.assertNotIn("项目ID", web_server.LEDGER_HEADERS)
            self.assertIn("问题标题", web_server.LEDGER_HEADERS)
            self.assertIn("证据", web_server.LEDGER_HEADERS)
            self.assertIn("影响", web_server.LEDGER_HEADERS)
            self.assertNotIn("问题明细", web_server.LEDGER_HEADERS)

            lid_idx = web_server.LEDGER_HEADERS.index("台账ID")
            title_idx = web_server.LEDGER_HEADERS.index("问题标题")
            ev_idx = web_server.LEDGER_HEADERS.index("证据")
            imp_idx = web_server.LEDGER_HEADERS.index("影响")
            remark_idx = web_server.LEDGER_HEADERS.index("备注")
            exported_ids = [r[lid_idx] for r in export_rows]
            self.assertEqual(len(exported_ids), len(set(exported_ids)))
            xj_item = next(it for it in all_items if it["project_id"] == "app-xj" and it["title"] == "SQL 字符串拼接")
            xj_row = next(r for r in export_rows if r[lid_idx] == xj_item["id"])
            self.assertEqual(xj_row[title_idx], "SQL 字符串拼接")
            self.assertEqual(xj_row[ev_idx], "src/Login.java:42")
            self.assertEqual(xj_row[imp_idx], "任意数据泄露")

            # 验证支持按台账ID查询（含仅存在于 id、不在文本中的数字）
            with db._lock, db._connect() as conn:
                conn.execute("UPDATE audit_ledger SET id = 8848 WHERE id = ?", (xj_item["id"],))
            xj_item["id"] = 8848
            all_items = db.list_ledger_entries(batch=f"{date_str} / {run_id}")
            export_rows = web_server._ledger_rows_for_export(all_items)
            xj_row = next(r for r in export_rows if r[lid_idx] == 8848)
            found_by_id = db.query_ledger_page(page=1, page_size=10, batch=f"{date_str} / {run_id}", q="8848")
            self.assertEqual([it["id"] for it in found_by_id["items"]], [8848])

            # 导出成 xlsx 并修改备注后回传导入，验证新表头完美兼容
            xj_row[remark_idx] = "已排期修复"
            xlsx_bytes = xlsx_export.build_xlsx_bytes(web_server.LEDGER_HEADERS, export_rows)
            hdrs, parsed_rows = xlsx_export.parse_xlsx_bytes(xlsx_bytes)
            imp_res = db.bulk_import_ledger_batch(
                hdrs, parsed_rows, target_batch=f"{date_str} / {run_id}", updated_by="admin"
            )
            self.assertEqual(imp_res["updated"], 1)

            # 验证 Excel 浮点格式台账ID（如 "1.0"）可正常匹配；不存在/非法显式台账ID应跳过报错而非模糊误匹配
            float_row = list(xj_row)
            float_row[lid_idx] = f"{xj_item['id']}.0"
            float_row[remark_idx] = "浮点ID更新"
            bad_id_row = list(xj_row)
            bad_id_row[lid_idx] = "999999"
            bad_id_row[remark_idx] = "不应误匹配"
            invalid_id_row = list(xj_row)
            invalid_id_row[lid_idx] = "ABC"
            invalid_id_row[remark_idx] = "非法ID"
            imp_edge = db.bulk_import_ledger_batch(
                web_server.LEDGER_HEADERS,
                [[str(v) for v in float_row], [str(v) for v in bad_id_row], [str(v) for v in invalid_id_row]],
                target_batch=f"{date_str} / {run_id}",
                updated_by="admin",
            )
            self.assertEqual(imp_edge["updated"], 1)
            self.assertEqual(imp_edge["skipped"], 2)
            self.assertEqual(len(imp_edge["errors"]), 2)
            self.assertEqual(db.get_ledger_entry(xj_item["id"])["remark"], "浮点ID更新")

            # 回归：导入文件仅含「项目id」/「project_id」列（无台账ID列）时，不得误绑定为台账ID报错跳过
            for pid_header in ("项目id", "project_id"):
                legacy_res = db.bulk_import_ledger_batch(
                    [pid_header, "检查项", "问题标题", "备注"],
                    [["app-xj", "6.1", "SQL 字符串拼接", f"兼容_{pid_header}"]],
                    target_batch=f"{date_str} / {run_id}",
                    updated_by="admin",
                )
                self.assertEqual(legacy_res["updated"], 1)
                self.assertEqual(legacy_res["skipped"], 0)
                self.assertEqual(db.get_ledger_entry(xj_item["id"])["remark"], f"兼容_{pid_header}")
            db.close()

    def test_bounded_connection_pool_under_many_short_threads(self) -> None:
        """验证有界连接池在 ThreadingHTTPServer 类似短线程高频并发下不会泄漏连接。"""
        with tempfile.TemporaryDirectory() as td:
            db = platform_db.PlatformDB(Path(td) / "platform.db")
            db.sync_ledger_entries("2026-12-14", "r1", [{
                "project_id": "p1", "project_name": "项目1", "level": "P0",
                "item_id": "6.1", "title": "t1", "fingerprint": "fp1",
            }])
            errors: list[Exception] = []

            def worker() -> None:
                try:
                    res = db.query_ledger_page(page=1, page_size=10)
                    assert res["total"] == 1
                    opts = db.ledger_filter_options()
                    assert len(opts["batches"]) == 1
                except Exception as exc:  # noqa: BLE001
                    errors.append(exc)

            threads = [threading.Thread(target=worker) for _ in range(40)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

            self.assertEqual(errors, [])
            self.assertLessEqual(db._pool.qsize(), 16)
            db.close()
            self.assertEqual(db._pool.qsize(), 0)

    def test_regular_user_cannot_edit_or_import_ledger_via_http(self) -> None:
        """验证普通用户可查台账，但调用 /api/ledger/<id>/update 和 /api/ledger/import 均返回 403。"""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            out_dir = root / "output"
            out_dir.mkdir(parents=True)
            settings_path = root / "settings.json"
            settings_path.write_text(json.dumps({"output_dir": str(out_dir)}), encoding="utf-8")
            projects_csv = root / "projects.csv"
            projects_csv.write_text(
                "project_id,project_name,git_url,branch,department,owner,status\n"
                "app-u,用户项目,https://example.com/u.git,main,研发,普通用户,在研\n",
                encoding="utf-8",
            )
            db = platform_db.PlatformDB(out_dir / "state" / "platform.db")
            db.create_user(username="normalu", password="Password123!", role="user", display_name="普通用户")
            db.sync_ledger_entries("2026-12-14", "r1", [{
                "project_id": "app-u", "project_name": "用户项目", "owner": "普通用户",
                "level": "P1", "item_id": "6.1", "title": "硬编码密钥", "fingerprint": "fp-u1",
            }])
            entry_id = db.list_ledger_entries()[0]["id"]
            token = db.create_session(db.authenticate("normalu", "Password123!")["id"])

            server = ThreadingHTTPServer(("127.0.0.1", 0), web_server.AuditHandler)
            server.cfg = {  # type: ignore[attr-defined]
                "output_dir": out_dir,
                "settings_path": settings_path,
                "projects_csv": projects_csv,
                "scan_statuses": ["在研"],
                "dist_dir": root / "dist_missing",
                "checklist": scoring.load_checklist(),
                "auth_token": "",
                "db": db,
                "workdir": root / "work",
            }
            port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                def _req(method: str, path: str, body: dict | None = None) -> int:
                    data = json.dumps(body).encode("utf-8") if body is not None else None
                    req = urllib.request.Request(
                        f"http://127.0.0.1:{port}{path}",
                        data=data,
                        method=method,
                        headers={
                            "Cookie": f"audit_session={token}",
                            "Content-Type": "application/json",
                        },
                    )
                    try:
                        with urllib.request.urlopen(req, timeout=5) as resp:
                            return resp.status
                    except urllib.error.HTTPError as e:
                        return e.code

                # 普通用户可查看台账（200）
                self.assertEqual(_req("GET", "/api/ledger"), 200)
                # 普通用户禁止编辑单条台账（403）
                self.assertEqual(_req("POST", f"/api/ledger/{entry_id}/update", {"remark": "hack"}), 403)
                # 普通用户禁止批量导入修改台账（403）
                self.assertEqual(_req("POST", "/api/ledger/import", {"batch": "2026-12-14 / r1", "csv_text": "a,b\n1,2"}), 403)
            finally:
                server.shutdown()
                server.server_close()
                db.close()


if __name__ == "__main__":
    unittest.main()
