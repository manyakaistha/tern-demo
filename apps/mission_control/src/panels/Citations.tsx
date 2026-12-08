import { PRODUCT_NAME } from "../brand";
import * as pdfjs from "pdfjs-dist/legacy/build/pdf.mjs";
import type { PDFDocumentProxy, PDFPageProxy, PageViewport, RenderTask } from "pdfjs-dist";
import workerUrl from "pdfjs-dist/legacy/build/pdf.worker.min.mjs?url";
import { useEffect, useMemo, useRef, useState } from "react";
import { api } from "../api";
import type { Citation, Dag, Envelope } from "../types";
import { humanize, Panel, WorkspaceText } from "../ui";
import { useDecisionContext } from "./useDecisionContext";

pdfjs.GlobalWorkerOptions.workerSrc = workerUrl;

const REPORT_KINDS = [
  ["bid_tab", "Bid tab"], ["compliance_matrix", "Compliance matrix"], ["risk_register", "Risk register"], ["award_packet", "Award packet"],
] as const;

export const isPdfAnchor = (c: Citation) => (c.anchor_type === "PDF_SPAN" || c.anchor_type === "PDF_TABLE_CELL") && !!c.page;
export const blobUrlFor = (c: Citation) => `/api/artifacts/${c.artifact_id}/blob`;

// ---------------------------------------------------------------------------------------------------------------
// Coordinate handling. Citation bboxes are [x0,y0,x1,y1] in PDF points with a TOP-LEFT origin (pdfplumber's frame,
// envelope.schema.json). pdf.js viewports are also top-left in CSS pixels, but the page's user space has a
// BOTTOM-LEFT origin and may be rotated / have a non-zero crop box. So: lift the top-left box into user space
// (y' = view.top - y), then let the viewport transform (scale + rotation) place it. Never hand-flip pixels.
export function bboxToViewport(page: PDFPageProxy, viewport: PageViewport, bbox: number[]): { left: number; top: number; width: number; height: number } {
  const [vx0, , , vy1] = page.view; // [xMin, yMin, xMax, yMax] of the crop box in user space
  const [x0, y0, x1, y1] = bbox;
  const [a, b] = viewport.convertToViewportPoint(vx0 + x0, vy1 - y1) as [number, number];
  const [c, d] = viewport.convertToViewportPoint(vx0 + x1, vy1 - y0) as [number, number];
  return { left: Math.min(a, c), top: Math.min(b, d), width: Math.abs(c - a), height: Math.abs(d - b) };
}

async function textUnderBox(page: PDFPageProxy, viewport: PageViewport, box: { left: number; top: number; width: number; height: number }): Promise<string> {
  const content = await page.getTextContent();
  const hits: { x: number; y: number; s: string }[] = [];
  for (const item of content.items) {
    if (!("str" in item) || !item.str.trim()) continue;
    const [x, y] = viewport.convertToViewportPoint(item.transform[4], item.transform[5]) as [number, number]; // baseline origin
    const cy = y - (item.height || 0) / 2 * viewport.scale;
    const cx = x + (item.width || 0) / 2 * viewport.scale;
    const tol = 2;
    if (cx >= box.left - tol && cx <= box.left + box.width + tol && cy >= box.top - tol && cy <= box.top + box.height + tol) hits.push({ x, y, s: item.str });
  }
  hits.sort((p, q) => Math.round(p.y) - Math.round(q.y) || p.x - q.x);
  return hits.map((h) => h.s).join(" ").replace(/\s+/g, " ").trim();
}

const norm = (s: string) => s.toLowerCase().replace(/[^a-z0-9$.,%]+/g, " ").trim();

const docCache = new Map<string, Promise<PDFDocumentProxy>>();
function loadDoc(c: Citation): Promise<PDFDocumentProxy> {
  let p = docCache.get(c.artifact_id);
  if (!p) {
    p = api.blob(c.blob_url ?? blobUrlFor(c)).then((buf) => pdfjs.getDocument({ data: new Uint8Array(buf) }).promise);
    p.catch(() => docCache.delete(c.artifact_id));
    docCache.set(c.artifact_id, p);
  }
  return p;
}

type Check = { state: "pending" | "match" | "mismatch" | "none"; text?: string };

export function PdfCitation({ citation }: { citation: Citation }) {
  const canvasRef = useRef<HTMLCanvasElement>(null);
  const hostRef = useRef<HTMLDivElement>(null);
  const [zoom, setZoom] = useState<"fit" | number>("fit");
  const [width, setWidth] = useState(0);
  const [pages, setPages] = useState(0);
  const [page, setPage] = useState(citation.page ?? 1);
  const [box, setBox] = useState<{ left: number; top: number; width: number; height: number } | null>(null);
  const [size, setSize] = useState({ w: 0, h: 0 });
  const [check, setCheck] = useState<Check>({ state: "pending" });
  const [err, setErr] = useState<string | null>(null);

  useEffect(() => setPage(citation.page ?? 1), [citation]);
  useEffect(() => {
    const el = hostRef.current;
    if (!el) return;
    const ro = new ResizeObserver(() => setWidth(el.clientWidth));
    ro.observe(el);
    setWidth(el.clientWidth);
    return () => ro.disconnect();
  }, []);

  const rendering = useRef<{ task: RenderTask | null; settled: Promise<unknown> }>({ task: null, settled: Promise.resolve() });
  useEffect(() => {
    let cancelled = false;
    setErr(null);
    setCheck({ state: "pending" });
    (async () => {
      try {
        const doc = await loadDoc(citation);
        if (cancelled) return;
        setPages(doc.numPages);
        const pg = await doc.getPage(Math.min(Math.max(page, 1), doc.numPages));
        const base = pg.getViewport({ scale: 1 });
        const scale = zoom === "fit" ? Math.max(0.3, (width - 24) / base.width) : zoom;
        const viewport = pg.getViewport({ scale }); // CSS-pixel geometry: the highlight is laid out with this
        const dpr = window.devicePixelRatio || 1;
        const renderViewport = pg.getViewport({ scale: scale * dpr }); // device pixels: what the canvas bitmap holds
        // A canvas can host one render() at a time: wait for the previous task to settle (it was cancelled by cleanup).
        await rendering.current.settled;
        const canvas = canvasRef.current;
        if (!canvas || cancelled) return;
        canvas.width = Math.floor(renderViewport.width);
        canvas.height = Math.floor(renderViewport.height);
        canvas.style.width = `${viewport.width}px`;
        canvas.style.height = `${viewport.height}px`;
        setSize({ w: viewport.width, h: viewport.height });
        const ctx = canvas.getContext("2d");
        if (!ctx) throw new Error("2D canvas unavailable");
        const task = pg.render({ canvas, canvasContext: ctx, viewport: renderViewport });
        rendering.current = { task, settled: task.promise.catch(() => undefined) };
        await task.promise;
        if (cancelled) return;
        const cell = citation.bbox;
        if (cell && page === citation.page) {
          const b = bboxToViewport(pg, viewport, cell);
          setBox(b);
          const under = await textUnderBox(pg, viewport, b);
          if (cancelled) return;
          if (!under) setCheck({ state: "none" });
          else {
            const q = norm(citation.quoted_text), u = norm(under);
            setCheck({ state: u.includes(q) || q.includes(u) ? "match" : "mismatch", text: under });
          }
        } else {
          setBox(null);
          setCheck({ state: "none" });
        }
      } catch (e) {
        if (cancelled || (e as { name?: string })?.name === "RenderingCancelledException") return;
        setErr(e instanceof Error ? e.message : String(e));
      }
    })();
    return () => { cancelled = true; rendering.current.task?.cancel(); };
  }, [citation, page, zoom, width]);

  useEffect(() => {
    if (box && hostRef.current) hostRef.current.scrollTo({ top: Math.max(0, box.top - 120), left: Math.max(0, box.left - 60), behavior: "smooth" });
  }, [box]);

  useEffect(() => {
    const host = hostRef.current;
    if (!host || !box || page !== citation.page) return;
    const top = box.top - host.clientHeight * 0.35;
    host.scrollTop = Math.max(0, top);
  }, [box, citation.page, page]);

  const onCitedPage = page === citation.page;
  return (
    <div className="pdf">
      <div className="pdf-bar">
        <div className="seg" role="group" aria-label="Page">
          <button className="btn small" disabled={page <= 1} onClick={() => setPage(page - 1)} aria-label="Previous page">‹</button>
          <span className="num pdf-page">p {page} / {pages || "…"}</span>
          <button className="btn small" disabled={page >= pages} onClick={() => setPage(page + 1)} aria-label="Next page">›</button>
        </div>
        {!onCitedPage && <button className="btn small" onClick={() => setPage(citation.page ?? 1)}>Back to cited page {citation.page}</button>}
        <div className="seg" role="group" aria-label="Zoom">
          <button className={`btn small${zoom === "fit" ? " on" : ""}`} onClick={() => setZoom("fit")}>Fit</button>
          <button className={`btn small${zoom === 1 ? " on" : ""}`} onClick={() => setZoom(1)}>100%</button>
          <button className="btn small" onClick={() => setZoom(typeof zoom === "number" ? zoom * 1.25 : 1.25)} aria-label="Zoom in">+</button>
        </div>
        <span className={`check ck-${check.state}`} title={check.text}>
          {check.state === "match" && "Text under box matches the quote"}
          {check.state === "mismatch" && `Text under box differs: "${(check.text ?? "").slice(0, 60)}"`}
          {check.state === "none" && (!citation.bbox ? (citation.anchor_type === "PDF_TABLE_CELL" ? "table cell: no bbox in anchor" : "no bbox in anchor") : onCitedPage ? "No text layer under box (scanned page)" : "Highlight is on the cited page")}
          {check.state === "pending" && "Checking highlight…"}
        </span>
      </div>
      <div className="pdf-host" ref={hostRef}>
        {err && <p className="error">{err}</p>}
        <div className="pdf-sheet" style={{ width: size.w, height: size.h }}>
          <canvas ref={canvasRef} />
          {box && onCitedPage && (
            <div className="pdf-hl" style={{ left: box.left - 3, top: box.top - 2, width: box.width + 6, height: box.height + 4 }} aria-label="Cited region" />
          )}
        </div>
      </div>
    </div>
  );
}

export function CitationView({ citation, suppliers }: { citation: Citation | null; suppliers?: Record<string, string> }) {
  if (!citation) return <p className="empty">Select a citation to open its source at the cited page.</p>;
  return (
    <div className="cite-view">
      <header className="cite-head">
        <div>
          <strong><WorkspaceText text={sourceName(citation, suppliers ?? {})} suppliers={suppliers} /></strong>
          <div className="muted">{anchorLabel(citation)}</div>
        </div>
        <span className={citation.verified ? "pill st-SUCCEEDED" : "pill st-FAILED"}>{citation.verified ? "Verified" : "Unverified"}</span>
      </header>
      <blockquote className="quote">{citation.quoted_text}</blockquote>
      {isPdfAnchor(citation)
        ? <PdfCitation key={citation.citation_id} citation={citation} />
        : <p className="muted">This source has no PDF page preview.</p>}
      <details className="inspect"><summary>Details</summary>
        <dl className="kv mono">
          <dt>Artifact</dt><dd>{citation.artifact_id}</dd>
          {citation.source_label && <><dt>Source label</dt><dd>{citation.source_label}</dd></>}
          <dt>Anchor</dt><dd>{citation.anchor_type}</dd>
          {citation.bbox && <><dt>PDF box</dt><dd>{citation.bbox.join(", ")} · {citation.coordinate_space ?? "top-left PDF points"}</dd></>}
          {citation.verifier && <><dt>Verifier</dt><dd>{citation.verifier}</dd></>}
        </dl>
      </details>
    </div>
  );
}

export function CitationsPanel({ jobId, dag, citations, selected, onSelect, initialReport }: {
  jobId: string; dag?: Dag | null; citations: Citation[]; selected: Citation | null; onSelect: (c: Citation) => void;
  /** Opens this verified report on arrival, e.g. the bid tab from a review brief. */
  initialReport?: string | null;
}) {
  const { names: suppliers } = useDecisionContext(jobId, dag);
  const [kind, setKind] = useState<(typeof REPORT_KINDS)[number][0] | "">("");
  const [report, setReport] = useState<Envelope | null>(null);
  const [loading, setLoading] = useState(false);
  useEffect(() => { setKind(""); setReport(null); }, [jobId]);

  const openReport = async (k: typeof kind) => {
    setKind(k);
    setReport(null);
    if (!k) return;
    setLoading(true);
    try { setReport(await api.verifiedReport(jobId, k)); } catch (e) {
      setReport({ status: "ERROR", error: { code: "REQUEST_FAILED", message: e instanceof Error ? e.message : String(e) } });
    } finally { setLoading(false); }
  };

  useEffect(() => {
    const wanted = REPORT_KINDS.find(([k]) => k === initialReport)?.[0];
    if (wanted) {
      void openReport(wanted);
      requestAnimationFrame(() => document.getElementById("source-evidence")?.scrollIntoView({ block: "start" }));
    }
    // Only when arriving with a requested report; later choices belong to the person.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [jobId, initialReport]);

  const groups = useMemo(() => {
    const g = new Map<string, Citation[]>();
    for (const c of citations) {
      const key = sourceName(c);
      g.set(key, [...(g.get(key) ?? []), c]);
    }
    return [...g.entries()];
  }, [citations]);

  const reportCites = (report?.citations ?? []).map((c) => ({ ...c, ...(report?.ui_citations?.[c.citation_id] ?? {}) } as Citation));
  const result = report?.result as { is_final?: boolean; unverified_claims?: number } | undefined;
  return (
    <div id="source-evidence">
    <Panel title="Source evidence">
      <div className="split">
        <div className="split-list">
          <label className="field">
            <span>Verified report</span>
            <select className="glass-field" value={kind} onChange={(e) => void openReport(e.target.value as typeof kind)}>
              <option value="">All sources</option>
              {REPORT_KINDS.map(([k, label]) => <option key={k} value={k}>{label}</option>)}
            </select>
          </label>
          {kind && (
            <div className="report-box">
              {loading && <p className="muted">Building verified report…</p>}
              {report?.status === "ERROR" && <p className="error">{report.error?.code}: {report.error?.message}</p>}
              {report && report.status !== "ERROR" && (
                <p className="row wrap">
                  <span className={result?.is_final ? "pill st-SUCCEEDED" : "pill st-STALE"}>{result?.is_final ? "final" : "not final"}</span>
                  <span className="muted num">{result?.unverified_claims ?? 0} unverified claims · {reportCites.length} citations</span>
                </p>
              )}
              {report?.warnings?.map((w, i) => <p key={i} className="warn">{w.code}: {w.message}</p>)}
            </div>
          )}
          <ul className="cite-list scroll">
            {kind
              ? reportCites.map((c) => <CiteRow key={c.citation_id} c={c} active={selected?.citation_id === c.citation_id} onSelect={onSelect} />)
              : groups.map(([name, list]) => (
                <li key={name}>
                  <div className="group-label"><WorkspaceText text={sourceName(list[0], suppliers ?? {})} suppliers={suppliers} /></div>
                  <ul className="cite-list">{list.map((c) => <CiteRow key={c.citation_id} c={c} active={selected?.citation_id === c.citation_id} onSelect={onSelect} />)}</ul>
                </li>
              ))}
            {!kind && citations.length === 0 && <li className="empty">No citations yet. They appear as {PRODUCT_NAME} reads documents.</li>}
          </ul>
        </div>
        <div className="split-main"><CitationView citation={selected} suppliers={suppliers} /></div>
      </div>
    </Panel>
    </div>
  );
}

function CiteRow({ c, active, onSelect }: { c: Citation; active: boolean; onSelect: (c: Citation) => void }) {
  return (
    <li>
      <button aria-pressed={active} className={`cite-btn${active ? " active" : ""}`} onClick={() => onSelect(c)}>
        <strong>{anchorLabel(c)} ↗</strong>
        <span className="cite-quote">{c.quoted_text}</span>
        <span className={c.verified ? "ok" : "warn"}>{c.verified ? "verified" : "unverified"}</span>
      </button>
    </li>
  );
}


function sourceName(c: Citation, suppliers?: Record<string, string>) {
  const label = c.source_label ?? c.artifact?.logical_name;
  if (label?.startsWith("output of quote:")) {
    const code = label.slice("output of quote:".length);
    return suppliers ? (suppliers[code] ? `Quote from ${suppliers[code]}` : "Supplier quote") : `${code} quote`;
  }
  if (label === "output of level_bids") return "Bid comparison";
  return label ?? "Source document";
}

function anchorLabel(c: Citation) {
  const kind = c.anchor_type === "PDF_TABLE_CELL" ? "Table cell" : c.anchor_type === "PDF_SPAN" ? "Text excerpt" : humanize(c.anchor_type);
  return `${c.page ? `p. ${c.page} · ` : ""}${kind}${c.sheet_cell ? ` · ${c.sheet_cell}` : ""}`;
}
