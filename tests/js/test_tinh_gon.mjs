/* The server shrinks dashboard JS/CSS before sending it (server/tinh_gon.py). This test pins down that
   shrinking never changes what the code means.

       node tests/js/test_tinh_gon.mjs

   rjsmin, the first attempt, silently broke 3 of these files: it removed spaces INSIDE template strings,
   so `" target="_blank"` turned into `"target="_blank"` and the HTML fell apart. So for EVERY dashboard JS
   file this test minifies it with the server's own code and compares the token stream against the
   original one token at a time, using acorn (vendored next to this test, MIT). Comments and whitespace may
   vanish; every string, template, regex, name and punctuator must survive unchanged and on the same line
   number. A file that fails here gets served unminified until the minifier is fixed, never broken. CSS is
   checked for its invariants (strings kept, comments gone). */
import { tokenizer } from './vendor/acorn-8.14.0.mjs';
import { execFileSync } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const repoRoot = path.join(path.dirname(fileURLToPath(import.meta.url)), '../..');
const dashboardDir = path.join(repoRoot, 'dashboard');
const failed = [];
function check(label, passed) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) failed.push(label);
}

// Minify the whole dashboard into a scratch folder with the server's own script.
const outputDir = fs.mkdtempSync(path.join(os.tmpdir(), 'tinh-gon-'));
const python = process.platform === 'win32' ? 'python' : 'python3';
execFileSync(python, [path.join(repoRoot, 'server/tinh_gon.py'), '--all', dashboardDir, outputDir]);

function tokenText(token) {
  const value = token.value;
  if (value instanceof RegExp) return String(value);
  if (value && typeof value === 'object') return JSON.stringify(value);
  return value === undefined ? '' : value;
}

// Token list of `code`, each entry "line|type:value". Tries a script first, then a module.
// The line belongs to the token: the minified file keeps each token on its source line, so browser error
// reports (loi-may-khach.js) and devtools still point at the right source line.
function tokensOf(code) {
  let lastError;
  for (const sourceType of ['script', 'module']) {
    try {
      const options = { ecmaVersion: 'latest', sourceType, allowHashBang: true, locations: true };
      return Array.from(tokenizer(code, options), (token) => {
        return token.loc.start.line + '|' + token.type.label + ':' + tokenText(token);
      });
    } catch (error) {
      lastError = error;
    }
  }
  throw lastError;
}

function listFiles(dir) {
  return fs.readdirSync(dir).flatMap((name) => {
    const full = path.join(dir, name);
    return fs.statSync(full).isDirectory() ? listFiles(full) : [full];
  });
}

const outputFiles = listFiles(outputDir);
const minifiedJs = outputFiles.filter((file) => file.endsWith('.js'));
const minifiedCss = outputFiles.filter((file) => file.endsWith('.css'));
check('the minifier produced every dashboard JS file (more than 100)', minifiedJs.length > 100);
check(
  'files already minified (.min.) are left alone',
  !outputFiles.some((file) => /\.min\./.test(path.basename(file))),
);

// Compare one file; returns null when the tokens match, otherwise a short reason.
function compareTokens(relative, original, minified) {
  let before;
  let after;
  try {
    before = tokensOf(original);
  } catch (error) {
    return relative + ' (source does not tokenize: ' + error.message + ')';
  }
  try {
    after = tokensOf(minified);
  } catch (error) {
    return relative + ' (minified does not tokenize: ' + error.message + ')';
  }
  const firstDiff = before.findIndex((token, index) => token !== after[index]);
  if (before.length !== after.length || firstDiff >= 0) {
    return (
      relative +
      ' (token ' +
      firstDiff +
      ': ' +
      before[firstDiff] +
      ' became ' +
      after[firstDiff] +
      ')'
    );
  }
  return null;
}

let matching = 0;
let bytesSaved = 0;
let bytesTotal = 0;
const problems = [];
for (const file of minifiedJs) {
  const relative = path.relative(outputDir, file);
  const original = fs.readFileSync(path.join(dashboardDir, relative), 'utf8');
  const minified = fs.readFileSync(file, 'utf8');
  bytesTotal += original.length;
  bytesSaved += original.length - minified.length;
  const problem = compareTokens(relative, original, minified);
  if (problem) problems.push(problem);
  else matching++;
}
for (const problem of problems) console.log('     ' + problem);
check(
  'every minified JS file has exactly the tokens of its source, each on its source line (' +
    matching +
    '/' +
    minifiedJs.length +
    ')',
  !problems.length,
);
check('minifying actually saves a lot (over 30% of the JS)', bytesSaved / bytesTotal > 0.3);

// String literals of a stylesheet, comments removed first.
const cssStrings = (css) =>
  css.replace(/\/\*[\s\S]*?\*\//g, '').match(/"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'/g) || [];
const count = (text, pattern) => (text.match(pattern) || []).length;
for (const file of minifiedCss) {
  const relative = path.relative(outputDir, file);
  const minified = fs.readFileSync(file, 'utf8');
  const original = fs.readFileSync(path.join(dashboardDir, relative), 'utf8');
  check(
    'CSS ' + relative + ': no comment left, every string kept, braces balanced',
    !/\/\*/.test(minified) &&
      JSON.stringify(cssStrings(original)) === JSON.stringify(cssStrings(minified)) &&
      count(minified, /\{/g) === count(minified, /\}/g),
  );
}

// Server wiring: the cache key and the freshness guard hash the bytes actually SENT, not the file on disk.
const mainPy = fs.readFileSync(path.join(repoRoot, 'server/main.py'), 'utf8');
check(
  'static files go through _TinhGonStatic',
  /app\.mount\("\/static", _TinhGonStatic\(directory=str\(DASHBOARD_PATH\)\), name="static"\)/.test(
    mainPy,
  ),
);
check(
  'the ?v= key is the crc of the served bytes',
  /crc = tinh_gon\.ban_phuc_vu\(path, rel\)\[1\]/.test(mainPy),
);
const minifierPy = fs.readFileSync(path.join(repoRoot, 'server/tinh_gon.py'), 'utf8');
check(
  'any minifier error falls back to the original file',
  /except Exception:[^\n]*\n\s+return original\b/.test(minifierPy),
);
check('NAOTA_MINIFY=0 turns it off', /NAOTA_MINIFY/.test(minifierPy));

fs.rmSync(outputDir, { recursive: true, force: true });
if (failed.length) {
  console.log('\nFAIL - test_tinh_gon: ' + failed.length);
  process.exit(1);
}
console.log('\nOK - test_tinh_gon: all pass');
