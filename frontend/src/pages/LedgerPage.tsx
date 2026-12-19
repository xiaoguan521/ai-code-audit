import { FormEvent, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import {
  AlertTriangle,
  Check,
  CheckCircle2,
  ChevronLeft,
  ChevronRight,
  ClipboardList,
  Download,
  Edit3,
  FileSpreadsheet,
  GitBranch,
  RefreshCw,
  RotateCcw,
  Save,
  Trash2,
  Upload,
  X,
} from "lucide-react";
import { api } from "../api";
import { ConfirmDialog } from "../components/ConfirmDialog";
import type { AuthUser, LedgerEntry, LedgerResponse } from "../types";

interface Props {
  currentUser: AuthUser;
  onOpenReport?: (date: string, runId: string, target: string) => void;
}

const LEVEL_COLOR: Record<string, string> = {
  P0: "var(--critical)",
  P1: "var(--serious)",
  P2: "var(--warning)",
  P3: "var(--accent)",
};

export function LedgerPage({ currentUser, onOpenReport }: Props) {
  const isAdmin = currentUser.role === "superadmin" || currentUser.role === "admin";
  const [data, setData] = useState<LedgerResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [syncing, setSyncing] = useState(false);
  const [exporting, setExporting] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [selectedIds, setSelectedIds] = useState<Set<number>>(new Set());
  const [deleteTarget, setDeleteTarget] = useState<{ mode: "single"; item: LedgerEntry } | { mode: "batch"; ids: number[] } | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  // 全部 9 项筛选条件（首次加载自动定位到最新检查批次）
  const [batch, setBatch] = useState("");
  const batchInitializedRef = useRef(false);
  const [level, setLevel] = useState("");
  const [project, setProject] = useState("");
  const [dimension, setDimension] = useState("");
  const [itemFilter, setItemFilter] = useState("");
  const [query, setQuery] = useState("");
  const [plannedFrom, setPlannedFrom] = useState("");
  const [plannedTo, setPlannedTo] = useState("");
  const [isFixed, setIsFixed] = useState("");
  const [actualFrom, setActualFrom] = useState("");
  const [actualTo, setActualTo] = useState("");
  const [overdueOnly, setOverdueOnly] = useState(false);

  // 分页
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(50);

  // 编辑弹窗
  const [editTarget, setEditTarget] = useState<LedgerEntry | null>(null);
  const [editNeedFix, setEditNeedFix] = useState("是");
  const [editPlannedDue, setEditPlannedDue] = useState("");
  const [editIsFixed, setEditIsFixed] = useState("否");
  const [editActualDate, setEditActualDate] = useState("");
  const [editRemark, setEditRemark] = useState("");
  const [saving, setSaving] = useState(false);
  const [editError, setEditError] = useState<string | null>(null);

  // 按批次批量导入弹窗
  const [importOpen, setImportOpen] = useState(false);
  const [importBatch, setImportBatch] = useState("");
  const [importFile, setImportFile] = useState<File | null>(null);
  const [importing, setImporting] = useState(false);
  const [importError, setImportError] = useState<string | null>(null);
  const [importResult, setImportResult] = useState<{
    total_rows: number;
    updated: number;
    unchanged: number;
    skipped: number;
    errors: Array<{ row: number; reason: string }>;
  } | null>(null);

  const flashNotice = (msg: string) => {
    setNotice(msg);
    setTimeout(() => setNotice((cur) => (cur === msg ? null : cur)), 3200);
  };

  const filterParams = useMemo(
    () => ({
      batch,
      level,
      project: project.trim(),
      dimension,
      item: itemFilter.trim(),
      q: query.trim(),
      planned_from: plannedFrom,
      planned_to: plannedTo,
      is_fixed: isFixed,
      actual_from: actualFrom,
      actual_to: actualTo,
      overdue: overdueOnly,
    }),
    [batch, level, project, dimension, itemFilter, query, plannedFrom, plannedTo, isFixed, actualFrom, actualTo, overdueOnly]
  );

  const latestBatch = data?.filter_options?.batches?.[0] ?? "";
  const hasFilters = Boolean(
    (batch && batch !== latestBatch) ||
      level ||
      project.trim() ||
      dimension ||
      itemFilter.trim() ||
      query.trim() ||
      plannedFrom ||
      plannedTo ||
      isFixed ||
      actualFrom ||
      actualTo ||
      overdueOnly
  );

  const loadLedger = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const res = await api.ledger({ ...filterParams, page, page_size: pageSize });
      if (!batchInitializedRef.current) {
        batchInitializedRef.current = true;
        const firstBatch = res.filter_options?.batches?.[0] ?? "";
        if (!filterParams.batch && firstBatch) {
          setData(res);
          setBatch(firstBatch);
          return;
        }
      }
      setData(res);
    } catch (err) {
      setError(err instanceof Error ? err.message : "加载代码检查台账失败");
    } finally {
      setLoading(false);
    }
  }, [filterParams, page, pageSize]);

  useEffect(() => {
    const timer = window.setTimeout(() => {
      void loadLedger();
    }, 120);
    return () => window.clearTimeout(timer);
  }, [loadLedger]);

  useEffect(() => {
    setPage(1);
  }, [filterParams, pageSize]);

  const resetFilters = () => {
    setBatch(latestBatch);
    setLevel("");
    setProject("");
    setDimension("");
    setItemFilter("");
    setQuery("");
    setPlannedFrom("");
    setPlannedTo("");
    setIsFixed("");
    setActualFrom("");
    setActualTo("");
    setOverdueOnly(false);
  };

  const handleSync = async () => {
    setSyncing(true);
    setError(null);
    try {
      const res = await api.syncLedger();
      flashNotice(`台账同步完成：扫描 ${res.synced_batches} 个批次，新增 ${res.inserted} 条（其中继承历史填报 ${res.inherited} 条）`);
      await loadLedger();
    } catch (err) {
      setError(err instanceof Error ? err.message : "同步台账失败");
    } finally {
      setSyncing(false);
    }
  };

  const handleExport = async (fmt: "xlsx" | "csv") => {
    setExporting(true);
    setError(null);
    try {
      await api.downloadLedgerExport(fmt, filterParams);
      flashNotice(`已导出 ${totalCount} 条台账记录 (${fmt.toUpperCase()})`);
    } catch (err) {
      setError(err instanceof Error ? err.message : "导出台账失败");
    } finally {
      setExporting(false);
    }
  };

  const openImportModal = () => {
    const defaultBatch = batch || data?.filter_options?.batches?.[0] || "";
    setImportBatch(defaultBatch);
    setImportFile(null);
    setImportError(null);
    setImportResult(null);
    setImportOpen(true);
  };

  const handleImportSubmit = async (e: FormEvent) => {
    e.preventDefault();
    if (!importBatch) {
      setImportError("请先选择要批量修改的目标检查批次");
      return;
    }
    if (!importFile) {
      setImportError("请先选择导出的 .xlsx 或 .csv 台账文件");
      return;
    }
    setImporting(true);
    setImportError(null);
    setImportResult(null);
    try {
      const content_base64 = await new Promise<string>((resolve, reject) => {
        const reader = new FileReader();
        reader.onload = () => {
          const resStr = typeof reader.result === "string" ? reader.result : "";
          const idx = resStr.indexOf(",");
          resolve(idx >= 0 ? resStr.slice(idx + 1) : resStr);
        };
        reader.onerror = () => reject(new Error("读取本地文件失败"));
        reader.readAsDataURL(importFile);
      });
      const res = await api.importLedgerBatch({
        batch: importBatch,
        filename: importFile.name,
        content_base64,
      });
      setImportResult(res);
      flashNotice(`批次导入完成：成功更新 ${res.updated} 条，无变更 ${res.unchanged} 条，跳过 ${res.skipped} 条`);
      if (batch !== importBatch) {
        setBatch(importBatch);
      } else {
        await loadLedger();
      }
    } catch (err) {
      setImportError(err instanceof Error ? err.message : "批量导入台账失败");
    } finally {
      setImporting(false);
    }
  };

  const openEditModal = (entry: LedgerEntry) => {
    setEditTarget(entry);
    setEditNeedFix(entry.need_fix || "是");
    setEditPlannedDue(entry.planned_due_date || "");
    setEditIsFixed(entry.is_fixed || "否");
    setEditActualDate(entry.actual_fix_date || "");
    setEditRemark(entry.remark || "");
    setEditError(null);
  };

  const handleSaveEdit = async (e: FormEvent) => {
    e.preventDefault();
    if (!editTarget) return;
    setSaving(true);
    setEditError(null);
    try {
      await api.updateLedgerEntry(editTarget.id, {
        need_fix: editNeedFix,
        planned_due_date: editPlannedDue.trim(),
        is_fixed: editIsFixed,
        actual_fix_date: editActualDate.trim(),
        remark: editRemark.trim(),
      });
      setEditTarget(null);
      flashNotice(`已更新台账记录「${editTarget.project_name} · ${editTarget.item_id}」`);
      await loadLedger();
    } catch (err) {
      setEditError(err instanceof Error ? err.message : "保存台账失败");
    } finally {
      setSaving(false);
    }
  };

  const handleQuickMarkFixed = async (entry: LedgerEntry) => {
    const today = data?.today || new Date().toISOString().slice(0, 10);
    setSaving(true);
    setError(null);
    try {
      await api.updateLedgerEntry(entry.id, {
        is_fixed: "是",
        actual_fix_date: entry.actual_fix_date || today,
      });
      flashNotice(`已标记「${entry.project_name} · ${entry.item_id}」为整改完成`);
      await loadLedger();
    } catch (err) {
      setError(err instanceof Error ? err.message : "标记完成失败");
    } finally {
      setSaving(false);
    }
  };

  const items = data?.items ?? [];
  const summary = data?.summary ?? { total: 0, p0: 0, p1: 0, p2_p3: 0, fixed: 0, unfixed: 0, overdue: 0 };
  const opts = data?.filter_options ?? { batches: [], projects: [], dimensions: [], items: [] };
  const today = data?.today || new Date().toISOString().slice(0, 10);

  const totalCount = data?.total ?? summary.total;
  const totalPages = data?.total_pages ?? (pageSize <= 0 ? 1 : Math.max(1, Math.ceil(totalCount / pageSize)));
  const safePage = Math.min(data?.page ?? page, totalPages);
  const pagedItems = items;
  const pageOffset = pageSize <= 0 ? 0 : (safePage - 1) * pageSize;

  return (
    <div style={{ display: "grid", gap: 14 }}>
      {/* 顶部 6 张指标卡片 */}
      <div className="tiles">
        <div className="card kpi-static">
          <div className="tile-label">
            <span>台账记录总数</span>
            <span className="kpi-badge-static">统计</span>
          </div>
          <div className="tile-value">{summary.total}</div>
          <div className="tile-note">P0 +5工作日 · P1 +10工作日 · P2/P3 +15工作日</div>
        </div>
        <div
          className={`card kpi-clickable tone-critical ${level === "P0" ? "active" : ""}`}
          onClick={() => setLevel((v) => (v === "P0" ? "" : "P0"))}
        >
          <div className="tile-label">
            <span>P0 致命问题</span>
            <span className={`kpi-badge-filter ${level === "P0" ? "active" : ""}`}>{level === "P0" ? "已筛选" : "可筛选"}</span>
          </div>
          <div className="tile-value" style={{ color: summary.p0 > 0 ? "var(--critical)" : undefined }}>
            {summary.p0}
          </div>
          <div className="tile-note">整改时限：一周内（5 个工作日）</div>
        </div>
        <div
          className={`card kpi-clickable tone-warning ${level === "P1" ? "active" : ""}`}
          onClick={() => setLevel((v) => (v === "P1" ? "" : "P1"))}
        >
          <div className="tile-label">
            <span>P1 严重问题</span>
            <span className={`kpi-badge-filter ${level === "P1" ? "active" : ""}`}>{level === "P1" ? "已筛选" : "可筛选"}</span>
          </div>
          <div className="tile-value" style={{ color: summary.p1 > 0 ? "var(--serious)" : undefined }}>
            {summary.p1}
          </div>
          <div className="tile-note">整改时限：两周内（10 个工作日）</div>
        </div>
        <div
          className={`card kpi-clickable ${level === "P2_P3" ? "active" : ""}`}
          onClick={() => setLevel((v) => (v === "P2_P3" ? "" : "P2_P3"))}
        >
          <div className="tile-label">
            <span>P2 / P3 问题</span>
            <span className={`kpi-badge-filter ${level === "P2_P3" ? "active" : ""}`}>
              {level === "P2_P3" ? "已筛选" : "可筛选"}
            </span>
          </div>
          <div className="tile-value">{summary.p2_p3}</div>
          <div className="tile-note">整改时限：三周内（15 个工作日）</div>
        </div>
        <div
          className={`card kpi-clickable tone-critical ${overdueOnly ? "active" : ""}`}
          onClick={() => setOverdueOnly((v) => !v)}
        >
          <div className="tile-label">
            <span>已逾期未整改</span>
            <span className={`kpi-badge-filter ${overdueOnly ? "active" : ""}`}>{overdueOnly ? "已筛选" : "可筛选"}</span>
          </div>
          <div className="tile-value" style={{ color: summary.overdue > 0 ? "var(--critical)" : undefined }}>
            {summary.overdue}
          </div>
          <div className="tile-note">待整改共 {summary.unfixed} 项 · 点击仅看逾期</div>
        </div>
        <div
          className={`card kpi-clickable ${isFixed === "是" ? "active" : ""}`}
          onClick={() => setIsFixed((v) => (v === "是" ? "" : "是"))}
        >
          <div className="tile-label">
            <span>已完成整改</span>
            <span className={`kpi-badge-filter ${isFixed === "是" ? "active" : ""}`}>
              {isFixed === "是" ? "已筛选" : "可筛选"}
            </span>
          </div>
          <div className="tile-value" style={{ color: summary.fixed > 0 ? "var(--good)" : undefined }}>
            {summary.fixed}
          </div>
          <div className="tile-note">跨批次同问题自动继承历史填报状态</div>
        </div>
      </div>

      {error && (
        <div className="card" style={{ borderColor: "var(--critical)", color: "var(--critical)" }}>
          {error}
        </div>
      )}

      {/* 主表卡片 */}
      <div className="card">
        <div className="card-title" style={{ flexWrap: "wrap" }}>
          <span style={{ display: "inline-flex", alignItems: "center", gap: 6 }}>
            <ClipboardList size={15} /> 代码检查记录台账（共 {totalCount} 条）
          </span>
          <div style={{ display: "flex", gap: 6, flexWrap: "wrap", alignItems: "center" }}>
            {isAdmin && selectedIds.size > 0 && (
              <button
                type="button"
                className="btn"
                style={{ padding: "4px 10px", fontSize: 12, color: "var(--critical)", borderColor: "var(--critical)" }}
                disabled={deleting}
                onClick={() => setDeleteTarget({ mode: "batch", ids: [...selectedIds] })}
                title="删除所选台账记录（删除后后续同步不会再次拉回）"
              >
                <Trash2 size={13} /> 批量删除 ({selectedIds.size})
              </button>
            )}
            {isAdmin && (
              <button
                type="button"
                className="btn"
                style={{ padding: "4px 10px", fontSize: 12 }}
                disabled={syncing || loading}
                onClick={() => void handleSync()}
                title="强制从全部批次报告重新扫描同步台账（保留已有人工填报）"
              >
                <RefreshCw size={13} /> {syncing ? "同步中…" : "同步全部批次"}
              </button>
            )}
            {isAdmin && (
              <button
                type="button"
                className="btn"
                style={{ padding: "4px 10px", fontSize: 12 }}
                disabled={opts.batches.length === 0}
                onClick={openImportModal}
                title="按选定批次上传修改后的 Excel (.xlsx) 或 CSV 批量更新整改状态与备注"
              >
                <Upload size={13} /> 按批次导入修改
              </button>
            )}
            <button
              type="button"
              className="btn btn-primary"
              style={{ padding: "4px 10px", fontSize: 12 }}
              disabled={exporting || totalCount === 0}
              onClick={() => void handleExport("xlsx")}
              title="按当前筛选结果导出标准 Excel (.xlsx) 台账"
            >
              <FileSpreadsheet size={13} /> 导出 Excel (.xlsx)
            </button>
            <button
              type="button"
              className="btn"
              style={{ padding: "4px 10px", fontSize: 12 }}
              disabled={exporting || totalCount === 0}
              onClick={() => void handleExport("csv")}
            >
              <Download size={13} /> 导出 CSV
            </button>
            <button
              type="button"
              className="btn"
              style={{ padding: "4px 10px", fontSize: 12 }}
              disabled={loading}
              onClick={() => void loadLedger()}
            >
              <RefreshCw size={13} /> 刷新
            </button>
          </div>
        </div>

        {notice && (
          <div style={{ display: "inline-flex", alignItems: "center", gap: 6, fontSize: 12.5, color: "var(--good)", marginBottom: 10 }}>
            <Check size={14} /> {notice}
          </div>
        )}

        {/* 筛选条第 1 行：批次、等级、项目、质量八性、检查项、问题明细 */}
        <div className="filters" style={{ marginBottom: 8 }}>
          <select value={batch} onChange={(e) => setBatch(e.target.value)} style={{ maxWidth: 220 }}>
            <option value="">全部检查批次 ({opts.batches.length})</option>
            {opts.batches.map((b) => (
              <option key={b} value={b}>
                {b}
              </option>
            ))}
          </select>

          <select value={level} onChange={(e) => setLevel(e.target.value)}>
            <option value="">全部等级</option>
            <option value="P0">P0</option>
            <option value="P1">P1</option>
            <option value="P2_P3">P2/P3</option>
            <option value="P2">仅 P2</option>
            <option value="P3">仅 P3</option>
          </select>

          <input
            list="ledger-project-list"
            placeholder="项目名称 / 应用 / 项目ID"
            value={project}
            onChange={(e) => setProject(e.target.value)}
            style={{ width: 175 }}
          />
          <datalist id="ledger-project-list">
            {opts.projects.map((p) => (
              <option key={p.project_id} value={p.project_name} />
            ))}
          </datalist>

          <select value={dimension} onChange={(e) => setDimension(e.target.value)}>
            <option value="">全部质量八性</option>
            {opts.dimensions.map((d) => (
              <option key={d} value={d}>
                {d}
              </option>
            ))}
          </select>

          <input
            list="ledger-item-list"
            placeholder="检查项（如 6.1 / 注入）"
            value={itemFilter}
            onChange={(e) => setItemFilter(e.target.value)}
            style={{ width: 165 }}
          />
          <datalist id="ledger-item-list">
            {opts.items.map((it) => (
              <option key={it.item_id} value={it.item_id}>
                {it.item_id} {it.item_name}
              </option>
            ))}
          </datalist>

          <input
            placeholder="模糊查询台账ID / 问题标题 / 证据 / 影响 / 应用 / 代码地址 / 项目经理…"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            style={{ minWidth: 220, flex: "1 1 220px", maxWidth: 340 }}
          />
        </div>

        {/* 筛选条第 2 行：整改计划时间、是否整改完成、实际完成时间、逾期筛选 */}
        <div className="filters">
          <label style={{ display: "inline-flex", alignItems: "center", gap: 4, fontSize: 12 }}>
            <span className="muted">计划完成</span>
            <input type="date" value={plannedFrom} onChange={(e) => setPlannedFrom(e.target.value)} style={{ width: 132 }} />
            <span className="muted">至</span>
            <input type="date" value={plannedTo} onChange={(e) => setPlannedTo(e.target.value)} style={{ width: 132 }} />
          </label>

          <select value={isFixed} onChange={(e) => setIsFixed(e.target.value)}>
            <option value="">是否整改完成（全部）</option>
            <option value="否">否（未完成）</option>
            <option value="是">是（已完成）</option>
          </select>

          <label style={{ display: "inline-flex", alignItems: "center", gap: 4, fontSize: 12 }}>
            <span className="muted">实际完成</span>
            <input type="date" value={actualFrom} onChange={(e) => setActualFrom(e.target.value)} style={{ width: 132 }} />
            <span className="muted">至</span>
            <input type="date" value={actualTo} onChange={(e) => setActualTo(e.target.value)} style={{ width: 132 }} />
          </label>

          <button
            type="button"
            className={`weekday-btn ${overdueOnly ? "active" : ""}`}
            onClick={() => setOverdueOnly((v) => !v)}
          >
            <AlertTriangle size={12} style={{ marginRight: 4, verticalAlign: "-2px" }} />
            仅看已逾期
          </button>

          {hasFilters && (
            <button type="button" className="btn" style={{ padding: "4px 9px", fontSize: 12 }} onClick={resetFilters}>
              <RotateCcw size={12} /> 清空筛选
            </button>
          )}
        </div>

        {/* 16 列标准台账表（含应用、代码地址、分支） */}
        <div className="table-wrap">
          <table>
            <thead>
              <tr>
                {isAdmin && (
                  <th style={{ width: 34, textAlign: "center" }}>
                    <input
                      type="checkbox"
                      aria-label="全选当前页"
                      checked={pagedItems.length > 0 && pagedItems.every((it) => selectedIds.has(it.id))}
                      onChange={(e) => {
                        const checked = e.target.checked;
                        setSelectedIds((prev) => {
                          const next = new Set(prev);
                          for (const it of pagedItems) {
                            if (checked) next.add(it.id);
                            else next.delete(it.id);
                          }
                          return next;
                        });
                      }}
                    />
                  </th>
                )}
                <th className="num" style={{ width: 48 }}>序号</th>
                <th style={{ minWidth: 145 }}>检查批次号</th>
                <th style={{ minWidth: 78, textAlign: "center" }}>台账ID</th>
                <th style={{ minWidth: 155 }}>项目名称</th>
                <th style={{ minWidth: 120 }}>应用</th>
                <th style={{ minWidth: 200 }}>代码地址</th>
                <th style={{ minWidth: 90 }}>分支</th>
                <th style={{ minWidth: 80 }}>项目经理</th>
                <th style={{ minWidth: 90 }}>质量八性</th>
                <th style={{ minWidth: 130 }}>检查项</th>
                <th style={{ width: 72 }}>问题等级</th>
                <th style={{ minWidth: 200 }}>问题标题</th>
                <th style={{ minWidth: 240 }}>证据</th>
                <th style={{ minWidth: 210 }}>影响</th>
                <th style={{ width: 84 }}>是否需整改</th>
                <th style={{ minWidth: 122 }}>整改计划完成时间</th>
                <th style={{ width: 92 }}>是否整改完成</th>
                <th style={{ minWidth: 118 }}>整改实际完成时间</th>
                <th style={{ minWidth: 130 }}>备注</th>
                {isAdmin && <th className="sticky-action-col" style={{ width: 154 }}>操作</th>}
              </tr>
            </thead>
            <tbody>
              {pagedItems.map((it, idx) => {
                const isOverdue =
                  it.need_fix === "是" &&
                  it.is_fixed !== "是" &&
                  Boolean(it.planned_due_date) &&
                  it.planned_due_date < today;
                return (
                  <tr key={it.id} style={{ opacity: it.need_fix === "否" ? 0.65 : 1 }}>
                    {isAdmin && (
                      <td style={{ textAlign: "center" }}>
                        <input
                          type="checkbox"
                          aria-label={`选择台账 #${it.id}`}
                          checked={selectedIds.has(it.id)}
                          onChange={(e) => {
                            const checked = e.target.checked;
                            setSelectedIds((prev) => {
                              const next = new Set(prev);
                              if (checked) next.add(it.id);
                              else next.delete(it.id);
                              return next;
                            });
                          }}
                        />
                      </td>
                    )}
                    <td className="num">{pageOffset + idx + 1}</td>
                    <td>
                      <div style={{ fontSize: 12, fontWeight: 500 }}>{it.run_date}</div>
                      <div className="muted" style={{ fontSize: 11 }}>{it.run_id}</div>
                    </td>
                    <td style={{ fontFamily: "var(--mono, monospace)", fontVariantNumeric: "tabular-nums", fontSize: 12, whiteSpace: "nowrap", textAlign: "center" }} title={`台账ID：${it.id}`}>
                      {it.id}
                    </td>
                    <td>
                      <div
                        style={{ fontWeight: 600, cursor: onOpenReport ? "pointer" : undefined }}
                        title="点击查看该项目审查报告"
                        onClick={() => onOpenReport && onOpenReport(it.run_date, it.run_id, it.project_id)}
                      >
                        {it.project_name}
                      </div>
                      <div className="muted" style={{ fontSize: 11.5 }}>{it.department || "—"}</div>
                    </td>
                    <td style={{ fontWeight: 500 }}>
                      {it.app_name || <span className="muted">—</span>}
                    </td>
                    <td style={{ maxWidth: 230 }}>
                      {it.git_url ? (
                        <div
                          title={it.git_url}
                          style={{
                            fontSize: 12,
                            maxWidth: 215,
                            overflow: "hidden",
                            textOverflow: "ellipsis",
                            whiteSpace: "nowrap",
                          }}
                        >
                          {it.git_url}
                        </div>
                      ) : (
                        <span className="muted">—</span>
                      )}
                    </td>
                    <td>
                      {it.branch ? (
                        <span className="muted" style={{ display: "inline-flex", alignItems: "center", gap: 3, fontSize: 12 }}>
                          <GitBranch size={11} /> {it.branch}
                        </span>
                      ) : (
                        <span className="muted">—</span>
                      )}
                    </td>
                    <td>{it.owner || "—"}</td>
                    <td>{it.dimension || "—"}</td>
                    <td style={{ whiteSpace: "normal", maxWidth: 170 }}>
                      <span style={{ fontWeight: 600 }}>{it.item_id}</span>
                      {it.item_name && <span className="muted"> {it.item_name}</span>}
                    </td>
                    <td>
                      <span className="chip" style={{ borderColor: LEVEL_COLOR[it.level] || "var(--border)", color: LEVEL_COLOR[it.level] }}>
                        {it.level}
                      </span>
                    </td>
                    <td style={{ whiteSpace: "normal", maxWidth: 240, fontSize: 12.5, lineHeight: 1.45 }} title={it.title || it.detail}>
                      <div style={{ fontWeight: 500, wordBreak: "break-word" }}>{it.title || it.detail || "—"}</div>
                    </td>
                    <td style={{ whiteSpace: "normal", maxWidth: 280, fontSize: 12, lineHeight: 1.45 }} title={it.evidence_text || ""}>
                      {it.evidence_text ? (
                        <div style={{ wordBreak: "break-word" }}>
                          {it.evidence_text.length > 140 ? `${it.evidence_text.slice(0, 140)}…` : it.evidence_text}
                        </div>
                      ) : (
                        <span className="muted">—</span>
                      )}
                    </td>
                    <td style={{ whiteSpace: "normal", maxWidth: 240, fontSize: 12, lineHeight: 1.45 }} title={it.impact || ""}>
                      {it.impact ? (
                        <div style={{ wordBreak: "break-word" }}>
                          {it.impact.length > 120 ? `${it.impact.slice(0, 120)}…` : it.impact}
                        </div>
                      ) : (
                        <span className="muted">—</span>
                      )}
                    </td>
                    <td>
                      <span className="chip">
                        <span
                          className="chip-dot"
                          style={{ background: it.need_fix === "是" ? "var(--warning)" : "var(--neutral)" }}
                        />
                        {it.need_fix}
                      </span>
                    </td>
                    <td>
                      <div style={{ fontVariantNumeric: "tabular-nums", color: isOverdue ? "var(--critical)" : undefined, fontWeight: isOverdue ? 600 : 400 }}>
                        {it.planned_due_date || "—"}
                      </div>
                      {isOverdue && (
                        <div style={{ fontSize: 11, color: "var(--critical)", fontWeight: 600 }}>已逾期</div>
                      )}
                    </td>
                    <td>
                      <span className="chip">
                        <span
                          className="chip-dot"
                          style={{ background: it.is_fixed === "是" ? "var(--good)" : "var(--critical)" }}
                        />
                        {it.is_fixed}
                      </span>
                    </td>
                    <td style={{ fontVariantNumeric: "tabular-nums" }}>
                      {it.actual_fix_date || <span className="muted">—</span>}
                    </td>
                    <td style={{ whiteSpace: "normal", maxWidth: 180, fontSize: 12 }}>
                      {it.remark ? (
                        <span title={it.remark}>{it.remark.length > 50 ? `${it.remark.slice(0, 50)}…` : it.remark}</span>
                      ) : (
                        <span className="muted">—</span>
                      )}
                    </td>
                    {isAdmin && (
                      <td className="sticky-action-col">
                        <div style={{ display: "flex", gap: 5, alignItems: "center", flexWrap: "nowrap" }}>
                          <button
                            type="button"
                            className="btn"
                            style={{ padding: "3px 7px", fontSize: 12 }}
                            onClick={() => openEditModal(it)}
                          >
                            <Edit3 size={11} /> 填报
                          </button>
                          {it.is_fixed !== "是" && it.need_fix === "是" && (
                            <button
                              type="button"
                              className="btn"
                              style={{ padding: "3px 7px", fontSize: 12, color: "var(--good)" }}
                              disabled={saving}
                              title="一键标记整改完成（自动填入今日日期）"
                              onClick={() => void handleQuickMarkFixed(it)}
                            >
                              <CheckCircle2 size={12} />
                            </button>
                          )}
                          <button
                            type="button"
                            className="btn"
                            style={{ padding: "3px 7px", fontSize: 12, color: "var(--critical)" }}
                            disabled={deleting}
                            title="删除该条台账（删除后后续同步不会再次拉回）"
                            onClick={() => setDeleteTarget({ mode: "single", item: it })}
                          >
                            <Trash2 size={12} />
                          </button>
                        </div>
                      </td>
                    )}
                  </tr>
                );
              })}
              {pagedItems.length === 0 && (
                <tr>
                  <td colSpan={isAdmin ? 21 : 19} className="muted" style={{ textAlign: "center", padding: 28 }}>
                    {loading ? "正在加载台账记录…" : "暂无符合条件的台账记录"}
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>

        {/* 分页条 */}
        {totalCount > 0 && (
          <div className="pagination-bar">
            <span className="muted" style={{ fontSize: 12 }}>
              显示第 {pageOffset + 1}–{Math.min(totalCount, pageOffset + pagedItems.length)} 条，共 {totalCount} 条
            </span>
            <div style={{ display: "flex", gap: 8, alignItems: "center" }}>
              <select
                value={pageSize}
                onChange={(e) => setPageSize(Number(e.target.value))}
                style={{ fontSize: 12, padding: "3px 6px" }}
              >
                <option value={50}>50 条/页</option>
                <option value={100}>100 条/页</option>
                <option value={200}>200 条/页</option>
                <option value={0}>全部显示</option>
              </select>
              {pageSize > 0 && totalPages > 1 && (
                <>
                  <button
                    type="button"
                    className="btn"
                    style={{ padding: "3px 8px", fontSize: 12 }}
                    disabled={safePage <= 1}
                    onClick={() => setPage((p) => Math.max(1, p - 1))}
                  >
                    <ChevronLeft size={13} />
                  </button>
                  <span style={{ fontSize: 12 }}>
                    {safePage} / {totalPages}
                  </span>
                  <button
                    type="button"
                    className="btn"
                    style={{ padding: "3px 8px", fontSize: 12 }}
                    disabled={safePage >= totalPages}
                    onClick={() => setPage((p) => Math.min(totalPages, p + 1))}
                  >
                    <ChevronRight size={13} />
                  </button>
                </>
              )}
            </div>
          </div>
        )}
      </div>

      {/* 整改填报弹窗 */}
      {isAdmin && editTarget &&
        createPortal(
          <div
            className="modal-backdrop"
            role="dialog"
            aria-modal="true"
            aria-labelledby="ledger-edit-modal-title"
            onClick={() => !saving && setEditTarget(null)}
          >
            <div
              className="modal-dialog"
              style={{ width: "min(560px, 94vw)" }}
              onClick={(e) => e.stopPropagation()}
            >
              <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginBottom: 12 }}>
                <div id="ledger-edit-modal-title" style={{ fontSize: 16, fontWeight: 700 }}>
                  整改状态填报 · {editTarget.project_name}
                </div>
                <button
                  type="button"
                  className="confirm-close-btn"
                  disabled={saving}
                  onClick={() => setEditTarget(null)}
                >
                  <X size={16} />
                </button>
              </div>

              <div
                style={{
                  padding: "8px 10px",
                  borderRadius: 8,
                  background: "var(--bg-2)",
                  fontSize: 12.5,
                  marginBottom: 14,
                  lineHeight: 1.5,
                }}
              >
                <div>
                  <b>{editTarget.level}</b> · {editTarget.dimension} · {editTarget.item_id} {editTarget.item_name}
                </div>
                <div className="muted" style={{ fontSize: 11.5, marginTop: 3, wordBreak: "break-all" }}>
                  台账ID：{editTarget.id} · 应用：{editTarget.app_name || "—"} · 分支：{editTarget.branch || "—"}
                  {editTarget.git_url ? ` · 地址：${editTarget.git_url}` : ""}
                </div>
                <div style={{ marginTop: 6, wordBreak: "break-word" }}>
                  <b>问题标题：</b>{editTarget.title || editTarget.detail || "—"}
                </div>
                {editTarget.evidence_text && (
                  <div className="muted" style={{ marginTop: 3, wordBreak: "break-word" }}>
                    <b>证据：</b>{editTarget.evidence_text}
                  </div>
                )}
                {editTarget.impact && (
                  <div className="muted" style={{ marginTop: 3, wordBreak: "break-word" }}>
                    <b>影响：</b>{editTarget.impact}
                  </div>
                )}
              </div>

              <form onSubmit={(e) => void handleSaveEdit(e)} style={{ display: "grid", gap: 12 }}>
                <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: 12 }}>
                  <label style={{ display: "grid", gap: 4, fontSize: 13 }}>
                    <span style={{ fontWeight: 600 }}>是否需整改</span>
                    <select value={editNeedFix} onChange={(e) => setEditNeedFix(e.target.value)}>
                      <option value="是">是（需整改）</option>
                      <option value="否">否（不需整改 / 豁免）</option>
                    </select>
                  </label>
                  <label style={{ display: "grid", gap: 4, fontSize: 13 }}>
                    <span style={{ fontWeight: 600 }}>整改计划完成时间（可改）</span>
                    <input
                      type="date"
                      value={editPlannedDue}
                      onChange={(e) => setEditPlannedDue(e.target.value)}
                    />
                  </label>
                </div>

                <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: 12 }}>
                  <label style={{ display: "grid", gap: 4, fontSize: 13 }}>
                    <span style={{ fontWeight: 600 }}>是否整改完成</span>
                    <select
                      value={editIsFixed}
                      onChange={(e) => {
                        const v = e.target.value;
                        setEditIsFixed(v);
                        if (v === "是" && !editActualDate) {
                          setEditActualDate(today);
                        }
                      }}
                    >
                      <option value="否">否（未完成）</option>
                      <option value="是">是（已完成）</option>
                    </select>
                  </label>
                  <label style={{ display: "grid", gap: 4, fontSize: 13 }}>
                    <span style={{ fontWeight: 600 }}>整改实际完成时间</span>
                    <input
                      type="date"
                      value={editActualDate}
                      onChange={(e) => setEditActualDate(e.target.value)}
                    />
                  </label>
                </div>

                <label style={{ display: "grid", gap: 4, fontSize: 13 }}>
                  <span style={{ fontWeight: 600 }}>备注</span>
                  <textarea
                    rows={3}
                    value={editRemark}
                    onChange={(e) => setEditRemark(e.target.value)}
                    placeholder="填写整改方案、提交记录、延期或豁免说明…"
                    maxLength={500}
                  />
                </label>

                {editError && (
                  <div style={{ color: "var(--critical)", fontSize: 12.5 }}>{editError}</div>
                )}

                <div style={{ display: "flex", justifyContent: "flex-end", gap: 8 }}>
                  <button type="button" className="btn" disabled={saving} onClick={() => setEditTarget(null)}>
                    取消
                  </button>
                  <button type="submit" className="btn btn-primary" disabled={saving}>
                    <Save size={14} /> {saving ? "保存中…" : "保存填报"}
                  </button>
                </div>
              </form>
            </div>
          </div>,
          document.body
        )}

      {/* 按批次导入批量修改弹窗 */}
      {isAdmin && importOpen &&
        createPortal(
          <div
            className="modal-backdrop"
            role="dialog"
            aria-modal="true"
            aria-labelledby="ledger-import-modal-title"
            onClick={() => !importing && setImportOpen(false)}
          >
            <div
              className="modal-dialog"
              style={{ width: "min(560px, 94vw)" }}
              onClick={(e) => e.stopPropagation()}
            >
              <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginBottom: 12 }}>
                <div id="ledger-import-modal-title" style={{ fontSize: 16, fontWeight: 700, display: "inline-flex", alignItems: "center", gap: 6 }}>
                  <Upload size={16} /> 按批次导入批量修改台账
                </div>
                <button
                  type="button"
                  className="confirm-close-btn"
                  disabled={importing}
                  onClick={() => setImportOpen(false)}
                >
                  <X size={16} />
                </button>
              </div>

              <div
                style={{
                  padding: "9px 11px",
                  borderRadius: 8,
                  background: "var(--bg-2)",
                  fontSize: 12.5,
                  marginBottom: 14,
                  lineHeight: 1.55,
                }}
              >
                <div>
                  <b>推荐用法：</b>先选择目标检查批次并点击「导出 Excel (.xlsx)」或「导出 CSV」，在表格中批量修改以下 5 列后直接回传：
                </div>
                <div className="muted" style={{ marginTop: 3 }}>
                  可更新字段：<code>是否需整改</code>、<code>整改计划完成时间</code>、<code>是否整改完成</code>、<code>整改实际完成时间</code>、<code>备注</code>（其余列仅用于自动定位记录，不会被覆盖）。
                </div>
              </div>

              <form onSubmit={(e) => void handleImportSubmit(e)} style={{ display: "grid", gap: 12 }}>
                <label style={{ display: "grid", gap: 4, fontSize: 13 }}>
                  <span style={{ fontWeight: 600 }}>目标检查批次（必填）</span>
                  <select
                    value={importBatch}
                    onChange={(e) => setImportBatch(e.target.value)}
                    disabled={importing}
                    required
                  >
                    <option value="">请选择检查批次…</option>
                    {opts.batches.map((b) => (
                      <option key={b} value={b}>
                        {b}
                      </option>
                    ))}
                  </select>
                </label>

                <label style={{ display: "grid", gap: 4, fontSize: 13 }}>
                  <span style={{ fontWeight: 600 }}>选择台账文件（.xlsx / .csv）</span>
                  <input
                    type="file"
                    accept=".xlsx,.csv,application/vnd.openxmlformats-officedocument.spreadsheetml.sheet,text/csv"
                    disabled={importing}
                    onChange={(e) => {
                      const f = e.target.files?.[0] ?? null;
                      setImportFile(f);
                      setImportError(null);
                    }}
                  />
                  {importFile && (
                    <span className="muted" style={{ fontSize: 12 }}>
                      已选择：{importFile.name}（{(importFile.size / 1024).toFixed(1)} KB）
                    </span>
                  )}
                </label>

                {importError && (
                  <div style={{ color: "var(--critical)", fontSize: 12.5 }}>{importError}</div>
                )}

                {importResult && (
                  <div
                    style={{
                      padding: "10px 12px",
                      borderRadius: 8,
                      border: "1px solid var(--border)",
                      background: "var(--bg-2)",
                      fontSize: 12.5,
                      display: "grid",
                      gap: 6,
                    }}
                  >
                    <div style={{ fontWeight: 600, color: "var(--good)" }}>
                      导入完成：共读取 {importResult.total_rows} 行 · 成功更新 {importResult.updated} 条 · 无变更{" "}
                      {importResult.unchanged} 条 · 跳过/未匹配 {importResult.skipped} 条
                    </div>
                    {importResult.errors.length > 0 && (
                      <div style={{ maxHeight: 140, overflowY: "auto", fontSize: 12, color: "var(--critical)", display: "grid", gap: 2 }}>
                        {importResult.errors.map((er, idx) => (
                          <div key={idx}>
                            第 {er.row} 行：{er.reason}
                          </div>
                        ))}
                      </div>
                    )}
                  </div>
                )}

                <div style={{ display: "flex", justifyContent: "flex-end", gap: 8 }}>
                  <button type="button" className="btn" disabled={importing} onClick={() => setImportOpen(false)}>
                    {importResult ? "完成关闭" : "取消"}
                  </button>
                  <button type="submit" className="btn btn-primary" disabled={importing || !importBatch || !importFile}>
                    <Upload size={14} /> {importing ? "导入处理中…" : "开始批量导入"}
                  </button>
                </div>
              </form>
            </div>
          </div>,
          document.body
        )}

      <ConfirmDialog
        open={Boolean(deleteTarget)}
        tone="danger"
        title={
          deleteTarget?.mode === "batch"
            ? `确认批量删除 ${deleteTarget.ids.length} 条台账记录？`
            : "确认删除该条台账记录？"
        }
        description={
          deleteTarget?.mode === "batch"
            ? "删除后将记录墓碑标记，后续自动/手动同步批次时不会再次把这些已删条目拉回台账。"
            : `将删除「${deleteTarget?.item.app_name || deleteTarget?.item.project_name || ""} · ${deleteTarget?.item.level || ""} · ${deleteTarget?.item.title || ""}」。删除后后续同步不会再次拉回该条目。`
        }
        confirmLabel={deleting ? "删除中…" : "确认删除"}
        busy={deleting}
        onCancel={() => !deleting && setDeleteTarget(null)}
        onConfirm={() => {
          if (!deleteTarget) return;
          void (async () => {
            setDeleting(true);
            setError(null);
            try {
              if (deleteTarget.mode === "single") {
                await api.deleteLedgerEntry(deleteTarget.item.id);
                setSelectedIds((prev) => {
                  const next = new Set(prev);
                  next.delete(deleteTarget.item.id);
                  return next;
                });
                setNotice("已删除 1 条台账记录");
              } else {
                const res = await api.batchDeleteLedgerEntries(deleteTarget.ids);
                setSelectedIds(new Set());
                setNotice(`已批量删除 ${res.deleted} 条台账记录`);
              }
              setDeleteTarget(null);
              await loadLedger();
            } catch (err) {
              setError(err instanceof Error ? err.message : "删除台账记录失败");
            } finally {
              setDeleting(false);
            }
          })();
        }}
      />
    </div>
  );
}
