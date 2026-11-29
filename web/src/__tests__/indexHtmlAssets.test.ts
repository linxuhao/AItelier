/**
 * The shell the SPA is built from: web/index.html.
 *
 * Vite copies web/public verbatim into the build output, so a root-absolute
 * reference in this file either names a file that ships (from web/public) or a
 * source the build rewrites (the /src module entry). A reference that names
 * neither dangles in production: the browser asks the server for it and gets a
 * 404 - the deployed dashboard did exactly that for its icon on every load,
 * because index.html named no icon and web/public did not exist, so Chromium
 * fell back to its automatic GET /favicon.ico.
 *
 * One test per criterion:
 *  1. index.html names a site icon whose file really ships from web/public;
 *  2. every root-absolute href/src in index.html resolves to a file that exists
 *     (under web/public or under web/ as a build source), so a typo in any of
 *     them cannot ship silently.
 *
 * Paths are resolved inside the test bodies: at module scope Vite rewrites
 * `new URL(..., import.meta.url)` into a served asset URL, and jsdom's module-level
 * `import.meta.url` is not then a file: URL (same reason PipelineGraphPaint.test.ts
 * uses `import.meta.dirname` inside its test).
 */
import { describe, expect, it } from 'vitest';
import { existsSync, readFileSync } from 'node:fs';
import { resolve } from 'node:path';

const ROOT_ABSOLUTE = /(?:href|src)="(\/[^"]*)"/g;
const ICON_LINK = /<link[^>]*\brel="icon"[^>]*>/i;

/** web/ - this file lives at web/src/__tests__/indexHtmlAssets.test.ts. */
function webRoot(): string {
  return resolve(import.meta.dirname, '../..');
}

function rootAbsoluteReferences(html: string): string[] {
  const refs: string[] = [];
  for (const match of html.matchAll(ROOT_ABSOLUTE)) {
    const ref = match[1];
    if (!refs.includes(ref)) refs.push(ref);
  }
  return refs;
}

/** Does a root-absolute reference name a real file under `root`? */
function resolvesUnder(root: string, ref: string): boolean {
  const rel = ref.replace(/^\//, '').split(/[?#]/)[0];
  return rel.length > 0 && existsSync(resolve(root, rel));
}

describe('web/index.html asset references', () => {
  it('names a site icon shipped from web/public', () => {
    const web = webRoot();
    const html = readFileSync(resolve(web, 'index.html'), 'utf8');

    const link = html.match(ICON_LINK);
    expect(link, 'index.html declares no <link rel="icon">').not.toBeNull();

    const href = (link![0].match(/\bhref="([^"]+)"/i) || [])[1] || '';
    expect(href.startsWith('/'), `the icon href ${JSON.stringify(href)} must be root-absolute`).toBe(true);
    expect(href.startsWith('/assets/'), 'the icon must not live in the hashed build output').toBe(false);
    expect(
      resolvesUnder(resolve(web, 'public'), href),
      `the icon href ${JSON.stringify(href)} does not resolve to a file under web/public`,
    ).toBe(true);
  });

  it('resolves every root-absolute reference to a shipped file or a build source', () => {
    const web = webRoot();
    const html = readFileSync(resolve(web, 'index.html'), 'utf8');

    const refs = rootAbsoluteReferences(html);
    expect(refs.length).toBeGreaterThan(0);
    const dangling = refs.filter(
      (ref) => !resolvesUnder(resolve(web, 'public'), ref) && !resolvesUnder(web, ref),
    );
    expect(dangling, `index.html references files that do not exist: ${dangling.join(', ')}`).toEqual([]);
  });
});
