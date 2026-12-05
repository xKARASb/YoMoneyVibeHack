import { StatusBadge } from './StatusBadge';

interface AppHeaderProps {
  route: string;
  onNavigate: (path: string) => void;
  backendHealthy: boolean | null;
}

export function AppHeader({ route, onNavigate, backendHealthy }: AppHeaderProps) {
  const isAdmin = route.startsWith('/admin') || route === '/';
  const isYclients = route.startsWith('/yclients');

  return (
    <header className="yk-header">
      <div className="yk-header-inner">
        <div style={{ display: 'flex', alignItems: 'center', gap: 24, flexWrap: 'wrap' }}>
          <a
            href="/admin"
            className="yk-brand"
            onClick={(e) => {
              e.preventDefault();
              onNavigate('/admin');
            }}
          >
            <span className="yk-brand-mark">Р</span>
            <span>Раньше</span>
            <span className="yk-brand-sub">ЮKassa × YCLIENTS</span>
          </a>

          <nav className="yk-nav" aria-label="Основная навигация">
            <a
              href="/admin"
              className={`yk-nav-link ${isAdmin ? 'active' : ''}`}
              onClick={(e) => {
                e.preventDefault();
                onNavigate('/admin');
              }}
            >
              Панель управления
            </a>
            <a
              href="/yclients/?company_id=88001&date=2026-12-05"
              className={`yk-nav-link ${isYclients ? 'active' : ''}`}
              onClick={(e) => {
                e.preventDefault();
                onNavigate('/yclients/?company_id=88001&date=2026-12-05');
              }}
            >
              Эмулятор YCLIENTS
            </a>
          </nav>
        </div>

        <div className="yk-header-right">
          {backendHealthy === true && (
            <StatusBadge label="Сервис активен" variant="success" />
          )}
          {backendHealthy === false && (
            <StatusBadge label="Нет связи с backend" variant="alert" />
          )}
          {backendHealthy === null && (
            <StatusBadge label="Проверка связи…" variant="neutral" />
          )}
        </div>
      </div>
    </header>
  );
}
