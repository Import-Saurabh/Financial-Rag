import React from 'react';
import ReactMarkdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import { BookOpen, FileText } from 'lucide-react';
import SourcePreviewPopover from './SourcePreviewPopover';
import { getShortFileName } from '../utils/sourceUtils';

/**
 * Normalize citation tags and GFM tables so citations render as interactive pills
 * and indented tables under bullet items always render as crisp HTML tables.
 */
function preprocessMarkdown(rawText) {
  if (!rawText) return '';
  const lines = rawText.split(/\r?\n/);
  const normalized = [];

  for (let i = 0; i < lines.length; i++) {
    let line = lines[i];
    const trimmed = line.trimStart();
    const isTableRow = trimmed.startsWith('|') && trimmed.includes('|', 1);

    if (isTableRow) {
      // Un-indent table lines nested under list bullets so remark-gfm parses them as tables
      line = trimmed;
      const prev = normalized.length > 0 ? normalized[normalized.length - 1] : '';
      if (prev && !prev.trim().startsWith('|') && prev.trim() !== '') {
        normalized.push('');
      }
    }
    normalized.push(line);
  }

  return normalized
    .join('\n')
    .replace(/<br\s*\/?>/gi, ' · ')
    .replace(/(?:【|\[)((?:SRC|SQL))[-–—\u2010-\u2015](\d+)(?:】|\])(?!\()/g, '[$1-$2](#cite-$1-$2)');
}

export default function MarkdownRenderer({ content, sources = [], onSelectSource, isStreaming = false }) {
  const processed = preprocessMarkdown(content);

  return (
    <div className="nifty-markdown text-[13.5px] sm:text-sm leading-relaxed text-gray-200 space-y-2.5">
      <ReactMarkdown
        remarkPlugins={[remarkGfm]}
        components={{
          h1: ({ children }) => (
            <h1 className="text-lg font-bold text-white tracking-tight mt-3 mb-2 pb-1.5 border-b border-white/10">
              {children}
            </h1>
          ),
          h2: ({ children }) => (
            <h2 className="text-base font-bold text-white tracking-tight mt-4 mb-2 pb-1 border-b border-white/10">
              {children}
            </h2>
          ),
          h3: ({ children }) => (
            <h3 className="text-sm font-bold text-[#ff8533] tracking-tight mt-3.5 mb-1.5">
              {children}
            </h3>
          ),
          h4: ({ children }) => (
            <h4 className="text-xs font-bold uppercase tracking-wider text-gray-300 mt-3 mb-1">
              {children}
            </h4>
          ),
          p: ({ children }) => (
            <p className="leading-relaxed text-gray-200 my-1.5">
              {children}
            </p>
          ),
          strong: ({ children }) => (
            <strong className="font-semibold text-white">{children}</strong>
          ),
          em: ({ children }) => (
            <em className="italic text-gray-300">{children}</em>
          ),
          hr: () => <hr className="my-3.5 border-white/10" />,
          ul: ({ children }) => (
            <ul className="list-disc pl-5 space-y-1.5 my-2 text-gray-200 marker:text-[#ff6600]">
              {children}
            </ul>
          ),
          ol: ({ children }) => (
            <ol className="list-decimal pl-5 space-y-1.5 my-2 text-gray-200 marker:text-[#ff6600] marker:font-semibold">
              {children}
            </ol>
          ),
          li: ({ children }) => <li className="leading-relaxed pl-0.5">{children}</li>,
          blockquote: ({ children }) => (
            <blockquote className="border-l-2 border-[#ff6600] bg-orange-500/5 pl-3.5 pr-3 py-2 rounded-r-xl my-2.5 text-gray-300 italic">
              {children}
            </blockquote>
          ),
          table: ({ children }) => (
            <div className="my-3 overflow-x-auto rounded-xl border border-white/10 bg-[#07080d] shadow-md">
              <table className="w-full text-left border-collapse text-xs">
                {children}
              </table>
            </div>
          ),
          thead: ({ children }) => (
            <thead className="bg-[#121420] border-b border-white/10 text-[11px] uppercase tracking-wider text-[#ff8533]">
              {children}
            </thead>
          ),
          tbody: ({ children }) => (
            <tbody className="divide-y divide-white/5">{children}</tbody>
          ),
          tr: ({ children }) => (
            <tr className="hover:bg-white/[0.025] transition-colors">{children}</tr>
          ),
          th: ({ children }) => (
            <th className="px-3.5 py-2.5 font-semibold whitespace-nowrap">{children}</th>
          ),
          td: ({ children }) => (
            <td className="px-3.5 py-2.5 text-gray-300 align-top leading-relaxed">{children}</td>
          ),
          code: ({ inline, className, children }) => {
            if (inline) {
              return (
                <code className="px-1.5 py-0.5 rounded bg-white/10 text-orange-300 font-mono text-[12px]">
                  {children}
                </code>
              );
            }
            return (
              <pre className="p-3.5 rounded-xl bg-[#07080d] border border-white/10 overflow-x-auto text-xs font-mono text-gray-200 my-2.5">
                <code className={className}>{children}</code>
              </pre>
            );
          },
          a: ({ href, children }) => {
            if (href && href.startsWith('#cite-')) {
              const tag = href.replace('#cite-', '');
              const idxNum = parseInt(tag.split('-')[1], 10);
              const matchedSource =
                sources?.find((s) => s.id === tag) ||
                (!Number.isNaN(idxNum) ? sources?.[idxNum - 1] : null);

              const hasPage =
                matchedSource &&
                matchedSource.doc_type !== 'sql_data' &&
                matchedSource.page &&
                Number(matchedSource.page) > 0;

              const pillLabel = hasPage
                ? `${getShortFileName(matchedSource, 22)} p.${matchedSource.page}`
                : tag;

              const pillBtn = (
                <button
                  type="button"
                  onClick={() => matchedSource && onSelectSource?.(matchedSource)}
                  className="inline-flex items-center gap-1 mx-0.5 px-2 py-0.5 text-[10.5px] font-mono font-semibold rounded-md bg-slate-800/80 hover:bg-orange-500/20 text-sky-300 hover:text-[#ff6600] border border-white/15 hover:border-[#ff6600]/60 transition-colors align-baseline cursor-pointer"
                  title={
                    matchedSource
                      ? `Inspect ${matchedSource.heading || 'Source'} (Page ${matchedSource.page || 1})`
                      : `Source ${tag}`
                  }
                >
                  {hasPage ? (
                    <FileText className="w-2.5 h-2.5 inline text-[#ff6600]" />
                  ) : (
                    <BookOpen className="w-2.5 h-2.5 inline" />
                  )}
                  <span>{pillLabel}</span>
                </button>
              );

              if (hasPage) {
                return (
                  <SourcePreviewPopover source={matchedSource} onSelectSource={onSelectSource}>
                    {pillBtn}
                  </SourcePreviewPopover>
                );
              }
              return pillBtn;
            }
            return (
              <a
                href={href}
                target="_blank"
                rel="noopener noreferrer"
                className="text-[#ff6600] hover:text-orange-400 underline underline-offset-2"
              >
                {children}
              </a>
            );
          },
        }}
      >
        {processed}
      </ReactMarkdown>
      {isStreaming && (
        <span className="inline-block w-1.5 h-4 ml-1 bg-[#ff6600] animate-pulse align-middle rounded-sm" />
      )}
    </div>
  );
}
