import { useEffect, useMemo, useState } from "react";
import { Calendar, ChevronLeft, ChevronRight, Download, FileText, Printer, RefreshCw, X } from "lucide-react";
import { api } from "../api";
import type { CodeChangeReportResponse, CodeChangeReportType } from "../types";
import { downloadMarkdown, exportHtmlToPdf, renderMarkdownWithToc, type TocItem } from "../utils/markdown";

function getCurrentIsoWeek(): string {
  const now = new Date();
  const target = new Date(Date.UTC(now.getFullYear(), now.getMonth(), now.getDate()));
  const dayNum = target.getUTCDay() || 7;
  target.setUTCDate(target.getUTCDate() + 4 - dayNum);
  const yearStart = new Date(Date.UTC(target.getUTCFullYear(), 0, 1));
  const weekNo = Math.ceil(((target.getTime() - yearStart.getTime()) / 86400000 + 1) / 7);
  return `${target.getUTCFullYear()}-W${String(weekNo).padStart(2, "0")}`;
}

function getCurrentMonth(): string {
  const now = new Date();
  return `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, "0")}`;
}

function shiftIsoWeek(weekStr: string, deltaWeeks: number): string {
  const m = /^(\d{4})-W(\d{1,2})$/i.exec(weekStr.trim());
  if (!m) return getCurrentIsoWeek();
  const year = Number(m[1]);
  const week = Number(m[2]);
  // ISO week 1 always contains Jan 4
  const jan4 = new Date(Date.UTC(year, 0, 4));
  const jan4Day = jan4.getUTCDay() || 7;
  const mondayW1 = new Date(jan4.getTime() - (jan4Day - 1) * 86400000);
  const target = new Date(mondayW1.getTime() + (week - 1 + deltaWeeks) * 7 * 86400000);
  // Convert back to ISO week
  const thursday = new Date(target.getTime() + 3 * 86400000);
  const isoYear = thursday.getUTCFullYear();
  const yearStart = new Date(Date.UTC(isoYear, 0, 1));
  const weekNo = Math.ceil(((thursday.getTime() - yearStart.getTime()) / 86400000 + 1) / 7);
  return `${isoYear}-W${String(weekNo).padStart(2, "0")}`;
}

function shiftMonth(monthStr: string, deltaMonths: number): string {
  const m = /^(\d{4})-(\d{1,2})$/.exec(monthStr.trim());
  if (!m) return getCurrentMonth();
  const d = new Date(Date.UTC(Number(m[1]), Number(m[2]) - 1 + deltaMonths, 1));
  return `${d.getUTCFullYear()}-${String(d.getUTCMonth() + 1).padStart(2, "0")}`;
}

interface Props {
  initialType: CodeChangeReportType;
  onClose: () => void;
}

export function CodeChangeReportModal({ initialType, onClose }: Props) {
  const [reportType, setReportType] = useState<CodeChangeReportType>(initialType);
  const [weekPeriod, setWeekPeriod] = useState<string>(() => getCurrentIsoWeek());
  const [monthPeriod, setMonthPeriod] = useState<string>(() => getCurrentMonth());
  const [report, setReport] = useState<CodeChangeReportResponse | null>(null);
  const [loading, setLoading] = useState<boolean>(true);
  const [exportBusy, setExportBusy] = useState<boolean>(false);
  const [error, setError] = useState<string | null>(null);

  const activePeriod = reportType === "weekly" ? weekPeriod : monthPeriod;

  const loadReport = async (type: CodeChangeReportType, period: string) => {
    setLoading(true);
    setError(null);
    try {
      const res = await api.codeChangeReport(type, period);
      setReport(res);
    } catch (err) {
      setError(err instanceof Error ? err.message : "加载代码变更报告失败");
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    void loadReport(reportType, activePeriod);
  }, [reportType, activePeriod]);

  const { html, toc } = useMemo<{ html: string; toc: TocItem[] }>(() => {
    if (!report?.markdown) return { html: "", toc: [] };
    return renderMarkdownWithToc(report.markdown);
  }, [report?.markdown]);

  const handleDownloadDocx = async () => {
    if (!report) return;
    setExportBusy(true);
    setError(null);
    try {
      await api.downloadCodeChangeReportDocx(reportType, report.period, report.title);
    } catch (err) {
      setError(err instanceof Error ? err.message : "导出 Word 失败");
    } finally {
      setExportBusy(false);
    }
  };

  const handleDownloadMd = () => {
    if (!report?.markdown) return;
    downloadMarkdown(report.title, report.markdown);
  };

  const handleExportPdf = () => {
    if (!report || !html) return;
    exportHtmlToPdf(report.title, html);
  };

  return (
    <div className="modal-backdrop" onClick={onClose}>
      <div
        className="card modal-card"
        style={{
          width: "min(1180px, 95vw)",
          maxHeight: "90vh",
          display: "flex",
          flexDirection: "column",
          padding: 0,
          overflow: "hidden",
        }}
        onClick={(e) => e.stopPropagation()}
      >
        {/* 顶部标题与模式切换 */}
        <div
          style={{
            padding: "14px 18px",
            borderBottom: "1px solid var(--border)",
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            gap: 12,
            flexWrap: "wrap",
          }}
        >
          <div style={{ display: "flex", alignItems: "center", gap: 10, flexWrap: "wrap" }}>
            <Calendar size={17} />
            <b style={{ fontSize: 15 }}>代码变更统计报告</b>
            <div style={{ display: "flex", gap: 6, marginLeft: 4 }}>
              <button
                type="button"
                className={`btn ${reportType === "weekly" ? "btn-primary" : ""}`}
                style={{ padding: "4px 10px", fontSize: 12 }}
                onClick={() => setReportType("weekly")}
              >
                周代码变更报告（项目维度）
              </button>
              <button
                type="button"
                className={`btn ${reportType === "monthly" ? "btn-primary" : ""}`}
                style={{ padding: "4px 10px", fontSize: 12 }}
                onClick={() => setReportType("monthly")}
              >
                月代码变更报告（四维度）
              </button>
            </div>
          </div>
          <button type="button" className="btn" style={{ padding: "4px 8px" }} onClick={onClose} title="关闭">
            <X size={15} />
          </button>
        </div>

        {/* 周期选择与导出工具栏（与报告阅读页面风格一致） */}
        <div
          style={{
            padding: "10px 18px",
            borderBottom: "1px solid var(--border)",
            background: "var(--bg-1)",
            display: "flex",
            alignItems: "center",
            gap: 8,
            flexWrap: "wrap",
          }}
        >
          <button
            type="button"
            className="btn"
            style={{ padding: "4px 8px", fontSize: 12 }}
            disabled={loading}
            onClick={() =>
              reportType === "weekly"
                ? setWeekPeriod((p) => shiftIsoWeek(p, -1))
                : setMonthPeriod((p) => shiftMonth(p, -1))
            }
          >
            <ChevronLeft size={13} /> {reportType === "weekly" ? "上一周" : "上一月"}
          </button>

          {reportType === "weekly" ? (
            <input
              type="week"
              value={weekPeriod}
              onChange={(e) => e.target.value && setWeekPeriod(e.target.value)}
              style={{ width: 160, padding: "4px 8px", fontSize: 12.5 }}
            />
          ) : (
            <input
              type="month"
              value={monthPeriod}
              onChange={(e) => e.target.value && setMonthPeriod(e.target.value)}
              style={{ width: 145, padding: "4px 8px", fontSize: 12.5 }}
            />
          )}

          <button
            type="button"
            className="btn"
            style={{ padding: "4px 8px", fontSize: 12 }}
            disabled={loading}
            onClick={() =>
              reportType === "weekly"
                ? setWeekPeriod((p) => shiftIsoWeek(p, 1))
                : setMonthPeriod((p) => shiftMonth(p, 1))
            }
          >
            {reportType === "weekly" ? "下一周" : "下一月"} <ChevronRight size={13} />
          </button>

          <button
            type="button"
            className="btn"
            style={{ padding: "4px 8px", fontSize: 12 }}
            disabled={loading}
            onClick={() =>
              reportType === "weekly"
                ? setWeekPeriod(getCurrentIsoWeek())
                : setMonthPeriod(getCurrentMonth())
            }
          >
            {reportType === "weekly" ? "本周" : "本月"}
          </button>

          <button
            type="button"
            className="btn"
            style={{ padding: "4px 8px", fontSize: 12 }}
            disabled={loading}
            onClick={() => void loadReport(reportType, activePeriod)}
          >
            <RefreshCw size={13} /> 刷新
          </button>

          <div style={{ marginLeft: "auto", display: "flex", gap: 6, flexWrap: "wrap" }}>
            <button
              type="button"
              className="btn btn-primary"
              style={{ padding: "4px 10px", fontSize: 12 }}
              disabled={loading || exportBusy || !report}
              onClick={() => void handleDownloadDocx()}
              title="导出为 Word (.docx) 文档"
            >
              <FileText size={13} /> {exportBusy ? "导出中…" : "下载 Word (.docx)"}
            </button>
            <button
              type="button"
              className="btn"
              style={{ padding: "4px 10px", fontSize: 12 }}
              disabled={loading || !report}
              onClick={handleDownloadMd}
            >
              <Download size={13} /> 下载 Markdown
            </button>
            <button
              type="button"
              className="btn"
              style={{ padding: "4px 10px", fontSize: 12 }}
              disabled={loading || !report}
              onClick={handleExportPdf}
            >
              <Printer size={13} /> 导出 PDF
            </button>
          </div>
        </div>

        {/* 正文区域：左侧目录 + 右侧 Markdown 渲染（与报告阅读页面保持一致） */}
        <div style={{ flex: 1, overflowY: "auto", padding: 18 }}>
          {error && (
            <div
              style={{
                padding: "10px 12px",
                marginBottom: 12,
                borderRadius: 8,
                border: "1px solid var(--critical)",
                color: "var(--critical)",
                fontSize: 13,
              }}
            >
              {error}
            </div>
          )}

          {loading ? (
            <div className="muted" style={{ textAlign: "center", padding: "56px 0" }}>
              正在统计 {activePeriod} 代码变更数据…
            </div>
          ) : report ? (
            <div className="report-layout">
              {toc.length > 0 && (
                <aside className="toc">
                  <div style={{ fontWeight: 600, marginBottom: 8, fontSize: 12.5 }}>目录</div>
                  {toc.map((item) => (
                    <a
                      key={item.id}
                      href={`#${item.id}`}
                      style={{
                        paddingLeft: item.depth === 3 ? 14 : item.depth === 2 ? 4 : 0,
                        fontSize: item.depth === 1 ? 13 : 12,
                        fontWeight: item.depth === 1 ? 600 : 400,
                      }}
                      onClick={(e) => {
                        e.preventDefault();
                        const el = document.getElementById(item.id);
                        el?.scrollIntoView({ behavior: "smooth", block: "start" });
                      }}
                    >
                      {item.text}
                    </a>
                  ))}
                </aside>
              )}
              <div
                className="md-body"
                style={{ minWidth: 0, flex: 1 }}
                dangerouslySetInnerHTML={{ __html: html }}
              />
            </div>
          ) : (
            <div className="muted" style={{ textAlign: "center", padding: "48px 0" }}>
              暂无报告数据
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
