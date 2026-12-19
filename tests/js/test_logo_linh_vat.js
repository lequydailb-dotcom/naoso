/*
 * The NAOTA logo and the mascot's default look (since NAOTA 1.0.0).
 *
 *   node tests/js/test_logo_linh_vat.js
 *
 * The logo is lettering in the style of the VUONG.AI logo: a rounded black #0E1116 tile with a
 * slanted yellow #FCCB1D Montserrat Black "N". Version 1.0.0 kept the mascot as a "sunny" star.
 * From 1.60.0 (22/11/2026) the owner asked for everything shown in Naota to match, so the default
 * mascot takes the logo's shape: a rounded square in NAOTA yellow #FCCB1D (the "naota" palette).
 * The logo lives in many places (logo.svg, the PNGs, MAC_DINH, the Reset button), hence this test.
 */
const fs = require('fs');
const path = require('path');

const ROOT = path.resolve(__dirname, '..', '..');
const projectText = (relative) => fs.readFileSync(path.join(ROOT, relative), 'utf8');

const failures = [];
function check(label, passed, detail) {
  const note = passed || detail === undefined ? '' : `  [${detail}]`;
  console.log(`${passed ? 'ok   ' : 'FAIL '}${label}${note}`);
  if (!passed) failures.push(label);
}

const petSource = projectText('dashboard/pet.js');
const logoSvg = projectText('dashboard/logo.svg');

// The mascot defaults.
check(
  'the default mascot is a SQUARE like the logo',
  /const DEFAULTS = \{[^}]*shape: 'square'/.test(petSource),
);
check(
  'the default mascot is NAOTA yellow',
  /const DEFAULTS = \{[^}]*palette: 'naota'/.test(petSource) &&
    /naota: tones\('pet\.color\.naota', '#FCCB1D /.test(petSource),
);
check(
  'the Reset button goes back to the yellow NAOTA square',
  /P\.setCfg\(\{\s*shape: ['"]square['"],\s*palette: ['"]naota['"],/.test(projectText('dashboard/console.js'),
  ),
);
check(
  'the Tasks page has no old orange star left',
  !/#fd6100/i.test(projectText('dashboard/tasks.js')),
);

// The SVG logo.
check(
  'logo.svg is the NAOTA 1.0.0 lettering wrapping the right PNG',
  /Logo NAOTA 1\.0\.0/.test(logoSvg) && /href="data:image\/png;base64,/.test(logoSvg),
);
check('logo.svg has no old orange star left', !/#FD6100/i.test(logoSvg));

// The PNG files are square, the right size and carry alpha. The PNG header is read directly
// (width at byte 16, height at 20, colour type at 25; type 6 is RGBA), so no image library.
const expectedSizes = {
  'logo.png': 512,
  'icon-512.png': 512,
  'icon-192.png': 192,
  'favicon.png': 64,
};
for (const [fileName, side] of Object.entries(expectedSizes)) {
  const bytes = fs.readFileSync(path.join(ROOT, 'dashboard', fileName));
  const width = bytes.readUInt32BE(16);
  const height = bytes.readUInt32BE(20);
  const colourType = bytes[25];
  check(
    `${fileName} is a ${side}x${side} PNG with an alpha channel`,
    bytes.toString('latin1', 1, 4) === 'PNG' &&
      width === side &&
      height === side &&
      colourType === 6,
    `${width}x${height} kieu ${colourType}`,
  );
}

console.log(failures.length ? `\nFAIL: ${failures.join(', ')}` : '\nTat ca OK');
process.exit(failures.length ? 1 : 0);
