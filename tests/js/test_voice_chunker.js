/* How dashboard/voice-chunker.js splits streamed text into pieces for the speaker. The module
   has no DOM dependency, so node runs it directly.

       node tests/js/test_voice_chunker.js

   Voice V3 (voice-call-spec, appendix A2). Rules held here:
     1. A few words without punctuation wait; a finished sentence is spoken; several short
        sentences in one delta go out together.
     2. The first piece is kept short: six words plus a comma or conjunction cut right away,
        twelve words with no good break cut at a space. Later pieces wait for the sentence end
        unless they pass 220 characters.
     3. A silence tick only pushes text when the speaker is idle and at least five words wait,
        and it cuts at a good break.
     4. An open ``` block is held back; everything from <!-- on is dropped; flush emits the tail
        and resets the first-piece state; a decimal point does not end a sentence. */
const Chunker = require('../../dashboard/voice-chunker.js');

const failed = [];
function check(label, passed) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) failed.push(label);
}

const asJson = (value) => JSON.stringify(value);
const NOTHING = '[]';
const emits = (pieces, expected) => asJson(pieces) === asJson(expected);
const fresh = (options) => new Chunker.Chunker(options);

function punctuationRules() {
  const stream = fresh();
  check(
    'a few words with no stop are held',
    asJson(stream.push('Xin lỗi Nam nhé, chắc', 1000)) === NOTHING,
  );
  check(
    'a closed sentence is spoken and the rest is kept',
    emits(stream.push(' là do mạng. Mình thử lại', 1010), ['Xin lỗi Nam nhé, chắc là do mạng.']),
  );
  check('the unfinished part is still pending', stream.pending() === ' Mình thử lại');
  check(
    'flush emits the remaining tail',
    emits(stream.flush(), [' Mình thử lại']) && stream.pending() === '',
  );

  check(
    'several short sentences in one delta become one piece',
    emits(fresh().push('Ừ. Để mình xem. Chắc là', 1), ['Ừ. Để mình xem.']),
  );
  check(
    'a decimal point does not end the sentence',
    asJson(fresh().push('Doanh thu 1.5 tỷ, tăng', 1)) === NOTHING,
  );
  check(
    'a newline closes the line',
    emits(fresh().push('Dòng một\nDòng hai dở', 1), ['Dòng một\n']),
  );
  check(
    'a question mark inside quotes still ends the sentence',
    emits(fresh().push('Anh muốn xem "cái nào?" Để mình', 1), ['Anh muốn xem "cái nào?"']),
  );
}

function pieceLengthRules() {
  let stream = fresh();
  let pieces = stream.push(
    'Doanh thu hôm nay là mười hai triệu, tăng năm phần trăm so với hôm qua',
    1,
  );
  check(
    'first piece: six words and a comma cut right after the comma',
    emits(pieces, ['Doanh thu hôm nay là mười hai triệu,']),
  );
  check(
    'the remainder waits, a later piece does not cut mid sentence',
    stream.pending().trim() === 'tăng năm phần trăm so với hôm qua' &&
      asJson(stream.push(' nhờ kênh Shopee đang lên', 2)) === NOTHING,
  );
  check(
    'later piece: spoken once the sentence ends',
    emits(stream.push('.', 3), [' tăng năm phần trăm so với hôm qua nhờ kênh Shopee đang lên.']),
  );

  stream = fresh();
  pieces = stream.push('Mình đã xem số liệu của cả ba kênh và thấy rằng', 1);
  check(
    "first piece: cut before the conjunction 'và'",
    emits(pieces, ['Mình đã xem số liệu của cả ba kênh']) && stream.pending() === ' và thấy rằng',
  );

  stream = fresh();
  pieces = stream.push('một hai ba bốn năm sáu bảy tám chín mười mười_một mười_hai mười_ba', 1);
  check(
    'first piece: twelve words with no good break cut at a space',
    pieces.length === 1 && Chunker.countWords(pieces[0]) >= 12 && stream.pending() === 'mười_ba',
  );

  stream = fresh();
  stream.push('Câu đầu xong rồi. ', 1);
  pieces = stream.push('từ '.repeat(80) + 'cuối', 2);
  check(
    'later piece over 220 characters is cut at a space instead of waiting forever',
    pieces.length === 1 && pieces[0].length <= 221 && pieces[0].length > 150,
  );

  stream = fresh();
  stream.push('Câu đầu xong rồi. ', 1);
  pieces = stream.push('ba bốn năm sáu bảy tám chín, mười mười_một', 2);
  check(
    'a short later piece with a comma is NOT cut, it waits for the end',
    asJson(pieces) === NOTHING,
  );
}

function silenceTickRules() {
  let stream = fresh({ staleMs: 400 });
  stream.push('Để mình xem lại số liệu', 1000);
  check('tick: under 400 ms nothing is pushed', asJson(stream.tick(1300, true)) === NOTHING);
  check(
    'tick: over 400 ms but the speaker is busy, nothing is pushed',
    asJson(stream.tick(1500, false)) === NOTHING,
  );
  check(
    'tick: over 400 ms, speaker idle, five words: cut at the last space',
    emits(stream.tick(1500, true), ['Để mình xem lại số']) && stream.pending() === ' liệu',
  );

  stream = fresh();
  stream.push('Ừ thì', 1000);
  check(
    'tick: under five words nothing is pushed however long the pause',
    asJson(stream.tick(5000, true)) === NOTHING,
  );

  stream = fresh();
  stream.push('Câu đầu. ', 900);
  stream.push('Để mình xem lại số liệu, rồi báo anh ngay', 1000);
  let pieces = stream.tick(2000, true);
  check(
    'tick: with a comma it cuts after the comma',
    pieces.length === 1 &&
      pieces[0].trim() === 'Để mình xem lại số liệu,' &&
      stream.pending() === ' rồi báo anh ngay',
  );

  stream = fresh();
  pieces = stream.push('Để mình xem lại số liệu rồi', 1000);
  check(
    'first piece: a trailing conjunction cuts just before it, no tick needed',
    emits(pieces, ['Để mình xem lại số liệu']) && stream.first === false,
  );

  stream = fresh();
  stream.push('Để mình xem lại', 1000);
  pieces = stream.tick(2000, true);
  check(
    'tick: afterwards the next piece is no longer the first',
    pieces.length === 0 || stream.first === false,
  );
}

function blockAndFlushRules() {
  let stream = fresh();
  let pieces = stream.push('Đây là lệnh:\n```bash\nls -la\n', 1);
  check(
    'open code block: the line before is spoken, the block is held',
    emits(pieces, ['Đây là lệnh:\n']) && stream.pending().indexOf('```bash') === 0,
  );
  pieces = stream.push('```\nXong rồi nhé.', 2);
  check(
    'closed code block is dropped whole, the next sentence is spoken',
    emits(pieces, ['Xong rồi nhé.']),
  );

  pieces = fresh().push('Chạy lệnh này ```ls``` là xong.', 1);
  check(
    'inline fence: text before it is spoken, the block dropped, text after spoken at the stop',
    emits(pieces, ['Chạy lệnh này ', ' là xong.']),
  );

  stream = fresh();
  pieces = stream.push('Anh chọn kỳ nào? <!-- NAOTA_ASK: {"question":"x"', 1);
  check('at <!-- the text before is spoken, the rest dropped', emits(pieces, ['Anh chọn kỳ nào?']));
  check(
    'after <!-- every new delta is dropped too',
    asJson(stream.push(',"options":[]} -->', 2)) === NOTHING && asJson(stream.flush()) === NOTHING,
  );

  stream = fresh();
  stream.push('Câu một. ', 1);
  stream.flush();
  check('flush resets the first-piece state', stream.first === true && stream.pending() === '');

  stream = fresh();
  stream.push('```\ncode dở', 1);
  check('flush with an open code block drops it unread', asJson(stream.flush()) === NOTHING);

  stream = fresh();
  check(
    'empty or null push does not throw',
    asJson(stream.push('', 1)) === NOTHING && asJson(stream.push(null, 1)) === NOTHING,
  );
  check('countWords', Chunker.countWords('  a b   c ') === 3 && Chunker.countWords('') === 0);
}

function takeWordsRules() {
  const cases = [
    ['takeWords: zero words gives empty text', 'một hai ba', 0, ''],
    ['takeWords: two words keep the inner spacing', 'một  hai ba', 2, 'một  hai'],
    ['takeWords: asking for more words returns the whole text', 'một hai ba', 9, 'một hai ba'],
    ['takeWords: punctuation stays attached to its word', 'Ừ, để mình xem.', 2, 'Ừ, để'],
    ['takeWords: null does not throw', null, 3, ''],
  ];
  for (const [label, text, count, expected] of cases) {
    check(label, Chunker.takeWords(text, count) === expected);
  }
}

// Japanese and Chinese stops end a sentence even with no space after them.
function cjkRules() {
  const japanese = '今日は晴れです。売上は十二万円でした。明日も頑張ります！';
  check(
    'Japanese: three sentences with no spaces cut at each stop',
    emits(fresh().push(japanese, 1), ['今日は晴れです。売上は十二万円でした。明日も頑張ります！']),
  );
  check(
    'splitSentences: Japanese 3 sentences -> 3 parts',
    emits(Chunker.splitSentences(japanese), [
      '今日は晴れです。',
      '売上は十二万円でした。',
      '明日も頑張ります！',
    ]),
  );
  check(
    'splitSentences: Chinese question mark',
    emits(Chunker.splitSentences('你好吗？我很好。'), ['你好吗？', '我很好。']),
  );
  check(
    'splitSentences: a version number is not cut',
    emits(Chunker.splitSentences('Bản 0.220.0 đã ra. Anh thử nhé'), [
      'Bản 0.220.0 đã ra. ',
      'Anh thử nhé',
    ]),
  );
  check('splitSentences: empty text -> nothing', asJson(Chunker.splitSentences('')) === NOTHING);
}

punctuationRules();
pieceLengthRules();
silenceTickRules();
blockAndFlushRules();
takeWordsRules();
cjkRules();

if (failed.length) {
  console.log('\nFAIL:', failed.length, failed);
  process.exit(1);
}
console.log('\nOK - voice-chunker');
