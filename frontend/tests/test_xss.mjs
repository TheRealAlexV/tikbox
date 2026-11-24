/**
 * TikBox overlay XSS regression test.
 *
 * Plain Node, no framework, no dependency. Run:
 *   node frontend/tests/test_xss.mjs
 *
 * It exercises the shared helpers in overlay-client.js against a minimal
 * DOM shim (so the text-node builders are testable) and statically scans the
 * overlay HTML for any remaining event-data HTML sink.
 */
import assert from 'node:assert/strict';
import { readFileSync, readdirSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { createRequire } from 'node:module';

const HERE = dirname(fileURLToPath(import.meta.url));
// The widgets still live in the served overlay directory; only the tests moved
// out of it so the overlay route cannot hand them to the internet as text.
const OVERLAYS = join(HERE, '..', 'overlays');
const require = createRequire(import.meta.url);

/* ---- minimal DOM shim (only what the helpers touch) ---- */
class FakeNode {
  constructor(tag) {
    this.tagName = tag;
    this.nodeType = 1;
    this.className = '';
    this.children = [];
    this._ownText = '';
  }
  set textContent(v) {
    this._ownText = v == null ? '' : String(v);
    this.children = [];
  }
  get textContent() {
    return this._ownText + this.children.map((c) => c.textContent).join('');
  }
  appendChild(node) {
    this.children.push(node);
    return node;
  }
  get firstChild() {
    return this.children[0] || null;
  }
}
const textNode = (t) => ({ nodeType: 3, textContent: String(t), children: [] });

globalThis.document = {
  createElement: (tag) => new FakeNode(tag),
  createTextNode: (t) => textNode(t),
  createDocumentFragment: () => {
    const f = new FakeNode('#fragment');
    f.nodeType = 11;
    return f;
  },
};

const { TikBoxSafe } = require('../overlays/overlay-client.js');
const {
  DEFAULT_AVATAR,
  escapeHtml,
  setText,
  buildTextFragment,
  safeAvatarUrl,
  setAvatar,
} = TikBoxSafe;

/* ---- tiny test runner ---- */
let passed = 0;
const failures = [];
function test(name, fn) {
  try {
    fn();
    passed += 1;
    console.log(`ok   ${name}`);
  } catch (err) {
    failures.push({ name, err });
    console.log(`FAIL ${name}\n     ${err.message}`);
  }
}

/* ---- 1. script tag renders as literal text ---- */
test('escapeHtml neutralises <script>', () => {
  assert.equal(
    escapeHtml('<script>alert(1)</script>'),
    '&lt;script&gt;alert(1)&lt;/script&gt;'
  );
});

test('<script> in a text part stays literal text, no script node', () => {
  const frag = buildTextFragment([{ text: '<script>alert(1)</script>' }]);
  assert.equal(frag.textContent, '<script>alert(1)</script>');
  assert.match(frag.textContent, /^<script>alert\(1\)<\/script>$/);
  assert.ok(!frag.children.some((c) => c.tagName === 'script'));
});

test('strong emphasis is preserved as real <strong> elements', () => {
  const frag = buildTextFragment([
    { text: '@bob', strong: true },
    { text: ' sent ' },
    { text: 'Rose', strong: true },
    { text: ' x2!' },
  ]);
  assert.equal(frag.children[0].tagName, 'strong');
  assert.equal(frag.children[0].textContent, '@bob');
  assert.equal(frag.children[2].tagName, 'strong');
  assert.equal(frag.children[2].textContent, 'Rose');
  assert.equal(frag.textContent, '@bob sent Rose x2!');
});

/* ---- 2. attribute-context breakout is impossible ---- */
test('"> <img onerror> cannot escape the src attribute', () => {
  const img = new FakeNode('img');
  setAvatar(img, 'x"><img src=1 onerror=alert(1)>');
  assert.equal(img.src, DEFAULT_AVATAR);
  assert.ok(!String(img.src).includes('onerror'));
  assert.ok(!String(img.src).includes('<'));
});

test('username/gift text cannot break out of a text node', () => {
  const frag = buildTextFragment([
    { text: '@"><img src=1 onerror=x>', strong: true },
    { text: ' sent ' },
    { text: '"><svg onload=alert(1)>', strong: true },
  ]);
  assert.ok(!frag.children.some((c) => c.tagName === 'img' || c.tagName === 'svg'));
  assert.equal(frag.textContent, '@"><img src=1 onerror=x> sent "><svg onload=alert(1)>');
});

/* ---- 3. dangerous avatar schemes rejected ---- */
test('javascript: avatar rejected -> bundled fallback', () => {
  assert.equal(safeAvatarUrl('javascript:alert(1)'), DEFAULT_AVATAR);
});

test('data: avatar rejected -> bundled fallback', () => {
  assert.equal(
    safeAvatarUrl("data:image/svg+xml,<svg xmlns='http://www.w3.org/2000/svg' onload=alert(1)>"),
    DEFAULT_AVATAR
  );
});

test('blob: avatar rejected -> bundled fallback', () => {
  assert.equal(safeAvatarUrl('blob:https://evil.example/x'), DEFAULT_AVATAR);
});

test('non-https and lookalike hosts rejected', () => {
  assert.equal(safeAvatarUrl('http://p16-sign.tiktokcdn-us.com/x.jpg'), DEFAULT_AVATAR);
  assert.equal(safeAvatarUrl('https://evil.example/x.jpg'), DEFAULT_AVATAR);
  assert.equal(safeAvatarUrl('https://tiktokcdn.com.evil.example/x.jpg'), DEFAULT_AVATAR);
  assert.equal(safeAvatarUrl('https://evil-tiktokcdn.com/x.jpg'), DEFAULT_AVATAR);
  assert.equal(safeAvatarUrl('not a url'), DEFAULT_AVATAR);
  assert.equal(safeAvatarUrl(null), DEFAULT_AVATAR);
});

/* ---- 4. a genuine TikTok CDN avatar passes ---- */
test('valid https TikTok CDN avatar passes through', () => {
  assert.equal(
    safeAvatarUrl('https://p16-sign.tiktokcdn-us.com/x.jpg'),
    'https://p16-sign.tiktokcdn-us.com/x.jpg'
  );
  assert.equal(
    safeAvatarUrl('https://p19-sign.tiktokcdn.com/aws/x.webp'),
    'https://p19-sign.tiktokcdn.com/aws/x.webp'
  );
  assert.equal(
    safeAvatarUrl('https://p3-sign.ibytedtos.com/x.jpg'),
    'https://p3-sign.ibytedtos.com/x.jpg'
  );
});

test('fallback makes no network request (local path)', () => {
  assert.ok(DEFAULT_AVATAR.startsWith('/overlays/'));
  assert.ok(!/^https?:/.test(DEFAULT_AVATAR));
});

/* ---- 5. hostile unicode survives as plain text ---- */
test('zero-width, RTL override and emoji survive as text', () => {
  const hostile = '\u200b\u202eRTL\u202c 你好 🎁 \u200d';
  const el = new FakeNode('div');
  setText(el, hostile);
  assert.equal(el.textContent, hostile);
  const frag = buildTextFragment([{ text: hostile, strong: true }]);
  assert.equal(frag.textContent, hostile);
});

/* ---- 6. static scan: no event-data HTML sink remains ---- */
test('no event-derived innerHTML / interpolated src in overlay HTML', () => {
  const htmlFiles = readdirSync(OVERLAYS).filter((f) => f.endsWith('.html'));
  assert.ok(htmlFiles.length > 0, 'expected overlay HTML files');
  const offenders = [];
  for (const file of htmlFiles) {
    const src = readFileSync(join(OVERLAYS, file), 'utf8');
    const re = /innerHTML\s*=\s*([^;]*)/g;
    let m;
    while ((m = re.exec(src))) {
      const rhs = m[1].trim();
      // Only a static empty-string clear is allowed.
      if (rhs !== "''" && rhs !== '""') offenders.push(`${file}: innerHTML = ${rhs.slice(0, 40)}`);
    }
    if (/src\s*=\s*["']\$\{/.test(src)) offenders.push(`${file}: templated src attribute`);
  }
  assert.deepEqual(offenders, []);
});

test('the three named sinks are gone', () => {
  const alerts = readFileSync(join(OVERLAYS, 'alerts.html'), 'utf8');
  const feed = readFileSync(join(OVERLAYS, 'eventfeed.html'), 'utf8');
  const throne = readFileSync(join(OVERLAYS, 'throne.html'), 'utf8');
  assert.ok(!alerts.includes('messageEl.innerHTML'));
  assert.ok(!feed.includes('<img class="feed-avatar"'));
  assert.ok(!/avatarEl\.src\s*=\s*(item\.avatar|avatar)/.test(alerts + throne));
});

/* ---- summary ---- */
console.log(`\n${passed} passed, ${failures.length} failed`);
if (failures.length > 0) process.exitCode = 1;
