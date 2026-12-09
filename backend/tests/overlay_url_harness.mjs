/**
 * Node harness for the stream parameter the overlay pages build.
 *
 * The three pages construct their read URL inline, in a browser script, so
 * pytest cannot import it. This harness pulls the exact `url = ...;`
 * expression out of each page and evaluates it with a stubbed scope: the
 * assertion is on the URL the page would fetch, not on the source text.
 *
 * Run by backend/tests/test_overlay_default_stream.py via node; exits non-zero
 * on the first failure, prints "all assertions passed" on success.
 */

import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.resolve(HERE, '..', '..');

/** Read a page and compile its `url = <expr>;` assignment into a function. */
async function urlBuilder(relPath, marker) {
  const src = await fs.readFile(path.join(ROOT, relPath), 'utf8');
  const at = src.indexOf(marker);
  assert.notEqual(at, -1, `${relPath}: no url assignment containing ${marker}`);
  // The assignment starts earlier on the same line ("const url = '..."), so
  // anchor on that and skip its own '='. The marker's '=' belongs to the query.
  const assignment = src.lastIndexOf('url =', at);
  assert.notEqual(assignment, -1, `${relPath}: no "url =" before ${marker}`);
  const start = src.indexOf('=', assignment) + 1;
  const end = src.indexOf(';', start);
  assert.notEqual(end, -1, `${relPath}: url assignment is unterminated`);
  const expr = src.slice(start, end);
  return (scope) => {
    const names = Object.keys(scope);
    // eslint-disable-next-line no-new-func
    const fn = new Function(...names, `return ${expr};`);
    return fn(...names.map((name) => scope[name]));
  };
}

let checks = 0;

async function assertOverlayPage(relPath) {
  const built = await urlBuilder(relPath, '/api/overlay/leaderboard');

  // The page's unscoped state: no ?stream= in the page URL. It must send no
  // stream parameter at all, so the server's resolver picks the stream.
  const unscoped = built({ METRIC: 'likes', SLOTS: 5, stream: '' });
  assert.ok(
    !/[?&]stream=/.test(unscoped),
    `${relPath}: unscoped page still sends a stream parameter: ${unscoped}`,
  );
  assert.ok(unscoped.includes('limit=5'), `${relPath}: limit lost: ${unscoped}`);
  checks += 1;

  // An explicit ?stream= must survive exactly as given.
  const scoped = built({ METRIC: 'likes', SLOTS: 5, stream: 'alpha' });
  assert.ok(
    scoped.includes('&stream=alpha'),
    `${relPath}: explicit stream dropped: ${scoped}`,
  );
  checks += 1;
}

await assertOverlayPage('frontend/overlays/mostlikes.html');
await assertOverlayPage('frontend/overlays/mostcomments.html');

const events = await urlBuilder('frontend/events.html', '/api/events?limit=');
const eventsUnscoped = events({ BACKFILL: 200, stream: '' });
assert.ok(
  !/[?&]stream=/.test(eventsUnscoped),
  `frontend/events.html: unscoped log still sends a stream parameter: ${eventsUnscoped}`,
);
checks += 1;
const eventsAll = events({ BACKFILL: 200, stream: 'all' });
assert.ok(
  !/[?&]stream=/.test(eventsAll),
  `frontend/events.html: 'all' should stay unscoped: ${eventsAll}`,
);
checks += 1;
const eventsScoped = events({ BACKFILL: 200, stream: 'alpha' });
assert.ok(
  eventsScoped.includes('&stream=alpha'),
  `frontend/events.html: explicit stream dropped: ${eventsScoped}`,
);
checks += 1;

assert.ok(checks >= 7, `expected at least 7 checks, ran ${checks}`);
console.log(`all assertions passed (${checks} checks)`);
