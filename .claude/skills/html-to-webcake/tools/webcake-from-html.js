#!/usr/bin/env node
/*
 * webcake-from-html.js: turns an HTML page into the spec.json that webcake-build.js consumes.
 *
 *   node webcake-from-html.js trang.html spec.json [--name "Ten trang"] [--quiet]
 *
 * Why it exists: the skill used to have the agent read the HTML and type the spec by hand, so every
 * colour, font size and block order passed through the model's memory and drifted. Webcake's own
 * docs say a rebuild by eye lands around 60% similar. This tool reads the real CSS cascade (through
 * webcake-html.js) and copies the actual colours, sizes, alignment, images and order instead.
 *
 * What it does not do: reproduce pixels. Webcake places everything on an absolute canvas stacked
 * top to bottom, so the layout is rebuilt as vertical sections and multi-column rows. Colours, text,
 * images, content and order carry over unchanged.
 */
'use strict';
const fs = require('fs');
const H = require('./webcake-html.js');
// Text widths come from the same character table the page builder uses.
const { lineW } = require('./webcake-build.js');
const {
  parseHTML,
  parseCSS,
  computeStyles,
  toRgba,
  toPx,
  luminance,
  trimText,
  els,
  decodeEntities,
} = H;

// The builder's desktop canvas is 960px with 40px padding on each side.
const CONTENT_WIDTH = 880;

// Tags that start their own block in the flow.
const BLOCK_TAGS = new Set(
  (
    'address article aside blockquote div dl fieldset figcaption figure footer form ' +
    'h1 h2 h3 h4 h5 h6 header hr li main nav ol p pre section table tbody td tfoot th thead tr ul dt dd'
  ).split(' '),
);
// Tags that never carry visible page content.
const IGNORED_TAGS = new Set('script style noscript head link meta title template base'.split(' '));

// Warnings for the person running the tool, each one reported once per conversion.
const notes = [];
function note(message) {
  if (notes.indexOf(message) < 0) notes.push(message);
}

/* ---------------------------------------------------------------- reading computed style */

function lengthOf(value, css, percentBase) {
  return toPx(value, css && css.__fs, percentBase);
}

function numberOrNull(value) {
  const parsed = parseFloat(value);
  return Number.isFinite(parsed) ? parsed : null;
}

function isClearValue(value) {
  return !value || /^(none|transparent|initial|inherit|unset)$/i.test(String(value).trim());
}

function isPaintedImage(value) {
  return /gradient|url\(/i.test(value);
}

/** The element's background as a CSS string Webcake accepts, or null when it is see-through. */
function backgroundOf(css) {
  if (!css) return null;
  const color = css['background-color'];
  const image = isClearValue(css['background-image'])
    ? null
    : String(css['background-image']).trim();
  if (image && isPaintedImage(image)) {
    // An image or gradient keeps a solid colour under it, unless that colour is fully transparent.
    const under = toRgba(color);
    if (under && !/,0\)$/.test(under)) return `${image}, ${under}`;
    return image;
  }
  const shorthand = isClearValue(css.background) ? null : String(css.background).trim();
  if (shorthand && isPaintedImage(shorthand)) return shorthand;
  let solid = toRgba(color);
  if (!solid && shorthand) solid = toRgba(shorthand.split(/\s+/)[0]);
  if (!solid || /,\s*0\)$/.test(solid)) return null;
  return solid;
}

const ALIGNMENTS = new Map([
  ['left', 'left'],
  ['center', 'center'],
  ['right', 'right'],
  ['start', 'left'],
  ['end', 'right'],
]);

function textAlignOf(css) {
  const declared = String((css && css['text-align']) || '').toLowerCase();
  return ALIGNMENTS.get(declared) || null;
}

function isBold(css) {
  const weight = String((css && css['font-weight']) || '').toLowerCase();
  if (weight === 'bold' || weight === 'bolder') return true;
  const numeric = parseInt(weight, 10);
  return Number.isFinite(numeric) && numeric >= 600;
}

function isHidden(css) {
  if (!css) return false;
  if (/^none$/i.test(css.display || '')) return true;
  if (/^hidden$/i.test(css.visibility || '')) return true;
  return css.opacity != null && parseFloat(css.opacity) === 0;
}

// Which value of a 1, 2, 3 or 4 value `padding` shorthand applies to each side.
const PADDING_SLOT = {
  1: { top: 0, right: 0, bottom: 0, left: 0 },
  2: { top: 0, right: 1, bottom: 0, left: 1 },
  3: { top: 0, right: 1, bottom: 2, left: 1 },
  4: { top: 0, right: 1, bottom: 2, left: 3 },
};

function paddingOf(css, side) {
  if (!css) return null;
  const longhand = css['padding-' + side];
  if (longhand != null) return lengthOf(longhand, css);
  if (!css.padding) return null;
  const values = String(css.padding).trim().split(/\s+/);
  const slots = PADDING_SLOT[Math.min(values.length, 4)];
  return lengthOf(values[slots[side]], css);
}

function borderColorOf(css) {
  return toRgba(css['border-color'] || (css.border ? String(css.border).split(/\s+/).pop() : null));
}

function roundSize(value) {
  return Math.round(value * 10) / 10;
}

/* ---------------------------------------------------------------- what kind of block is this */

function containsBlock(node) {
  return els(node).some(
    (child) =>
      BLOCK_TAGS.has(child.tag) ||
      child.tag === 'img' ||
      child.tag === 'form' ||
      child.tag === 'table' ||
      containsBlock(child),
  );
}

function containsImage(node) {
  return node.tag === 'img' || els(node).some(containsImage);
}

function visibleChildren(node) {
  return els(node).filter((child) => !IGNORED_TAGS.has(child.tag) && !isHidden(child.css));
}

function contentChildren(node) {
  return visibleChildren(node).filter((child) => trimText(child) || containsImage(child));
}

function looksLikeButton(node) {
  if (node.tag === 'button') return true;
  if (node.tag === 'input') return /^(submit|button)$/i.test(node.attrs.type || '');
  if (node.tag !== 'a' && node.tag !== 'div' && node.tag !== 'span') return false;
  if (trimText(node).length > 90 || containsBlock(node)) return false;
  // A wrapper holding buttons (<div class="cta-row"> with two <a class="btn">) is not itself a
  // button. "cta-row" used to match \bcta\b and the two buttons merged into one.
  if (els(node).some((child) => child.tag === 'a' || child.tag === 'button')) return false;
  const hints = H.classesOf(node).join(' ').toLowerCase() + ' ' + String(node.attrs.role || '');
  if (/\b(btn|button|cta|dang-ky|order|buy|mua)\b/.test(hints)) return true;
  const css = node.css || {};
  if (!backgroundOf(css)) return false;
  const padded = (paddingOf(css, 'top') || 0) >= 6 || (paddingOf(css, 'left') || 0) >= 12;
  return padded || css['border-radius'] != null;
}

function looksLikeCard(node) {
  if (!BLOCK_TAGS.has(node.tag) && node.tag !== 'li') return false;
  const css = node.css || {};
  const framed =
    css.border != null ||
    css['border-width'] != null ||
    css['border-left'] != null ||
    css['box-shadow'] != null;
  if (!backgroundOf(css) && !framed) return false;
  const radius = lengthOf(css['border-radius'], css) || 0;
  const padding = Math.max(paddingOf(css, 'top') || 0, paddingOf(css, 'left') || 0);
  if (radius < 4 && padding < 10) return false;
  return trimText(node).length > 0;
}

function looksLikeRow(node) {
  const css = node.css || {};
  const children = contentChildren(node);
  if (children.length < 2) return false;
  if (/flex|grid|inline-flex/.test(String(css.display || '').toLowerCase())) {
    return !/column/.test(String(css['flex-direction'] || ''));
  }
  const classes = H.classesOf(node).join(' ').toLowerCase();
  if (children.length > 4) return false;
  if (/\b(row|cols?|columns|grid|flex)\b/.test(classes)) return true;
  // Otherwise a row is a few children that all set their width in percent.
  return children.every((child) => /%$/.test(String((child.css || {}).width || '')));
}

/**
 * Reads `grid-template-columns` into one weight per column (they add up to 1 when the row is full).
 * This is what tells a real page how many columns a row has (repeat(4,1fr), "300px 1fr",
 * auto-fit...). Ignoring it would put eight cards of a four-column grid into one row of eight
 * columns, each 30px wide.
 */
function gridWeights(css, width, gap) {
  const declared = css && css['grid-template-columns'];
  if (!declared) return null;
  const expanded = String(declared).replace(
    /repeat\(\s*(\d+)\s*,\s*([^()]*(?:\([^()]*\)[^()]*)*)\)/gi,
    (whole, times, track) => new Array(Math.min(12, +times)).fill(track.trim()).join(' '),
  );
  if (/auto-fit|auto-fill/i.test(expanded)) {
    const minimum = /minmax\(\s*([\d.]+)px/i.exec(expanded);
    const minWidth = minimum ? parseFloat(minimum[1]) : 260;
    const count = Math.max(1, Math.floor((width + gap) / (minWidth + gap)));
    return new Array(count).fill(1 / count);
  }
  const tracks = H.splitTop(expanded, ' ').filter((track) => track && track !== 'none');
  if (tracks.length === 0 || tracks.length > 12) return null;
  const sized = tracks.map((track) => {
    if (/fr$/i.test(track)) return { fr: parseFloat(track) || 1 };
    const fixed = toPx(track, css.__fs, width);
    return fixed != null ? { px: fixed } : { fr: 1 };
  });
  const gaps = gap * (sized.length - 1);
  let fixedTotal = 0;
  let fractionTotal = 0;
  for (const track of sized) {
    fixedTotal += track.px || 0;
    fractionTotal += track.fr || 0;
  }
  const leftover = Math.max(0, width - fixedTotal - gaps);
  const usable = width - gaps || 1;
  return sized.map((track) => {
    if (track.px != null) return track.px / usable;
    return (fractionTotal ? (leftover * track.fr) / fractionTotal : 0) / usable;
  });
}

/* ---------------------------------------------------------------- inline HTML with formatting */

function escapeText(text) {
  return String(text).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
}

function isTransparent(color) {
  return /,\s*0\)$/.test(color);
}

// The inline styles a child needs on top of what its block already gives it.
function inlineStyles(child, css, blockCss) {
  const styles = [];
  const color = toRgba(css.color);
  // A see-through colour with no gradient to paint it would make the words vanish: keep the block's.
  if (color && color !== toRgba(blockCss.color) && !isTransparent(color)) {
    styles.push('color:' + color);
  }
  if (isBold(css) && !isBold(blockCss)) styles.push('font-weight:700');
  if (/italic/i.test(css['font-style'] || '') && !/italic/i.test(blockCss['font-style'] || '')) {
    styles.push('font-style:italic');
  }
  const decoration = css['text-decoration'] || '';
  if (/line-through/i.test(decoration) || ['s', 'del', 'strike'].indexOf(child.tag) >= 0) {
    styles.push('text-decoration:line-through');
  }
  if (/underline/i.test(decoration) || child.tag === 'u') styles.push('text-decoration:underline');
  const background = backgroundOf(css);
  const clippedToText = /text/i.test(
    String(css['background-clip'] || css['-webkit-background-clip'] || ''),
  );
  const unfilled = /transparent|rgba\(0,\s*0,\s*0,\s*0\)/i.test(
    String(css['-webkit-text-fill-color'] || css.color || ''),
  );
  if (background && clippedToText && unfilled) {
    // Gradient-filled words. This HTML lives in specials.text, where -webkit-background-clip works
    // (unlike the text block's own styles.background). Skipping it made half a headline disappear:
    // color:transparent with no gradient left to paint it.
    return [
      'background:' + background,
      '-webkit-background-clip:text',
      'background-clip:text',
      '-webkit-text-fill-color:transparent',
    ].concat(sizeAndCase(css, blockCss));
  }
  if (background && !isPaintedImage(background)) styles.push('background:' + background);
  return styles.concat(sizeAndCase(css, blockCss));
}

function sizeAndCase(css, blockCss) {
  const styles = [];
  const size = css.__fs;
  const blockSize = blockCss.__fs;
  if (size && blockSize && Math.abs(size - blockSize) > 0.6) {
    styles.push('font-size:' + Math.round(size) + 'px');
  }
  if (/uppercase|lowercase|capitalize/i.test(css['text-transform'] || '')) {
    styles.push('text-transform:' + css['text-transform']);
  }
  return styles;
}

/** Turns a node's inline content into the label HTML Webcake takes (span/b/i/u/a/br). */
function inlineHtml(node, blockCss) {
  let html = '';
  for (const child of node.children || []) {
    if (child.tag === '#text') {
      html += escapeText(decodeEntities(child.text).replace(/\s+/g, ' '));
      continue;
    }
    if (IGNORED_TAGS.has(child.tag) || isHidden(child.css)) continue;
    if (child.tag === 'br') {
      html += '<br>';
      continue;
    }
    const inner = inlineHtml(child, blockCss);
    if (!inner.trim() && child.tag !== 'img') continue;
    const styles = inlineStyles(child, child.css || {}, blockCss);
    if (child.tag === 'a' && child.attrs.href) {
      const href = String(child.attrs.href).replace(/'/g, '%27');
      html += `<a href='${href}' style='${styles.join(';')}'>${inner}</a>`;
    } else if (styles.length) {
      html += `<span style='${styles.join(';')};'>${inner}</span>`;
    } else {
      html += inner;
    }
  }
  return html.replace(/\s{2,}/g, ' ');
}

/* ---------------------------------------------------------------- one element per block */

function isKeyword(value, word) {
  return new RegExp('^' + word + '$', 'i').test(value);
}

/** Line height, letter spacing and case of the source: what decides most whether it looks alike. */
function copyTypography(item, css) {
  const size = css.__fs || 16;
  const lineHeight = css['line-height'];
  if (lineHeight != null && !isKeyword(lineHeight, 'normal')) {
    let ratio = null;
    if (/^[\d.]+$/.test(String(lineHeight).trim())) {
      // A bare number is already a multiple of the font size.
      ratio = parseFloat(lineHeight);
    } else {
      const pixels = toPx(lineHeight, size, size);
      if (pixels) ratio = pixels / size;
    }
    if (ratio && ratio > 0.6 && ratio < 3 && Math.abs(ratio - 1.5) > 0.02) {
      item.lineHeight = Math.round(ratio * 100) / 100;
    }
  }
  const spacing = css['letter-spacing'];
  if (spacing != null && !isKeyword(spacing, 'normal')) {
    const pixels = toPx(spacing, size, size);
    if (pixels && Math.abs(pixels) >= 0.2) item.letterSpacing = Math.round(pixels * 100) / 100;
  }
  return item;
}

/** Applies text-transform to the words themselves: the builder measures height on the real string. */
function applyCase(html, css) {
  const mode = String((css && css['text-transform']) || '').toLowerCase();
  let change;
  if (mode === 'uppercase') change = (text) => text.toUpperCase();
  else if (mode === 'lowercase') change = (text) => text.toLowerCase();
  else return html;
  return html
    .replace(/>([^<]+)</g, (whole, text) => '>' + change(text) + '<')
    .replace(/^([^<]+)/, change)
    .replace(/([^>]+)$/, change);
}

function headingTag(tag) {
  if (tag === 'h1' || tag === 'h2') return tag;
  return /^h[3-6]$/.test(tag) ? 'h3' : 'h2';
}

function textElement(node, kind) {
  const css = node.css || {};
  const raw = inlineHtml(node, css).trim();
  if (!raw) return null;
  const html = applyCase(raw, css);
  const item = { kind };
  if (kind === 'heading') {
    item.text = html;
    item.tag = headingTag(node.tag);
  } else {
    item.html = html;
  }
  item.size = roundSize(css.__fs || 16);
  const color = toRgba(css.color);
  if (color) item.color = color;
  const align = textAlignOf(css);
  if (align) item.align = align;
  if (kind === 'text' && isBold(css)) item.bold = true;
  const maxWidth = lengthOf(css['max-width'], css);
  if (maxWidth) item.maxWidth = Math.min(Math.round(maxWidth), CONTENT_WIDTH);
  const phoneSize = node.cssM && node.cssM['font-size'];
  const phonePixels = phoneSize ? toPx(phoneSize, css.__fs, css.__fs) : null;
  if (phonePixels) item.sizeMobile = roundSize(phonePixels);
  return copyTypography(item, css);
}

function aspectRatioOf(node, css, width) {
  const height = numberOrNull(node.attrs.height) || lengthOf(css.height, css, null);
  if (width && height) return width / height;
  if (!css['aspect-ratio']) return null;
  const pair = /([\d.]+)\s*\/\s*([\d.]+)/.exec(css['aspect-ratio']);
  return pair ? parseFloat(pair[1]) / parseFloat(pair[2]) : null;
}

function imageElement(node, width) {
  const src = node.attrs.src || node.attrs['data-src'] || '';
  if (!src) {
    note('Mot the <img> khong co src - da bo qua.');
    return null;
  }
  if (/^data:/i.test(src)) {
    note('Co anh nhung dang data: URI - Webcake can URL cong khai, hay upload anh roi thay src.');
  } else if (!/^https?:\/\//i.test(src)) {
    note(
      `Anh duong dan cuc bo "${src.slice(0, 60)}" - upload len host roi thay src, khong thi anh se trong.`,
    );
  }
  const css = node.css || {};
  const ownWidth = numberOrNull(node.attrs.width) || lengthOf(css.width, css, width);
  let ratio = aspectRatioOf(node, css, ownWidth);
  if (!ratio) {
    ratio = 1.6;
    note(
      'Mot vai anh khong khai kich thuoc - dang tam ty le 1.6, xem preview roi chinh "ratio" trong spec.',
    );
  }
  const item = { kind: 'image', src, ratio: Math.round(ratio * 1000) / 1000 };
  let share = 1;
  if (/%$/.test(String(css.width || ''))) share = parseFloat(css.width) / 100;
  else if (ownWidth) share = Math.min(1, ownWidth / width);
  if (share < 0.995) item.width = Math.round(share * 1000) / 1000;
  const radius = lengthOf(css['border-radius'], css);
  if (radius) item.radius = Math.round(radius);
  if (css['box-shadow']) item.boxShadow = css['box-shadow'];
  return item;
}

function buttonElement(node, width) {
  const css = node.css || {};
  const words = node.tag === 'input' ? node.attrs.value || 'GỬI' : trimText(node);
  const label = applyCase(words, css);
  const item = { kind: 'button', text: label || 'BẤM VÀO ĐÂY' };
  const href = node.attrs.href;
  if (href && href.charAt(0) === '#') item.scrollTo = href.slice(1);
  else if (href && href !== '#') item.href = href;
  const background = backgroundOf(css);
  if (background) item.bg = background;
  const color = toRgba(css.color);
  if (color) item.color = color;
  const radius = lengthOf(css['border-radius'], css);
  if (radius != null) {
    item.radius = /%$/.test(String(css['border-radius'])) ? 99 : Math.round(radius);
  }
  if (css.__fs) item.size = Math.round(css.__fs);
  if (css['box-shadow']) item.boxShadow = css['box-shadow'];
  const ownWidth = lengthOf(css.width, css, width);
  if (ownWidth && ownWidth < width * 0.98) {
    item.width = Math.round((ownWidth / width) * 100) / 100;
  } else if (!/block|flex|grid/i.test(css.display || '')) {
    // An inline button hugs its words. Measure them with the builder's own width table and add the
    // source's side padding, so the button comes out its real size rather than a guessed 62%.
    const sidePadding = (paddingOf(css, 'left') || 0) + (paddingOf(css, 'right') || 0) || 64;
    const needed = lineW(String(label || ''), item.size || 16, true) + sidePadding;
    item.width = Math.max(0.22, Math.min(1, Math.round((needed / width) * 100) / 100));
  }
  const border =
    lengthOf(css['border-width'], css) || (css.border ? numberOrNull(css.border) : null);
  if (border) {
    item.borderWidth = Math.round(border);
    const borderColor = toRgba(
      css['border-color'] ||
        String(css.border || '')
          .split(/\s+/)
          .pop(),
    );
    if (borderColor) item.borderColor = borderColor;
  }
  return item;
}

/** A pill or small label: it has a background and rounded corners but cannot be clicked. */
function badgeElement(node) {
  const css = node.css || {};
  const words = inlineHtml(node, css).trim() || trimText(node);
  const item = { kind: 'badge', text: applyCase(words, css) };
  const background = backgroundOf(css);
  if (background) item.bg = background;
  const color = toRgba(css.color);
  if (color) item.color = color;
  const borderColor = borderColorOf(css);
  if (borderColor) item.borderColor = borderColor;
  else item.borderWidth = 0;
  if (css.__fs) item.size = roundSize(css.__fs);
  const align = textAlignOf(css);
  if (align) item.align = align;
  const left = paddingOf(css, 'left');
  if (left != null) item.padX = Math.round(left);
  const top = paddingOf(css, 'top');
  if (top != null) item.padY = Math.round(top);
  return item;
}

// Known form fields: a match on name, id or placeholder maps to Webcake's field name and type.
const KNOWN_FIELDS = [
  {
    pattern: /(full[_-]?name|ho[_-]?ten|hoten|^name$|your[_-]?name|fullname)/i,
    name: 'full_name',
    type: 'text',
  },
  { pattern: /(phone|tel|sdt|so[_-]?dien[_-]?thoai|mobile)/i, name: 'phone_number', type: 'phone' },
  { pattern: /(e?[_-]?mail)/i, name: 'email', type: 'email' },
  { pattern: /(address|dia[_-]?chi)/i, name: 'address', type: 'text' },
  { pattern: /(quantity|so[_-]?luong|qty)/i, name: 'quantity', type: 'number' },
];

function formField(input, position) {
  const inputType = String(input.attrs.type || 'text').toLowerCase();
  const hint = [input.attrs.name, input.attrs.id, input.attrs.placeholder]
    .filter(Boolean)
    .join(' ');
  const known = KNOWN_FIELDS.find((field) => field.pattern.test(hint));
  let name;
  let type = inputType === 'tel' ? 'phone' : inputType;
  if (known) {
    name = known.name;
    if (inputType === 'text') type = known.type;
  } else {
    name = String(input.attrs.name || input.attrs.id || 'field_' + position).replace(/[^\w]/g, '_');
  }
  return {
    name,
    placeholder: input.attrs.placeholder || input.attrs['aria-label'] || name,
    type,
    required: input.attrs.required !== undefined,
  };
}

function formElement(node) {
  const fields = [];
  // The last submit control found wins for each property it sets.
  const submit = { text: null, bg: null, color: null };
  const takeSubmit = (control, text) => {
    submit.text = text || submit.text;
    submit.bg = backgroundOf(control.css) || submit.bg;
    submit.color = toRgba((control.css || {}).color) || submit.color;
  };
  const visit = (parent) => {
    for (const child of els(parent)) {
      if (IGNORED_TAGS.has(child.tag)) continue;
      if (child.tag === 'button') {
        takeSubmit(child, trimText(child));
      } else if (child.tag === 'input' || child.tag === 'textarea' || child.tag === 'select') {
        const inputType = String(child.attrs.type || 'text').toLowerCase();
        if (inputType === 'submit' || inputType === 'button') takeSubmit(child, child.attrs.value);
        else if (inputType !== 'hidden') fields.push(formField(child, fields.length + 1));
      } else {
        visit(child);
      }
    }
  };
  visit(node);
  if (!fields.length) return null;
  const item = { kind: 'form', fields, submitText: submit.text || 'GỬI NGAY' };
  if (submit.bg) item.submitBg = submit.bg;
  if (submit.color) item.submitColor = submit.color;
  const action = node.attrs.action || '';
  if (action && /^https?:/i.test(action)) item.redirect = action;
  return item;
}

function listElement(node) {
  const css = node.css || {};
  const numbered = node.tag === 'ol';
  const lines = [];
  for (const entry of els(node)) {
    if (entry.tag !== 'li') continue;
    const inner = inlineHtml(entry, css).trim();
    if (!inner) continue;
    lines.push((numbered ? lines.length + 1 + '. ' : '• ') + inner);
  }
  if (!lines.length) return null;
  const item = {
    kind: 'text',
    html: lines.join('<br>'),
    size: roundSize(css.__fs || 16),
    align: 'left',
  };
  const color = toRgba(css.color);
  if (color) item.color = color;
  return item;
}

function tableRows(node, found) {
  for (const child of els(node)) {
    if (child.tag === 'tr') found.push(child);
    else tableRows(child, found);
  }
  return found;
}

function priceTableElement(node) {
  const rows = [];
  let total = null;
  for (const row of tableRows(node, [])) {
    const cells = els(row).filter((cell) => cell.tag === 'td' || cell.tag === 'th');
    // Only a two-column table becomes a price table; anything else is handled elsewhere.
    if (cells.length !== 2) return null;
    const label = inlineHtml(cells[0], cells[0].css || {}).trim();
    const price = inlineHtml(cells[1], cells[1].css || {}).trim();
    if (!label && !price) continue;
    const inFooter = row.parent && row.parent.tag === 'tfoot';
    const namedTotal = /\b(total|tong|thanh[- ]?tien)\b/i.test(
      H.classesOf(row).join(' ') + ' ' + label,
    );
    if ((inFooter || namedTotal) && !total) total = { label, price };
    else rows.push({ label, price });
  }
  if (!rows.length) return null;
  const item = { kind: 'priceTable', rows };
  if (total) item.total = total;
  const caption = els(node).find((child) => child.tag === 'caption');
  if (caption) item.title = trimText(caption);
  const background = backgroundOf(node.css);
  if (background) item.bg = background;
  return item;
}

function findDescendant(node, test) {
  for (const child of els(node)) {
    if (test(child)) return child;
    const deeper = findDescendant(child, test);
    if (deeper) return deeper;
  }
  return null;
}

function escapeRegExp(text) {
  return text.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
}

function testimonialElement(node) {
  const css = node.css || {};
  const cite = findDescendant(node, (child) => child.tag === 'cite' || child.tag === 'footer');
  let author = null;
  if (cite) {
    author = trimText(cite);
    cite.__skip = true;
  }
  let quote = inlineHtml(node, css).replace(/\s+/g, ' ').trim();
  if (!quote) return null;
  // The author's name usually closes the quote's text as well: cut it off the end.
  if (author) quote = quote.replace(new RegExp(escapeRegExp(escapeText(author)) + '$'), '').trim();
  const item = { kind: 'testimonial', quote };
  if (author) item.author = author;
  const background = backgroundOf(css);
  if (background) item.bg = background;
  const color = toRgba(css.color);
  if (color) item.textColor = color;
  return item;
}

const EMOJI_HEAD =
  /^((?:\p{Extended_Pictographic}(?:\uFE0F|\uFE0E|\u200D\p{Extended_Pictographic}|[\u{1F3FB}-\u{1F3FF}])*\s*)+)/u;
const EMOJI_ONLY =
  /^(?:\p{Extended_Pictographic}|\uFE0F|\uFE0E|\u200D|[\u{1F3FB}-\u{1F3FF}]|\s)+$/u;

function isHeadingTag(tag) {
  return /^h[1-6]$/.test(tag);
}

function cardElement(node, width) {
  const css = node.css || {};
  const paragraphs = [];
  let title = null;
  let icon = null;
  for (const child of els(node)) {
    if (IGNORED_TAGS.has(child.tag) || isHidden(child.css)) continue;
    // <span class="ico">🧠</span> before the title is the usual way a card shows its icon.
    if (!icon && !title) {
      const words = trimText(child);
      if (words && EMOJI_ONLY.test(words)) {
        icon = words;
        continue;
      }
    }
    if (isHeadingTag(child.tag) && !title) {
      title = inlineHtml(child, child.css || {}).trim();
    } else if (child.tag === 'ul' || child.tag === 'ol') {
      const list = listElement(child);
      if (list) paragraphs.push(list.html);
    } else {
      const words = inlineHtml(child, child.css || {}).trim();
      if (words) paragraphs.push(words);
    }
  }
  if (!title && !paragraphs.length) {
    const words = inlineHtml(node, css).trim();
    if (!words) return null;
    paragraphs.push(words);
  }
  const item = { kind: 'card' };
  if (icon) {
    item.icon = icon;
    item.iconTop = true;
  }
  if (title) {
    // The icon may be emoji leading the title. It must be matched with \p{Extended_Pictographic}:
    // a hand-typed set of ranges once held "0-ᾯ", which swallowed Latin and Vietnamese letters and
    // split "Hoi xong la quen" into icon "Hoi" and title "xong la quen".
    const lead = icon ? null : EMOJI_HEAD.exec(title.replace(/<[^>]+>/g, ''));
    if (lead && lead[1].trim()) {
      item.icon = lead[1].trim();
      item.iconTop = true;
      title = title.replace(lead[1], '').trim();
    }
    item.title = title;
  }
  if (paragraphs.length) item.text = paragraphs.join('<br><br>');
  const background = backgroundOf(css);
  if (background) item.bg = background;
  const radius = lengthOf(css['border-radius'], css);
  if (radius != null) item.radius = Math.round(radius);
  const padding = paddingOf(css, 'top');
  if (padding != null) item.pad = Math.round(padding);
  const borderColor = borderColorOf(css);
  if (borderColor) item.borderColor = borderColor;
  if (css['box-shadow']) item.boxShadow = css['box-shadow'];
  const align = textAlignOf(css);
  if (align) item.align = align;
  if (title) {
    const heading = els(node).find((child) => isHeadingTag(child.tag)) || {};
    const titleColor = toRgba((heading.css || {}).color);
    if (titleColor) item.titleColor = titleColor;
  }
  const textColor = toRgba(css.color);
  if (textColor) item.textColor = textColor;
  // Inside a column the card should not be narrowed any further.
  if (width && width < CONTENT_WIDTH) item.maxWidth = 9999;
  return item;
}

/* ---------------------------------------------------------------- walking one section */

function elementsOf(node, width) {
  const found = [];
  collectElements(node, width, found);
  return found;
}

function stripKind(card) {
  const copy = Object.assign({}, card);
  delete copy.kind;
  return copy;
}

function columnWeights(css, children, width, gap) {
  const fromGrid = gridWeights(css, width, gap);
  if (fromGrid) return fromGrid;
  const percents = children.map((child) => {
    const childCss = child.css || {};
    const declared = String(childCss.width || childCss['flex-basis'] || '');
    return /%$/.test(declared) ? parseFloat(declared) / 100 : null;
  });
  return percents.every((share) => share != null && share > 0) ? percents : null;
}

// Lays a row out the way a CSS grid wraps: as many columns as fit, then the next line below.
// Returns how many elements it produced; zero lets the caller fall back to the children.
function collectRow(node, width, found) {
  const css = node.css || {};
  const children = contentChildren(node);
  const gap = lengthOf(css.gap || css['column-gap'], css) || 22;
  let weights = columnWeights(css, children, width, gap);
  let perLine = weights ? weights.length : children.length;
  // A column may not shrink below 150px. A row of links or short words (a menu) may go much
  // narrower than a row of cards.
  const shortWords = children.every(
    (child) => !containsImage(child) && !looksLikeCard(child) && trimText(child).length <= 24,
  );
  const minColumn = shortWords ? 70 : 150;
  while (perLine > 1 && (width - gap * (perLine - 1)) / perLine < minColumn) perLine--;
  if (!weights || weights.length !== perLine) weights = new Array(perLine).fill(1 / perLine);
  const centered = /center/i.test(String(css['align-items'] || ''));
  let produced = 0;
  for (let start = 0; start < children.length; start += perLine) {
    const line = children.slice(start, start + perLine);
    const shares = weights.slice(0, line.length);
    const widths = line.map((child, i) => Math.max(120, Math.round(width * shares[i])));
    const cards = line.map((child, i) =>
      looksLikeCard(child) ? cardElement(child, widths[i]) : null,
    );
    const evenShares = shares.every((share) => Math.abs(share - shares[0]) < 0.02);
    if (line.length >= 2 && evenShares && cards.every(Boolean)) {
      found.push({ kind: 'cardsRow', gap: Math.round(gap), cards: cards.map(stripKind) });
      produced++;
      continue;
    }
    const columns = [];
    line.forEach((child, i) => {
      const column = {
        w: Math.round(shares[i] * 1000) / 1000,
        items: elementsOf(child, widths[i]),
      };
      if (column.items.length) columns.push(column);
    });
    // A last line with ONE item keeps its column width (a third of a 3-column grid) and sits on the
    // left, exactly as a CSS grid wraps, instead of stretching across the page.
    if (columns.length >= 2 || (columns.length === 1 && perLine > 1)) {
      const row = { kind: 'row', gap: Math.round(gap), cols: columns };
      if (centered) row.valign = 'center';
      found.push(row);
      produced++;
      continue;
    }
    for (const column of columns) {
      for (const item of column.items) {
        found.push(item);
        produced++;
      }
    }
  }
  return produced;
}

function pushIf(found, item) {
  if (item) found.push(item);
  return item;
}

// A list whose every entry (at most four) is a card or holds a picture becomes a row of columns.
function collectList(node, width, found) {
  const entries = els(node).filter((child) => child.tag === 'li');
  const rich = entries.filter((entry) => looksLikeCard(entry) || containsImage(entry));
  if (rich.length && rich.length === entries.length && rich.length <= 4) {
    const columnWidth = Math.round(width / rich.length);
    found.push({
      kind: 'row',
      gap: 18,
      cols: rich.map((entry) => ({ items: elementsOf(entry, columnWidth) })),
    });
    return;
  }
  pushIf(found, listElement(node));
}

function collectElements(node, width, found) {
  if (!node || node.__skip) return;
  if (node.tag === '#text') {
    const words = decodeEntities(node.text).replace(/\s+/g, ' ').trim();
    if (!words) return;
    const parentCss = (node.parent && node.parent.css) || {};
    found.push({ kind: 'text', html: escapeText(words), size: Math.round(parentCss.__fs || 16) });
    return;
  }
  if (IGNORED_TAGS.has(node.tag) || isHidden(node.css)) return;
  const css = node.css || {};
  switch (node.tag) {
    case 'img':
      pushIf(found, imageElement(node, width));
      return;
    case 'hr':
      found.push({
        kind: 'divider',
        color: toRgba(css['border-color'] || css['background-color']) || undefined,
      });
      return;
    case 'form':
      if (!pushIf(found, formElement(node))) note('Mot <form> khong co o nhap nao - da bo qua.');
      return;
    case 'table':
      if (pushIf(found, priceTableElement(node))) return;
      note('Mot <table> khong phai bang 2 cot - da doi thanh chu thuong.');
      break;
    case 'blockquote':
      pushIf(found, testimonialElement(node));
      return;
    case 'ul':
    case 'ol':
      collectList(node, width, found);
      return;
    case 'svg':
    case 'canvas':
      note('Trang co <svg>/<canvas> - Webcake khong nhan truc tiep, hay thay bang anh hoac icon.');
      return;
    case 'iframe':
    case 'video':
      note('Trang co video nhung - them lai bang element video cua Webcake sau khi upload.');
      return;
  }
  if (looksLikeButton(node)) {
    const clickable =
      node.tag === 'button' ||
      node.tag === 'input' ||
      (node.attrs.href && node.attrs.href !== '#') ||
      node.attrs.onclick;
    found.push(clickable ? buttonElement(node, width) : badgeElement(node));
    return;
  }
  if (isHeadingTag(node.tag)) {
    pushIf(found, textElement(node, 'heading'));
    return;
  }
  const isRow = looksLikeRow(node);
  // A block holding only inline tags can still be a row of buttons (<div class="cta-row"> with two
  // <a>). Checking "text only" first used to flatten those two buttons into a linked paragraph.
  const plainText = !containsBlock(node) && !isRow && !visibleChildren(node).some(looksLikeButton);
  if (plainText) {
    if (trimText(node)) pushIf(found, textElement(node, 'text'));
    return;
  }
  if (isRow && collectRow(node, width, found)) return;
  const isCard = looksLikeCard(node);
  const packable =
    !containsImage(node) &&
    !els(node).some(looksLikeButton) &&
    !els(node).some((child) => child.tag === 'form');
  if (isCard && packable && pushIf(found, cardElement(node, width))) return;
  if (isCard) {
    note(
      `Khoi co nen/vien nhung ben trong co anh hoac nut nen khong goi duoc thanh 1 the - nen cua khoi do bi bo. Them lai bang cach tay neu can.`,
    );
  }
  for (const child of node.children || []) collectElements(child, width, found);
}

/* ---------------------------------------------------------------- splitting into sections */

// Goes down through single wrappers until it reaches a level with two or more content blocks.
function sectionNodes(root) {
  let wrapper = root;
  for (let level = 0; level < 6; level++) {
    const blocks = contentChildren(wrapper);
    const onlyBlock = blocks.length === 1 && BLOCK_TAGS.has(blocks[0].tag);
    if (!onlyBlock) return blocks;
    wrapper = blocks[0];
  }
  return els(wrapper);
}

function clampPadding(value) {
  return Math.max(0, Math.min(160, Math.round(value / 4) * 4));
}

function sectionName(node, index) {
  const label = node.attrs.id || H.classesOf(node)[0];
  if (label) {
    const slug = String(label)
      .toLowerCase()
      .replace(/[^a-z0-9-]+/g, '-')
      .slice(0, 28);
    return slug || 'section-' + (index + 1);
  }
  if (node.tag === 'header' || node.tag === 'footer') return node.tag;
  return index === 0 ? 'hero' : 'section-' + (index + 1);
}

function buildSection(node, index) {
  const css = node.css || {};
  // A "section" can itself be the content: a loose HTML snippet (a sales page fragment) has no
  // <section>, so each direct child of the wrapper becomes a band, some of them an <a class=cta>
  // or a card box. Those must go through their own collectElements, or the CTA is flattened into a
  // paragraph and the whole band turns into an orange slab.
  // Band versus card: both are a div with a background and padding. Rounded corners, a border or
  // a shadow make a card; a full-width band has none. Without that line a real page's
  // <section style="background:#111;padding:60px"> read as a card and LOST the band's background,
  // leaving white words on white.
  const framed =
    (lengthOf(css['border-radius'], css) || 0) >= 4 ||
    css.border != null ||
    css['box-shadow'] != null;
  const isContent =
    /^(h[1-6]|p|a|button|img|ul|ol|table|form|blockquote|hr)$/.test(node.tag) ||
    looksLikeButton(node) ||
    (looksLikeCard(node) && framed && node.tag !== 'section');
  const elements = [];
  if (isContent) collectElements(node, CONTENT_WIDTH, elements);
  else for (const child of node.children || []) collectElements(child, CONTENT_WIDTH, elements);
  if (!elements.length) return null;
  const section = { name: sectionName(node, index) };
  // When the block became an element (card, button) that element already carries the background,
  // so the band does not get it a second time.
  const background = isContent ? null : backgroundOf(css);
  if (background) section.background = background;
  const top = paddingOf(css, 'top');
  const bottom = paddingOf(css, 'bottom');
  if (top != null) section.padTop = clampPadding(top);
  if (bottom != null) section.padBottom = clampPadding(bottom);
  section.elements = elements;
  return section;
}

/* ---------------------------------------------------------------- theme guessed from the page */

// Values ordered from most to least frequent (ties keep first-seen order); empty ones are skipped.
function mostCommon(values) {
  const tally = new Map();
  for (const value of values) if (value) tally.set(value, (tally.get(value) || 0) + 1);
  return [...tally.keys()].sort((a, b) => tally.get(b) - tally.get(a))[0];
}

// Nested lists that hold elements. `items` appears twice on purpose: elements inside items have
// always been counted twice, which weights them in the colour vote, and the theme depends on it.
const NESTED_FOR_VOTE = ['items', 'cards', 'cols', 'rows', 'items'];
const NESTED_FOR_PRUNE = ['items', 'cards', 'cols'];

function eachElement(items, nestedKeys, visit) {
  for (const item of items || []) {
    if (!item || typeof item !== 'object') continue;
    visit(item);
    for (const key of nestedKeys) {
      if (Array.isArray(item[key])) eachElement(item[key], nestedKeys, visit);
    }
  }
}

// The colour tokens of the theme and which element field each one is voted from.
const TOKEN_SOURCES = [
  { token: 'ink', group: 'heading', field: 'color', kinds: ['heading'] },
  { token: 'soft', group: 'text', field: 'color', kinds: ['text'] },
  { token: 'cta', group: 'button', field: 'bg', kinds: ['button', 'ctaBlock'] },
  { token: 'cardBg', group: 'card', field: 'bg', kinds: ['card', 'cardsRow'] },
];

// The builder defaults to a DARK look (black cards, yellow headings, light grey text). A light
// source page that sets no colours for its price table, reviews or guarantee would keep those dark
// defaults and they would sink into the light background, so every default switches to light.
function lightDefaults(theme, picked) {
  const surface = picked.cardBg || 'rgba(248,249,251,1)';
  const dark = picked.ink || 'rgba(17,17,17,1)';
  const mid = picked.soft || 'rgba(72,78,92,1)';
  const line = 'rgba(0,0,0,0.10)';
  const accent = picked.cta && !/gradient/i.test(picked.cta) ? picked.cta : dark;
  theme.card = Object.assign(
    { bg: surface, titleColor: dark, textColor: mid, borderColor: line },
    theme.card,
  );
  theme.priceTable = {
    bg: surface,
    borderColor: line,
    lineColor: line,
    labelColor: mid,
    priceColor: dark,
    titleColor: accent,
    totalColor: accent,
    strikeColor: mid,
    todayColor: dark,
  };
  theme.testimonial = {
    bg: surface,
    borderColor: line,
    textColor: dark,
    starColor: accent,
    authorColor: accent,
  };
  theme.guarantee = { bg: surface, borderColor: line, titleColor: dark, textColor: mid };
  theme.badge = { bg: 'rgba(0,0,0,0.05)', color: dark, borderColor: line };
  theme.divider = { color: line };
  theme.progress = { trackColor: 'rgba(0,0,0,0.08)', labelColor: mid };
  theme.window = { bg: surface, borderColor: line };
}

// Fields whose string value is content, never a colour to turn into a token.
const CONTENT_FIELDS = ['text', 'html', 'quote', 'title', 'label', 'price'];

function tokenizeColors(value, tokenOf) {
  if (!value || typeof value !== 'object') return;
  for (const key of Object.keys(value)) {
    // A section's background stays a real colour: it is that band's own choice, and tying it to a
    // text colour token would recolour the whole page when the text colour changes.
    if (key === 'background') continue;
    const field = value[key];
    if (typeof field === 'string' && tokenOf.has(field) && CONTENT_FIELDS.indexOf(key) < 0) {
      value[key] = tokenOf.get(field);
    } else if (field && typeof field === 'object') {
      tokenizeColors(field, tokenOf);
    }
  }
}

function guessTheme(spec, pageBackground) {
  const allElements = spec.sections.flatMap((section) => section.elements);
  const votes = {};
  for (const source of TOKEN_SOURCES) votes[source.token] = [];
  eachElement(allElements, NESTED_FOR_VOTE, (item) => {
    for (const source of TOKEN_SOURCES) {
      if (source.kinds.indexOf(item.kind) >= 0) votes[source.token].push(item[source.field]);
    }
  });
  const picked = {};
  for (const source of TOKEN_SOURCES) picked[source.token] = mostCommon(votes[source.token]);

  const colors = {};
  if (pageBackground) colors.bg0 = pageBackground;
  for (const source of TOKEN_SOURCES) {
    if (picked[source.token]) colors[source.token] = picked[source.token];
  }
  const theme = { colors };
  for (const source of TOKEN_SOURCES) {
    if (picked[source.token]) theme[source.group] = { [source.field]: '$' + source.token };
  }
  const pageLuminance = luminance(pageBackground || '');
  if (pageLuminance != null && pageLuminance > 0.5) lightDefaults(theme, picked);

  // One colour gets ONE token name. When ink and soft were both white the lookup used to overwrite
  // itself and a heading's "$ink" became "$soft", so a later recolour got both wrong.
  const tokenOf = new Map();
  for (const name of Object.keys(colors)) {
    if (!tokenOf.has(colors[name])) tokenOf.set(colors[name], '$' + name);
  }
  for (const name of Object.keys(colors)) {
    if (tokenOf.get(colors[name]) !== '$' + name) delete colors[name];
  }
  for (const source of TOKEN_SOURCES) {
    const group = theme[source.group];
    if (!group) continue;
    for (const field of Object.keys(group)) {
      const reference = group[field];
      const dangling =
        typeof reference === 'string' && reference[0] === '$' && colors[reference.slice(1)] == null;
      if (!dangling) continue;
      const literal = picked[source.token];
      if (literal && tokenOf.has(literal)) group[field] = tokenOf.get(literal);
      else delete group[field];
    }
    if (!Object.keys(group).length) delete theme[source.group];
  }
  // Tokens only go inside elements; see tokenizeColors for why a section background is left alone.
  tokenizeColors(spec.sections, tokenOf);
  // An element that only repeats the theme's default loses that field, so the spec stays short.
  const defaultFields = {
    heading: ['color'],
    text: ['color'],
    button: ['bg'],
    card: ['bg'],
    cardsRow: [],
  };
  eachElement(allElements, NESTED_FOR_PRUNE, (item) => {
    const fields = defaultFields[item.kind];
    const defaults = fields && theme[item.kind];
    if (!defaults) return;
    for (const field of fields) if (item[field] === defaults[field]) delete item[field];
  });
  return theme;
}

/* ---------------------------------------------------------------- the conversion */

function findNode(node, test) {
  if (test(node)) return node;
  for (const child of node.children || []) {
    const hit = findNode(child, test);
    if (hit) return hit;
  }
  return null;
}

// Gathers the page's own <style> text and inline scripts, noting stylesheets it cannot read.
function gatherPageAssets(node, assets) {
  for (const child of node.children || []) {
    if (child.tag === 'style') {
      assets.css += (child.children[0] && child.children[0].text) || '';
    } else if (
      child.tag === 'link' &&
      /stylesheet/i.test(child.attrs.rel || '') &&
      !/fonts\.googleapis/.test(child.attrs.href || '')
    ) {
      note(
        `Trang nap CSS ngoai (${String(child.attrs.href).slice(0, 60)}) - khong doc duoc, mau/co chu tu file do se khong sang.`,
      );
    } else if (child.tag === 'script' && !child.attrs.src) {
      const code = ((child.children[0] && child.children[0].text) || '').trim();
      if (code && !/application\/(ld\+json|json)/i.test(child.attrs.type || '')) {
        assets.scripts.push(code);
      }
    }
    gatherPageAssets(child, assets);
  }
  return assets;
}

// The first font family declared on the content, at most six levels down. A loose snippet has no
// <body> and sets its font on an inner wrapper; without this it always reported "Montserrat" and
// the user believed the source font was in use.
function firstFontFamily(node, depth) {
  if (depth > 6 || !node) return null;
  const family = node.css && node.css['font-family'];
  if (family) return family;
  for (const child of els(node)) {
    const deeper = firstFontFamily(child, depth + 1);
    if (deeper) return deeper;
  }
  return null;
}

function convert(html, opts) {
  const options = opts || {};
  notes.length = 0;
  const root = parseHTML(html);
  const assets = gatherPageAssets(root, { css: '', scripts: [] });
  const { rules, atRules } = parseCSS(assets.css);
  computeStyles(root, rules);

  const body = findNode(root, (node) => node.tag === 'body') || root;
  const sections = [];
  sectionNodes(body).forEach((node, index) => {
    const section = buildSection(node, index);
    if (section) sections.push(section);
  });
  if (!sections.length) throw new Error('Khong boc duoc noi dung nao tu HTML nay.');

  const titleNode = findNode(root, (node) => node.tag === 'title');
  const firstHeading = findNode(body, (node) => node.tag === 'h1');
  const description = findNode(
    root,
    (node) =>
      node.tag === 'meta' && /^description$/i.test(node.attrs.name || '') && node.attrs.content,
  );
  const pageTitle = (titleNode && trimText(titleNode)) || (firstHeading && trimText(firstHeading));
  const bodyCss = body.css || {};
  const font = String(bodyCss['font-family'] || firstFontFamily(body, 0) || '')
    .split(',')[0]
    .replace(/['"]/g, '')
    .trim();
  const spec = {
    name: options.name || pageTitle || 'Trang tu HTML',
    title: pageTitle || undefined,
    description: (description && description.attrs.content) || undefined,
    font: font || 'Montserrat',
    sections,
  };
  // A page with no background is drawn WHITE by a browser but see-through by Webcake, so an empty
  // value would leave the page bare: write white out explicitly.
  const pageBackground =
    backgroundOf(bodyCss) ||
    backgroundOf((body.parent && body.parent.css) || null) ||
    'rgba(255,255,255,1)';
  spec.theme = guessTheme(spec, pageBackground);
  for (const section of spec.sections) {
    if (!section.background) section.background = pageBackground;
  }
  if (atRules.length) {
    spec.extraCss = atRules.join('\n');
    note(
      'Da chuyen @keyframes/@font-face sang extraCss. Hieu ung :hover cua trang goc KHONG mang sang duoc tu dong - them lai trong Cai dat > CSS neu can.',
    );
  }
  if (assets.scripts.length) {
    spec.extraScript = assets.scripts.join('\n;\n');
    note(
      'Da chuyen <script> sang extraScript - no CHI chay khi Xem truoc / Xuat ban, khong chay trong trinh sua.',
    );
  }
  if (!/montserrat/i.test(spec.font)) {
    note(
      `Font trang goc la "${spec.font}" - bang do chu cua engine hieu chuan cho Montserrat, hay chay preview de soi lai chieu cao.`,
    );
  }
  for (const key of Object.keys(spec)) if (spec[key] === undefined) delete spec[key];
  return { spec, warns: notes.slice() };
}

module.exports = { convert };

function runCli(argv) {
  const valueAfter = (flag) => {
    const at = argv.indexOf(flag);
    return at >= 0 ? argv[at + 1] : undefined;
  };
  const positional = argv.filter((arg, i) => !arg.startsWith('--') && argv[i - 1] !== '--name');
  const [input, output] = positional;
  if (!input) {
    console.log(
      'Cach dung: node webcake-from-html.js trang.html spec.json [--name "Ten trang"] [--quiet]',
    );
    process.exit(1);
  }
  const result = convert(fs.readFileSync(input, 'utf8'), { name: valueAfter('--name') });
  const target = output || input.replace(/\.html?$/i, '') + '-spec.json';
  fs.writeFileSync(target, JSON.stringify(result.spec, null, 2));
  const topLevel = result.spec.sections.reduce((sum, section) => sum + section.elements.length, 0);
  console.log(
    `OK spec -> ${target} | sections: ${result.spec.sections.length} | khoi cap 1: ${topLevel}`,
  );
  if (!argv.includes('--quiet') && result.warns.length) {
    console.log('CAN LUU Y:');
    for (const warning of result.warns) console.log('  - ' + warning);
  }
}

if (require.main === module) runCli(process.argv.slice(2));
