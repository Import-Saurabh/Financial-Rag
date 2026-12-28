export function getSourceFileName(src) {
  if (!src) return 'Document.pdf';
  if (src.file_name) return src.file_name;
  if (src.section) {
    return src.section.toLowerCase().endsWith('.pdf') ? src.section : `${src.section}.pdf`;
  }
  return `${src.symbol || 'Document'}.pdf`;
}

export function getShortFileName(src, maxLen = 28) {
  const full = getSourceFileName(src);
  if (full.length <= maxLen) return full;
  const dot = full.lastIndexOf('.');
  const ext = dot > 0 ? full.slice(dot) : '';
  const stem = dot > 0 ? full.slice(0, dot) : full;
  const keep = Math.max(8, maxLen - ext.length - 3);
  return `${stem.slice(0, keep)}...${ext}`;
}

export function getSourcePdfUrl(src, pageOverride = null) {
  if (!src || src.doc_type === 'sql_data') return null;
  const page = pageOverride || src.page || 1;
  const base =
    src.pdf_url ||
    `/api/documents/view?name=${encodeURIComponent(getSourceFileName(src))}${
      src.doc_id ? `&doc_id=${encodeURIComponent(src.doc_id)}` : ''
    }`;
  const cleanBase = base.split('#')[0];
  return page && Number(page) > 0 ? `${cleanBase}#page=${page}` : cleanBase;
}

export function getSourcePageImageUrl(src, pageOverride = null) {
  if (!src || src.doc_type === 'sql_data') return null;
  const page = pageOverride || src.page || 1;
  if (src.page_image_url && !pageOverride) return src.page_image_url;
  const sec = src.section || getSourceFileName(src).replace(/\.pdf$/i, '');
  const params = new URLSearchParams({
    section: sec,
    page: String(Math.max(1, Number(page) || 1)),
  });
  if (src.doc_id) params.set('doc_id', src.doc_id);
  if (src.symbol) params.set('symbol', src.symbol);
  return `/api/documents/page-image?${params.toString()}`;
}

export function groupSourcesByDocument(sources = []) {
  const groups = [];
  const byKey = new Map();

  sources.forEach((src, idx) => {
    const key =
      src.doc_type === 'sql_data'
        ? `sql:${src.symbol || idx}`
        : `doc:${src.doc_id || getSourceFileName(src)}`;

    let group = byKey.get(key);
    if (!group) {
      group = {
        key,
        isSql: src.doc_type === 'sql_data',
        fileName: src.doc_type === 'sql_data' ? `${src.symbol || ''} Audited SQL / MCP`.trim() : getSourceFileName(src),
        symbol: src.symbol,
        docLabel: src.doc_label || (src.doc_type === 'annual_report' ? 'Annual Report' : 'Concall'),
        totalPages: Number(src.total_pages || 0),
        primarySource: src,
        refs: [],
      };
      byKey.set(key, group);
      groups.push(group);
    }
    if (!group.totalPages && src.total_pages) {
      group.totalPages = Number(src.total_pages);
    }
    group.refs.push({
      source: src,
      idx,
      page: src.page && Number(src.page) > 0 ? Number(src.page) : null,
    });
  });

  groups.forEach((g) => {
    g.refs.sort((a, b) => (a.page || 0) - (b.page || 0));
  });

  return groups;
}
