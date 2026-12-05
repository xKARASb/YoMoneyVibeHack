import { useCallback, useEffect, useState } from 'react';
import { health } from './api';
import { AppHeader } from './components/AppHeader';
import { AdminDashboard } from './pages/AdminDashboard';
import { CaseDetailPage } from './pages/CaseDetailPage';
import { YclientsEmulatorPage } from './pages/YclientsEmulatorPage';

function getLocationState() {
  return {
    pathname: window.location.pathname,
    search: window.location.search,
  };
}

export function App() {
  const [loc, setLoc] = useState(getLocationState);
  const [backendHealthy, setBackendHealthy] = useState<boolean | null>(null);

  useEffect(() => {
    const onPopState = () => setLoc(getLocationState());
    window.addEventListener('popstate', onPopState);
    return () => window.removeEventListener('popstate', onPopState);
  }, []);

  useEffect(() => {
    let active = true;
    const check = async () => {
      const ok = await health();
      if (active) setBackendHealthy(ok);
    };
    check();
    const timer = setInterval(check, 15000);
    return () => {
      active = false;
      clearInterval(timer);
    };
  }, []);

  const navigate = useCallback((to: string) => {
    window.history.pushState({}, '', to);
    setLoc(getLocationState());
    window.scrollTo({ top: 0, behavior: 'smooth' });
  }, []);

  const caseMatch = loc.pathname.match(/^\/admin\/cases\/([^/]+)\/?$/);

  let content: React.ReactNode;
  if (loc.pathname.startsWith('/yclients')) {
    content = <YclientsEmulatorPage search={loc.search} onNavigate={navigate} />;
  } else if (caseMatch) {
    content = (
      <CaseDetailPage
        caseId={decodeURIComponent(caseMatch[1])}
        onNavigate={navigate}
      />
    );
  } else {
    content = <AdminDashboard onNavigate={navigate} backendHealthy={backendHealthy} />;
  }

  return (
    <div className="app-shell">
      <AppHeader
        route={loc.pathname}
        onNavigate={navigate}
        backendHealthy={backendHealthy}
      />
      <main className="app-main">{content}</main>
    </div>
  );
}
