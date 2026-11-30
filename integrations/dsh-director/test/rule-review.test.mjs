/** Standing rules to review (lib/rule-review.mjs): the rotation, the dormancy review (always
 *  RULES_SHOWN), and the post-compaction block that only a heavy notebook gets. */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, readFileSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { RuleReview, ruleList, heavyNotebooks, ruleReviewSummary, reviewRules, heavyRuleSection,
  RULES_SHOWN, RULES_SHOWN_HEAVY, RULES_HEAVY_CHARS } from '../lib/rule-review.mjs';
import { defaultTexts } from '../lib/core.mjs';

const texts = defaultTexts();
const book = (scope, n, rulesChars) => ({ scope, rules_chars: rulesChars,
  rules: Array.from({ length: n }, (_, i) => ({ address: `note://${scope}/${String(i).padStart(12, '0')}`, line: `${scope} rule ${i}` })) });
const host = (...books) => {
  const calls = [];
  return { calls, standingRules: async (signal, options) => { calls.push(options); return { notebooks: books }; } };
};
const reviewer = () => { const r = new RuleReview(mkdtempSync(join(tmpdir(), 'rules-'))); return { r, review: () => r }; };

test('the constants the design fixes', () => {
  assert.equal(RULES_SHOWN, 5);
  assert.equal(RULES_SHOWN_HEAVY, 10);
  assert.equal(RULES_HEAVY_CHARS, 80000);
});

test('heavy is rules_chars at or over the threshold, as the host counted it', () => {
  const answer = { notebooks: [book('project', 1, RULES_HEAVY_CHARS - 1), book('private', 1, RULES_HEAVY_CHARS)] };
  assert.deepEqual(heavyNotebooks(answer), [{ scope: 'private', rules_chars: RULES_HEAVY_CHARS }]);
  assert.deepEqual(ruleList(answer, { heavyOnly: true }).map(r => r.id), ['note://private/000000000000']);
  assert.equal(ruleList(answer).length, 2);
  assert.deepEqual(heavyNotebooks(undefined), []);
});

test('the rotation: never named first in host order, then the least recently named; every rule comes round', async () => {
  const { r } = reviewer();
  const all = ruleList({ notebooks: [book('project', 12, 10)] });
  const seen = [];
  for (let sleep = 1; sleep <= 3; sleep++) seen.push((await r.next(all, 5, { now: sleep * 1000 })).map(x => x.id.slice(-2)));
  assert.deepEqual(seen, [['00', '01', '02', '03', '04'], ['05', '06', '07', '08', '09'], ['10', '11', '00', '01', '02']]);
});

test('a rule that is no longer a rule leaves the record; naming a heavy notebook keeps the others\' record', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'rules-'));
  const r = new RuleReview(dir);
  const project = ruleList({ notebooks: [book('project', 6, 10)] });
  const priv = ruleList({ notebooks: [book('private', 6, 10)] });
  await r.next(priv, 3, { all: [...project, ...priv], now: 1000 });
  await r.next(project, 3, { all: [...project, ...priv], now: 2000 });
  let record = JSON.parse(readFileSync(join(dir, 'rule-review-shown.json'), 'utf8'));
  assert.equal(Object.keys(record).length, 6, 'the private names survive naming the project notebook');
  // Two private rules were superseded: they are no longer listed and leave the record.
  await r.next(project, 1, { all: [...project, ...priv.slice(2)], now: 3000 });
  record = JSON.parse(readFileSync(join(dir, 'rule-review-shown.json'), 'utf8'));
  assert.ok(!(priv[0].id in record) && !(priv[1].id in record), JSON.stringify(record));
  assert.ok(priv[2].id in record);
});

test('an unreadable record starts the rotation over instead of failing', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'rules-'));
  writeFileSync(join(dir, 'rule-review-shown.json'), '{not json');
  const picked = await new RuleReview(dir).next(ruleList({ notebooks: [book('project', 8, 10)] }), 5);
  assert.equal(picked.length, 5);
  assert.equal(picked[0].id, 'note://project/000000000000');
});

test('idle_dormant: always RULES_SHOWN from every notebook, read fresh, heavy or not', async () => {
  for (const chars of [10, 99162]) {
    const h = host(book('project', 30, chars), book('private', 30, 10));
    const { review } = reviewer();
    const summary = await reviewRules({ standingRules: h.standingRules, review, note: texts.ruleReviewNote });
    assert.equal(summary.rules.length, RULES_SHOWN);
    assert.ok(summary.rules.every(x => x.address.startsWith('note://') && x.line), JSON.stringify(summary));
    assert.equal(summary.note, texts.ruleReviewNote);
    assert.equal('heavy' in summary, false, 'the dormancy review never carries the heavy block');
    assert.deepEqual(h.calls, [{ cached: false }]);
  }
  const none = host(book('project', 0, 0));
  assert.equal(await reviewRules({ standingRules: none.standingRules, review: reviewer().review, note: 'N' }), undefined);
  assert.equal(await reviewRules({ standingRules: async () => undefined, review: reviewer().review, note: 'N' }), undefined);
});

test('after a compaction: a heavy notebook gets RULES_SHOWN_HEAVY of its own; below the threshold the snapshot gains nothing', async () => {
  // The two real project notebooks of 2026-11-30, rules_chars as snapshot_notebook counts it
  // (the lines alone): the platform director's 337 rules, 42,544; wuxia's 809, 99,162.
  const platform = host(book('project', 337, 42544), book('private', 237, 32102));
  assert.equal(await heavyRuleSection({ standingRules: platform.standingRules, review: reviewer().review, texts }), '');
  assert.deepEqual(platform.calls, [{ cached: true }], 'it reads the snapshot just fetched, not /context again');
  const wuxia = host(book('project', 809, 99162), book('private', 85, 10248));
  const block = await heavyRuleSection({ standingRules: wuxia.standingRules, review: reviewer().review, texts });
  assert.ok(block.startsWith(texts.ruleReviewHeading), block.slice(0, 80));
  const summary = JSON.parse(block.slice(texts.ruleReviewHeading.length));
  assert.equal(summary.rules.length, RULES_SHOWN_HEAVY);
  assert.ok(summary.rules.every(x => x.address.startsWith('note://project/')), 'only the heavy notebook is named');
  assert.deepEqual(summary.heavy, [{ scope: 'project', rules_chars: 99162 }]);
  assert.ok(block.length < 2500, `the block stays small (${block.length})`);
});

test('a failing host never costs the snapshot', async () => {
  const lines = [];
  const block = await heavyRuleSection({ standingRules: async () => { throw new Error('boom'); }, review: reviewer().review,
    texts, log: line => lines.push(line) });
  assert.equal(block, '');
  assert.match(lines[0], /rule review: boom/);
});

test('the summary: none named is no block; a long line is cut', () => {
  assert.equal(ruleReviewSummary([], 'N'), undefined);
  const cut = ruleReviewSummary([{ id: 'note://p/0', line: 'x'.repeat(900) }], 'N');
  assert.equal(cut.rules[0].line.length, 400);
  assert.deepEqual(Object.keys(cut), ['rules', 'note']);
});
