#!/usr/bin/env node
/**
 * TikBox key art generator.
 *
 * Writes a real 144x144 RGBA PNG for every slug the manifest's States[].Image
 * names as `Images/<slug>.png`, into the plugin's own `Images/` folder. deploy.js
 * copies those files page-local, so the same relative ref resolves in both the
 * manifest (plugin-relative) and the profile (page-relative) — the two image
 * bug classes from stream-deck §4.3 fixed once.
 *
 * No dependencies: PNG chunks are built by hand over zlib.deflateSync.
 * Rendered at 3x and box-downsampled so edges are not aliased.
 */
'use strict';

const fs = require('fs');
const path = require('path');
const zlib = require('zlib');

const PLUGIN_DIR = path.resolve(__dirname, '..', 'com.alex.tikbox.sdPlugin');
const OUT_DIR = path.join(PLUGIN_DIR, 'Images');
const SIZE = 144;
const SS = 3; // supersample
const W = SIZE * SS;

// ---------------------------------------------------------------- png writer
const CRC_TABLE = (() => {
  const t = new Int32Array(256);
  for (let n = 0; n < 256; n++) {
    let c = n;
    for (let k = 0; k < 8; k++) c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1;
    t[n] = c;
  }
  return t;
})();

function crc32(buf) {
  let c = 0xffffffff;
  for (let i = 0; i < buf.length; i++) c = CRC_TABLE[(c ^ buf[i]) & 0xff] ^ (c >>> 8);
  return (c ^ 0xffffffff) >>> 0;
}

function chunk(type, data) {
  const len = Buffer.alloc(4);
  len.writeUInt32BE(data.length, 0);
  const body = Buffer.concat([Buffer.from(type, 'ascii'), data]);
  const crc = Buffer.alloc(4);
  crc.writeUInt32BE(crc32(body), 0);
  return Buffer.concat([len, body, crc]);
}

function encodePng(rgba, width, height) {
  const stride = width * 4;
  const raw = Buffer.alloc((stride + 1) * height);
  for (let y = 0; y < height; y++) {
    raw[y * (stride + 1)] = 0; // filter: none
    rgba.copy(raw, y * (stride + 1) + 1, y * stride, y * stride + stride);
  }
  const ihdr = Buffer.alloc(13);
  ihdr.writeUInt32BE(width, 0);
  ihdr.writeUInt32BE(height, 4);
  ihdr[8] = 8; // bit depth
  ihdr[9] = 6; // RGBA
  ihdr[10] = 0;
  ihdr[11] = 0;
  ihdr[12] = 0;
  return Buffer.concat([
    Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]),
    chunk('IHDR', ihdr),
    chunk('IDAT', zlib.deflateSync(raw, { level: 9 })),
    chunk('IEND', Buffer.alloc(0)),
  ]);
}

// ---------------------------------------------------------------- raster
function newCanvas() {
  const px = Buffer.alloc(W * W * 4); // transparent
  const blend = (i, r, g, b, a) => {
    const dst = px[i + 3] / 255;
    const src = a;
    const out = src + dst * (1 - src);
    if (out <= 0) return;
    px[i] = Math.round((r * src + px[i] * dst * (1 - src)) / out);
    px[i + 1] = Math.round((g * src + px[i + 1] * dst * (1 - src)) / out);
    px[i + 2] = Math.round((b * src + px[i + 2] * dst * (1 - src)) / out);
    px[i + 3] = Math.round(out * 255);
  };
  const set = (x, y, c, alpha) => {
    if (x < 0 || y < 0 || x >= W || y >= W) return;
    const i = (y * W + x) * 4;
    const a = alpha === undefined ? (c.length === 4 ? c[3] : 1) : alpha;
    if (a >= 1) {
      px[i] = c[0];
      px[i + 1] = c[1];
      px[i + 2] = c[2];
      px[i + 3] = 255;
    } else {
      blend(i, c[0], c[1], c[2], a);
    }
  };
  return { px, set };
}

const s = (v) => Math.round(v * SS); // scale a design coordinate

function fillRoundRect(ctx, x, y, w, h, r, color) {
  const X = s(x), Y = s(y), Wd = s(w), H = s(h), R = s(r);
  for (let yy = Y; yy < Y + H; yy++) {
    for (let xx = X; xx < X + Wd; xx++) {
      const cx = Math.min(Math.max(xx, X + R), X + Wd - R);
      const cy = Math.min(Math.max(yy, Y + R), Y + H - R);
      const dx = xx - cx;
      const dy = yy - cy;
      if (dx * dx + dy * dy <= R * R + R) ctx.set(xx, yy, color);
    }
  }
}

function fillCircle(ctx, cx, cy, r, color) {
  const X = s(cx), Y = s(cy), R = s(r);
  for (let yy = Y - R; yy <= Y + R; yy++) {
    for (let xx = X - R; xx <= X + R; xx++) {
      const dx = xx - X, dy = yy - Y;
      if (dx * dx + dy * dy <= R * R) ctx.set(xx, yy, color);
    }
  }
}

function ring(ctx, cx, cy, r, thick, color) {
  const X = s(cx), Y = s(cy), R = s(r), T = s(thick / 2);
  for (let yy = Y - R - T; yy <= Y + R + T; yy++) {
    for (let xx = X - R - T; xx <= X + R + T; xx++) {
      const d = Math.sqrt((xx - X) ** 2 + (yy - Y) ** 2);
      if (Math.abs(d - R) <= T) ctx.set(xx, yy, color);
    }
  }
}

function line(ctx, x1, y1, x2, y2, w, color) {
  const X1 = s(x1), Y1 = s(y1), X2 = s(x2), Y2 = s(y2), T = s(w / 2);
  const minX = Math.min(X1, X2) - T, maxX = Math.max(X1, X2) + T;
  const minY = Math.min(Y1, Y2) - T, maxY = Math.max(Y1, Y2) + T;
  const vx = X2 - X1, vy = Y2 - Y1;
  const len2 = vx * vx + vy * vy || 1;
  for (let yy = minY; yy <= maxY; yy++) {
    for (let xx = minX; xx <= maxX; xx++) {
      let t = ((xx - X1) * vx + (yy - Y1) * vy) / len2;
      t = Math.max(0, Math.min(1, t));
      const px = X1 + t * vx, py = Y1 + t * vy;
      if ((xx - px) ** 2 + (yy - py) ** 2 <= T * T) ctx.set(xx, yy, color);
    }
  }
}

function poly(ctx, points, color) {
  const pts = points.map(([x, y]) => [s(x), s(y)]);
  const minX = Math.min(...pts.map((p) => p[0]));
  const maxX = Math.max(...pts.map((p) => p[0]));
  const minY = Math.min(...pts.map((p) => p[1]));
  const maxY = Math.max(...pts.map((p) => p[1]));
  const inside = (x, y) => {
    let hit = false;
    for (let i = 0, j = pts.length - 1; i < pts.length; j = i++) {
      const [xi, yi] = pts[i];
      const [xj, yj] = pts[j];
      if (yi > y !== yj > y && x < ((xj - xi) * (y - yi)) / (yj - yi) + xi) hit = !hit;
    }
    return hit;
  };
  for (let y = minY; y <= maxY; y++) {
    for (let x = minX; x <= maxX; x++) if (inside(x, y)) ctx.set(x, y, color);
  }
}

function downsample(px) {
  const out = Buffer.alloc(SIZE * SIZE * 4);
  for (let y = 0; y < SIZE; y++) {
    for (let x = 0; x < SIZE; x++) {
      let r = 0, g = 0, b = 0, a = 0;
      for (let dy = 0; dy < SS; dy++) {
        for (let dx = 0; dx < SS; dx++) {
          const i = ((y * SS + dy) * W + (x * SS + dx)) * 4;
          const alpha = px[i + 3] / 255;
          r += px[i] * alpha;
          g += px[i + 1] * alpha;
          b += px[i + 2] * alpha;
          a += alpha;
        }
      }
      const n = SS * SS;
      const i = (y * SIZE + x) * 4;
      if (a > 0) {
        out[i] = Math.round(r / a);
        out[i + 1] = Math.round(g / a);
        out[i + 2] = Math.round(b / a);
      }
      out[i + 3] = Math.round((a / n) * 255);
    }
  }
  return out;
}

// ---------------------------------------------------------------- palette
const BG = [14, 17, 22];
const PANEL = [24, 29, 38];
const INK = [236, 240, 246];
const MUTED = [120, 132, 148];

const PALETTE = {
  green: [46, 204, 113],
  red: [231, 76, 60],
  amber: [245, 176, 65],
  cyan: [34, 211, 238],
  pink: [236, 72, 153],
  violet: [139, 92, 246],
  blue: [59, 130, 246],
  lime: [163, 230, 53],
  coral: [251, 113, 133],
};

// ---------------------------------------------------------------- glyphs
// One entry per slug. `variant` selects a second state's tint where a key is a
// toggle. Every composition uses >= 3 colours so a blank render cannot pass.
function drawGlyph(ctx, slug, variant, accent) {
  const A = accent;
  const D = PANEL;
  switch (slug) {
    case 'connect': {
      const col = variant === 'off' ? PALETTE.red : PALETTE.green;
      fillCircle(ctx, 72, 72, 44, D);
      ring(ctx, 72, 72, 34, 7, col);
      if (variant === 'off') {
        line(ctx, 46, 46, 98, 98, 8, col);
      } else {
        line(ctx, 72, 38, 72, 78, 9, col);
        poly(ctx, [[52, 68], [92, 68], [72, 96]], col);
      }
      break;
    }
    case 'ttsmute': {
      const col = variant === 'on' ? PALETTE.red : PALETTE.green;
      poly(ctx, [[30, 56], [52, 56], [74, 36], [74, 108], [52, 88], [30, 88]], col);
      if (variant === 'on') {
        line(ctx, 86, 52, 112, 92, 9, PALETTE.red);
        line(ctx, 112, 52, 86, 92, 9, PALETTE.red);
      } else {
        ring(ctx, 78, 72, 22, 7, col);
        ring(ctx, 78, 72, 36, 6, [col[0], col[1], col[2], 0.55]);
      }
      break;
    }
    case 'ttsskip': {
      poly(ctx, [[40, 46], [40, 98], [72, 72]], INK);
      poly(ctx, [[70, 46], [70, 98], [102, 72]], INK);
      line(ctx, 112, 44, 112, 100, 10, PALETTE.amber);
      break;
    }
    case 'simulate': {
      fillRoundRect(ctx, 28, 40, 88, 64, 12, D);
      line(ctx, 38, 116, 38, 104, 6, PALETTE.cyan);
      line(ctx, 58, 116, 58, 104, 6, PALETTE.cyan);
      line(ctx, 78, 116, 78, 104, 6, PALETTE.cyan);
      line(ctx, 98, 116, 98, 104, 6, PALETTE.cyan);
      poly(ctx, [[72, 50], [82, 70], [102, 72], [86, 86], [90, 106], [72, 96], [54, 106], [58, 86], [42, 72], [62, 70]], PALETTE.amber);
      break;
    }
    case 'clearoverlays': {
      line(ctx, 40, 40, 104, 104, 14, PALETTE.red);
      line(ctx, 104, 40, 40, 104, 14, PALETTE.red);
      ring(ctx, 72, 72, 52, 5, [MUTED[0], MUTED[1], MUTED[2], 0.8]);
      break;
    }
    case 'timercontrol': {
      ring(ctx, 72, 78, 40, 8, variant === 'pause' ? PALETTE.amber : PALETTE.cyan);
      line(ctx, 72, 78, 72, 52, 7, variant === 'pause' ? PALETTE.amber : PALETTE.cyan);
      if (variant === 'pause') {
        fillRoundRect(ctx, 58, 64, 10, 28, 3, INK);
        fillRoundRect(ctx, 76, 64, 10, 28, 3, INK);
      } else {
        poly(ctx, [[64, 62], [90, 78], [64, 94]], INK);
      }
      line(ctx, 58, 30, 86, 30, 8, D);
      break;
    }
    case 'timeradd': {
      ring(ctx, 66, 78, 40, 8, PALETTE.cyan);
      line(ctx, 66, 78, 66, 52, 7, PALETTE.cyan);
      line(ctx, 52, 30, 80, 30, 8, D);
      line(ctx, 112, 96, 112, 128, 10, PALETTE.green);
      line(ctx, 96, 112, 128, 112, 10, PALETTE.green);
      break;
    }
    case 'wheelspin': {
      const R = 46;
      ring(ctx, 72, 72, R, 8, PALETTE.violet);
      for (let i = 0; i < 8; i++) {
        const th = (i / 8) * Math.PI * 2;
        line(ctx, 72 + Math.cos(th) * 12, 72 + Math.sin(th) * 12, 72 + Math.cos(th) * R, 72 + Math.sin(th) * R, 6, i % 2 ? PALETTE.pink : PALETTE.violet);
      }
      fillCircle(ctx, 72, 72, 12, PALETTE.amber);
      break;
    }
    case 'songnext': {
      poly(ctx, [[30, 46], [30, 98], [66, 72]], INK);
      poly(ctx, [[62, 46], [62, 98], [98, 72]], INK);
      line(ctx, 110, 42, 110, 102, 10, PALETTE.cyan);
      break;
    }
    case 'songpause': {
      fillRoundRect(ctx, 44, 40, 22, 64, 6, PALETTE.cyan);
      fillRoundRect(ctx, 78, 40, 22, 64, 6, PALETTE.cyan);
      ring(ctx, 72, 72, 56, 4, [MUTED[0], MUTED[1], MUTED[2], 0.7]);
      break;
    }
    case 'thronereset': {
      poly(ctx, [[28, 96], [34, 52], [56, 72], [72, 44], [88, 72], [110, 52], [116, 96]], PALETTE.amber);
      fillRoundRect(ctx, 28, 96, 88, 12, 4, PALETTE.amber);
      line(ctx, 96, 118, 116, 118, 6, PALETTE.red);
      poly(ctx, [[104, 104], [116, 118], [104, 132]], PALETTE.red);
      break;
    }
    case 'throneclaim': {
      poly(ctx, [[28, 92], [34, 48], [56, 68], [72, 40], [88, 68], [110, 48], [116, 92]], PALETTE.amber);
      fillRoundRect(ctx, 28, 92, 88, 12, 4, PALETTE.amber);
      line(ctx, 72, 128, 72, 112, 8, PALETTE.lime);
      poly(ctx, [[58, 116], [72, 100], [86, 116]], PALETTE.lime);
      break;
    }
    case 'auctiontoggle': {
      line(ctx, 34, 110, 104, 40, 14, variant === 'off' ? PALETTE.red : PALETTE.amber);
      fillRoundRect(ctx, 84, 24, 34, 26, 6, variant === 'off' ? PALETTE.red : PALETTE.amber);
      fillRoundRect(ctx, 22, 104, 34, 18, 5, D);
      break;
    }
    case 'auctionstart': {
      line(ctx, 34, 104, 96, 42, 13, PALETTE.amber);
      fillRoundRect(ctx, 78, 26, 32, 24, 6, PALETTE.amber);
      poly(ctx, [[60, 78], [86, 92], [60, 106]], PALETTE.lime);
      break;
    }
    case 'smartplug': {
      fillRoundRect(ctx, 46, 30, 52, 60, 12, D);
      line(ctx, 62, 30, 62, 52, 10, PALETTE.cyan);
      line(ctx, 82, 30, 82, 52, 10, PALETTE.cyan);
      line(ctx, 72, 90, 72, 122, 14, variant === 'off' ? PALETTE.red : PALETTE.green);
      break;
    }
    case 'haentity': {
      poly(ctx, [[72, 26], [118, 64], [102, 64], [102, 116], [42, 116], [42, 64], [26, 64]], INK);
      fillRoundRect(ctx, 62, 84, 20, 32, 3, variant === 'off' ? PALETTE.red : PALETTE.amber);
      break;
    }
    case 'rotatornext': {
      ring(ctx, 72, 72, 40, 9, D);
      ring(ctx, 72, 72, 40, 9, PALETTE.blue);
      poly(ctx, [[96, 40], [122, 40], [122, 66]], PALETTE.blue);
      line(ctx, 72, 52, 72, 84, 7, PALETTE.blue);
      line(ctx, 56, 68, 88, 68, 7, PALETTE.blue);
      break;
    }
    case 'goalprogress': {
      fillRoundRect(ctx, 30, 88, 20, 38, 4, PALETTE.blue);
      fillRoundRect(ctx, 62, 66, 20, 60, 4, PALETTE.violet);
      fillRoundRect(ctx, 94, 44, 20, 82, 4, PALETTE.pink);
      line(ctx, 100, 24, 124, 24, 8, PALETTE.lime);
      line(ctx, 112, 12, 112, 36, 8, PALETTE.lime);
      break;
    }
    case 'pointstopup': {
      ring(ctx, 62, 78, 38, 10, PALETTE.amber);
      fillCircle(ctx, 62, 78, 22, PANEL);
      line(ctx, 62, 60, 62, 96, 7, PALETTE.amber);
      line(ctx, 110, 102, 134, 102, 9, PALETTE.lime);
      line(ctx, 122, 90, 122, 114, 9, PALETTE.lime);
      break;
    }
    case 'simgift': {
      fillRoundRect(ctx, 30, 66, 84, 52, 6, PALETTE.pink);
      fillRoundRect(ctx, 26, 52, 92, 20, 5, PALETTE.coral);
      fillRoundRect(ctx, 64, 52, 16, 66, 4, PALETTE.amber);
      ring(ctx, 56, 40, 14, 7, PALETTE.amber);
      ring(ctx, 88, 40, 14, 7, PALETTE.amber);
      break;
    }
    case 'simfollow': {
      fillCircle(ctx, 56, 52, 22, variant === 'off' ? MUTED : INK);
      poly(ctx, [[20, 122], [20, 112], [32, 86], [80, 86], [92, 112], [92, 122]], variant === 'off' ? MUTED : INK);
      line(ctx, 108, 84, 132, 84, 9, PALETTE.lime);
      line(ctx, 120, 72, 120, 96, 9, PALETTE.lime);
      break;
    }
    case 'simlike': {
      fillCircle(ctx, 54, 58, 26, variant === 'off' ? MUTED : PALETTE.pink);
      fillCircle(ctx, 90, 58, 26, variant === 'off' ? MUTED : PALETTE.pink);
      poly(ctx, [[28, 62], [116, 62], [72, 122]], variant === 'off' ? MUTED : PALETTE.pink);
      break;
    }
    case 'simchat': {
      fillRoundRect(ctx, 22, 34, 100, 66, 16, PALETTE.cyan);
      poly(ctx, [[44, 96], [44, 122], [72, 96]], PALETTE.cyan);
      fillCircle(ctx, 50, 67, 8, BG);
      fillCircle(ctx, 72, 67, 8, BG);
      fillCircle(ctx, 94, 67, 8, BG);
      break;
    }
    case 'sceneswitch': {
      fillRoundRect(ctx, 24, 38, 96, 64, 8, D);
      ring(ctx, 72, 70, 22, 6, PALETTE.blue);
      fillRoundRect(ctx, 56, 106, 32, 10, 3, PALETTE.blue);
      fillRoundRect(ctx, 44, 116, 56, 8, 3, MUTED);
      break;
    }
    case 'webhookfire': {
      line(ctx, 36, 44, 36, 96, 12, PALETTE.violet);
      line(ctx, 36, 44, 74, 44, 12, PALETTE.violet);
      ring(ctx, 92, 70, 20, 10, PALETTE.violet);
      poly(ctx, [[92, 74], [112, 96], [104, 122], [120, 118], [104, 138], [108, 112], [96, 90]], PALETTE.amber);
      break;
    }
    case 'overlayvis': {
      const col = variant === 'off' ? MUTED : PALETTE.cyan;
      poly(ctx, [[16, 72], [56, 44], [88, 44], [128, 72], [88, 100], [56, 100]], col);
      fillCircle(ctx, 72, 72, 20, BG);
      fillCircle(ctx, 72, 72, 12, variant === 'off' ? PALETTE.red : INK);
      if (variant === 'off') line(ctx, 30, 118, 114, 30, 9, PALETTE.red);
      break;
    }
    case 'folder': {
      // the Scenes 1 entry point into the TikBox folder page
      fillRoundRect(ctx, 22, 42, 100, 74, 10, PANEL);
      fillRoundRect(ctx, 22, 30, 50, 18, 7, PANEL);
      poly(ctx, [[70, 60], [96, 68], [72, 96]], PALETTE.cyan);
      line(ctx, 96, 68, 72, 96, 0, PALETTE.cyan);
      line(ctx, 30, 108, 114, 108, 5, PALETTE.cyan);
      break;
    }
    case 'alertsmute': {
      // Bell; muted state gets the red slash, live state gets sound arcs.
      const col = variant === 'on' ? PALETTE.red : PALETTE.amber;
      poly(ctx, [[48, 84], [56, 60], [72, 44], [88, 60], [96, 84]], col);
      fillRoundRect(ctx, 40, 82, 64, 12, 5, col);
      fillCircle(ctx, 72, 102, 9, col);
      if (variant === 'on') {
        line(ctx, 44, 40, 104, 106, 9, PALETTE.red);
      } else {
        ring(ctx, 72, 66, 44, 5, [col[0], col[1], col[2], 0.6]);
        ring(ctx, 72, 66, 56, 4, [col[0], col[1], col[2], 0.35]);
      }
      break;
    }
    case 'alertstest': {
      // Flask with bubbles + play triangle: fire a sample alert on air.
      poly(ctx, [[58, 40], [86, 40], [78, 66], [104, 112], [40, 112], [66, 66]], PALETTE.lime);
      fillRoundRect(ctx, 54, 32, 36, 10, 4, INK);
      fillCircle(ctx, 60, 96, 7, BG);
      fillCircle(ctx, 78, 104, 5, BG);
      poly(ctx, [[98, 44], [120, 58], [98, 72]], PALETTE.amber);
      break;
    }
    case 'goalsreset': {
      // Goal bars with a counter-clockwise reset sweep above them.
      fillRoundRect(ctx, 34, 84, 18, 34, 4, PALETTE.cyan);
      fillRoundRect(ctx, 63, 66, 18, 52, 4, PALETTE.green);
      fillRoundRect(ctx, 92, 46, 18, 72, 4, PALETTE.violet);
      ring(ctx, 72, 40, 26, 7, PALETTE.amber);
      poly(ctx, [[44, 30], [50, 52], [68, 38]], PALETTE.amber);
      break;
    }
    case 'eventfeedclear': {
      // Feed rows with a hard X: wipe the event log.
      fillRoundRect(ctx, 30, 34, 60, 12, 4, PALETTE.cyan);
      fillRoundRect(ctx, 30, 58, 76, 12, 4, PALETTE.cyan);
      fillRoundRect(ctx, 30, 82, 48, 12, 4, PALETTE.cyan);
      line(ctx, 84, 84, 118, 118, 10, PALETTE.red);
      line(ctx, 118, 84, 84, 118, 10, PALETTE.red);
      break;
    }
    case 'eventfeedpause': {
      const col = variant === 'on' ? PALETTE.amber : PALETTE.green;
      fillRoundRect(ctx, 26, 30, 78, 12, 4, MUTED);
      fillRoundRect(ctx, 26, 56, 92, 12, 4, MUTED);
      fillRoundRect(ctx, 26, 82, 64, 12, 4, MUTED);
      if (variant === 'on') {
        fillRoundRect(ctx, 92, 40, 12, 52, 4, col);
        fillRoundRect(ctx, 112, 40, 12, 52, 4, col);
      } else {
        fillCircle(ctx, 104, 66, 12, col);
        ring(ctx, 104, 66, 24, 4, [col[0], col[1], col[2], 0.5]);
      }
      break;
    }
    case 'auctioncancel': {
      // Gavel striking a red cancel cross.
      fillRoundRect(ctx, 36, 34, 52, 24, 6, PALETTE.violet);
      line(ctx, 62, 58, 40, 108, 10, PALETTE.violet);
      line(ctx, 40, 108, 70, 108, 8, PALETTE.violet);
      line(ctx, 88, 58, 120, 100, 9, PALETTE.red);
      line(ctx, 120, 58, 88, 100, 9, PALETTE.red);
      break;
    }
    case 'auctionsettle': {
      // Gavel over a sold coin with a tick.
      fillRoundRect(ctx, 26, 32, 46, 22, 6, PALETTE.blue);
      line(ctx, 50, 54, 30, 100, 9, PALETTE.blue);
      line(ctx, 30, 100, 58, 100, 7, PALETTE.blue);
      fillCircle(ctx, 96, 86, 28, PALETTE.amber);
      poly(ctx, [[84, 86], [93, 96], [110, 74]], PALETTE.ink || INK);
      fillRoundRect(ctx, 40, 112, 84, 8, 3, MUTED);
      break;
    }
    case 'auctionextend': {
      // Clock face with a plus: add time to the auction.
      ring(ctx, 66, 74, 38, 8, PALETTE.cyan);
      line(ctx, 66, 74, 66, 50, 7, PALETTE.cyan);
      line(ctx, 66, 74, 88, 84, 7, PALETTE.cyan);
      fillRoundRect(ctx, 98, 92, 30, 10, 3, PALETTE.amber);
      fillRoundRect(ctx, 108, 82, 10, 30, 3, PALETTE.amber);
      break;
    }
    case 'wheelreset': {
      // Spoked wheel with a reset sweep that pulls it back to start.
      ring(ctx, 70, 72, 40, 8, PALETTE.violet);
      line(ctx, 70, 34, 70, 110, 6, PALETTE.violet);
      line(ctx, 34, 72, 106, 72, 6, PALETTE.violet);
      line(ctx, 46, 48, 94, 96, 5, PALETTE.violet);
      line(ctx, 94, 48, 46, 96, 5, PALETTE.violet);
      ring(ctx, 70, 72, 14, 6, PALETTE.amber);
      poly(ctx, [[104, 26], [126, 40], [102, 54]], PALETTE.amber);
      break;
    }
    case 'rotatorpause': {
      const col = variant === 'on' ? PALETTE.amber : PALETTE.green;
      fillRoundRect(ctx, 24, 40, 96, 26, 6, MUTED);
      fillRoundRect(ctx, 24, 78, 96, 26, 6, MUTED);
      if (variant === 'on') {
        fillRoundRect(ctx, 56, 54, 12, 36, 4, col);
        fillRoundRect(ctx, 76, 54, 12, 36, 4, col);
      } else {
        poly(ctx, [[60, 52], [88, 72], [60, 92]], col);
      }
      break;
    }
    case 'thronecrown': {
      // Crown over a cushion.
      poly(ctx, [[30, 46], [56, 78], [72, 40], [88, 78], [114, 46], [104, 104], [40, 104]], PALETTE.amber);
      fillRoundRect(ctx, 40, 104, 64, 10, 4, PALETTE.amber);
      fillCircle(ctx, 30, 46, 8, PALETTE.lime);
      fillCircle(ctx, 72, 40, 8, PALETTE.pink);
      fillCircle(ctx, 114, 46, 8, PALETTE.lime);
      break;
    }
    case 'ttsblacklist': {
      // Shield: tick when the filter is on, X when the operator disables it.
      poly(ctx, [[72, 32], [112, 48], [108, 92], [72, 116], [36, 92], [32, 48]], variant === 'on' ? PALETTE.red : PALETTE.blue);
      if (variant === 'on') {
        line(ctx, 52, 56, 92, 96, 9, INK);
        line(ctx, 92, 56, 52, 96, 9, INK);
      } else {
        poly(ctx, [[54, 72], [68, 88], [94, 56]], INK);
      }
      break;
    }
    case 'ttsqueueclear': {
      // Spoken lines draining into a bin with an X.
      fillRoundRect(ctx, 26, 34, 66, 11, 4, PALETTE.violet);
      fillRoundRect(ctx, 26, 56, 54, 11, 4, PALETTE.violet);
      fillRoundRect(ctx, 26, 78, 40, 11, 4, PALETTE.violet);
      fillRoundRect(ctx, 84, 60, 34, 44, 8, MUTED);
      line(ctx, 92, 68, 110, 96, 7, PALETTE.red);
      line(ctx, 110, 68, 92, 96, 7, PALETTE.red);
      break;
    }
    case 'simclear': {
      // Event chips swept away by a broom.
      fillRoundRect(ctx, 28, 36, 40, 18, 5, PALETTE.cyan);
      fillRoundRect(ctx, 28, 62, 52, 18, 5, PALETTE.cyan);
      fillRoundRect(ctx, 28, 88, 34, 18, 5, PALETTE.cyan);
      line(ctx, 96, 32, 66, 96, 10, PALETTE.amber);
      poly(ctx, [[52, 112], [84, 96], [70, 122]], PALETTE.amber);
      break;
    }
    case 'goalreset': {
      // Progress bar pulled back to zero by a reset arrow.
      fillRoundRect(ctx, 24, 54, 96, 22, 8, MUTED);
      fillRoundRect(ctx, 24, 54, 24, 22, 8, PALETTE.green);
      ring(ctx, 74, 98, 16, 5, PALETTE.amber);
      line(ctx, 86, 86, 98, 74, 5, PALETTE.amber);
      break;
    }
    case 'ttsvoice': {
      // Speech bubble with a sound wave: which voice TTS uses.
      fillRoundRect(ctx, 24, 36, 80, 52, 14, PALETTE.cyan);
      poly(ctx, [[40, 88], [58, 88], [42, 112]], PALETTE.cyan);
      line(ctx, 112, 50, 112, 74, 6, PALETTE.amber);
      line(ctx, 122, 58, 122, 66, 5, PALETTE.amber);
      break;
    }
    case 'ttsclear': {
      // Three queued lines struck through by a clear marker.
      line(ctx, 24, 40, 84, 40, 8, PALETTE.cyan);
      line(ctx, 24, 66, 84, 66, 8, PALETTE.cyan);
      line(ctx, 24, 92, 60, 92, 8, PALETTE.cyan);
      line(ctx, 96, 52, 122, 88, 9, PALETTE.red);
      line(ctx, 122, 52, 96, 88, 9, PALETTE.red);
      break;
    }
    case 'alertsvolume': {
      // Speaker plus a stepped level meter: the alert volume level.
      poly(ctx, [[22, 58], [42, 58], [64, 38], [64, 106], [42, 86], [22, 86]], PALETTE.amber);
      fillRoundRect(ctx, 78, 84, 10, 24, 3, PALETTE.green);
      fillRoundRect(ctx, 92, 68, 10, 40, 3, PALETTE.lime);
      fillRoundRect(ctx, 106, 50, 10, 58, 3, PALETTE.cyan);
      line(ctx, 78, 40, 116, 40, 5, MUTED);
      break;
    }
    case 'seasonreset': {
      // Calendar block with a counter-clockwise sweep and a zeroed balance: this
      // key wipes balances, so the art reads as "reset the season", not "save".
      fillRoundRect(ctx, 26, 46, 92, 74, 9, PANEL);
      line(ctx, 26, 68, 118, 68, 6, PALETTE.coral);
      fillRoundRect(ctx, 43, 34, 10, 22, 4, MUTED);
      fillRoundRect(ctx, 91, 34, 10, 22, 4, MUTED);
      ring(ctx, 72, 90, 17, 6, PALETTE.red);
      line(ctx, 46, 96, 98, 96, 5, PALETTE.red);
      break;
    }
    case 'navnext': {
      // Folder page 2: two chevrons pushing right.
      poly(ctx, [[34, 40], [66, 72], [34, 104]], PALETTE.cyan);
      poly(ctx, [[72, 40], [104, 72], [72, 104]], PALETTE.blue);
      line(ctx, 22, 72, 40, 72, 8, MUTED);
      break;
    }
    case 'navprev': {
      // Back to folder page 1: two chevrons pushing left.
      poly(ctx, [[110, 40], [78, 72], [110, 104]], PALETTE.cyan);
      poly(ctx, [[72, 40], [40, 72], [72, 104]], PALETTE.blue);
      line(ctx, 104, 72, 122, 72, 8, MUTED);
      break;
    }
    default: {
      // Unknown slug: an obvious placeholder, never stock art.
      ring(ctx, 72, 72, 42, 10, PALETTE.red);
      line(ctx, 48, 48, 96, 96, 10, PALETTE.red);
      break;
    }
  }
}

// ---------------------------------------------------------------- render
function render(slug, variant, accentName) {
  const ctx = newCanvas();
  // opaque rounded plate so the key reads on any deck background
  fillRoundRect(ctx, 4, 4, 136, 136, 18, BG);
  fillRoundRect(ctx, 8, 8, 128, 128, 15, [18, 22, 29]);
  const accent = PALETTE[accentName] || PALETTE.cyan;
  // accent spine, top edge
  fillRoundRect(ctx, 20, 12, 104, 6, 3, accent);
  drawGlyph(ctx, slug, variant, accent);
  return downsample(ctx.px);
}

function main() {
  const manifestPath = path.join(PLUGIN_DIR, 'manifest.json');
  if (!fs.existsSync(manifestPath)) {
    console.error('manifest.json not found — cannot derive slugs');
    process.exit(1);
  }
  const manifest = JSON.parse(fs.readFileSync(manifestPath, 'utf8'));
  fs.mkdirSync(OUT_DIR, { recursive: true });

  // image file -> [glyph, variant]. Glyph is the action's own slug; a key with two
  // states names two files that share one glyph and differ only in tint/variant.
  const IMAGE_VARIANTS = {
    connect_off: ['connect', 'off'],
    connect_on: ['connect', 'on'],
    ttsmute_off: ['ttsmute', 'off'],
    ttsmute_on: ['ttsmute', 'on'],
    timerresume: ['timercontrol', 'resume'],
    timerpause: ['timercontrol', 'pause'],
    auction_on: ['auctiontoggle', 'on'],
    auction_off: ['auctiontoggle', 'off'],
    smartplug_off: ['smartplug', 'off'],
    smartplug_on: ['smartplug', 'on'],
    haentity_off: ['haentity', 'off'],
    haentity_on: ['haentity', 'on'],
    overlayvis_on: ['overlayvis', 'on'],
    overlayvis_off: ['overlayvis', 'off'],
    alertsmute_off: ['alertsmute', 'off'],
    alertsmute_on: ['alertsmute', 'on'],
    eventfeedpause_off: ['eventfeedpause', 'off'],
    eventfeedpause_on: ['eventfeedpause', 'on'],
    rotatorpause_off: ['rotatorpause', 'off'],
    rotatorpause_on: ['rotatorpause', 'on'],
    ttsblacklist_off: ['ttsblacklist', 'off'],
    ttsblacklist_on: ['ttsblacklist', 'on'],
    // Auction Close reuses the settlement gavel art rather than inventing a glyph.
    auctionsettle: ['auctionsettle', ''],
    plugin_icon: ['simulate', ''],
  };

  const wanted = new Map(); // fileSlug -> {variant, accent, slug}
  const accents = ['cyan', 'green', 'amber', 'violet', 'pink', 'blue', 'lime', 'coral'];
  let ai = 0;
  for (const action of manifest.Actions) {
    const slug = action.UUID.split('.').pop();
    const accent = accents[ai++ % accents.length];
    action.States.forEach((state, idx) => {
      const m = /^Images\/([a-z0-9_-]+)\.png$/.exec(state.Image || '');
      if (!m) {
        console.error(`✗ ${action.UUID} state ${idx}: Image must be "Images/<slug>.png", got ${JSON.stringify(state.Image)}`);
        process.exit(1);
      }
      const spec = IMAGE_VARIANTS[m[1]] || [slug, idx === 1 ? 'on' : 'off'];
      wanted.set(m[1], { slug: spec[0], variant: spec[1], accent });
    });
  }

  // Art that is not a state image: the manifest icon, the folder entry key and the
  // two folder-page navigation keys.
  wanted.set('plugin_icon', { slug: 'simulate', variant: '', accent: 'violet' });
  wanted.set('folder-tikbox', { slug: 'folder', variant: '', accent: 'cyan' });
  wanted.set('nav-next', { slug: 'navnext', variant: '', accent: 'blue' });
  wanted.set('nav-prev', { slug: 'navprev', variant: '', accent: 'blue' });

  let wrote = 0;
  for (const [fileSlug, spec] of wanted) {
    const rgba = render(spec.slug, spec.variant, spec.accent);
    const png = encodePng(rgba, SIZE, SIZE);
    const dest = path.join(OUT_DIR, `${fileSlug}.png`);
    fs.writeFileSync(dest, png);

    // honest checks: a blank or 1-colour render must not pass
    const colours = new Set();
    for (let i = 0; i < rgba.length; i += 4) {
      if (rgba[i + 3] > 8) colours.add((rgba[i] << 16) | (rgba[i + 1] << 8) | rgba[i + 2]);
    }
    const kb = (png.length / 1024).toFixed(1);
    if (colours.size < 4) {
      console.error(`✗ ${fileSlug}.png has only ${colours.size} colours — looks blank`);
      process.exit(1);
    }
    if (png.length < 1024) {
      console.error(`✗ ${fileSlug}.png is only ${png.length} bytes — looks blank`);
      process.exit(1);
    }
    console.log(`  ✓ ${fileSlug}.png  ${SIZE}x${SIZE}  ${kb} KB  ${colours.size} colours`);
    wrote++;
  }
  console.log(`\n${wrote} key image(s) written to ${OUT_DIR}`);
}

if (require.main === module) main();
module.exports = { render, encodePng, SIZE };
