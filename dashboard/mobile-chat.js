// Phone layout for the chat screen (widths up to 860px):
//  - the notification bell and the + button (#newChatBtn) move into the header on a phone and go home on a
//    computer (since 2026-11-09 the model chip stays in the composer, beside the Effort chip, at every width)
//  - the brain picker, the sound switch and the light/dark switch move into the drawer
//  - + starts a fresh chat (reset) and puts the cursor in the input
//  - the navigation drawer: the menu button opens and closes it; the backdrop, Esc or picking an item closes it
//  - a shorter input placeholder that fits a phone's width
(function () {
	var PHONE_QUERY = '(max-width: 860px)';
	var BRAIN_LABEL_KEY = 'nav.group.bo_nao';
	// Two clicks can arrive from one touch on a phone (iPhone): the second lands on the menu button or the
	// backdrop that just appeared and shuts the drawer it opened. Closing by tap is ignored this long after opening.
	var TAP_GRACE_MS = 400;
	// Input types that do not bring up the on-screen keyboard.
	var KEYLESS_INPUTS = /^(button|checkbox|radio|range|color|file|submit|reset|image|hidden)$/i;

	function px(value) {
		return Math.round(value) + 'px';
	}

	// Put an element back where it was taken from: before its old neighbour when that one is still there.
	function putBack(record) {
		var next = record.next;
		if (next && next.parentElement === record.parent) record.parent.insertBefore(record.el, next);
		else record.parent.appendChild(record.el);
	}

	function init() {
		var phone = window.matchMedia(PHONE_QUERY);
		var rail = document.querySelector('.rail');

		// ---- 1) Header: on a phone the bell and the + button live up there; a computer gets them back ----
		// The model chip (#mbOpen) and its picker (#mbPop) stay where they are: on a phone too the chip sits beside
		// the Effort chip, as on a computer. It once lived in the phone header; the composer is compact enough now.
		var header = document.querySelector('.hud-top');
		var newChatBtn = document.getElementById('newChatBtn');
		var newChatHome = newChatBtn ? newChatBtn.parentElement : null;
		var bell = document.getElementById('notificationTrigger');
		var bellHome = bell ? { el: bell, parent: bell.parentElement, next: bell.nextSibling } : null;

		function bellToHeader() {
			var menuBtn = document.getElementById('navToggle');
			var after =
				menuBtn && menuBtn.parentElement === header ? menuBtn.nextSibling : header.firstChild;
			header.insertBefore(bell, after);
		}
		function headerButtonsHome() {
			if (newChatBtn && newChatHome && newChatBtn.parentElement !== newChatHome) {
				newChatHome.appendChild(newChatBtn);
			}
			if (bell && bellHome.parent && bell.parentElement !== bellHome.parent) putBack(bellHome);
		}
		function arrangeHeader() {
			if (!header) return;
			if (!phone.matches) {
				headerButtonsHome();
				return;
			}
			if (bell && bell.parentElement !== header) bellToHeader();
			// + goes to the far end of the header.
			if (newChatBtn && newChatBtn.parentElement !== header) header.appendChild(newChatBtn);
		}

		// ---- 2) Brain box: a phone borrows these controls into the drawer, a computer gets them back ----
		var drawerBox = null;
		var drawerButtons = null;
		var drawerLabel = null;
		var borrowed = [];

		function buildDrawerBox() {
			if (drawerBox || !rail) return;
			drawerBox = document.createElement('div');
			drawerBox.className = 'rail-sys';
			drawerLabel = document.createElement('div');
			drawerLabel.className = 'rail-sys-lbl';
			// Since 1.3.0 the sidebar has a "System" block of its own, so this box is named for what it holds: the brain.
			drawerLabel.textContent = window.t(BRAIN_LABEL_KEY);
			drawerButtons = document.createElement('div');
			drawerButtons.className = 'rail-sys-btns';
			drawerBox.appendChild(drawerLabel);
			drawerBox.appendChild(drawerButtons);
			// 1.3.1 (owner): at the top of the drawer, just under the logo, so opening the menu tells which brain
			// every page reads before any item does.
			var nav = rail.querySelector('.rail-nav');
			if (nav) nav.parentNode.insertBefore(drawerBox, nav);
			else rail.insertBefore(drawerBox, rail.firstChild);
		}
		// `intoFoot` (owner): the switch goes to the drawer's foot, left of the collapse button, instead of a
		// row of its own under the box label.
		function borrow(el, intoButtons, intoFoot) {
			if (!el) return;
			buildDrawerBox();
			if (!drawerBox) return;
			borrowed.push({ el: el, parent: el.parentElement, next: el.nextSibling });
			var foot = intoFoot && rail && rail.querySelector('.rail-foot');
			if (foot) {
				foot.insertBefore(el, foot.querySelector('.rail-collapse-btn'));
				return;
			}
			(intoButtons ? drawerButtons : drawerBox).appendChild(el);
		}
		// Take the box off the rail AND forget it. `buildDrawerBox` makes the box once and keeps a reference,
		// and the old code only sent the buttons home, leaving the empty box behind: after one visit to a narrow
		// screen the label stayed for good above the version row with nothing under it. Forgetting the
		// reference is just as needed, otherwise the box is never built again on the next narrow screen.
		function dropDrawerBox() {
			var holder = drawerBox && drawerBox.parentElement;
			if (holder) holder.removeChild(drawerBox);
			drawerBox = null;
			drawerButtons = null;
			drawerLabel = null;
		}
		function arrangeDrawer() {
			if (!phone.matches) {
				// Back on a wide screen: return what was borrowed. The box goes in every case, also when nothing
				// was borrowed (it was half built, or its buttons were redrawn away).
				if (borrowed.length) {
					borrowed.forEach(putBack);
					borrowed = [];
				}
				dropDrawerBox();
				return;
			}
			if (!borrowed.length) {
				borrow(document.querySelector('.navbar-brain'), false);
				borrow(document.getElementById('soundToggle'), true, true); // sound right before light/dark
				borrow(document.getElementById('themeToggle'), true, true);
				// There is no header speaker and no composer speaker any more (the voice follows the mic), and the
				// "VỪA GỌI" strip is gone too (tool steps show inside the chat), so nothing else is borrowed.
			}
			// The label must never stand alone. The borrowed controls belong to the HUD, which a few paths redraw
			// (brain switch, page switch); they then vanish from the box and leave only the label. Keep the box
			// while a control remains, drop it once none does.
			if (drawerBox && !drawerBox.querySelector('.navbar-brain, #themeToggle')) {
				var leftovers = borrowed;
				borrowed = [];
				// Anything still in the foot goes home, so the next pass borrows it from its real place.
				leftovers.forEach(function (record) {
					var parent = record.el.parentElement;
					if (parent && parent !== record.parent) putBack(record);
				});
				dropDrawerBox();
			}
		}

		// ---- 3) Shorter input placeholder on a phone ----
		// Both texts come from the dictionary at draw time. An earlier version read the placeholder off the DOM
		// once at start, before i18n's applyDom() ran, so it always caught the Vietnamese text baked into
		// index.html and a wide screen kept speaking Vietnamese with English chosen. The dictionary arrives
		// after DOMContentLoaded, so this is drawn again on "naota:i18n".
		var input = document.getElementById('chatInput');
		function updatePlaceholder() {
			if (!input) return;
			var key = phone.matches ? 'mchat.input_ph_short' : 'bar.input_ph';
			var text = window.t(key);
			// t() hands back the key itself while the dictionary is missing (or lacks the key). Writing it would put
			// "bar.input_ph" in the box, far worse than the HTML's own text; the "naota:i18n" pass draws the real one.
			if (text !== key) input.setAttribute('placeholder', text);
		}

		// ---- 4) + = fresh chat (reset), with the cursor in the input so it reacts at once ----
		var resetBtn = document.getElementById('resetBtn');
		if (newChatBtn && resetBtn) {
			newChatBtn.addEventListener('click', function () {
				resetBtn.click();
				if (!input) return;
				try {
					input.focus();
				} catch (e) {}
			});
		}

		// ---- 5) Navigation drawer ----
		var menuToggle = document.getElementById('navToggle');
		var backdrop = document.getElementById('navBackdrop');
		var openedAt = 0;
		function drawerOpen() {
			return document.body.classList.contains('nav-open');
		}
		function openNav() {
			document.body.classList.add('nav-open');
			if (backdrop) backdrop.hidden = false;
			openedAt = Date.now();
		}
		function closeNav() {
			document.body.classList.remove('nav-open');
			if (backdrop) backdrop.hidden = true;
		}
		function closeByTap() {
			if (Date.now() - openedAt < TAP_GRACE_MS) return;
			closeNav();
		}
		if (menuToggle) {
			menuToggle.addEventListener('click', function () {
				if (drawerOpen()) closeByTap();
				else openNav();
			});
		}
		if (backdrop) backdrop.addEventListener('click', closeByTap);
		document.addEventListener('keydown', function (e) {
			if (e.key === 'Escape') closeNav();
		});
		if (rail) {
			rail.addEventListener('click', function (e) {
				// Picking a navigation item closes the drawer, and so does the Update button at the foot (.rf-upd),
				// which opens a page too. "Nâng cao" only unfolds a sub-list; closing then would leave nothing to pick.
				var picked = e.target.closest('.rail-item:not(.rail-adv-btn), .rf-upd');
				if (picked && phone.matches) closeNav();
			});
		}

		// ---- 6) Expand or shrink the brain panel (phone only) ----
		// On a phone the brain panel is barely over 200px tall. Even with tighter margins, smaller labels and a
		// slimmer stats strip that is no place to LOOK at a graph; expanding it is the answer to "the brain is
		// too small to see anything". After the change call refit(): the canvas got a new size and the current
		// zoom was fitted to the OLD frame, so keeping it would leave the graph as small as before.
		var brainMaxBtn = document.getElementById('brainMaxBtn');
		function refitGraph(delay) {
			setTimeout(function () {
				try {
					var graph = window.__naotaGraph;
					if (!graph) return;
					if (typeof graph.refit === 'function') graph.refit(360);
					else if (typeof graph.resize === 'function') graph.resize();
				} catch (e) {}
			}, delay || 60);
		}
		function brainMaxTitle(expanded) {
			return expanded ? window.t('mchat.brain_min_title') : window.t('orb.max_title');
		}
		function setBrainMax(on) {
			document.body.classList.toggle('brain-max', !!on);
			if (brainMaxBtn) {
				brainMaxBtn.setAttribute('aria-pressed', on ? 'true' : 'false');
				brainMaxBtn.title = brainMaxTitle(on);
			}
			refitGraph(340); // measure again once the layout animation has finished
		}
		if (brainMaxBtn) {
			brainMaxBtn.addEventListener('click', function () {
				setBrainMax(!document.body.classList.contains('brain-max'));
			});
		}
		// On a wide screen (rotated phone, resized window) being expanded means nothing: the brain panel is the
		// whole middle column already. Clear the flag, or the chat would disappear on a wide screen.
		function leaveBrainMaxWhenWide() {
			if (phone.matches || !document.body.classList.contains('brain-max')) return;
			setBrainMax(false);
		}

		// ---- 7) On-screen keyboard: the chat frame follows the part of the screen still visible ----
		// The bug: typing on a phone left a big empty gap between the input and the keyboard. The input always
		// kept a bottom margin of safe-area-inset-bottom (34px on an iPhone with a Home bar), yet with the
		// keyboard up the Home bar sits UNDER the keyboard, so that margin was empty space. On top of that iOS
		// does not shrink 100dvh for the keyboard but slides the whole page up, showing the page bottom below
		// the input.
		// The fix: measure visualViewport (the part really visible), put `kb-open` on body, and let CSS size the
		// chat to exactly that area without the safe margin. The keyboard is detected against the height while
		// NOT typing (the resting height): innerHeight stays put on iOS but shrinks on Android (with
		// interactive-widget=resizes-content), so comparing with it would show nothing there.
		// Installed as an app on an iPhone, iOS's standalone 100dvh can be off from the visible screen while not
		// typing (the top of the chat cut, a spare strip under the input). At rest the chat frame takes the
		// visualViewport height exactly (`--app-h`, height only, no offset: without a keyboard the visible area
		// starts at the top edge), and when the keyboard drops while iOS left the page slid up, the page goes
		// back to the top.
		// The status bar is "default" now (solid, the page starts below it) to stop the iOS 26/27 top blur;
		// see the note on that meta tag in index.html. Nothing here depends on the bar style.
		var viewport = window.visualViewport;
		var rootStyle = document.documentElement.style;
		var restingHeight = 0;
		var pendingSync = 0;
		var wasTyping = false;
		var keyboardWasUp = false;
		function isTyping() {
			var active = document.activeElement;
			if (!active || active === document.body) return false;
			var tag = (active.tagName || '').toLowerCase();
			if (tag === 'textarea' || active.isContentEditable) return true;
			return tag === 'input' && !KEYLESS_INPUTS.test(active.type || '');
		}
		function pageSlid() {
			return window.scrollY || document.documentElement.scrollTop;
		}
		function syncKeyboard() {
			pendingSync = 0;
			if (!viewport) return;
			var typing = isTyping();
			if (!typing || !restingHeight) restingHeight = Math.max(0, viewport.height);
			var keyboardUp = phone.matches && typing && restingHeight - viewport.height > 120;
			document.body.classList.toggle('kb-open', keyboardUp);
			if (keyboardUp) {
				rootStyle.setProperty('--vv-h', px(viewport.height));
				rootStyle.setProperty('--vv-top', px(Math.max(0, viewport.offsetTop)));
				rootStyle.setProperty('--vv-ptop', px(Math.max(0, viewport.pageTop)));
			} else {
				['--vv-h', '--vv-top', '--vv-ptop'].forEach(function (name) {
					rootStyle.removeProperty(name);
				});
			}
			// The resting scale is the one the text size setting chose (index.html), not always 1; any other
			// scale means a pinch zoom.
			var zoom = viewport.scale || 1;
			var chosenScale = (window.NaotaTextSize && NaotaTextSize.scale()) || 1;
			var atRest = Math.abs(zoom - 1) < 0.01 || Math.abs(zoom - chosenScale) < 0.01;
			if (phone.matches && !typing && atRest && viewport.height > 200) {
				rootStyle.setProperty('--app-h', px(viewport.height));
				// The keyboard just went down: iOS left the page (which never scrolls) slid up, the top of the chat
				// hidden above the screen edge.
				if (wasTyping && pageSlid()) window.scrollTo(0, 0);
			} else if (!phone.matches) {
				rootStyle.removeProperty('--app-h');
			}
			// The keyboard can also drop while the box KEEPS its focus (it went read-only for dictation). The page
			// is still slid up then, and on a slid page iOS hit-tests the fixed chat layer away from where it draws
			// it: taps on the dictation bar's X and stop landed on the text box (seen on iPhone). Slide it back.
			if (phone.matches && keyboardWasUp && !keyboardUp && pageSlid()) window.scrollTo(0, 0);
			keyboardWasUp = keyboardUp;
			wasTyping = typing;
		}
		function scheduleKeyboardSync() {
			if (pendingSync) return;
			var later = window.requestAnimationFrame || setTimeout;
			pendingSync = later(syncKeyboard);
		}
		if (viewport) {
			viewport.addEventListener('resize', scheduleKeyboardSync);
			viewport.addEventListener('scroll', scheduleKeyboardSync);
			document.addEventListener('focusin', scheduleKeyboardSync);
			// Right after a blur the keyboard is still going down and the old height shows; measure once more later.
			document.addEventListener('focusout', function () {
				scheduleKeyboardSync();
				setTimeout(syncKeyboard, 350);
			});
			window.addEventListener('orientationchange', function () {
				restingHeight = 0;
				setTimeout(syncKeyboard, 400);
			});
		}

		// ---- 8) The page itself never stays slid ----
		// Every screen is one fixed frame scrolling inside its own boxes, so the document scroll should stay 0.
		// iOS can still slide it: a launch from the home screen (standalone), a swipe on a page whose 100dvh is
		// off by the status bar, a return from the background. On a slid page iOS draws the fixed layers in one
		// place and hit-tests them in another (see above), so each tap lands next to its button and the app seems
		// frozen (owner, iPhone 13, app added from Chrome). Slide it back whenever nobody is typing; with the
		// keyboard up the slide is iOS's own and section 7 deals with it. A touch checks first as well, so the
		// tap after a missed one already lands right.
		function pageToTop() {
			if (!phone.matches || isTyping()) return;
			var slid = window.scrollY || document.documentElement.scrollTop || document.body.scrollTop;
			if (slid) window.scrollTo(0, 0);
		}
		window.addEventListener('scroll', pageToTop, { passive: true });
		window.addEventListener('pageshow', function () {
			pageToTop();
			setTimeout(pageToTop, 300);
		});
		window.addEventListener('load', function () {
			setTimeout(pageToTop, 300);
		});
		document.addEventListener('visibilitychange', function () {
			if (!document.hidden) setTimeout(pageToTop, 60);
		});
		document.addEventListener('touchstart', pageToTop, { capture: true, passive: true });

		function applyLayout() {
			arrangeHeader();
			arrangeDrawer();
			updatePlaceholder();
			leaveBrainMaxWhenWide();
			syncKeyboard();
		}
		applyLayout();

		// The dictionary loads asynchronously (i18n/index.js fires "naota:i18n" once its fetch is done), so all
		// the window.t() text above was drawn BEFORE it existed. Draw exactly those places again.
		window.addEventListener('naota:i18n', function () {
			updatePlaceholder();
			if (drawerLabel) drawerLabel.textContent = window.t(BRAIN_LABEL_KEY);
			if (brainMaxBtn)
				brainMaxBtn.title = brainMaxTitle(document.body.classList.contains('brain-max'));
		});

		// The drawer is closed only on a REAL move to a wide screen: there it is no drawer any more.
		function onWidthChange() {
			applyLayout();
			if (!phone.matches) closeNav();
		}
		if (phone.addEventListener) phone.addEventListener('change', onWidthChange);
		else if (phone.addListener) phone.addListener(onWidthChange);
	}

	if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
	else init();
})();
