import type { CaseEvent } from '../api';
import { formatChannel, formatIntent, formatSource, getEventKindMeta } from '../utils/format';
import { StatusBadge } from './StatusBadge';

export function EventLog({ events }: { events: CaseEvent[] }) {
  if (!events.length) {
    return (
      <div className="yk-callout">
        <div style={{ fontWeight: 600 }}>Событий пока нет</div>
        <div className="yk-muted" style={{ marginTop: 4 }}>
          Как только агент начнёт работу со слотом, здесь появится полная хронология.
        </div>
      </div>
    );
  }

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
      {events.map((ev, index) => {
        const meta = getEventKindMeta(ev.kind);
        const intent = formatIntent(ev.reply_intent);
        const source = formatSource(ev.reply_source);

        return (
          <div
            key={`${ev.kind}-${index}`}
            style={{
              border: '1px solid var(--yk-border-light)',
              borderRadius: 'var(--yk-radius-inner)',
              padding: '14px 16px',
              background: ev.kind === 'client' ? 'var(--yk-bg-brand-soft)' : 'var(--yk-bg-surface)',
            }}
          >
            <div
              style={{
                display: 'flex',
                alignItems: 'center',
                justifyContent: 'space-between',
                gap: 8,
                flexWrap: 'wrap',
                marginBottom: 8,
              }}
            >
              <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                <StatusBadge label={meta.label} variant={meta.variant} />
                {ev.client_name && (
                  <span style={{ fontWeight: 600, fontSize: 14 }}>{ev.client_name}</span>
                )}
              </div>
              <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' }}>
                {ev.channel && (
                  <span className="yk-badge yk-badge-neutral">{formatChannel(ev.channel)}</span>
                )}
                {ev.mode && <span className="yk-badge yk-badge-neutral">{ev.mode}</span>}
              </div>
            </div>

            <div style={{ fontSize: 14, lineHeight: '20px', whiteSpace: 'pre-wrap' }}>
              {ev.text}
            </div>

            {(source || intent) && (
              <div
                style={{
                  marginTop: 8,
                  paddingTop: 8,
                  borderTop: '1px solid var(--yk-border-light)',
                  display: 'flex',
                  gap: 8,
                  alignItems: 'center',
                  fontSize: 12,
                  color: 'var(--yk-text-muted)',
                }}
              >
                <span>Решение AI:</span>
                <strong style={{ color: 'var(--yk-text-primary)' }}>
                  {[source, intent].filter(Boolean).join(' → ')}
                </strong>
              </div>
            )}
          </div>
        );
      })}
    </div>
  );
}
