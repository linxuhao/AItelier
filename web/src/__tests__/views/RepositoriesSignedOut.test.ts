/**
 * The repository list is a writer-only read. GET /api/repos deliberately
 * answers public readers with a reduced projection whose rows have exactly
 * {project_count, last_activity, projects} — no repo_path/repo_name to key or
 * label a row with. Three regressions are pinned here:
 *
 *  1. a signed-out visit to #/repos shows the app's existing private notice and
 *     does not call listRepos at all (the nav/back links still render);
 *  2. a writer still sees both repositories, with the full projection;
 *  3. handing UnifiedDashboard the reduced payload directly does not evaluate
 *     a keyed {#each} with two undefined keys (Svelte's each_key_duplicate).
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render, waitFor } from '@testing-library/svelte';
import { authStore } from '../../stores/auth';
import { connectionStore } from '../../stores/connection';
import { langStore } from '../../stores/i18n';

const api = vi.hoisted(() => ({
  listRepos: vi.fn(),
  listAllRuns: vi.fn(),
  listPipelines: vi.fn(),
  stateProjects: vi.fn(),
  repoStatus: vi.fn(),
  workspaceTree: vi.fn(),
}));
vi.mock('../../lib/api', async original => ({ ...(await original<object>()), ...api }));
vi.mock('svelte-spa-router', () => ({ push: vi.fn(), default: vi.fn() }));

import Repositories from '../../views/Repositories.svelte';
import UnifiedDashboard from '../../views/UnifiedDashboard.svelte';

const fullRepo = (path: string, name: string) => ({
  repo_path: path,
  repo_name: name,
  repo_type: 'existing',
  repo_url: null,
  project_count: 1,
  representative_project_id: `${path}-project`,
  last_activity: '2026-11-29T10:00:00Z',
  projects: [
    {
      project_id: `${path}-project`,
      name: `Project for ${name}`,
      status: 'completed',
      updated_at: '2026-11-29T10:00:00Z',
    },
  ],
});

/** Exactly the key set of the public projection of GET /api/repos. */
const anonymousRepo = () => ({
  project_count: 1,
  last_activity: '2026-11-29T10:00:00Z',
  projects: [],
});

const signIn = (canWrite: boolean) =>
  authStore.set({ canWrite, permissionResolved: true, email: 'owner@local' } as never);

beforeEach(() => {
  cleanup();
  vi.clearAllMocks();
  langStore.set('en');
  signIn(false);
  connectionStore.set({ connectionOk: true, reconnectAttempt: 0 } as never);
  api.listRepos.mockResolvedValue([]);
  api.listAllRuns.mockResolvedValue({
    runs: [], window_days: 30, total_count: 0, returned_count: 0,
  });
  api.listPipelines.mockResolvedValue({ pipelines: [] });
  api.stateProjects.mockResolvedValue({ projects: [], next_after: null });
  api.repoStatus.mockResolvedValue({});
  api.workspaceTree.mockResolvedValue({ tree: [], truncated: false });
});
afterEach(() => { cleanup(); vi.restoreAllMocks(); });

describe('Repositories view permission gate', () => {
  it('shows the private notice and never loads the list for a signed-out reader', () => {
    signIn(false);
    const view = render(Repositories);
    const notice = view.queryByRole('status');
    expect(notice).not.toBeNull();
    expect(notice?.textContent).toContain('private');
    // The nav/back links stay outside the gate.
    expect(view.container.querySelector('nav')).not.toBeNull();
    expect(api.listRepos).not.toHaveBeenCalled();
  });

  it('lists both repository names for a writer with the full projection', async () => {
    signIn(true);
    api.listRepos.mockResolvedValue([
      fullRepo('/repos/alpha', 'Alpha repo'),
      fullRepo('/repos/beta', 'Beta repo'),
    ] as never);
    const view = render(Repositories);
    expect(await view.findByText('Alpha repo')).toBeTruthy();
    expect(await view.findByText('Beta repo')).toBeTruthy();
    expect(api.listRepos).toHaveBeenCalled();
  });
});

describe('UnifiedDashboard defense in depth', () => {
  it('renders the anonymous projection without a duplicate-key error', async () => {
    signIn(true);
    api.listRepos.mockResolvedValue([anonymousRepo(), anonymousRepo()] as never);
    const logged: string[] = [];
    vi.spyOn(console, 'error').mockImplementation((...args: unknown[]) => {
      logged.push(args.map(a => (a instanceof Error ? a.message : String(a))).join(' '));
    });
    const view = render(UnifiedDashboard);
    // The keyed list is evaluated when the first load clears `loading`.
    await waitFor(() => expect(view.queryByText('Loading projects…')).toBeNull());
    expect(view.container.querySelectorAll('details.repo-section')).toHaveLength(0);
    expect(logged.join('\n')).not.toMatch(/each_key_duplicate|duplicate key/i);
  });
});
