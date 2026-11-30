/** Standing rules to review (design rule-review r1, owner 2026-11-30: soft, never a refusal).
 *  A notebook's rules are re-sent whole in every snapshot, and whether one is obsolete only
 *  the director can judge; so nothing here retires, changes or ages out a rule. It names the
 *  rules the director has gone longest without being shown, a few at a time, and says how big
 *  the rules are:
 *  - every successful idle_dormant names RULES_SHOWN of them, from every notebook;
 *  - a notebook whose rules are at least RULES_HEAVY_CHARS gets RULES_SHOWN_HEAVY of its own
 *    named after each compaction too (a director that rarely sleeps compacts often).
 *  The rotation is the issue triage's (lib/triage.mjs): never named first, then the least
 *  recently named, and within each in the host's order (oldest first). Its record
 *  (rule-review-shown.json in the state directory) keeps only addresses that are still rules. */
import { TriageRotation } from './triage.mjs';

export const RULES_SHOWN = 5;
export const RULES_SHOWN_HEAVY = 10;
export const RULES_HEAVY_CHARS = 80000;
const LINE_CHARS = 400;

/** The host's answer (host.d.ts standingRules) as one list, `id` the address; `heavyOnly`
 *  keeps the notebooks at or over RULES_HEAVY_CHARS. */
export function ruleList(answer, { heavyOnly = false } = {}) {
  return (answer?.notebooks ?? []).filter(book => !heavyOnly || book.rules_chars >= RULES_HEAVY_CHARS)
    .flatMap(book => (book.rules ?? []).map(rule => ({ id: rule.address, line: rule.line })));
}

/** The notebooks at or over RULES_HEAVY_CHARS: `{scope, rules_chars}`. */
export const heavyNotebooks = answer => (answer?.notebooks ?? [])
  .filter(book => book.rules_chars >= RULES_HEAVY_CHARS).map(book => ({ scope: book.scope, rules_chars: book.rules_chars }));

export class RuleReview {
  constructor(stateDir) { this.rotation = new TriageRotation(stateDir, 'rule-review-shown.json'); }
  /** Names `n` of `rules` (ruleList) and records them as named at `now`. The record is pruned
   *  against `all` (every notebook's rules), so naming a heavy notebook's rules never drops
   *  what was recorded for the others. */
  next(rules, n, { all = rules, now = Date.now() } = {}) { return this.rotation.next(rules, now, n, { keep: all }); }
}

/** The rules to review as a result field / snapshot block; undefined when none is named. */
export function ruleReviewSummary(picked, note, heavy = []) {
  if (!picked.length) return undefined;
  return { rules: picked.map(rule => ({ address: rule.id, line: String(rule.line ?? '').slice(0, LINE_CHARS) })),
    ...(heavy.length ? { heavy } : {}), note };
}

/** One review: `standingRules` is the host op, `review()` the RuleReview to use (made on first
 *  need). heavyOnly (after a compaction): only a heavy notebook's rules, RULES_SHOWN_HEAVY of
 *  them, from the snapshot just read; otherwise (idle_dormant) every notebook, RULES_SHOWN,
 *  read fresh. undefined when nothing is named. */
export async function reviewRules({ standingRules, review, note, signal, heavyOnly = false }) {
  const answer = await standingRules(signal, { cached: heavyOnly });
  const all = ruleList(answer);
  const heavy = heavyOnly ? heavyNotebooks(answer) : [];
  if (!all.length || (heavyOnly && !heavy.length)) return undefined;
  const picked = await review().next(heavyOnly ? ruleList(answer, { heavyOnly }) : all,
    heavyOnly ? RULES_SHOWN_HEAVY : RULES_SHOWN, { all });
  return ruleReviewSummary(picked, note, heavy);
}

/** The block a post-compaction snapshot ends with when a notebook is heavy; '' otherwise, and
 *  '' (logged) when the review cannot be read: it never costs the snapshot. */
export async function heavyRuleSection({ standingRules, review, texts, log = () => {} }) {
  try {
    const summary = await reviewRules({ standingRules, review, note: texts.ruleReviewNote,
      signal: AbortSignal.timeout(15000), heavyOnly: true });
    return summary ? texts.ruleReviewHeading + JSON.stringify(summary) : '';
  } catch (error) { log('rule review: ' + String(error?.message ?? error).slice(0, 300)); return ''; }
}
