/*
 * Inserting images into a note: two cases the main spec (test_note_images.js) leaves open.
 *
 *   node tests/js/test_note_image_heic_rotation.js
 *
 * 1. iPhone HEIC photos. Chrome and Edge on Windows cannot decode them, and the old fallback
 *    ("cannot decode, send the original") stored a .heic that every browser but Safari showed as
 *    a grey box. Such a file is refused with a clear message instead of being stored silently.
 * 2. Portrait photos lying on their side. A phone stores landscape pixels plus an EXIF rotation
 *    tag, and a canvas ignores EXIF, so the image is rotated by the tag BEFORE it is drawn
 *    (imageOrientation "from-image").
 */
const fs = require('fs');
const path = require('path');
const noteImages = require('../../dashboard/note-images.js');

const DASHBOARD = path.join(__dirname, '..', '..', 'dashboard');
const noteImagesSource = fs.readFileSync(path.join(DASHBOARD, 'note-images.js'), 'utf8');
const loadDictionary = (lang) =>
  JSON.parse(fs.readFileSync(path.join(DASHBOARD, 'i18n', `${lang}.json`), 'utf8'));
const vietnamese = loadDictionary('vi');
const english = loadDictionary('en');

const failures = [];
function check(label, passed) {
  console.log(`${passed ? 'ok   ' : 'FAIL '}${label}`);
  if (!passed) failures.push(label);
}

// Part 1: HEIC.
const { isHeic } = noteImages;
check(
  'HEIC is recognised by its MIME type',
  isHeic('image/heic', '') === true && isHeic('image/heif', '') === true,
);
check(
  'HEIC is recognised by its name when the MIME type is empty',
  isHeic('', 'IMG_0001.HEIC') === true,
);
check('a JPG is not HEIC', isHeic('image/jpeg', 'a.jpg') === false);
check(
  'HEIC still counts as an image (Safari decodes it and it is compressed as usual)',
  noteImages.isImage('', 'a.heic') === true,
);
check('the .heic extension is kept', noteImages.extForType('image/heic', '') === '.heic');
check(
  'CANARY: an undecodable HEIC is REFUSED instead of sending the original',
  /if \(isHeic\(file\.type, file\.name\)\) return \{ heic: true \}/.test(noteImagesSource) &&
    /if \(packed\.heic\) return refuse\('nimg\.heic'\);/.test(
      noteImagesSource,
    ),
);
const heicMessages = [vietnamese['nimg.heic'], english['nimg.heic']];
check(
  'the nimg.heic message exists in vi and en, translated',
  heicMessages.every(Boolean) && heicMessages[0] !== heicMessages[1],
);

// Part 2: EXIF rotation.
check(
  'CANARY: decoding rotates by the EXIF tag',
  /imageOrientation: 'from-image'/.test(noteImagesSource),
);
check(
  'a browser that rejects that option still decodes the image',
  /\.catch\(function \(\) \{\s*return viaBitmap\(\);\s*\}\)/.test(noteImagesSource),
);
check(
  'when createImageBitmap fails the decoder falls back to an <img> tag',
  /return decodeViaImgTag\(file\);/.test(noteImagesSource),
);

check('the em dash character is NOT used', !noteImagesSource.includes('\u2014'));

console.log(failures.length ? `\nFAIL: ${failures.length}` : '\nAll green');
process.exit(failures.length ? 1 : 0);
