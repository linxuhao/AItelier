/** Provider quota on the steward's tab (design usage-status r3 section 11): the combined
 *  number, one row per recognised account from the snapshot's fields (bars, percent left,
 *  reset time, balances, the failure reason), the unqueried entries on one line and the check
 *  time; "not checked yet" before the first poll. The API is mocked. */
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render, waitFor } from '@testing-library/svelte';
import { langStore } from '../../stores/i18n';

const api = vi.hoisted(() => ({ getUsageStatus: vi.fn() }));
vi.mock('../../lib/api', async (original) => ({...(await original<object>()), ...api}));
import type { UsageSnapshot } from '../../lib/api';
import StewardUsage from '../../views/StewardUsage.svelte';

const snapshot: UsageSnapshot = {
  tokens: {today: {input: 594_361_706, output: 2_683_402, cache_ratio: 0.9791}, month: {input: 41_000_000_000, output: 190_000_000, cache_ratio: 0.981},
    daily_avg: {input: 1_720_000_000, output: 8_200_000, cache_ratio: null}, monthly_avg: null, days: 30, months: 0},
  checked_at: '2026-12-14T14:00:00Z', tz: 'Europe/Paris', lines_zh: [],
  summary_zh: '总括：最紧的是 Go 账号3 本月 100%，01/03重置。',
  providers: [
    {id: 'ollamacloud', kind: 'ollama', label: 'Ollama', status: 'ok', reason: null, available: null,
      windows: [{name: '5h', used_percent: 9.5, resets_at: '2026-12-14T16:00:00Z'}],
      balances: [{currency: 'USD', total: '0', granted: null, topped_up: null}]},
    {id: 'opencodego3', kind: 'go', label: 'Go 账号3', status: 'ok', reason: null, available: null,
      windows: [{name: 'weekly', used_percent: null, resets_at: null}, {name: 'monthly', used_percent: 100, resets_at: '2026-12-17T23:29:33Z'}],
      balances: []},
    {id: 'opencodego2', kind: 'go', label: 'Go 账号2', status: 'unavailable', reason: 'http_401', available: null, windows: [], balances: []},
    {id: 'deepseek', kind: 'deepseek', label: 'DeepSeek', status: 'ok', reason: null, available: true, windows: [],
      balances: [{currency: 'USD', total: '13.47', granted: '0.00', topped_up: '13.47'}]},
    {id: 'anthropic', kind: null, label: 'anthropic', status: 'not_queried', reason: 'no_quota_api', available: null, windows: [], balances: []},
    {id: 'gemini', kind: null, label: 'gemini', status: 'not_queried', reason: 'no_quota_api', available: null, windows: [], balances: []},
  ],
};

afterEach(() => { cleanup(); vi.clearAllMocks(); });

describe('StewardUsage', () => {
  it('renders the combined number and one row per recognised account, in what is left', async () => {
    langStore.set('en');
    api.getUsageStatus.mockResolvedValue(snapshot);
    const { container } = render(StewardUsage);
    await waitFor(() => expect(container.querySelectorAll('.account').length).toBe(4));
    const text = container.textContent ?? '';
    // Only account 3 has a readable week or month; a 5h window alone gives no number.
    expect(container.querySelector('.total')?.textContent).toContain('0%');
    expect(container.querySelector('.total')?.textContent).toContain('1 accounts');
    expect(text).toContain('Ollama');
    expect(text).toContain('91% left');
    expect(text).toContain('Balance $0');
    expect(text).toContain('unknown');                       // a missing percent is unknown, never 0
    expect(container.querySelectorAll('.window.low').length).toBe(1);
    expect(container.querySelectorAll('.account.spent').length).toBe(1);
    expect(text).toContain('Could not read: key invalid or plan expired');
    expect(text).toContain('Balance $13.47');
    expect(text).toContain('usable');
    expect(text).toContain('Not queried (no quota API): anthropic, gemini');
    expect(text).toContain('Checked ');
    expect(api.getUsageStatus).toHaveBeenCalledTimes(1);
  });

  it('shows tokens in, out and the cache ratio, with a dash for what is not known', async () => {
    langStore.set('en');
    api.getUsageStatus.mockResolvedValue(snapshot);
    const { container } = render(StewardUsage);
    await waitFor(() => expect(container.querySelector('.tokens')).not.toBeNull());
    const row = (id: string) => [...container.querySelectorAll(`[data-row="${id}"] > *`)].map(e => e.textContent);
    expect(row('today')).toEqual(['Today', '594.4M', '2.7M', '97.9%']);
    expect(row('month')).toEqual(['This month', '41B', '190M', '98.1%']);
    expect(row('daily')).toEqual(['Daily average', '1.72B', '8.2M', '—']);
    expect(row('monthly')).toEqual(['Monthly average', '—', '—', '—']);
    expect(container.querySelector('.tokens small')?.textContent).toContain('last 30 finished days');
  });

  it('says not checked yet before the first poll', async () => {
    langStore.set('en');
    api.getUsageStatus.mockResolvedValue({checked_at: null, tz: null, providers: [], lines_zh: [], summary_zh: '额度尚未检查，几分钟后再问。'});
    const { container } = render(StewardUsage);
    await waitFor(() => expect(container.textContent).toContain('Not checked yet'));
    expect(container.querySelectorAll('.account').length).toBe(0);
    expect(container.querySelector('.tokens')).toBeNull();
  });
});
