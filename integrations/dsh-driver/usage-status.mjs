/** usage_status: the provider quota tool of the steward and the directors (design usage-status
 *  r3; owner 2026-12-14: the directors read it too). The backend (core/usage_status.py) polls
 *  the providers every 5 minutes and answers its last snapshot at GET /api/usage/status; this
 *  tool only reads it and hands the model the backend's own text, never the numbers to re-add. */
export const USAGE_STATUS_DESCRIPTION = 'How much of each model provider account\'s quota is used and when each window resets (OpenCode Go 5h/weekly/monthly percent, Ollama 5h/weekly percent, DeepSeek balance), one line per account plus one summary line, in Chinese. Read-only; the backend refreshes it every 5 minutes, so calling again sooner gives the same numbers. Quote the lines as they are: never add accounts up into one overall percent.';

export const USAGE_STATUS_UNAVAILABLE = '额度查询暂不可用（平台尚未上线该功能）';

/** The tool's answer: the lines and the summary as one text, and when the backend checked.
 *  A backend without the endpoint (404) answers that it is not available; any other error throws. */
export async function readUsageStatus(request, signal) {
  let snapshot;
  try { snapshot = await request('/api/usage/status', undefined, signal); }
  catch (error) { if (error?.status === 404) return { text: USAGE_STATUS_UNAVAILABLE, checked_at: null }; throw error; }
  return { text: [...(snapshot?.lines_zh ?? []), snapshot?.summary_zh].filter(Boolean).join('\n'),
    checked_at: snapshot?.checked_at ?? null };
}
