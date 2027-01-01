/** The Paid audits tab: admins only, also when the role arrives after a direct link opened it. */
import React from 'react';
import { render, screen } from '@testing-library/react';

vi.mock('../v5/screens/CompanyScreen', () => ({ default: () => <p>overview screen</p>, COMPANY_ID_KEY: 'k' }));
vi.mock('../v5/screens/PaidAuditsScreen', () => ({ default: () => <p>audits screen</p> }));
import CompanyHub from '../v5/screens/CompanyHub';

test('a direct link opens the tab once the admin role is known', async () => {
  const { rerender } = render(<CompanyHub initialTab="audits" isAdmin={false} />);
  expect(await screen.findByText('overview screen')).toBeInTheDocument();
  expect(screen.queryByRole('tab', { name: 'Paid audits' })).toBeNull();
  rerender(<CompanyHub initialTab="audits" isAdmin />);
  expect(await screen.findByText('audits screen')).toBeInTheDocument();
});
