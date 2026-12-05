import { useCallback, useEffect, useState } from 'react';
import {
  adminOverview,
  appointments,
  cancelAppointment,
  getCase,
  startTestPayment,
  type AdminOverview,
  type Appointment,
  type Case,
} from '../api';
import { StatusBadge } from '../components/StatusBadge';
import {
  formatDateTime,
  formatShortId,
  getAppointmentStatusMeta,
  getCaseStatusMeta,
  getCaseStatusMetaByLabel,
  getPaymentStatusMeta,
} from '../utils/format';

interface AdminDashboardProps {
  onNavigate: (path: string) => void;
  backendHealthy: boolean | null;
}

type CaseFilter = 'all' | 'open' | 'success' | 'attention';

export function AdminDashboard({ onNavigate, backendHealthy }: AdminDashboardProps) {
  const [overview, setOverview] = useState<AdminOverview | null>(null);
  const [caseDetails, setCaseDetails] = useState<Record<string, Case>>({});
  const [allAppointments, setAllAppointments] = useState<Appointment[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [busyId, setBusyId] = useState<string | null>(null);
  const [filter, setFilter] = useState<CaseFilter>('all');

  const loadData = useCallback(async () => {
    setError(null);
    try {
      const [ov, appts] = await Promise.all([adminOverview(), appointments()]);
      setOverview(ov);
      setAllAppointments(appts);

      const recent = ov.cases.slice(0, 15);
      const detailsEntries = await Promise.all(
        recent.map(async (row) => {
          try {
            const detail = await getCase(row.id);
            return [row.id, detail] as const;
          } catch {
            return null;
          }
        })
      );
      const map: Record<string, Case> = {};
      for (const entry of detailsEntries) {
        if (entry) map[entry[0]] = entry[1];
      }
      setCaseDetails(map);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Не удалось загрузить данные админки');
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    loadData();
  }, [loadData]);

  async function handleCancelFreed(appointmentId: string) {
    setBusyId(appointmentId);
    setError(null);
    try {
      const res = await cancelAppointment(appointmentId);
      await loadData();
      if (res.case_id) {
        onNavigate(`/admin/cases/${encodeURIComponent(res.case_id)}`);
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Ошибка при отмене записи');
    } finally {
      setBusyId(null);
    }
  }

  async function handleTestPayment() {
    setBusyId('test-payment');
    setError(null);
    try {
      const newCaseId = await startTestPayment();
      await loadData();
      if (newCaseId) {
        onNavigate(`/admin/cases/${encodeURIComponent(newCaseId)}`);
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Не удалось запустить тест оплаты');
    } finally {
      setBusyId(null);
    }
  }

  const totalCases = overview?.cases.length ?? 0;
  const openCases = overview?.cases.filter((c) => {
    const d = caseDetails[c.id];
    return d ? d.status === 'open' : c.statusLabel.toLowerCase() === 'открыто';
  }).length ?? 0;
  const rebookedCases = overview?.cases.filter((c) => {
    const d = caseDetails[c.id];
    return d
      ? d.status === 'rebooked' || d.status === 'won'
      : c.statusLabel.toLowerCase() === 'перенесено' || c.statusLabel.toLowerCase() === 'учебная оплата';
  }).length ?? 0;
  const bookedFreedCount =
    overview?.freedSlots.filter((s) => s.status === 'booked').length ?? 0;

  const filteredCases = (overview?.cases ?? []).filter((row) => {
    const detail = caseDetails[row.id];
    const status = detail?.status;
    if (filter === 'open') return status === 'open' || row.statusLabel.toLowerCase() === 'открыто';
    if (filter === 'success') {
      return (
        status === 'rebooked' ||
        status === 'won' ||
        row.statusLabel.toLowerCase() === 'перенесено' ||
        row.statusLabel.toLowerCase() === 'учебная оплата'
      );
    }
    if (filter === 'attention') {
      return status === 'review' || status === 'refund' || status === 'expired';
    }
    return true;
  });

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 24 }}>
      {/* Page Title & Quick Actions */}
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
          <h1 className="yk-h1">Обзор бизнеса и дел</h1>
          <p className="yk-muted" style={{ marginTop: 6, fontSize: 14 }}>
            AI-агент автоматически заполняет отменённые окна в расписании через диалог и предоплату ЮKassa.
          </p>
        </div>

        <div style={{ display: 'flex', gap: 10, flexWrap: 'wrap' }}>
          <button type="button" className="yk-btn yk-btn-outline" onClick={loadData} disabled={loading}>
            Обновить
          </button>
          <button
            type="button"
            className="yk-btn yk-btn-secondary"
            onClick={() => onNavigate('/yclients/?company_id=88001&date=2026-12-05')}
          >
            Открыть YCLIENTS
          </button>
          {overview?.testPaymentsEnabled && (
            <button
              type="button"
              className="yk-btn yk-btn-payment"
              onClick={handleTestPayment}
              disabled={busyId === 'test-payment'}
            >
              {busyId === 'test-payment' ? 'Запуск…' : 'Начать тест оплаты'}
            </button>
          )}
        </div>
      </div>

      {error && (
        <div
          className="yk-card yk-card-compact"
          style={{
            borderColor: 'rgba(240, 0, 0, 0.25)',
            background: 'var(--yk-alert-bg)',
            color: 'var(--yk-alert)',
            fontWeight: 500,
          }}
        >
          {error}
        </div>
      )}

      {/* KPI Cards */}
      <div className="kpi-grid">
        <div className="yk-card yk-card-compact">
          <div className="yk-muted">Активные дела</div>
          <div className="mono" style={{ fontSize: 28, fontWeight: 700, marginTop: 6 }}>
            {loading ? '—' : openCases}
          </div>
          <div className="yk-muted" style={{ marginTop: 4 }}>
            Всего дел в журнале: {totalCases}
          </div>
        </div>

        <div className="yk-card yk-card-compact">
          <div className="yk-muted">Успешно перенесено</div>
          <div
            className="mono"
            style={{ fontSize: 28, fontWeight: 700, marginTop: 6, color: 'var(--yk-success)' }}
          >
            {loading ? '—' : rebookedCases}
          </div>
          <div className="yk-muted" style={{ marginTop: 4 }}>
            Слот закрыт с предоплатой
          </div>
        </div>

        <div className="yk-card yk-card-compact">
          <div className="yk-muted">Окна под наблюдением</div>
          <div className="mono" style={{ fontSize: 28, fontWeight: 700, marginTop: 6 }}>
            {loading ? '—' : bookedFreedCount}
          </div>
          <div className="yk-muted" style={{ marginTop: 4 }}>
            Всего записей в базе: {allAppointments.length}
          </div>
        </div>

        <div className="yk-card yk-card-compact">
          <div className="yk-muted">Статус интеграций</div>
          <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6, marginTop: 10 }}>
            <StatusBadge
              label={backendHealthy ? 'API Раньше' : 'API недоступен'}
              variant={backendHealthy ? 'success' : 'alert'}
            />
            <StatusBadge label="YCLIENTS" variant="brand" />
            <StatusBadge label="ЮKassa" variant="brand" />
            <StatusBadge label="AI-агент" variant="brand" />
          </div>
        </div>
      </div>

      {/* Cases List */}
      <section className="yk-card" style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
        <div
          style={{
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'space-between',
            gap: 12,
            flexWrap: 'wrap',
          }}
        >
          <div>
            <h2 className="yk-h2">Дела по отменённым слотам</h2>
            <div className="yk-muted" style={{ marginTop: 2 }}>
              Нажмите на дело, чтобы увидеть цепочку подбора, диалоги с клиентами и статус предоплаты.
            </div>
          </div>

          <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap' }}>
            {(
              [
                ['all', 'Все'],
                ['open', 'Открытые'],
                ['success', 'Перенесённые'],
                ['attention', 'Разбор / Возвраты'],
              ] as [CaseFilter, string][]
            ).map(([key, label]) => (
              <button
                key={key}
                type="button"
                className={`yk-btn ${filter === key ? 'yk-btn-master' : 'yk-btn-outline'}`}
                style={{ height: 32, fontSize: 13, padding: '0 12px' }}
                onClick={() => setFilter(key)}
              >
                {label}
              </button>
            ))}
          </div>
        </div>

        {loading ? (
          <div className="yk-muted" style={{ padding: '20px 0' }}>
            Загрузка дел…
          </div>
        ) : filteredCases.length === 0 ? (
          <div className="yk-callout">
            <div style={{ fontWeight: 600 }}>Дел пока нет</div>
            <div className="yk-muted" style={{ marginTop: 4 }}>
              Отмените любую запись в эмуляторе YCLIENTS или в таблице слотов ниже — AI-агент сразу откроет дело.
            </div>
          </div>
        ) : (
          <div className="yk-table-wrap">
            <table className="yk-table">
              <thead>
                <tr>
                  <th>Дело</th>
                  <th>Бизнес и услуга</th>
                  <th>Слот</th>
                  <th>Аванс / Оплата</th>
                  <th>Статус</th>
                  <th>Победитель</th>
                  <th></th>
                </tr>
              </thead>
              <tbody>
                {filteredCases.map((row) => {
                  const detail = caseDetails[row.id];
                  const statusMeta = detail
                    ? getCaseStatusMeta(detail.status)
                    : getCaseStatusMetaByLabel(row.statusLabel);
                  const payMeta = detail ? getPaymentStatusMeta(detail.paid) : null;

                  return (
                    <tr
                      key={row.id}
                      style={{ cursor: 'pointer' }}
                      onClick={() => onNavigate(`/admin/cases/${encodeURIComponent(row.id)}`)}
                    >
                      <td>
                        <span className="mono" style={{ fontWeight: 600, color: 'var(--yk-text-link)' }}>
                          {formatShortId(row.id)}
                        </span>
                      </td>
                      <td>
                        <div style={{ fontWeight: 600 }}>{row.business}</div>
                        {detail && (
                          <div className="yk-muted">
                            {detail.service} · {detail.service_price}
                          </div>
                        )}
                      </td>
                      <td>
                        <span className="mono" style={{ fontSize: 13 }}>
                          {detail ? formatDateTime(detail.slot) : '—'}
                        </span>
                      </td>
                      <td>
                        {detail ? (
                          <div style={{ display: 'flex', flexDirection: 'column', gap: 4, alignItems: 'flex-start' }}>
                            <span className="mono" style={{ fontWeight: 600, fontSize: 13 }}>
                              {detail.amount}
                            </span>
                            {payMeta && <StatusBadge label={payMeta.label} variant={payMeta.variant} />}
                          </div>
                        ) : (
                          '—'
                        )}
                      </td>
                      <td>
                        <StatusBadge label={statusMeta.label} variant={statusMeta.variant} />
                      </td>
                      <td>{detail?.winner || row.winner || '—'}</td>
                      <td style={{ textAlign: 'right' }}>
                        <button
                          type="button"
                          className="yk-btn yk-btn-outline"
                          style={{ height: 32, fontSize: 13 }}
                          onClick={(e) => {
                            e.stopPropagation();
                            onNavigate(`/admin/cases/${encodeURIComponent(row.id)}`);
                          }}
                        >
                          Открыть →
                        </button>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </section>

      {/* Freed Slots & Refunds */}
      <div className="two-col-grid">
        <section className="yk-card" style={{ display: 'flex', flexDirection: 'column', gap: 14 }}>
          <div>
            <h2 className="yk-h2">Целевые слоты (YCLIENTS)</h2>
            <div className="yk-muted" style={{ marginTop: 2 }}>
              Отмена слота запускает рассылку приглашений подходящим клиентам из базы.
            </div>
          </div>

          <div className="yk-table-wrap">
            <table className="yk-table">
              <thead>
                <tr>
                  <th>Бизнес</th>
                  <th>Клиент</th>
                  <th>Начало</th>
                  <th>Статус</th>
                  <th></th>
                </tr>
              </thead>
              <tbody>
                {(overview?.freedSlots ?? []).map((slot, idx) => {
                  const statusMeta = getAppointmentStatusMeta(slot.status);
                  return (
                    <tr key={`${slot.business}-${slot.startsAt}-${idx}`}>
                      <td style={{ fontWeight: 600 }}>{slot.business}</td>
                      <td>{slot.client}</td>
                      <td>
                        <span className="mono" style={{ fontSize: 13 }}>
                          {formatDateTime(slot.startsAt)}
                        </span>
                      </td>
                      <td>
                        <StatusBadge label={statusMeta.label} variant={statusMeta.variant} />
                      </td>
                      <td style={{ textAlign: 'right' }}>
                        {slot.status === 'booked' && slot.appointmentId && (
                          <button
                            type="button"
                            className="yk-btn yk-btn-danger"
                            style={{ height: 32, fontSize: 13 }}
                            disabled={busyId === slot.appointmentId}
                            onClick={() => handleCancelFreed(slot.appointmentId!)}
                          >
                            {busyId === slot.appointmentId ? 'Отмена…' : 'Отменить запись'}
                          </button>
                        )}
                      </td>
                    </tr>
                  );
                })}
                {!loading && (overview?.freedSlots.length ?? 0) === 0 && (
                  <tr>
                    <td colSpan={5} className="yk-muted">
                      Нет целевых слотов
                    </td>
                  </tr>
                )}
              </tbody>
            </table>
          </div>
        </section>

        <section className="yk-card" style={{ display: 'flex', flexDirection: 'column', gap: 14 }}>
          <div>
            <h2 className="yk-h2">Случаи возврата</h2>
            <div className="yk-muted" style={{ marginTop: 2 }}>
              Возврат оформляется администратором в кабинете ЮKassa или по API при конфликте слота.
            </div>
          </div>

          {(overview?.refunds.length ?? 0) === 0 ? (
            <div className="yk-callout">
              <div style={{ fontWeight: 600 }}>Возвратов нет</div>
              <div className="yk-muted" style={{ marginTop: 4 }}>
                Все оплаты прошли без конфликтов времени.
              </div>
            </div>
          ) : (
            <div className="yk-table-wrap">
              <table className="yk-table">
                <thead>
                  <tr>
                    <th>Платёж</th>
                    <th>Клиент</th>
                    <th>Сумма</th>
                    <th>Причина</th>
                  </tr>
                </thead>
                <tbody>
                  {overview?.refunds.map((ref) => (
                    <tr key={ref.paymentId}>
                      <td className="mono" style={{ fontSize: 12 }}>
                        {formatShortId(ref.paymentId)}
                      </td>
                      <td>{ref.client}</td>
                      <td className="mono" style={{ fontWeight: 600 }}>
                        {ref.amount}
                      </td>
                      <td>{ref.reason}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </section>
      </div>
    </div>
  );
}
