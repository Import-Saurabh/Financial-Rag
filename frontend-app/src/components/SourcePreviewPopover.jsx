import React, { useState, useRef, useEffect } from 'react';
import { FileText, ExternalLink, BookOpen, Image as ImageIcon } from 'lucide-react';
import {
  getSourceFileName,
  getSourcePdfUrl,
  getSourcePageImageUrl,
} from '../utils/sourceUtils';

export default function SourcePreviewPopover({ source, onSelectSource, children, align = 'left' }) {
  const [open, setOpen] = useState(false);
  const [imgFailed, setImgFailed] = useState(false);
  const [autoAlign, setAutoAlign] = useState(align);
  const wrapperRef = useRef(null);
  const openTimer = useRef(null);
  const closeTimer = useRef(null);

  useEffect(() => {
    setImgFailed(false);
  }, [source?.doc_id, source?.section, source?.page]);

  useEffect(() => {
    return () => {
      clearTimeout(openTimer.current);
      clearTimeout(closeTimer.current);
    };
  }, []);

  if (!source || source.doc_type === 'sql_data') {
    return <>{children}</>;
  }

  const fileName = getSourceFileName(source);
  const pageNum = source.page && Number(source.page) > 0 ? Number(source.page) : 1;
  const totalPages = source.total_pages && Number(source.total_pages) > 0 ? Number(source.total_pages) : null;
  const pageLabel = totalPages ? `Page ${pageNum} of ${totalPages}` : `Page ${pageNum}`;
  const pdfUrl = getSourcePdfUrl(source, pageNum);
  const imgUrl = getSourcePageImageUrl(source, pageNum);
  const snippetText = (source.snippet || source.heading || '')
    .replace(/!\[[^\]]*\]\([^\)]*\)/g, '')
    .trim();

  const handleEnter = () => {
    clearTimeout(closeTimer.current);
    openTimer.current = setTimeout(() => {
      if (wrapperRef.current && typeof window !== 'undefined') {
        const rect = wrapperRef.current.getBoundingClientRect();
        const fitsLeft = rect.left + 380 <= window.innerWidth - 12;
        setAutoAlign(fitsLeft ? align : 'right');
      }
      setOpen(true);
    }, 120);
  };

  const handleLeave = () => {
    clearTimeout(openTimer.current);
    closeTimer.current = setTimeout(() => setOpen(false), 180);
  };

  return (
    <span
      ref={wrapperRef}
      className="relative inline-flex items-center"
      onMouseEnter={handleEnter}
      onMouseLeave={handleLeave}
    >
      {children}

      {open && (
        <div
          onMouseEnter={handleEnter}
          onMouseLeave={handleLeave}
          className={`absolute bottom-full mb-2 z-50 w-[370px] max-w-[88vw] rounded-xl bg-[#13141c] border border-white/15 shadow-2xl shadow-black/80 text-left overflow-hidden animate-in fade-in duration-150 ${
            autoAlign === 'right' ? 'right-0' : 'left-0'
          }`}
          role="dialog"
          aria-label={`Preview ${fileName} ${pageLabel}`}
        >
          {/* Header */}
          <div className="px-3.5 py-2.5 border-b border-white/10 bg-[#0d0e15] flex items-start gap-2.5">
            <div className="w-7 h-7 rounded-lg bg-orange-500/15 border border-orange-500/30 flex items-center justify-center flex-shrink-0 mt-0.5">
              <FileText className="w-3.5 h-3.5 text-[#ff6600]" />
            </div>
            <div className="min-w-0 flex-1">
              <div className="text-xs font-semibold text-white truncate" title={fileName}>
                {fileName}
              </div>
              <div className="text-[11px] font-mono text-gray-400">
                {pageLabel}
              </div>
            </div>
          </div>

          {/* Body: Page Image Thumbnail + Excerpt */}
          <div className="p-3 flex gap-3 items-start bg-[#13141c]">
            {imgUrl && !imgFailed ? (
              <button
                type="button"
                onClick={(e) => {
                  e.stopPropagation();
                  setOpen(false);
                  onSelectSource?.(source);
                }}
                className="relative w-[112px] h-[82px] flex-shrink-0 rounded-lg overflow-hidden border border-white/15 bg-white hover:border-[#ff6600] transition-colors group cursor-pointer"
                title="Click to inspect full page & extracted figures"
              >
                <img
                  src={imgUrl}
                  alt={`${fileName} ${pageLabel}`}
                  onError={() => setImgFailed(true)}
                  className="w-full h-full object-cover object-top group-hover:scale-[1.03] transition-transform duration-200"
                />
                <span className="absolute bottom-1 right-1 px-1 py-0.5 rounded bg-black/75 text-[9px] font-mono text-white flex items-center gap-0.5">
                  <ImageIcon className="w-2.5 h-2.5 text-[#ff6600]" />
                  p.{pageNum}
                </span>
              </button>
            ) : (
              <button
                type="button"
                onClick={(e) => {
                  e.stopPropagation();
                  setOpen(false);
                  onSelectSource?.(source);
                }}
                className="w-[82px] h-[82px] flex-shrink-0 rounded-lg border border-white/10 bg-[#0b0c12] flex flex-col items-center justify-center text-gray-500 hover:text-[#ff6600] transition-colors cursor-pointer"
              >
                <FileText className="w-5 h-5 mb-1" />
                <span className="text-[9px] font-mono">p.{pageNum}</span>
              </button>
            )}

            <div className="min-w-0 flex-1">
              <p className="text-[11px] leading-relaxed text-gray-300 font-mono line-clamp-5 break-words">
                {snippetText || `${source.heading || 'Financial Disclosure'} — Page ${pageNum}`}
              </p>
            </div>
          </div>

          {/* Footer */}
          <div className="px-3.5 py-2 border-t border-white/10 bg-[#0b0c12] flex items-center justify-between text-[11px]">
            <button
              type="button"
              onClick={(e) => {
                e.stopPropagation();
                setOpen(false);
                onSelectSource?.(source);
              }}
              className="text-gray-400 hover:text-white flex items-center gap-1 transition-colors cursor-pointer"
            >
              <BookOpen className="w-3 h-3 text-[#ff6600]" />
              <span>Page reference</span>
            </button>

            {pdfUrl && (
              <a
                href={pdfUrl}
                target="_blank"
                rel="noopener noreferrer"
                onClick={(e) => e.stopPropagation()}
                className="text-white hover:text-[#ff6600] font-semibold flex items-center gap-1 transition-colors"
              >
                <span>Open page</span>
                <ExternalLink className="w-3 h-3" />
              </a>
            )}
          </div>
        </div>
      )}
    </span>
  );
}
