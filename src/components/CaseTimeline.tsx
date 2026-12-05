import type { Case } from '../api';
import { isPaidStatus } from '../utils/format';

interface StepItem {
  key: string;
  title: string;
  detail: string;
  state: 'done' | 'active' | 'pending' | 'failed';
}

export function CaseTimeline({ data }: { data: Case }) {
  const hasCancelled = data.events.some(
    (e) => e.kind === 'cancel' || e.kind === 'cancelled'
  ) || data.events.length > 0;
  const hasPool = data.pool.length > 0;
  const hasInvite = data.events.some(
    (e) => e.kind === 'open' || e.kind === 'invite'
  );
  const hasClientReply = data.events.some((e) => e.kind === 'client');
  const hasAgree =
    data.events.some((e) => e.kind === 'client' && e.reply_intent === 'agree') ||
    Boolean(data.winner) ||
    Boolean(data.payment_id);
  const hasPaymentLink = Boolean(data.link) || data.events.some((e) => e.kind === 'payment_link');
  const isPaid = isPaidStatus(data.paid);
  const isFinished =
    data.status === 'rebooked' ||
    data.status === 'won' ||
    data.status === 'expired' ||
    data.status === 'refund' ||
    data.status === 'review';

  const resultFailed = data.status === 'expired' || data.status === 'review' || data.status === 'refund';

  let resultDetail = 'Ожидает завершения';
  if (data.status === 'rebooked') resultDetail = 'Визит перенесён в YCLIENTS';
  else if (data.status === 'won') resultDetail = 'Учебная оплата завершена';
  else if (data.status === 'expired') resultDetail = 'Никто не успел занять слот';
  else if (data.status === 'refund') resultDetail = 'Создан возврат средств';
  else if (data.status === 'review') resultDetail = 'Требуется ручной разбор';

  const steps: StepItem[] = [
    {
      key: 'cancel',
      title: '1. Отмена записи',
      detail: hasCancelled ? 'Слот освобождён' : 'Ожидание',
      state: hasCancelled ? 'done' : 'active',
    },
    {
      key: 'pool',
      title: '2. Подбор клиента',
      detail: hasPool ? `В пуле: ${data.pool.length}` : 'Пул пуст',
      state: hasPool ? 'done' : data.status === 'expired' ? 'failed' : 'active',
    },
    {
      key: 'offer',
      title: '3. Предложение',
      detail: hasInvite ? `Отправлено (${data.dialogues.length})` : 'Не отправлено',
      state: hasInvite ? 'done' : hasPool ? 'active' : 'pending',
    },
    {
      key: 'reply',
      title: '4. Ответ',
      detail: hasClientReply ? 'Есть отклик' : hasInvite ? 'Ждём ответа' : '—',
      state: hasClientReply ? 'done' : hasInvite && !isFinished ? 'active' : 'pending',
    },
    {
      key: 'agree',
      title: '5. Согласие',
      detail: hasAgree ? (data.winner ? data.winner : 'Клиент согласен') : 'Нет согласия',
      state: hasAgree ? 'done' : hasClientReply && !isFinished ? 'active' : 'pending',
    },
    {
      key: 'payment',
      title: '6. Оплата',
      detail: isPaid
        ? `Оплачено (${data.amount})`
        : hasPaymentLink
          ? 'Ссылка отправлена'
          : 'Не выставлена',
      state: isPaid ? 'done' : hasPaymentLink ? 'active' : 'pending',
    },
    {
      key: 'result',
      title: '7. Результат',
      detail: resultDetail,
      state: isFinished ? (resultFailed ? 'failed' : 'done') : isPaid ? 'active' : 'pending',
    },
  ];

  return (
    <div className="pipeline-track" aria-label="Этапы обработки дела">
      {steps.map((step) => (
        <div key={step.key} className={`pipeline-step ${step.state}`}>
          <span
            style={{
              fontSize: 12,
              fontWeight: 700,
              color:
                step.state === 'done'
                  ? 'var(--yk-success)'
                  : step.state === 'active'
                    ? 'var(--yk-action-primary)'
                    : step.state === 'failed'
                      ? 'var(--yk-alert)'
                      : 'var(--yk-text-muted)',
            }}
          >
            {step.title}
          </span>
          <span style={{ fontSize: 13, fontWeight: 500, color: 'var(--yk-text-primary)' }}>
            {step.detail}
          </span>
        </div>
      ))}
    </div>
  );
}
