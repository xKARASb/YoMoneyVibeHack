import { useCallback, useEffect, useMemo, useState } from 'react';
import {
  cancel,
  feed,
  findRelatedCaseByVisit,
  parseStaffFromBoardHtml,
  type Feed,
  type Visit,
} from '../api';
import { StatusBadge } from '../components/StatusBadge';
import { formatDateTime, formatTime } from '../utils/format';
import { formatJson, maskHeaders, redactBody } from '../utils/redact';

interface YclientsEmulatorPageProps {
  search: string;
  onNavigate: (path: string) => void;
}

export function YclientsEmulatorPage({ search, onNavigate }: YclientsEmulatorPageProps) {
  const params = useMemo(() => new URLSearchParams(search), [search]);
  const urlCompanyId = params.get('company_id') || '';
  const urlDate = params.get('date') || '';

  const [data, setData] = useState<Feed | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [selectedVisit, setSelectedVisit] = useState<Visit | null>(null);
  const [cancelling, setCancelling] = useState(false);
  const [showLogs, setShowLogs] = useState(true);
  const [cancelNotice, setCancelNotice] = useState<{
    client: string;
    service: string;
    caseId: string | null;
  } | null>(null);

  const loadFeed = useCallback(async () => {
    setError(null);
    try {
      const q = new URLSearchParams();
      if (urlCompanyId) q.set('company_id', urlCompanyId);
      if (urlDate) q.set('date', urlDate);
      const res = await feed(q.toString());
      setData(res);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Не удалось загрузить расписание YCLIENTS');
    } finally {
      setLoading(false);
    }
  }, [urlCompanyId, urlDate]);

  useEffect(() => {
    loadFeed();
  }, [loadFeed]);

  useEffect(() => {
    const timer = window.setInterval(() => {
      void loadFeed();
    }, 1000);
    return () => window.clearInterval(timer);
  }, [loadFeed]);

  function updateQuery(companyId: number, date: string) {
    const q = new URLSearchParams();
    q.set('company_id', String(companyId));
    q.set('date', date);
    onNavigate(`/yclients/?${q.toString()}`);
  }

  const staffColumns = useMemo(() => {
    if (!data) return [];
    const namesFromHtml = parseStaffFromBoardHtml(data.board_html);
    const byStaffId = new Map<number, Visit[]>();
    for (const rec of data.records) {
      const list = byStaffId.get(rec.staff_id) || [];
      list.push(rec);
      byStaffId.set(rec.staff_id, list);
    }
    const staffIds = Array.from(byStaffId.keys());
    const count = Math.max(namesFromHtml.length, staffIds.length);
    return Array.from({ length: count }, (_, idx) => {
      const staffId = staffIds[idx] ?? idx + 1;
      return {
        staffId,
        name: namesFromHtml[idx] || `Мастер #${staffId}`,
        records: byStaffId.get(staffId) || [],
      };
    });
  }, [data]);

  const currentCompany = data?.companies.find((c) => c.id === data.company_id);

  async function handleCancelVisit(visit: Visit) {
    if (!data || cancelling) return;
    setCancelling(true);
    setError(null);
    try {
      await cancel(data.company_id, visit.id, data.date);
      setSelectedVisit(null);
      await loadFeed();
      // Give webhook a brief moment to create the case in ranshe if needed
      let foundCase = await findRelatedCaseByVisit(
        currentCompany?.title || '',
        visit.starts_at
      );
      if (!foundCase) {
        await new Promise((r) => setTimeout(r, 400));
        foundCase = await findRelatedCaseByVisit(
          currentCompany?.title || '',
          visit.starts_at
        );
      }
      setCancelNotice({
        client: visit.client,
        service: visit.service,
        caseId: foundCase,
      });
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Ошибка при отмене записи');
    } finally {
      setCancelling(false);
    }
  }

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 20 }}>
      {/* Top Toolbar */}
      <div
        className="yk-card"
        style={{
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'space-between',
          gap: 16,
          flexWrap: 'wrap',
        }}
      >
        <div>
          <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
            <h1 className="yk-h1" style={{ fontSize: 26, lineHeight: '32px' }}>
              Журнал записи YCLIENTS
            </h1>
            <StatusBadge label="Эмулятор" variant="brand" />
          </div>
          <div className="yk-muted" style={{ marginTop: 4 }}>
            Отмена записи в календаре отправляет вебхук в сервис «Раньше» и запускает подбор клиента.
          </div>
        </div>

        {data && (
          <div style={{ display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap' }}>
            <select
              aria-label="Выбор филиала"
              className="yk-select"
              value={data.company_id}
              onChange={(e) => updateQuery(Number(e.target.value), data.date)}
            >
              {data.companies.map((c) => (
                <option key={c.id} value={c.id}>
                  {c.title} (ID: {c.id})
                </option>
              ))}
            </select>

            <input
              aria-label="Дата расписания"
              type="date"
              className="yk-input mono"
              value={data.date}
              onChange={(e) => updateQuery(data.company_id, e.target.value)}
            />

            <button type="button" className="yk-btn yk-btn-outline" onClick={loadFeed}>
              Обновить
            </button>
          </div>
        )}
      </div>

      {/* Cancel Success Notification */}
      {cancelNotice && (
        <div
          className="yk-card yk-card-compact"
          style={{
            background: 'var(--yk-success-bg)',
            borderColor: 'rgba(0, 153, 115, 0.3)',
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'space-between',
            gap: 16,
            flexWrap: 'wrap',
          }}
        >
          <div>
            <div style={{ fontWeight: 700, color: 'var(--yk-success)' }}>
              Запись отменена · {cancelNotice.client} ({cancelNotice.service})
            </div>
            <div className="yk-muted" style={{ marginTop: 2, color: 'var(--yk-text-primary)' }}>
              {cancelNotice.caseId
                ? `Создано дело ${cancelNotice.caseId}. AI-агент уже работает со слотом.`
                : 'Слот освобождён. Перейдите в панель управления, чтобы увидеть статус.'}
            </div>
          </div>
          <div style={{ display: 'flex', gap: 8 }}>
            {cancelNotice.caseId ? (
              <button
                type="button"
                className="yk-btn yk-btn-primary"
                onClick={() =>
                  onNavigate(`/admin/cases/${encodeURIComponent(cancelNotice.caseId!)}`)
                }
              >
                Открыть дело в админке →
              </button>
            ) : (
              <button
                type="button"
                className="yk-btn yk-btn-primary"
                onClick={() => onNavigate('/admin')}
              >
                Перейти в админку →
              </button>
            )}
            <button
              type="button"
              className="yk-btn yk-btn-outline"
              onClick={() => setCancelNotice(null)}
            >
              Скрыть
            </button>
          </div>
        </div>
      )}

      {error && (
        <div
          className="yk-card yk-card-compact"
          style={{
            background: 'var(--yk-alert-bg)',
            borderColor: 'rgba(240, 0, 0, 0.25)',
            color: 'var(--yk-alert)',
          }}
        >
          {error}
        </div>
      )}

      {/* Calendar Board */}
      {loading ? (
        <div className="yk-card">
          <div className="yk-muted">Загрузка расписания…</div>
        </div>
      ) : staffColumns.length === 0 ? (
        <div className="yk-card">
          <div style={{ fontWeight: 600 }}>Нет мастеров или записей на выбранную дату</div>
          <div className="yk-muted" style={{ marginTop: 4 }}>
            Попробуйте выбрать другую дату или филиал.
          </div>
        </div>
      ) : (
        <div className="yc-board">
          {staffColumns.map((col) => (
            <div key={col.staffId} className="yc-column">
              <div className="yc-column-head">
                <div>
                  <div style={{ fontWeight: 700, fontSize: 15 }}>{col.name}</div>
                  <div className="yk-muted">
                    Записей: {col.records.filter((r) => !r.deleted).length}
                  </div>
                </div>
                <span className="mono yk-muted" style={{ fontSize: 12 }}>
                  #{col.staffId}
                </span>
              </div>

              <div className="yc-column-body">
                {col.records.length === 0 && (
                  <div
                    className="yk-muted"
                    style={{
                      padding: '24px 12px',
                      textAlign: 'center',
                      border: '1px dashed var(--yk-border-default)',
                      borderRadius: 'var(--yk-radius-inner)',
                    }}
                  >
                    Нет записей на этот день
                  </div>
                )}

                {col.records.map((rec) => (
                  <button
                    key={rec.id}
                    type="button"
                    className={`yc-slot-card ${rec.deleted ? 'deleted' : ''}`}
                    onClick={() => setSelectedVisit(rec)}
                  >
                    <div
                      style={{
                        display: 'flex',
                        alignItems: 'center',
                        justifyContent: 'space-between',
                        gap: 8,
                        marginBottom: 6,
                      }}
                    >
                      <span className="mono" style={{ fontWeight: 700, fontSize: 14 }}>
                        {formatTime(rec.starts_at)}
                      </span>
                      <StatusBadge
                        label={rec.deleted ? 'Отменена' : 'Активна'}
                        variant={rec.deleted ? 'neutral' : 'success'}
                      />
                    </div>
                    <div style={{ fontWeight: 600, fontSize: 14, color: 'var(--yk-text-primary)' }}>
                      {rec.client}
                    </div>
                    <div className="yk-muted" style={{ marginTop: 2 }}>
                      {rec.service}
                    </div>
                  </button>
                ))}
              </div>
            </div>
          ))}
        </div>
      )}

      {/* API & Webhook Log */}
      {data && (
        <section className="yk-card" style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
          <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 12 }}>
            <div>
              <h2 className="yk-h3">Журнал API и вебхуков YCLIENTS</h2>
              <div className="yk-muted">
                События интеграции в реальном времени ({data.log.length})
              </div>
            </div>
            <button
              type="button"
              className="yk-btn yk-btn-outline"
              onClick={() => setShowLogs((v) => !v)}
            >
              {showLogs ? 'Скрыть журнал' : 'Показать журнал'}
            </button>
          </div>

          {showLogs && (
            <div className="yk-table-wrap">
              <table className="yk-table">
                <thead>
                  <tr>
                    <th>Время</th>
                    <th>Тип</th>
                    <th>Метод</th>
                    <th>Путь</th>
                    <th>Статус</th>
                    <th>Заголовки и тело</th>
                  </tr>
                </thead>
                <tbody>
                  {data.log.length === 0 ? (
                    <tr>
                      <td colSpan={6} className="yk-muted">
                        Запросов пока не зафиксировано
                      </td>
                    </tr>
                  ) : (
                    data.log.slice(0, 80).map((item) => (
                      <tr key={item.id}>
                        <td className="mono" style={{ fontSize: 12 }}>
                          {item.at.slice(11, 19)}
                        </td>
                        <td>
                          <StatusBadge
                            label={item.direction === 'out' ? 'Вебхук →' : 'Запрос'}
                            variant={item.direction === 'out' ? 'brand' : 'neutral'}
                          />
                        </td>
                        <td className="mono" style={{ fontSize: 12, fontWeight: 600 }}>
                          {item.method}
                        </td>
                        <td className="mono" style={{ fontSize: 12 }}>
                          {item.path}
                        </td>
                        <td className="mono" style={{ fontSize: 12 }}>
                          {item.status}
                        </td>
                        <td>
                          <pre className="mono" style={{ whiteSpace: 'pre-wrap', margin: 0, fontSize: 12 }}>
                            {formatJson(maskHeaders(item.headers || {}))}
                          </pre>
                          <pre className="mono" style={{ whiteSpace: 'pre-wrap', margin: '6px 0 0', fontSize: 12 }}>
                            {formatJson(redactBody(item.body))}
                          </pre>
                        </td>
                      </tr>
                    ))
                  )}
                </tbody>
              </table>
            </div>
          )}
        </section>
      )}

      {/* Visit Detail Modal */}
      {selectedVisit && (
        <div className="yk-modal-backdrop" onClick={() => setSelectedVisit(null)}>
          <div className="yk-modal" onClick={(e) => e.stopPropagation()}>
            <div
              style={{
                display: 'flex',
                alignItems: 'flex-start',
                justifyContent: 'space-between',
                gap: 12,
                marginBottom: 16,
              }}
            >
              <div>
                <h2 className="yk-h2">Карточка записи</h2>
                <div className="mono yk-muted" style={{ marginTop: 4 }}>
                  {selectedVisit.api_id}
                </div>
              </div>
              <StatusBadge
                label={selectedVisit.deleted ? 'Отменена' : 'Активна'}
                variant={selectedVisit.deleted ? 'neutral' : 'success'}
              />
            </div>

            <div
              style={{
                background: 'var(--yk-bg-page)',
                borderRadius: 'var(--yk-radius-inner)',
                padding: 16,
                display: 'flex',
                flexDirection: 'column',
                gap: 10,
                fontSize: 14,
                marginBottom: 20,
              }}
            >
              <div style={{ display: 'flex', justifyContent: 'space-between', gap: 12 }}>
                <span className="yk-muted">Клиент</span>
                <strong>{selectedVisit.client}</strong>
              </div>
              <div style={{ display: 'flex', justifyContent: 'space-between', gap: 12 }}>
                <span className="yk-muted">Услуга</span>
                <strong>{selectedVisit.service}</strong>
              </div>
              <div style={{ display: 'flex', justifyContent: 'space-between', gap: 12 }}>
                <span className="yk-muted">Время</span>
                <strong className="mono">{formatDateTime(selectedVisit.starts_at)}</strong>
              </div>
              <div style={{ display: 'flex', justifyContent: 'space-between', gap: 12 }}>
                <span className="yk-muted">Филиал</span>
                <span>{currentCompany?.title || data?.company_id}</span>
              </div>
            </div>

            <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 10 }}>
              <button
                type="button"
                className="yk-btn yk-btn-secondary"
                onClick={() => setSelectedVisit(null)}
              >
                Закрыть
              </button>
              {!selectedVisit.deleted && (
                <button
                  type="button"
                  className="yk-btn yk-btn-danger"
                  disabled={cancelling}
                  onClick={() => handleCancelVisit(selectedVisit)}
                >
                  {cancelling ? 'Отмена записи…' : 'Отменить запись'}
                </button>
              )}
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
