/* wkResolve (chat-render.js): finds the file a [[wikilink]] points to. Run by hand or in CI:
       node tests/js/test_wikilink.js
   Needs no browser and no server: a fake global.fetch answers /files/list and /files/search. */
'use strict';

const HOME = 'My Second Brain';
// Files in the pretend vault, as full paths that start with the HOME folder.
let vaultFiles = [];

const jsonReply = (body) => Promise.resolve({ ok: true, json: () => Promise.resolve(body) });
const baseName = (filePath) => filePath.split('/').pop();

// Same idea as the real server's _fold_accents: match file NAMES ignoring Vietnamese accents.
const foldAccents = (text) =>
  String(text)
    .normalize('NFD')
    .replace(/[\u0300-\u036f]/g, '')
    .replace(/[đĐ]/g, 'd')
    .toLowerCase();

function searchVault(url) {
  const rawQuery = (/[?&]q=([^&]*)/.exec(url) || [])[1] || '';
  const query = decodeURIComponent(rawQuery).toLowerCase();
  const matches = vaultFiles.filter((filePath) => {
    const name = baseName(filePath);
    return (
      name.toLowerCase().indexOf(query) >= 0 || foldAccents(name).indexOf(foldAccents(query)) >= 0
    );
  });
  const items = matches.map((filePath) => {
    const name = baseName(filePath);
    const dot = name.lastIndexOf('.');
    const ext = dot >= 0 ? name.slice(dot).toLowerCase() : '';
    return { path: filePath, name, ext, snippet: '', line: 0, match: 'name' };
  });
  return jsonReply({ items, q: query });
}

// Installed BEFORE the require below. chat-render only fetches on click, but better safe.
global.fetch = (url) => {
  const address = String(url);
  if (address.indexOf('/files/list') === 0) return jsonReply({ home: HOME, items: [] });
  if (address.indexOf('/files/search') === 0) return searchVault(address);
  return Promise.resolve({ ok: false, json: () => Promise.resolve({}) });
};

const { wkResolve } = require('../../dashboard/chat-render.js');

const failedLabels = [];
function check(label, passed) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) failedLabels.push(label);
}

async function resolveIn(files, target) {
  vaultFiles = files;
  return wkResolve(target);
}

(async () => {
  // A link with folders and no .md matches the END of the path, as Obsidian does.
  const projectNote = HOME + '/07 - Wiki/business/Danh Muc Du An Dang Lam - Nguyen Van A.md';
  let found = await resolveIn(
    [projectNote, HOME + '/06 - Sources/khac.md'],
    'business/Danh Muc Du An Dang Lam - Nguyen Van A',
  );
  check('path suffix: something is found', !!found);
  check('path suffix: it is the right file', found && found.ceil === projectNote);
  check(
    'path suffix: rel drops the home prefix',
    found && found.rel === '07 - Wiki/business/Danh Muc Du An Dang Lam - Nguyen Van A.md',
  );

  // Just the note NAME, with the file buried deep in the tree.
  found = await resolveIn(
    [HOME + '/07 - Wiki/_entities/Chi Hoa - Khach Mau Quang Cao.md'],
    'Chi Hoa - Khach Mau Quang Cao',
  );
  check('bare note name: found in a deep folder', !!found && found.rel.indexOf('_entities/') >= 0);

  // Case and Vietnamese accents are both ignored.
  found = await resolveIn([HOME + '/07 - Wiki/Chị Hoa - Khách Mẫu.md'], 'chi hoa - khach mau');
  check('unaccented link still matches an accented name', !!found);

  // A dot inside the note name (N.bk) must not be mistaken for a file extension.
  found = await resolveIn(
    [HOME + '/07 - Wiki/business/Job Ads N.bk - TK1 Cong Ty Mau.md'],
    'business/Job Ads N.bk - TK1 Cong Ty Mau',
  );
  check('name containing a dot: still found', !!found);

  // When two files share a name, the .md one wins.
  found = await resolveIn([HOME + '/notes/abc.txt', HOME + '/notes/abc.md'], 'abc');
  check('.md is preferred', !!found && found.ext === '.md');

  // A target with a real extension (an image) opens that very file.
  found = await resolveIn([HOME + '/attachments/nuoc-mam.jpg'], 'attachments/nuoc-mam.jpg');
  check('real extension: the image is found', !!found && found.ext === '.jpg');

  // No such file gives nothing back, and does not throw.
  found = await resolveIn([], 'khong ton tai dau nhe');
  check('missing file: returns null', found === null || found === undefined || !found);

  // [[note#heading]] ignores the heading part while searching.
  found = await resolveIn([HOME + '/07 - Wiki/ghi chu.md'], 'ghi chu#Muc 2');
  check('with #heading: the note is still found', !!found && found.name === 'ghi chu.md');

  if (failedLabels.length) {
    console.log('\nFAIL - ' + failedLabels.length + ' test: ' + failedLabels.join(', '));
    process.exit(1);
  }
  console.log('\nOK - test_wikilink: everything holds');
})();
