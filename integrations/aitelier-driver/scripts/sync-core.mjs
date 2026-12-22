// Copies the shared core/ into each host plugin's vendored folder. A plugin installed from a
// marketplace gets only its own folder, so it cannot import ../core; it carries a copy instead.
//
//   node scripts/sync-core.mjs           write the copies
//   node scripts/sync-core.mjs --check   exit 1 if any copy differs from core/
import { existsSync, mkdirSync, readdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { join } from 'node:path'

const ROOT = new URL('..', import.meta.url).pathname
const CORE = 'core'
/** Each plugin's vendored copy of core/, relative to the repository root. */
const TARGETS = ['claude/src']
const header = (name) =>
  `// GENERATED from ${CORE}/${name} by scripts/sync-core.mjs. Do not edit: edit ${CORE}/${name} and run npm run sync.\n`

const sources = readdirSync(join(ROOT, CORE), { withFileTypes: true }).map((d) => {
  if (!d.isFile() || !/\.tsx?$/.test(d.name)) throw new Error(`${CORE}/${d.name}: only flat .ts/.tsx files are synced`)
  return d.name
})
const expected = new Map(sources.map((n) => [n, header(n) + readFileSync(join(ROOT, CORE, n), 'utf8')]))

const check = process.argv.includes('--check')
const problems = []
for (const target of TARGETS) {
  const dir = join(ROOT, target)
  if (!check) mkdirSync(dir, { recursive: true })
  const present = existsSync(dir) ? readdirSync(dir) : []
  for (const [name, text] of expected) {
    const path = join(dir, name)
    const same = existsSync(path) && readFileSync(path, 'utf8') === text
    if (same) continue
    if (check) problems.push(`${target}/${name}: ${existsSync(path) ? 'differs from' : 'missing, in'} ${CORE}/${name}`)
    else writeFileSync(path, text)
  }
  for (const name of present.filter((n) => !expected.has(n))) {
    const path = join(dir, name)
    const generated = readFileSync(path, 'utf8').startsWith('// GENERATED from ')
    if (check || !generated) problems.push(`${target}/${name}: not in ${CORE}/${generated ? '' : ' (and not generated: remove it by hand)'}`)
    else rmSync(path)
  }
}
if (problems.length) {
  console.error(problems.join('\n') + (check ? '\nRun: npm run sync' : ''))
  process.exit(1)
}
console.log(check ? `vendored core matches ${CORE}/ in ${TARGETS.join(', ')}` : `synced ${CORE}/ into ${TARGETS.join(', ')}`)
