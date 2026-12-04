import React from 'react';
import { useReportSub } from '../screenContext';
import HubTabs from '../components/ui/HubTabs';
import Spinner from '../components/ui/Spinner';
import { ErrorBoundary } from '../components/ErrorBoundary';

const ProvidersScreen = React.lazy(() => import('./ProvidersScreen'));
const ControlsScreen = React.lazy(() => import('./ControlsScreen'));
const ScheduledTasksScreen = React.lazy(() => import('./ScheduledTasksScreen'));
const GovernanceScreen = React.lazy(() => import('./GovernanceScreen'));
const AdminScreen = React.lazy(() => import('./AdminScreen'));
const DoctorScreen = React.lazy(() => import('./DoctorScreen'));
const GitHubScreen = React.lazy(() => import('./GitHubScreen'));
const LoopsScreen = React.lazy(() => import('./LoopsScreen'));
const SkillsScreen = React.lazy(() => import('./SkillsScreen'));

/**
 * SettingsHub — every technical surface behind one door.
 *
 * Absorbs eight former top-level nav items (Providers, Controls, Governance,
 * Admin, Doctor, GitHub, Loops, Skills). Everyday screens stay plain-language;
 * model IDs, config keys, tokens and policy live here only. Per-section access
 * matches what each screen enforced before the move: the four admin sections
 * were admin-gated as nav items, the other four were open to every user.
 */
const SECTIONS = [
  { id: 'providers', label: 'AI models & providers', adminOnly: true },
  { id: 'controls', label: 'Platform controls', adminOnly: true },
  { id: 'scheduled', label: 'Scheduled tasks', adminOnly: true },
  { id: 'governance', label: 'Safety & approvals', adminOnly: true },
  { id: 'admin', label: 'People & access', adminOnly: true },
  { id: 'doctor', label: 'System health' },
  { id: 'github', label: 'Code & GitHub' },
  { id: 'loops', label: 'Automations' },
  { id: 'skills', label: 'Skills' },
];

export default function SettingsHub({ initialSection, isAdmin, onNavigate }) {
  const visible = SECTIONS.filter(s => !s.adminOnly || isAdmin);
  const fallback = isAdmin ? 'providers' : 'doctor';
  const [section, setSection] = React.useState(
    visible.some(s => s.id === initialSection) ? initialSection : fallback
  );
  useReportSub('settings', section);
  return (
    <div>
      <HubTabs tabs={visible} active={section} onChange={setSection} label="Settings sections" />
      <ErrorBoundary resetKey={section}>
      <React.Suspense fallback={<Spinner center />}>
        {section === 'providers' && <ProvidersScreen />}
        {section === 'controls' && <ControlsScreen />}
        {section === 'scheduled' && <ScheduledTasksScreen />}
        {section === 'governance' && <GovernanceScreen />}
        {section === 'admin' && <AdminScreen />}
        {section === 'doctor' && <DoctorScreen onNavigate={onNavigate} />}
        {section === 'github' && <GitHubScreen />}
        {section === 'loops' && <LoopsScreen />}
        {section === 'skills' && <SkillsScreen />}
      </React.Suspense>
      </ErrorBoundary>
    </div>
  );
}
