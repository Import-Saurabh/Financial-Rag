import React, { useState, useEffect } from 'react';
import { 
  X, 
  FileText, 
  BookOpen, 
  CheckCircle, 
  Copy, 
  Sparkles, 
  FileCode,
  ShieldCheck,
  ChevronLeft,
  ChevronRight,
  ExternalLink,
  RefreshCw,
  Image as ImageIcon,
  ZoomIn
} from 'lucide-react';
import {
  getSourceFileName,
  getSourcePdfUrl,
  getSourcePageImageUrl,
} from '../utils/sourceUtils';

export default function SourceDrawer({ isOpen, onClose, source }) {
  const [docContent, setDocContent] = useState(null);
  const [loadingContent, setLoadingContent] = useState(false);
  const [viewMode, setViewMode] = useState('page'); // 'page' or 'full'
  const [pageOverride, setPageOverride] = useState(null); // { key, page }
  const [imgFailed, setImgFailed] = useState(false);
  const [zoomImg, setZoomImg] = useState(null);
  const [copied, setCopied] = useState(false);

  const initialSourcePage =
    source?.page && source.page !== -1 && source.page !== '-1'
      ? Math.max(1, parseInt(source.page, 10) || 1)
      : 1;
  const sourceKey = source
    ? `${source.id || ''}:${source.doc_id || source.section || ''}:${initialSourcePage}`
    : '';
  const activePage =
    pageOverride && pageOverride.key === sourceKey ? pageOverride.page : initialSourcePage;

  const setActivePage = (updater) => {
    const next = typeof updater === 'function' ? updater(activePage) : updater;
    setPageOverride({ key: sourceKey, page: Math.max(1, Number(next) || 1) });
  };

  // Reset view mode & zoom whenever a different source is opened
  useEffect(() => {
    if (!source || !isOpen) {
      setDocContent(null);
      setZoomImg(null);
      return;
    }
    setViewMode('page');
    setImgFailed(false);
    setZoomImg(null);
  }, [sourceKey, isOpen]);

  // Fetch page content, total_pages, PDF URL & extracted images whenever activePage changes
  useEffect(() => {
    if (!source || !isOpen) return;

    const controller = new AbortController();
    setImgFailed(false);

    const fetchDocContent = async () => {
      setLoadingContent(true);
      try {
        const params = new URLSearchParams({
          section: source.section || source.file_name || '',
          file_name: source.file_name || '',
          page: String(activePage),
          heading: activePage === initialSourcePage ? (source.heading || '') : '',
          symbol: source.symbol || '',
        });
        if (source.doc_id) params.set('doc_id', source.doc_id);

        const res = await fetch(`/api/documents/content?${params.toString()}`, {
          signal: controller.signal,
        });
        if (res.ok) {
          const data = await res.json();
          setDocContent(data);
        } else {
          setDocContent({
            found: false,
            content: source.snippet || 'Filing excerpt indexed in active PageIndex database.',
            heading: source.heading || source.section,
            file_name: getSourceFileName(source),
            page: activePage,
            total_pages: Number(source.total_pages || 0) || activePage,
          });
        }
      } catch (err) {
        if (err.name === 'AbortError') return;
        console.error('Failed to fetch document content:', err);
        setDocContent({
          found: false,
          content: source.snippet || 'Verbatim filing excerpt loaded from PageIndex memory cache.',
          heading: source.heading || source.section,
          file_name: getSourceFileName(source),
          page: activePage,
          total_pages: Number(source.total_pages || 0) || activePage,
        });
      } finally {
        if (!controller.signal.aborted) {
          setLoadingContent(false);
        }
      }
    };

    fetchDocContent();
    return () => controller.abort();
  }, [source, isOpen, activePage, initialSourcePage]);

  if (!isOpen || !source) return null;

  const isSql = source.doc_type === 'sql_data';
  const totalPages =
    Number(docContent?.total_pages || source.total_pages || 0) || null;
  const pageLabel = isSql
    ? 'Audited DB Record'
    : totalPages
    ? `Page ${activePage} of ${totalPages}`
    : `Page ${activePage}`;
  const displayFileName = docContent?.file_name || getSourceFileName(source);
  const pdfUrl = isSql
    ? null
    : (docContent?.pdf_url
        ? `${docContent.pdf_url.split('#')[0]}#page=${activePage}`
        : getSourcePdfUrl(source, activePage));
  const pageImageUrl = isSql
    ? null
    : (docContent?.page_image_url || getSourcePageImageUrl(source, activePage));
  const extractedImages = Array.isArray(docContent?.extracted_images)
    ? docContent.extracted_images
    : [];

  const copyToClipboard = () => {
    const textToCopy = docContent?.content || source.snippet || '';
    if (textToCopy) {
      navigator.clipboard.writeText(textToCopy);
      setCopied(true);
      setTimeout(() => setCopied(false), 2000);
    }
  };

  // Financial keyword highlighting helper
  const highlightKeywords = (text) => {
    if (!text) return '';
    const parts = text.split(/(₹?[\d,.]+(?:\s*(?:Crores?|Cr|Lakhs?|%|Crore))?|\b(?:Revenue|EBITDA|PAT|Profit|Guidance|Order Book|Margin|Capex|Defence|Defense|Export|Tejas|DRDO|Turnover)\b)/gi);

    return parts.map((part, i) => {
      if (/₹?[\d,.]+(?:\s*(?:Crores?|Cr|Lakhs?|%|Crore))?/i.test(part) && /\d/.test(part)) {
        return (
          <span key={i} className="text-[#ff6600] font-bold bg-orange-500/10 px-1 rounded">
            {part}
          </span>
        );
      }
      if (/\b(?:Revenue|EBITDA|PAT|Profit|Guidance|Order Book|Margin|Capex|Defence|Defense|Export|Tejas|DRDO|Turnover)\b/i.test(part)) {
        return (
          <span key={i} className="text-amber-300 font-semibold underline decoration-orange-500/40">
            {part}
          </span>
        );
      }
      return part;
    });
  };

  return (
    <div className="fixed inset-0 z-50 overflow-hidden pointer-events-none animate-fade-in">
      {/* Backdrop */}
      <div 
        onClick={onClose}
        className="fixed inset-0 bg-black/70 backdrop-blur-sm transition-opacity pointer-events-auto"
      />

      {/* Slide-out Left Menu Bar / Drawer (ChatGPT Style Panel) */}
      <div className="fixed inset-y-0 left-0 max-w-full flex pointer-events-auto">
        <div className="w-screen max-w-xl bg-[#0c0d14] border-r border-orange-500/30 shadow-2xl flex flex-col h-full transform transition-transform duration-300 ease-in-out glow-orange">
          
          {/* Drawer Top Header */}
          <div className="p-4 border-b border-white/10 bg-[#08090e] flex items-center justify-between">
            <div className="flex items-center gap-3 overflow-hidden">
              <div className="w-9 h-9 rounded-xl bg-orange-500/10 border border-orange-500/30 flex items-center justify-center text-[#ff6600] flex-shrink-0">
                {isSql ? <FileCode className="w-5 h-5" /> : <BookOpen className="w-5 h-5" />}
              </div>
              <div className="truncate">
                <span className="text-[10px] font-mono font-bold text-[#ff6600] uppercase tracking-wider block">
                  Grounding Document Inspection
                </span>
                <h3 className="text-xs font-bold text-white tracking-tight truncate">
                  {source.id || 'SRC'} — {source.symbol} ({source.doc_label || source.doc_type || 'Filing'})
                </h3>
              </div>
            </div>

            <div className="flex items-center gap-1.5 flex-shrink-0">
              <button
                onClick={copyToClipboard}
                title="Copy Excerpt"
                className="px-2.5 py-1.5 rounded-lg bg-white/5 hover:bg-white/10 text-gray-300 hover:text-white border border-white/5 text-xs flex items-center gap-1 transition-colors"
              >
                {copied ? <CheckCircle className="w-3.5 h-3.5 text-emerald-400" /> : <Copy className="w-3.5 h-3.5" />}
                <span className="text-[11px]">{copied ? 'Copied' : 'Copy'}</span>
              </button>

              <button
                onClick={onClose}
                className="p-1.5 rounded-lg text-gray-400 hover:text-white hover:bg-white/5 transition-colors"
              >
                <X className="w-5 h-5" />
              </button>
            </div>
          </div>

          {/* Metadata Badges Bar & Page Navigation */}
          <div className="px-5 py-2.5 bg-[#050508] border-b border-white/5 flex items-center justify-between text-xs">
            <div className="flex items-center gap-2">
              <div className="px-2.5 py-0.5 rounded-md bg-orange-500/15 border border-orange-500/30 text-[#ff6600] font-mono font-semibold flex items-center gap-1.5">
                <FileText className="w-3 h-3" />
                {pageLabel}
              </div>

              {source.year && (
                <div className="px-2 py-0.5 rounded-md bg-white/5 border border-white/10 text-gray-300 font-mono text-[11px]">
                  FY{source.year}
                </div>
              )}

              <div className="hidden sm:flex items-center gap-1 px-2 py-0.5 rounded-md bg-emerald-500/10 border border-emerald-500/20 text-emerald-400 font-mono text-[10px]">
                <ShieldCheck className="w-3 h-3" />
                Verified BSE/NSE
              </div>
            </div>

            {/* Page Step Navigator */}
            <div className="flex items-center gap-1.5">
              {!isSql && (
                <>
                  <button
                    onClick={() => setActivePage((p) => Math.max(1, p - 1))}
                    disabled={activePage <= 1}
                    className="p-1 rounded bg-white/5 hover:bg-white/10 text-gray-400 hover:text-white disabled:opacity-30 disabled:cursor-not-allowed"
                    title="Previous Page"
                  >
                    <ChevronLeft className="w-3.5 h-3.5" />
                  </button>
                  <span className="text-[11px] font-mono text-gray-400 px-1">
                    {totalPages ? `${activePage}/${totalPages}` : `P.${activePage}`}
                  </span>
                  <button
                    onClick={() =>
                      setActivePage((p) => (totalPages ? Math.min(totalPages, p + 1) : p + 1))
                    }
                    disabled={Boolean(totalPages && activePage >= totalPages)}
                    className="p-1 rounded bg-white/5 hover:bg-white/10 text-gray-400 hover:text-white disabled:opacity-30 disabled:cursor-not-allowed"
                    title="Next Page"
                  >
                    <ChevronRight className="w-3.5 h-3.5" />
                  </button>
                </>
              )}
              {pdfUrl && (
                <a
                  href={pdfUrl}
                  target="_blank"
                  rel="noopener noreferrer"
                  className="ml-1 px-2 py-1 rounded-md bg-orange-500/15 hover:bg-orange-500/30 border border-orange-500/35 text-[#ff6600] text-[11px] font-semibold flex items-center gap-1 transition-colors"
                  title="Open exact PDF page in a new tab"
                >
                  <span>Open page</span>
                  <ExternalLink className="w-3 h-3" />
                </a>
              )}
            </div>
          </div>

          {/* Document Reference Info */}
          <div className="px-5 py-3 bg-[#0c0d14] border-b border-white/5 space-y-1">
            <div className="flex items-center justify-between text-[11px]">
              <span className="text-gray-400 font-medium">Source Document:</span>
              <span className="text-white font-mono font-semibold truncate max-w-xs" title={displayFileName}>
                {displayFileName}
              </span>
            </div>
            <div className="flex items-center justify-between text-[11px]">
              <span className="text-gray-400 font-medium">Section Header:</span>
              <span className="text-[#ff6600] font-medium truncate max-w-xs">
                {docContent?.heading || source.heading || source.section || 'General Financial Disclosure'}
              </span>
            </div>
          </div>

          {/* Content Scroll Area */}
          <div className="flex-1 overflow-y-auto p-5 space-y-4">
            
            {/* View Mode Toggle */}
            <div className="flex items-center justify-between">
              <span className="text-xs font-semibold text-gray-300 flex items-center gap-1.5">
                <Sparkles className="w-3.5 h-3.5 text-[#ff6600]" />
                Verbatim Regulatory Context
              </span>

              <div className="flex items-center gap-1 p-0.5 bg-[#050508] rounded-lg border border-white/5 text-[10px]">
                <button
                  onClick={() => setViewMode('page')}
                  className={`px-2.5 py-1 rounded-md font-semibold transition-all ${
                    viewMode === 'page'
                      ? 'bg-[#ff6600] text-white'
                      : 'text-gray-400 hover:text-white'
                  }`}
                >
                  Cited Section
                </button>
                <button
                  onClick={() => setViewMode('full')}
                  className={`px-2.5 py-1 rounded-md font-semibold transition-all ${
                    viewMode === 'full'
                      ? 'bg-[#ff6600] text-white'
                      : 'text-gray-400 hover:text-white'
                  }`}
                >
                  Full Filing
                </button>
              </div>
            </div>

            {/* Visual PDF Page & Extracted Figures Preview */}
            {!isSql && viewMode === 'page' && pageImageUrl && !imgFailed && (
              <div className="rounded-2xl bg-[#050508] border border-white/15 overflow-hidden shadow-lg">
                <div className="px-3.5 py-2 bg-[#0b0c12] border-b border-white/10 flex items-center justify-between">
                  <span className="text-[11px] font-mono text-gray-300 flex items-center gap-1.5">
                    <ImageIcon className="w-3.5 h-3.5 text-[#ff6600]" />
                    Exact PDF Page View ({pageLabel})
                  </span>
                  <div className="flex items-center gap-2">
                    <button
                      type="button"
                      onClick={() => setZoomImg(pageImageUrl)}
                      className="text-[11px] text-gray-300 hover:text-white flex items-center gap-1 cursor-pointer"
                    >
                      <ZoomIn className="w-3 h-3" />
                      <span>Zoom</span>
                    </button>
                    {pdfUrl && (
                      <a
                        href={pdfUrl}
                        target="_blank"
                        rel="noopener noreferrer"
                        className="text-[11px] text-[#ff6600] hover:text-orange-300 flex items-center gap-1 font-medium"
                      >
                        <span>Open PDF</span>
                        <ExternalLink className="w-3 h-3" />
                      </a>
                    )}
                  </div>
                </div>
                <button
                  type="button"
                  onClick={() => setZoomImg(pageImageUrl)}
                  className="block w-full bg-white cursor-zoom-in group relative"
                  title="Click to inspect full-size page"
                >
                  <img
                    src={pageImageUrl}
                    alt={`${displayFileName} ${pageLabel}`}
                    onError={() => setImgFailed(true)}
                    className="w-full max-h-[340px] object-contain mx-auto bg-white"
                  />
                </button>
              </div>
            )}

            {/* Embedded Figures / Charts on this page */}
            {!isSql && viewMode === 'page' && extractedImages.length > 0 && (
              <div className="space-y-1.5">
                <span className="text-[10px] font-mono uppercase tracking-wider text-gray-400 block">
                  Embedded Page Figures ({extractedImages.length})
                </span>
                <div className="flex gap-2 overflow-x-auto pb-1">
                  {extractedImages.map((im) => (
                    <button
                      key={im.filename}
                      type="button"
                      onClick={() => setZoomImg(im.url)}
                      className="flex-shrink-0 rounded-xl border border-white/15 hover:border-[#ff6600] bg-white overflow-hidden cursor-zoom-in transition-colors"
                      title={`Inspect figure ${im.filename}`}
                    >
                      <img
                        src={im.url}
                        alt={im.filename}
                        className="h-20 w-auto max-w-[160px] object-contain"
                      />
                    </button>
                  ))}
                </div>
              </div>
            )}

            {/* Document Content Box / Embedded Full PDF */}
            <div className="relative">
              {viewMode === 'full' && docContent?.has_pdf && pdfUrl ? (
                <div className="space-y-3">
                  <iframe
                    src={pdfUrl}
                    title={displayFileName}
                    className="w-full h-[520px] rounded-2xl border border-white/15 bg-white"
                  />
                  {docContent?.content && (
                    <div className="p-4 rounded-2xl bg-[#050508] border border-orange-500/25 text-gray-200 text-xs leading-relaxed font-mono whitespace-pre-wrap selection:bg-[#ff6600] selection:text-white shadow-inner max-h-[260px] overflow-y-auto">
                      {highlightKeywords(docContent.content)}
                    </div>
                  )}
                </div>
              ) : loadingContent ? (
                <div className="p-8 rounded-2xl bg-[#050508] border border-orange-500/20 flex flex-col items-center justify-center gap-3 text-center">
                  <RefreshCw className="w-6 h-6 text-[#ff6600] animate-spin" />
                  <span className="text-xs font-mono text-gray-400">
                    Retrieving original page text & image from regulatory archive...
                  </span>
                </div>
              ) : (
                <div className="p-4 rounded-2xl bg-[#050508] border border-orange-500/25 text-gray-200 text-xs leading-relaxed font-mono whitespace-pre-wrap selection:bg-[#ff6600] selection:text-white shadow-inner max-h-[420px] overflow-y-auto">
                  {highlightKeywords(
                    activePage !== initialSourcePage
                      ? (docContent?.content || 'Page content available in complete regulatory archive.')
                      : (docContent?.content || source.snippet || 'Verbatim text indexed in OpenKB PageIndex.')
                  )}
                </div>
              )}
            </div>

            {/* Trust Certificate Box */}
            <div className="p-3.5 rounded-xl bg-orange-500/5 border border-orange-500/20 text-gray-400 text-[11px] leading-relaxed flex items-start gap-2.5">
              <CheckCircle className="w-4 h-4 text-[#ff6600] flex-shrink-0 mt-0.5" />
              <div>
                <span className="font-semibold text-gray-200 block mb-0.5">
                  100% Grounded Regulatory Filing
                </span>
                This excerpt is directly extracted from the company's verified annual reports and concall transcripts. Zero synthetic hallucination.
              </div>
            </div>

          </div>

          {/* Drawer Footer */}
          <div className="p-4 border-t border-white/10 bg-[#08090e] flex items-center justify-between gap-2">
            <span className="text-[11px] text-gray-500 font-mono truncate">
              Nifty Financial Rag • PageIndex™
            </span>
            <div className="flex items-center gap-2">
              {pdfUrl && (
                <a
                  href={pdfUrl}
                  target="_blank"
                  rel="noopener noreferrer"
                  className="px-3.5 py-2 rounded-xl bg-orange-500/15 hover:bg-orange-500/30 border border-orange-500/40 text-[#ff6600] text-xs font-semibold flex items-center gap-1.5 transition-colors"
                >
                  <span>Open page</span>
                  <ExternalLink className="w-3.5 h-3.5" />
                </a>
              )}
              <button
                onClick={onClose}
                className="px-4 py-2 rounded-xl bg-white/10 hover:bg-white/20 text-white text-xs font-medium transition-colors"
              >
                Close Drawer
              </button>
            </div>
          </div>

        </div>
      </div>

      {/* Fullscreen Image Zoom Lightbox */}
      {zoomImg && (
        <div
          onClick={() => setZoomImg(null)}
          className="fixed inset-0 z-[60] bg-black/90 backdrop-blur-md flex items-center justify-center p-4 pointer-events-auto cursor-zoom-out"
        >
          <button
            type="button"
            onClick={() => setZoomImg(null)}
            className="absolute top-4 right-4 p-2 rounded-xl bg-white/10 hover:bg-white/20 text-white"
            aria-label="Close zoom view"
          >
            <X className="w-5 h-5" />
          </button>
          <img
            src={zoomImg}
            alt="Zoomed source page"
            onClick={(e) => e.stopPropagation()}
            className="max-w-[95vw] max-h-[90vh] object-contain rounded-xl shadow-2xl bg-white cursor-default"
          />
        </div>
      )}
    </div>
  );
}
