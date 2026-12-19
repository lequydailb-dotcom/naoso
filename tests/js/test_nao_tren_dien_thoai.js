/* The brain panel on a phone: the graph must be big enough to read, and the three buttons in
   the top right corner must each be tappable.

       node tests/js/test_nao_tren_dien_thoai.js

   Owner's report from an iPhone: once the brain panel shrinks on the phone, it is too small
   to see anything.

   Measured in a real Chromium (390x844, dpr 3) before the fix: the panel was 228px tall and
   `zoomToFit(500, 70)` reserved 70px on every side, leaving 88px for the whole graph. The
   nodes ended up as an 87x88 blob in a 390x228 frame, about a fifth of the width.

   Three more things piled onto the same spot:
     - eight folder labels were spread around the frame, long names ("BRAIN DEFAULT") ran past
       the right edge;
     - the Agents/Skills/Workflows strip stacked number over label, about 56px, a quarter of
       the frame;
     - the perspective grid floor started at 72% height and took the bottom 28%.

   Plus an older bug nobody had noticed: all three corner buttons carry .brain-overlay-toggle,
   so `top: 7px` in the mobile block of console.css overrode `.graph-timelapse-btn { top: 58px }`
   from style.css (equal specificity, console.css loads later). Two buttons sat exactly on top
   of each other and the later one swallowed every tap, so the label toggle could not be hit.

   Everything is checked against the real source files. */
const fs = require('fs');
const path = require('path');

function dashboardFile(name) {
  return fs.readFileSync(path.join(__dirname, '..', '..', 'dashboard', name), 'utf8');
}

const graphJs = dashboardFile('graph.js');
const appJs = dashboardFile('app.js');
const consoleCss = dashboardFile('console.css');
const styleCss = dashboardFile('style.css');
const indexHtml = dashboardFile('index.html');
const mobileChatJs = dashboardFile('mobile-chat.js');

const failed = [];
function check(label, passed) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) failed.push(label);
}

function stripComments(code) {
  return code.replace(/\/\*[\s\S]*?\*\//g, '').replace(/\/\/[^\n]*/g, '');
}

// From the first occurrence of `marker` to the end of the text.
function tailFrom(text, marker) {
  return text.slice(text.indexOf(marker));
}

// ---- 1. fit padding scales with the frame instead of being a constant ----
// Comments are removed first: graph.js may still mention `zoomToFit(500, 70)` to explain why it
// went away, and matching that explanation would make the canary useless.
const graphCode = stripComments(graphJs);
check(
  'CANARY: the fixed 70px zoomToFit padding is gone',
  graphCode.indexOf('zoomToFit(500, 70)') === -1,
);
check('graph.js has a padding helper sized to the frame', /_fitPad\s*\(\)\s*\{/.test(graphJs));
check(
  'padding is based on the shorter side of the frame',
  /\|\| 800;/.test(graphJs) && /\|\| 600;/.test(graphJs) && /Math\.min\(width, height\)/.test(graphJs),
);
check(
  'padding is clamped between 10 and 70',
  /Math\.min\(70, Math\.max\(10, Math\.round\(Math\.min\(width, height\) \/ 10\)\)\)/.test(graphJs),
);
check('zoomToFit uses the computed padding', /zoomToFit\(ms, this\._fitPad\(\)\)/.test(graphJs));

// Growing or shrinking the panel resizes the canvas, so the graph has to be fitted again, and
// minZoom must be relaxed first: the previous fit pinned minZoom to the OLD frame, so a larger
// frame could never zoom out far enough to show everything.
check(
  'a refit() exists for when the frame changes size',
  /refit\s*\(ms\s*=\s*400\)\s*\{/.test(graphJs),
);
const refitStart = graphJs.indexOf('refit(ms = 400)');
const refitBody = graphJs.slice(refitStart, graphJs.indexOf('resize() {', refitStart));
const relaxAt = refitBody.indexOf('minZoom(0.05)');
check(
  'CANARY: refit relaxes minZoom before fitting',
  relaxAt !== -1 && relaxAt < refitBody.indexOf('_fit('),
);
check(
  'refit measures the canvas again before fitting',
  refitBody.indexOf('this.resize()') < refitBody.indexOf('_fit('),
);

// ---- 2. folder labels: fewer on a narrow frame, and never past the edge ----
check(
  'label count and radius depend on the panel width',
  /const narrow = hostW < 620 \|\| hostH < 320;/.test(appJs) && /narrow \? 4 : 8/.test(appJs),
);
check(
  'a narrow frame keeps a taller bottom gap for the status text',
  /narrow \? 104 : 76/.test(appJs),
);
check('the horizontal radius pulls in when narrow', /const radX = narrow \? 33 : 40;/.test(appJs));
check(
  'CANARY: desktop keeps eight labels and the old radii',
  /narrow \? 4 : 8/.test(appJs) && /narrow \? 33 : 40/.test(appJs) && /narrow \? 34 : 32/.test(appJs),
);
check(
  'long names are capped and end in an ellipsis inside the panel',
  /\.concept-label \{ max-width: 32vw; \}/.test(consoleCss) &&
    /\.concept-label \.cl-name, \.concept-label \.cl-meta \{[\s\S]{0,120}text-overflow: ellipsis/.test(
      consoleCss,
    ),
);
check(
  'rotating the phone lays the labels out again (cached, debounced)',
  /categoriesCache/.test(appJs) &&
    /addEventListener\('resize'/.test(appJs) &&
    /categoriesTimer/.test(appJs),
);

// ---- 3. the grid floor leaves room for the graph on a short frame ----
check(
  'the horizon drops lower when the panel is short',
  /heightPx \* \(heightPx < 320 \? 0\.86 : 0\.72\)/.test(appJs),
);

// ---- 4. stats strip is slimmer: number and label on one line ----
const mobileCss = tailFrom(consoleCss, '@media (max-width: 860px)');
check(
  'bstat is laid out in a row on mobile, not stacked as on desktop',
  /\.bstat \{ flex: 1 1 0; flex-direction: row;/.test(mobileCss),
);
check(
  'the bstat label no longer drops below the number',
  /\.bstat-lbl \{ margin-top: 0;/.test(mobileCss),
);

// ---- 5. the three corner buttons never overlap ----
// The older bug above: all of them are .brain-overlay-toggle, so the mobile `top: 7px` beat
// the timelapse button's 58px. The fix is that console.css sets an explicit top for both of
// the other buttons, and that is what gets locked here.
const timelapseHasTop = /\.graph-timelapse-btn \{ top: 46px; \}/.test(mobileCss);
const maximizeHasTop = /\.brain-max-btn \{ top: 85px; \}/.test(mobileCss);
check('CANARY: mobile gives the timelapse button its own top', timelapseHasTop);
check('CANARY: mobile gives the maximize button its own top', maximizeHasTop);
check(
  'the three buttons sit on three different rows',
  /\.brain-overlay-toggle \{\s*top: 7px;/.test(mobileCss) && timelapseHasTop && maximizeHasTop,
);
// Short screens use the same three rows with tighter spacing.
const shortScreenCss = tailFrom(consoleCss, '@media (max-width: 860px) and (max-height: 620px)');
check(
  'short screens still stack three rows',
  /\.graph-timelapse-btn \{ top: 42px; \}/.test(shortScreenCss) &&
    /\.brain-max-btn \{ top: 77px; \}/.test(shortScreenCss),
);

// ---- 6. full screen brain, phone only ----
check('index.html has the maximize button', indexHtml.indexOf('id="brainMaxBtn"') !== -1);
check(
  'CANARY: desktop hides the maximize button (the panel already fills the middle column)',
  /\.brain-max-btn \{ display: none; \}/.test(styleCss),
);
check('only mobile turns the button on', /\.brain-max-btn \{ display: grid; \}/.test(mobileCss));
check(
  'maximized brain takes the whole body and the chat steps aside',
  /body\.brain-max \.hud-center \{ flex: 1 1 auto; height: auto;/.test(mobileCss) &&
    /body\.brain-max \.hud-right \{ display: none; \}/.test(mobileCss),
);
check(
  'CANARY: attachment chips stay visible while maximized (hiding them looks like data loss)',
  mobileCss.indexOf('body.brain-max .attach-bar') === -1,
);
check(
  'maximizing or restoring fits the graph again',
  /refitGraph\(340\)/.test(mobileChatJs) && /typeof graph\.refit === 'function'/.test(mobileChatJs),
);
check(
  'going back to a wide screen clears the maximized flag (else the chat vanishes on desktop)',
  /function leaveBrainMaxWhenWide\(\)/.test(mobileChatJs) &&
    /if \(phone\.matches \|\| !document\.body\.classList\.contains\('brain-max'\)\) return;\s*setBrainMax\(false\)/.test(
      mobileChatJs,
    ),
);
check(
  'CANARY: sending while maximized restores the chat (otherwise the reply is never seen)',
  /document\.body\.classList\.contains\('brain-max'\)[\s\S]{0,260}getElementById\('brainMaxBtn'\)\.click\(\)/.test(
    appJs,
  ),
);

// ---- 7. asset versions are bumped, or already open phones keep the old files ----
for (const asset of ['style.css', 'console.css', 'app.js', 'graph.js', 'mobile-chat.js']) {
  const versionPattern = new RegExp(asset.replace('.', '\\.') + '\\?v=(\\d+)');
  const found = indexHtml.match(versionPattern);
  check('index.html carries a version number for ' + asset, !!found && Number(found[1]) > 0);
}

// ---- chat panel title row on the phone ----
// Owner asked to move the zoom button and the model name closer to the left in the phone chat.
//
// .panel-label defaults to space-between. That suits a wide screen, but on a phone it throws the
// model name and zoom button to the far right, leaving a gap after the chat title, so the eye
// has to sweep the whole width to see which model runs.
//
// Measured in Chromium at 390px: the model name started at 115px before and 70px after, right
// next to the chat title (which ends at 62px). The zoom button stayed inside the row even with a
// long model name ("Claude Code - claude-sonnet-5-20260101").
check(
  'phone chat: the model name and zoom button sit to the left',
  /\.hud-right \.panel-label \{[^}]*justify-content: flex-start/.test(consoleCss),
);
check(
  'there is a gap between the chat title and the model name',
  /\.hud-right \.panel-label \{[^}]*gap: 8px/.test(consoleCss),
);
// A former check that a long model name did not push the zoom button out was dropped: the
// engine and model badge at the top of the chat no longer exists (the model shows under the
// chat box now). Guarding CSS for a removed element would only fail for the wrong reason. The
// two checks above still matter: the title row stays anchored left with a gap.

if (failed.length) {
  console.error('\nFAIL - test_nao_tren_dien_thoai: ' + failed.length + ' loi');
  process.exit(1);
}
console.log('\nOK - test_nao_tren_dien_thoai: tat ca pass');
