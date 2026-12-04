import { useEffect, useMemo, useState, type ReactNode } from "react";
import { createPortal } from "react-dom";
import { CalendarClock, Check, Copy, Edit3, Play, Plus, RefreshCw, Save, Stethoscope, Trash2, X } from "lucide-react";
import { api } from "../api";
import { ConfirmDialog } from "../components/ConfirmDialog";
import type { AuthUser, CatalogProject, DoctorReport, SchedulePlan, ScheduleResponse } from "../types";

interface Props {
  currentUser?: AuthUser | null;
  onScanStarted?: (taskId: string) => void;
}

const DOCTOR_COLOR: Record<string, string> = {
  ok: "var(--good)",
  warn: "var(--warning)",
  error: "var(--critical)",
};

const WEEKDAY_LABELS: [number, string][] = [
  [1, "周一"],
  [2, "周二"],
  [3, "周三"],
  [4, "周四"],
  [5, "周五"],
  [6, "周六"],
  [7, "周日"],
];

const WEEKDAY_MAP: Record<number, string> = Object.fromEntries(WEEKDAY_LABELS);

type PlanScopeMode = "all" | "departments" | "selected";

interface PlanDraft {
  id?: string;
  name: string;
  enabled: boolean;
  time: string;
  weekdays: number[];
  fast: boolean;
  resume: boolean;
  force_full: boolean;
  scope: PlanScopeMode;
  departments: string[];
  only: string[];
}

function formatWeekdaysSummary(days: number[]): string {
  const uniq = [...new Set(days)].filter((d) => d >= 1 && d <= 7).sort((a, b) => a - b);
  if (uniq.length === 7) return "每天";
  if (uniq.length === 5 && uniq.every((d, i) => d === i + 1)) return "工作日（周一至周五）";
  if (uniq.length === 2 && uniq[0] === 6 && uniq[1] === 7) return "周末（周六、周日）";
  if (uniq.length === 0) return "未选择星期";
  return uniq.map((d) => WEEKDAY_MAP[d] || `周${d}`).join("、");
}

interface SavePlanPayload {
  id?: string;
  name: string;
  enabled: boolean;
  time: string;
  weekdays: number[];
  fast: boolean;
  resume: boolean;
  force_full: boolean;
  departments: string[];
  only: string[];
}

function toSavePlanPayload(plan: SchedulePlan): SavePlanPayload {
  return {
    id: plan.id,
    name: plan.name,
    enabled: plan.enabled,
    time: plan.time,
    weekdays: plan.weekdays,
    fast: plan.fast,
    resume: plan.resume,
    force_full: plan.force_full,
    departments: plan.departments || [],
    only: plan.only || [],
  };
}

export function ConfigPage({ currentUser, onScanStarted }: Props) {
  const isAdmin = !currentUser || currentUser.role === "superadmin" || currentUser.role === "admin";
  const [projects, setProjects] = useState<CatalogProject[]>([]);
  const [scanStatuses, setScanStatuses] = useState<string[]>(["在研"]);
  const [selectedIds, setSelectedIds] = useState<string[]>([]);
  const [deptFilter, setDeptFilter] = useState("");
  const [query, setQuery] = useState("");
  const [fast, setFast] = useState(false);
  const [forceFull, setForceFull] = useState(false);
  const [resume, setResume] = useState(false);
  const [dryRun, setDryRun] = useState(true);
  const [summaryOnly, setSummaryOnly] = useState(false);
  const [snapshotAt, setSnapshotAt] = useState("");
  const [submitting, setSubmitting] = useState(false);

  // 多条定时扫描计划 + 工作时间自动停止
  const [schedMeta, setSchedMeta] = useState<ScheduleResponse | null>(null);
  const [plans, setPlans] = useState<SchedulePlan[]>([]);
  const [autoStopEnabled, setAutoStopEnabled] = useState(true);
  const [autoStopTime, setAutoStopTime] = useState("08:30");
  const [autoStopDays, setAutoStopDays] = useState<number[]>([1, 2, 3, 4, 5]);
  const [savingSched, setSavingSched] = useState(false);
  const [schedNotice, setSchedNotice] = useState<string | null>(null);

  // 计划新增 / 编辑弹窗
  const [planModalOpen, setPlanModalOpen] = useState(false);
  const [editingPlanId, setEditingPlanId] = useState<string | null>(null);
  const [draft, setDraft] = useState<PlanDraft>({
    name: "",
    enabled: true,
    time: "21:30",
    weekdays: [1],
    fast: true,
    resume: true,
    force_full: false,
    scope: "all",
    departments: [],
    only: [],
  });
  const [draftDeptFilter, setDraftDeptFilter] = useState("");
  const [draftQuery, setDraftQuery] = useState("");
  const [draftError, setDraftError] = useState<string | null>(null);

  // 删除计划确认弹窗
  const [deleteTarget, setDeleteTarget] = useState<SchedulePlan | null>(null);
  const [deleteError, setDeleteError] = useState<string | null>(null);

  // 环境自检
  const [doctor, setDoctor] = useState<DoctorReport | null>(null);
  const [checkingDoctor, setCheckingDoctor] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const applyScheduleState = (res: ScheduleResponse) => {
    setSchedMeta(res);
    if (Array.isArray(res.plans)) {
      setPlans(res.plans);
    } else if (res.schedule) {
      setPlans([res.schedule]);
    } else {
      setPlans([]);
    }
    if (res.auto_stop) {
      setAutoStopEnabled(Boolean(res.auto_stop.enabled));
      setAutoStopTime(res.auto_stop.time || "08:30");
      setAutoStopDays(res.auto_stop.weekdays?.length ? res.auto_stop.weekdays : [1, 2, 3, 4, 5]);
    }
  };

  const toggleAutoStopDay = (day: number) => {
    setAutoStopDays((prev) =>
      prev.includes(day) ? prev.filter((d) => d !== day) : [...prev, day].sort((a, b) => a - b)
    );
  };

  const handleSaveAutoStop = async () => {
    setSavingSched(true);
    setError(null);
    try {
      const res = await api.saveSchedule({
        auto_stop: {
          enabled: autoStopEnabled,
          time: autoStopTime || "08:30",
          weekdays: autoStopDays.length > 0 ? autoStopDays : [1, 2, 3, 4, 5],
        },
      });
      applyScheduleState(res);
      flashNotice(
        autoStopEnabled
          ? `已保存自动停止策略：${formatWeekdaysSummary(autoStopDays)} ${autoStopTime || "08:30"} 自动终止未完成扫描`
          : "已停用工作时间自动停止策略"
      );
    } catch (err) {
      setError(err instanceof Error ? err.message : "保存自动停止策略失败");
    } finally {
      setSavingSched(false);
    }
  };

  const flashNotice = (msg: string) => {
    setSchedNotice(msg);
    setTimeout(() => {
      setSchedNotice((cur) => (cur === msg ? null : cur));
    }, 2600);
  };

  const loadAll = async () => {
    setError(null);
    try {
      const pRes = await api.projects();
      setProjects(pRes.projects);
      if (pRes.scan_statuses && pRes.scan_statuses.length > 0) {
        setScanStatuses(pRes.scan_statuses);
      }
      if (isAdmin) {
        const scRes = await api.schedule();
        applyScheduleState(scRes);
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : "加载项目清单失败");
    }
  };

  useEffect(() => {
    void loadAll();
  }, []);

  const departments = useMemo(() => {
    const s = new Set<string>();
    for (const p of projects) s.add((p.department || "").trim() || "未分组");
    return [...s].sort((a, b) => a.localeCompare(b, "zh-CN"));
  }, [projects]);

  const scannableProjects = useMemo(
    () => projects.filter((p) => scanStatuses.includes((p.status || "").trim())),
    [projects, scanStatuses]
  );

  const scannableDeptCounts = useMemo(() => {
    const map: Record<string, number> = {};
    for (const p of scannableProjects) {
      const dept = (p.department || "").trim() || "未分组";
      map[dept] = (map[dept] || 0) + 1;
    }
    return map;
  }, [scannableProjects]);

  const projectNameMap = useMemo(() => {
    const map: Record<string, string> = {};
    for (const p of projects) {
      map[p.project_id] = p.project_name || p.project_id;
    }
    return map;
  }, [projects]);

  const filteredProjects = useMemo(() => {
    const q = query.trim().toLowerCase();
    return projects.filter((p) => {
      const dept = (p.department || "").trim() || "未分组";
      if (deptFilter && dept !== deptFilter) return false;
      if (
        q &&
        !`${p.project_id} ${p.project_name} ${dept} ${p.owner || ""} ${p.branch || ""} ${p.tech_stack || ""}`
          .toLowerCase()
          .includes(q)
      ) {
        return false;
      }
      return true;
    });
  }, [projects, deptFilter, query]);

  const draftFilteredProjects = useMemo(() => {
    const q = draftQuery.trim().toLowerCase();
    return scannableProjects.filter((p) => {
      const dept = (p.department || "").trim() || "未分组";
      if (draftDeptFilter && dept !== draftDeptFilter) return false;
      if (
        q &&
        !`${p.project_id} ${p.project_name} ${dept} ${p.owner || ""} ${p.branch || ""}`
          .toLowerCase()
          .includes(q)
      ) {
        return false;
      }
      return true;
    });
  }, [scannableProjects, draftDeptFilter, draftQuery]);

  const toggleId = (pid: string) => {
    setSelectedIds((prev) => (prev.includes(pid) ? prev.filter((x) => x !== pid) : [...prev, pid]));
  };

  const toggleSelectFiltered = () => {
    const eligible = filteredProjects
      .filter((p) => scanStatuses.includes((p.status || "").trim()))
      .map((p) => p.project_id);
    const allSelected = eligible.length > 0 && eligible.every((id) => selectedIds.includes(id));
    if (allSelected) {
      setSelectedIds((prev) => prev.filter((id) => !eligible.includes(id)));
    } else {
      setSelectedIds((prev) => [...new Set([...prev, ...eligible])]);
    }
  };

  const persistPlans = async (nextPlans: SavePlanPayload[], notice: string) => {
    setSavingSched(true);
    setError(null);
    try {
      const res = await api.saveSchedule({ plans: nextPlans });
      applyScheduleState(res);
      flashNotice(notice);
      return true;
    } catch (err) {
      const msg = err instanceof Error ? err.message : "保存定时扫描计划失败";
      setError(msg);
      throw new Error(msg);
    } finally {
      setSavingSched(false);
    }
  };

  const openCreatePlanModal = (presetOnly?: string[]) => {
    const usedSingleDays = new Set(
      plans.filter((p) => (p.weekdays || []).length === 1).map((p) => p.weekdays[0])
    );
    const nextSuggestedDay = [1, 2, 3, 4, 5, 6, 7].find((d) => !usedSingleDays.has(d)) ?? 1;
    const hasPreset = Boolean(presetOnly && presetOnly.length > 0);
    setEditingPlanId(null);
    setDraft({
      name: hasPreset
        ? `${WEEKDAY_MAP[nextSuggestedDay]} · 已选 ${presetOnly!.length} 个项目`
        : `${WEEKDAY_MAP[nextSuggestedDay]}定时扫描`,
      enabled: true,
      time: "21:30",
      weekdays: [nextSuggestedDay],
      fast: true,
      resume: true,
      force_full: false,
      scope: hasPreset ? "selected" : "departments",
      departments: [],
      only: hasPreset ? [...presetOnly!] : [],
    });
    setDraftDeptFilter("");
    setDraftQuery("");
    setDraftError(null);
    setPlanModalOpen(true);
  };

  const openEditPlanModal = (plan: SchedulePlan) => {
    const depts = plan.departments || [];
    const only = plan.only || [];
    const scope: PlanScopeMode =
      only.length > 0 ? "selected" : depts.length > 0 ? "departments" : "all";
    setEditingPlanId(plan.id);
    setDraft({
      id: plan.id,
      name: plan.name || "定时计划",
      enabled: Boolean(plan.enabled),
      time: plan.time || "21:30",
      weekdays: plan.weekdays?.length ? [...plan.weekdays] : [1, 2, 3, 4, 5, 6, 7],
      fast: Boolean(plan.fast),
      resume: Boolean(plan.resume),
      force_full: Boolean(plan.force_full),
      scope,
      departments: [...depts],
      only: [...only],
    });
    setDraftDeptFilter("");
    setDraftQuery("");
    setDraftError(null);
    setPlanModalOpen(true);
  };

  const openClonePlanModal = (plan: SchedulePlan) => {
    const depts = plan.departments || [];
    const only = plan.only || [];
    const scope: PlanScopeMode =
      only.length > 0 ? "selected" : depts.length > 0 ? "departments" : "all";
    // 单日计划复制时自动顺延至下一天（如周一 -> 周二），方便连续配置一周计划
    let clonedDays = plan.weekdays?.length ? [...plan.weekdays] : [1];
    let clonedName = `${plan.name || "定时计划"} (副本)`;
    if (clonedDays.length === 1) {
      const nextDay = (clonedDays[0] % 7) + 1;
      clonedDays = [nextDay];
      const oldLabel = WEEKDAY_MAP[plan.weekdays[0]];
      const newLabel = WEEKDAY_MAP[nextDay];
      if (oldLabel && plan.name.includes(oldLabel)) {
        clonedName = plan.name.replace(oldLabel, newLabel);
      } else {
        clonedName = `${newLabel} · ${plan.name || "定时扫描"}`;
      }
    }
    setEditingPlanId(null);
    setDraft({
      name: clonedName,
      enabled: Boolean(plan.enabled),
      time: plan.time || "21:30",
      weekdays: clonedDays,
      fast: Boolean(plan.fast),
      resume: Boolean(plan.resume),
      force_full: Boolean(plan.force_full),
      scope,
      departments: [...depts],
      only: [...only],
    });
    setDraftDeptFilter("");
    setDraftQuery("");
    setDraftError(null);
    setPlanModalOpen(true);
  };

  const toggleDraftDay = (day: number) => {
    setDraft((prev) => ({
      ...prev,
      weekdays: prev.weekdays.includes(day)
        ? prev.weekdays.filter((d) => d !== day)
        : [...prev.weekdays, day].sort((a, b) => a - b),
    }));
  };

  const toggleDraftDept = (dept: string) => {
    setDraft((prev) => ({
      ...prev,
      departments: prev.departments.includes(dept)
        ? prev.departments.filter((d) => d !== dept)
        : [...prev.departments, dept],
    }));
  };

  const toggleDraftProject = (pid: string) => {
    setDraft((prev) => ({
      ...prev,
      only: prev.only.includes(pid) ? prev.only.filter((x) => x !== pid) : [...prev.only, pid],
    }));
  };

  const toggleDraftFilteredProjects = () => {
    const visibleIds = draftFilteredProjects.map((p) => p.project_id);
    const allChecked = visibleIds.length > 0 && visibleIds.every((id) => draft.only.includes(id));
    setDraft((prev) => ({
      ...prev,
      only: allChecked
        ? prev.only.filter((id) => !visibleIds.includes(id))
        : [...new Set([...prev.only, ...visibleIds])],
    }));
  };

  const handleTogglePlanEnabled = async (plan: SchedulePlan, enabled: boolean) => {
    const nextPlans = plans.map((p) =>
      p.id === plan.id ? toSavePlanPayload({ ...p, enabled }) : toSavePlanPayload(p)
    );
    try {
      await persistPlans(nextPlans, enabled ? `已启用「${plan.name}」` : `已停用「${plan.name}」`);
    } catch {
      // error already shown in top banner
    }
  };

  const handleSaveDraftPlan = async () => {
    setDraftError(null);
    const name = draft.name.trim();
    if (!name) {
      setDraftError("请填写计划名称（例如：周一 · 人工智能部）");
      return;
    }
    if (draft.enabled && draft.weekdays.length === 0) {
      setDraftError("启用计划时请至少选择一个星期");
      return;
    }
    if (draft.scope === "departments" && draft.departments.length === 0) {
      setDraftError("请至少选择一个要扫描的板块");
      return;
    }
    if (draft.scope === "selected" && draft.only.length === 0) {
      setDraftError("请至少勾选一个要扫描的项目");
      return;
    }
    const newItem = {
      id: editingPlanId || undefined,
      name,
      enabled: draft.enabled,
      time: draft.time || "21:30",
      weekdays: draft.weekdays.length > 0 ? draft.weekdays : [1, 2, 3, 4, 5, 6, 7],
      fast: draft.fast,
      resume: draft.resume,
      force_full: draft.force_full,
      departments: draft.scope === "departments" ? draft.departments : [],
      only: draft.scope === "selected" ? draft.only : [],
    };
    const nextPlans = editingPlanId
      ? plans.map((p) => (p.id === editingPlanId ? newItem : toSavePlanPayload(p)))
      : [...plans.map(toSavePlanPayload), newItem];
    try {
      await persistPlans(nextPlans, editingPlanId ? `已更新计划「${name}」` : `已新增计划「${name}」`);
      setPlanModalOpen(false);
    } catch (err) {
      setDraftError(err instanceof Error ? err.message : "保存定时计划失败");
    }
  };

  const handleConfirmDeletePlan = async () => {
    if (!deleteTarget) return;
    setDeleteError(null);
    const targetName = deleteTarget.name;
    const nextPlans = plans.filter((p) => p.id !== deleteTarget.id).map(toSavePlanPayload);
    try {
      await persistPlans(nextPlans, `已删除计划「${targetName}」`);
      setDeleteTarget(null);
    } catch (err) {
      setDeleteError(err instanceof Error ? err.message : "删除计划失败");
    }
  };

  const handleStart = async () => {
    setSubmitting(true);
    setError(null);
    try {
      const res = await api.startScan({
        only: selectedIds.length > 0 ? selectedIds : undefined,
        fast,
        force_full: summaryOnly ? false : forceFull,
        resume: summaryOnly ? false : resume,
        dry_run: summaryOnly ? false : dryRun,
        summary_only: summaryOnly,
        snapshot_at: snapshotAt.trim() || undefined,
      });
      if (onScanStarted) onScanStarted(res.task_id);
    } catch (err) {
      setError(err instanceof Error ? err.message : "触发扫描失败");
    } finally {
      setSubmitting(false);
    }
  };

  const handleDoctor = async () => {
    setCheckingDoctor(true);
    setError(null);
    try {
      const res = await api.doctor();
      setDoctor(res);
    } catch (err) {
      setError(err instanceof Error ? err.message : "环境自检失败");
    } finally {
      setCheckingDoctor(false);
    }
  };

  const enabledPlanCount = plans.filter((p) => p.enabled).length;

  const renderPlanScope = (plan: SchedulePlan) => {
    const depts = plan.departments || [];
    const only = plan.only || [];
    if (depts.length === 0 && only.length === 0) {
      return (
        <span className="chip">
          全部在研项目（{scannableProjects.length}）
        </span>
      );
    }
    const parts: ReactNode[] = [];
    if (depts.length > 0) {
      const cnt = depts.reduce((sum, d) => sum + (scannableDeptCounts[d] || 0), 0);
      parts.push(
        <span
          key="depts"
          className="chip"
          title={`按板块动态匹配在研项目：${depts.join("、")}`}
          style={{ borderColor: "var(--accent)", color: "var(--accent)" }}
        >
          板块：{depts.slice(0, 2).join("、")}
          {depts.length > 2 ? ` 等${depts.length}个` : ""}（{cnt}项）
        </span>
      );
    }
    if (only.length > 0) {
      const preview = only
        .slice(0, 3)
        .map((id) => projectNameMap[id] || id)
        .join("、");
      parts.push(
        <span
          key="only"
          className="chip"
          title={only.map((id) => `${projectNameMap[id] || id} (${id})`).join("\n")}
        >
          指定 {only.length} 个项目（{preview}
          {only.length > 3 ? "…" : ""}）
        </span>
      );
    }
    return <div style={{ display: "flex", flexWrap: "wrap", gap: 4 }}>{parts}</div>;
  };

  return (
    <div style={{ display: "grid", gap: 14 }}>
      {error && (
        <div className="card" style={{ borderColor: "var(--critical)", color: "var(--critical)" }}>
          {error}
        </div>
      )}

      {/* 1. 多条定时扫描计划（仅管理员 / 超管可见） */}
      {isAdmin && (
        <div className="card">
          <div className="card-title" style={{ flexWrap: "wrap", gap: 10 }}>
            <span style={{ display: "inline-flex", alignItems: "center", gap: 6 }}>
              <CalendarClock size={16} /> 定时扫描计划
              <span className="chip" style={{ fontSize: 11.5 }}>
                已启用 {enabledPlanCount} / 共 {plans.length} 条
              </span>
            </span>
            <div style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap", marginLeft: "auto" }}>
              <span className="sub" style={{ fontSize: 12 }}>
                {schedMeta?.server_time ? `服务器时间：${schedMeta.server_time}` : ""}
                {schedMeta?.next_run_at
                  ? ` · 下次执行：${schedMeta.next_run_at}${schedMeta.next_plan_name ? `（${schedMeta.next_plan_name}）` : ""}`
                  : " · 暂无已启用计划"}
              </span>
              {selectedIds.length > 0 && (
                <button
                  type="button"
                  className="btn"
                  onClick={() => openCreatePlanModal(selectedIds)}
                  title="将下方清单中当前勾选的项目直接创建为一条定时扫描计划"
                >
                  <Plus size={14} /> 下方已选 ({selectedIds.length}) 建为计划
                </button>
              )}
              <button
                type="button"
                className="btn btn-primary"
                onClick={() => openCreatePlanModal()}
                disabled={savingSched}
              >
                <Plus size={14} /> 新增定时计划
              </button>
            </div>
          </div>

          {schedNotice && (
            <div
              style={{
                display: "inline-flex",
                alignItems: "center",
                gap: 6,
                fontSize: 12.5,
                color: "var(--good)",
                marginBottom: 10,
              }}
            >
              <Check size={14} /> {schedNotice}
            </div>
          )}

          {plans.length === 0 ? (
            <div
              style={{
                padding: "24px 16px",
                textAlign: "center",
                border: "1px dashed var(--border)",
                borderRadius: 10,
                background: "var(--bg-2)",
                marginBottom: 10,
              }}
            >
              <div style={{ fontWeight: 600, marginBottom: 6 }}>暂无定时扫描计划</div>
              <div className="muted" style={{ fontSize: 12.5, marginBottom: 12 }}>
                可按星期拆分多条计划（例如：周一扫人工智能部、周二扫工薪研发部、周三扫核心项目等）。
              </div>
              <button type="button" className="btn btn-primary" onClick={() => openCreatePlanModal()}>
                <Plus size={14} /> 新增第一条定时计划
              </button>
            </div>
          ) : (
            <div className="table-wrap" style={{ marginBottom: 10 }}>
              <table>
                <thead>
                  <tr>
                    <th style={{ width: 54 }}>启用</th>
                    <th style={{ minWidth: 160 }}>计划名称</th>
                    <th style={{ minWidth: 185 }}>执行时间与周期</th>
                    <th style={{ minWidth: 210 }}>扫描范围</th>
                    <th style={{ minWidth: 130 }}>扫描模式</th>
                    <th style={{ minWidth: 170 }}>执行状态</th>
                    <th style={{ width: 156, textAlign: "right" }}>操作</th>
                  </tr>
                </thead>
                <tbody>
                  {plans.map((plan) => (
                    <tr key={plan.id} style={{ opacity: plan.enabled ? 1 : 0.68 }}>
                      <td>
                        <input
                          type="checkbox"
                          checked={Boolean(plan.enabled)}
                          disabled={savingSched}
                          aria-label={`启用或停用计划 ${plan.name}`}
                          onChange={(e) => void handleTogglePlanEnabled(plan, e.target.checked)}
                        />
                      </td>
                      <td style={{ whiteSpace: "normal" }}>
                        <div style={{ fontWeight: 600 }}>{plan.name}</div>
                        <div className="muted" style={{ fontSize: 11.5 }}>
                          {plan.enabled && plan.next_run_at
                            ? `下次：${plan.next_run_at}`
                            : plan.enabled
                            ? "等待下次周期"
                            : "已停用"}
                        </div>
                      </td>
                      <td style={{ whiteSpace: "normal" }}>
                        <div style={{ display: "flex", alignItems: "center", gap: 6, flexWrap: "wrap" }}>
                          <span
                            className="chip"
                            style={{ fontWeight: 700, fontVariantNumeric: "tabular-nums" }}
                          >
                            {plan.time}
                          </span>
                          <span style={{ fontSize: 12.5 }}>{formatWeekdaysSummary(plan.weekdays || [])}</span>
                        </div>
                      </td>
                      <td style={{ whiteSpace: "normal" }}>{renderPlanScope(plan)}</td>
                      <td style={{ whiteSpace: "normal" }}>
                        <div style={{ display: "flex", flexWrap: "wrap", gap: 4 }}>
                          {plan.fast && <span className="chip">--fast</span>}
                          {plan.resume && <span className="chip">--resume</span>}
                          {plan.force_full && <span className="chip">--force-full</span>}
                          {!plan.fast && !plan.resume && !plan.force_full && (
                            <span className="muted" style={{ fontSize: 12 }}>标准模式</span>
                          )}
                        </div>
                      </td>
                      <td style={{ whiteSpace: "normal", fontSize: 12 }}>
                        {plan.last_triggered_at ? (
                          <div>
                            上次：{plan.last_triggered_at.replace("T", " ")}
                            {plan.last_task_id && (
                              <div className="muted" style={{ fontSize: 11 }}>
                                任务 {plan.last_task_id}
                              </div>
                            )}
                          </div>
                        ) : (
                          <span className="muted">尚未触发</span>
                        )}
                        {plan.last_error && (
                          <div style={{ color: "var(--warning)", fontSize: 11.5, marginTop: 2 }}>
                            提示：{plan.last_error}
                          </div>
                        )}
                      </td>
                      <td style={{ textAlign: "right", whiteSpace: "nowrap" }}>
                        <div style={{ display: "inline-flex", gap: 6 }}>
                          <button
                            type="button"
                            className="btn"
                            style={{ padding: "4px 8px", fontSize: 12 }}
                            onClick={() => openEditPlanModal(plan)}
                            disabled={savingSched}
                            title="编辑计划"
                          >
                            <Edit3 size={13} /> 编辑
                          </button>
                          <button
                            type="button"
                            className="btn"
                            style={{ padding: "4px 8px", fontSize: 12 }}
                            onClick={() => openClonePlanModal(plan)}
                            disabled={savingSched}
                            title="复制计划（单日计划将自动顺延至下一天）"
                          >
                            <Copy size={13} />
                          </button>
                          <button
                            type="button"
                            className="btn"
                            style={{ padding: "4px 8px", fontSize: 12, color: "var(--critical)" }}
                            onClick={() => {
                              setDeleteError(null);
                              setDeleteTarget(plan);
                            }}
                            disabled={savingSched}
                            title="删除计划"
                          >
                            <Trash2 size={13} />
                          </button>
                        </div>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}

          {/* 工作时间自动停止策略（默认工作日 08:30 自动终止未完成扫描并保留已完成报告） */}
          <div
            style={{
              marginTop: 12,
              marginBottom: 10,
              padding: "10px 12px",
              borderRadius: 10,
              border: "1px solid var(--border)",
              background: "var(--bg-2)",
              display: "grid",
              gap: 8,
            }}
          >
            <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", flexWrap: "wrap", gap: 8 }}>
              <label style={{ display: "inline-flex", alignItems: "center", gap: 6, fontWeight: 600, fontSize: 13 }}>
                <input
                  type="checkbox"
                  checked={autoStopEnabled}
                  onChange={(e) => setAutoStopEnabled(e.target.checked)}
                />
                工作时间自动停止检查（避免白天占用算力）
              </label>
              <span className="sub" style={{ fontSize: 12 }}>
                {schedMeta?.auto_stop?.enabled && schedMeta?.auto_stop?.next_stop_at
                  ? `下次自动停止：${schedMeta.auto_stop.next_stop_at}`
                  : "当前未启用自动停止"}
              </span>
            </div>
            <div style={{ display: "flex", alignItems: "center", gap: 10, flexWrap: "wrap" }}>
              <label style={{ display: "inline-flex", alignItems: "center", gap: 6, fontSize: 12.5 }}>
                截止时间
                <input
                  type="time"
                  value={autoStopTime}
                  onChange={(e) => setAutoStopTime(e.target.value)}
                  style={{ width: 112 }}
                />
              </label>
              <div className="weekday-group">
                {WEEKDAY_LABELS.map(([num, label]) => (
                  <button
                    key={num}
                    type="button"
                    className={`weekday-btn ${autoStopDays.includes(num) ? "active" : ""}`}
                    onClick={() => toggleAutoStopDay(num)}
                  >
                    {label}
                  </button>
                ))}
                <button
                  type="button"
                  className="weekday-btn"
                  onClick={() => setAutoStopDays([1, 2, 3, 4, 5])}
                >
                  工作日
                </button>
                <button
                  type="button"
                  className="weekday-btn"
                  onClick={() => setAutoStopDays([1, 2, 3, 4, 5, 6, 7])}
                >
                  每天
                </button>
              </div>
              <button
                type="button"
                className="btn btn-primary"
                style={{ marginLeft: "auto", padding: "5px 12px", fontSize: 12 }}
                disabled={savingSched}
                onClick={() => void handleSaveAutoStop()}
              >
                <Save size={13} /> 保存自动停止设置
              </button>
            </div>
            <div className="muted" style={{ fontSize: 12 }}>
              到达截止时间若仍有扫描未结束，系统将自动终止任务、保留已完成项目的审查报告；晚间定时扫描开启 <code>--resume</code> 时将自动跳过已完成项目并续扫剩余项目。
              {schedMeta?.auto_stop?.last_triggered_at && (
                <span>
                  {" "}
                  · 上次巡检：{schedMeta.auto_stop.last_triggered_at.replace("T", " ")}
                  {schedMeta.auto_stop.last_note ? `（${schedMeta.auto_stop.last_note}）` : ""}
                </span>
              )}
            </div>
          </div>

          <div className="muted" style={{ fontSize: 12 }}>
            配置持久化保存在 <code>output/state/schedule.json</code>，支持按星期、板块或指定项目保存多条独立计划（同一天有多条计划时建议错开执行时间）；需保持 <code>web</code> 容器常驻运行。
          </div>
        </div>
      )}

      {/* 定时计划新增 / 编辑弹窗 */}
      {planModalOpen &&
        createPortal(
          <div
            className="modal-backdrop"
            role="dialog"
            aria-modal="true"
            aria-labelledby="schedule-plan-modal-title"
            onClick={() => {
              if (!savingSched) setPlanModalOpen(false);
            }}
          >
            <div
              className="modal-dialog"
              style={{ width: "min(760px, 94vw)", maxHeight: "90vh", overflowY: "auto" }}
              onClick={(e) => e.stopPropagation()}
            >
              <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", marginBottom: 14 }}>
                <div id="schedule-plan-modal-title" style={{ fontSize: 16, fontWeight: 700, display: "flex", alignItems: "center", gap: 8 }}>
                  <CalendarClock size={18} />
                  {editingPlanId ? "编辑定时扫描计划" : "新增定时扫描计划"}
                </div>
                <button
                  type="button"
                  className="confirm-close-btn"
                  aria-label="关闭弹窗"
                  disabled={savingSched}
                  onClick={() => setPlanModalOpen(false)}
                >
                  <X size={16} />
                </button>
              </div>

              <div style={{ display: "grid", gap: 14 }}>
                {/* 名称与启用 */}
                <div style={{ display: "flex", gap: 12, alignItems: "center", flexWrap: "wrap" }}>
                  <label style={{ flex: 1, minWidth: 240, display: "grid", gap: 4, fontSize: 13 }}>
                    <span style={{ fontWeight: 600 }}>计划名称</span>
                    <input
                      value={draft.name}
                      onChange={(e) => setDraft((prev) => ({ ...prev, name: e.target.value }))}
                      placeholder="例如：周一 · 人工智能部扫描"
                      maxLength={60}
                    />
                  </label>
                  <label style={{ display: "inline-flex", alignItems: "center", gap: 6, fontWeight: 600, marginTop: 18 }}>
                    <input
                      type="checkbox"
                      checked={draft.enabled}
                      onChange={(e) => setDraft((prev) => ({ ...prev, enabled: e.target.checked }))}
                    />
                    保存后立即启用
                  </label>
                </div>

                {/* 执行时间与星期 */}
                <div style={{ display: "grid", gap: 8 }}>
                  <div style={{ fontSize: 13, fontWeight: 600 }}>执行时间与周期</div>
                  <div style={{ display: "flex", gap: 10, alignItems: "center", flexWrap: "wrap" }}>
                    <input
                      type="time"
                      value={draft.time}
                      onChange={(e) => setDraft((prev) => ({ ...prev, time: e.target.value }))}
                      style={{ width: 118 }}
                    />
                    <div className="weekday-group">
                      {WEEKDAY_LABELS.map(([num, label]) => (
                        <button
                          key={num}
                          type="button"
                          className={`weekday-btn ${draft.weekdays.includes(num) ? "active" : ""}`}
                          onClick={() => toggleDraftDay(num)}
                        >
                          {label}
                        </button>
                      ))}
                      <button
                        type="button"
                        className="weekday-btn"
                        onClick={() => setDraft((prev) => ({ ...prev, weekdays: [1, 2, 3, 4, 5, 6, 7] }))}
                      >
                        每天
                      </button>
                      <button
                        type="button"
                        className="weekday-btn"
                        onClick={() => setDraft((prev) => ({ ...prev, weekdays: [1, 2, 3, 4, 5] }))}
                      >
                        工作日
                      </button>
                    </div>
                  </div>
                </div>

                {/* 扫描参数 */}
                <div style={{ display: "grid", gap: 6 }}>
                  <div style={{ fontSize: 13, fontWeight: 600 }}>扫描参数</div>
                  <div style={{ display: "flex", gap: 14, flexWrap: "wrap", fontSize: 13 }}>
                    <label style={{ display: "inline-flex", alignItems: "center", gap: 6 }}>
                      <input
                        type="checkbox"
                        checked={draft.fast}
                        onChange={(e) => setDraft((prev) => ({ ...prev, fast: e.target.checked }))}
                      />
                      快速模式 (--fast)
                    </label>
                    <label style={{ display: "inline-flex", alignItems: "center", gap: 6 }}>
                      <input
                        type="checkbox"
                        checked={draft.resume}
                        onChange={(e) =>
                          setDraft((prev) => ({
                            ...prev,
                            resume: e.target.checked,
                            force_full: e.target.checked ? false : prev.force_full,
                          }))
                        }
                      />
                      跳过无变更 (--resume)
                    </label>
                    <label style={{ display: "inline-flex", alignItems: "center", gap: 6 }}>
                      <input
                        type="checkbox"
                        checked={draft.force_full}
                        onChange={(e) =>
                          setDraft((prev) => ({
                            ...prev,
                            force_full: e.target.checked,
                            resume: e.target.checked ? false : prev.resume,
                          }))
                        }
                      />
                      强制全量 (--force-full)
                    </label>
                  </div>
                </div>

                {/* 扫描范围 */}
                <div style={{ display: "grid", gap: 8 }}>
                  <div style={{ fontSize: 13, fontWeight: 600 }}>扫描内容范围</div>
                  <div className="weekday-group">
                    <button
                      type="button"
                      className={`weekday-btn ${draft.scope === "all" ? "active" : ""}`}
                      onClick={() => setDraft((prev) => ({ ...prev, scope: "all" }))}
                    >
                      全部在研项目 ({scannableProjects.length})
                    </button>
                    <button
                      type="button"
                      className={`weekday-btn ${draft.scope === "departments" ? "active" : ""}`}
                      onClick={() => setDraft((prev) => ({ ...prev, scope: "departments" }))}
                    >
                      按板块动态扫描 {draft.departments.length > 0 ? `(${draft.departments.length})` : ""}
                    </button>
                    <button
                      type="button"
                      className={`weekday-btn ${draft.scope === "selected" ? "active" : ""}`}
                      onClick={() => setDraft((prev) => ({ ...prev, scope: "selected" }))}
                    >
                      按指定项目扫描 {draft.only.length > 0 ? `(${draft.only.length})` : ""}
                    </button>
                  </div>

                  {draft.scope === "all" && (
                    <div className="muted" style={{ fontSize: 12.5, padding: "8px 10px", background: "var(--bg-2)", borderRadius: 8 }}>
                      执行时自动扫描清册中所有处于「{scanStatuses.join(" / ")}」状态的项目（当前共 {scannableProjects.length} 项）。
                    </div>
                  )}

                  {draft.scope === "departments" && (
                    <div style={{ padding: 10, borderRadius: 8, border: "1px solid var(--border)", background: "var(--bg-2)" }}>
                      <div style={{ display: "flex", flexWrap: "wrap", gap: 8, marginBottom: 8 }}>
                        {departments.map((d) => {
                          const cnt = scannableDeptCounts[d] || 0;
                          const checked = draft.departments.includes(d);
                          return (
                            <label
                              key={d}
                              className="chip"
                              style={{
                                cursor: "pointer",
                                borderColor: checked ? "var(--accent)" : undefined,
                                background: checked ? "color-mix(in srgb, var(--accent) 12%, transparent)" : undefined,
                                fontWeight: checked ? 600 : 400,
                              }}
                            >
                              <input
                                type="checkbox"
                                checked={checked}
                                onChange={() => toggleDraftDept(d)}
                              />
                              {d}（{cnt}项在研）
                            </label>
                          );
                        })}
                      </div>
                      <div className="muted" style={{ fontSize: 12 }}>
                        按板块动态解析：后续向所选板块新增的在研项目也会在下次定时扫描时自动纳入。
                      </div>
                    </div>
                  )}

                  {draft.scope === "selected" && (
                    <div style={{ padding: 10, borderRadius: 8, border: "1px solid var(--border)", background: "var(--bg-2)", display: "grid", gap: 8 }}>
                      <div style={{ display: "flex", gap: 8, flexWrap: "wrap", alignItems: "center" }}>
                        <select
                          value={draftDeptFilter}
                          onChange={(e) => setDraftDeptFilter(e.target.value)}
                          style={{ maxWidth: 180 }}
                        >
                          <option value="">全部板块</option>
                          {departments.map((d) => (
                            <option key={d} value={d}>
                              {d}
                            </option>
                          ))}
                        </select>
                        <input
                          placeholder="搜索项目名 / ID / 项目经理"
                          value={draftQuery}
                          onChange={(e) => setDraftQuery(e.target.value)}
                          style={{ flex: 1, minWidth: 160 }}
                        />
                        <button type="button" className="btn" style={{ padding: "4px 8px", fontSize: 12 }} onClick={toggleDraftFilteredProjects}>
                          全选/取消筛选
                        </button>
                        {selectedIds.length > 0 && (
                          <button
                            type="button"
                            className="btn"
                            style={{ padding: "4px 8px", fontSize: 12 }}
                            onClick={() =>
                              setDraft((prev) => ({
                                ...prev,
                                only: [...new Set([...prev.only, ...selectedIds])],
                              }))
                            }
                          >
                            + 带入下方已选 ({selectedIds.length})
                          </button>
                        )}
                        {draft.only.length > 0 && (
                          <button
                            type="button"
                            className="btn"
                            style={{ padding: "4px 8px", fontSize: 12 }}
                            onClick={() => setDraft((prev) => ({ ...prev, only: [] }))}
                          >
                            清空 ({draft.only.length})
                          </button>
                        )}
                      </div>

                      <div
                        style={{
                          maxHeight: 220,
                          overflowY: "auto",
                          border: "1px solid var(--border)",
                          borderRadius: 6,
                          background: "var(--card-bg)",
                          padding: 6,
                          display: "grid",
                          gap: 4,
                        }}
                      >
                        {draftFilteredProjects.map((p) => {
                          const checked = draft.only.includes(p.project_id);
                          return (
                            <label
                              key={p.project_id}
                              style={{
                                display: "flex",
                                alignItems: "center",
                                gap: 8,
                                padding: "5px 8px",
                                borderRadius: 6,
                                cursor: "pointer",
                                background: checked ? "color-mix(in srgb, var(--accent) 8%, transparent)" : "transparent",
                                fontSize: 12.5,
                              }}
                            >
                              <input
                                type="checkbox"
                                checked={checked}
                                onChange={() => toggleDraftProject(p.project_id)}
                              />
                              <span style={{ fontWeight: 600, flex: 1, minWidth: 0 }}>
                                {p.project_name}
                                <span className="muted" style={{ fontWeight: 400, fontSize: 11.5, marginLeft: 6 }}>
                                  {p.project_id}
                                </span>
                              </span>
                              <span className="muted" style={{ fontSize: 11.5, whiteSpace: "nowrap" }}>
                                {p.department || "未分组"} · {p.owner || "—"}
                              </span>
                            </label>
                          );
                        })}
                        {draftFilteredProjects.length === 0 && (
                          <div className="muted" style={{ textAlign: "center", padding: 16, fontSize: 12.5 }}>
                            没有符合条件的在研项目
                          </div>
                        )}
                      </div>
                      <div className="muted" style={{ fontSize: 12 }}>
                        当前已选 <b>{draft.only.length}</b> 个项目（筛选显示 {draftFilteredProjects.length} / {scannableProjects.length} 个在研项目）
                      </div>
                    </div>
                  )}
                </div>

                {draftError && (
                  <div
                    style={{
                      fontSize: 12.5,
                      padding: "8px 10px",
                      borderRadius: 8,
                      border: "1px solid var(--critical)",
                      background: "color-mix(in srgb, var(--critical) 10%, transparent)",
                      color: "var(--critical)",
                    }}
                  >
                    {draftError}
                  </div>
                )}

                <div style={{ display: "flex", justifyContent: "flex-end", gap: 8, marginTop: 4 }}>
                  <button
                    type="button"
                    className="btn"
                    disabled={savingSched}
                    onClick={() => setPlanModalOpen(false)}
                  >
                    取消
                  </button>
                  <button
                    type="button"
                    className="btn btn-primary"
                    disabled={savingSched}
                    onClick={() => void handleSaveDraftPlan()}
                  >
                    <Save size={14} /> {savingSched ? "保存中…" : "保存计划"}
                  </button>
                </div>
              </div>
            </div>
          </div>,
          document.body
        )}

      <ConfirmDialog
        open={Boolean(deleteTarget)}
        tone="danger"
        title={`删除定时计划「${deleteTarget?.name || ""}」`}
        description="删除后该定时计划将不再自动触发扫描，历史已生成的批次与报告不受影响。"
        previewItems={
          deleteTarget
            ? [
                `执行时间：${deleteTarget.time} · ${formatWeekdaysSummary(deleteTarget.weekdays || [])}`,
                deleteTarget.departments?.length
                  ? `板块：${deleteTarget.departments.join("、")}`
                  : deleteTarget.only?.length
                  ? `指定项目：${deleteTarget.only.length} 项`
                  : "扫描范围：全部在研项目",
              ]
            : undefined
        }
        error={deleteError}
        confirmLabel="确认删除"
        busy={savingSched}
        onConfirm={() => void handleConfirmDeletePlan()}
        onCancel={() => {
          setDeleteTarget(null);
          setDeleteError(null);
        }}
      />

      {/* 2. 项目清单与手动触发 + 环境自检 */}
      <div className="card">
        <div className="card-title">
          <span>{isAdmin ? `项目清单与手动触发扫描（共 ${projects.length} 项）` : `我负责的项目清单（共 ${projects.length} 项）`}</span>
          <div style={{ display: "flex", gap: 8 }}>
            {isAdmin && (
              <button className="btn" onClick={() => void handleDoctor()} disabled={checkingDoctor}>
                <Stethoscope size={14} /> {checkingDoctor ? "检查中…" : "环境自检"}
              </button>
            )}
            <button className="btn" onClick={() => void loadAll()}>
              <RefreshCw size={14} /> 刷新
            </button>
          </div>
        </div>

        {doctor && (
          <div
            style={{
              marginBottom: 14,
              padding: 12,
              borderRadius: 8,
              border: "1px solid var(--border)",
              background: "var(--bg-2)",
            }}
          >
            <div style={{ display: "flex", justifyContent: "space-between", marginBottom: 8 }}>
              <b>
                环境自检：{doctor.verdict.toUpperCase()}（错误 {doctor.errors} / 警告 {doctor.warnings}）
              </b>
              <button className="btn" style={{ padding: "2px 8px", fontSize: 12 }} onClick={() => setDoctor(null)}>
                收起
              </button>
            </div>
            <div style={{ display: "grid", gap: 6 }}>
              {doctor.checks.map((c) => (
                <div key={c.name} style={{ display: "flex", gap: 10, alignItems: "baseline", fontSize: 13 }}>
                  <span className="chip" style={{ minWidth: 62, justifyContent: "center" }}>
                    <span className="chip-dot" style={{ background: DOCTOR_COLOR[c.status] }} />
                    {c.status.toUpperCase()}
                  </span>
                  <b style={{ minWidth: 130 }}>{c.name}</b>
                  <span>
                    {c.detail}
                    {c.fix && <span className="muted"> · 建议：{c.fix}</span>}
                  </span>
                </div>
              ))}
            </div>
          </div>
        )}

        <div className="filters">
          <label style={{ display: "inline-flex", alignItems: "center", gap: 6 }}>
            <input type="checkbox" checked={fast} onChange={(e) => setFast(e.target.checked)} />
            快速模式 (--fast)
          </label>
          <label style={{ display: "inline-flex", alignItems: "center", gap: 6 }}>
            <input
              type="checkbox"
              checked={forceFull}
              disabled={summaryOnly}
              onChange={(e) => {
                setForceFull(e.target.checked);
                if (e.target.checked) setResume(false);
              }}
            />
            强制全量 (--force-full)
          </label>
          <label style={{ display: "inline-flex", alignItems: "center", gap: 6 }}>
            <input
              type="checkbox"
              checked={resume}
              disabled={summaryOnly}
              onChange={(e) => {
                setResume(e.target.checked);
                if (e.target.checked) setForceFull(false);
              }}
            />
            跳过无变更 (--resume)
          </label>
          <label style={{ display: "inline-flex", alignItems: "center", gap: 6 }}>
            <input
              type="checkbox"
              checked={dryRun}
              disabled={summaryOnly}
              onChange={(e) => setDryRun(e.target.checked)}
            />
            仅演练 (--dry-run)
          </label>
          {isAdmin && (
            <label style={{ display: "inline-flex", alignItems: "center", gap: 6 }}>
              <input
                type="checkbox"
                checked={summaryOnly}
                onChange={(e) => {
                  setSummaryOnly(e.target.checked);
                  if (e.target.checked) {
                    setDryRun(false);
                    setForceFull(false);
                    setResume(false);
                  }
                }}
              />
              仅生成汇总 (--summary-only)
            </label>
          )}
          <input
            placeholder="快照时间 ISO-8601（可选）"
            title="例如 2026-11-24T00:00:00+08:00"
            value={snapshotAt}
            onChange={(e) => setSnapshotAt(e.target.value)}
            style={{ width: 215 }}
          />
          <button
            className="btn btn-primary"
            style={{ marginLeft: "auto" }}
            onClick={() => void handleStart()}
            disabled={submitting || (!isAdmin && selectedIds.length === 0)}
            title={!isAdmin && selectedIds.length === 0 ? "请先在下方勾选您负责的项目" : undefined}
          >
            <Play size={14} />{" "}
            {selectedIds.length > 0
              ? `扫描已选 (${selectedIds.length})`
              : isAdmin
              ? "扫描全部在研项目"
              : "请先勾选项目"}
          </button>
        </div>

        {/* 清单筛选条 */}
        <div className="filters">
          <select value={deptFilter} onChange={(e) => setDeptFilter(e.target.value)}>
            <option value="">全部板块 ({departments.length})</option>
            {departments.map((d) => (
              <option key={d} value={d}>
                {d}
              </option>
            ))}
          </select>
          <input
            placeholder="搜索项目 ID / 名称 / 项目经理 / 分支 / 技术栈"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            style={{ minWidth: 260 }}
          />
          <button type="button" className="btn" onClick={toggleSelectFiltered}>
            全选/取消当前筛选
          </button>
          {selectedIds.length > 0 && (
            <button type="button" className="btn" onClick={() => setSelectedIds([])}>
              清空已选 ({selectedIds.length})
            </button>
          )}
          <span className="muted" style={{ fontSize: 12, marginLeft: "auto" }}>
            显示 {filteredProjects.length} / {projects.length} 项
          </span>
        </div>

        <div className="table-wrap" style={{ maxHeight: 540, overflowY: "auto" }}>
          <table>
            <thead>
              <tr>
                <th style={{ width: 36 }}>选</th>
                <th>项目名称 / ID</th>
                <th>板块 / 项目经理</th>
                <th>分支</th>
                <th>技术栈</th>
                <th>状态</th>
                <th>最近扫描</th>
              </tr>
            </thead>
            <tbody>
              {filteredProjects.map((p) => {
                const scannable = scanStatuses.includes((p.status || "").trim());
                return (
                  <tr key={p.project_id} style={{ opacity: scannable ? 1 : 0.6 }}>
                    <td>
                      <input
                        type="checkbox"
                        disabled={!scannable}
                        title={
                          scannable
                            ? "选择参与扫描"
                            : `状态为「${p.status || "未知"}」，不在允许扫描状态（${scanStatuses.join("/")}）中`
                        }
                        checked={scannable && selectedIds.includes(p.project_id)}
                        onChange={() => scannable && toggleId(p.project_id)}
                      />
                    </td>
                    <td style={{ whiteSpace: "normal", minWidth: 220, maxWidth: 340 }}>
                      <div style={{ fontWeight: 600 }}>{p.project_name}</div>
                      <div className="muted" style={{ fontSize: 11, wordBreak: "break-all" }}>
                        <code>{p.project_id}</code>
                      </div>
                    </td>
                    <td style={{ whiteSpace: "normal", minWidth: 120 }}>
                      {p.department || "—"} / {p.owner || "—"}
                    </td>
                    <td style={{ whiteSpace: "normal", maxWidth: 160, wordBreak: "break-all" }}>
                      {p.branch || "main"}
                    </td>
                    <td style={{ whiteSpace: "normal", maxWidth: 220 }}>{p.tech_stack || "—"}</td>
                    <td>
                      <span className="chip">{p.status}</span>
                    </td>
                    <td className="sub">
                      {p.state?.last_scan_date
                        ? `${p.state.last_scan_date} (${(p.state.last_commit || "").slice(0, 8)})`
                        : "未扫描"}
                    </td>
                  </tr>
                );
              })}
              {filteredProjects.length === 0 && (
                <tr>
                  <td colSpan={7} className="muted" style={{ textAlign: "center", padding: 24 }}>
                    没有符合筛选条件的项目
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
      </div>
    </div>
  );
}
