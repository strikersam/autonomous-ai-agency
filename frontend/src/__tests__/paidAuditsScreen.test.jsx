/** PaidAuditsScreen: order, pay and download an audit, always marked as a test. */
import React from 'react';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';

vi.mock('../api', () => ({
  getAuditCheckout: vi.fn(),
  createAuditOrder: vi.fn(),
  payAuditOrder: vi.fn(),
  rerunAuditOrder: vi.fn(),
  downloadAuditReport: vi.fn(),
  fmtErr: (d) => (typeof d === 'string' ? d : ''),
}));
import * as api from '../api';
import PaidAuditsScreen from '../v5/screens/PaidAuditsScreen';

const order = (extra) => ({
  order_id: 'audit-1', business_name: 'Acme', website_url: 'https://acme.example', repo_url: '',
  price_cents: 19900, currency: 'EUR', status: 'awaiting_payment', approve_url: '', note: '', code_findings: null, ...extra,
});
const shop = (orders, extra) => ({ data: { test_mode: true, payments_enabled: true, price_cents: 19900, currency: 'EUR', paypal_sandbox: false, orders, ...extra } });

beforeEach(() => { vi.clearAllMocks(); });

test('says it is a test and orders an audit with the optional repository', async () => {
  api.getAuditCheckout.mockResolvedValue(shop([]));
  api.createAuditOrder.mockResolvedValue({});
  render(<PaidAuditsScreen />);
  const button = await screen.findByRole('button', { name: 'Order audit for €199.00' });
  expect(screen.getByText('Test mode.')).toBeInTheDocument();
  fireEvent.change(screen.getByLabelText('Business name'), { target: { value: 'Acme' } });
  fireEvent.change(screen.getByLabelText('Country (2 letters)'), { target: { value: 'it' } });
  fireEvent.change(screen.getByLabelText('Website address'), { target: { value: 'https://acme.example' } });
  fireEvent.change(screen.getByLabelText(/GitHub repository/), { target: { value: 'https://github.com/a/b' } });
  fireEvent.click(button);
  await waitFor(() => expect(api.createAuditOrder).toHaveBeenCalledWith({
    business_name: 'Acme', country: 'IT', website_url: 'https://acme.example', repo_url: 'https://github.com/a/b',
  }));
});

test('a simulated payment starts the audit', async () => {
  api.getAuditCheckout.mockResolvedValue(shop([order()]));
  api.payAuditOrder.mockResolvedValue({});
  render(<PaidAuditsScreen />);
  fireEvent.click(await screen.findByRole('button', { name: 'Simulate payment' }));
  await waitFor(() => expect(api.payAuditOrder).toHaveBeenCalledWith('audit-1'));
});

test('a sandbox order links to PayPal, and a refusal is shown', async () => {
  const link = 'https://www.sandbox.paypal.com/checkoutnow?token=X';
  api.getAuditCheckout.mockResolvedValue(shop([order({ approve_url: link })], { paypal_sandbox: true }));
  api.payAuditOrder.mockRejectedValue({ response: { data: { detail: 'The payment is not approved in PayPal yet.' } } });
  render(<PaidAuditsScreen />);
  expect(await screen.findByRole('link', { name: /Approve in the PayPal sandbox/ })).toHaveAttribute('href', link);
  fireEvent.click(screen.getByRole('button', { name: '2. Confirm payment' }));
  expect(await screen.findByRole('alert')).toHaveTextContent('not approved in PayPal yet');
});

test('delivered and failed orders offer the report or another run', async () => {
  api.getAuditCheckout.mockResolvedValue(shop([
    order({ status: 'delivered', health_score: 82.3, pages_crawled: 3, code_findings: 0 }),
    order({ order_id: 'audit-2', status: 'failed', note: 'The website could not be read.' }),
  ]));
  render(<PaidAuditsScreen />);
  expect(await screen.findByText(/Score 82 of 100, 3 pages read, 0 places/)).toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: 'Download report' }));
  await waitFor(() => expect(api.downloadAuditReport).toHaveBeenCalledWith('audit-1'));
  await waitFor(() => expect(screen.getByRole('button', { name: 'Run audit again' })).toBeEnabled());
  fireEvent.click(screen.getByRole('button', { name: 'Run audit again' }));
  await waitFor(() => expect(api.rerunAuditOrder).toHaveBeenCalledWith('audit-2'));
});

test('with payments off it offers the switch and the finished reports, nothing to pay', async () => {
  const open = vi.fn();
  api.getAuditCheckout.mockResolvedValue(shop([
    order(), order({ order_id: 'audit-2', status: 'delivered', health_score: 80, pages_crawled: 1 }),
  ], { payments_enabled: false }));
  render(<PaidAuditsScreen onOpenSettings={open} />);
  fireEvent.click(await screen.findByRole('button', { name: 'Open Platform controls' }));
  expect(open).toHaveBeenCalled();
  expect(screen.getByRole('button', { name: 'Download report' })).toBeInTheDocument();
  expect(screen.queryByRole('button', { name: /Simulate payment|Order audit/ })).toBeNull();
});

test('a payment refused because payments were switched off removes the payment buttons', async () => {
  api.getAuditCheckout.mockResolvedValueOnce(shop([order()]))
    .mockResolvedValue(shop([order()], { payments_enabled: false }));
  api.payAuditOrder.mockRejectedValue({ response: { data: { detail: 'Payments are turned off.' } } });
  render(<PaidAuditsScreen />);
  fireEvent.click(await screen.findByRole('button', { name: 'Simulate payment' }));
  expect(await screen.findByText(/Payments are off/)).toBeInTheDocument();
  expect(screen.getByRole('alert')).toHaveTextContent('Payments are turned off.');
  expect(screen.queryByRole('button', { name: /Simulate payment|Order audit/ })).toBeNull();
});
