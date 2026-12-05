export interface Visit {
  id: number;
  staff_id: number;
  client: string;
  service: string;
  starts_at: string;
  deleted: boolean;
  api_id: string;
}

export interface ApiLogEntry {
  id: number;
  at: string;
  direction: 'in' | 'out' | string;
  method: string;
  path: string;
  status: number;
  headers: Record<string, unknown>;
  body: unknown;
}

export interface Feed {
  company_id: number;
  date: string;
  companies: { id: number; title: string }[];
  records: Visit[];
  log: ApiLogEntry[];
  board_html: string;
  log_html?: string;
}

export interface Appointment {
  id: string;
  business_id: string;
  kind?: string;
  business_name: string;
  client_id?: string;
  client_name?: string;
  service_id?: string;
  specialist: string;
  role: string;
  starts_at: string;
  status: string;
}

export interface CaseEvent {
  kind: string;
  client_id: string | null;
  client_name: string | null;
  channel: string | null;
  mode: string | null;
  text: string;
  reply_intent: string | null;
  reply_source: string | null;
}

export interface CaseDialogue {
  id: string;
  client_id: string;
  client_name: string;
  channel: string;
  link: string;
}

export interface CaseRefund {
  id: string;
  payment_id: string;
  amount: string;
  currency: string;
  reason: string;
  status: string;
}

export interface Case {
  case_id: string;
  status: string;
  business_id: string;
  business_name: string;
  kind: string;
  schedule: string;
  service: string;
  service_price: string;
  deposit_rate: string;
  amount: string;
  slot: string;
  pool: { client_id: string; client_name: string }[];
  dialogues: CaseDialogue[];
  excluded: { name: string; reason: string }[];
  declined: string[];
  winner: string | null;
  payment_mode: string | null;
  paid: string | null;
  link: string | null;
  payment_id: string | null;
  refunds: CaseRefund[];
  told_slot_gone: string[];
  events: CaseEvent[];
}

export interface AdminCaseRow {
  id: string;
  business: string;
  statusLabel: string;
  winner: string;
}

export interface AdminFreedSlotRow {
  business: string;
  client: string;
  startsAt: string;
  status: string;
  appointmentId: string | null;
}

export interface AdminRefundRow {
  paymentId: string;
  client: string;
  amount: string;
  reason: string;
}

export interface AdminOverview {
  cases: AdminCaseRow[];
  freedSlots: AdminFreedSlotRow[];
  refunds: AdminRefundRow[];
  testPaymentsEnabled: boolean;
}

export interface ChatMessageResponse {
  dialogue_id?: string;
  reply?: string;
  intent?: string | null;
  payment_id?: string | null;
  confirmation_url?: string | null;
}

async function request(path: string, options?: RequestInit) {
  const result = await fetch(path, { cache: 'no-store', ...options });
  if (!result.ok) {
    let detail = `Сервис вернул ошибку ${result.status}`;
    try {
      const data = await result.json();
      if (data?.detail) detail = String(data.detail);
    } catch {
      // ignore non-json error
    }
    throw new Error(detail);
  }
  return result;
}

async function json<T>(path: string, options?: RequestInit): Promise<T> {
  return (await request(path, options)).json();
}

export const health = async (): Promise<boolean> => {
  try {
    const data = await json<{ status: string }>('/service/health');
    return data.status === 'ok';
  } catch {
    return false;
  }
};

export const appointments = async (): Promise<Appointment[]> => {
  const data = await json<{ appointments: Appointment[] }>('/service/yclients/appointments');
  return data.appointments;
};

export const getCase = (id: string): Promise<Case> =>
  json<Case>('/service/cases/' + encodeURIComponent(id));

export const feed = (query: string): Promise<Feed> =>
  json<Feed>('/journal-api/journal/feed?' + query);

export async function adminOverview(): Promise<AdminOverview> {
  const htmlText = await (await request('/service/admin')).text();
  const doc = new DOMParser().parseFromString(htmlText, 'text/html');

  const cases: AdminCaseRow[] = Array.from(
    doc.querySelectorAll<HTMLAnchorElement>('tr a[href^="/admin/cases/"]'),
    (a) => {
      const cells = a.closest('tr')!.cells;
      return {
        id: a.pathname.split('/').pop()!,
        business: cells[1]?.textContent?.trim() || '',
        statusLabel: cells[2]?.textContent?.trim() || '',
        winner: cells[3]?.textContent?.trim() || '—',
      };
    }
  ).reverse();

  const tables = Array.from(doc.querySelectorAll('table'));
  const slotsTable = tables[0];
  const freedSlots: AdminFreedSlotRow[] = slotsTable
    ? Array.from(slotsTable.querySelectorAll('tr'))
        .slice(1)
        .map((tr) => {
          const cells = tr.cells;
          const form = tr.querySelector<HTMLFormElement>('form[action*="/cancel"]');
          const action = form?.getAttribute('action') || '';
          const match = action.match(/\/yclients\/appointments\/([^/]+)\/cancel/);
          return {
            business: cells[0]?.textContent?.trim() || '',
            client: cells[1]?.textContent?.trim() || '',
            startsAt: cells[2]?.textContent?.trim() || '',
            status: cells[3]?.textContent?.trim() || '',
            appointmentId: match ? decodeURIComponent(match[1]) : null,
          };
        })
    : [];

  const refundsTable = tables.length >= 3 ? tables[2] : null;
  const refunds: AdminRefundRow[] = refundsTable
    ? Array.from(refundsTable.querySelectorAll('tr'))
        .slice(1)
        .map((tr) => {
          const cells = tr.cells;
          return {
            paymentId: cells[0]?.textContent?.trim() || '',
            client: cells[1]?.textContent?.trim() || '',
            amount: cells[2]?.textContent?.trim() || '',
            reason: cells[3]?.textContent?.trim() || '',
          };
        })
    : [];

  const testPaymentsEnabled = Boolean(doc.querySelector('form[action="/admin/test-payment"]'));

  return { cases, freedSlots, refunds, testPaymentsEnabled };
}

export const cases = async () => (await adminOverview()).cases;

export async function cancelAppointment(appointmentId: string): Promise<{ case_id: string }> {
  return json<{ case_id: string }>(
    `/service/yclients/appointments/${encodeURIComponent(appointmentId)}/cancel`,
    { method: 'POST' }
  );
}

export async function confirmPayment(paymentId: string): Promise<{ case_id: string }> {
  return json<{ case_id: string }>(
    `/service/payments/${encodeURIComponent(paymentId)}/confirm`,
    { method: 'POST' }
  );
}

export async function expireCase(caseId: string): Promise<Case> {
  return json<Case>(`/service/cases/${encodeURIComponent(caseId)}/expire`, {
    method: 'POST',
  });
}

export async function sendChatMessage(
  dialogueId: string,
  text: string
): Promise<ChatMessageResponse> {
  return json<ChatMessageResponse>(
    `/service/chat/${encodeURIComponent(dialogueId)}/messages`,
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ text }),
    }
  );
}

export async function startTestPayment(): Promise<string | null> {
  const res = await fetch('/service/admin/test-payment', {
    method: 'POST',
    redirect: 'manual',
  });
  if (res.type === 'opaqueredirect') {
    // Browser hides Location on opaqueredirect; fallback by fetching latest case
    const overview = await adminOverview();
    return overview.cases[0]?.id ?? null;
  }
  if (!res.ok) throw new Error('Не удалось запустить тест оплаты');
  return null;
}

export async function cancel(company: number, visit: number, date: string) {
  const res = await fetch(
    `/journal-api/journal/cancel/${company}/${visit}?date=${encodeURIComponent(date)}`,
    { method: 'POST', redirect: 'manual' }
  );
  if (res.type !== 'opaqueredirect' && !res.ok) {
    throw new Error('Не удалось отменить запись');
  }
}

export async function findRelatedCaseByVisit(
  businessName: string,
  startsAt: string
): Promise<string | null> {
  const overview = await adminOverview();
  const candidates = overview.cases.filter(
    (row) => !businessName || row.business === businessName
  );
  for (const row of candidates.slice(0, 8)) {
    try {
      const detail = await getCase(row.id);
      if (detail.slot === startsAt) {
        return detail.case_id;
      }
    } catch {
      // skip
    }
  }
  return candidates[0]?.id ?? null;
}

export function parseStaffFromBoardHtml(boardHtml: string): string[] {
  const doc = new DOMParser().parseFromString(boardHtml, 'text/html');
  return Array.from(doc.querySelectorAll('thead th')).map(
    (th) => th.textContent?.trim() || 'Мастер'
  );
}
