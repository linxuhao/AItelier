// The app bar's combined quota: what is LEFT (the API reports what is USED).
import type { UsageProvider, UsageWindow } from './api';

export interface AccountQuota { id: string; label: string; left: number | null; window: UsageWindow | null; provider: UsageProvider }

/** One account's share left: its tighter window of week and month. A 5h window resets within
 *  hours, so it only counts once it is used up: the account cannot be called until then. */
export function accountQuota(p: UsageProvider): AccountQuota {
  const known = p.status === 'ok' ? p.windows.filter(w => w.used_percent !== null) : [];
  const tight = known.filter(w => w.name !== '5h')
    .reduce<UsageWindow | null>((a, w) => (a === null || w.used_percent! > a.used_percent! ? w : a), null);
  const spent = known.find(w => w.name === '5h' && w.used_percent! >= 100);
  const window = spent && !(tight && tight.used_percent! >= 100) ? spent : tight;
  const left = window === null ? null : Math.max(0, 100 - window.used_percent!);
  return { id: p.id, label: p.label, left, window, provider: p };
}

/** The accounts with a plan window (pay-as-you-go ones have no percentage), and their plain
 *  average; an account that could not be read keeps its place but is left out of the average. */
export function combinedQuota(providers: UsageProvider[]) {
  const queried = providers.filter(p => p.status !== 'not_queried');
  const payg = queried.filter(p => p.status === 'ok' && p.windows.length === 0);
  const accounts = queried.filter(p => !payg.includes(p)).map(accountQuota);
  const known = accounts.filter(a => a.left !== null);
  const left = known.length ? known.reduce((sum, a) => sum + a.left!, 0) / known.length : null;
  return { accounts, payg, known: known.length, left };
}
