import React from 'react';
import { useReportSub } from '../screenContext';
import HubTabs from '../components/ui/HubTabs';
import Spinner from '../components/ui/Spinner';
import { ErrorBoundary } from '../components/ErrorBoundary';

const CompanyScreen = React.lazy(() => import('./CompanyScreen'));
const AgentsScreen = React.lazy(() => import('./AgentsScreen'));
const KnowledgeScreen = React.lazy(() => import('./KnowledgeScreen'));
const OnboardingScreen = React.lazy(() => import('./OnboardingScreen'));
const ExecutiveAdvisoryScreen = React.lazy(() => import('./ExecutiveAdvisoryScreen'));

const PaidAuditsScreen = React.lazy(() => import('./PaidAuditsScreen'));

const ALL_TABS = [
  { id: 'overview', label: 'Overview' },
  { id: 'team', label: 'Your team' },
  { id: 'advisory', label: 'C-Suite' },
  { id: 'knowledge', label: 'Knowledge' },
  { id: 'audits', label: 'Paid audits', adminOnly: true },
  { id: 'setup', label: 'Setup' },
];

/**
 * CompanyHub — one company context.
 *
 * Absorbs the former Company, Agents, Knowledge and Onboarding nav items:
 * the same business, its systems, its specialist team and its knowledge were
 * spread over four destinations (with the company selector and graph
 * duplicated between them). Setup is a tab here, not a permanent nav entry.
 */
export default function CompanyHub({ initialTab, onNavigate, isAdmin }) {
  const TABS = ALL_TABS.filter(t => isAdmin || !t.adminOnly);
  const [chosen, setTab] = React.useState(initialTab);
  // Derived, not stored: on a direct link the admin role arrives after the first render.
  const tab = TABS.some(t => t.id === chosen) ? chosen : 'overview';
  useReportSub('company', tab);
  return (
    <div>
      <HubTabs tabs={TABS} active={tab} onChange={setTab} />
      <ErrorBoundary resetKey={tab}>
      <React.Suspense fallback={<Spinner center />}>
        {tab === 'overview' && <CompanyScreen />}
        {tab === 'team' && (
          <AgentsScreen
            onNavigateToChat={() => onNavigate('assistant')}
            onNavigateToTasks={() => onNavigate('work')}
          />
        )}
        {tab === 'advisory' && <ExecutiveAdvisoryScreen isAdmin={isAdmin} />}
        {tab === 'knowledge' && <KnowledgeScreen />}
        {tab === 'audits' && <PaidAuditsScreen onOpenSettings={() => onNavigate('controls')} />}
        {tab === 'setup' && <OnboardingScreen onComplete={() => setTab('overview')} isAdmin={isAdmin} />}
      </React.Suspense>
      </ErrorBoundary>
    </div>
  );
}
