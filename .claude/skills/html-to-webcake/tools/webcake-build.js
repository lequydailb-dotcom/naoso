#!/usr/bin/env node
/*
 * webcake-build.js: page spec (JSON) in, Webcake .pke file out.
 *
 *   node webcake-build.js spec.json out.pke [--check]
 *
 * Webcake is a fixed canvas: every element carries its own absolute top/left/width/height,
 * once for desktop (960 wide) and once for mobile (420 wide). The spec is laid out as sections
 * stacked top to bottom. Inside a section, items of a multi-column row share a top on desktop
 * and fall into one column on mobile. Boxed items (card, badge, window...) are a rectangle
 * with text nodes drawn over it.
 *
 * Item kinds:
 *   heading, text, image, button, form, spacer
 *   badge        pill that sizes itself to its text and wraps when too long
 *   card         rounded box with optional icon, title and body; iconTop, accent stripe
 *   window       chat window frame
 *   divider      thin horizontal rule
 *   progress     track plus a fill for value 0..1, optional label
 *   priceTable   label/price rows, total row, struck-out price, today's price
 *   testimonial  stars, quote and author; testimonialRow puts several side by side
 *   guarantee    large icon on the left, title and body on the right
 *   ctaBlock     optional arrows, a button, an optional small line under it
 *   iconRow      row of icons with a short caption each
 *   hero         text column beside a media column on desktop, stacked on mobile
 *   row {gap, valign, cols: [{w, items}]}  general multi-column row
 *   cardsRow {gap, cards: [...]}           one row of equal cards
 *
 * Theme: spec.theme = { colors: {name: "rgba(...)"}, per-kind defaults (text, heading, badge,
 * card, button...), textMaxWidth, headingMaxWidth, cardMaxWidth }. Any string in the spec can
 * name a colour as "$name" (the whole string) or "${name}" (inside longer text or html).
 * Names the theme does not define are left as written.
 */
'use strict';
const fs = require('fs');
const { encodeMsgpack } = require('./webcake-pke.js');

const CANVAS_DESKTOP = 960;
const CANVAS_MOBILE = 420;
const GUTTER_DESKTOP = 40;
const GUTTER_MOBILE = 16;
const LH = 1.5; // Webcake's own line-height for a text block

// Fallback colours shared by several kinds.
const INK = 'rgba(232,234,246,1)';
const MUTED = 'rgba(154,160,181,1)';
const SOFT = 'rgba(200,205,225,1)';
const FAINT = 'rgba(150,152,166,1)';
const GOLD = 'rgba(230,190,120,1)';
const PANEL = 'rgba(20,22,34,1)';
const DEFAULT_CTA = 'linear-gradient(135deg, rgba(90,96,132,1) 0%, rgba(58,62,88,1) 100%)';

const ID_ALPHABET = 'abcdefghijklmnopqrstuvwxyz0123456789';
function makeId() {
  const picks = [];
  for (let n = 0; n < 8; n += 1) {
    picks.push(ID_ALPHABET[Math.floor(Math.random() * ID_ALPHABET.length)]);
  }
  return picks.join('');
}

/* ---------- theme ---------- */

// Kinds that may carry defaults in spec.theme, spelled as the theme spells them.
const THEMED_KINDS = [
  'text',
  'heading',
  'badge',
  'card',
  'button',
  'image',
  'window',
  'testimonial',
  'priceTable',
  'guarantee',
  'progress',
  'divider',
  'ctaBlock',
  'iconRow',
  'hero',
];
const THEME_SLOT_BY_KIND = {};
for (const slotName of THEMED_KINDS) THEME_SLOT_BY_KIND[slotName.toLowerCase()] = slotName;

let theme = null;

function freshTheme() {
  // Desktop caps: long lines of body text are hard to read, and full-width boxes look loose.
  const base = { colors: {}, textMaxWidth: 700, headingMaxWidth: 800, cardMaxWidth: 800 };
  for (const slotName of THEMED_KINDS) base[slotName] = {};
  return base;
}

function setTheme(overrides) {
  theme = freshTheme();
  for (const key of Object.keys(overrides || {})) {
    const given = overrides[key];
    const current = theme[key];
    if (key === 'colors') Object.assign(theme.colors, given);
    else if (typeof given === 'object' && current && typeof current === 'object') {
      Object.assign(current, given);
    } else theme[key] = given;
  }
  // Defaults may point at palette names too; the palette itself must hold literal colours.
  for (const key of Object.keys(theme)) {
    if (key !== 'colors') theme[key] = resolveDeep(theme[key]);
  }
}

function resolveToken(value) {
  if (typeof value !== 'string') return value;
  const palette = theme.colors;
  if (value[0] === '$' && value[1] !== '{') {
    // A whole-string reference; something like "$50" is not a name and stays as is.
    const found = palette[value.slice(1)];
    return found != null ? found : value;
  }
  return value.replace(/\$\{([\w-]+)\}/g, (whole, name) =>
    palette[name] != null ? palette[name] : whole,
  );
}

function resolveDeep(value) {
  if (typeof value === 'string') return resolveToken(value);
  if (Array.isArray(value)) return value.map((entry) => resolveDeep(entry));
  if (!value || typeof value !== 'object') return value;
  const copy = {};
  for (const [key, entry] of Object.entries(value)) copy[key] = resolveDeep(entry);
  return copy;
}

function applyKindDefaults(item) {
  const slotName = THEME_SLOT_BY_KIND[(item.kind || '').toLowerCase()];
  if (!slotName || !theme[slotName]) return item;
  const merged = Object.assign({}, theme[slotName]);
  // An explicit undefined must not wipe out a theme default.
  for (const [key, value] of Object.entries(item)) if (value !== undefined) merged[key] = value;
  return merged;
}

/* ---------- text measurement ----------
 * Advance widths of Montserrat 400 in em, read from Chromium with the real font loaded: the
 * bounding box of a span holding one character at 100px. 175 characters were calibrated; an
 * older guessed table was off by up to 0.11em on some of them (% / ? ★ C X Y ư and quotes),
 * which made a block one line too tall or too short. Each group below is a run of characters
 * followed by their widths in the same order.
 */
const CHAR_W = {};
const WIDTH_GROUPS = [
  ['abcdefghij', [0.59, 0.678, 0.563, 0.678, 0.604, 0.339, 0.685, 0.676, 0.269, 0.274]],
  ['klmnopqrst', [0.598, 0.269, 1.061, 0.676, 0.627, 0.678, 0.678, 0.401, 0.488, 0.406]],
  ['uvwxyz', [0.672, 0.542, 0.879, 0.534, 0.542, 0.511]],
  ['ABCDEFGHIJ', [0.717, 0.754, 0.709, 0.826, 0.669, 0.633, 0.773, 0.813, 0.302, 0.501]],
  ['KLMNOPQRST', [0.711, 0.589, 0.955, 0.813, 0.839, 0.718, 0.839, 0.723, 0.615, 0.574]],
  ['UVWXYZ', [0.792, 0.698, 1.111, 0.656, 0.635, 0.651]],
  ['0123456789', [0.662, 0.361, 0.568, 0.564, 0.661, 0.566, 0.609, 0.589, 0.638, 0.609]],
  ['đĐưƯơƠ', [0.678, 0.831, 0.678, 0.797, 0.627, 0.839]],
  [' .,;:!?()%', [0.262, 0.212, 0.212, 0.212, 0.212, 0.26, 0.567, 0.329, 0.329, 0.829]],
  ['@#&*+-=/|<', [1.033, 0.696, 0.669, 0.386, 0.575, 0.382, 0.575, 0.335, 0.294, 0.575]],
  ['>_~^•★☆→←▼', [0.575, 0.5, 0.575, 0.576, 0.295, 0.897, 0.897, 1, 1, 0.99]],
  ['▲…°\'"\\[]{}', [0.99, 0.647, 0.419, 0.202, 0.373, 0.273, 0.318, 0.318, 0.334, 0.334]],
  ['“”‘’✕✓✔✗', [0.382, 0.382, 0.212, 0.212, 0.838, 0.838, 0.838, 0.838]],
];
for (const [glyphs, widths] of WIDTH_GROUPS) {
  Array.from(glyphs).forEach((glyph, index) => {
    CHAR_W[glyph] = widths[index];
  });
}

const EMOJI_W = 1.25; // measured 1.248em with Noto Color Emoji; every emoji is the same square
const BOLD_RATIO = 1.047; // Montserrat 700 runs 4.7% wider than 400, averaged over 52 letters
const ZERO_WIDTH = new Set([0x200d, 0xfe0f, 0xfe0e, 0x20e3]); // joiner and variation selectors

function glyphWidth(glyph) {
  const code = glyph.codePointAt(0);
  if (ZERO_WIDTH.has(code)) return 0;
  // A Vietnamese letter with marks is as wide as its bare letter.
  const known = CHAR_W[glyph] ?? CHAR_W[glyph.normalize('NFD')[0]];
  if (known != null) return known;
  if (code >= 0x1f000 || (code >= 0x2600 && code <= 0x27bf)) return EMOJI_W;
  if (code >= 0x2190 && code <= 0x25ff) return 1; // other arrows and shapes
  return glyph.toLowerCase() === glyph ? 0.62 : 0.75;
}

function stripHtml(html) {
  const raw = html == null ? '' : String(html);
  const withBreaks = raw.replace(/<br\s*\/?>/gi, '\n');
  return withBreaks.replace(/<[^>]+>/g, '').replace(/&nbsp;/gi, ' ');
}

function lineW(s, size, bold, ls) {
  let ems = 0;
  let glyphs = 0;
  for (const glyph of String(s)) {
    ems += glyphWidth(glyph);
    glyphs += 1;
  }
  const tracking = ls ? ls * glyphs : 0;
  return ems * size * (bold ? BOLD_RATIO : 1) + tracking;
}

const VOID_TAG = /^<(img|input|hr|meta|link)\b/i;

// Font size and weight that an opening tag hands to the text inside it.
function styleOfTag(tag, parent) {
  let { size, bold } = parent;
  if (/^<(b|strong)\b/i.test(tag)) bold = true;
  const attr = /style\s*=\s*(['"])([\s\S]*?)\1/i.exec(tag);
  if (attr) {
    const px = /font-size:\s*([\d.]+)px/i.exec(attr[2]);
    if (px) size = parseFloat(px[1]);
    const weight = /font-weight:\s*(bold|bolder|[1-9]00)/i.exec(attr[2]);
    if (weight) bold = /bold|bolder|[6-9]00/i.test(weight[1]);
  }
  return { size, bold };
}

/**
 * Splits inline HTML into runs that share one font size and weight, plus {br: true} markers.
 * Real blocks mix sizes (a big "1" next to small text). Measuring the whole block at its base
 * size undercounts the lines of the big runs, the height comes out short and Webcake clips the
 * last lines on the live page.
 */
function runsOf(html, baseSize, baseBold) {
  const runs = [];
  const open = [{ size: baseSize, bold: baseBold }];
  const source = html == null ? '' : String(html);
  for (const [token] of source.matchAll(/<[^>]*>|[^<]+/g)) {
    const inherited = open[open.length - 1];
    if (token[0] !== '<') {
      const text = token.replace(/&nbsp;/gi, ' ');
      runs.push({ text, size: inherited.size, bold: inherited.bold });
    } else if (/^<br/i.test(token)) {
      runs.push({ br: true });
    } else if (token[1] === '/') {
      if (open.length > 1) open.pop();
    } else if (!/\/>\s*$/.test(token) && !VOID_TAG.test(token)) {
      open.push(styleOfTag(token, inherited));
    }
  }
  return runs;
}

/**
 * Height of a wrapped text block. `o` = { lh, ls }:
 *   lh: line-height, 1.5 by default like Webcake. Page titles often use about 1.1, and
 *       ignoring that makes headings look stretched next to the source.
 *   ls: letter-spacing in px (uppercase kickers often have .18em).
 * Both reach Webcake through specials.custom_css, so the height has to follow them or
 * virtualHeight drifts and the live page cuts text off.
 */
function textH(html, size, boxW0, bold, o) {
  const lineHeight = (o && o.lh) || LH;
  const tracking = (o && o.ls) || 0;
  const room = boxW0 * 0.985; // 1.5% slack: a near-full line counts as wrapping, the safe side
  let height = 0;
  let filled = 0;
  let tallest = 0;
  // A line is as tall as its largest run, but never shorter than the block's own font size:
  // browsers put a strut of that size on every line, so a line of 11px text is still 16px.
  const closeLine = () => {
    height += Math.max(tallest, size) * lineHeight;
    filled = 0;
    tallest = 0;
  };
  for (const run of runsOf(html, size, !!bold)) {
    if (run.br) {
      closeLine();
      continue;
    }
    for (const piece of String(run.text).split(/(\s+)/)) {
      if (!piece) continue;
      if (/^\s+$/.test(piece)) {
        if (filled > 0) filled += lineW(' ', run.size, run.bold, tracking);
        continue;
      }
      const span = lineW(piece, run.size, run.bold, tracking);
      if (span > room) {
        // One word wider than the box: the browser breaks it across lines.
        if (filled > 0) closeLine();
        for (let left = Math.ceil(span / room) - 1; left > 0; left -= 1) {
          tallest = Math.max(tallest, run.size);
          closeLine();
        }
        filled = span % room || room;
      } else {
        if (filled > 0 && filled + span > room) closeLine();
        filled += span;
      }
      tallest = Math.max(tallest, run.size);
    }
  }
  if (filled > 0 || tallest) closeLine();
  // Mixed sizes round each line a little and the error adds up to a pixel or two. Pad by 2px:
  // a short virtualHeight gets text clipped, a few spare pixels nobody sees.
  const mixedSizes = /font-size:/i.test(html == null ? '' : String(html));
  return Math.ceil(height || size * lineHeight) + (mixedSizes ? 2 : 0);
}

// Older name kept for callers outside this file.
function measureText(html, fontSize, boxW) {
  return textH(html, fontSize, boxW, false);
}

// Line-height and letter-spacing that differ from Webcake's defaults, plus any customCss.
function typoCss(o) {
  const decls = [];
  if (o.lh && Math.abs(o.lh - LH) > 0.01) decls.push(`line-height:${o.lh}`);
  if (o.ls) decls.push(`letter-spacing:${Math.round(o.ls * 100) / 100}px`);
  if (o.customCss) decls.push(String(o.customCss).replace(/;\s*$/, ''));
  return decls.join(';') || undefined;
}

/* ---------- node helpers ---------- */

const animation = (name) => ({ repeat: null, name: name || 'fadeInUp', duration: 1, delay: 0 });
const props = (name, movable = true) => ({ sync: true, name, movable });
const view = (styles, config) => ({ styles, config });
const devices = (mobile, desktop) => ({ mobile, desktop });
const middle = (box, width) => box.x + (box.w - width) / 2;

function element(type, specials, runtime, responsive, properties, extra, id = makeId()) {
  return { type, specials, runtime, responsive, properties, id, ...extra };
}

// Border fields in the order Webcake writes them; the radius is left out when not given.
function outline(width, color, radius) {
  const edge = { borderWidth: width, borderStyle: 'solid' };
  if (radius !== undefined) edge.borderRadius = radius;
  edge.borderColor = color;
  return edge;
}

/* Webcake's own escape hatch for what an element cannot express (text gradients, odd shadows,
 * backdrop-filter, transitions). The renderer reads custom_css only when customAdvance is true,
 * and only plain declarations: selectors, :hover and @keyframes belong in settings.extra_css.
 * Geometry must never go here, it would fight the canvas's absolute box and break the layout.
 */
const CUSTOM_CSS_BANNED =
  /(^|;)\s*(position|top|left|right|bottom|inset|width|height|display|float|flex|grid)\s*:/i;

function applyCustom(node, css, cls) {
  const decls = css ? String(css).replace(/[{}]/g, ' ').trim().replace(/;\s*$/, '') : '';
  if (decls) {
    if (CUSTOM_CSS_BANNED.test(';' + decls)) {
      throw new Error(
        'customCss chua thuoc tinh hinh hoc (position/top/left/width/height/display/flex/grid) - dat qua styles, khong qua customCss: ' +
          decls,
      );
    }
    node.specials.custom_css = decls + ';';
    node.specials.customAdvance = true;
  }
  if (cls) {
    node.specials.custom_class = String(cls);
    node.specials.customAdvance = true;
  }
  return node;
}

function firstColor(bg) {
  const found = /rgba?\([^)]*\)/.exec(String(bg || ''));
  return found ? found[0] : 'rgba(120,120,140,1)';
}

function glowFrom(bg) {
  const channels = /rgba?\(([^)]*)\)/.exec(firstColor(bg))[1].split(',');
  const [red, green, blue] = channels.map((part) => part.trim());
  return `0px 8px 26px rgba(${red}, ${green}, ${blue}, 0.35)`;
}

/* ---------- node factories ----------
 * Each takes a desktop box and a mobile box ({x, y, w} and, where it has one, h).
 */

function textBlock(html, opts, desk, mob) {
  const mobScale = opts.sizeM / (opts.sizeD || opts.sizeM || 1);
  const deskTypo = { lh: opts.lh, ls: opts.ls, customCss: opts.customCss };
  const mobTypo = { lh: opts.lh, ls: opts.ls ? opts.ls * mobScale : 0, customCss: opts.customCss };
  const hD = opts.hD != null ? opts.hD : textH(html, opts.sizeD, desk.w, opts.bold, deskTypo);
  const hM = opts.hM != null ? opts.hM : textH(html, opts.sizeM, mob.w, opts.bold, mobTypo);
  const look = (box, size) => ({
    width: box.w,
    top: Math.round(box.y),
    textAlign: opts.align || 'center',
    left: Math.round(box.x),
    height: 0,
    fontWeight: opts.bold ? 'bold' : 'normal',
    fontSize: String(size),
    color: opts.color || INK,
    ...outline(0, 'rgba(229, 231, 235, 1)'),
  });
  const timing = (virtualHeight) => ({
    virtualHeight,
    notloaded: false,
    animation: animation(opts.anim),
  });
  const node = element(
    'text-block',
    { text: html == null ? '' : String(html), tag: opts.tag || 'p' },
    {},
    devices(view(look(mob, opts.sizeM), timing(hM)), view(look(desk, opts.sizeD), timing(hD))),
    props(opts.name || 'text'),
    { events: [] },
  );
  applyCustom(node, typoCss(deskTypo), opts.customClass);
  return { node, hD, hM };
}

function rectangle(fill, opts, desk, mob) {
  const edge = opts.borderWidth != null ? opts.borderWidth : opts.borderColor ? 1 : 0;
  const corner = (opts.radius != null ? opts.radius : 16) + 'px';
  const look = (box) => ({
    width: Math.round(box.w),
    top: Math.round(box.y),
    textShadow: '',
    left: Math.round(box.x),
    height: Math.round(box.h),
    fontSize: '16',
    filter: opts.filter || '',
    boxShadow: opts.boxShadow || '',
    ...outline(edge, opts.borderColor || 'rgba(255,255,255,0.08)', corner),
    background: fill,
  });
  const still = () => ({
    notloaded: false,
    hiddenEffect: {},
    bgHidden: {},
    animation: animation('none'),
  });
  const node = element(
    'rectangle',
    {},
    {},
    devices(view(look(mob), still()), view(look(desk), still())),
    props(opts.name || 'rectangle'),
    { events: [] },
  );
  return applyCustom(node, opts.customCss, opts.customClass);
}

function picture(src, opts, desk, mob) {
  // The exact string the Webcake editor writes. Without 'scroll' the first upload still shows,
  // but the editor rewrites it to 'undefined/ undefined/ ...' on open and the image is gone.
  const background = `center center/ cover no-repeat scroll content-box url(${src}) border-box`;
  const corner = (opts.radius != null ? opts.radius : 0) + 'px';
  const look = (box) => ({
    zIndex: null,
    width: Math.round(box.w),
    top: Math.round(box.y),
    textShadow: '',
    position: 'absolute',
    left: Math.round(box.x),
    height: Math.round(box.h),
    filter: '',
    boxShadow: opts.boxShadow || '',
    ...outline(0, 'rgba(255, 255, 255, 1)', corner),
    background,
  });
  const fitting = (box) => ({
    widthBgImage: Math.round(box.w),
    topBgImage: 0,
    notloaded: false,
    leftBgImage: 0,
    hiddenEffect: {},
    heightBgImage: Math.round(box.h),
    borderColorHidden: {},
    bgHidden: {},
    animation: animation(),
  });
  const node = element(
    'image-block',
    { src, imageCompression: true, compressible: true },
    { checkedBlurImage: false },
    devices(view(look(mob), fitting(mob)), view(look(desk), fitting(desk))),
    props('image-block'),
    { events: [] },
  );
  return applyCustom(node, opts.customCss, opts.customClass);
}

function clickEvents(spec) {
  let target;
  let action;
  if (spec.href) [target, action] = [spec.href, 'link'];
  else if (spec.scrollTo) [target, action] = [spec.scrollTo, 'scroll_to'];
  else return [];
  return [{ type: 'click', target, id: makeId(), hoverColor: '', appTarget: '', action }];
}

function buttonBlock(spec, desk, mob) {
  const fill = spec.bg || DEFAULT_CTA;
  const events = clickEvents(spec); // its id is drawn before the node's own id
  const shadow = spec.boxShadow != null ? spec.boxShadow : glowFrom(fill);
  const edge = spec.borderWidth != null ? spec.borderWidth : 0;
  const corner = (spec.radius != null ? spec.radius : 12) + 'px';
  const look = (box, size) => ({
    width: Math.round(box.w),
    top: Math.round(box.y),
    left: Math.round(box.x),
    height: Math.round(box.h),
    fontWeight: 'bold',
    fontSize: String(size),
    color: spec.color || 'rgba(255,255,255,1)',
    boxShadow: shadow,
    ...outline(edge, spec.borderColor || firstColor(fill), corner),
    background: fill,
  });
  const entrance = () => ({
    notloaded: false,
    bgHidden: {},
    animation: animation(spec.animation || 'flipInX'),
  });
  const node = element(
    'button',
    { text: String(spec.text || 'BUTTON') },
    {},
    devices(
      view(look(mob, spec.sizeMobile || 15), entrance()),
      view(look(desk, spec.size || 16), entrance()),
    ),
    props('button'),
    { events },
  );
  return applyCustom(node, spec.customCss, spec.customClass);
}

/* ---------- layout ----------
 * A slot is { desk: {x, y, w}, mob: {x, y, w} }: where an item starts on each canvas and how
 * wide it may be. Every placer pushes its nodes onto `out` and returns the height it used,
 * as { d, m }.
 */

const moveTo = (slot, deskY, mobY) => ({
  desk: { ...slot.desk, y: deskY },
  mob: { ...slot.mob, y: mobY },
});

// Desktop width of a full-width box (card, guarantee, price table) under its cap.
function cappedWidth(room, maxWidth) {
  const cap = maxWidth != null ? maxWidth : theme.cardMaxWidth || 1e9;
  return Math.min(room, cap);
}

// Total height of stacked parts, with `gap` only between parts that are really there.
function joinHeights(gap, parts) {
  let total = parts[0];
  for (let i = 1; i < parts.length; i += 1) {
    const spaced = parts[i - 1] && parts.slice(i).some(Boolean);
    total = total + (spaced ? gap : 0) + parts[i];
  }
  return total;
}

function placeRow(item, slot, out, kind) {
  let columns;
  if (kind === 'cardsrow') {
    columns = (item.cards || []).map((card) => ({ items: [{ ...card, kind: 'card' }] }));
  } else if (kind === 'testimonialrow') {
    columns = (item.items || []).map((quote) => ({ items: [{ ...quote, kind: 'testimonial' }] }));
  } else columns = item.cols || [];
  const count = columns.length || 1;
  const gapDesk = item.gap != null ? item.gap : 22;
  const gapMob = Math.round(gapDesk * 0.7);
  const shared = slot.desk.w - gapDesk * (count - 1);
  const placed = [];
  let deskLeft = slot.desk.x;
  let mobTop = slot.mob.y;
  let tallest = 0;
  for (let index = 0; index < count; index += 1) {
    const column = columns[index];
    const width = Math.round(shared * (column.w || 1 / count));
    const firstNode = out.length;
    const used = stackItems(
      column.items || [],
      column.gap != null ? column.gap : 12,
      {
        desk: { x: deskLeft, y: slot.desk.y, w: width },
        mob: { x: slot.mob.x, y: mobTop, w: slot.mob.w },
      },
      out,
    );
    placed.push({ firstNode, endNode: out.length, height: used.d });
    tallest = Math.max(tallest, used.d);
    deskLeft += width + gapDesk;
    mobTop += used.m + gapMob;
  }
  if (item.valign === 'center' || item.valign === 'middle') {
    // Centre shorter columns against the tallest one (desktop only, mobile is one column).
    for (const column of placed) {
      const nudge = Math.round((tallest - column.height) / 2);
      if (nudge <= 0) continue;
      for (let n = column.firstNode; n < column.endNode; n += 1) {
        out[n].responsive.desktop.styles.top += nudge;
      }
    }
  }
  return { d: tallest, m: mobTop - slot.mob.y - gapMob };
}

function placeHero(item, slot, out) {
  const mediaShare = item.mediaW || 0.42;
  const words = {
    w: 1 - mediaShare,
    gap: item.itemGap != null ? item.itemGap : 14,
    items: item.items || [],
  };
  const media = { w: mediaShare, items: item.media ? [item.media] : [] };
  const row = {
    kind: 'row',
    gap: item.gap != null ? item.gap : 40,
    valign: item.valign || 'center',
    cols: item.side === 'left' ? [media, words] : [words, media],
  };
  return place(row, slot, out);
}

function placeText(item, slot, out, kind) {
  const heading = kind === 'heading';
  const { desk, mob } = slot;
  let deskY = desk.y;
  let mobY = mob.y;
  let leadD = 0;
  let leadM = 0;
  if (item.kicker) {
    const kicker = {
      kind: 'badge',
      text: item.kicker,
      align: item.align === 'left' ? 'left' : 'center',
    };
    const pill = place(kicker, slot, out);
    leadD = pill.d + 14;
    leadM = pill.m + 10;
    deskY += leadD;
    mobY += leadM;
  }
  const sizeD = item.size || (heading ? 28 : 16);
  const sizeM = item.sizeMobile || Math.max(13, Math.round(sizeD * 0.84));
  let cap = item.maxWidth;
  if (cap == null) cap = heading ? theme.headingMaxWidth : theme.textMaxWidth;
  const width = Math.min(desk.w, cap || 1e9);
  const block = textBlock(
    item.text != null ? item.text : item.html,
    {
      sizeD,
      sizeM,
      align: item.align || 'center',
      bold: item.bold != null ? item.bold : heading,
      color: item.color || (heading ? INK : MUTED),
      tag: item.tag || (heading ? 'h2' : 'p'),
      name: heading ? 'heading' : 'text',
      anim: item.animation,
      customCss: item.customCss,
      customClass: item.customClass,
      lh: item.lineHeight,
      ls: item.letterSpacing,
      hD: item.height,
      hM: item.heightMobile,
    },
    { x: desk.x + Math.round((desk.w - width) / 2), y: deskY, w: width },
    { x: mob.x, y: mobY, w: mob.w },
  );
  out.push(block.node);
  return { d: leadD + block.hD, m: leadM + block.hM };
}

function placeImage(item, slot, out) {
  const ratio = item.ratio || 1.4;
  const shareD = item.width || 1;
  const shareM = item.widthMobile != null ? item.widthMobile : shareD;
  const fit = (box, share) => {
    const w = Math.round(box.w * share);
    return { x: middle(box, w), y: box.y, w, h: Math.round(w / ratio) };
  };
  const deskBox = fit(slot.desk, shareD);
  const mobBox = fit(slot.mob, shareM);
  out.push(picture(item.src, item, deskBox, mobBox));
  return { d: deskBox.h, m: mobBox.h };
}

function placeButton(item, slot, out) {
  const { desk, mob } = slot;
  const widthD = item.width ? Math.round(desk.w * item.width) : desk.w;
  const widthM = item.widthMobile ? Math.round(mob.w * item.widthMobile) : mob.w;
  const sizeD = item.size || 16;
  const sizeM = item.sizeMobile || 15;
  const label = stripHtml(item.text);
  // Long labels wrap, so the button grows with the number of lines.
  const linesFor = (size, room) =>
    Math.max(1, Math.ceil(lineW(label, size, true) / Math.max(60, room)));
  const linesD = linesFor(sizeD, widthD - 40);
  const linesM = linesFor(sizeM, widthM - 32);
  const hD = item.height || (linesD > 1 ? 30 + Math.round(linesD * sizeD * 1.4) : 56);
  const hM = item.heightMobile || (linesM > 1 ? 28 + Math.round(linesM * sizeM * 1.4) : 52);
  out.push(
    buttonBlock(
      item,
      { x: middle(desk, widthD), y: desk.y, w: widthD, h: hD },
      { x: middle(mob, widthM), y: mob.y, w: widthM, h: hM },
    ),
  );
  return { d: hD, m: hM };
}

function placeBadge(item, slot, out) {
  const { desk, mob } = slot;
  const padX = item.padX != null ? item.padX : 20;
  const padY = item.padY != null ? item.padY : 10;
  const label = stripHtml(item.text || '');
  const pillWidth = (size) => lineW(label, size, true) + padX * 2;
  // Shrink the font in half steps until the pill fits on one line; below 10.5px let it wrap.
  const fit = (room, startSize) => {
    let size = startSize;
    while (pillWidth(size) > room && size > 10.5) size -= 0.5;
    if (pillWidth(size) <= room) {
      return { size, w: Math.max(44, Math.round(pillWidth(size))), lines: 1 };
    }
    const wrapped = textH(label, size, room - padX * 2, true);
    return { size, w: room, lines: Math.max(2, Math.round(wrapped / (size * LH))) };
  };
  const baseSize = item.size || 13;
  const deskFit = fit(desk.w, baseSize);
  const mobFit = fit(mob.w, Math.max(11, Math.round(baseSize * 0.9)));
  const innerHeight = (f) => Math.ceil(f.lines * f.size * LH);
  const hD = innerHeight(deskFit) + padY * 2;
  const hM = innerHeight(mobFit) + padY * 2;
  const toLeft = (item.align || 'center') === 'left';
  const deskX = toLeft ? desk.x : middle(desk, deskFit.w);
  const mobX = toLeft ? mob.x : middle(mob, mobFit.w);
  out.push(
    rectangle(
      item.bg || 'rgba(20,22,34,0.7)',
      {
        radius: 99,
        borderWidth: item.borderWidth != null ? item.borderWidth : 1,
        borderColor: item.borderColor || 'rgba(255,255,255,0.18)',
        name: 'badge-bg',
      },
      { x: deskX, y: desk.y, w: deskFit.w, h: hD },
      { x: mobX, y: mob.y, w: mobFit.w, h: hM },
    ),
  );
  // The text spans the whole pill with a fixed height, so it can never wrap apart from it.
  const caption = textBlock(
    item.text,
    {
      sizeD: deskFit.size,
      sizeM: mobFit.size,
      align: 'center',
      bold: true,
      color: item.color || SOFT,
      name: 'badge',
      hD: innerHeight(deskFit),
      hM: innerHeight(mobFit),
    },
    { x: deskX, y: desk.y + padY - 1, w: deskFit.w },
    { x: mobX, y: mob.y + padY - 1, w: mobFit.w },
  );
  out.push(caption.node);
  return { d: hD, m: hM };
}

function placeCard(item, slot, out) {
  const { desk, mob } = slot;
  const pad = item.pad != null ? item.pad : 24;
  const gap = item.gapInner != null ? item.gapInner : 8;
  const width = cappedWidth(desk.w, item.maxWidth);
  const left = desk.x + Math.round((desk.w - width) / 2);
  const innerD = width - pad * 2;
  const innerM = mob.w - pad * 2;
  const iconAbove = !!item.iconTop && !!item.icon;
  let title = item.title || '';
  if (!iconAbove && item.icon) title = item.icon + '  ' + (item.title || '');
  const titleD = item.titleSize || 19;
  const titleM = Math.max(15, Math.round(titleD * 0.9));
  const bodyD = item.textSize || 14.5;
  const bodyM = Math.max(13, Math.round(bodyD * 0.92));
  const iconSize = item.iconSize || 30;
  const iconH = iconAbove ? Math.round(iconSize * LH) : 0;
  const titleHD = title ? textH(title, titleD, innerD, true) : 0;
  const titleHM = title ? textH(title, titleM, innerM, true) : 0;
  const bodyHD = item.text ? textH(item.text, bodyD, innerD, false) : 0;
  const bodyHM = item.text ? textH(item.text, bodyM, innerM, false) : 0;
  const hD = pad + joinHeights(gap, [iconH, titleHD, bodyHD]) + pad;
  const hM = pad + joinHeights(gap, [iconH, titleHM, bodyHM]) + pad;
  out.push(
    rectangle(
      item.bg || PANEL,
      {
        radius: item.radius != null ? item.radius : 16,
        name: 'card-bg',
        boxShadow: item.boxShadow || '',
        borderColor: item.borderColor,
        borderWidth: item.borderWidth,
        customCss: item.customCss,
        customClass: item.customClass,
      },
      { x: left, y: desk.y, w: width, h: hD },
      { ...mob, h: hM },
    ),
  );
  if (item.accent) {
    out.push(
      rectangle(
        item.accent,
        { radius: 2, name: 'card-accent', borderWidth: 0 },
        { x: left, y: desk.y + 6, w: 3, h: hD - 12 },
        { x: mob.x, y: mob.y + 6, w: 3, h: hM - 12 },
      ),
    );
  }
  let deskY = desk.y + pad;
  let mobY = mob.y + pad;
  const write = (html, opts) =>
    out.push(
      textBlock(
        html,
        { align: item.align || 'left', ...opts },
        { x: left + pad, y: deskY, w: innerD },
        { x: mob.x + pad, y: mobY, w: innerM },
      ).node,
    );
  const headColor = item.titleColor || INK;
  if (iconAbove) {
    const opts = { sizeD: iconSize, sizeM: iconSize, bold: false, color: headColor };
    write(item.icon, { ...opts, name: 'card-icon', hD: iconH, hM: iconH });
    deskY += iconH + gap;
    mobY += iconH + gap;
  }
  if (title) {
    write(title, {
      sizeD: titleD,
      sizeM: titleM,
      bold: true,
      color: headColor,
      name: 'card-title',
    });
    deskY += titleHD + gap;
    mobY += titleHM + gap;
  }
  if (item.text) {
    const color = item.textColor || MUTED;
    write(item.text, { sizeD: bodyD, sizeM: bodyM, bold: false, color, name: 'card-text' });
  }
  return { d: hD, m: hM };
}

function placeTestimonial(item, slot, out) {
  const starCount = Math.max(1, Math.min(5, item.stars || 5));
  let quote = String(item.quote || '').trim();
  if (quote && !/^["“]/.test(quote)) quote = `“${quote}”`;
  let byline = '';
  if (item.author) {
    const tone = item.authorColor || GOLD;
    byline = `<br><br><span style='font-weight:700;color:${tone};'>${item.author}</span>`;
  }
  const card = {
    kind: 'card',
    bg: item.bg,
    borderColor: item.borderColor,
    radius: item.radius,
    maxWidth: item.maxWidth,
    pad: item.pad,
    align: item.align || 'left',
    accent: item.accent,
    title: '★'.repeat(starCount),
    titleColor: item.starColor || GOLD,
    titleSize: item.starSize || 14,
    text: `<i>${quote}</i>${byline}`,
    textColor: item.textColor,
    textSize: item.textSize || 14.5,
  };
  return place(card, slot, out);
}

function placeGuarantee(item, slot, out) {
  const { desk, mob } = slot;
  const pad = item.pad != null ? item.pad : 26;
  const gap = 8;
  const width = cappedWidth(desk.w, item.maxWidth);
  const left = desk.x + Math.round((desk.w - width) / 2);
  const iconBoxD = item.iconSize != null ? Math.round(item.iconSize * 1.4) : 62;
  const iconBoxM = Math.round(iconBoxD * 0.8);
  const iconSize = item.iconSize || 44;
  const innerD = width - pad * 2 - iconBoxD - 18;
  const innerM = mob.w - pad * 2 - iconBoxM - 12;
  const titleD = item.titleSize || 16;
  const titleM = Math.max(14, Math.round(titleD * 0.92));
  const bodyD = item.textSize || 14.5;
  const bodyM = Math.max(13, Math.round(bodyD * 0.92));
  const titleHD = item.title ? textH(item.title, titleD, innerD, true) : 0;
  const titleHM = item.title ? textH(item.title, titleM, innerM, true) : 0;
  const bodyHD = item.text ? textH(item.text, bodyD, innerD, false) : 0;
  const bodyHM = item.text ? textH(item.text, bodyM, innerM, false) : 0;
  const contentD = joinHeights(gap, [titleHD, bodyHD]);
  const contentM = joinHeights(gap, [titleHM, bodyHM]);
  const iconHD = Math.round(iconSize * LH);
  const iconHM = Math.round(iconSize * 0.85 * LH);
  const hD = pad * 2 + Math.max(contentD, iconHD);
  const hM = pad * 2 + Math.max(contentM, iconHM);
  out.push(
    rectangle(
      item.bg || 'rgba(20,26,22,1)',
      {
        radius: item.radius != null ? item.radius : 16,
        name: 'guarantee-bg',
        borderColor: item.borderColor || 'rgba(111,186,111,0.35)',
        borderWidth: item.borderWidth,
      },
      { x: left, y: desk.y, w: width, h: hD },
      { ...mob, h: hM },
    ),
  );
  const badge = textBlock(
    item.icon || '🛡️',
    {
      sizeD: iconSize,
      sizeM: Math.round(iconSize * 0.85),
      align: 'center',
      bold: false,
      color: 'rgba(255,255,255,1)',
      name: 'guarantee-icon',
      hD: iconHD,
      hM: iconHM,
    },
    { x: left + pad, y: desk.y + Math.round((hD - iconHD) / 2), w: iconBoxD },
    { x: mob.x + pad, y: mob.y + Math.round((hM - iconHM) / 2), w: iconBoxM },
  );
  out.push(badge.node);
  // The words sit right of the icon, centred as one block against the box height.
  const textLeftD = left + pad + iconBoxD + 18;
  const textLeftM = mob.x + pad + iconBoxM + 12;
  let deskY = desk.y + Math.round((hD - contentD) / 2);
  let mobY = mob.y + Math.round((hM - contentM) / 2);
  const write = (html, opts) =>
    out.push(
      textBlock(
        html,
        { align: 'left', ...opts },
        { x: textLeftD, y: deskY, w: innerD },
        { x: textLeftM, y: mobY, w: innerM },
      ).node,
    );
  if (item.title) {
    const color = item.titleColor || 'rgba(111,186,111,1)';
    write(item.title, { sizeD: titleD, sizeM: titleM, bold: true, color, name: 'guarantee-title' });
    deskY += titleHD + gap;
    mobY += titleHM + gap;
  }
  if (item.text) {
    const color = item.textColor || 'rgba(180,196,182,1)';
    write(item.text, { sizeD: bodyD, sizeM: bodyM, bold: false, color, name: 'guarantee-text' });
  }
  return { d: hD, m: hM };
}

function placePriceTable(item, slot, out) {
  const { desk, mob } = slot;
  const LABEL_SHARE = 0.66;
  const PRICE_SHARE = 0.3;
  const pad = item.pad != null ? item.pad : 26;
  const rowGap = item.rowGap != null ? item.rowGap : 13;
  const halfGap = Math.round(rowGap / 2);
  const width = cappedWidth(desk.w, item.maxWidth);
  const left = desk.x + Math.round((desk.w - width) / 2);
  const innerD = width - pad * 2;
  const innerM = mob.w - pad * 2;
  const rows = item.rows || [];
  const rowSizeD = item.rowSize || 15;
  const rowSizeM = Math.max(13, Math.round(rowSizeD * 0.9));
  const titleSizeD = item.titleSize || 13;
  const titleSizeM = Math.max(12, titleSizeD - 1);
  const totalSizeD = item.totalSize || 19;
  const totalSizeM = Math.round(totalSizeD * 0.9);

  // Measure everything first: the background box has to know its full height.
  const pairHeight = (pair, size, inner, boldLabel) =>
    Math.max(
      textH(pair.label, size, inner * LABEL_SHARE, boldLabel),
      textH(pair.price, size, inner * PRICE_SHARE, true),
    );
  const rowHeights = rows.map((row) => ({
    d: pairHeight(row, rowSizeD, innerD, false),
    m: pairHeight(row, rowSizeM, innerM, false),
  }));
  const titleHD = item.title ? textH(item.title, titleSizeD, innerD, true) + 14 : 0;
  const titleHM = item.title ? textH(item.title, titleSizeM, innerM, true) + 12 : 0;
  const totalHD = item.total ? pairHeight(item.total, totalSizeD, innerD, true) + 10 : 0;
  const totalHM = item.total ? pairHeight(item.total, totalSizeM, innerM, true) + 8 : 0;
  const strikeHD = item.strike ? textH(item.strike, 15, innerD, false) + 8 : 0;
  const strikeHM = item.strike ? textH(item.strike, 14, innerM, false) + 6 : 0;
  const todayHD = item.today ? textH(item.today, 16, innerD, false) : 0;
  const todayHM = item.today ? textH(item.today, 15, innerM, false) : 0;
  let rowsD = 0;
  let rowsM = 0;
  for (const h of rowHeights) {
    rowsD += h.d + rowGap;
    rowsM += h.m + rowGap;
  }
  const hD = pad + titleHD + rowsD + totalHD + strikeHD + todayHD + pad;
  const hM = pad + titleHM + rowsM + totalHM + strikeHM + todayHM + pad;

  out.push(
    rectangle(
      item.bg || PANEL,
      {
        radius: item.radius != null ? item.radius : 18,
        name: 'price-bg',
        borderColor: item.borderColor,
        borderWidth: item.borderWidth,
      },
      { x: left, y: desk.y, w: width, h: hD },
      { ...mob, h: hM },
    ),
  );

  let deskY = desk.y + pad;
  let mobY = mob.y + pad;
  const insetD = (y) => ({ x: left + pad, y, w: innerD });
  const insetM = (y) => ({ x: mob.x + pad, y, w: innerM });
  const hairline = (color, y1, y2) =>
    rectangle(
      color,
      { radius: 1, name: 'price-line', borderWidth: 0 },
      { ...insetD(y1), h: 1 },
      { ...insetM(y2), h: 1 },
    );
  // A label on the left and its price right-aligned in the last 30% of the row.
  const writePair = (pair, look, y1, y2) => {
    const sizes = { sizeD: look.sizeD, sizeM: look.sizeM };
    const labelOpts = { ...sizes, align: 'left', bold: look.boldLabel, color: look.labelColor };
    out.push(
      textBlock(
        pair.label,
        { ...labelOpts, name: look.labelName },
        { x: left + pad, y: y1, w: Math.round(innerD * LABEL_SHARE) },
        { x: mob.x + pad, y: y2, w: Math.round(innerM * LABEL_SHARE) },
      ).node,
    );
    const priceOpts = { ...sizes, align: 'right', bold: true, color: look.priceColor };
    out.push(
      textBlock(
        pair.price,
        { ...priceOpts, name: look.priceName },
        {
          x: left + pad + Math.round(innerD * (1 - PRICE_SHARE)),
          y: y1,
          w: Math.round(innerD * PRICE_SHARE),
        },
        {
          x: mob.x + pad + Math.round(innerM * (1 - PRICE_SHARE)),
          y: y2,
          w: Math.round(innerM * PRICE_SHARE),
        },
      ).node,
    );
  };

  if (item.title) {
    const look = {
      sizeD: titleSizeD,
      sizeM: titleSizeM,
      align: 'center',
      bold: true,
      color: item.titleColor || GOLD,
      name: 'price-title',
    };
    out.push(textBlock(item.title, look, insetD(deskY), insetM(mobY)).node);
    const color = item.lineColor || 'rgba(255,255,255,0.10)';
    out.push(hairline(color, deskY + titleHD - 7, mobY + titleHM - 6));
    deskY += titleHD;
    mobY += titleHM;
  }

  const rowLook = {
    sizeD: rowSizeD,
    sizeM: rowSizeM,
    boldLabel: false,
    labelColor: item.labelColor || MUTED,
    priceColor: item.priceColor || INK,
    labelName: 'price-label',
    priceName: 'price-value',
  };
  rows.forEach((row, index) => {
    const h = rowHeights[index];
    writePair(row, rowLook, deskY, mobY);
    if (index < rows.length - 1) {
      const color = item.lineColor || 'rgba(255,255,255,0.06)';
      out.push(hairline(color, deskY + h.d + halfGap - 1, mobY + h.m + halfGap - 1));
    }
    deskY += h.d + rowGap;
    mobY += h.m + rowGap;
  });

  if (item.total) {
    const tone = item.totalColor || GOLD;
    out.push(hairline(item.lineColor || 'rgba(255,255,255,0.14)', deskY - halfGap, mobY - halfGap));
    const totalLook = {
      sizeD: totalSizeD,
      sizeM: totalSizeM,
      boldLabel: true,
      labelColor: tone,
      priceColor: tone,
      labelName: 'price-total',
      priceName: 'price-total-value',
    };
    writePair(item.total, totalLook, deskY + 6, mobY + 5);
    deskY += totalHD;
    mobY += totalHM;
  }

  if (item.strike) {
    const look = {
      sizeD: 15,
      sizeM: 14,
      align: 'center',
      bold: false,
      color: item.strikeColor || 'rgba(140,140,150,1)',
      name: 'price-strike',
    };
    const struck = `<span style='text-decoration:line-through;'>${item.strike}</span>`;
    out.push(textBlock(struck, look, insetD(deskY + 4), insetM(mobY + 3)).node);
    deskY += strikeHD;
    mobY += strikeHM;
  }

  if (item.today) {
    const look = {
      sizeD: 16,
      sizeM: 15,
      align: 'center',
      bold: false,
      color: item.todayColor || INK,
      name: 'price-today',
    };
    out.push(textBlock(item.today, look, insetD(deskY), insetM(mobY)).node);
  }
  return { d: hD, m: hM };
}

function placeDivider(item, slot, out) {
  const { desk, mob } = slot;
  const share = item.width || 0.36;
  const thickness = item.thickness || 1;
  const widthD = Math.round(desk.w * share);
  const widthM = Math.round(mob.w * share);
  out.push(
    rectangle(
      item.color || 'rgba(255,255,255,0.12)',
      { radius: 1, name: 'divider', borderWidth: 0 },
      { x: middle(desk, widthD), y: desk.y, w: widthD, h: thickness },
      { x: middle(mob, widthM), y: mob.y, w: widthM, h: thickness },
    ),
  );
  return { d: thickness, m: thickness };
}

function placeProgress(item, slot, out) {
  const { desk, mob } = slot;
  const share = item.width || 0.7;
  const thickness = item.thickness || 8;
  const value = Math.max(0, Math.min(1, item.value != null ? item.value : 0.5));
  const trackD = Math.round(desk.w * share);
  const trackM = Math.round(mob.w * Math.min(1, share + 0.15)); // a little wider on a phone
  const deskX = middle(desk, trackD);
  const mobX = middle(mob, trackM);
  out.push(
    rectangle(
      item.trackColor || 'rgba(0,0,0,0.45)',
      {
        radius: 99,
        name: 'progress-track',
        borderColor: item.borderColor || 'rgba(255,255,255,0.12)',
        borderWidth: 1,
      },
      { x: deskX, y: desk.y, w: trackD, h: thickness },
      { x: mobX, y: mob.y, w: trackM, h: thickness },
    ),
  );
  const buttonFill = theme.button.bg;
  out.push(
    rectangle(
      item.fillColor || buttonFill || 'rgba(120,190,120,1)',
      {
        radius: 99,
        name: 'progress-fill',
        borderWidth: 0,
        boxShadow: item.glow ? glowFrom(item.fillColor || buttonFill || '') : '',
      },
      { x: deskX, y: desk.y, w: Math.max(thickness, Math.round(trackD * value)), h: thickness },
      { x: mobX, y: mob.y, w: Math.max(thickness, Math.round(trackM * value)), h: thickness },
    ),
  );
  let hD = thickness;
  let hM = thickness;
  if (item.label) {
    const labelSize = item.labelSize || 12;
    const caption = textBlock(
      item.label,
      {
        sizeD: labelSize,
        sizeM: Math.max(11, labelSize - 1),
        align: 'center',
        bold: false,
        color: item.labelColor || FAINT,
        name: 'progress-label',
      },
      { x: desk.x, y: desk.y + thickness + 10, w: desk.w },
      { x: mob.x, y: mob.y + thickness + 8, w: mob.w },
    );
    out.push(caption.node);
    hD += 10 + caption.hD;
    hM += 8 + caption.hM;
  }
  return { d: hD, m: hM };
}

// Button fields a ctaBlock hands down to its button unchanged.
const CTA_BUTTON_KEYS = [
  'href',
  'scrollTo',
  'widthMobile',
  'height',
  'size',
  'sizeMobile',
  'bg',
  'color',
  'radius',
  'boxShadow',
  'animation',
];

function placeCtaBlock(item, slot, out) {
  const parts = [];
  if (item.arrow !== false) {
    parts.push({
      kind: 'text',
      html: item.arrowText || '▼ ▼ ▼',
      size: 15,
      color: item.arrowColor || firstColor(item.bg || theme.button.bg || ''),
      align: 'center',
      maxWidth: 9999,
    });
  }
  const button = { kind: 'button', text: item.text, width: item.width || 0.62 };
  for (const key of CTA_BUTTON_KEYS) button[key] = item[key];
  parts.push(button);
  if (item.sub) {
    parts.push({
      kind: 'text',
      html: item.sub,
      size: item.subSize || 12,
      color: item.subColor || FAINT,
      align: 'center',
    });
  }
  return stackItems(parts, item.gap != null ? item.gap : 14, slot, out);
}

function placeIconRow(item, slot, out) {
  const cell = (entry) => ({
    gap: 6,
    items: [
      {
        kind: 'text',
        html: entry.icon || '•',
        size: item.iconSize || 26,
        align: 'center',
        color: entry.iconColor || item.iconColor || INK,
        maxWidth: 9999,
      },
      {
        kind: 'text',
        html: entry.text || '',
        size: item.textSize || 13,
        align: 'center',
        color: entry.color || item.color || MUTED,
        maxWidth: 9999,
      },
    ],
  });
  const cols = (item.items || []).map(cell);
  return place({ kind: 'row', gap: item.gap != null ? item.gap : 18, cols }, slot, out);
}

function placeWindow(item, slot, out) {
  const { desk, mob } = slot;
  const PAD = 18;
  const BAR_H = 40;
  const LINE_GAP = 10;
  const SIZE_D = 14;
  const SIZE_M = 13;
  const innerD = desk.w - PAD * 2;
  const innerM = mob.w - PAD * 2;
  const lines = item.lines || [];
  let bodyD = 0;
  let bodyM = 0;
  const lineHeights = lines.map((line) => {
    const d = textH(line.text, SIZE_D, innerD * 0.9, false);
    const m = textH(line.text, SIZE_M, innerM * 0.9, false);
    bodyD += d + LINE_GAP;
    bodyM += m + LINE_GAP;
    return { d, m };
  });
  const hD = BAR_H + PAD + bodyD + PAD;
  const hM = BAR_H + PAD + bodyM + PAD;
  out.push(
    rectangle(
      item.bg || PANEL,
      {
        radius: 16,
        borderColor: item.borderColor || 'rgba(255,255,255,0.14)',
        borderWidth: 1,
        name: 'window-bg',
        boxShadow: '0px 30px 80px rgba(0,0,0,0.5)',
      },
      { ...desk, h: hD },
      { ...mob, h: hM },
    ),
  );
  const titleBar = textBlock(
    item.title || 'Window',
    { sizeD: 12.5, sizeM: 12, align: 'left', bold: false, color: MUTED, name: 'window-bar' },
    { x: desk.x + PAD + 30, y: desk.y + 12, w: innerD - 30 },
    { x: mob.x + PAD + 30, y: mob.y + 12, w: innerM - 30 },
  );
  out.push(titleBar.node);
  let deskY = desk.y + BAR_H + PAD;
  let mobY = mob.y + BAR_H + PAD;
  lines.forEach((line, index) => {
    const mine = line.who === 'you'; // the visitor's own lines sit on the right
    const bubble = textBlock(
      line.text,
      {
        sizeD: SIZE_D,
        sizeM: SIZE_M,
        align: mine ? 'right' : 'left',
        bold: false,
        color: mine ? 'rgba(255,255,255,1)' : SOFT,
        name: 'window-line',
      },
      { x: desk.x + PAD, y: deskY, w: innerD },
      { x: mob.x + PAD, y: mobY, w: innerM },
    );
    out.push(bubble.node);
    deskY += lineHeights[index].d + LINE_GAP;
    mobY += lineHeights[index].m + LINE_GAP;
  });
  return { d: hD, m: hM };
}

function placeSpacer(item) {
  return { d: item.height || 40, m: item.heightMobile || item.height || 40 };
}

const DEFAULT_FORM_FIELDS = [
  { name: 'full_name', placeholder: 'Họ và tên', type: 'text', required: true },
  { name: 'phone_number', placeholder: 'Số điện thoại', type: 'phone', required: true },
];
const FORM_BORDER = 'rgba(147, 147, 147, 1)';

function placeForm(item, slot, out) {
  const { desk, mob } = slot;
  const FIELD_H = 50;
  const FIELD_GAP = 14;
  const PAD = 16;
  const SUBMIT_H = 60;
  const fields = item.fields || DEFAULT_FORM_FIELDS;
  const formId = makeId();
  const children = [];
  const childD = desk.w - 1;
  const childM = mob.w - 1;
  let top = PAD;
  for (const field of fields) {
    const type = (field.type || '').toLowerCase();
    const specials = {
      required: field.required !== false,
      parentCarousel: formId,
      field_placeholder: field.placeholder || field.name,
      field_name: field.name,
    };
    if (type === 'email') {
      specials.useInputPattern = true;
      specials.inputPattern = '[^@\\s]+@[^@\\s]+\\.[^@\\s]+';
    } else if (type === 'phone') {
      specials.validate = true;
      specials.phone_validator = '^(\\+84|84|0)(3|5|7|8|9)([0-9]{8})$';
    }
    const look = (w) => ({
      width: w,
      top,
      left: 0,
      height: FIELD_H,
      ...outline('1px', FORM_BORDER, '6px'),
      background: '#fff',
    });
    const ready = () => ({ notloaded: false });
    children.push(
      element(
        'input',
        specials,
        {},
        devices(view(look(childM), ready()), view(look(childD), ready())),
        { ...props('Input'), field_default: true },
      ),
    );
    top += FIELD_H + FIELD_GAP;
  }

  const submitTop = top + 6;
  const submitBg = item.submitBg || (theme.button && theme.button.bg) || DEFAULT_CTA;
  const submitLook = (w) => ({
    width: w,
    top: submitTop,
    left: 0,
    height: SUBMIT_H,
    fontWeight: 'bold',
    fontSize: '18',
    color: item.submitColor || 'rgba(255,255,255,1)',
    boxShadow: glowFrom(submitBg),
    ...outline(0, 'rgba(229,231,235,1)', '12px'),
    background: submitBg,
  });
  const submitConfig = () => ({ notloaded: false, bgHidden: {} });
  children.push(
    element(
      'button',
      { text: String(item.submitText || 'GỬI NGAY'), parentCarousel: formId, submit: true },
      {},
      devices(view(submitLook(childM), submitConfig()), view(submitLook(childD), submitConfig())),
      props('button'),
    ),
  );

  const formH = submitTop + SUBMIT_H + PAD;
  const frame = (box) => ({
    width: box.w,
    top: Math.round(box.y),
    left: Math.round(box.x),
    height: formH,
    fontSize: '18',
    ...outline('1px', FORM_BORDER, '8px'),
  });
  const frameConfig = () => ({ notloaded: false, borderColorHidden: {} });
  const specials = {
    submit_success: item.submit || 2,
    redirect_url: item.redirect || '',
    multiFormParent: '',
    fb_event_type: 'Lead',
    event_name_custom: 'generate_lead',
  };
  out.push(
    element(
      'form',
      specials,
      {},
      devices(view(frame(mob), frameConfig()), view(frame(desk), frameConfig())),
      props('form'),
      { children },
      formId,
    ),
  );
  return { d: formH, m: formH };
}

const PLACERS = {
  row: placeRow,
  cardsrow: placeRow,
  testimonialrow: placeRow,
  hero: placeHero,
  heading: placeText,
  text: placeText,
  image: placeImage,
  button: placeButton,
  badge: placeBadge,
  card: placeCard,
  testimonial: placeTestimonial,
  guarantee: placeGuarantee,
  pricetable: placePriceTable,
  divider: placeDivider,
  progress: placeProgress,
  ctablock: placeCtaBlock,
  iconrow: placeIconRow,
  window: placeWindow,
  spacer: placeSpacer,
  form: placeForm,
};

// Lays out one item of any kind; theme defaults for the kind are merged in first.
function place(raw, slot, out) {
  const item = applyKindDefaults(raw);
  const kind = (item.kind || '').toLowerCase();
  if (!Object.prototype.hasOwnProperty.call(PLACERS, kind)) {
    throw new Error('kind la: ' + item.kind);
  }
  return PLACERS[kind](item, slot, out, kind);
}

// Places items one under another, `gap` apart (70% of it on mobile).
function stackItems(items, gap, slot, out) {
  const gapMob = Math.round(gap * 0.7);
  let deskY = slot.desk.y;
  let mobY = slot.mob.y;
  let index = 0;
  for (const item of items) {
    if (index > 0) {
      deskY += gap;
      mobY += gapMob;
    }
    index += 1;
    const used = place(item, moveTo(slot, deskY, mobY), out);
    deskY += used.d;
    mobY += used.m;
  }
  return { d: deskY - slot.desk.y, m: mobY - slot.mob.y };
}

/* ---------- page ---------- */

function buildSection(section) {
  const children = [];
  const topD = section.padTop != null ? section.padTop : 56;
  const topM = section.padTopMobile != null ? section.padTopMobile : Math.round(topD * 0.72);
  const bottomD = section.padBottom != null ? section.padBottom : topD;
  const bottomM =
    section.padBottomMobile != null ? section.padBottomMobile : Math.round(bottomD * 0.8);
  const content = stackItems(
    section.elements || [],
    section.gap != null ? section.gap : 18,
    {
      desk: { x: GUTTER_DESKTOP, y: topD, w: CANVAS_DESKTOP - GUTTER_DESKTOP * 2 },
      mob: { x: GUTTER_MOBILE, y: topM, w: CANVAS_MOBILE - GUTTER_MOBILE * 2 },
    },
    children,
  );
  const heightD = Math.max(section.minHeight || 0, Math.round(topD + content.d + bottomD));
  const heightM = Math.max(section.minHeightMobile || 0, Math.round(topM + content.m + bottomM));
  const look = (height) => {
    const styles = { position: 'relative', height };
    if (section.background) styles.background = section.background;
    if (section.fontSize) styles.fontSize = String(section.fontSize);
    return styles;
  };
  const config = () => ({ notloaded: false, bgHidden: {} });
  // The section id is drawn after its children's ids.
  return element(
    'section',
    { imageCompression: true },
    {},
    devices(view(look(heightM), config()), view(look(heightD), config())),
    props(section.name || 'section', false),
    { events: [], children },
  );
}

function buildPageSource(spec) {
  setTheme(spec.theme);
  const page = resolveDeep(spec);
  const settings = {
    width_section: { mobile: CANVAS_MOBILE, desktop: CANVAS_DESKTOP },
    title: page.title || page.name || 'Landing Page',
    tiktok_script: '',
    thumbnail: page.thumbnail || '',
    send_info_to_thank_page: true,
    keywords: page.keywords || '',
    global_track_ids: [],
    fontGeneral: page.font || 'Montserrat',
    fb_tracking_code: '',
    favicon: page.favicon || '',
    extra_script: page.extraScript || '',
    extra_css: page.extraCss || '',
    description: page.description || '',
    country: '84',
    bhet: page.beforeHead || '',
    bbet: page.beforeBody || '',
    auto_save_info_user: true,
    auto_save_draft: true,
    auto_complete_form_in_popup: true,
    analytic_heatmap: true,
  };
  return {
    settings,
    popup: [],
    page: (page.sections || []).map((section) => buildSection(section)),
    options: { versionID: '', mobileOnly: !!page.mobileOnly },
    cartConfigs: {},
  };
}

function buildEnvelope(spec) {
  const source = buildPageSource(spec);
  return {
    source,
    owner_id: spec.owner_id || '',
    name: spec.name || 'Landing Page',
    engine: 2,
    email: {},
    data_set_id: [],
  };
}

module.exports = {
  buildPageSource,
  buildEnvelope,
  textH,
  lineW,
  runsOf,
  stripHtml,
  measureText,
  LH,
  CHAR_W,
};

function runCli(argv) {
  const strict = argv.includes('--check');
  const [specPath, outPath] = argv.slice(2).filter((arg) => arg !== '--check');
  if (!specPath) {
    console.log('Cach dung: node webcake-build.js spec.json out.pke [--check]');
    process.exit(1);
  }
  const envelope = buildEnvelope(JSON.parse(fs.readFileSync(specPath, 'utf8')));
  const target = outPath || specPath.replace(/\.json$/i, '') + '.pke';
  fs.writeFileSync(target, encodeMsgpack(envelope).toString('base64'));
  const sections = envelope.source.page;
  const nodeCount = sections.reduce((sum, section) => sum + section.children.length, 0);
  console.log('OK build ->', target, '| sections:', sections.length, '| nodes:', nodeCount);
  // Lint right away so layout problems show up before the file is handed over.
  try {
    const { lintSource, formatReport } = require('./webcake-lint.js');
    const report = lintSource(envelope.source);
    console.log(formatReport(report));
    if (strict && report.errors.length) process.exit(1);
  } catch (err) {
    if (err.code !== 'MODULE_NOT_FOUND') throw err;
  }
}

if (require.main === module) runCli(process.argv);
