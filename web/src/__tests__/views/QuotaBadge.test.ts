/** The app bar's combined quota: what is left per account and their average, for readers only. */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, waitFor } from '@testing-library/svelte';
import { authStore } from '../../stores/auth';
import { langStore } from '../../stores/i18n';

const api = vi.hoisted(() => ({ getUsageStatus: vi.fn() }));
vi.mock('../../lib/api', async (original) => ({...(await original<object>()), ...api}));
import type { UsageProvider, UsageWindow } from '../../lib/api';
import { accountQuota, combinedQuota } from '../../lib/quota';
import AppBar from '../../views/AppBar.svelte';
import QuotaBadge from '../../views/QuotaBadge.svelte';

const account = (id: string, used: Partial<Record<UsageWindow['name'], number | null>>, extra: Partial<UsageProvider> = {}): UsageProvider => ({
  id, kind: 'go', label: id, status: 'ok', reason: null, available: null, balances: [],
  windows: Object.entries(used).map(([name, used_percent]) => ({name: name as UsageWindow['name'], used_percent, resets_at: null})), ...extra});
const snap = (providers: UsageProvider[]) => ({checked_at: '2026-12-17T15:30:43Z', tz: null, lines_zh: [], summary_zh: '', providers});
const payg = account('deepseek', {}, {kind: 'deepseek', label: 'DeepSeek', available: true,
  balances: [{currency: 'USD', total: '13.47', granted: null, topped_up: null}]});
const many = (n: number) => Array.from({length: n}, (_, i) => account('a' + i, {monthly: 50}));

beforeEach(() => langStore.set('en'));
afterEach(() => { cleanup(); vi.clearAllMocks(); });

describe('combined quota', () => {
  it('takes the tighter of week and month; the 5h window only counts once it is used up', () => {
    expect(accountQuota(account('a', {'5h': 99, weekly: 10, monthly: 56}))).toMatchObject({left: 44, window: {name: 'monthly'}});
    expect(accountQuota(account('a', {'5h': 100, weekly: 10}))).toMatchObject({left: 0, window: {name: '5h'}});
    expect(accountQuota(account('a', {'5h': 100, weekly: 100}))).toMatchObject({left: 0, window: {name: 'weekly'}});
    expect(accountQuota(account('a', {weekly: null})).left).toBeNull();
  });

  it('averages the accounts it could read, without pay-as-you-go and unqueried ones', () => {
    const q = combinedQuota([account('a', {monthly: 100}), account('b', {monthly: 20}), payg,
      account('c', {}, {status: 'unavailable', reason: 'timeout'}), account('d', {}, {status: 'not_queried', kind: null})]);
    expect(q.left).toBe(40);
    expect(q.known).toBe(2);
    expect(q.accounts.map(a => a.id)).toEqual(['a', 'b', 'c']);
    expect(q.payg.map(p => p.id)).toEqual(['deepseek']);
  });
});

describe('QuotaBadge', () => {
  it('draws a cell per account and opens the detail', async () => {
    const figures = {input: 1_500_000_000, output: 8_000_000, cache_ratio: 0.98};
    api.getUsageStatus.mockResolvedValue({...snap([account('a', {monthly: 95}), account('b', {monthly: 15}), payg]),
      tokens: {today: figures, month: figures, daily_avg: figures, monthly_avg: figures, days: 30, months: 3}});
    const { container } = render(QuotaBadge);
    await waitFor(() => expect(container.querySelectorAll('.cell').length).toBe(2));
    expect(container.querySelectorAll('.cell.low').length).toBe(1);
    expect(container.querySelector('.pct')?.textContent).toBe('45%');
    await fireEvent.click(container.querySelector('button')!);
    expect(container.querySelector('.panel')?.textContent).toContain('85% left');
    expect(container.querySelector('.panel')?.textContent).toContain('$13.47');
    expect(container.querySelector('.panel [data-row="daily"]')?.textContent).toContain('1.5B');
    await fireEvent.keyDown(window, {key: 'Escape'});
    expect(container.querySelector('.panel')).toBeNull();
  });

  it('folds into one bar when there are too many accounts for cells', async () => {
    api.getUsageStatus.mockResolvedValue(snap(many(21)));
    const { container } = render(QuotaBadge);
    await waitFor(() => expect(container.querySelectorAll('.cell').length).toBe(1));
    expect(container.querySelector('.cell.one')).not.toBeNull();
  });

  it('is not asked for or shown to someone who may not read it', async () => {
    api.getUsageStatus.mockResolvedValue(snap(many(2)));
    const auth = {email: null, permissionResolved: true, lang: null, signinUrl: '', authError: null};
    authStore.set({...auth, canWrite: false});
    const { container } = render(AppBar);
    expect(api.getUsageStatus).not.toHaveBeenCalled();
    authStore.set({...auth, canWrite: true});
    await waitFor(() => expect(container.querySelector('.quota')).not.toBeNull());
  });
});
