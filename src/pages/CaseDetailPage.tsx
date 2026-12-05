import { useCallback, useEffect, useState } from 'react';
import {
  confirmPayment,
  expireCase,
  getCase,
  type Case,
  type CaseDialogue,
} from '../api';
import { CaseTimeline } from '../components/CaseTimeline';
import { ChatDrawer } from '../components/ChatDrawer';
import { EventLog } from '../components/EventLog';
import { StatusBadge } from '../components/StatusBadge';
import {
  formatChannel,
  formatDateTime,
  formatShortId,
  getCaseStatusMeta,
  getPaymentStatusMeta,
} from '../utils/format';

interface CaseDetailPageProps {
  caseId: string;
  onNavigate: (path: string) => void;
}

export function CaseDetailPage({ caseId, onNavigate }: CaseDetailPageProps) {
  const [data, setData] = useState<Case | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [busyAction, setBusyAction] = useState<string | null>(null);
  const [activeDialogue, setActiveDialogue] = useState<CaseDialogue | null>(null);
  const [copiedLink, setCopiedLink] = useState(false);

  const loadCase = useCallback(async () => {
    setError(null);
    try {
      const payload = await getCase(caseId);
      setData(payload);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Не удалось загрузить дело');
    } finally {
      setLoading(false);
    }
  }, [caseId]);

  useEffect(() => {
    loadCase();
  }, [loadCase]);

  async function handleConfirmPayment() {
    if (!data?.payment_id) return;
    setBusyAction('confirm');
    setError(null);
    try {
      await confirmPayment(data.payment_id);
      await loadCase();
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Не удалось подтвердить оплату');
    } finally {
      setBusyAction(null);
    }
  }

  async function handleExpireCase() {
    if (!data) return;
    setBusyAction('expire');
    setError(null);
    try {
      const updated = await expireCase(data.case_id);
      setData(updated);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Не удалось завершить дело по таймауту');
    } finally {
      setBusyAction(null);
    }
  }

  async function handleCopyLink() {
    if (!data?.link) return;
    try {
      await navigator.clipboard.writeText(data.link);
      setCopiedLink(true);
      setTimeout(() => setCopiedLink(false), 2000);
    } catch {
      // ignore clipboard errors
    }
  }

  if (loading) {
    return (
      <div className="yk-card">
        <div className="yk-muted">Загрузка карточки дела…</div>
      </div>
    );
  }

  if (error && !data) {
    return (
      <div className="yk-card" style={{ display: 'flex', flexDirection: 'column', gap: 14 }}>
        <div style={{ color: 'var(--yk-alert)', fontWeight: 600 }}>{error}</div>
        <div>
          <button type="button" className="yk-btn yk-btn-secondary" onClick={() => onNavigate('/admin')}>
            ← Вернуться к списку дел
          </button>
        </div>
      </div>
    );
  }

  if (!data) return null;

  const caseMeta = getCaseStatusMeta(data.status);
  const payMeta = getPaymentStatusMeta(data.paid);
  const declinedSet = new Set(data.declined);
  const toldGoneSet = new Set(data.told_slot_gone);

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 24 }}>
      {/* Top Breadcrumb & Title */}
      <div style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
        <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 12, flexWrap: 'wrap' }}>
          <button
            type="button"
            className="yk-btn yk-btn-outline"
            style={{ height: 32, fontSize: 13 }}
            onClick={() => onNavigate('/admin')}
          >
            ← Все дела
          </button>
          <div style={{ display: 'flex', gap: 8 }}>
            <button type="button" className="yk-btn yk-btn-outline" onClick={loadCase}>
              Обновить данные
            </button>
            <button
              type="button"
              className="yk-btn yk-btn-secondary"
              onClick={() => onNavigate('/yclients/?company_id=88001&date=2026-12-05')}
            >
              Расписание YCLIENTS
            </button>
          </div>
        </div>

        <div
          className="yk-card"
          style={{
            display: 'flex',
            flexDirection: 'column',
            gap: 20,
          }}
        >
          <div
            style={{
              display: 'flex',
              alignItems: 'flex-start',
              justifyContent: 'space-between',
              gap: 16,
              flexWrap: 'wrap',
            }}
          >
            <div>
              <div style={{ display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap' }}>
                <h1 className="yk-h1">{data.business_name}</h1>
                <StatusBadge label={caseMeta.label} variant={caseMeta.variant} />
              </div>
              <div className="yk-muted" style={{ marginTop: 6, display: 'flex', gap: 12, flexWrap: 'wrap' }}>
                <span>
                  Дело: <strong className="mono">{data.case_id}</strong>
                </span>
                <span>·</span>
                <span>
                  Услуга: <strong>{data.service}</strong> ({data.service_price})
                </span>
                <span>·</span>
                <span>
                  Слот: <strong className="mono">{formatDateTime(data.slot)}</strong>
                </span>
              </div>
            </div>

            <div style={{ textAlign: 'right' }}>
              <div className="yk-muted">Предоплата ({data.deposit_rate})</div>
              <div className="mono" style={{ fontSize: 24, fontWeight: 700, marginTop: 2 }}>
                {data.amount}
              </div>
            </div>
          </div>

          {/* 7-step Pipeline */}
          <CaseTimeline data={data} />
        </div>
      </div>

      {error && (
        <div
          className="yk-card yk-card-compact"
          style={{
            borderColor: 'rgba(240, 0, 0, 0.25)',
            background: 'var(--yk-alert-bg)',
            color: 'var(--yk-alert)',
          }}
        >
          {error}
        </div>
      )}

      {/* Main 2-column content */}
      <div className="two-col-grid">
        {/* Left column: AI Agent Events & Dialogues */}
        <div style={{ display: 'flex', flexDirection: 'column', gap: 24 }}>
          <section className="yk-card" style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
            <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 12 }}>
              <div>
                <h2 className="yk-h2">Диалоги с кандидатами</h2>
                <div className="yk-muted" style={{ marginTop: 2 }}>
                  Откройте диалог, чтобы посмотреть переписку или ответить от имени клиента.
                </div>
              </div>
              <span className="yk-badge yk-badge-neutral">{data.dialogues.length}</span>
            </div>

            {data.dialogues.length === 0 ? (
              <div className="yk-callout">
                <div style={{ fontWeight: 600 }}>Диалогов нет</div>
                <div className="yk-muted" style={{ marginTop: 4 }}>
                  В пул не попал ни один подходящий клиент.
                </div>
              </div>
            ) : (
              <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
                {data.dialogues.map((dlg) => {
                  const isWinner = data.winner === dlg.client_name;
                  const isDeclined = declinedSet.has(dlg.client_name);
                  const isSlotGone = toldGoneSet.has(dlg.client_name);

                  return (
                    <div
                      key={dlg.id}
                      style={{
                        border: '1px solid var(--yk-border-light)',
                        borderRadius: 'var(--yk-radius-inner)',
                        padding: '12px 16px',
                        display: 'flex',
                        alignItems: 'center',
                        justifyContent: 'space-between',
                        gap: 12,
                        flexWrap: 'wrap',
                        background: isWinner ? 'var(--yk-success-bg)' : 'var(--yk-bg-surface)',
                      }}
                    >
                      <div style={{ display: 'flex', flexDirection: 'column', gap: 4 }}>
                        <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                          <span style={{ fontWeight: 700 }}>{dlg.client_name}</span>
                          <span className="yk-badge yk-badge-neutral">{formatChannel(dlg.channel)}</span>
                          {isWinner && <StatusBadge label="Победитель" variant="success" />}
                          {isDeclined && <StatusBadge label="Отказался" variant="neutral" />}
                          {isSlotGone && <StatusBadge label="Слот занят" variant="neutral" />}
                        </div>
                        <span className="mono yk-muted">{formatShortId(dlg.id)}</span>
                      </div>

                      <div style={{ display: 'flex', gap: 8 }}>
                        <button
                          type="button"
                          className="yk-btn yk-btn-primary"
                          style={{ height: 34, fontSize: 13 }}
                          onClick={() => setActiveDialogue(dlg)}
                        >
                          Открыть чат
                        </button>
                      </div>
                    </div>
                  );
                })}
              </div>
            )}
          </section>

          <section className="yk-card" style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
            <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 12 }}>
              <div>
                <h2 className="yk-h2">История событий AI-агента</h2>
                <div className="yk-muted" style={{ marginTop: 2 }}>
                  Хронология всех шагов: приглашения, ответы, решения AI и операции оплаты.
                </div>
              </div>
              <span className="yk-badge yk-badge-neutral">{data.events.length}</span>
            </div>

            <EventLog events={data.events} />
          </section>
        </div>

        {/* Right column: Prepayment, Candidate Pool, Refunds */}
        <div style={{ display: 'flex', flexDirection: 'column', gap: 20 }}>
          {/* YooKassa Prepayment Card */}
          <section className="yk-card" style={{ display: 'flex', flexDirection: 'column', gap: 14 }}>
            <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 8 }}>
              <h2 className="yk-h2">Предоплата ЮKassa</h2>
              <StatusBadge label={payMeta.label} variant={payMeta.variant} />
            </div>

            <div
              style={{
                background: 'var(--yk-bg-page)',
                borderRadius: 'var(--yk-radius-inner)',
                padding: 14,
                display: 'flex',
                flexDirection: 'column',
                gap: 8,
                fontSize: 14,
              }}
            >
              <div style={{ display: 'flex', justifyContent: 'space-between' }}>
                <span className="yk-muted">Сумма аванса ({data.deposit_rate})</span>
                <strong className="mono">{data.amount}</strong>
              </div>
              <div style={{ display: 'flex', justifyContent: 'space-between' }}>
                <span className="yk-muted">Победитель</span>
                <strong>{data.winner || '—'}</strong>
              </div>
              <div style={{ display: 'flex', justifyContent: 'space-between' }}>
                <span className="yk-muted">Режим оплаты</span>
                <span className="mono">{data.payment_mode || '—'}</span>
              </div>
              {data.payment_id && (
                <div style={{ display: 'flex', justifyContent: 'space-between' }}>
                  <span className="yk-muted">ID платежа</span>
                  <span className="mono" style={{ fontSize: 12 }}>
                    {formatShortId(data.payment_id)}
                  </span>
                </div>
              )}
            </div>

            {data.paid === 'pending' && (
              <div className="yk-callout" style={{ fontSize: 13 }}>
                Оплата ещё не прошла. Слот в расписании пока не занят и ожидает подтверждения от ЮKassa.
              </div>
            )}

            {data.link && (
              <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
                <div className="yk-muted">Ссылка на оплату:</div>
                <div style={{ display: 'flex', gap: 8 }}>
                  <a
                    href={data.link}
                    target="_blank"
                    rel="noreferrer"
                    className="yk-btn yk-btn-payment"
                    style={{ flex: 1 }}
                  >
                    Перейти к оплате ↗
                  </a>
                  <button type="button" className="yk-btn yk-btn-outline" onClick={handleCopyLink}>
                    {copiedLink ? 'Скопировано' : 'Копировать'}
                  </button>
                </div>
              </div>
            )}

            {data.payment_id && data.paid === 'pending' && (
              <button
                type="button"
                className="yk-btn yk-btn-master"
                disabled={busyAction === 'confirm'}
                onClick={handleConfirmPayment}
              >
                {busyAction === 'confirm' ? 'Подтверждение…' : 'Подтвердить оплату (демо)'}
              </button>
            )}

            {data.status === 'open' && (
              <button
                type="button"
                className="yk-btn yk-btn-outline"
                disabled={busyAction === 'expire'}
                onClick={handleExpireCase}
              >
                {busyAction === 'expire' ? 'Завершение…' : 'Завершить по таймауту'}
              </button>
            )}
          </section>

          {/* Candidate Pool Card */}
          <section className="yk-card" style={{ display: 'flex', flexDirection: 'column', gap: 14 }}>
            <h2 className="yk-h2">Подбор кандидатов</h2>

            <div>
              <div className="yk-muted" style={{ marginBottom: 8 }}>
                Вошли в пул ({data.pool.length})
              </div>
              {data.pool.length === 0 ? (
                <div className="yk-muted">Нет подходящих клиентов</div>
              ) : (
                <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6 }}>
                  {data.pool.map((p) => (
                    <span
                      key={p.client_id}
                      className={`yk-badge ${
                        data.winner === p.client_name
                          ? 'yk-badge-success'
                          : declinedSet.has(p.client_name)
                            ? 'yk-badge-neutral'
                            : 'yk-badge-brand'
                      }`}
                    >
                      {p.client_name}
                    </span>
                  ))}
                </div>
              )}
            </div>

            <div style={{ borderTop: '1px solid var(--yk-border-light)', paddingTop: 12 }}>
              <div className="yk-muted" style={{ marginBottom: 8 }}>
                Не вошли в пул ({data.excluded.length})
              </div>
              {data.excluded.length === 0 ? (
                <div className="yk-muted">Исключённых нет</div>
              ) : (
                <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
                  {data.excluded.map((ex, i) => (
                    <div
                      key={`${ex.name}-${i}`}
                      style={{
                        fontSize: 13,
                        padding: '8px 10px',
                        borderRadius: 'var(--yk-radius-control)',
                        background: 'var(--yk-bg-page)',
                      }}
                    >
                      <strong>{ex.name}</strong>
                      <div className="yk-muted">{ex.reason}</div>
                    </div>
                  ))}
                </div>
              )}
            </div>
          </section>

          {/* Refunds if any */}
          {data.refunds.length > 0 && (
            <section className="yk-card" style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
              <h2 className="yk-h2">Возвраты по делу</h2>
              {data.refunds.map((ref) => (
                <div
                  key={ref.id}
                  style={{
                    padding: 12,
                    borderRadius: 'var(--yk-radius-inner)',
                    background: 'var(--yk-warning-bg)',
                    fontSize: 13,
                  }}
                >
                  <div style={{ fontWeight: 700 }}>
                    {ref.amount} {ref.currency} · {ref.status}
                  </div>
                  <div style={{ marginTop: 4 }}>{ref.reason}</div>
                  <div className="mono yk-muted" style={{ marginTop: 4 }}>
                    {ref.payment_id}
                  </div>
                </div>
              ))}
            </section>
          )}
        </div>
      </div>

      {activeDialogue && (
        <ChatDrawer
          dialogue={activeDialogue}
          events={data.events}
          onClose={() => setActiveDialogue(null)}
          onMessageSent={loadCase}
        />
      )}
    </div>
  );
}
