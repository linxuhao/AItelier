/** Standing rules to review (design rule-review r1, owner 2026-11-30; slimming round 1: soft, never a refusal).
 *  A notebook's rules are re-sent whole in every snapshot, and whether one is obsolete only
 *  the director can judge; so nothing here retires, changes or ages out a rule. It names the
 *  rules the director has gone longest without being shown, a few at a time, and says how big
 *  each notebook's rules are and their share of the total:
 *  - every successful idle_dormant names RULES_SHOWN of them, from every notebook;
 *  - after each compaction too (a director that rarely sleeps compacts often), when ONE
 *    notebook has at least RULES_HEAVY_CHARS (20,000) chars OR both notebooks together have at
 *    least RULES_HEAVY_COMBINED_CHARS (30,000) chars, it names RULES_SHOWN_HEAVY rules: from
 *    every notebook when the combined threshold fires, or from the heavy notebook alone when
 *    only a single notebook triggers.
 *  The rotation is the issue triage's (lib/triage.mjs): never named first, then the least
 *  recently named, and within each in the host's order (oldest first). Its record
 *  (rule-review-shown.json in the state directory) keeps only addresses that are still rules. */
import { TriageRotation } from './triage.mjs';

export const RULES_SHOWN = 5;
export const RULES_SHOWN_HEAVY = 10;
export const RULES_HEAVY_CHARS = 20000;
export const RULES_HEAVY_COMBINED_CHARS = 30000;
const LINE_CHARS = 400;

const bookChars = book => (Number.isFinite(book?.rules_chars) && book.rules_chars > 0 ? book.rules_chars : 0);

/** Total rules_chars across all notebooks in the host's standingRules answer. */
export const totalRulesChars = answer => (answer?.notebooks ?? []).reduce((sum, book) => sum + bookChars(book), 0);

function selectedNotebooks(answer, { heavyOnly = false } = {}) {
  const books = answer?.notebooks ?? [];
  if (!heavyOnly) return books;
  if (totalRulesChars(answer) >= RULES_HEAVY_COMBINED_CHARS) return books;
  return books.filter(book => bookChars(book) >= RULES_HEAVY_CHARS);
}

function interleave(lists) {
  const out = [];
  const max = lists.reduce((best, list) => Math.max(best, list.length), 0);
  for (let i = 0; i < max; i++) {
    for (const list of lists) if (i < list.length) out.push(list[i]);
  }
  return out;
}

/** Deterministic one-line summary of every notebook's rules_chars and share of total. */
export function notebookSizesLine(answer) {
  const books = answer?.notebooks ?? [];
  if (!books.length) return '';
  const total = totalRulesChars(answer);
  const parts = books.map(book => {
    const chars = bookChars(book);
    const share = total > 0 ? Math.round((chars * 100) / total) : 0;
    return `${book.scope} ${chars} chars (${share}%)`;
  });
  return `Notebook rule sizes: ${parts.join(', ')}; total ${total} chars.`;
}

/** The host's answer (host.d.ts standingRules) as one list, `id` the address; `heavyOnly`
 *  selects every notebook when combined rules_chars >= RULES_HEAVY_COMBINED_CHARS (interleaved
 *  across notebooks so both are covered in one batch) or only notebooks >= RULES_HEAVY_CHARS. */
export function ruleList(answer, { heavyOnly = false } = {}) {
  const lists = selectedNotebooks(answer, { heavyOnly })
    .map(book => (book.rules ?? []).map(rule => ({ id: rule.address, line: rule.line })));
  return heavyOnly && lists.length > 1 ? interleave(lists) : lists.flat();
}

/** The notebooks triggering a heavy review: `{scope, rules_chars}` (all notebooks when combined
 *  >= RULES_HEAVY_COMBINED_CHARS, else those >= RULES_HEAVY_CHARS). */
export const heavyNotebooks = answer => selectedNotebooks(answer, { heavyOnly: true })
  .map(book => ({ scope: book.scope, rules_chars: book.rules_chars }));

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
 *  need). heavyOnly (after a compaction): triggered when one notebook >= RULES_HEAVY_CHARS or
 *  combined >= RULES_HEAVY_COMBINED_CHARS, RULES_SHOWN_HEAVY rules, from the snapshot just read;
 *  otherwise (idle_dormant) every notebook, RULES_SHOWN, read fresh. Both include each notebook's
 *  size and share in `note` without changing JSON keys. undefined when nothing is named. */
export async function reviewRules({ standingRules, review, note, signal, heavyOnly = false }) {
  const answer = await standingRules(signal, { cached: heavyOnly });
  const all = ruleList(answer);
  const heavy = heavyOnly ? heavyNotebooks(answer) : [];
  if (!all.length || (heavyOnly && !heavy.length)) return undefined;
  const picked = await review().next(heavyOnly ? ruleList(answer, { heavyOnly }) : all,
    heavyOnly ? RULES_SHOWN_HEAVY : RULES_SHOWN, { all });
  const sizesLine = notebookSizesLine(answer);
  const fullNote = sizesLine ? `${note}\n${sizesLine}` : note;
  return ruleReviewSummary(picked, fullNote, heavy);
}

/** The block a post-compaction snapshot ends with when a notebook or the combined size triggers; '' otherwise, and
 *  '' (logged) when the review cannot be read: it never costs the snapshot. */
export async function heavyRuleSection({ standingRules, review, texts, log = () => {} }) {
  try {
    const summary = await reviewRules({ standingRules, review, note: texts.ruleReviewNote,
      signal: AbortSignal.timeout(15000), heavyOnly: true });
    return summary ? texts.ruleReviewHeading + JSON.stringify(summary) : '';
  } catch (error) { log('rule review: ' + String(error?.message ?? error).slice(0, 300)); return ''; }
}
