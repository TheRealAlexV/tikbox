/**
 * Chat-translation queue contract.
 *
 * The operator reports were "translation works from the oldest message" and
 * "it stopped and never came back". Both are ordering/state bugs, so the queue
 * mechanics live in one self-contained block of events.html and this test runs
 * that shipped block with a fake clock and a fake engine.
 *
 * Plain Node, no browser. Run:
 *   node frontend/tests/test_tl_queue.mjs
 */
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';

const html = readFileSync(new URL('../events.html', import.meta.url), 'utf8');

function extractCore() {
  const start = html.indexOf('/* --- tl-queue-core:start');
  const end = html.indexOf('/* --- tl-queue-core:end');
  assert.ok(start > 0 && end > start, 'tl-queue-core markers are gone from events.html');
  const close = html.indexOf('*/', end);
  const code = html.slice(start, close + 2);
  return new Function(`${code}\nreturn TikBoxTranslationQueue;`)();
}

const TikBoxTranslationQueue = extractCore();
const tick = () => new Promise((resolve) => setImmediate(resolve));

/* A clock the test moves by hand: every wait in the queue is scheduled on it,
   so "ten seconds later" costs nothing. */
function makeClock() {
  let now = 0;
  let nextId = 1;
  const timers = new Map();
  return {
    now: () => now,
    setTimeout(fn, ms) {
      const id = nextId++;
      timers.set(id, { at: now + Math.max(0, ms), fn });
      return id;
    },
    clearTimeout(id) { timers.delete(id); },
    advance(ms) {
      const target = now + ms;
      for (;;) {
        let pick = null;
        for (const [id, timer] of timers) {
          if (timer.at <= target && (pick === null || timer.at < timers.get(pick).at)) pick = id;
        }
        if (pick === null) break;
        const timer = timers.get(pick);
        timers.delete(pick);
        now = Math.max(now, timer.at);
        timer.fn();
      }
      now = target;
    },
    size: () => timers.size
  };
}

/* An engine whose answer the test releases, so "in flight" is a real state. */
function makeHeldEngine() {
  const calls = [];
  let held = null;
  return {
    calls,
    send(texts) {
      calls.push(texts.slice());
      return new Promise((resolve, reject) => { held = { resolve, reject }; });
    },
    resolveAll() {
      const current = held;
      held = null;
      const texts = calls[calls.length - 1];
      current.resolve(texts.map((text) => ({ translated: text })));
    },
    resolveWith(results) {
      const current = held;
      held = null;
      current.resolve(results);
    },
    fail(err) {
      const current = held;
      held = null;
      current.reject(err);
    },
    get last() { return calls[calls.length - 1]; }
  };
}

function makeSlowEngine(latencyMs, clock) {
  const calls = [];
  return {
    calls,
    send(texts) {
      calls.push(texts.slice());
      return new Promise((resolve) => {
        clock.setTimeout(() => {
          resolve(texts.map((text) => ({ translated: text })));
        }, latencyMs);
      });
    }
  };
}

function createQueue(engine, clock, extra = {}) {
  const seen = { results: [], dropped: [], states: [] };
  const queue = TikBoxTranslationQueue.create({
    send: (texts) => engine.send(texts),
    onResults: (picked) => seen.results.push(picked.map((entry) => entry.item.id)),
    onDrop: (item) => seen.dropped.push(item.id),
    onState: (state) => seen.states.push(state),
    now: clock.now,
    setTimeout: clock.setTimeout,
    clearTimeout: clock.clearTimeout,
    random: () => 0.5,      // jitter factor 1.0: waits are exact
    batchMs: 1000,
    cap: 60,
    ...extra
  });
  return { queue, seen };
}

let passed = 0;
async function test(name, fn) {
  await fn();
  passed += 1;
  console.log(`  ok ${name}`);
}

console.log('chat translation queue');

await test('newest message is in the first batch and the oldest is shed', async () => {
  const clock = makeClock();
  const engine = makeHeldEngine();
  const { queue, seen } = createQueue(engine, clock);
  queue.start();
  for (let i = 1; i <= 60; i++) queue.enqueue({ id: `m${i}`, text: `msg ${i}`, target: 'en' });
  queue.enqueue({ id: 'm61', text: 'msg 61', target: 'en' });

  assert.equal(queue.pendingLength(), 60, 'the cap holds at 60');
  assert.deepEqual(seen.dropped, ['m1'], 'the oldest message is the one shed, not the newest');

  clock.advance(1000);
  assert.equal(engine.calls.length, 1);
  assert.equal(engine.calls[0][0], 'msg 61', 'the newest message leaves first');
  assert.deepEqual(engine.calls[0], [
    'msg 61', 'msg 60', 'msg 59', 'msg 58', 'msg 57', 'msg 56', 'msg 55', 'msg 54',
    'msg 53', 'msg 52', 'msg 51', 'msg 50', 'msg 49', 'msg 48', 'msg 47', 'msg 46',
    'msg 45', 'msg 44', 'msg 43', 'msg 42'
  ]);
  assert.ok(!engine.calls[0].includes('msg 1'), 'the shed oldest must not be in the batch');

  engine.resolveAll();
  await tick();
  assert.equal(queue.stats.sent, 20);
  assert.equal(queue.stats.translated, 20);
  assert.equal(queue.pendingLength(), 40);
  assert.equal(queue.stats.dropped, 1);
});

await test('a fresh message while a batch is in flight goes out next, ahead of the backlog', async () => {
  const clock = makeClock();
  const engine = makeHeldEngine();
  const { queue } = createQueue(engine, clock);
  queue.start();
  queue.enqueue({ id: 'a', text: 'old a', target: 'en' });
  queue.enqueue({ id: 'b', text: 'old b', target: 'en' });
  queue.enqueue({ id: 'c', text: 'old c', target: 'en' });

  clock.advance(1000);
  assert.deepEqual(engine.last, ['old c', 'old b', 'old a']);

  // Arrives while that request is unanswered.
  queue.enqueue({ id: 'fresh', text: 'brand new', target: 'en' });
  assert.equal(queue.stats.inFlight, 3);
  assert.equal(queue.pendingLength(), 4, 'the in-flight three plus the new one');

  engine.resolveAll();
  await tick();
  clock.advance(1000);
  assert.deepEqual(engine.last, ['brand new'], 'the fresh row is first once the engine frees up');
});

await test('one row the engine could not do does not wedge the queue', async () => {
  const clock = makeClock();
  const engine = makeHeldEngine();
  const { queue, seen } = createQueue(engine, clock);
  queue.start();
  queue.enqueue({ id: 'bad', text: 'one', target: 'en' });
  queue.enqueue({ id: 'good1', text: 'two', target: 'en' });
  queue.enqueue({ id: 'good2', text: 'three', target: 'en' });
  clock.advance(1000);

  engine.resolveWith([{ error: 'engine' }, { translated: 'zwei' }, { translated: 'drei' }]);
  await tick();
  assert.equal(queue.pendingLength(), 0, 'the errored row is retired, not left queued');
  assert.equal(queue.stats.queued, 0);
  assert.equal(queue.stats.translated, 2);
  assert.equal(queue.stats.failed, 1);
  assert.equal(queue.stats.state, 'idle');
  assert.equal(clock.size(), 0, 'no retry timer is left behind');
  assert.deepEqual(seen.results, [['good2', 'good1', 'bad']], 'the other rows in the batch still landed');
});

await test('429 pauses for Retry-After, then resumes and clears the note', async () => {
  const clock = makeClock();
  const engine = makeHeldEngine();
  const { queue } = createQueue(engine, clock);
  queue.start();
  queue.enqueue({ id: 'x', text: 'hello', target: 'en' });
  clock.advance(1000);

  const limited = new Error('rate limited');
  limited.status = 429;
  limited.retryAfter = 7;
  engine.fail(limited);
  await tick();

  assert.equal(queue.stats.state, 'paused');
  assert.equal(queue.retryIn(), 7);
  assert.equal(queue.stats.backoffMs, 7000);
  assert.equal(queue.stats.failed, 0, 'a rate limit is not a translation failure');

  clock.advance(6999);
  assert.equal(engine.calls.length, 1, 'nothing is sent before Retry-After elapses');
  clock.advance(1);
  assert.equal(engine.calls.length, 2, 'the retry goes out when the wait is over');
  assert.equal(engine.last[0], 'hello', 'the paused batch was not lost');

  engine.resolveAll();
  await tick();
  assert.equal(queue.stats.state, 'idle');
  assert.equal(queue.stats.backoffMs, 0);
  assert.equal(queue.pendingLength(), 0);
});

await test('a cold-start timeout retries once immediately before counting as failure', async () => {
  const clock = makeClock();
  const engine = makeHeldEngine();
  const { queue } = createQueue(engine, clock);
  queue.start();
  queue.enqueue({ id: 'cold', text: 'first ever', target: 'en' });
  clock.advance(1000);
  assert.equal(engine.calls.length, 1);

  const timeout = new Error('timeout');
  timeout.timeout = true;
  engine.fail(timeout);
  await tick();

  assert.equal(queue.stats.failed, 0, 'the cold start is not a failure yet');
  assert.equal(queue.retryIn(), 0, 'the retry is immediate, not a backoff');
  clock.advance(0);
  assert.equal(engine.calls.length, 2, 'one immediate retry happened');

  engine.resolveAll();
  await tick();
  assert.equal(queue.stats.state, 'idle');
  assert.equal(queue.stats.translated, 1);
});

await test('backoff grows and caps at 30 s, and a success resets it', async () => {
  const clock = makeClock();
  const engine = makeHeldEngine();
  const { queue } = createQueue(engine, clock);
  queue.start();
  queue.enqueue({ id: 'f', text: 'try', target: 'en' });
  clock.advance(1000);

  const waits = [];
  for (let attempt = 0; attempt < 7; attempt++) {
    engine.fail(new Error('engine down'));
    await tick();
    waits.push(queue.stats.backoffMs);
    if (attempt < 6) clock.advance(queue.stats.backoffMs);
  }
  assert.deepEqual(waits, [1000, 2000, 4000, 8000, 16000, 30000, 30000]);
  assert.equal(queue.stats.state, 'unavailable', 'repeated failures say unavailable');

  clock.advance(30000);
  engine.resolveAll();
  await tick();
  assert.equal(queue.stats.state, 'idle', 'a success clears unavailable without a reload');
  assert.equal(queue.stats.backoffMs, 0);
});

await test('500 messages against a slow engine never exceed the cap or leak timers', async () => {
  const clock = makeClock();
  const engine = makeSlowEngine(300, clock);
  const { queue, seen } = createQueue(engine, clock);
  queue.start();

  let peak = 0;
  for (let i = 0; i < 500; i++) {
    queue.enqueue({ id: `s${i}`, text: `slow ${i}`, target: 'en' });
    peak = Math.max(peak, queue.pendingLength());
  }
  assert.equal(peak, 60, 'the pending queue is capped while hundreds arrive');
  assert.equal(queue.stats.dropped, 440, 'every message past the cap is shed, not queued');

  // 25 batches of 20 texts at one per second, plus the 300 ms answers.
  for (let step = 0; step < 60; step++) {
    clock.advance(1000);
    await tick();
  }
  assert.equal(queue.pendingLength(), 0);
  assert.equal(queue.stats.queued, 0);
  assert.equal(queue.stats.sent, 60, 'only the surviving 60 were ever paid for');
  assert.equal(queue.stats.translated, 60);
  assert.equal(queue.stats.dropped, 440);
  assert.equal(seen.dropped.length, 440);
  assert.equal(clock.size(), 0, 'no timer outlives the queue');
});

await test('the state line words paused and unavailable differently', async () => {
  assert.match(html, /s === 'paused'[\s\S]{0,160}events\.tl_retrying/);
  assert.match(html, /s === 'unavailable'[\s\S]{0,80}events\.tl_unavailable/);
  const en = JSON.parse(readFileSync(new URL('../locales/en.json', import.meta.url), 'utf8'));
  assert.equal(en.strings['events.tl_retrying'], 'paused, retrying in {n}s');
  assert.equal(en.strings['events.tl_skipped'], 'not translated');
  assert.equal(en.strings['events.tl_unavailable'], 'translation unavailable');
});

console.log(`\n${passed} passed`);
