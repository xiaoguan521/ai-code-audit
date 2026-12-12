import { FormEvent, useEffect, useMemo, useState } from "react";
import { Check, ChevronDown, ChevronLeft, ChevronRight, Download, FileArchive, FileText, Link2, Printer, RefreshCw, ShieldCheck } from "lucide-react";
import { api } from "../api";
import type { AuthUser, BatchExportOptionsResponse, IssueTriageStatus, ReportIssue, ReportResponse, RunDetailResponse, RunSummary } from "../types";
import {
  downloadBlob,
  downloadMarkdown,
  escapeHtml,
  exportHtmlToPdf,
  renderMarkdownWithToc,
  type TocItem,
} from "../utils/markdown";

const TRIAGE_META: Record<IssueTriageStatus, { label: string; color: string }> = {
  open: { label: "待整改", color: "var(--critical)" },
  planned: { label: "已排期", color: "var(--accent)" },
  fixed: { label: "已修复待复核", color: "var(--good)" },
  exempted: { label: "已豁免 / 误报", color: "var(--text-3)" },
};

function csvCell(v: string): string {
  const s = String(v ?? "");
  return /[",\r\n]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s;
}

function extractProjectGroup(projectName?: string): string {
  const raw = (projectName || "").trim();
  if (!raw) return "";
  const idx = raw.indexOf("/");
  if (idx >= 0) {
    const before = raw.slice(0, idx).trim();
    if (before) return before;
  }
  return raw;
}

function getIsoWeekFromDate(dateStr?: string): string {
  const d = dateStr && /^\d{4}-\d{2}-\d{2}$/.test(dateStr)
    ? new Date(`${dateStr}T00:00:00Z`)
    : (() => {
        const n = new Date();
        return new Date(Date.UTC(n.getFullYear(), n.getMonth(), n.getDate()));
      })();
  const dayNum = d.getUTCDay() || 7;
  d.setUTCDate(d.getUTCDate() + 4 - dayNum);
  const yearStart = new Date(Date.UTC(d.getUTCFullYear(), 0, 1));
  const weekNo = Math.ceil(((d.getTime() - yearStart.getTime()) / 86400000 + 1) / 7);
  return `${d.getUTCFullYear()}-W${String(weekNo).padStart(2, "0")}`;
}

function shiftIsoWeek(weekStr: string, deltaWeeks: number): string {
  const m = /^(\d{4})-W(\d{1,2})$/i.exec(weekStr.trim());
  if (!m) return getIsoWeekFromDate();
  const year = Number(m[1]);
  const week = Number(m[2]);
  const jan4 = new Date(Date.UTC(year, 0, 4));
  const jan4Day = jan4.getUTCDay() || 7;
  const mondayW1 = new Date(jan4.getTime() - (jan4Day - 1) * 86400000);
  const targetDay = new Date(mondayW1.getTime() + (week - 1 + deltaWeeks) * 7 * 86400000);
  const thursday = new Date(targetDay.getTime() + 3 * 86400000);
  const isoYear = thursday.getUTCFullYear();
  const yearStart = new Date(Date.UTC(isoYear, 0, 1));
  const weekNo = Math.ceil(((thursday.getTime() - yearStart.getTime()) / 86400000 + 1) / 7);
  return `${isoYear}-W${String(weekNo).padStart(2, "0")}`;
}

interface Props {
  currentUser?: AuthUser | null;
  initialTarget: { date: string; runId: string; target: string } | null;
  onTargetChange?: (next: { date: string; runId: string; target: string }) => void;
}

export function ReportsPage({ currentUser, initialTarget, onTargetChange }: Props) {
  const isAdmin = !currentUser || currentUser.role === "superadmin" || currentUser.role === "admin";
  const [runs, setRuns] = useState<RunSummary[]>([]);
  const [date, setDate] = useState(initialTarget?.date || "");
  const [runId, setRunId] = useState(initialTarget?.runId || "");
  const [target, setTarget] = useState(
    initialTarget?.target || (isAdmin ? "_summary" : "")
  );
  const [runDetail, setRunDetail] = useState<RunDetailResponse | null>(null);
  const [report, setReport] = useState<ReportResponse | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [copied, setCopied] = useState(false);
  const [exportBusy, setExportBusy] = useState(false);

  const [levelFilter, setLevelFilter] = useState("");
  const [reportLevel, setReportLevel] = useState<"" | "P0" | "P1" | "P2_P3">("");
  const [weeklyPeriod, setWeeklyPeriod] = useState<string>(() => getIsoWeekFromDate(initialTarget?.date));
  const [weeklyRefreshKey, setWeeklyRefreshKey] = useState(0);
  const [triageFilter, setTriageFilter] = useState("");
  const [issueQuery, setIssueQuery] = useState("");
  const [selectedProjectGroup, setSelectedProjectGroup] = useState("");
  const [projectSearch, setProjectSearch] = useState("");
  const [tab, setTab] = useState<"markdown" | "issues">("markdown");

  // 问题处置 / 误报豁免弹窗
  const [triageTarget, setTriageTarget] = useState<ReportIssue | null>(null);
  const [triageStatusInput, setTriageStatusInput] = useState<IssueTriageStatus>("planned");
  const [triageReasonInput, setTriageReasonInput] = useState("");
  const [triageBusy, setTriageBusy] = useState(false);

  // 按项目批量导出 ZIP 弹窗
  const [batchModalOpen, setBatchModalOpen] = useState(false);
  const [batchScope, setBatchScope] = useState<"batch" | "latest">("batch");
  const [batchFormat, setBatchFormat] = useState<"docx" | "md">("docx");
  const [batchLevel, setBatchLevel] = useState<"" | "P0" | "P1" | "P2_P3">("");
  const [batchOptions, setBatchOptions] = useState<BatchExportOptionsResponse | null>(null);
  const [batchLoading, setBatchLoading] = useState(false);
  const [batchExporting, setBatchExporting] = useState(false);
  const [batchError, setBatchError] = useState<string | null>(null);
  const [batchDeptFilter, setBatchDeptFilter] = useState("");
  const [batchProjectFilter, setBatchProjectFilter] = useState("");
  const [batchSearch, setBatchSearch] = useState("");
  const [batchSelectedPids, setBatchSelectedPids] = useState<Set<string>>(new Set());
  const [batchExpandedGroups, setBatchExpandedGroups] = useState<Set<string>>(new Set());

  useEffect(() => {
    if (initialTarget) {
      setDate(initialTarget.date);
      setRunId(initialTarget.runId);
      setTarget(initialTarget.target);
    }
  }, [initialTarget?.date, initialTarget?.runId, initialTarget?.target]);

  useEffect(() => {
    api
      .runs()
      .then((res) => {
        setRuns(res.runs);
        if (!date && !runId && res.runs.length > 0) {
          setDate(res.runs[0].date);
          setRunId(res.runs[0].run_id);
        }
      })
      .catch((err) => setError(err instanceof Error ? err.message : "加载批次列表失败"));
  }, []);

  useEffect(() => {
    if (date && runId && onTargetChange) {
      onTargetChange({ date, runId, target });
    }
  }, [date, runId, target]);

  useEffect(() => {
    if (!date || !runId) return;
    api
      .runDetail(date, runId)
      .then((d) => {
        setRunDetail(d);
        if (!isAdmin && (!target || target === "_summary")) {
          const firstOk = (d.projects || []).find((p) => p.status === "ok");
          if (firstOk) setTarget(firstOk.project_id);
        }
      })
      .catch(() => setRunDetail(null));
  }, [date, runId, isAdmin]);

  const isWeeklySummaryMode = target === "_weekly_summary";
  const isFilteredReportMode = !isWeeklySummaryMode && Boolean(reportLevel);

  useEffect(() => {
    setError(null);
    if (isWeeklySummaryMode) {
      api
        .weeklySummaryReport(weeklyPeriod)
        .then(setReport)
        .catch((err) => {
          setReport(null);
          setError(err instanceof Error ? err.message : "加载跨批次每周汇总报告失败");
        });
      return;
    }
    if (!date || !runId) return;
    if (isFilteredReportMode) {
      const pidParam = target && target !== "_summary" ? target : "";
      const qParam = pidParam ? "" : (projectSearch.trim() || selectedProjectGroup);
      api
        .filteredBatchReport(date, runId, {
          level: reportLevel,
          project_id: pidParam || undefined,
          q: qParam || undefined,
        })
        .then(setReport)
        .catch((err) => {
          setReport(null);
          setError(err instanceof Error ? err.message : "加载筛选聚合报告失败");
        });
      return;
    }
    if (!target) return;
    api
      .report(date, runId, target)
      .then(setReport)
      .catch((err) => {
        setReport(null);
        setError(err instanceof Error ? err.message : "加载报告失败");
      });
  }, [date, runId, target, reportLevel, projectSearch, selectedProjectGroup, isFilteredReportMode, isWeeklySummaryMode, weeklyPeriod, weeklyRefreshKey]);

  const { html, toc } = useMemo(() => {
    if (!report?.markdown) return { html: "", toc: [] as TocItem[] };
    return renderMarkdownWithToc(report.markdown);
  }, [report?.markdown]);

  const filteredIssues = useMemo(() => {
    const list = report?.issues ?? [];
    const q = issueQuery.trim().toLowerCase();
    return list.filter((i) => {
      const st = i.triage_status || "open";
      if (levelFilter && i.level !== levelFilter) return false;
      if (triageFilter === "active" && st === "exempted") return false;
      if (triageFilter && triageFilter !== "active" && st !== triageFilter) return false;
      if (
        q &&
        !`${i.issue_id} ${i.item_id} ${i.title} ${i.evidence_text} ${i.suggestion} ${i.triage_reason || ""}`
          .toLowerCase()
          .includes(q)
      ) {
        return false;
      }
      return true;
    });
  }, [report?.issues, levelFilter, triageFilter, issueQuery]);

  const openTriageModal = (issue: ReportIssue) => {
    setTriageTarget(issue);
    setTriageStatusInput(issue.triage_status || "planned");
    setTriageReasonInput(issue.triage_reason || "");
  };

  const handleSaveTriage = async (e: FormEvent) => {
    e.preventDefault();
    if (!triageTarget || !report?.project_id) return;
    setTriageBusy(true);
    setError(null);
    try {
      await api.triageIssue({
        project_id: report.project_id,
        fingerprint: triageTarget.fingerprint,
        item_id: triageTarget.item_id,
        level: triageTarget.level,
        title: triageTarget.title,
        evidence_text: triageTarget.evidence_text,
        status: triageStatusInput,
        reason: triageReasonInput.trim(),
      });
      setTriageTarget(null);
      const refreshed = await api.report(date, runId, target);
      setReport(refreshed);
    } catch (err) {
      setError(err instanceof Error ? err.message : "保存问题处置状态失败");
    } finally {
      setTriageBusy(false);
    }
  };

  const okProjects = (runDetail?.projects ?? []).filter((p) => p.status === "ok");
  const projectGroups = useMemo(() => {
    const counts = new Map<string, number>();
    for (const p of okProjects) {
      const grp = extractProjectGroup(p.project_name) || "未归属";
      counts.set(grp, (counts.get(grp) || 0) + 1);
    }
    return [...counts.entries()].sort((a, b) => a[0].localeCompare(b[0], "zh-Hans-CN"));
  }, [okProjects]);

  const visibleProjects = useMemo(() => {
    const q = projectSearch.trim().toLowerCase();
    return okProjects.filter((p) => {
      if (selectedProjectGroup && (extractProjectGroup(p.project_name) || "未归属") !== selectedProjectGroup) {
        return false;
      }
      if (
        q &&
        !`${p.project_name || ""} ${p.app_name || ""} ${p.app_code || ""} ${p.project_id} ${p.department || ""}`
          .toLowerCase()
          .includes(q)
      ) {
        return false;
      }
      return true;
    });
  }, [okProjects, selectedProjectGroup, projectSearch]);

  // 打开弹窗或切换范围时拉取可导出的项目分组清单
  useEffect(() => {
    if (!batchModalOpen) return;
    if (batchScope === "batch" && (!date || !runId)) {
      setBatchOptions(null);
      setBatchError("请先选择一个扫描批次，或切换到「跨批次取最新报告」");
      return;
    }
    let cancelled = false;
    setBatchLoading(true);
    setBatchError(null);
    api
      .batchExportReportOptions({
        scope: batchScope,
        date: batchScope === "batch" ? date : undefined,
        run_id: batchScope === "batch" ? runId : undefined,
      })
      .then((res) => {
        if (cancelled) return;
        setBatchOptions(res);
        // 若主页面已通过项目下拉框选中了某个项目，自动预勾选该项目下的全部应用
        const preselected = new Set<string>();
        if (selectedProjectGroup) {
          const hit = res.projects.find((g) => g.project_group === selectedProjectGroup);
          if (hit) {
            for (const a of hit.apps) preselected.add(a.project_id);
          }
        }
        setBatchSelectedPids(preselected);
        setBatchExpandedGroups(new Set());
      })
      .catch((err) => {
        if (cancelled) return;
        setBatchOptions(null);
        setBatchError(err instanceof Error ? err.message : "加载可导出项目清单失败");
      })
      .finally(() => {
        if (!cancelled) setBatchLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [batchModalOpen, batchScope, date, runId, selectedProjectGroup]);

  const batchDepts = useMemo(() => {
    const s = new Set<string>();
    for (const g of batchOptions?.projects ?? []) {
      for (const d of g.departments) if (d) s.add(d);
    }
    return [...s].sort((a, b) => a.localeCompare(b, "zh-Hans-CN"));
  }, [batchOptions]);

  const filteredBatchGroups = useMemo(() => {
    const groups = batchOptions?.projects ?? [];
    const q = batchSearch.trim().toLowerCase();
    return groups.filter((g) => {
      if (batchDeptFilter && !g.departments.includes(batchDeptFilter)) return false;
      if (batchProjectFilter && g.project_group !== batchProjectFilter) return false;
      if (!q) return true;
      const grpHay = `${g.project_group} ${g.departments.join(" ")} ${g.owners.join(" ")}`.toLowerCase();
      if (grpHay.includes(q)) return true;
      return g.apps.some((a) =>
        `${a.app_name} ${a.app_code} ${a.project_id} ${a.department} ${a.owner}`.toLowerCase().includes(q)
      );
    });
  }, [batchOptions, batchDeptFilter, batchProjectFilter, batchSearch]);

  const batchSelectedGroupCount = useMemo(() => {
    const groups = batchOptions?.projects ?? [];
    let cnt = 0;
    for (const g of groups) {
      if (g.apps.some((a) => batchSelectedPids.has(a.project_id))) cnt += 1;
    }
    return cnt;
  }, [batchOptions, batchSelectedPids]);

  const openBatchExportModal = () => {
    setBatchScope(date && runId ? "batch" : "latest");
    setBatchLevel(reportLevel);
    setBatchDeptFilter("");
    setBatchProjectFilter(selectedProjectGroup || "");
    setBatchSearch("");
    setBatchError(null);
    setBatchModalOpen(true);
  };

  const toggleBatchGroup = (pids: string[]) => {
    setBatchSelectedPids((prev) => {
      const next = new Set(prev);
      const allSelected = pids.length > 0 && pids.every((id) => next.has(id));
      for (const id of pids) {
        if (allSelected) next.delete(id);
        else next.add(id);
      }
      return next;
    });
  };

  const toggleBatchApp = (pid: string) => {
    setBatchSelectedPids((prev) => {
      const next = new Set(prev);
      if (next.has(pid)) next.delete(pid);
      else next.add(pid);
      return next;
    });
  };

  const selectAllVisibleBatch = () => {
    setBatchSelectedPids((prev) => {
      const next = new Set(prev);
      for (const g of filteredBatchGroups) {
        for (const a of g.apps) next.add(a.project_id);
      }
      return next;
    });
  };

  const handleRunBatchExport = async () => {
    if (batchSelectedPids.size === 0) {
      setBatchError("请至少勾选一个项目或应用");
      return;
    }
    setBatchExporting(true);
    setBatchError(null);
    try {
      await api.downloadBatchExportZip({
        scope: batchScope,
        date: batchScope === "batch" ? date : undefined,
        run_id: batchScope === "batch" ? runId : undefined,
        project_ids: [...batchSelectedPids],
        format: batchFormat,
        level: batchLevel || undefined,
      });
      setBatchModalOpen(false);
    } catch (err) {
      setBatchError(err instanceof Error ? err.message : "批量导出 ZIP 失败");
    } finally {
      setBatchExporting(false);
    }
  };

  const targetOrder = useMemo(
    () => (isAdmin ? ["_summary", ...visibleProjects.map((p) => p.project_id)] : visibleProjects.map((p) => p.project_id)),
    [visibleProjects, isAdmin]
  );
  const currentIdx = targetOrder.indexOf(target);

  const handleCopyLink = () => {
    const url = window.location.href;
    navigator.clipboard?.writeText(url).then(() => {
      setCopied(true);
      setTimeout(() => setCopied(false), 1800);
    }).catch(() => { });
  };

  const handleDownloadMd = () => {
    if (!report?.markdown) return;
    if (isWeeklySummaryMode) {
      downloadMarkdown(report.title || `跨批次每周质量汇总报告_${weeklyPeriod}`, report.markdown);
      return;
    }
    if (isFilteredReportMode) {
      const parts = ["AI代码质量审查报告", date, runId];
      if (target && target !== "_summary") parts.push(target);
      if (reportLevel) parts.push(reportLevel.replace("_", "-"));
      downloadMarkdown(parts.join("_"), report.markdown);
      return;
    }
    downloadMarkdown(`${date}_${target === "_summary" ? "summary" : target}`, report.markdown);
  };

  const handleGenerateSummary = async () => {
    if (!date || !runId) return;
    setExportBusy(true);
    setError(null);
    try {
      const res = await api.generateSummary(date, runId);
      setReportLevel("");
      setTarget("_summary");
      setReport({ type: "summary", date, run_id: runId, markdown: res.markdown });
    } catch (err) {
      setError(err instanceof Error ? err.message : "生成汇总报告失败");
    } finally {
      setExportBusy(false);
    }
  };

  const handleDownloadDocx = async (refresh = false) => {
    if (!isWeeklySummaryMode && (!date || !runId)) return;
    setExportBusy(true);
    setError(null);
    try {
      if (isWeeklySummaryMode) {
        await api.downloadWeeklySummaryDocx(weeklyPeriod, report?.title);
      } else if (isFilteredReportMode) {
        const pidParam = target && target !== "_summary" ? target : "";
        await api.downloadFilteredBatchReportDocx(date, runId, {
          level: reportLevel,
          project_id: pidParam || undefined,
          q: pidParam ? undefined : (projectSearch.trim() || selectedProjectGroup) || undefined,
        });
      } else if (target) {
        await api.downloadReportDocx(date, runId, target, refresh);
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : "导出 Word 失败");
    } finally {
      setExportBusy(false);
    }
  };

  const handleExportPdf = () => {
    if (!report?.markdown) return;
    const base = isWeeklySummaryMode
      ? report.title || `跨批次每周质量汇总报告_${weeklyPeriod}`
      : isFilteredReportMode
      ? `AI代码质量审查报告_${date}_${runId}_${reportLevel.replace("_", "-")}`
      : `${date}_${target === "_summary" ? "summary" : target}`;
    let banner = "";
    if (report.type === "project") {
      const totalStr = report.scores?.total != null ? report.scores.total.toFixed(1) : "暂不评分";
      const secStr = report.scores?.security_score != null ? report.scores.security_score.toFixed(1) : "—";
      const gradeStr = report.scores?.grade || "—";
      banner = `<div class="pdf-meta-banner"><b>${escapeHtml(report.project_id || target)}</b> · 批次 ${escapeHtml(
        `${date} / ${runId}`
      )} · 总评分 ${escapeHtml(totalStr)}（${escapeHtml(gradeStr)}） · 安全评分 ${escapeHtml(secStr)}</div>`;
    } else if (report.type === "filtered") {
      banner = `<div class="pdf-meta-banner"><b>AI代码质量审查报告</b> · 批次 ${escapeHtml(
        `${date} / ${runId}`
      )} · 等级 ${escapeHtml(report.level_label || reportLevel)} · 命中 ${report.issue_count ?? 0} 条问题</div>`;
    }
    exportHtmlToPdf(base, banner + html);
  };

  const handleExportIssuesCsv = () => {
    if (!report?.issues) return;
    const isAgg = report.type === "filtered";
    const header = isAgg
      ? ["项目名称", "项目ID", "板块", "项目经理", "编号", "等级", "质量八性", "检查项", "问题标题", "证据", "影响", "修复建议", "工作量"]
      : ["ID", "等级", "检查项", "处置状态", "处置说明", "问题标题", "证据", "影响", "修复建议", "工作量"];
    const sourceList = isAgg ? report.issues : filteredIssues;
    const lines = [
      header.join(","),
      ...sourceList.map((i) =>
        (isAgg
          ? [
              i.project_name || "",
              i.project_id || "",
              i.department || "",
              i.owner || "",
              i.issue_id,
              i.level,
              i.dimension || "",
              `${i.item_id} ${i.item_name || ""}`.trim(),
              i.title,
              i.evidence_text,
              i.impact,
              i.suggestion,
              i.effort,
            ]
          : [
              i.issue_id,
              i.level,
              i.item_id,
              TRIAGE_META[i.triage_status || "open"].label,
              i.triage_reason || "",
              i.title,
              i.evidence_text,
              i.impact,
              i.suggestion,
              i.effort,
            ]
        )
          .map(csvCell)
          .join(",")
      ),
    ];
    const fname = isAgg
      ? `AI代码质量审查问题_${date}_${runId}_${reportLevel.replace("_", "-")}.csv`
      : `${date}_${target}_issues.csv`;
    downloadBlob(fname, "\ufeff" + lines.join("\n"), "text/csv;charset=utf-8");
  };

  return (
    <div>
      <div className="card no-print" style={{ marginBottom: 14 }}>
        <div className="filters" style={{ marginBottom: 0 }}>
          <select
            value={date && runId ? `${date}/${runId}` : ""}
            onChange={(e) => {
              const [d, r] = e.target.value.split("/");
              setDate(d || "");
              setRunId(r || "");
              setSelectedProjectGroup("");
              setTarget(isAdmin ? "_summary" : "");
            }}
          >
            {runs.length === 0 && <option value="">暂无批次</option>}
            {runs.map((r) => (
              <option key={`${r.date}/${r.run_id}`} value={`${r.date}/${r.run_id}`}>
                {r.date} · {r.run_id} ({r.ok_count}/{r.total_projects})
              </option>
            ))}
          </select>

          <select
            value={selectedProjectGroup}
            onChange={(e) => {
              const grp = e.target.value;
              setSelectedProjectGroup(grp);
              if (grp && target && target !== "_summary" && target !== "_weekly_summary") {
                const cur = okProjects.find((p) => p.project_id === target);
                if (!cur || (extractProjectGroup(cur.project_name) || "未归属") !== grp) {
                  const firstInGrp = okProjects.find((p) => (extractProjectGroup(p.project_name) || "未归属") === grp);
                  if (firstInGrp) setTarget(firstInGrp.project_id);
                }
              }
            }}
            style={{ maxWidth: 210 }}
            title="按所属项目筛选报告"
          >
            <option value="">全部项目 ({projectGroups.length})</option>
            {projectGroups.map(([grp, cnt]) => (
              <option key={grp} value={grp}>
                {grp} ({cnt})
              </option>
            ))}
          </select>

          <input
            placeholder="按应用名 / 标识 / ID 筛选…"
            value={projectSearch}
            onChange={(e) => setProjectSearch(e.target.value)}
            style={{ width: 170 }}
          />

          <select value={target} onChange={(e) => setTarget(e.target.value)} style={{ maxWidth: 260 }}>
            <option value="_weekly_summary">跨批次每周汇总报告</option>
            {isAdmin && (
              <option value="_summary">
                {isFilteredReportMode ? "该批次全部项目（按等级汇总）" : "跨项目汇总报告 (_summary.md)"}
              </option>
            )}
            {!isAdmin && isFilteredReportMode && <option value="_summary">我负责的全部项目（按等级汇总）</option>}
            {!isAdmin && !isFilteredReportMode && visibleProjects.length === 0 && <option value="">暂无可阅读报告</option>}
            {visibleProjects.map((p) => (
              <option key={p.project_id} value={p.project_id}>
                {p.project_name || p.project_id}
                {p.app_name && p.app_name !== p.project_name ? ` / ${p.app_name}` : ""} ({p.app_code || p.project_id})
              </option>
            ))}
          </select>

          {isWeeklySummaryMode ? (
            <div style={{ display: "flex", alignItems: "center", gap: 6, flexWrap: "wrap" }}>
              <button
                type="button"
                className="btn"
                style={{ padding: "5px 8px", fontSize: 12 }}
                onClick={() => setWeeklyPeriod((p) => shiftIsoWeek(p, -1))}
              >
                <ChevronLeft size={13} /> 上一周
              </button>
              <input
                type="week"
                value={weeklyPeriod}
                onChange={(e) => e.target.value && setWeeklyPeriod(e.target.value)}
                style={{ width: 155, padding: "5px 8px", fontSize: 12.5 }}
              />
              <button
                type="button"
                className="btn"
                style={{ padding: "5px 8px", fontSize: 12 }}
                onClick={() => setWeeklyPeriod((p) => shiftIsoWeek(p, 1))}
              >
                下一周 <ChevronRight size={13} />
              </button>
              <button
                type="button"
                className="btn"
                style={{ padding: "5px 8px", fontSize: 12 }}
                onClick={() => setWeeklyPeriod(getIsoWeekFromDate())}
              >
                本周
              </button>
              <button
                type="button"
                className="btn"
                style={{ padding: "5px 8px", fontSize: 12 }}
                onClick={() => setWeeklyRefreshKey((k) => k + 1)}
              >
                <RefreshCw size={13} /> 刷新
              </button>
            </div>
          ) : (
            <>
              <div className="weekday-group" title="按问题等级筛选并输出《AI代码质量审查报告》">
                {(
                  [
                    ["", "完整报告"],
                    ["P0", "P0"],
                    ["P1", "P1"],
                    ["P2_P3", "P2/P3"],
                  ] as const
                ).map(([val, label]) => (
                  <button
                    key={val || "all"}
                    type="button"
                    className={`weekday-btn ${reportLevel === val ? "active" : ""}`}
                    onClick={() => setReportLevel(val)}
                  >
                    {label}
                  </button>
                ))}
              </div>

              {!isFilteredReportMode && (
                <>
                  <button
                    className="btn"
                    style={{ padding: "6px 8px" }}
                    disabled={currentIdx <= 0}
                    title="上一份报告"
                    onClick={() => currentIdx > 0 && setTarget(targetOrder[currentIdx - 1])}
                  >
                    <ChevronLeft size={14} />
                  </button>
                  <button
                    className="btn"
                    style={{ padding: "6px 8px" }}
                    disabled={currentIdx < 0 || currentIdx >= targetOrder.length - 1}
                    title="下一份报告"
                    onClick={() =>
                      currentIdx >= 0 && currentIdx < targetOrder.length - 1 && setTarget(targetOrder[currentIdx + 1])
                    }
                  >
                    <ChevronRight size={14} />
                  </button>
                </>
              )}
            </>
          )}

          <button
            className="btn"
            onClick={openBatchExportModal}
            title="按所属项目多选批量打包导出 ZIP（支持当前批次或跨批次取最新报告）"
          >
            <FileArchive size={14} /> 按项目批量导出 (.zip)
          </button>

          <button className="btn" onClick={handleCopyLink} title="复制当前报告直达链接">
            {copied ? <Check size={14} /> : <Link2 size={14} />} {copied ? "已复制" : "复制链接"}
          </button>

          {isAdmin && !isFilteredReportMode && target === "_summary" && date && runId && (
            <button
              className="btn btn-primary"
              disabled={exportBusy}
              title="按 Word 汇总模板即时生成/刷新当前批次汇总报告"
              onClick={() => void handleGenerateSummary()}
            >
              <RefreshCw size={14} /> {exportBusy ? "生成中…" : report ? "刷新汇总" : "生成汇总报告"}
            </button>
          )}

          {report && (
            <>
              <button
                className={`btn ${isFilteredReportMode ? "btn-primary" : ""}`}
                disabled={exportBusy}
                onClick={() => void handleDownloadDocx(false)}
                title="导出为 Word (.docx) 文档"
              >
                <FileText size={14} /> {isFilteredReportMode ? "导出筛选 Word (.docx)" : "下载 Word (.docx)"}
              </button>
              <button className="btn" onClick={handleDownloadMd}>
                <Download size={14} /> 下载 Markdown
              </button>
              <button className="btn" onClick={handleExportPdf}>
                <Printer size={14} /> 导出 PDF
              </button>
              {(report.type === "project" || report.type === "filtered") && (report.issues?.length ?? 0) > 0 && (
                <button className="btn" onClick={handleExportIssuesCsv}>
                  <Download size={14} /> 导出问题 CSV
                </button>
              )}
            </>
          )}

          {report?.type === "project" && (
            <div style={{ marginLeft: "auto", display: "flex", gap: 6 }}>
              <button
                className={`btn ${tab === "markdown" ? "btn-primary" : ""}`}
                onClick={() => setTab("markdown")}
              >
                Markdown 全文
              </button>
              <button
                className={`btn ${tab === "issues" ? "btn-primary" : ""}`}
                onClick={() => setTab("issues")}
              >
                风险问题筛选 ({report.issues?.length ?? 0})
              </button>
            </div>
          )}
        </div>
        {isFilteredReportMode && report?.type === "filtered" && (
          <div
            style={{
              marginTop: 10,
              padding: "8px 12px",
              borderRadius: 8,
              border: "1px solid color-mix(in srgb, var(--accent) 40%, var(--border))",
              background: "color-mix(in srgb, var(--accent) 7%, var(--bg-1))",
              display: "flex",
              alignItems: "center",
              justifyContent: "space-between",
              flexWrap: "wrap",
              gap: 8,
              fontSize: 12.5,
            }}
          >
            <span>
              当前按 <b>批次 {date} / {runId}</b> + <b>{report.level_label}</b>
              {target && target !== "_summary" ? (
                <> + <b>指定项目 {target}</b></>
              ) : projectSearch.trim() ? (
                <> + <b>项目关键词「{projectSearch.trim()}」</b></>
              ) : (
                " + 全部项目"
              )}
              {" "}聚合输出《AI代码质量审查报告》：覆盖 <b>{report.project_count ?? 0}</b> 个项目，命中{" "}
              <b>{report.matched_project_count ?? 0}</b> 个项目 / <b>{report.issue_count ?? 0}</b> 条问题。
            </span>
            <button
              type="button"
              className="btn"
              style={{ padding: "3px 9px", fontSize: 12 }}
              onClick={() => setReportLevel("")}
            >
              返回完整报告
            </button>
          </div>
        )}
      </div>

      {error && <div className="card muted">{error}</div>}

      {report && report.type === "project" && report.dimensions && (
        <div className="card" style={{ marginBottom: 14 }}>
          <div className="card-title">
            <span>
              {report.project_id} · 总评分{" "}
              {report.scores?.total != null ? report.scores.total.toFixed(1) : "暂不评分"}（
              {report.scores?.grade || "—"}） · 安全评分{" "}
              {report.scores?.security_score != null ? report.scores.security_score.toFixed(1) : "—"}
            </span>
            <span className="sub">
              有效问题：P0 {report.effective_issue_counts?.P0 ?? report.issue_counts?.P0 ?? 0} / P1{" "}
              {report.effective_issue_counts?.P1 ?? report.issue_counts?.P1 ?? 0} / P2{" "}
              {report.effective_issue_counts?.P2 ?? report.issue_counts?.P2 ?? 0} / P3{" "}
              {report.effective_issue_counts?.P3 ?? report.issue_counts?.P3 ?? 0}
              {(report.triage_summary?.exempted ?? 0) > 0 && (
                <> · 已豁免 {report.triage_summary!.exempted} 条</>
              )}
            </span>
          </div>
          <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(240px, 1fr))", gap: "4px 20px" }}>
            {report.dimensions.map((d) => (
              <div className="dim-row" key={d.id}>
                <span>
                  {d.id}. {d.name}
                </span>
                <div className="dim-bar-track">
                  <div
                    className="dim-bar-fill"
                    style={{ width: `${d.score == null ? 0 : Math.min(100, d.score * 10)}%` }}
                  />
                </div>
                <span style={{ textAlign: "right" }}>
                  {d.score == null ? "暂不评分" : d.score.toFixed(1)}
                </span>
              </div>
            ))}
          </div>
        </div>
      )}

      {report && tab === "issues" && report.type === "project" ? (
        <div className="card">
          <div className="filters no-print" style={{ alignItems: "center" }}>
            <select value={levelFilter} onChange={(e) => setLevelFilter(e.target.value)}>
              <option value="">全部等级</option>
              <option value="P0">P0</option>
              <option value="P1">P1</option>
              <option value="P2">P2</option>
              <option value="P3">P3</option>
            </select>
            <select value={triageFilter} onChange={(e) => setTriageFilter(e.target.value)}>
              <option value="">全部处置状态</option>
              <option value="active">排除已豁免（仅看有效问题）</option>
              <option value="open">待整改 ({report.triage_summary?.open ?? 0})</option>
              <option value="planned">已排期 ({report.triage_summary?.planned ?? 0})</option>
              <option value="fixed">已修复待复核 ({report.triage_summary?.fixed ?? 0})</option>
              <option value="exempted">已豁免 / 误报 ({report.triage_summary?.exempted ?? 0})</option>
            </select>
            <input
              placeholder="搜索问题标题 / 检查项 / 文件路径 / 建议 / 豁免说明"
              value={issueQuery}
              onChange={(e) => setIssueQuery(e.target.value)}
              style={{ minWidth: 260, flex: "1 1 240px" }}
            />
            {report.triage_summary && (
              <span className="muted" style={{ fontSize: 12, marginLeft: "auto" }}>
                待整改 <b>{report.triage_summary.open}</b> · 已排期 <b>{report.triage_summary.planned}</b> · 已修复{" "}
                <b>{report.triage_summary.fixed}</b> · 已豁免 <b>{report.triage_summary.exempted}</b>
              </span>
            )}
          </div>
          <div className="table-wrap">
            <table>
              <thead>
                <tr>
                  <th>ID</th>
                  <th>等级</th>
                  <th>检查项</th>
                  <th>处置状态</th>
                  <th>问题标题</th>
                  <th>证据</th>
                  <th>修复建议</th>
                  <th>工作量</th>
                  <th className="no-print">操作</th>
                </tr>
              </thead>
              <tbody>
                {filteredIssues.map((i) => {
                  const st = i.triage_status || "open";
                  const meta = TRIAGE_META[st];
                  return (
                    <tr
                      key={`${i.issue_id}-${i.item_id}-${i.fingerprint || ""}`}
                      style={{ opacity: st === "exempted" ? 0.62 : 1 }}
                    >
                      <td>{i.issue_id}</td>
                      <td>
                        <span className={`lv-badge lv-${i.level}`}>{i.level}</span>
                      </td>
                      <td>{i.item_id}</td>
                      <td style={{ whiteSpace: "normal", minWidth: 118 }}>
                        <span
                          className="chip"
                          style={{ borderColor: meta.color, color: meta.color, fontSize: 11.5 }}
                          title={i.triage_reason || undefined}
                        >
                          {meta.label}
                        </span>
                        {i.triage_reason && (
                          <div className="muted" style={{ fontSize: 11, marginTop: 3, lineHeight: 1.35 }}>
                            {i.triage_reason.slice(0, 50)}
                            {i.triage_reason.length > 50 ? "…" : ""}
                          </div>
                        )}
                      </td>
                      <td style={{ whiteSpace: "normal", minWidth: 200 }}>{i.title}</td>
                      <td style={{ whiteSpace: "normal", minWidth: 180 }} className="sub">
                        {i.evidence_text || "—"}
                      </td>
                      <td style={{ whiteSpace: "normal", minWidth: 230 }}>{i.suggestion || "—"}</td>
                      <td>{i.effort || "—"}</td>
                      <td className="no-print">
                        <button
                          type="button"
                          className="btn"
                          style={{ padding: "3px 8px", fontSize: 12 }}
                          onClick={() => openTriageModal(i)}
                        >
                          <ShieldCheck size={12} /> 处置
                        </button>
                      </td>
                    </tr>
                  );
                })}
                {filteredIssues.length === 0 && (
                  <tr>
                    <td colSpan={9} className="muted" style={{ textAlign: "center", padding: 24 }}>
                      没有匹配的风险问题
                    </td>
                  </tr>
                )}
              </tbody>
            </table>
          </div>
        </div>
      ) : (
        report && (
          <div className={toc.length > 0 ? "report-layout" : undefined}>
            {toc.length > 0 && (
              <aside className="card toc-panel no-print">
                <div className="card-title" style={{ marginBottom: 8 }}>
                  <span>目录导航</span>
                </div>
                {toc.map((item) => (
                  <button
                    key={item.id}
                    className={`toc-link level-${item.depth}`}
                    title={item.text}
                    onClick={() =>
                      document.getElementById(item.id)?.scrollIntoView({ behavior: "smooth", block: "start" })
                    }
                  >
                    {item.text}
                  </button>
                ))}
              </aside>
            )}
            <div className="card">
              <div
                className="markdown-body"
                dangerouslySetInnerHTML={{ __html: html }}
                onClick={(e) => {
                  const anchor = (e.target as HTMLElement).closest("a");
                  const href = anchor?.getAttribute("href") || "";
                  const m = href.match(/^([A-Za-z0-9._-]+)\.md$/);
                  if (m) {
                    e.preventDefault();
                    setTarget(m[1]);
                  }
                }}
              />
            </div>
          </div>
        )
      )}
      {triageTarget && (
        <div className="modal-backdrop" onClick={() => setTriageTarget(null)}>
          <form
            className="modal-dialog"
            style={{ width: "min(520px, 95vw)", display: "grid", gap: 12 }}
            onClick={(e) => e.stopPropagation()}
            onSubmit={(e) => void handleSaveTriage(e)}
          >
            <div className="card-title">
              <span>问题整改追踪 / 风险豁免</span>
              <button type="button" className="btn" onClick={() => setTriageTarget(null)}>
                关闭
              </button>
            </div>
            <div style={{ fontSize: 12.5, padding: "8px 10px", borderRadius: 8, background: "var(--bg-2)" }}>
              <div style={{ display: "flex", alignItems: "center", gap: 6, marginBottom: 4 }}>
                <span className={`lv-badge lv-${triageTarget.level}`}>{triageTarget.level}</span>
                <b>{triageTarget.item_id}</b>
                <span>{triageTarget.title}</span>
              </div>
              {triageTarget.evidence_text && (
                <div className="muted" style={{ fontSize: 11.5 }}>
                  证据：{triageTarget.evidence_text}
                </div>
              )}
            </div>

            <div style={{ display: "grid", gap: 6 }}>
              <span className="muted" style={{ fontSize: 12 }}>
                处置状态（系统基于问题指纹跨批次自动记忆，代码行号小幅偏移仍可命中）
              </span>
              <div style={{ display: "flex", gap: 8, flexWrap: "wrap" }}>
                {(["open", "planned", "fixed", "exempted"] as IssueTriageStatus[]).map((st) => (
                  <button
                    key={st}
                    type="button"
                    className={`btn ${triageStatusInput === st ? "btn-primary" : ""}`}
                    style={{ padding: "5px 10px", fontSize: 12.5 }}
                    onClick={() => setTriageStatusInput(st)}
                  >
                    {TRIAGE_META[st].label}
                  </button>
                ))}
              </div>
            </div>

            <label style={{ display: "grid", gap: 4, fontSize: 12 }}>
              <span className="muted">
                处置说明 / 豁免原因{triageStatusInput === "exempted" ? "（豁免必填）*" : "（可选）"}
              </span>
              <textarea
                rows={3}
                value={triageReasonInput}
                onChange={(e) => setTriageReasonInput(e.target.value)}
                required={triageStatusInput === "exempted"}
                placeholder={
                  triageStatusInput === "exempted"
                    ? "例如：该接口仅内网定时任务调用且由网关统一鉴权，业务评估为可接受风险"
                    : "例如：已纳入下周迭代修复 / 已在提交 abc123 修复待复核"
                }
                style={{
                  width: "100%",
                  padding: 8,
                  borderRadius: 8,
                  border: "1px solid var(--border)",
                  background: "var(--bg-2)",
                  color: "var(--text-1)",
                  fontSize: 12.5,
                }}
              />
            </label>

            {triageTarget.triage_updated_by && (
              <div className="muted" style={{ fontSize: 11.5 }}>
                上次更新：{triageTarget.triage_updated_by} · {(triageTarget.triage_updated_at || "").replace("T", " ").slice(0, 19)}
              </div>
            )}

            <div className="confirm-footer">
              <button type="button" className="btn" disabled={triageBusy} onClick={() => setTriageTarget(null)}>
                取消
              </button>
              <button type="submit" className="btn btn-primary" disabled={triageBusy}>
                {triageBusy ? "保存中…" : "保存处置状态"}
              </button>
            </div>
          </form>
        </div>
      )}

      {/* 按项目批量导出 ZIP 弹窗 */}
      {batchModalOpen && (
        <div className="modal-backdrop" onClick={() => !batchExporting && setBatchModalOpen(false)}>
          <div
            className="modal-dialog"
            style={{ width: "min(680px, 95vw)", maxHeight: "88vh", display: "flex", flexDirection: "column", gap: 12 }}
            onClick={(e) => e.stopPropagation()}
          >
            <div className="card-title" style={{ marginBottom: 0 }}>
              <span style={{ display: "inline-flex", alignItems: "center", gap: 6 }}>
                <FileArchive size={16} /> 按项目批量导出报告 (.zip)
              </span>
              <button type="button" className="btn" disabled={batchExporting} onClick={() => setBatchModalOpen(false)}>
                关闭
              </button>
            </div>

            <div className="muted" style={{ fontSize: 12 }}>
              按「所属项目」分文件夹打包，每个应用生成独立报告文件（不额外合并汇总文档）。
            </div>

            <div style={{ display: "grid", gap: 10, padding: "10px 12px", borderRadius: 8, background: "var(--bg-2)", border: "1px solid var(--border)" }}>
              <div style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap", fontSize: 12.5 }}>
                <span className="muted" style={{ minWidth: 64 }}>报告范围：</span>
                <div className="weekday-group">
                  <button
                    type="button"
                    className={`weekday-btn ${batchScope === "batch" ? "active" : ""}`}
                    disabled={batchExporting}
                    onClick={() => setBatchScope("batch")}
                  >
                    当前批次{date ? ` (${date})` : ""}
                  </button>
                  <button
                    type="button"
                    className={`weekday-btn ${batchScope === "latest" ? "active" : ""}`}
                    disabled={batchExporting}
                    onClick={() => setBatchScope("latest")}
                  >
                    跨批次最新报告
                  </button>
                </div>
              </div>

              <div style={{ display: "flex", alignItems: "center", gap: 16, flexWrap: "wrap", fontSize: 12.5 }}>
                <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
                  <span className="muted" style={{ minWidth: 64 }}>报告内容：</span>
                  <div className="weekday-group">
                    {(
                      [
                        ["", "完整报告"],
                        ["P0", "仅 P0"],
                        ["P1", "仅 P1"],
                        ["P2_P3", "仅 P2/P3"],
                      ] as const
                    ).map(([val, label]) => (
                      <button
                        key={val || "full"}
                        type="button"
                        className={`weekday-btn ${batchLevel === val ? "active" : ""}`}
                        disabled={batchExporting}
                        onClick={() => setBatchLevel(val)}
                      >
                        {label}
                      </button>
                    ))}
                  </div>
                </div>

                <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
                  <span className="muted">文件格式：</span>
                  <div className="weekday-group">
                    <button
                      type="button"
                      className={`weekday-btn ${batchFormat === "docx" ? "active" : ""}`}
                      disabled={batchExporting}
                      onClick={() => setBatchFormat("docx")}
                    >
                      Word (.docx)
                    </button>
                    <button
                      type="button"
                      className={`weekday-btn ${batchFormat === "md" ? "active" : ""}`}
                      disabled={batchExporting}
                      onClick={() => setBatchFormat("md")}
                    >
                      Markdown (.md)
                    </button>
                  </div>
                </div>
              </div>
            </div>

            {batchError && (
              <div
                style={{
                  fontSize: 12.5,
                  padding: "8px 10px",
                  borderRadius: 8,
                  border: "1px solid var(--critical)",
                  color: "var(--critical)",
                  background: "color-mix(in srgb, var(--critical) 8%, transparent)",
                }}
              >
                {batchError}
              </div>
            )}

            <div style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
              <select
                value={batchDeptFilter}
                onChange={(e) => {
                  setBatchDeptFilter(e.target.value);
                  setBatchProjectFilter("");
                }}
                style={{ maxWidth: 150 }}
                disabled={batchLoading}
              >
                <option value="">全部板块</option>
                {batchDepts.map((d) => (
                  <option key={d} value={d}>
                    {d}
                  </option>
                ))}
              </select>
              <select
                value={batchProjectFilter}
                onChange={(e) => {
                  const grp = e.target.value;
                  setBatchProjectFilter(grp);
                  if (grp) {
                    const hit = (batchOptions?.projects ?? []).find((g) => g.project_group === grp);
                    if (hit) {
                      setBatchSelectedPids((prev) => {
                        const next = new Set(prev);
                        for (const a of hit.apps) next.add(a.project_id);
                        return next;
                      });
                    }
                  }
                }}
                style={{ maxWidth: 210 }}
                disabled={batchLoading}
              >
                <option value="">全部项目 ({(batchOptions?.projects ?? []).length})</option>
                {(batchOptions?.projects ?? [])
                  .filter((g) => !batchDeptFilter || g.departments.includes(batchDeptFilter))
                  .map((g) => (
                    <option key={g.project_group} value={g.project_group}>
                      {g.project_group} ({g.app_count})
                    </option>
                  ))}
              </select>
              <input
                placeholder="搜索项目 / 应用 / 经理…"
                value={batchSearch}
                onChange={(e) => setBatchSearch(e.target.value)}
                style={{ flex: 1, minWidth: 160 }}
              />
              <button
                type="button"
                className="btn"
                style={{ padding: "5px 9px", fontSize: 12 }}
                disabled={batchLoading || filteredBatchGroups.length === 0}
                onClick={selectAllVisibleBatch}
              >
                全选当前 ({filteredBatchGroups.length})
              </button>
              <button
                type="button"
                className="btn"
                style={{ padding: "5px 9px", fontSize: 12 }}
                disabled={batchSelectedPids.size === 0}
                onClick={() => setBatchSelectedPids(new Set())}
              >
                清空
              </button>
            </div>

            <div
              style={{
                flex: 1,
                minHeight: 200,
                maxHeight: "42vh",
                overflowY: "auto",
                border: "1px solid var(--border)",
                borderRadius: 8,
                padding: 6,
                display: "grid",
                gap: 4,
                alignContent: "start",
              }}
            >
              {batchLoading ? (
                <div className="muted" style={{ textAlign: "center", padding: 32, fontSize: 13 }}>
                  正在加载可导出项目清单…
                </div>
              ) : filteredBatchGroups.length === 0 ? (
                <div className="muted" style={{ textAlign: "center", padding: 32, fontSize: 13 }}>
                  当前范围下暂无可导出的成功审查报告
                </div>
              ) : (
                filteredBatchGroups.map((g) => {
                  const pids = g.apps.map((a) => a.project_id);
                  const selCount = pids.filter((id) => batchSelectedPids.has(id)).length;
                  const allSel = selCount > 0 && selCount === pids.length;
                  const someSel = selCount > 0 && selCount < pids.length;
                  const expanded = batchExpandedGroups.has(g.project_group);
                  return (
                    <div
                      key={g.project_group}
                      style={{
                        border: "1px solid var(--border)",
                        borderRadius: 6,
                        background: selCount > 0 ? "color-mix(in srgb, var(--accent) 5%, var(--bg-1))" : "var(--bg-1)",
                      }}
                    >
                      <div
                        style={{
                          display: "flex",
                          alignItems: "center",
                          gap: 8,
                          padding: "7px 10px",
                          fontSize: 13,
                        }}
                      >
                        <input
                          type="checkbox"
                          checked={allSel}
                          ref={(el) => {
                            if (el) el.indeterminate = someSel;
                          }}
                          onChange={() => toggleBatchGroup(pids)}
                        />
                        <div
                          style={{ flex: 1, minWidth: 0, cursor: "pointer" }}
                          onClick={() => toggleBatchGroup(pids)}
                        >
                          <div style={{ fontWeight: 600 }}>{g.project_group}</div>
                          <div className="muted" style={{ fontSize: 11.5 }}>
                            {g.departments.join("、") || "未分组"}
                            {g.owners.length > 0 ? ` · ${g.owners.join("、")}` : ""}
                          </div>
                        </div>
                        <span className="chip" style={{ fontSize: 11.5 }}>
                          {selCount > 0 ? `${selCount}/` : ""}{g.app_count} 个应用
                        </span>
                        <button
                          type="button"
                          className="btn"
                          style={{ padding: "2px 6px", fontSize: 11.5 }}
                          onClick={() =>
                            setBatchExpandedGroups((prev) => {
                              const next = new Set(prev);
                              if (next.has(g.project_group)) next.delete(g.project_group);
                              else next.add(g.project_group);
                              return next;
                            })
                          }
                        >
                          {expanded ? <ChevronDown size={12} /> : <ChevronRight size={12} />} 明细
                        </button>
                      </div>

                      {expanded && (
                        <div
                          style={{
                            borderTop: "1px dashed var(--border)",
                            padding: "6px 10px 8px 32px",
                            display: "grid",
                            gap: 4,
                          }}
                        >
                          {g.apps.map((a) => (
                            <label
                              key={a.project_id}
                              style={{
                                display: "flex",
                                alignItems: "center",
                                gap: 8,
                                fontSize: 12,
                                cursor: "pointer",
                              }}
                            >
                              <input
                                type="checkbox"
                                checked={batchSelectedPids.has(a.project_id)}
                                onChange={() => toggleBatchApp(a.project_id)}
                              />
                              <span style={{ fontWeight: 500 }}>{a.app_name}</span>
                              <span className="muted">{a.app_code || a.project_id}</span>
                              <span className="muted" style={{ marginLeft: "auto", fontSize: 11 }}>
                                {a.date}
                              </span>
                            </label>
                          ))}
                        </div>
                      )}
                    </div>
                  );
                })
              )}
            </div>

            <div className="confirm-footer" style={{ justifyContent: "space-between", alignItems: "center" }}>
              <span className="muted" style={{ fontSize: 12.5 }}>
                已选 <b>{batchSelectedGroupCount}</b> 个项目，共 <b>{batchSelectedPids.size}</b> 份应用报告
              </span>
              <div style={{ display: "flex", gap: 8 }}>
                <button type="button" className="btn" disabled={batchExporting} onClick={() => setBatchModalOpen(false)}>
                  取消
                </button>
                <button
                  type="button"
                  className="btn btn-primary"
                  disabled={batchExporting || batchSelectedPids.size === 0}
                  onClick={() => void handleRunBatchExport()}
                >
                  <Download size={14} />{" "}
                  {batchExporting
                    ? "打包导出中…"
                    : `导出 ZIP (${batchSelectedPids.size} 份)`}
                </button>
              </div>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
