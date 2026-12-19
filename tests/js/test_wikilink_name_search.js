/*
 * A wikilink to a short note name ([[log]] -> wiki/log.md) used to miss although the file was
 * there. wkResolve called /files/search with no mode, so the server searched everything: files
 * that merely MENTION "log" filled all 200 results before the walk reached wiki/log.md. A link
 * only needs file NAMES, so it now asks for mode=name.
 *
 * wkResolve and its helpers are cut out of chat-render.js and RUN against a fake fetch.
 *
 *   node tests/js/test_wikilink_name_search.js
 */
'use strict';
const fs = require('fs');
const path = require('path');

const chatRender = fs.readFileSync(
  path.join(__dirname, '..', '..', 'dashboard', 'chat-render.js'),
  'utf8',
);

let failureCount = 0;
function check(label, passed) {
  console.log(`${passed ? 'ok   ' : 'FAIL '}${label}`);
  if (!passed) failureCount++;
}

const resolverStart = chatRender.indexOf('\tvar homeCache = null;');
const resolverEnd = chatRender.indexOf('\tconst flashMiss = (');
check(
  'wkResolve and its helpers were found in chat-render.js',
  resolverStart > 0 && resolverEnd > resolverStart,
);

const jsonReply = (body) => Promise.resolve({ ok: true, json: () => Promise.resolve(body) });
const noteEntry = (file) => ({ path: file, name: path.posix.basename(file), ext: '.md' });

// A large brain: 200 files mention "log" in their text and the real note comes later in the walk,
// so only a names-only search reaches it within the 200-result cap.
const requestedUrls = [];
function fakeFetch(url) {
  requestedUrls.push(url);
  if (url.startsWith('/files/list')) return jsonReply({ home: '' });
  const query = new URL(url, 'http://x').searchParams;
  const items = [];
  if (query.get('mode') !== 'name') {
    for (let n = 0; n < 200; n++) items.push(noteEntry(`notes/n${n}.md`));
  }
  if (items.length < 200) items.push(noteEntry('wiki/log.md'));
  return jsonReply({ items });
}

const buildResolver = new Function(
  'fetch',
  'activeBrain',
  chatRender.slice(resolverStart, resolverEnd) + '\nreturn findWikiTarget;',
);
const wkResolve = buildResolver(fakeFetch, () => 'brain');

wkResolve('log')
  .then((hit) => {
    const searches = requestedUrls.filter((url) => url.startsWith('/files/search'));
    check(
      'the link asks the server for names only (mode=name)',
      searches.length === 1 && /[?&]mode=name(&|$)/.test(searches[0]),
    );
    check(
      '[[log]] opens wiki/log.md in a brain full of files that mention log',
      Boolean(hit) && hit.rel === 'wiki/log.md',
    );
    if (failureCount) {
      console.log(`${failureCount} FAIL`);
      process.exit(1);
    }
    console.log('all ok');
  })
  .catch((err) => {
    console.log(`FAIL ${err}`);
    process.exit(1);
  });
