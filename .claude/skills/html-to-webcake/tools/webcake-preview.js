#!/usr/bin/env node
/*
 * webcake-preview.js - turn a Webcake page_source into static HTML, to check it by eye BEFORE uploading.
 *
 *   node webcake-preview.js input(.pke|.json) [outBase] [--debug]
 *
 * Writes two files, <outBase>.desktop.html (960) and <outBase>.mobile.html (420), imitating Webcake's absolute
 * canvas (Montserrat, line-height 1.5, extra_css and extra_script as on publish).
 * --debug: dashed outlines around each text-block plus the virtualHeight box, to compare the estimated heights.
 */
'use strict';
const fs = require('fs');
const path = require('path');
const { decodeMsgpack } = require('./webcake-pke.js');

const W = { desktop: 960, mobile: 420 };
const BREAKPOINTS = ['desktop', 'mobile'];

function loadSource(p) {
  const text = fs.readFileSync(p, 'utf8').trim();
  const decoded = text.startsWith('{')
    ? JSON.parse(text)
    : decodeMsgpack(Buffer.from(text, 'base64'));
  if (decoded.source) return decoded.source;
  if (decoded.page) return decoded;
  throw new Error('Khong tim thay page_source trong ' + p);
}

// a bare number becomes pixels; a value that already has a unit is kept
function px(value) {
  if (value == null) return '0';
  const text = String(value);
  return /[a-z%]/i.test(text) ? text : value + 'px';
}
// only stray ampersands are escaped, existing entities stay
function esc(value) {
  return String(value == null ? '' : value).replace(/&(?![a-z#0-9]+;)/gi, '&amp;');
}

function placement(st) {
  const zIndex = st.zIndex != null && st.zIndex !== '' ? `z-index:${st.zIndex};` : '';
  return `position:absolute;left:${px(st.left)};top:${px(st.top)};width:${px(st.width)};` + zIndex;
}
function edges(st) {
  const width = parseFloat(st.borderWidth) || 0;
  const parts = [];
  if (width)
    parts.push(
      `border:${width}px ${st.borderStyle || 'solid'} ${st.borderColor || 'transparent'};`,
    );
  if (st.borderRadius) parts.push(`border-radius:${px(st.borderRadius)};`);
  if (st.boxShadow) parts.push(`box-shadow:${st.boxShadow};`);
  if (st.filter) parts.push(`filter:${st.filter};`);
  return parts.join('');
}

function box(meta, style, inner) {
  return `<div ${meta} style="${style}">${inner == null ? '' : inner}</div>`;
}

// One drawing function per node type: (node, styles, config, ctx) -> list of HTML lines.
// ctx = { meta, base, custom, debug, bp }. Unknown types get an orange placeholder.
const DRAW = {
  'text-block'(node, st, cfg, ctx) {
    const outline = ctx.debug ? 'outline:1px dashed rgba(255,90,90,0.5);' : '';
    const font =
      `font-size:${px(st.fontSize)};color:${st.color};font-weight:${st.fontWeight || 'normal'};` +
      `text-align:${st.textAlign || 'left'};line-height:1.5;`;
    const lines = [
      `<div class="tb" ${ctx.meta} data-vh="${cfg.virtualHeight || 0}" style="${ctx.base}${font}${outline}${ctx.custom}">${node.specials.text}</div>`,
    ];
    if (ctx.debug && cfg.virtualHeight) {
      lines.push(
        `<div style="${ctx.base}height:${cfg.virtualHeight}px;outline:1px dashed rgba(80,200,255,0.45);pointer-events:none;"></div>`,
      );
    }
    return lines;
  },
  rectangle(node, st, cfg, ctx) {
    const fill = `background:${st.background || 'transparent'};`;
    return [box(ctx.meta, `${ctx.base}height:${px(st.height)};${fill}${edges(st)}${ctx.custom}`)];
  },
  'image-block'(node, st, cfg, ctx) {
    return [
      box(
        ctx.meta,
        `${ctx.base}height:${px(st.height)};background:${st.background};${edges(st)}${ctx.custom}`,
      ),
    ];
  },
  button(node, st, cfg, ctx) {
    const look =
      `background:${st.background};color:${st.color};font-size:${px(st.fontSize)};font-weight:bold;${edges(st)}` +
      'display:flex;align-items:center;justify-content:center;text-align:center;padding:0 14px;box-sizing:border-box;cursor:pointer;';
    return [
      box(ctx.meta, `${ctx.base}height:${px(st.height)};${look}${ctx.custom}`, node.specials.text),
    ];
  },
  form(node, st, cfg, ctx) {
    const inner = (node.children || []).map((child) => renderNode(child, ctx.bp, ctx.debug, true));
    return [
      `<div ${ctx.meta} style="${ctx.base}height:${px(st.height)};${edges(st)}">`,
      ...inner,
      '</div>',
    ];
  },
  input(node, st, cfg, ctx) {
    const look =
      `background:${st.background || '#fff'};${edges(st)}` +
      'display:flex;align-items:center;padding:0 12px;box-sizing:border-box;color:#9a9a9a;font-size:14px;';
    const hint = node.specials?.field_placeholder || '';
    return [box(ctx.meta, `${ctx.base}height:${px(st.height)};${look}`, hint)];
  },
};

function placeholder(node, st, ctx) {
  const look = 'outline:1px dotted orange;font-size:10px;color:orange;';
  return [box(ctx.meta, `${ctx.base}height:${px(st.height)};${look}`, node.type)];
}

function renderNode(node, bp, debug, relTo) {
  const view = node.responsive[bp];
  const st = view.styles;
  const cfg = view.config || {};
  // Webcake's custom_css (line-height, letter-spacing, gradients, shadows...) must be drawn here too, or the preview
  // lies: it looks right here and differs once live.
  const specials = node.specials;
  const custom = (specials && specials.customAdvance && specials.custom_css) || '';
  const ctx = {
    meta: `data-type="${node.type}" data-name="${node.properties?.name || ''}"`,
    base: placement(st),
    custom,
    debug,
    bp,
  };
  const draw = Object.prototype.hasOwnProperty.call(DRAW, node.type) ? DRAW[node.type] : null;
  const lines = draw ? draw(node, st, cfg, ctx) : placeholder(node, st, ctx);
  return lines.join('\n');
}

function section(sec, index, bp, width, debug) {
  const st = sec.responsive[bp].styles;
  const outline = debug ? 'outline:1px dashed rgba(120,120,120,0.35);' : '';
  const children = (sec.children || []).map((node) => renderNode(node, bp, debug)).join('\n');
  const look = `position:relative;width:${width}px;height:${st.height}px;background:${st.background || 'transparent'};${outline}`;
  return `<div class="sec" data-idx="${index}" data-name="${sec.properties?.name || ''}" style="${look}">\n${children}\n</div>`;
}

function render(source, bp, debug) {
  const settings = source.settings;
  const width = (settings.width_section && settings.width_section[bp]) || W[bp];
  const body = (source.page || [])
    .map((sec, index) => section(sec, index, bp, width, debug))
    .join('\n');
  const font = settings.fontGeneral || 'Montserrat';
  const title = esc(settings.title || '');
  const weights = 'ital,wght@0,300;0,400;0,500;0,600;0,700;0,800;0,900;1,400;1,600';
  return [
    '<!doctype html>',
    '<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">',
    `<title>preview ${bp} - ${title}</title>`,
    '<link rel="preconnect" href="https://fonts.googleapis.com"><link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>',
    `<link href="https://fonts.googleapis.com/css2?family=${encodeURIComponent(font)}:${weights}&display=swap" rel="stylesheet">`,
    '<style>',
    '  html,body{margin:0;padding:0;background:#161616;}',
    `  .canvas{width:${width}px;margin:18px auto;box-shadow:0 0 0 1px #2c2c2c, 0 20px 60px rgba(0,0,0,0.5);}`,
    `  .canvas, .canvas *{font-family:'${font}', sans-serif;}`,
    '  .tb{word-wrap:break-word;}',
    '  .bar{font:12px monospace;color:#888;text-align:center;padding:10px;}',
    settings.extra_css || '',
    '</style></head>',
    '<body>',
    `<div class="bar">${bp} ${width}px - ${title}</div>`,
    '<div class="canvas">',
    body,
    '</div>',
    `<script>${settings.extra_script || ''}<\/script>`,
    '</body></html>',
  ].join('\n');
}

module.exports = { render, loadSource };

function main(argv) {
  const debug = argv.includes('--debug');
  const [input, outBase] = argv.filter((arg) => arg !== '--debug');
  if (!input) {
    console.log('Cach dung: node webcake-preview.js input(.pke|.json) [outBase] [--debug]');
    process.exit(1);
  }
  const base = outBase || input.replace(/\.(pke|json)$/i, '') + '-preview';
  const source = loadSource(input);
  for (const bp of BREAKPOINTS) {
    const target = `${base}.${bp}.html`;
    fs.writeFileSync(target, render(source, bp, debug));
    console.log('OK preview ->', target);
  }
}

if (require.main === module) main(process.argv.slice(2));
