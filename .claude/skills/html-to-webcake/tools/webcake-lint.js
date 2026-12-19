#!/usr/bin/env node
/*
 * webcake-lint.js - layout checks for a Webcake page_source: overlapping nodes, nodes spilling
 * out of their section, dead space, unreadable text, missing backgrounds, private image URLs.
 *
 *   node webcake-lint.js input(.pke|.json)
 *
 * Exits 1 when there is any ERROR (overlap or overflow); warnings never fail the run.
 * webcake-build.js requires it for --check, and it also runs on its own.
 */
'use strict';
const fs = require('fs');
const { decodeMsgpack } = require('./webcake-pke.js');

const PAGE_WIDTH = { desktop: 960, mobile: 420 };
const BREAKPOINTS = ['desktop', 'mobile'];
const CONTAINERS = new Set(['rectangle', 'image-block', 'form']);
const EDGE_SLACK = 3; // px a node may stick out before it counts as overflow
const MAX_GAP = 140; // px of empty space between blocks before a warning
const MAX_TAIL = 170; // px of empty space at the bottom of a section before a warning

function looksLikeBase64(text) {
  return /^[A-Za-z0-9+/=\r\n]+$/.test(text.slice(0, 200)) && !text.startsWith('{');
}

function loadSource(p) {
  const raw = fs.readFileSync(p, 'utf8').trim();
  const packed = /\.pke$/i.test(p) || looksLikeBase64(raw);
  const doc = packed ? decodeMsgpack(Buffer.from(raw, 'base64')) : JSON.parse(raw);
  if (doc.source) return doc.source;
  if (doc.page) return doc;
  throw new Error('Khong tim thay page_source trong ' + p);
}

function boxOf(node, bp) {
  const view = node.responsive[bp];
  const css = view.styles;
  const height = node.type === 'text-block' ? view.config.virtualHeight || 0 : css.height;
  return {
    x: +css.left || 0,
    y: +css.top || 0,
    w: +css.width || 0,
    h: +height || 0,
    name: (node.properties && node.properties.name) || node.type,
    type: node.type,
    id: node.id,
  };
}

function rightEdge(box) {
  return box.x + box.w;
}

function bottomEdge(box) {
  return box.y + box.h;
}

// Whether `outer` holds `inner`, allowing `slack` px on every side.
function contains(outer, inner, slack) {
  return (
    inner.x >= outer.x - slack &&
    inner.y >= outer.y - slack &&
    rightEdge(inner) <= rightEdge(outer) + slack &&
    bottomEdge(inner) <= bottomEdge(outer) + slack
  );
}

// Size of the shared area when two boxes overlap by more than 4 px both ways, else null.
function overlap(first, second) {
  const ix = Math.min(rightEdge(first), rightEdge(second)) - Math.max(first.x, second.x);
  const iy = Math.min(bottomEdge(first), bottomEdge(second)) - Math.max(first.y, second.y);
  if (ix <= 4 || iy <= 4) return null;
  return { ix, iy };
}

function hexChannels(hex) {
  let digits = hex.slice(1);
  if (digits.length === 3 || digits.length === 4) digits = digits.replace(/./g, '$&$&');
  return [0, 2, 4].map((at) => parseInt(digits.slice(at, at + 2), 16));
}

function linear(channel) {
  const unit = channel / 255;
  return unit <= 0.03928 ? unit / 12.92 : Math.pow((unit + 0.055) / 1.055, 2.4);
}

/**
 * Relative luminance of the first colour in a CSS colour or gradient string.
 * null when no colour can be read (for example only url(...)) or it is nearly transparent.
 */
function lumOf(bg) {
  const found = /(rgba?\(\s*\d+[^)]*\)|#[0-9a-fA-F]{3,8})/.exec(String(bg || ''));
  if (!found) return null;
  const colour = found[1];
  let rgb;
  if (colour.charAt(0) === '#') {
    rgb = hexChannels(colour);
  } else {
    const values = colour
      .replace(/rgba?\(|\)/g, '')
      .split(/[\s,/]+/)
      .filter(Boolean)
      .map(parseFloat);
    // An almost transparent layer is not the real background.
    if (values[3] != null && values[3] < 0.25) return null;
    rgb = [values[0], values[1], values[2]];
  }
  if (!rgb.every(Number.isFinite)) return null;
  return 0.2126 * linear(rgb[0]) + 0.7152 * linear(rgb[1]) + 0.0722 * linear(rgb[2]);
}

function ratioOf(a, b) {
  return (Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05);
}

const px = Math.round;

function checkEdges(ctx) {
  const { label, boxes, sectionHeight, bp, errors, warns } = ctx;
  for (const box of boxes) {
    if (box.y < -EDGE_SLACK) errors.push(`${label}: "${box.name}" top am (${px(box.y)})`);
    if (bottomEdge(box) > sectionHeight + EDGE_SLACK) {
      errors.push(
        `${label}: "${box.name}" vuot day section (${px(bottomEdge(box))} > ${sectionHeight})`,
      );
    }
    if (box.x < -EDGE_SLACK) errors.push(`${label}: "${box.name}" trai am (${px(box.x)})`);
    if (rightEdge(box) > PAGE_WIDTH[bp] + EDGE_SLACK) {
      errors.push(
        `${label}: "${box.name}" vuot mep phai (${px(rightEdge(box))} > ${PAGE_WIDTH[bp]})`,
      );
    }
    if (box.type === 'text-block' && box.w < 50 && box.name !== 'badge') {
      warns.push(`${label}: "${box.name}" khung chu qua hep (${px(box.w)}px)`);
    }
  }
}

// A container holding the other box is fine; any other overlap is an error.
function nestedInContainer(outer, inner) {
  return CONTAINERS.has(outer.type) && contains(outer, inner, EDGE_SLACK);
}

function checkOverlaps(ctx) {
  const { label, boxes, errors } = ctx;
  boxes.forEach((first, i) => {
    boxes.slice(i + 1).forEach((second) => {
      const shared = overlap(first, second);
      if (!shared) return;
      if (nestedInContainer(first, second) || nestedInContainer(second, first)) return;
      errors.push(
        `${label}: "${first.name}" chong "${second.name}" (${px(shared.ix)}x${px(shared.iy)}px)`,
      );
    });
  });
}

// Empty space between top-level blocks (those not inside any container) and below the last one.
function checkSpacing(ctx) {
  const { label, boxes, sectionHeight, warns } = ctx;
  const containers = boxes.filter((box) => CONTAINERS.has(box.type));
  const topLevel = boxes.filter(
    (box) => !containers.some((holder) => holder !== box && contains(holder, box, EDGE_SLACK)),
  );
  topLevel.sort((a, b) => a.y - b.y);
  let lowest = -Infinity;
  topLevel.forEach((box, i) => {
    if (i > 0) {
      const gap = box.y - lowest;
      if (gap > MAX_GAP) warns.push(`${label}: khoang trong ${px(gap)}px truoc "${box.name}"`);
    }
    lowest = Math.max(lowest, bottomEdge(box));
  });
  if (topLevel.length) {
    const tail = sectionHeight - lowest;
    if (tail > MAX_TAIL) warns.push(`${label}: thua ${px(tail)}px o day section`);
  }
}

// Background behind a text: a button paints its own, otherwise the smallest rectangle around it,
// otherwise the section.
function backgroundBehind(node, box, ctx) {
  const own = node.type === 'button' ? node.responsive[ctx.bp].styles.background : null;
  if (own) return own;
  let tightest = null;
  for (const rect of ctx.rectangles) {
    const area = boxOf(rect, ctx.bp);
    if (!contains(area, box, EDGE_SLACK)) continue;
    const size = area.w * area.h;
    if (!tightest || size < tightest.size) {
      tightest = { size, bg: rect.responsive[ctx.bp].styles.background };
    }
  }
  return tightest ? tightest.bg : ctx.sectionBg;
}

// Text that sinks into its background is the most common fault when colours come over from HTML,
// and the build never shows it: the page just looks like text is missing.
function checkContrast(ctx) {
  const { label, nodes, bp, errors, warns } = ctx;
  for (const node of nodes) {
    if (node.type !== 'text-block' && node.type !== 'button') continue;
    const box = boxOf(node, bp);
    const bg = backgroundBehind(node, box, ctx);
    const textColour = node.responsive[bp].styles.color;
    const bgLum = lumOf(bg);
    const textLum = lumOf(textColour);
    if (bgLum == null || textLum == null) continue;
    const ratio = ratioOf(bgLum, textLum);
    const what = `"${box.name}" (chu ${textColour} tren nen ${String(bg).slice(0, 42)})`;
    if (ratio < 1.6) {
      errors.push(`${label}: ${what} gan nhu KHONG DOC DUOC, do tuong phan ${ratio.toFixed(2)}:1`);
    } else if (ratio < 2.8) {
      warns.push(`${label}: ${what} tuong phan thap ${ratio.toFixed(2)}:1`);
    }
  }
}

function checkDesktopOnly(ctx) {
  const { label, nodes, warns } = ctx;
  // Webcake draws a section without a background as transparent: the whole band is blank.
  if (!ctx.sectionBg) warns.push(`${label}: section khong co nen (Webcake se ve trong suot)`);
  // An image without a public URL stays empty on the live page.
  for (const node of nodes) {
    if (node.type !== 'image-block') continue;
    const src = (node.specials && node.specials.src) || '';
    if (/^https?:\/\//i.test(src)) continue;
    warns.push(
      `${label}: anh "${String(src).slice(0, 50)}" khong phai URL cong khai - upload roi thay src`,
    );
  }
}

function lintSource(source) {
  const errors = [];
  const warns = [];
  const sections = source.page || [];
  sections.forEach((section, index) => {
    const title = (section.properties && section.properties.name) || 'section#' + index;
    const nodes = section.children || [];
    for (const bp of BREAKPOINTS) {
      const css = section.responsive[bp].styles;
      const ctx = {
        bp,
        label: `[${bp}] ${title}`,
        nodes,
        boxes: nodes.map((node) => boxOf(node, bp)),
        rectangles: nodes.filter((node) => node.type === 'rectangle'),
        sectionHeight: +css.height || 0,
        sectionBg: css.background,
        errors,
        warns,
      };
      checkEdges(ctx);
      checkOverlaps(ctx);
      checkSpacing(ctx);
      checkContrast(ctx);
      if (bp === 'desktop') checkDesktopOnly(ctx);
    }
  });
  return { errors, warns };
}

function formatReport(rep) {
  const header = `LINT: ${rep.errors.length} loi, ${rep.warns.length} canh bao`;
  const body = [
    ...rep.errors.map((msg) => '  ERROR ' + msg),
    ...rep.warns.map((msg) => '  warn  ' + msg),
  ];
  return [header, ...body].join('\n');
}

module.exports = { lintSource, formatReport, loadSource, lumOf, ratioOf };

if (require.main === module) {
  const input = process.argv[2];
  if (!input) {
    console.log('Cach dung: node webcake-lint.js input(.pke|.json)');
    process.exit(1);
  }
  const report = lintSource(loadSource(input));
  console.log(formatReport(report));
  process.exit(report.errors.length ? 1 : 0);
}
