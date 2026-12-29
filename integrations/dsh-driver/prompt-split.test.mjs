/** Plugin step 4: driver.md / worker.md were split into dsh-director's generic
 *  director.md / worker.md and this adapter's state.md / worker-state.md. Content
 *  moved, it was not rewritten: every sentence of the originals (test-fixtures/
 *  *.step2.md) is in exactly one of the halves (or explicitly migrated to a served
 *  State guide section listed under moved_to_guide), verbatim, except the few
 *  reworded ones prompt-split.json lists (each with its original), the one sentence
 *  the spec keeps in both, and the additions it lists (added_to_generic,
 *  added_to_local) - nothing else. */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';

const read = path => readFileSync(new URL(path, import.meta.url), 'utf8');
const spec = JSON.parse(read('./prompt-split.json'));
// The splitter the spec was written with: paragraphs, whitespace flattened, then
// sentence ends followed by a capital, a quote/paren/backtick or a tool name.
const sentences = text => text.trim().split(/\n\s*\n/).flatMap(paragraph =>
  paragraph.split(/\s+/).join(' ').split(/(?<=[.!?])\s+(?=[A-Z"(`]|run_pipeline|todo_|watch_|idle_)/));
const unreword = Object.fromEntries(Object.entries(spec.reworded).map(([original, generic]) => [generic, original]));

/** Extract one `## <Heading>` section from core/state_driver_guide.py by slug, using the
 *  same heading-to-slug rule as `_slug` / `_split_sections` in that file. */
function guideSectionTextFromSource(slug) {
  const source = read('../../core/state_driver_guide.py');
  const start = source.indexOf('STATE_DRIVER_GUIDE = """');
  assert.ok(start >= 0, 'STATE_DRIVER_GUIDE literal not found');
  const bodyStart = start + 'STATE_DRIVER_GUIDE = """'.length;
  const bodyEnd = source.indexOf('\n"""', bodyStart);
  assert.ok(bodyEnd > bodyStart, 'STATE_DRIVER_GUIDE closing delimiter not found');
  const guide = source.slice(bodyStart, bodyEnd);
  const toSlug = heading => [...heading]
    .map(ch => (/[a-zA-Z0-9]/.test(ch) ? ch.toLowerCase() : '-')).join('')
    .replace(/^-+|-+$/g, '').replace(/-{2,}/g, '-').slice(0, 48);
  const sections = {};
  let heading = 'State DAG director protocol', lines = [];
  for (const line of guide.split('\n')) {
    if (line.startsWith('## ')) {
      sections[toSlug(heading)] = lines.join('\n').trim();
      heading = line.slice(3).trim();
      lines = [line];
    } else lines.push(line);
  }
  sections[toSlug(heading)] = lines.join('\n').trim();
  return sections[slug];
}

for (const [name, original, generic, local] of [
  ['driver', './test-fixtures/driver.step2.md', '../dsh-director/director.md', './state.md'],
  ['worker', './test-fixtures/worker.step2.md', '../dsh-director/worker.md', './worker-state.md']]) {
  test(`${name} prompt: the two halves plus explicit guide migrations hold exactly the original sentences`, () => {
    const before = sentences(read(original));
    const both = (spec.kept_in_both?.[name] ?? []).map(key => {
      const [p, s] = key.split('.').map(Number);
      return read(original).trim().split(/\n\s*\n/)[p - 1].split(/\s+/).join(' ')
        .split(/(?<=[.!?])\s+(?=[A-Z"(`]|run_pipeline|todo_|watch_|idle_)/)[s - 1];
    });
    const added = spec.added_to_generic?.[name] ?? [];
    const addedLocal = spec.added_to_local?.[name] ?? [];
    const migrations = spec.moved_to_guide?.[name] ?? [];
    const moved = migrations.flatMap(m => m.sentences ?? []);
    const pointers = migrations.flatMap(m => m.resident_pointer ?? []);
    const genericSentences = sentences(read(generic));
    const localSentences = sentences(read(local));
    for (const sentence of added) assert.ok(genericSentences.includes(sentence), 'listed addition missing: ' + sentence);
    for (const sentence of addedLocal) assert.ok(localSentences.includes(sentence), 'listed local addition missing: ' + sentence);
    for (const sentence of pointers) assert.ok(localSentences.includes(sentence), 'listed resident pointer missing: ' + sentence);
    for (const sentence of moved) {
      assert.ok(!localSentences.includes(sentence), 'migrated sentence still in local prompt: ' + sentence);
      assert.ok(!genericSentences.includes(sentence), 'migrated sentence leaked into generic prompt: ' + sentence);
    }
    const after = [
      ...genericSentences.filter(s => !added.includes(s)).map(s => unreword[s] ?? s),
      ...localSentences.filter(s => !pointers.includes(s) && !addedLocal.includes(s)),
      ...moved,
    ];
    assert.deepEqual([...after].sort(), [...before, ...both].sort());
  });
}

test('every reworded sentence is in the generic half, and only those are reworded', () => {
  const generic = sentences(read('../dsh-director/director.md'));
  for (const reworded of Object.values(spec.reworded)) assert.ok(generic.includes(reworded), reworded);
  assert.equal(Object.keys(spec.reworded).length, 5);
});

test('migrated browser-playtest manual lives intact in guide://browser-playtest and state.md keeps only trigger, pointer and guardrails', () => {
  const migrations = spec.moved_to_guide?.driver ?? [];
  const playtest = migrations.find(m => m.destination === 'guide://browser-playtest');
  assert.ok(playtest && playtest.sentences.length > 0, 'guide://browser-playtest migration must be declared');
  const sectionText = guideSectionTextFromSource('browser-playtest');
  assert.ok(sectionText, '## Browser playtest section missing from core/state_driver_guide.py');
  const flatSection = sectionText.split(/\s+/).join(' ');
  for (const sentence of playtest.sentences) {
    assert.ok(flatSection.includes(sentence), 'migrated sentence missing from guide://browser-playtest: ' + sentence);
  }
  const stateMd = read('./state.md').split(/\s+/).join(' ');
  const directorMd = read('../dsh-director/director.md');
  assert.ok(stateMd.includes('guide://browser-playtest'), 'state.md must point to guide://browser-playtest');
  for (const guardrail of [
    'Godot web-canvas playtest',
    'one session per attempt',
    'one client at a time',
    'IndexedDB /userfs',
    'attempt evidence dir',
    'clean-pwmcp.sh',
    'keeps game saves, refuses while a session is active, never touches attempt_reports',
    'hand the playtest to another driver',
  ]) assert.ok(stateMd.includes(guardrail), 'resident state.md missing guardrail: ' + guardrail);
  for (const manualDetail of [
    'browser_run_code_unsafe',
    'newCDPSession',
    'Input.imeSetComposition',
    'mouse_click_xy',
    'click-log.jsonl',
    'tesseract/OCR',
    '127.0.0.1:8931',
  ]) assert.ok(!stateMd.includes(manualDetail), 'resident state.md still carries long manual detail: ' + manualDetail);
  assert.ok(!directorMd.includes('guide://browser-playtest'), 'generic director.md must stay independent of guide://browser-playtest');
});
