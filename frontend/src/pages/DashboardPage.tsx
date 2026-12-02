import { useMemo, useState } from "react";
import { AlertTriangle, Download, Filter } from "lucide-react";
import type { OverviewResponse, ProjectRow } from "../types";

function csvCell(v: string | number | null | undefined): string {
  const s = String(v ?? "");
  return /[",\r\n]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s;
}

function splitOwners(raw?: string): string[] {
  const parts = (raw || "")
    .split(/[、,，/;；]+/)
    .map((s) => s.trim())
    .filter(Boolean);
  return parts.length > 0 ? parts : ["未指定"];
}

interface Props {
  data: OverviewResponse | null;
  loading: boolean;
  onOpenReport: (date: string, runId: string, projectId: string) => void;
}

const GRADE_COLOR: Record<string, string> = {
  良好: "var(--good)",
  基本合格需改进: "var(--warning)",
  存在明显风险: "var(--serious)",
  "高风险，建议专项整改": "var(--critical)",
  扫描失败: "var(--critical)",
};

const fmt1 = (v: number | null | undefined) => (v == null ? "—" : v.toFixed(1));
const fmtPct = (v: number | null | undefined) => (v == null ? "—" : `${Math.round(v * 100)}%`);

export function DashboardPage({ data, loading, onOpenReport }: Props) {
  const [dept, setDept] = useState("");
  const [owner, setOwner] = useState("");
  const [grade, setGrade] = useState("");
  const [p0Only, setP0Only] = useState(false);
  const [p1Only, setP1Only] = useState(false);
  const [staleOnly, setStaleOnly] = useState(false);
  const [search, setSearch] = useState("");
  const [sortKey, setSortKey] = useState<keyof ProjectRow>("total");
  const [sortAsc, setSortAsc] = useState(true);
  const [viewMode, setViewMode] = useState<"projects" | "departments" | "owners">("projects");
  const [tip, setTip] = useState<{ x: number; y: number; html: string } | null>(null);

  const rows = data?.rows ?? [];
  const depts = useMemo(() => [...new Set(rows.map((r) => r.department).filter(Boolean))], [rows]);
  const owners = useMemo(() => {
    const s = new Set<string>();
    for (const r of rows) {
      for (const o of splitOwners(r.owner)) s.add(o);
    }
    return [...s].sort((a, b) => a.localeCompare(b, "zh-Hans-CN"));
  }, [rows]);
  const grades = useMemo(() => [...new Set(rows.map((r) => r.grade).filter(Boolean))], [rows]);

  const filtered = useMemo(() => {
    const q = search.trim().toLowerCase();
    return rows
      .filter(
        (r) =>
          (!dept || r.department === dept) &&
          (!owner || splitOwners(r.owner).includes(owner)) &&
          (!grade || r.grade === grade) &&
          (!p0Only || (r.P0 || 0) > 0) &&
          (!p1Only || (r.P1 || 0) > 0) &&
          (!staleOnly || r.stale_level === "warning" || r.stale_level === "critical") &&
          (!q || `${r.project_name} ${r.project_id} ${r.owner} ${r.tech_stack}`.toLowerCase().includes(q))
      )
      .sort((a, b) => {
        const av = a[sortKey];
        const bv = b[sortKey];
        if (av == null && bv == null) return 0;
        if (av == null) return 1;
        if (bv == null) return -1;
        return (av > bv ? 1 : av < bv ? -1 : 0) * (sortAsc ? 1 : -1);
      });
  }, [rows, dept, owner, grade, p0Only, p1Only, staleOnly, search, sortKey, sortAsc]);

  const kpis = useMemo(() => {
    const scored = filtered.filter((r) => r.total != null);
    const secScored = filtered.filter((r) => r.security != null);
    const avg = (arr: number[]) => (arr.length ? arr.reduce((a, b) => a + b, 0) / arr.length : null);
    const sum = (list: ProjectRow[], k: "P0" | "P1" | "security_p0") => list.reduce((a, r) => a + (r[k] || 0), 0);
    const failCount = filtered.filter((r) => r.status === "error").length;
    const staleWarn = rows.filter((r) => r.stale_level === "warning").length;
    const staleCrit = rows.filter((r) => r.stale_level === "critical").length;
    const p0Projects = rows.filter((r) => (r.P0 || 0) > 0).length;
    const p1Projects = rows.filter((r) => (r.P1 || 0) > 0).length;
    return {
      totalCount: filtered.length,
      failCount,
      avgTotal: avg(scored.map((r) => r.total as number)),
      avgSec: avg(secScored.map((r) => r.security as number)),
      p0: sum(rows, "P0"),
      p1: sum(rows, "P1"),
      secP0: sum(rows, "security_p0"),
      p0Projects,
      p1Projects,
      staleWarn,
      staleCrit,
    };
  }, [filtered, rows]);

  const deptSummary = useMemo(() => {
    const map = new Map<string, ProjectRow[]>();
    for (const r of rows) {
      const key = (r.department || "").trim() || "未分组";
      const list = map.get(key);
      if (list) list.push(r);
      else map.set(key, [r]);
    }
    return [...map.entries()]
      .map(([department, list]) => {
        const totals = list.map((x) => x.total).filter((v): v is number => v != null);
        const secs = list.map((x) => x.security).filter((v): v is number => v != null);
        return {
          department,
          count: list.length,
          scored: totals.length,
          avgTotal: totals.length ? totals.reduce((a, b) => a + b, 0) / totals.length : null,
          avgSec: secs.length ? secs.reduce((a, b) => a + b, 0) / secs.length : null,
          p0: list.reduce((a, x) => a + (x.P0 || 0), 0),
          p1: list.reduce((a, x) => a + (x.P1 || 0), 0),
          failed: list.filter((x) => x.status === "error").length,
        };
      })
      .sort((a, b) => {
        if (a.avgTotal == null && b.avgTotal == null) return b.count - a.count;
        if (a.avgTotal == null) return 1;
        if (b.avgTotal == null) return -1;
        return a.avgTotal - b.avgTotal;
      });
  }, [rows]);

  const ownerSummary = useMemo(() => {
    const map = new Map<string, ProjectRow[]>();
    for (const r of rows) {
      for (const key of splitOwners(r.owner)) {
        const list = map.get(key);
        if (list) list.push(r);
        else map.set(key, [r]);
      }
    }
    return [...map.entries()]
      .map(([ownerName, list]) => {
        const totals = list.map((x) => x.total).filter((v): v is number => v != null);
        const secs = list.map((x) => x.security).filter((v): v is number => v != null);
        const deptNames = [...new Set(list.map((x) => (x.department || "").trim()).filter(Boolean))].sort((a, b) =>
          a.localeCompare(b, "zh-Hans-CN")
        );
        return {
          owner: ownerName,
          departments: deptNames.join("、") || "未分组",
          count: list.length,
          scored: totals.length,
          avgTotal: totals.length ? totals.reduce((a, b) => a + b, 0) / totals.length : null,
          avgSec: secs.length ? secs.reduce((a, b) => a + b, 0) / secs.length : null,
          p0: list.reduce((a, x) => a + (x.P0 || 0), 0),
          p1: list.reduce((a, x) => a + (x.P1 || 0), 0),
          failed: list.filter((x) => x.status === "error").length,
        };
      })
      .sort((a, b) => {
        if (a.avgTotal == null && b.avgTotal == null) return b.count - a.count;
        if (a.avgTotal == null) return 1;
        if (b.avgTotal == null) return -1;
        return a.avgTotal - b.avgTotal;
      });
  }, [rows]);

  const handleExportCsv = () => {
    const dateTag = data?.latest_run?.date || "latest";
    let lines: string[] = [];
    let filename = `audit_dashboard_${dateTag}.csv`;

    if (viewMode === "departments") {
      const header = ["部门", "项目数", "已评分", "平均总评分", "平均安全分", "P0", "P1", "最近失败"];
      lines = [
        header.join(","),
        ...deptSummary.map((d) =>
          [
            d.department,
            d.count,
            d.scored,
            d.avgTotal != null ? d.avgTotal.toFixed(1) : "",
            d.avgSec != null ? d.avgSec.toFixed(1) : "",
            d.p0,
            d.p1,
            d.failed,
          ]
            .map(csvCell)
            .join(",")
        ),
      ];
      filename = `audit_dashboard_departments_${dateTag}.csv`;
    } else if (viewMode === "owners") {
      const header = ["负责人", "所属部门", "项目数", "已评分", "平均总评分", "平均安全分", "P0", "P1", "最近失败"];
      lines = [
        header.join(","),
        ...ownerSummary.map((o) =>
          [
            o.owner,
            o.departments,
            o.count,
            o.scored,
            o.avgTotal != null ? o.avgTotal.toFixed(1) : "",
            o.avgSec != null ? o.avgSec.toFixed(1) : "",
            o.p0,
            o.p1,
            o.failed,
          ]
            .map(csvCell)
            .join(",")
        ),
      ];
      filename = `audit_dashboard_owners_${dateTag}.csv`;
    } else {
      const header = [
        "项目ID", "项目名称", "部门", "负责人", "总评分", "较上次", "档位",
        "安全评分", "覆盖率", "P0", "P1", "P2", "P3", "代码行数(LOC)", "最后提交时间", "未维护天数", "最近扫描日期", "提交",
      ];
      lines = [
        header.join(","),
        ...filtered.map((r) =>
          [
            r.project_id, r.project_name, r.department, r.owner,
            r.total ?? "", r.delta_total ?? "", r.grade,
            r.security ?? "", r.coverage != null ? `${Math.round(r.coverage * 100)}%` : "",
            r.P0, r.P1, r.P2, r.P3,
            r.loc_total ?? "", r.last_commit_at ? r.last_commit_at.slice(0, 10) : "", r.inactive_days ?? "",
            r.date || "", r.commit || "",
          ].map(csvCell).join(",")
        ),
      ];
    }

    const blob = new Blob(["\ufeff" + lines.join("\n")], { type: "text/csv;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = filename;
    a.click();
    URL.revokeObjectURL(url);
  };

  const toggleSort = (k: keyof ProjectRow) => {
    if (sortKey === k) setSortAsc(!sortAsc);
    else {
      setSortKey(k);
      setSortAsc(k === "project_name" || k === "department");
    }
  };

  if (loading && !data) {
    return <div className="card muted">正在加载质量看板数据…</div>;
  }

  const trend = data?.trend ?? [];
  const dims = data?.dims ?? [];

  return (
    <div>
      <div className="tiles">
        <div className="card kpi-static">
          <div className="tile-label">
            <span>纳入项目数</span>
            <span className="kpi-badge-static">统计</span>
          </div>
          <div className="tile-value">{kpis.totalCount}</div>
          <div className="tile-note">
            {kpis.failCount ? `其中最近扫描失败 ${kpis.failCount} 个` : "最近批次运行正常"}
          </div>
        </div>
        <div className="card kpi-static">
          <div className="tile-label">
            <span>平均总评分</span>
            <span className="kpi-badge-static">统计</span>
          </div>
          <div className="tile-value">{fmt1(kpis.avgTotal)}</div>
          <div className="tile-note">0–10 分制，基于已评分维度</div>
        </div>
        <div className="card kpi-static">
          <div className="tile-label">
            <span>平均安全评分</span>
            <span className="kpi-badge-static">统计</span>
          </div>
          <div className="tile-value">{fmt1(kpis.avgSec)}</div>
          <div className="tile-note">安全性维度均分</div>
        </div>
        <div
          className={`card kpi-clickable tone-critical ${p0Only ? "active" : ""}`}
          title="点击筛选存在 P0 致命问题的项目"
          onClick={() => {
            setViewMode("projects");
            setP0Only((v) => !v);
          }}
        >
          <div className="tile-label">
            <span>P0 致命问题</span>
            <span className="kpi-badge-filter">
              <Filter size={10} /> {p0Only ? "已筛选" : "可筛选"}
            </span>
          </div>
          <div className="tile-value" style={{ color: kpis.p0 > 0 ? "var(--critical)" : undefined }}>
            {kpis.p0}
          </div>
          <div className="tile-note">
            涉及 {kpis.p0Projects} 个项目 · 安全类 {kpis.secP0} 个
          </div>
        </div>
        <div
          className={`card kpi-clickable tone-warning ${p1Only ? "active" : ""}`}
          title="点击筛选存在 P1 严重问题的项目"
          onClick={() => {
            setViewMode("projects");
            setP1Only((v) => !v);
          }}
        >
          <div className="tile-label">
            <span>P1 严重问题</span>
            <span className="kpi-badge-filter">
              <Filter size={10} /> {p1Only ? "已筛选" : "可筛选"}
            </span>
          </div>
          <div className="tile-value" style={{ color: kpis.p1 > 0 ? "var(--serious)" : undefined }}>
            {kpis.p1}
          </div>
          <div className="tile-note">
            涉及 {kpis.p1Projects} 个项目
            {data?.latest_run ? ` · 最新 ${data.latest_run.date}` : ""}
          </div>
        </div>
        <div
          className={`card kpi-clickable tone-warning ${staleOnly ? "active" : ""}`}
          title="点击筛选长期未维护项目"
          onClick={() => {
            setViewMode("projects");
            setStaleOnly((v) => !v);
          }}
        >
          <div className="tile-label">
            <span>长期未维护预警</span>
            <span className="kpi-badge-filter">
              <Filter size={10} /> {staleOnly ? "已筛选" : "可筛选"}
            </span>
          </div>
          <div
            className="tile-value"
            style={{ color: kpis.staleCrit > 0 ? "var(--critical)" : kpis.staleWarn > 0 ? "var(--warning)" : undefined }}
          >
            {kpis.staleCrit + kpis.staleWarn}
          </div>
          <div className="tile-note">
            停滞 ≥{data?.stale_thresholds?.critical_days ?? 180}天: {kpis.staleCrit} · ≥{data?.stale_thresholds?.warn_days ?? 90}天: {kpis.staleWarn}
          </div>
        </div>
      </div>

      <div className="grid-2">
        <div className="card">
          <div className="card-title">
            <span>平均分历史趋势（0–10）</span>
            <span className="sub">
              <span style={{ color: "var(--series-1)", marginRight: 12 }}>● 平均总评分</span>
              <span style={{ color: "var(--series-2)" }}>● 平均安全评分</span>
            </span>
          </div>
          {trend.length === 0 ? (
            <div className="muted" style={{ padding: "48px 0", textAlign: "center" }}>
              暂无历史评分趋势数据（完成扫描且报告通过校验后自动展示）
            </div>
          ) : (
            <svg width="100%" viewBox="0 0 600 210" style={{ display: "block" }}>
              {[0, 2, 4, 6, 8, 10].map((v) => {
                const y = 12 + ((10 - v) * 165) / 10;
                return (
                  <g key={v}>
                    <line x1={34} x2={560} y1={y} y2={y} stroke="var(--grid)" />
                    <text x={28} y={y + 4} textAnchor="end" fill="var(--text-3)" fontSize={11}>
                      {v}
                    </text>
                  </g>
                );
              })}
              {(() => {
                const xAt = (i: number) =>
                  34 + (trend.length === 1 ? 260 : (i * 526) / (trend.length - 1));
                const yAt = (v: number) => 12 + ((10 - v) * 165) / 10;
                const totalPts = trend
                  .map((p, i) => (p.total == null ? null : `${xAt(i)},${yAt(p.total)}`))
                  .filter(Boolean)
                  .join(" ");
                const secPts = trend
                  .map((p, i) => (p.security == null ? null : `${xAt(i)},${yAt(p.security)}`))
                  .filter(Boolean)
                  .join(" ");
                return (
                  <>
                    {totalPts && (
                      <polyline fill="none" stroke="var(--series-1)" strokeWidth={2.2} points={totalPts} />
                    )}
                    {secPts && (
                      <polyline fill="none" stroke="var(--series-2)" strokeWidth={2.2} points={secPts} />
                    )}
                    {(() => {
                      const labelStep = Math.max(1, Math.ceil(trend.length / 8));
                      return trend.map((p, i) => (
                        <g key={`${p.date}-${p.run_id}`}>
                          {(i % labelStep === 0 || i === trend.length - 1) && (
                            <text x={xAt(i)} y={198} textAnchor="middle" fill="var(--text-3)" fontSize={11}>
                              {p.date.slice(5)}
                            </text>
                          )}
                          {p.total != null && (
                            <circle
                              cx={xAt(i)}
                              cy={yAt(p.total)}
                              r={4}
                              fill="var(--series-1)"
                              style={{ cursor: "pointer" }}
                              onMouseMove={(e) =>
                                setTip({
                                  x: e.clientX,
                                  y: e.clientY,
                                  html: `${p.date} · 总分 ${fmt1(p.total)} · 安全 ${fmt1(p.security)}`,
                                })
                              }
                              onMouseLeave={() => setTip(null)}
                            />
                          )}
                        </g>
                      ));
                    })()}
                  </>
                );
              })()}
            </svg>
          )}
        </div>

        <div className="card">
          <div className="card-title">八个维度项目均分</div>
          {dims.map((d) => (
            <div className="dim-row" key={d.id}>
              <span title={d.name}>
                {d.id}. {d.name}
              </span>
              <div className="dim-bar-track">
                <div
                  className="dim-bar-fill"
                  style={{ width: `${d.avg == null ? 0 : Math.min(100, d.avg * 10)}%` }}
                />
              </div>
              <span style={{ textAlign: "right", fontVariantNumeric: "tabular-nums" }}>
                {d.avg == null ? "—" : fmt1(d.avg)}
              </span>
            </div>
          ))}
        </div>
      </div>

      <div className="card">
        <div className="card-title" style={{ flexWrap: "wrap" }}>
          <span>
            {viewMode === "projects"
              ? "项目质量排行（点击行查看报告）"
              : viewMode === "departments"
              ? "部门质量汇总（点击行下钻该项目列表）"
              : "负责人质量汇总（点击行下钻该项目列表）"}
          </span>
          <div style={{ display: "flex", gap: 6, alignItems: "center", flexWrap: "wrap" }}>
            <button
              className={`btn ${viewMode === "projects" ? "btn-primary" : ""}`}
              style={{ padding: "4px 10px", fontSize: 12 }}
              onClick={() => setViewMode("projects")}
            >
              项目排行 ({filtered.length})
            </button>
            <button
              className={`btn ${viewMode === "departments" ? "btn-primary" : ""}`}
              style={{ padding: "4px 10px", fontSize: 12 }}
              onClick={() => setViewMode("departments")}
            >
              按部门汇总 ({deptSummary.length})
            </button>
            <button
              className={`btn ${viewMode === "owners" ? "btn-primary" : ""}`}
              style={{ padding: "4px 10px", fontSize: 12 }}
              onClick={() => setViewMode("owners")}
            >
              按负责人汇总 ({ownerSummary.length})
            </button>
            <button
              className="btn"
              style={{ padding: "4px 10px", fontSize: 12 }}
              onClick={handleExportCsv}
              disabled={
                viewMode === "projects"
                  ? filtered.length === 0
                  : viewMode === "departments"
                  ? deptSummary.length === 0
                  : ownerSummary.length === 0
              }
            >
              <Download size={13} /> 导出 CSV
            </button>
          </div>
        </div>

        {viewMode === "departments" ? (
          <div className="table-wrap">
            <table>
              <thead>
                <tr>
                  <th>部门</th>
                  <th className="num">项目数</th>
                  <th className="num">已评分</th>
                  <th className="num">平均总评分</th>
                  <th className="num">平均安全分</th>
                  <th className="num">P0</th>
                  <th className="num">P1</th>
                  <th className="num">最近失败</th>
                </tr>
              </thead>
              <tbody>
                {deptSummary.map((d) => (
                  <tr
                    key={d.department}
                    className="clickable"
                    onClick={() => {
                      setDept(d.department === "未分组" ? "" : d.department);
                      setOwner("");
                      setViewMode("projects");
                    }}
                  >
                    <td>
                      <b>{d.department}</b>
                    </td>
                    <td className="num">{d.count}</td>
                    <td className="num">{d.scored}</td>
                    <td className="num">
                      <b>{fmt1(d.avgTotal)}</b>
                    </td>
                    <td className="num">
                      <b>{fmt1(d.avgSec)}</b>
                    </td>
                    <td className="num" style={{ color: d.p0 > 0 ? "var(--critical)" : undefined }}>
                      {d.p0}
                    </td>
                    <td className="num" style={{ color: d.p1 > 0 ? "var(--serious)" : undefined }}>
                      {d.p1}
                    </td>
                    <td className="num" style={{ color: d.failed > 0 ? "var(--critical)" : undefined }}>
                      {d.failed}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : viewMode === "owners" ? (
          <div className="table-wrap">
            <table>
              <thead>
                <tr>
                  <th>负责人</th>
                  <th>所属部门</th>
                  <th className="num">项目数</th>
                  <th className="num">已评分</th>
                  <th className="num">平均总评分</th>
                  <th className="num">平均安全分</th>
                  <th className="num">P0</th>
                  <th className="num">P1</th>
                  <th className="num">最近失败</th>
                </tr>
              </thead>
              <tbody>
                {ownerSummary.map((o) => (
                  <tr
                    key={o.owner}
                    className="clickable"
                    onClick={() => {
                      setOwner(o.owner);
                      setDept("");
                      setViewMode("projects");
                    }}
                  >
                    <td>
                      <b>{o.owner}</b>
                    </td>
                    <td className="muted" style={{ fontSize: 12.5 }}>{o.departments}</td>
                    <td className="num">{o.count}</td>
                    <td className="num">{o.scored}</td>
                    <td className="num">
                      <b>{fmt1(o.avgTotal)}</b>
                    </td>
                    <td className="num">
                      <b>{fmt1(o.avgSec)}</b>
                    </td>
                    <td className="num" style={{ color: o.p0 > 0 ? "var(--critical)" : undefined }}>
                      {o.p0}
                    </td>
                    <td className="num" style={{ color: o.p1 > 0 ? "var(--serious)" : undefined }}>
                      {o.p1}
                    </td>
                    <td className="num" style={{ color: o.failed > 0 ? "var(--critical)" : undefined }}>
                      {o.failed}
                    </td>
                  </tr>
                ))}
                {ownerSummary.length === 0 && (
                  <tr>
                    <td colSpan={9} className="muted" style={{ textAlign: "center", padding: 24 }}>
                      暂无负责人汇总数据
                    </td>
                  </tr>
                )}
              </tbody>
            </table>
          </div>
        ) : (
          <>
            <div className="filters">
          <select value={dept} onChange={(e) => setDept(e.target.value)}>
            <option value="">全部部门</option>
            {depts.map((d) => (
              <option key={d} value={d}>
                {d}
              </option>
            ))}
          </select>
          <select value={owner} onChange={(e) => setOwner(e.target.value)}>
            <option value="">全部负责人</option>
            {owners.map((o) => (
              <option key={o} value={o}>
                {o}
              </option>
            ))}
          </select>
          <select value={grade} onChange={(e) => setGrade(e.target.value)}>
            <option value="">全部档位</option>
            {grades.map((g) => (
              <option key={g} value={g}>
                {g}
              </option>
            ))}
          </select>
          <input
            placeholder="搜索项目名 / ID / 负责人 / 技术栈"
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            style={{ minWidth: 240 }}
          />
          <button
            type="button"
            className={`weekday-btn ${p0Only ? "active" : ""}`}
            onClick={() => setP0Only((v) => !v)}
          >
            仅看含 P0 ({kpis.p0Projects})
          </button>
          <button
            type="button"
            className={`weekday-btn ${p1Only ? "active" : ""}`}
            onClick={() => setP1Only((v) => !v)}
          >
            仅看含 P1 ({kpis.p1Projects})
          </button>
          <button
            type="button"
            className={`weekday-btn ${staleOnly ? "active" : ""}`}
            onClick={() => setStaleOnly((v) => !v)}
          >
            <AlertTriangle size={12} style={{ marginRight: 4, verticalAlign: "-2px" }} />
            仅看长期未维护 ({kpis.staleCrit + kpis.staleWarn})
          </button>
        </div>

        <div className="table-wrap">
          <table>
            <thead>
              <tr>
                <th className="sortable" onClick={() => toggleSort("project_name")}>
                  项目 {sortKey === "project_name" ? (sortAsc ? "▲" : "▼") : ""}
                </th>
                <th className="sortable" onClick={() => toggleSort("department")}>
                  部门 {sortKey === "department" ? (sortAsc ? "▲" : "▼") : ""}
                </th>
                <th>负责人</th>
                <th className="num sortable" onClick={() => toggleSort("total")}>
                  总评分 {sortKey === "total" ? (sortAsc ? "▲" : "▼") : ""}
                </th>
                <th className="num sortable" onClick={() => toggleSort("delta_total")}>
                  较上次 {sortKey === "delta_total" ? (sortAsc ? "▲" : "▼") : ""}
                </th>
                <th>档位</th>
                <th className="num sortable" onClick={() => toggleSort("security")}>
                  安全评分 {sortKey === "security" ? (sortAsc ? "▲" : "▼") : ""}
                </th>
                <th className="num sortable" onClick={() => toggleSort("coverage")}>
                  覆盖率 {sortKey === "coverage" ? (sortAsc ? "▲" : "▼") : ""}
                </th>
                <th className="num sortable" onClick={() => toggleSort("P0")}>
                  P0 {sortKey === "P0" ? (sortAsc ? "▲" : "▼") : ""}
                </th>
                <th className="num sortable" onClick={() => toggleSort("P1")}>
                  P1 {sortKey === "P1" ? (sortAsc ? "▲" : "▼") : ""}
                </th>
                <th className="num sortable" onClick={() => toggleSort("loc_total")}>
                  代码量 {sortKey === "loc_total" ? (sortAsc ? "▲" : "▼") : ""}
                </th>
                <th className="sortable" onClick={() => toggleSort("inactive_days")}>
                  最后代码提交 {sortKey === "inactive_days" ? (sortAsc ? "▲" : "▼") : ""}
                </th>
                <th>最近扫描 / 提交</th>
              </tr>
            </thead>
            <tbody>
              {filtered.map((r) => {
                const canOpen = Boolean(r.date && r.run_id && r.status === "ok");
                return (
                  <tr
                    key={r.project_id}
                    className={canOpen ? "clickable" : undefined}
                    onClick={() => canOpen && r.date && r.run_id && onOpenReport(r.date, r.run_id, r.project_id)}
                  >
                    <td>
                      <div style={{ fontWeight: 600 }}>{r.project_name}</div>
                      <div className="muted" style={{ fontSize: 12 }}>
                        {r.project_id}
                      </div>
                    </td>
                    <td>{r.department || "—"}</td>
                    <td>{r.owner || "—"}</td>
                    <td className="num">
                      <b>{fmt1(r.total)}</b>
                    </td>
                    <td className="num" title={r.prev_date ? `对比上次 ${r.prev_date}` : "暂无上次记录"}>
                      {r.delta_total == null ? (
                        <span className="muted">—</span>
                      ) : r.delta_total > 0 ? (
                        <span className="delta-up">▲ {r.delta_total.toFixed(1)}</span>
                      ) : r.delta_total < 0 ? (
                        <span className="delta-down">▼ {Math.abs(r.delta_total).toFixed(1)}</span>
                      ) : (
                        <span className="muted">0.0</span>
                      )}
                    </td>
                    <td>
                      <span className="chip">
                        <span
                          className="chip-dot"
                          style={{ background: GRADE_COLOR[r.grade] || "var(--neutral)" }}
                        />
                        {r.grade}
                      </span>
                    </td>
                    <td className="num">
                      <b>{fmt1(r.security)}</b>
                    </td>
                    <td className="num">{fmtPct(r.coverage)}</td>
                    <td className="num">{r.P0}</td>
                    <td className="num">{r.P1}</td>
                    <td className="num">
                      {r.loc_total != null ? (
                        r.loc_total >= 10000 ? `${(r.loc_total / 10000).toFixed(1)}w` : r.loc_total.toLocaleString()
                      ) : (
                        <span className="muted">—</span>
                      )}
                    </td>
                    <td title={r.last_commit_subject ? `${r.last_commit_author || ""}：${r.last_commit_subject}` : undefined}>
                      {r.last_commit_at ? (
                        <div>
                          <div>{r.last_commit_at.slice(0, 10)}</div>
                          {r.stale_level === "critical" ? (
                            <span style={{ fontSize: 11, color: "var(--critical)", fontWeight: 600 }}>
                              停滞 {r.inactive_days}天
                            </span>
                          ) : r.stale_level === "warning" ? (
                            <span style={{ fontSize: 11, color: "var(--warning)", fontWeight: 600 }}>
                              久未更新 {r.inactive_days}天
                            </span>
                          ) : (
                            <span className="muted" style={{ fontSize: 11 }}>
                              {r.inactive_days ?? 0}天前
                            </span>
                          )}
                        </div>
                      ) : (
                        <span className="muted">—</span>
                      )}
                    </td>
                    <td>
                      <div>{r.date || "—"}</div>
                      <div className="muted" style={{ fontSize: 12 }}>
                        {r.commit || "—"}
                      </div>
                    </td>
                  </tr>
                );
              })}
              {filtered.length === 0 && (
                <tr>
                  <td colSpan={13} className="muted" style={{ textAlign: "center", padding: 24 }}>
                    没有符合条件的项目
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
          </>
        )}
      </div>

      {tip && (
        <div className="tooltip-float" style={{ left: tip.x + 12, top: tip.y + 12 }}>
          {tip.html}
        </div>
      )}
    </div>
  );
}
