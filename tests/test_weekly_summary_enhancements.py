"""Tests for weekly cross-batch summary enhancements:
- 2.2 板块维度各等级问题解决情况（方案A：按应用各自首次成功扫描周为初始基线；净增显示负数；仅统计本周覆盖应用）
- 3.2 项目维度各等级问题解决情况
- 4.1 较上周减少较多的前 10 名问题明细（降序）
- 4.2 较上周增加较多的前 10 名问题明细（降序）
- Word (.docx) 导出兼容性
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "runner"))

import docx_export  # noqa: E402
import platform_db  # noqa: E402
import scoring  # noqa: E402
import web_server  # noqa: E402


def _make_report_md(title: str, issues: list[tuple[str, str, str]]) -> str:
    """生成最小可用 Markdown 审查报告（含风险问题清单表格，供 _parse_issues 解析）。"""
    lines = [
        f"# {title} 代码审查报告",
        "",
        "## 执行摘要",
        "总评分：7.0 / 10，安全评分：6.5 / 10。",
        "",
        "## 风险问题清单",
        "",
        "| 编号 | 检查项 | 风险等级 | 问题标题 | 证据 |",
        "|---|---|---|---|---|",
    ]
    for idx, (item_id, lv, iss_title) in enumerate(issues, 1):
        lines.append(f"| Q{idx:03d} | {item_id} | {lv} | {iss_title} | src/a.py:{idx} |")
    return "\n".join(lines) + "\n"


class WeeklySummaryEnhancementTests(unittest.TestCase):
    def test_dept_project_resolution_and_top10_delta(self) -> None:
        checklist = scoring.load_checklist()
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td) / "output"
            db = platform_db.PlatformDB(out_dir / "state" / "platform.db")

            def _write_run(date_str: str, run_id: str, items: list[dict]) -> None:
                res_dir = out_dir / "results" / date_str / run_id
                rep_dir = out_dir / "reports" / date_str / run_id
                res_dir.mkdir(parents=True, exist_ok=True)
                rep_dir.mkdir(parents=True, exist_ok=True)
                recs = []
                for it in items:
                    pid = it["project_id"]
                    md_path = rep_dir / f"{pid}.md"
                    md_path.write_text(_make_report_md(it["project_name"], it["issues"]), encoding="utf-8")
                    recs.append({
                        "project_id": pid,
                        "project_name": it["project_name"],
                        "department": it["department"],
                        "owner": it.get("owner", "张三"),
                        "status": "ok",
                        "report_path": str(md_path),
                        "report_scores": {"total": it.get("total", 7.0), "security_score": it.get("sec", 6.5)},
                    })
                (res_dir / "_run.json").write_text(
                    json.dumps({
                        "date": date_str,
                        "run_id": run_id,
                        "status": "complete",
                        "projects": recs,
                    }, ensure_ascii=False),
                    encoding="utf-8",
                )

            # W48（2026-11-24）：app-a 首次扫描（P0=3, P1=1）；app-gone 仅在 W48 扫描、W50 未扫描（不应纳入 W50 统计）
            _write_run("2026-11-24", "run-w48", [
                {
                    "project_id": "app-a",
                    "project_name": "业务关联方管理工具研发项目 / app-a",
                    "department": "工具研发",
                    "issues": [
                        ("6.1", "P0", "硬编码明文密码密钥"),
                        ("6.1", "P0", "硬编码 secret token"),
                        ("6.2", "P0", "SQL注入拼接动态表名"),
                        ("3.1", "P1", "空 catch 吞异常静默失败"),
                    ],
                },
                {
                    "project_id": "app-gone",
                    "project_name": "已下线项目 / app-gone",
                    "department": "工具研发",
                    "issues": [
                        ("6.1", "P0", "硬编码明文口令"),
                    ],
                },
            ])

            # W49（2026-12-02，上周）：
            # - app-a：硬编码 P0 有 4 条，配置硬编码 P0 有 2 条，异常静默 P1 有 1 条，硬编码 P3 有 1 条
            # - app-b：首次扫描（W49 为其初始周），P0=1，P2=1
            _write_run("2026-12-02", "run-w49", [
                {
                    "project_id": "app-a",
                    "project_name": "业务关联方管理工具研发项目 / app-a",
                    "department": "工具研发",
                    "issues": [
                        ("6.1", "P0", "硬编码明文密码和 SQL注入"),  # 同时含两个关键词，按规则只归首个类别「硬编码/明文凭据」
                        ("6.1", "P0", "硬编码 apikey"),
                        ("6.1", "P0", "明文 secret"),
                        ("6.1", "P0", "明文 token"),
                        ("1.2", "P0", "写死内网 IP 路径硬编码"),
                        ("1.2", "P0", "写死域名硬编码不可复现"),
                        ("3.1", "P1", "空 catch 吞异常"),
                        ("6.1", "P3", "历史注释含明文密码"),
                    ],
                },
                {
                    "project_id": "app-b",
                    "project_name": "数据平台项目 / app-b",
                    "department": "数据研发",
                    "issues": [
                        ("6.3", "P0", "使用 MD5 弱加密算法"),
                        ("8.1", "P2", "缺少单测零测试"),
                    ],
                },
            ])

            # W50（2026-12-09，本周）：
            # - app-a：硬编码 P0 降至 1（较上周 -3），配置硬编码 P0 降至 1（较上周 -1），
            #          异常静默 P1 升至 2（较初始 W48=1 净增 -> 解决数为 -1），硬编码 P3 升至 4（较上周 +3）
            # - app-b：MD5 弱加密 P0 解决为 0（较初始 W49=1 解决 1，较上周 -1），
            #          缺少单测 P2 升至 3（较初始 W49=1 解决 -2，较上周 +2）
            _write_run("2026-12-09", "run-w50", [
                {
                    "project_id": "app-a",
                    "project_name": "业务关联方管理工具研发项目 / app-a",
                    "department": "工具研发",
                    "issues": [
                        ("6.1", "P0", "硬编码 secret"),
                        ("1.2", "P0", "写死内网 IP"),
                        ("3.1", "P1", "空 catch 吞异常"),
                        ("3.1", "P1", "Promise 未处理静默失败"),
                        ("6.1", "P3", "明文口令示例1"),
                        ("6.1", "P3", "明文口令示例2"),
                        ("6.1", "P3", "明文口令示例3"),
                        ("6.1", "P3", "明文口令示例4"),
                    ],
                },
                {
                    "project_id": "app-b",
                    "project_name": "数据平台项目 / app-b",
                    "department": "数据研发",
                    "issues": [
                        ("8.1", "P2", "缺少单测"),
                        ("8.1", "P2", "零测试覆盖"),
                        ("8.1", "P2", "单测回归缺失"),
                    ],
                },
            ])

            res = web_server._build_weekly_cross_batch_summary(
                out_dir, checklist, None, db, week="2026-W50"
            )
            md = res["markdown"]

            # 1. 验证章节结构
            self.assertIn("### 2.2 板块维度各等级问题解决情况", md)
            self.assertIn("### 3.2 项目维度各等级问题解决情况", md)
            self.assertIn("## 四、高频风险问题周度变化 TOP 10", md)
            self.assertIn("### 4.1 较上周减少较多的前 10 名问题明细", md)
            self.assertIn("### 4.2 较上周增加较多的前 10 名问题明细", md)
            self.assertIn("## 五、应用质量明细对比（较上周变化）", md)
            self.assertIn("## 六、口径说明", md)

            # 2. 验证板块解决情况（app-gone 不计入；app-a 初始为 W48，app-b 初始为 W49）
            # 工具研发：P0 初始 3 -> 剩余 2（解决 1）；P1 初始 1 -> 剩余 2（解决 -1）；P3 初始 0 -> 剩余 4（解决 -4）
            self.assertIn("| 工具研发 | P0 | 3 | 1 | 2 |", md)
            self.assertIn("|  | P1 | 1 | -1 | 2 |", md)
            self.assertIn("|  | P3 | 0 | -4 | 4 |", md)
            # 数据研发：P0 初始 1 -> 剩余 0（解决 1）；P2 初始 1 -> 剩余 3（解决 -2）
            self.assertIn("| 数据研发 | P0 | 1 | 1 | 0 |", md)
            self.assertIn("|  | P2 | 1 | -2 | 3 |", md)
            # 板块合计：初始 3+1+1+1=6，剩余 2+2+4+3=11，解决 6-11=-5
            self.assertIn("| **合计** | — | **6** | **-5** | **11** |", md)

            # 3. 验证项目解决情况（含负数和合计行）
            self.assertIn("| 工具研发 | 业务关联方管理工具研发项目 | P0 | 3 | 1 | 2 |", md)
            self.assertIn("| 工具研发 | 业务关联方管理工具研发项目 | P1 | 1 | -1 | 2 |", md)
            self.assertIn("| 数据研发 | 数据平台项目 | P2 | 1 | -2 | 3 |", md)
            self.assertIn("| **合计** | — | — | **6** | **-5** | **11** |", md)

            # 4. 验证减少 TOP 10（硬编码/明文凭据 P0 安全性：上周 4 -> 本周 1，较上周 -3，排第一；单条双关键词未重复计入 SQL注入）
            self.assertIn("| P0 | 安全性 | 硬编码/明文凭据 | 密钥、口令、Token、敏感配置等硬编码于源码、配置文件或前端产物 | 4 | 1 | -3 | 减少↓ |", md)
            self.assertIn("| P0 | 功能适合性 | 配置/环境硬编码 | 写死 IP、路径、内网地址或环境耦合，导致多环境部署与构建不可复现 | 2 | 1 | -1 | 减少↓ |", md)
            self.assertIn("| P0 | 安全性 | 加密/密码学弱 | 使用 MD5/DES/ECB 等弱算法、弱签名或未启用严格 TLS 校验 | 1 | 0 | -1 | 减少↓ |", md)
            # 确认双关键词条目没有重复计入 SQL注入
            self.assertNotIn("SQL注入/命令执行", md)
            # 排序：-3 排在 -1 前面
            idx_dec_top1 = md.index("| P0 | 安全性 | 硬编码/明文凭据 |")
            idx_dec_top2 = md.index("| P0 | 功能适合性 | 配置/环境硬编码 |")
            self.assertLess(idx_dec_top1, idx_dec_top2)

            # 5. 验证增加 TOP 10（硬编码/明文凭据 P3 安全性：上周 1 -> 本周 4，+3；测试缺失 P2 可维护性：1 -> 3，+2；异常静默 P1 可靠性：1 -> 2，+1）
            self.assertIn("| P3 | 安全性 | 硬编码/明文凭据 | 密钥、口令、Token、敏感配置等硬编码于源码、配置文件或前端产物 | 1 | 4 | 3 | 上升⬆ |", md)
            self.assertIn("| P2 | 可维护性 | 测试缺失 | 缺少自动化单测/集成测试或仅覆盖边缘函数，核心链路缺乏回归防线 | 1 | 3 | 2 | 上升⬆ |", md)
            self.assertIn("| P1 | 可靠性 | 异常处理/错误静默 | 空 catch、吞异常、Promise 未拒绝或失败置空，导致静默失败与脏数据 | 1 | 2 | 1 | 上升⬆ |", md)
            idx_inc_top1 = md.index("| P3 | 安全性 | 硬编码/明文凭据 |")
            idx_inc_top2 = md.index("| P2 | 可维护性 | 测试缺失 |")
            idx_inc_top3 = md.index("| P1 | 可靠性 | 异常处理/错误静默 |")
            self.assertLess(idx_inc_top1, idx_inc_top2)
            self.assertLess(idx_inc_top2, idx_inc_top3)

            # 6. 验证 Word (.docx) 导出正常
            docx_bytes = docx_export.markdown_to_docx_bytes(md, title=res["title"])
            self.assertTrue(docx_bytes.startswith(b"PK\x03\x04"))
            self.assertGreater(len(docx_bytes), 2000)

    def test_first_week_without_prev_data_handles_top10_gracefully(self) -> None:
        checklist = scoring.load_checklist()
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td) / "output"
            db = platform_db.PlatformDB(out_dir / "state" / "platform.db")
            res_dir = out_dir / "results" / "2026-12-09" / "run-1"
            rep_dir = out_dir / "reports" / "2026-12-09" / "run-1"
            res_dir.mkdir(parents=True, exist_ok=True)
            rep_dir.mkdir(parents=True, exist_ok=True)
            md_path = rep_dir / "app-x.md"
            md_path.write_text(_make_report_md("测试项目 / app-x", [("6.1", "P0", "硬编码密码")]), encoding="utf-8")
            (res_dir / "_run.json").write_text(json.dumps({
                "date": "2026-12-09",
                "run_id": "run-1",
                "status": "complete",
                "projects": [{
                    "project_id": "app-x",
                    "project_name": "测试项目 / app-x",
                    "department": "工具研发",
                    "status": "ok",
                    "report_path": str(md_path),
                    "report_scores": {"total": 6.0, "security_score": 5.0},
                }],
            }, ensure_ascii=False), encoding="utf-8")

            res = web_server._build_weekly_cross_batch_summary(
                out_dir, checklist, None, db, week="2026-W50"
            )
            md = res["markdown"]
            # 首周初始 = 剩余 = 1，解决 = 0
            self.assertIn("| 工具研发 | P0 | 1 | 0 | 1 |", md)
            self.assertIn("上周暂无扫描数据，无法生成较上周减少 TOP 10", md)
            self.assertIn("上周暂无扫描数据，无法生成较上周增加 TOP 10", md)

    def test_ascii_keyword_word_boundary_avoids_false_positives(self) -> None:
        dim_map = {"1": "功能适合性", "6": "安全性", "8": "可维护性"}
        analyses = [{
            "issues": [
                {"item_id": "6.2", "level": "P0", "title": "JavaScript XSS 注入风险"},
                {"item_id": "6.2", "level": "P0", "title": "TypeScript SQL 注入漏洞"},
                {"item_id": "1.2", "level": "P1", "title": "写死内网IP地址无法切换环境"},
                {"item_id": "8.1", "level": "P2", "title": "design 模块缺少自动化单测"},
            ],
        }]
        hf = web_server._aggregate_high_freq_issues(analyses, dim_map)
        # JavaScript / TypeScript 不应被 "ip" 截胡为 配置/环境硬编码
        self.assertEqual(hf[("P0", "安全性", "SQL注入/命令执行")]["count"], 2)
        self.assertNotIn(("P0", "安全性", "配置/环境硬编码"), hf)
        # 中文混排的 "内网IP地址" 仍应精准命中 配置/环境硬编码
        self.assertEqual(hf[("P1", "功能适合性", "配置/环境硬编码")]["count"], 1)
        # "design" 不应被 "des" 截胡为 加密/密码学弱
        self.assertEqual(hf[("P2", "可维护性", "测试缺失")]["count"], 1)
        self.assertNotIn(("P2", "可维护性", "加密/密码学弱"), hf)


if __name__ == "__main__":
    unittest.main()
