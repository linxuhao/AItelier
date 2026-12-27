/** Standing rules to review (lib/rule-review.mjs): the rotation, the dormancy review (always
 *  RULES_SHOWN), and the post-compaction block that triggers at 20,000 single or 30,000 combined. */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, readFileSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { RuleReview, ruleList, heavyNotebooks, notebookSizesLine, ruleReviewSummary, reviewRules, heavyRuleSection,
  RULES_SHOWN, RULES_SHOWN_HEAVY, RULES_HEAVY_CHARS, RULES_HEAVY_COMBINED_CHARS } from '../lib/rule-review.mjs';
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
  assert.equal(RULES_HEAVY_CHARS, 20000);
  assert.equal(RULES_HEAVY_COMBINED_CHARS, 30000);
});

test('single-notebook threshold: 19999 stays quiet, 20000 triggers only that notebook when combined < 30000', () => {
  const below = { notebooks: [book('project', 1, 19999), book('private', 1, 0)] };
  assert.deepEqual(heavyNotebooks(below), []);
  assert.deepEqual(ruleList(below, { heavyOnly: true }), []);

  const single = { notebooks: [book('project', 1, 9999), book('private', 1, 20000)] };
  assert.deepEqual(heavyNotebooks(single), [{ scope: 'private', rules_chars: 20000 }]);
  assert.deepEqual(ruleList(single, { heavyOnly: true }).map(r => r.id), ['note://private/000000000000']);
  assert.equal(ruleList(single).length, 2);
  assert.deepEqual(heavyNotebooks(undefined), []);
});

test('combined threshold: 29999 stays quiet, 30000 triggers BOTH notebooks even when neither hits 20000 alone', () => {
  const below = { notebooks: [book('project', 10, 15000), book('private', 10, 14999)] };
  assert.deepEqual(heavyNotebooks(below), []);
  assert.deepEqual(ruleList(below, { heavyOnly: true }), []);

  const atCombined = { notebooks: [book('project', 10, 15000), book('private', 10, 15000)] };
  assert.deepEqual(heavyNotebooks(atCombined), [
    { scope: 'project', rules_chars: 15000 },
    { scope: 'private', rules_chars: 15000 },
  ]);
  const listed = ruleList(atCombined, { heavyOnly: true });
  assert.equal(listed.length, 20);
  // First 10 interleaved entries cover both notebooks so one heavy review covers both.
  const firstTen = listed.slice(0, RULES_SHOWN_HEAVY).map(r => r.id);
  assert.ok(firstTen.some(id => id.startsWith('note://project/')));
  assert.ok(firstTen.some(id => id.startsWith('note://private/')));
});

test('notebookSizesLine reports both notebooks sizes and percentage share deterministically', () => {
  assert.equal(notebookSizesLine({ notebooks: [book('project', 1, 15000), book('private', 1, 15000)] }),
    'Notebook rule sizes: project 15000 chars (50%), private 15000 chars (50%); total 30000 chars.');
  assert.equal(notebookSizesLine({ notebooks: [book('project', 1, 20000), book('private', 1, 9999)] }),
    'Notebook rule sizes: project 20000 chars (67%), private 9999 chars (33%); total 29999 chars.');
  assert.equal(notebookSizesLine({ notebooks: [book('project', 1, 0), book('private', 1, 0)] }),
    'Notebook rule sizes: project 0 chars (0%), private 0 chars (0%); total 0 chars.');
  assert.equal(notebookSizesLine(undefined), '');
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

test('idle_dormant: always RULES_SHOWN from every notebook, read fresh, includes sizes/share in note with unchanged JSON keys', async () => {
  for (const chars of [10, 99162]) {
    const h = host(book('project', 30, chars), book('private', 30, 10));
    const { review } = reviewer();
    const summary = await reviewRules({ standingRules: h.standingRules, review, note: texts.ruleReviewNote });
    assert.deepEqual(Object.keys(summary).sort(), ['note', 'rules']);
    assert.equal(summary.rules.length, RULES_SHOWN);
    assert.ok(summary.rules.every(x => x.address.startsWith('note://') && x.line), JSON.stringify(summary));
    assert.ok(summary.note.startsWith(texts.ruleReviewNote));
    assert.match(summary.note, new RegExp(`project ${chars} chars \\(\\d+%\\)`));
    assert.match(summary.note, /private 10 chars \(\d+%\)/);
    assert.match(summary.note, new RegExp(`total ${chars + 10} chars`));
    assert.equal('heavy' in summary, false, 'the dormancy review never carries the heavy block');
    assert.deepEqual(h.calls, [{ cached: false }]);
  }
  const none = host(book('project', 0, 0));
  assert.equal(await reviewRules({ standingRules: none.standingRules, review: reviewer().review, note: 'N' }), undefined);
  assert.equal(await reviewRules({ standingRules: async () => undefined, review: reviewer().review, note: 'N' }), undefined);
});

test('after a compaction: below both thresholds produces nothing; single >=20000 covers that notebook; combined >=30000 covers both', async () => {
  // Below both thresholds: 19999 single, 29999 combined.
  for (const [pChars, privChars] of [[19999, 0], [15000, 14999]]) {
    const quiet = host(book('project', 30, pChars), book('private', 30, privChars));
    assert.equal(await heavyRuleSection({ standingRules: quiet.standingRules, review: reviewer().review, texts }), '');
    assert.deepEqual(quiet.calls, [{ cached: true }], 'reads the snapshot just fetched, not /context again');
  }

  // Single notebook triggers (20000 + 9999 = 29999 < 30000): only that notebook is named, note still shows both sizes/share.
  const single = host(book('project', 30, 20000), book('private', 30, 9999));
  const singleBlock = await heavyRuleSection({ standingRules: single.standingRules, review: reviewer().review, texts });
  assert.deepEqual(single.calls, [{ cached: true }]);
  assert.ok(singleBlock.startsWith(texts.ruleReviewHeading), singleBlock.slice(0, 80));
  const singleSummary = JSON.parse(singleBlock.slice(texts.ruleReviewHeading.length));
  assert.deepEqual(Object.keys(singleSummary).sort(), ['heavy', 'note', 'rules']);
  assert.equal(singleSummary.rules.length, RULES_SHOWN_HEAVY);
  assert.ok(singleSummary.rules.every(x => x.address.startsWith('note://project/')), 'only the single heavy notebook is named');
  assert.deepEqual(singleSummary.heavy, [{ scope: 'project', rules_chars: 20000 }]);
  assert.deepEqual(Object.keys(singleSummary.heavy[0]).sort(), ['rules_chars', 'scope']);
  assert.match(singleSummary.note, /project 20000 chars \(67%\), private 9999 chars \(33%\); total 29999 chars\./);

  // Combined triggers (15000 + 15000 = 30000): BOTH notebooks covered in rules and heavy, note shows both sizes/share.
  const combined = host(book('project', 30, 15000), book('private', 30, 15000));
  const combinedBlock = await heavyRuleSection({ standingRules: combined.standingRules, review: reviewer().review, texts });
  assert.deepEqual(combined.calls, [{ cached: true }]);
  assert.ok(combinedBlock.startsWith(texts.ruleReviewHeading));
  const combinedSummary = JSON.parse(combinedBlock.slice(texts.ruleReviewHeading.length));
  assert.deepEqual(Object.keys(combinedSummary).sort(), ['heavy', 'note', 'rules']);
  assert.equal(combinedSummary.rules.length, RULES_SHOWN_HEAVY);
  assert.ok(combinedSummary.rules.some(x => x.address.startsWith('note://project/')), 'combined review names project rules');
  assert.ok(combinedSummary.rules.some(x => x.address.startsWith('note://private/')), 'combined review names private rules');
  assert.deepEqual(combinedSummary.heavy, [
    { scope: 'project', rules_chars: 15000 },
    { scope: 'private', rules_chars: 15000 },
  ]);
  for (const entry of combinedSummary.heavy) assert.deepEqual(Object.keys(entry).sort(), ['rules_chars', 'scope']);
  assert.match(combinedSummary.note, /project 15000 chars \(50%\), private 15000 chars \(50%\); total 30000 chars\./);
  assert.ok(combinedBlock.length < 2500, `the block stays small (${combinedBlock.length})`);

  // Combined also triggers when one notebook is >=20000 and total >=30000: covers BOTH notebooks.
  const large = host(book('project', 809, 99162), book('private', 85, 10248));
  const largeBlock = await heavyRuleSection({ standingRules: large.standingRules, review: reviewer().review, texts });
  const largeSummary = JSON.parse(largeBlock.slice(texts.ruleReviewHeading.length));
  assert.equal(largeSummary.rules.length, RULES_SHOWN_HEAVY);
  assert.ok(largeSummary.rules.some(x => x.address.startsWith('note://project/')));
  assert.ok(largeSummary.rules.some(x => x.address.startsWith('note://private/')));
  assert.deepEqual(largeSummary.heavy, [
    { scope: 'project', rules_chars: 99162 },
    { scope: 'private', rules_chars: 10248 },
  ]);
  assert.match(largeSummary.note, /project 99162 chars \(91%\), private 10248 chars \(9%\); total 109410 chars\./);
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
