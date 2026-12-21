import { beforeEach, afterEach, describe, it, expect, vi } from 'vitest';
import { render, cleanup, fireEvent, waitFor, screen } from '@testing-library/svelte';
import { langStore } from '../../stores/i18n';
import { st } from '../../lib/stateI18n.svelte';

// A driver's root conversation is a chain of sessions (docs/dsh-driver.md, "Root session
// segments"): older records continue in the session before, and a live record from a new
// session starts the view over from that one.
const api = vi.hoisted(() => ({ dshDriverHistory: vi.fn(), messageDshDriver: vi.fn() }));
vi.mock('../../lib/api', () => api);
import DriverRunLog from '../../views/DriverRunLog.svelte';

const entry = (seq: number) => ({ seq, type: 'assistant/message', name: null, timestamp: null, text: '{}', truncated: false });
const page = (session_id: string, previous_session_id: string | null, has_more = false, seqs = [0, 1]) => ({
  driver_id: 'dsh-1', session_id, previous_session_id, entries: seqs.map(entry), has_more, next_before_seq: seqs[0] ?? null,
});

class FakeEventSource {
  static last: FakeEventSource | undefined;
  onopen: (() => void) | null = null; onerror: (() => void) | null = null;
  onmessage: ((...message: [{ data: string }]) => void) | null = null;
  constructor() { FakeEventSource.last = this; }
  close() {}
}

beforeEach(() => {
  langStore.set('en');
  api.dshDriverHistory.mockReset();
  vi.stubGlobal('EventSource', FakeEventSource);
});
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

const older = () => screen.queryByRole('button', { name: st('driverHistoryOlder') });

describe('run history across root sessions', () => {
  it('pages within the session first, then continues in the session before it', async () => {
    api.dshDriverHistory
      .mockResolvedValueOnce(page('s-2', 's-1', true, [5, 6]))
      .mockResolvedValueOnce(page('s-2', 's-1', false, [3, 4]))
      .mockResolvedValueOnce(page('s-1', null, false, [0, 1]));
    render(DriverRunLog, { projectId: 'hot', driverId: 'dsh-1', driverEnabled: false });
    await waitFor(() => expect(older()).not.toBeNull());
    expect(api.dshDriverHistory).toHaveBeenLastCalledWith('hot', undefined, undefined);

    await fireEvent.click(older()!);
    await waitFor(() => expect(api.dshDriverHistory).toHaveBeenCalledTimes(2));
    expect(api.dshDriverHistory).toHaveBeenLastCalledWith('hot', 5, 's-2');

    await waitFor(() => expect(older()).not.toBeNull());
    await fireEvent.click(older()!);
    await waitFor(() => expect(api.dshDriverHistory).toHaveBeenCalledTimes(3));
    expect(api.dshDriverHistory).toHaveBeenLastCalledWith('hot', undefined, 's-1');
    await waitFor(() => expect(screen.getByText('dsh-1 · s-1')).toBeTruthy());
    expect(older()).toBeNull();
  });

  it('starts over from the new session when a live record names one', async () => {
    api.dshDriverHistory.mockResolvedValueOnce(page('s-1', null)).mockResolvedValueOnce(page('s-2', 's-1', false, [0]));
    render(DriverRunLog, { projectId: 'hot', driverId: 'dsh-1', driverEnabled: true });
    await waitFor(() => expect(screen.getByText('dsh-1 · s-1')).toBeTruthy());
    const live = (session_id: string) => FakeEventSource.last!.onmessage!({ data: JSON.stringify({ log: JSON.stringify(
      { type: 'driver_activity', phase: 'running', subagents: [], session_id, entry: entry(9) }) }) });
    live('s-1');
    expect(api.dshDriverHistory).toHaveBeenCalledTimes(1);
    live('s-2');
    await waitFor(() => expect(screen.getByText('dsh-1 · s-2')).toBeTruthy());
    expect(api.dshDriverHistory).toHaveBeenLastCalledWith('hot', undefined, undefined);
  });

  async function buffered(session_id: string, pageSession: string) {
    let resolve!: (...page: [unknown]) => void;
    api.dshDriverHistory.mockReturnValueOnce(new Promise(r => { resolve = r; }));
    render(DriverRunLog, { projectId: 'hot', driverId: 'dsh-1', driverEnabled: true });
    await waitFor(() => expect(FakeEventSource.last).toBeDefined());
    FakeEventSource.last!.onmessage!({ data: JSON.stringify({ log: JSON.stringify(
      { type: 'driver_activity', phase: 'running', subagents: [], session_id, entry: entry(783000) }) }) });
    resolve(page(pageSession, null, false, [0, 1]));
    await waitFor(() => expect(screen.getByText(`dsh-1 · ${pageSession}`)).toBeTruthy());
    return document.body.textContent ?? '';
  }

  it('merges a record that arrived before the page into a page of its own session', async () => {
    expect(await buffered('s-2', 's-2')).toContain('#783000');
  });

  it('leaves out a record that arrived before the page from another session', async () => {
    expect(await buffered('s-1', 's-2')).not.toContain('#783000');
  });
});
