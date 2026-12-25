import type { Citation } from '../types';

interface Props {
  citations: Citation[];
}

const KIND_LABELS: Record<string, string> = {
  document: 'doc',
  table: 'table',
  concept: 'concept',
  url: 'link',
  reference: 'ref',
};

export function Citations({ citations }: Props) {
  if (!citations || citations.length === 0) {
    return (
      <div className="citations empty" data-testid="citations-empty">
        <h4>Sources</h4>
        <p className="muted">No citations returned for this answer.</p>
      </div>
    );
  }
  return (
    <div className="citations" data-testid="citations-list">
      <h4>Sources ({citations.length})</h4>
      <ul>
        {citations.map((citation, idx) => {
          const kind = citation.kind || 'reference';
          const label = KIND_LABELS[kind] || kind;
          const title = citation.title || citation.url || citation.doc_id || 'source';
          return (
            <li key={`${kind}-${citation.url || citation.doc_id || title}-${idx}`}>
              <span className={`kind-badge kind-${kind}`}>{label}</span>
              {citation.url ? (
                <a href={citation.url} target="_blank" rel="noopener noreferrer">
                  {title}
                </a>
              ) : (
                <span className="citation-title">{title}</span>
              )}
              {citation.verified === false && <span className="verify-badge">unverified</span>}
              {citation.snippet && <div className="citation-snippet">{citation.snippet}</div>}
            </li>
          );
        })}
      </ul>
    </div>
  );
}
