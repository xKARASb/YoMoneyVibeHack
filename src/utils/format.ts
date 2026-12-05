export type BadgeVariant = 'success' | 'warning' | 'alert' | 'brand' | 'neutral';

const CASE_STATUS_MAP: Record<string, { label: string; variant: BadgeVariant }> = {
  open: { label: 'Открыто', variant: 'brand' },
  won: { label: 'Учебная оплата', variant: 'success' },
  rebooked: { label: 'Перенесено', variant: 'success' },
  expired: { label: 'Тишина', variant: 'neutral' },
  refund: { label: 'Возврат', variant: 'warning' },
  review: { label: 'Требует разбора', variant: 'alert' },
};

const PAYMENT_STATUS_MAP: Record<string, { label: string; variant: BadgeVariant }> = {
  pending: { label: 'Ожидает оплаты', variant: 'warning' },
  succeeded: { label: 'Оплачено', variant: 'success' },
  'demo-paid': { label: 'Оплачено (демо)', variant: 'success' },
  canceled: { label: 'Отменено', variant: 'alert' },
};

const APPOINTMENT_STATUS_MAP: Record<string, { label: string; variant: BadgeVariant }> = {
  booked: { label: 'Запись активна', variant: 'brand' },
  cancelled: { label: 'Отменена', variant: 'neutral' },
  rebooked: { label: 'Перенесена', variant: 'success' },
};

const EVENT_KIND_MAP: Record<string, { label: string; variant: BadgeVariant }> = {
  cancel: { label: 'Отмена записи', variant: 'alert' },
  cancelled: { label: 'Отмена записи', variant: 'alert' },
  open: { label: 'Приглашение клиенту', variant: 'brand' },
  invite: { label: 'Приглашение клиенту', variant: 'brand' },
  client: { label: 'Ответ клиента', variant: 'neutral' },
  agent: { label: 'Ответ AI-агента', variant: 'brand' },
  payment_link: { label: 'Ссылка на предоплату', variant: 'warning' },
  paid: { label: 'Предоплата получена', variant: 'success' },
  rebooked: { label: 'Визит перенесён', variant: 'success' },
  slot_gone: { label: 'Слот уже занят', variant: 'neutral' },
  expired: { label: 'Время истекло', variant: 'neutral' },
  refund: { label: 'Создан возврат', variant: 'warning' },
  review: { label: 'Передано на разбор', variant: 'alert' },
};

const INTENT_MAP: Record<string, string> = {
  agree: 'Согласие',
  decline: 'Отказ',
  question: 'Вопрос',
  unclear: 'Неясный ответ',
};

const CHANNEL_MAP: Record<string, string> = {
  telegram: 'Telegram',
  email: 'Email',
  web: 'Веб-чат',
  sms: 'SMS',
};

export function getCaseStatusMeta(status: string) {
  return CASE_STATUS_MAP[status] ?? { label: status, variant: 'neutral' as BadgeVariant };
}

export function getCaseStatusMetaByLabel(label: string) {
  const found = Object.values(CASE_STATUS_MAP).find(
    (item) => item.label.toLowerCase() === label.toLowerCase()
  );
  return found ?? { label, variant: 'neutral' as BadgeVariant };
}

/** Backend statuses that mean the deposit was accepted. `demo-paid` keeps its hyphen. */
export function isPaidStatus(status: string | null | undefined): boolean {
  return status === 'succeeded' || status === 'demo-paid';
}

export function getPaymentStatusMeta(status: string | null) {
  if (!status) return { label: 'Не выставлен', variant: 'neutral' as BadgeVariant };
  return PAYMENT_STATUS_MAP[status] ?? { label: status, variant: 'neutral' as BadgeVariant };
}

export function getAppointmentStatusMeta(status: string) {
  return APPOINTMENT_STATUS_MAP[status] ?? { label: status, variant: 'neutral' as BadgeVariant };
}

export function getEventKindMeta(kind: string) {
  return EVENT_KIND_MAP[kind] ?? { label: kind, variant: 'neutral' as BadgeVariant };
}

export function formatIntent(intent: string | null): string | null {
  if (!intent) return null;
  return INTENT_MAP[intent] ?? intent;
}

export function formatSource(source: string | null): string | null {
  if (!source) return null;
  if (source === 'local') return 'Локальные правила';
  if (source === 'gigachat') return 'GigaChat';
  return source;
}

export function formatChannel(channel: string | null): string {
  if (!channel) return 'Система';
  return CHANNEL_MAP[channel] ?? channel;
}

export function formatTime(iso: string): string {
  if (!iso) return '—';
  const match = iso.match(/T(\d{2}:\d{2})/);
  return match ? match[1] : iso;
}

export function formatDateTime(iso: string): string {
  if (!iso) return '—';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleString('ru-RU', {
    day: '2-digit',
    month: 'short',
    hour: '2-digit',
    minute: '2-digit',
  });
}

export function formatShortId(id: string): string {
  if (id.length <= 14) return id;
  return `${id.slice(0, 8)}…${id.slice(-4)}`;
}
