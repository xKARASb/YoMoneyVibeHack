import { useState } from 'react';
import { sendChatMessage, type CaseDialogue, type CaseEvent } from '../api';
import { formatChannel, formatIntent } from '../utils/format';
import { StatusBadge } from './StatusBadge';

interface ChatDrawerProps {
  dialogue: CaseDialogue;
  events: CaseEvent[];
  onClose: () => void;
  onMessageSent: () => Promise<void>;
}

export function ChatDrawer({ dialogue, events, onClose, onMessageSent }: ChatDrawerProps) {
  const [text, setText] = useState('');
  const [sending, setSending] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [confirmationUrl, setConfirmationUrl] = useState<string | null>(null);

  const clientEvents = events.filter(
    (e) => e.client_id === dialogue.client_id || e.client_name === dialogue.client_name
  );

  async function handleSubmit(e: React.FormEvent) {
    e.preventDefault();
    if (!text.trim() || sending) return;
    setSending(true);
    setError(null);
    try {
      const sent = await sendChatMessage(dialogue.id, text.trim());
      setConfirmationUrl(sent.confirmation_url || null);
      setText('');
      await onMessageSent();
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Ошибка отправки сообщения');
    } finally {
      setSending(false);
    }
  }

  return (
    <div className="yk-drawer-backdrop" onClick={onClose}>
      <div className="yk-drawer" onClick={(e) => e.stopPropagation()}>
        <div
          style={{
            padding: '18px 20px',
            borderBottom: '1px solid var(--yk-border-light)',
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'space-between',
            gap: 12,
          }}
        >
          <div>
            <div style={{ fontWeight: 700, fontSize: 16 }}>{dialogue.client_name}</div>
            <div className="yk-muted" style={{ display: 'flex', alignItems: 'center', gap: 8, marginTop: 2 }}>
              <span>Канал: {formatChannel(dialogue.channel)}</span>
              <span>·</span>
              <a href={`/chat/${encodeURIComponent(dialogue.id)}`} target="_blank" rel="noreferrer">
                Открыть чат ↗
              </a>
            </div>
          </div>
          <button type="button" className="yk-btn yk-btn-secondary" onClick={onClose}>
            Закрыть
          </button>
        </div>

        <div
          style={{
            flex: 1,
            overflowY: 'auto',
            padding: 20,
            display: 'flex',
            flexDirection: 'column',
            gap: 12,
            background: 'var(--yk-bg-page)',
          }}
        >
          {clientEvents.length === 0 && (
            <div className="yk-muted">Сообщений с этим клиентом пока нет.</div>
          )}
          {clientEvents.map((ev, i) => {
            const isClient = ev.kind === 'client';
            return (
              <div
                key={i}
                style={{
                  alignSelf: isClient ? 'flex-end' : 'flex-start',
                  maxWidth: '85%',
                  padding: '10px 14px',
                  borderRadius: 14,
                  background: isClient ? 'var(--yk-action-primary)' : 'var(--yk-bg-surface)',
                  color: isClient ? 'var(--yk-text-inverse)' : 'var(--yk-text-primary)',
                  border: isClient ? 'none' : '1px solid var(--yk-border-light)',
                  fontSize: 14,
                  lineHeight: '20px',
                }}
              >
                <div style={{ whiteSpace: 'pre-wrap' }}>{ev.text}</div>
                {ev.reply_intent && (
                  <div style={{ marginTop: 6 }}>
                    <StatusBadge label={formatIntent(ev.reply_intent) || ev.reply_intent} variant="neutral" />
                  </div>
                )}
              </div>
            );
          })}
        </div>

        <form
          onSubmit={handleSubmit}
          style={{
            padding: 16,
            borderTop: '1px solid var(--yk-border-light)',
            background: 'var(--yk-bg-surface)',
            display: 'flex',
            flexDirection: 'column',
            gap: 10,
          }}
        >
          {confirmationUrl && (
            <a href={confirmationUrl} target="_blank" rel="noreferrer">
              Ссылка на оплату ↗
            </a>
          )}
          {error && (
            <div style={{ color: 'var(--yk-alert)', fontSize: 13 }}>{error}</div>
          )}
          <div style={{ display: 'flex', gap: 8 }}>
            <input
              type="text"
              className="yk-input"
              style={{ flex: 1 }}
              placeholder="Написать от имени клиента (например: Да, приду)..."
              value={text}
              onChange={(e) => setText(e.target.value)}
              disabled={sending}
            />
            <button type="submit" className="yk-btn yk-btn-primary" disabled={sending || !text.trim()}>
              {sending ? 'Отправка…' : 'Отправить'}
            </button>
          </div>
          <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap' }}>
            {['Да, готов прийти', 'Нет, не смогу', 'Сколько нужно предоплаты?'].map((preset) => (
              <button
                key={preset}
                type="button"
                className="yk-btn yk-btn-outline"
                style={{ height: 28, fontSize: 12, padding: '0 10px' }}
                onClick={() => setText(preset)}
              >
                {preset}
              </button>
            ))}
          </div>
        </form>
      </div>
    </div>
  );
}
