#!/usr/bin/env node
/*
 * webcake-html.js - a static HTML reader with no outside packages: tokenizer, CSS cascade and
 * computed style.
 *
 * Its one job is turning an HTML string into a node tree where every element carries `css` (the
 * desktop style, inherited properties included: color, font size and family, text-align, weight,
 * line-height, font-style...) and `cssM` (only what a mobile max-width @media overrides).
 * webcake-from-html.js builds the Webcake spec from that tree.
 *
 * Hand written on purpose instead of jsdom or cheerio: the skill is copied into the user's brain
 * and run as plain `node tools/...` with no `npm install` step, so any dependency would break it
 * on a machine without network.
 */
'use strict';

const words = (list) => new Set(list.split(' '));

const VOID = words('area base br col embed hr img input link meta param source track wbr');
// Elements whose content is raw text up to the matching end tag.
const RAW = words('script style textarea title');
// An open element on the left is closed implicitly when one of these tags starts, the same way a
// browser closes <p>a<p>b or a list item before the next one.
const AUTO_CLOSE = {
  p: words('p div section ul ol h1 h2 h3 h4 h5 h6 table form blockquote pre hr'),
  li: words('li'),
  dt: words('dt dd'),
  dd: words('dt dd'),
  td: words('td th tr'),
  th: words('td th tr'),
  tr: words('tr'),
  option: words('option'),
  thead: words('tbody tfoot'),
  tbody: words('tbody tfoot'),
};

/* ---------------------------------- 1. HTML into a tree ---------------------------------- */

const ATTRIBUTE = /([^\s=/>]+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'>`]+)))?/g;

function parseAttrs(s) {
  const attrs = {};
  for (const [, written, doubleQuoted, singleQuoted, bare] of s.matchAll(ATTRIBUTE)) {
    const name = written.toLowerCase();
    if (name === '/') continue;
    attrs[name] = doubleQuoted ?? singleQuoted ?? bare ?? '';
  }
  return attrs;
}

// Index of the '>' that ends a tag, skipping any '>' inside a quoted attribute value.
function tagEnd(src, from) {
  let quote = '';
  for (let at = from + 1; at < src.length; at++) {
    const ch = src[at];
    if (quote) {
      if (ch === quote) quote = '';
    } else if (ch === '"' || ch === "'") quote = ch;
    else if (ch === '>') return at;
  }
  return -1;
}

// Closing tag: pop back to the nearest open element of that name; a stray one changes nothing.
function closeElement(open, root, name) {
  let probe = open;
  while (probe && probe !== root && probe.tag !== name) probe = probe.parent;
  return probe && probe !== root ? probe.parent : open;
}

// The body of a raw-text element runs to its end tag (or to the end of the input). Returns where
// parsing continues.
function readRawText(src, from, element) {
  const rest = src.slice(from);
  const end = new RegExp('</\\s*' + element.tag + '\\s*>', 'i').exec(rest);
  const text = end ? rest.slice(0, end.index) : rest;
  element.children.push({ tag: '#text', text, parent: element, raw: true });
  return from + (end ? end.index + end[0].length : rest.length);
}

function parseHTML(src) {
  const root = { tag: '#root', attrs: {}, children: [], parent: null };
  let open = root;
  let pos = 0;
  const attach = (child) => {
    child.parent = open;
    open.children.push(child);
    return child;
  };
  const addText = (text) => {
    if (text) attach({ tag: '#text', text, children: [] });
  };
  while (pos < src.length) {
    const lt = src.indexOf('<', pos);
    if (lt < 0) {
      addText(src.slice(pos));
      break;
    }
    if (lt > pos) addText(src.slice(pos, lt));
    if (src.startsWith('<!', lt)) {
      // A comment runs to "-->"; a doctype or CDATA to the next '>'.
      const comment = src.startsWith('<!--', lt);
      const stop = src.indexOf(comment ? '-->' : '>', lt);
      pos = stop < 0 ? src.length : stop + (comment ? 3 : 1);
      continue;
    }
    const gt = tagEnd(src, lt);
    if (gt < 0) {
      addText(src.slice(lt));
      break;
    }
    const inside = src.slice(lt + 1, gt);
    pos = gt + 1;
    if (inside[0] === '/') {
      open = closeElement(open, root, inside.slice(1).trim().toLowerCase());
      continue;
    }
    const cut = inside.search(/[\s/>]/);
    const name = (cut < 0 ? inside : inside.slice(0, cut)).toLowerCase();
    const attrs = parseAttrs(cut < 0 ? '' : inside.slice(cut));
    while (AUTO_CLOSE[open.tag] && AUTO_CLOSE[open.tag].has(name)) open = open.parent;
    const element = attach({ tag: name, attrs, children: [] });
    if (VOID.has(name) || /\/\s*$/.test(inside)) continue;
    if (RAW.has(name)) {
      pos = readRawText(src, pos, element);
      continue;
    }
    open = element;
  }
  return root;
}

/* ---------------------------------------- 2. CSS ---------------------------------------- */

// Split on `sep` only outside quotes, parentheses and brackets; pieces are trimmed, empty dropped.
function splitTop(s, sep) {
  const pieces = [];
  let depth = 0;
  let quote = '';
  let piece = '';
  for (const ch of s) {
    if (quote) {
      if (ch === quote) quote = '';
    } else if (ch === '"' || ch === "'") {
      quote = ch;
    } else {
      if (ch === '(' || ch === '[') depth++;
      if (ch === ')' || ch === ']') depth--;
      if (ch === sep && depth === 0) {
        pieces.push(piece);
        piece = '';
        continue;
      }
    }
    piece += ch;
  }
  pieces.push(piece);
  return pieces.map((x) => x.trim()).filter(Boolean);
}

function parseDecls(body) {
  const decls = {};
  for (const part of splitTop(body, ';')) {
    const colon = part.indexOf(':');
    if (colon < 0) continue;
    const name = part.slice(0, colon).trim().toLowerCase();
    const value = part
      .slice(colon + 1)
      .trim()
      .replace(/\s*!important$/i, '')
      .trim();
    if (name) decls[name] = value;
  }
  return decls;
}

// Weighted as ids * 10000 + (classes, attributes, pseudo-classes) * 100 + (types, pseudo-elements).
function specificity(sel) {
  let classLike = 0;
  let typeLike = 0;
  const rest = sel
    .replace(/\[[^\]]*\]/g, () => {
      classLike++;
      return ' ';
    })
    .replace(/::[\w-]+/g, () => {
      typeLike++;
      return ' ';
    })
    .replace(/:[\w-]+(\([^)]*\))?/g, () => {
      classLike++;
      return ' ';
    });
  const count = (pattern, text) => (text.match(pattern) || []).length;
  const ids = count(/#[\w-]+/g, rest);
  classLike += count(/\.[\w-]+/g, rest);
  typeLike += count(/\b[a-zA-Z][\w-]*\b/g, rest.replace(/[#.][\w-]+/g, ' '));
  return ids * 10000 + classLike * 100 + typeLike;
}

// Reference viewport widths at which @media conditions are evaluated.
const REF_W = { desktop: 1280, mobile: 420 };

/**
 * Does an @media condition hold at viewport `width`?
 * It must really be evaluated: real pages use @media (max-width:980px), and an earlier version
 * that compared against a fixed 820 filed such blocks under DESKTOP. The mobile
 * `.grid3{grid-template-columns:1fr}` and `.links{display:none}` then won on desktop, turning a
 * three-column grid into one column and hiding the navigation, the worst drift the builder had.
 */
function mediaMatch(cond, width) {
  const query = String(cond || '').replace(/^@media\s*/i, '');
  const alternatives = splitTop(query, ',');
  if (!alternatives.length) return true;
  return alternatives.some((alternative) => {
    if (/\bprint\b/i.test(alternative)) return false;
    const bounds = /\(\s*(min|max)-width\s*:\s*([\d.]+)(px|r?em)?\s*\)/gi;
    for (const [, side, amount, unit] of alternative.matchAll(bounds)) {
      const limit = parseFloat(amount) * (unit && /em$/i.test(unit) ? 16 : 1);
      const inside = side.toLowerCase() === 'min' ? width >= limit : width <= limit;
      if (!inside) return false;
    }
    return true;
  });
}

function closingBrace(chunk, open) {
  let depth = 0;
  for (let at = open; at < chunk.length; at++) {
    if (chunk[at] === '{') depth++;
    else if (chunk[at] === '}' && --depth === 0) return at;
  }
  return chunk.length - 1;
}

/** Returns { rules: [{sel, decls, spec, order, bps}], atRules: string[] }. */
function parseCSS(text, bpDefault) {
  const rules = [];
  const atRules = [];
  let order = 0;
  const walk = (chunk, bps) => {
    let from = 0;
    while (from < chunk.length) {
      const brace = chunk.indexOf('{', from);
      if (brace < 0) break;
      const head = chunk.slice(from, brace).trim();
      const end = closingBrace(chunk, brace);
      const body = chunk.slice(brace + 1, end);
      from = end + 1;
      if (!head.startsWith('@')) {
        const decls = parseDecls(body);
        for (const sel of splitTop(head, ',')) {
          rules.push({ sel, decls, spec: specificity(sel), order: order++, bps: bps.slice() });
        }
        continue;
      }
      const kind = head.slice(1).split(/[\s(]/)[0].toLowerCase();
      if (kind === 'media') {
        // Keep only the breakpoints whose reference width satisfies the condition.
        const holding = bps.filter((bp) => mediaMatch(head, REF_W[bp]));
        if (holding.length) walk(body, holding);
      } else if (kind === 'supports') {
        walk(body, bps);
      } else {
        // @keyframes, @font-face and the like pass through untouched for extraCss.
        atRules.push(head + '{' + body + '}');
      }
    }
  };
  walk(String(text || '').replace(/\/\*[\s\S]*?\*\//g, ''), bpDefault || ['desktop']);
  return { rules, atRules };
}

/* ---------------------------------- 3. Selector matching ---------------------------------- */

// Interactive states never apply to the static page that gets rebuilt.
const PSEUDO_STATE =
  /:(hover|focus|active|visited|focus-within|focus-visible|target|checked|disabled)\b/i;
const COMBINATORS = new Set(['>', '+', '~']);

function classesOf(node) {
  const list = (node.attrs && node.attrs.class) || '';
  return String(list).split(/\s+/).filter(Boolean);
}

function simpleMatches(node, part) {
  if (part[0] === '#') return (node.attrs.id || '') === part.slice(1);
  if (part[0] === '.') return classesOf(node).includes(part.slice(1));
  if (part[0] !== '[') return part === '*' || node.tag === part.toLowerCase();
  const test = /\[([\w-]+)(?:([~^$*|]?=)\s*"?([^"\]]*)"?)?\]/.exec(part);
  if (!test) return false;
  const [, attribute, operator, expected] = test;
  const actual = node.attrs[attribute.toLowerCase()];
  if (actual === undefined) return false;
  if (operator === '=') return actual === expected;
  if (operator === '*=') return String(actual).includes(expected);
  if (operator === '^=') return String(actual).startsWith(expected);
  return true;
}

function matchCompound(node, comp) {
  if (!node || node.tag === '#text' || node.tag === '#root') return false;
  const rootSelector = /:root\b/.test(comp);
  // :root is where real pages usually keep their palette (CSS variables); it means <html>.
  if (rootSelector && node.tag !== 'html') return false;
  const plain = comp.replace(/::?[\w-]+(\([^)]*\))?/g, ''); // states were filtered out earlier
  const parts = plain.match(/([#.]?[\w-]+|\[[^\]]*\])/g) || [];
  // Stripping pseudos leaves ":root" empty, so answer here, or the palette would never be read.
  if (!parts.length) return rootSelector || plain === '*' || comp === '*';
  return parts.every((part) => simpleMatches(node, part));
}

// Move one combinator step left from `anchor`; returns the element that matched `want`, or null.
function stepLeft(anchor, combinator, want) {
  if (combinator === '>') {
    const parent = anchor.parent;
    return matchCompound(parent, want) ? parent : null;
  }
  if (combinator === ' ') {
    for (let up = anchor.parent; up; up = up.parent) {
      if (matchCompound(up, want)) return up;
    }
    return null;
  }
  const siblings = ((anchor.parent && anchor.parent.children) || []).filter(
    (c) => c.tag !== '#text',
  );
  for (let at = siblings.indexOf(anchor) - 1; at >= 0; at--) {
    if (matchCompound(siblings[at], want)) return siblings[at];
    if (combinator === '+') break;
  }
  return null;
}

function matchSelector(node, sel) {
  if (PSEUDO_STATE.test(sel)) return false;
  const tokens = sel
    .trim()
    .split(/\s*(>|\+|~)\s*|\s+/)
    .filter(Boolean);
  let at = tokens.length - 1;
  if (!matchCompound(node, tokens[at])) return false;
  at--;
  let anchor = node;
  while (at >= 0) {
    const combinator = COMBINATORS.has(tokens[at]) ? tokens[at--] : ' ';
    const want = tokens[at--];
    if (want === undefined) return false;
    anchor = stepLeft(anchor, combinator, want);
    if (!anchor) return false;
  }
  return true;
}

/* ---------------------------------- 4. Computed style ---------------------------------- */

const INHERITED = (
  'color font-family font-size font-weight font-style text-align line-height letter-spacing ' +
  'text-transform font-variant list-style-type'
).split(' ');

/** Replace var(--name, fallback) with its value. Variables inherit, so the map is gathered down the tree. */
function resolveVars(v, vars, depth) {
  if (typeof v !== 'string' || v.indexOf('var(') < 0) return v;
  const level = depth || 0;
  if (level > 8) return v;
  return v.replace(/var\(\s*(--[\w-]+)\s*(?:,\s*([^]*?))?\)/g, (whole, name, fallback) => {
    if (vars[name] != null) return resolveVars(vars[name], vars, level + 1);
    if (fallback != null) return resolveVars(fallback.trim(), vars, level + 1);
    return whole;
  });
}

// CSS color keywords this reader knows, as "name r,g,b" (a fourth number is the alpha).
const NAMED = Object.fromEntries(
  `black 0,0,0
white 255,255,255
red 255,0,0
green 0,128,0
blue 0,0,255
gray 128,128,128
grey 128,128,128
silver 192,192,192
yellow 255,255,0
orange 255,165,0
purple 128,0,128
pink 255,192,203
brown 165,42,42
navy 0,0,128
teal 0,128,128
lime 0,255,0
cyan 0,255,255
aqua 0,255,255
maroon 128,0,0
olive 128,128,0
gold 255,215,0
crimson 220,20,60
indigo 75,0,130
violet 238,130,238
transparent 0,0,0,0
whitesmoke 245,245,245
ghostwhite 248,248,255
darkslategray 47,79,79
dimgray 105,105,105
lightgray 211,211,211
lightgrey 211,211,211
beige 245,245,220
ivory 255,255,240
khaki 240,230,140
salmon 250,128,114
tomato 255,99,71
coral 255,127,80
turquoise 64,224,208
skyblue 135,206,235
steelblue 70,130,180
midnightblue 25,25,112
seagreen 46,139,87
forestgreen 34,139,34
darkgreen 0,100,0`
    .split('\n')
    .map((line) => line.split(' ')),
);
const NOT_A_COLOR = new Set(['inherit', 'currentcolor', 'initial', 'unset']);

const rgbaText = (r, g, b, a) => `rgba(${r},${g},${b},${a})`;
const alphaOf = (written) => {
  if (written == null) return 1;
  return written.endsWith('%') ? parseFloat(written) / 100 : parseFloat(written);
};

function hexColor(digits) {
  const full = digits.length <= 4 ? [...digits].map((c) => c + c).join('') : digits;
  if (full.length !== 6 && full.length !== 8) return null;
  const byte = (at) => parseInt(full.slice(at, at + 2), 16);
  const alpha = full.length === 8 ? +(byte(6) / 255).toFixed(3) : 1;
  return rgbaText(byte(0), byte(2), byte(4), alpha);
}

function rgbColor(list) {
  const parts = list
    .split(/[\s,/]+/)
    .filter(Boolean)
    .map((x) => x.trim());
  if (parts.length < 3) return null;
  const channel = (x) =>
    x.endsWith('%') ? Math.round(parseFloat(x) * 2.55) : Math.round(parseFloat(x));
  const alpha = alphaOf(parts[3]);
  return rgbaText(
    channel(parts[0]),
    channel(parts[1]),
    channel(parts[2]),
    isNaN(alpha) ? 1 : alpha,
  );
}

function hslColor(list) {
  const [hue, saturation, lightness, alphaWritten] = list.split(/[\s,/]+/).filter(Boolean);
  const h = parseFloat(hue) / 360;
  const s = parseFloat(saturation) / 100;
  const l = parseFloat(lightness) / 100;
  const alpha = alphaOf(alphaWritten);
  const upper = l < 0.5 ? l * (1 + s) : l + s - l * s;
  const lower = 2 * l - upper;
  const channel = (t) => {
    if (t < 0) t += 1;
    if (t > 1) t -= 1;
    if (t < 1 / 6) return lower + (upper - lower) * 6 * t;
    if (t < 1 / 2) return upper;
    if (t < 2 / 3) return lower + (upper - lower) * (2 / 3 - t) * 6;
    return lower;
  };
  const red = Math.round(channel(h + 1 / 3) * 255);
  const green = Math.round(channel(h) * 255);
  const blue = Math.round(channel(h - 1 / 3) * 255);
  return rgbaText(red, green, blue, isNaN(alpha) ? 1 : alpha);
}

/** Normalise any CSS color form this reader knows to rgba(r,g,b,a); null when it is not one. */
function toRgba(v) {
  if (!v) return null;
  const s = String(v).trim().toLowerCase();
  if (NOT_A_COLOR.has(s)) return null;
  if (NAMED[s]) {
    const channels = NAMED[s].split(',');
    return rgbaText(channels[0], channels[1], channels[2], channels[3] != null ? channels[3] : 1);
  }
  const hex = /^#([0-9a-f]{3,8})$/i.exec(s);
  if (hex) return hexColor(hex[1]);
  const rgb = /^rgba?\(([^)]+)\)$/.exec(s);
  if (rgb) return rgbColor(rgb[1]);
  const hsl = /^hsla?\(([^)]+)\)$/.exec(s);
  if (hsl) return hslColor(hsl[1]);
  return null;
}

/** Perceived brightness from 0 to 1, used to pick light or dark text on a colored band. */
function luminance(rgba) {
  const inside = /rgba?\(([^)]+)\)/.exec(String(rgba || ''));
  if (!inside) return null;
  const [r, g, b] = inside[1].split(',').map((x) => parseFloat(x) / 255);
  const linear = (c) => (c <= 0.03928 ? c / 12.92 : Math.pow((c + 0.055) / 1.055, 2.4));
  return 0.2126 * linear(r) + 0.7152 * linear(g) + 0.0722 * linear(b);
}

// Keyword font sizes in px, as browsers resolve them on a 16px base.
const ABS_FS = {
  'xx-small': 9,
  'x-small': 10,
  small: 13,
  medium: 16,
  large: 18,
  'x-large': 24,
  'xx-large': 32,
  smaller: 13,
  larger: 19,
};

/** Value of a simple calc() expression (+ - * / and parentheses), or null when it cannot be done. */
function evalCalc(expr, parentFs, pct100) {
  const tokens = String(expr).match(/(\d*\.?\d+(?:px|pt|rem|em|%|vw|vh)?|[()+\-*/])/g);
  if (!tokens) return null;
  let at = 0;
  const next = () => tokens[at];
  // Left-associative chain of `operand (op operand)*`; any missing operand makes the whole null.
  const chain = (operand, operators, combine) => () => {
    let total = operand();
    while (operators.includes(next())) {
      const op = tokens[at++];
      const right = operand();
      if (total == null || right == null) return null;
      total = combine(op, total, right);
    }
    return total;
  };
  const product = chain(
    () => factor(),
    ['*', '/'],
    (op, a, b) => {
      if (op === '*') return a * b;
      return b ? a / b : null;
    },
  );
  const sum = chain(product, ['+', '-'], (op, a, b) => (op === '+' ? a + b : a - b));
  function factor() {
    if (next() === '(') {
      at++;
      const inner = sum();
      if (next() === ')') at++;
      return inner;
    }
    if (next() === '-') {
      at++;
      const negated = factor();
      return negated == null ? null : -negated;
    }
    return toPx(tokens[at++], parentFs, pct100);
  }
  const result = sum();
  return Number.isFinite(result) ? result : null;
}

// px per unit; em follows the parent's font size, % the given 100% reference.
const UNIT_PX = {
  px: (n) => n,
  pt: (n) => (n * 4) / 3,
  rem: (n) => n * 16,
  em: (n, parentFs) => n * (parentFs || 16),
  '%': (n, parentFs, pct100) => {
    if (pct100 != null) return (n * pct100) / 100;
    return parentFs != null ? (n * parentFs) / 100 : null;
  },
  vw: (n) => n * 9.6, // the desktop canvas is 960 wide
  vh: (n) => n * 8, // an estimated 800px tall viewport
};

// clamp(), min(), max() and calc(). Real pages size text this way (font-size:clamp(28px,4vw,42px));
// giving up here loses the size and falls back to the default, so headings come out wrong.
function functionPx(name, inner, parentFs, pct100) {
  if (name === 'calc') return evalCalc(inner, parentFs, pct100);
  const args = splitTop(inner, ',').map((arg) => {
    if (!/^calc\(/i.test(arg)) return toPx(arg, parentFs, pct100);
    return evalCalc(arg.replace(/^calc\(|\)$/gi, ''), parentFs, pct100);
  });
  if (args.some((x) => x == null)) return null;
  if (name === 'min') return Math.min(...args);
  if (name === 'max') return Math.max(...args);
  const [lowest, preferred, highest] = args;
  return Math.min(Math.max(preferred, lowest), highest);
}

/** A CSS length in px. `parentFs` is the base for em, rem is 16. */
function toPx(v, parentFs, pct100) {
  if (v == null) return null;
  const s = String(v).trim().toLowerCase();
  if (ABS_FS[s] != null) return ABS_FS[s];
  const call = /^(clamp|min|max|calc)\((.*)\)$/is.exec(s);
  if (call) return functionPx(call[1], call[2], parentFs, pct100);
  const length = /^(-?[\d.]+)(px|pt|rem|em|%|vw|vh)?$/.exec(s);
  if (!length) return null;
  return UNIT_PX[length[2] || 'px'](parseFloat(length[1]), parentFs, pct100);
}

const byCascade = (a, b) => a.spec - b.spec || a.order - b.order;
const BOLD_TAGS = /^(h1|h2|h3|h4|h5|h6|b|strong|th)$/;
const ITALIC_TAGS = /^(i|em|blockquote)$/;
// Browser default sizes of headings, used when nothing in the page sets one.
const HEADING_PX = { h1: 32, h2: 24, h3: 18.72, h4: 16, h5: 13.28, h6: 10.72 };
const BROWSER_ROOT = { __fs: 16, color: 'rgb(0,0,0)', 'text-align': 'left' };

// Merge the declarations of every matching rule, lowest specificity first, then source order.
function cascadeInto(target, list, node) {
  const hits = list.filter((r) => matchSelector(node, r.sel)).sort(byCascade);
  for (const r of hits) Object.assign(target, r.decls);
  return hits.length;
}

// Old presentational attributes (width/height/align/bgcolor) still turn up in real HTML.
function presentationalAttrs(attrs, own) {
  const pxIfBare = (value) => (/^\d+$/.test(value) ? value + 'px' : value);
  if (attrs.width && !own.width) own.width = pxIfBare(attrs.width);
  if (attrs.height && !own.height) own.height = pxIfBare(attrs.height);
  if (attrs.align && !own['text-align']) own['text-align'] = attrs.align;
  if (attrs.bgcolor && !own['background-color']) own['background-color'] = attrs.bgcolor;
}

/**
 * Give every element `css` (desktop) and, when a mobile @media overrides anything, `cssM` with
 * just those declarations. Cascade order: matching rules (by specificity, then source order), then
 * the style= attribute, then inheritance.
 */
function computeStyles(root, rules) {
  const desktop = rules.filter((r) => r.bps.includes('desktop'));
  const mobileOnly = rules.filter((r) => r.bps.includes('mobile') && !r.bps.includes('desktop'));
  const visit = (node, parentCss) => {
    if (node.tag === '#text' || node.tag === '#root') {
      for (const child of node.children || []) visit(child, parentCss);
      return;
    }
    const own = {};
    cascadeInto(own, desktop, node);
    if (node.attrs.style) Object.assign(own, parseDecls(node.attrs.style));
    presentationalAttrs(node.attrs, own);

    const css = {};
    for (const name of INHERITED) if (parentCss[name] != null) css[name] = parentCss[name];
    const vars = Object.assign({}, parentCss.__vars);
    for (const name of Object.keys(own)) if (name.startsWith('--')) vars[name] = own[name];
    if (BOLD_TAGS.test(node.tag) && own['font-weight'] == null) css['font-weight'] = '700';
    if (ITALIC_TAGS.test(node.tag) && own['font-style'] == null) css['font-style'] = 'italic';
    Object.assign(css, own);
    for (const name of Object.keys(css)) {
      if (!name.startsWith('--')) css[name] = resolveVars(css[name], vars, 0);
    }
    css.__vars = vars;

    const inheritedPx = parentCss.__fs || 16;
    css.__fs = toPx(css['font-size'], inheritedPx, inheritedPx);
    if (css.__fs == null) {
      const defaults = { ...HEADING_PX, small: inheritedPx * 0.8 };
      const unset = own['font-size'] == null && parentCss['font-size'] == null;
      css.__fs = defaults[node.tag] != null && unset ? defaults[node.tag] : inheritedPx;
    }
    node.css = css;

    const mobile = {};
    if (cascadeInto(mobile, mobileOnly, node)) node.cssM = mobile;
    for (const child of node.children || []) visit(child, css);
  };
  visit(root, { ...BROWSER_ROOT });
  return root;
}

/* ------------------------------------- 5. Tree helpers ------------------------------------- */

const els = (n) => (n.children || []).filter((c) => c.tag !== '#text');

const SILENT_TAGS = new Set(['script', 'style', 'noscript']);
function textOf(node) {
  if (node.tag === '#text') return decodeEntities(node.text);
  if (node.tag === 'br') return '\n';
  if (SILENT_TAGS.has(node.tag)) return '';
  return (node.children || []).map(textOf).join('');
}
const trimText = (n) => textOf(n).replace(/\s+/g, ' ').trim();

const ENT = {
  amp: '&',
  lt: '<',
  gt: '>',
  quot: '"',
  apos: "'",
  nbsp: ' ',
  mdash: '-',
  ndash: '-',
  hellip: '…',
  rsquo: '’',
  lsquo: '‘',
  rdquo: '”',
  ldquo: '“',
  times: '×',
  check: '✓',
  bull: '•',
  middot: '·',
  copy: '©',
  reg: '®',
  trade: '™',
  deg: '°',
  laquo: '«',
  raquo: '»',
};
function decodeEntities(s) {
  const text = String(s == null ? '' : s);
  return text.replace(/&(#x?[0-9a-f]+|[a-z]+);/gi, (whole, body) => {
    if (body[0] !== '#') {
      const named = ENT[body.toLowerCase()];
      return named != null ? named : whole;
    }
    const hex = body[1] === 'x' || body[1] === 'X';
    const code = hex ? parseInt(body.slice(2), 16) : parseInt(body.slice(1), 10);
    return Number.isFinite(code) ? String.fromCodePoint(code) : whole;
  });
}

module.exports = {
  parseHTML,
  parseCSS,
  computeStyles,
  matchSelector,
  matchCompound,
  specificity,
  toRgba,
  toPx,
  evalCalc,
  resolveVars,
  mediaMatch,
  luminance,
  textOf,
  trimText,
  els,
  decodeEntities,
  parseDecls,
  classesOf,
  splitTop,
  REF_W,
  VOID,
  RAW,
};
