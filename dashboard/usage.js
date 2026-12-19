/* usage.js: the Usage page ("Mức dùng"), mounted with window.NaotaUsage.render(el).
 *
 * The page reads top to bottom like an answer rather than a spreadsheet:
 *   - the token-saving level, folded into a single line until clicked open;
 *   - the period picker and the provider filter;
 *   - one plain sentence from the server saying who pays what for what;
 *   - three tiles a person can act on: cash against budget, plan cap headroom, savings;
 *   - then the secondary numbers, the daily chart with event markers, and the biggest spenders.
 *
 * Why this order: an earlier layout opened on three big level cards and six equal KPI tiles,
 * where the largest number was a notional API-price cost sitting next to a real OpenRouter
 * balance. Skimmed, it read like a scary invoice.
 *
 * Endpoints: /usage/tong-quan, /usage/summary, /usage/insights, /usage/theo-gio, /runtime/muc,
 * /viec/all, /cache-keepwarm. Plain HTML and inline SVG, no chart library.
 */
(function () {
	'use strict';

	// Dates and numbers follow the interface language, not a fixed "vi-VN".
	const LOC = () => (window.NaotaI18n && NaotaI18n.locale()) || 'vi-VN';
	const T = (key, vars) => window.t(key, vars);

	// Labels are looked up while drawing: the dictionary arrives asynchronously, so a list built
	// at load time would freeze whatever language happened to be there first.
	function periodOptions() {
		const keys = {
			today: 'hom_nay',
			yesterday: 'hom_qua',
			this_week: 'tuan_nay',
			last_week: 'tuan_truoc',
			this_month: 'thang_nay',
			last_month: 'thang_truoc',
			last_3_months: 'ba_thang',
			this_year: 'nam_nay',
		};
		return Object.keys(keys).map((id) => [id, T('usage.ky.' + keys[id])]);
	}
	function providerOptions() {
		return [
			['', T('studio.all')],
			['claude', 'Claude Code'],
			['codex', 'ChatGPT'],
			['api', 'API'],
		];
	}
	const ENGINE_NAMES = {
		claude: 'Claude Code',
		codex: 'ChatGPT/Codex',
		api: 'API (OpenRouter...)',
		'grok-cli': 'Grok Build',
		'antigravity-cli': 'Antigravity CLI',
		local: 'Ollama (Local)',
	};
	const sourceNames = () => ({ manual: T('usage.nguon.tay'), naota: T('usage.nguon.naota') });
	const activityNames = () => ({
		chat: 'Chat',
		background: T('usage.hd.nen'),
		subagent: 'Subagent',
		manual: T('usage.hd.thu_cong'),
	});
	const ENGINE_COLORS = { claude: 'var(--accent)', codex: 'var(--green)', api: 'var(--link-ink)' };
	const MARKER_ICONS = { muc: 'zap', model: 'brain', ngan_sach: 'shield' };

	const view = {
		period: 'this_month',
		provider: '',
		root: null,
		scanning: false,
		levels: null, // /runtime/muc
		overview: null, // /usage/tong-quan
		loops: null, // /viec/all
		keepWarm: null,
		hourly: null,
		levelToast: '',
		budgetToast: '',
		budgetDraft: null, // what the user typed in the budget form before a redraw
		levelsOpen: false,
		budgetOpen: false,
		// "period|provider" -> the last answer for it, so reopening the page or flipping back to a
		// period shows numbers at once while the fresh ones load.
		cache: {},
		shownKey: null,
	};

	function esc(value) {
		const map = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' };
		return String(value == null ? '' : value).replace(/[&<>"]/g, (ch) => map[ch]);
	}

	const TOKEN_UNITS = [
		[1e9, 'B'],
		[1e6, 'M'],
		[1e3, 'k'],
	];
	function fTok(raw) {
		const n = +raw || 0;
		for (const [size, unit] of TOKEN_UNITS) {
			// One decimal below ten units ("2.4M"), none above ("24M").
			if (n >= size) return (n / size).toFixed(n >= size * 10 ? 0 : 1) + unit;
		}
		return String(n);
	}

	// Every amount here is USD: providers price in dollars, and a hard-coded exchange rate would
	// only add a place to be wrong.
	function fCost(raw) {
		const usd = +raw || 0;
		// Rounding a few tenths of a cent to "$0.00" would read as free.
		if (usd > 0 && usd < 0.01) return '<$0.01';
		if (usd >= 1000) return '$' + Math.round(usd).toLocaleString('en-US');
		return '$' + usd.toFixed(2);
	}
	const shortModel = (id) =>
		String(id || '')
			.split('/')
			.pop()
			.replace(/^(claude-|gpt-)/, '')
			.slice(0, 26);
	const pct = (ratio) => Math.round((+ratio || 0) * 100) + '%';

	// Thresholds shared by the cap tile and the 5-hour window chart.
	const levelClass = (ratio) => (ratio >= 0.9 ? 'bad' : ratio >= 0.7 ? 'warn' : 'ok');

	// The (i) button from info-tip.js keeps explanations next to the title they belong to.
	const infoTip = () => (typeof window !== 'undefined' && window.NaotaInfo) || null;
	function infoBtn() {
		const tip = infoTip();
		return tip ? tip.btn(T('info.more')) : '';
	}
	function infoBody(html) {
		const tip = infoTip();
		return tip ? tip.body(html) : '<div class="info-body">' + html + '</div>';
	}
	function infoPair(html) {
		const tip = infoTip();
		return tip ? tip.pair(html, T('info.more')) : '<div class="info-body">' + html + '</div>';
	}

	// One string per rule, in cascade order.
	const HEAT_ALPHA = ['.18', '.38', '.62', '.9'];
	function styleRules() {
		const heatCells = HEAT_ALPHA.map((alpha, i) => {
			const extra = i === 2 ? ';color:var(--text)' : i === 3 ? ';color:#fff' : '';
			return '.tg-o.l' + (i + 1) + '{background:rgba(253,97,0,' + alpha + ')' + extra + '}';
		});
		const heatLegend = HEAT_ALPHA.map(
			(alpha, i) => '.tg-thang i.l' + (i + 1) + '{background:rgba(253,97,0,' + alpha + ')}',
		);
		return [
			// Nothing may poke past the page edge: one day label a few px too wide made the whole page
			// scroll sideways on iPhone. `clip` stops it without creating a scroll box; `hidden` for old browsers.
			'.tk-wrap{max-width:1000px;min-width:0;overflow-x:hidden;overflow-x:clip}',
			'.tk-bar1{display:flex;gap:10px;flex-wrap:wrap;align-items:center;margin-bottom:18px}',
			// The period is one dropdown; eight buttons used three rows on a phone.
			'.tk-sel{padding:7px 32px 7px 12px;border-radius:9px;border:1px solid var(--glass-brd);background-color:var(--glass);color:var(--text);font:inherit;font-size:13.5px;font-weight:600;cursor:pointer;' +
				'-webkit-appearance:none;appearance:none;background-image:linear-gradient(45deg,transparent 50%,currentColor 50%),linear-gradient(135deg,currentColor 50%,transparent 50%);' +
				'background-position:calc(100% - 17px) 55%,calc(100% - 12px) 55%;background-size:5px 5px;background-repeat:no-repeat}',
			'.tk-sel:focus-visible{outline:2px solid var(--accent);outline-offset:2px}',
			// Phone: 16px text (iOS zooms the page into smaller inputs), touch-sized controls; the
			// period and Refresh share a row, the provider buttons wrap below.
			'@media(max-width:640px){.tk-sel{font-size:16px;min-height:42px}.tk-seg button{font-size:15px;padding:8px 11px}.tk-refresh{font-size:15px;padding:8px 13px;order:2}.tk-seg{order:3}}',
			'.tk-seg{display:flex;border:1px solid var(--glass-brd);border-radius:9px;overflow:hidden}',
			'.tk-seg button{padding:6px 12px;background:transparent;border:0;color:var(--text2);font-size:12.5px;cursor:pointer}',
			'.tk-seg button.on{background:var(--glass);color:var(--text);font-weight:600}',
			'.tk-refresh{margin-left:auto;padding:6px 13px;border-radius:9px;border:1px solid var(--glass-brd);background:var(--glass);color:var(--text2);font-size:13px;cursor:pointer}',
			'.tk-refresh:hover{color:var(--text)}',
			// Summary sentence: bigger than body text, lighter than a heading.
			'.tk-hero{border:1px solid var(--glass-brd);background:var(--glass);border-radius:14px;padding:16px 18px;margin-bottom:14px}',
			'.tk-hero p{margin:0;font-size:15px;line-height:1.65;color:var(--text)}',
			'.tk-hero b{color:var(--accent-ink)}',
			'.tk-hero .sub{margin-top:8px;font-size:12.5px;color:var(--text3);line-height:1.55}',
			// Action tiles.
			'.tk-act{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:12px;margin-bottom:18px}',
			'.tk-a{border:1px solid var(--glass-brd);background:var(--glass);border-radius:14px;padding:15px 17px;display:flex;flex-direction:column;gap:7px}',
			'.tk-a .h{display:flex;align-items:center;gap:7px;font-size:12px;color:var(--text3);text-transform:uppercase;letter-spacing:.4px}',
			'.tk-a .big{font-size:27px;font-weight:700;color:var(--text);font-variant-numeric:tabular-nums;line-height:1.1}',
			'.tk-a .big.ok{color:var(--green)}.tk-a .big.warn{color:var(--accent-ink)}.tk-a .big.bad{color:var(--red)}',
			'.tk-a .s{font-size:12.5px;color:var(--text2);line-height:1.5}',
			'.tk-a .track{height:8px;border-radius:5px;background:var(--surface-2);overflow:hidden}',
			'.tk-a .fill{height:100%;border-radius:5px;background:var(--accent-solid);transition:width .3s}',
			'.tk-a .fill.warn{background:var(--accent)}.tk-a .fill.bad{background:var(--red)}',
			'.tk-a .fill.ok{background:var(--green)}',
			'.tk-mini{align-self:flex-start;margin-top:2px;padding:5px 11px;border-radius:8px;border:1px solid var(--glass-brd);background:transparent;color:var(--text2);font-size:12px;cursor:pointer}',
			'.tk-mini:hover{color:var(--text);border-color:var(--accent)}',
			// Budget form, opened from the cash tile.
			'.tk-ns{margin:-6px 0 18px;padding:14px 16px;border:1px solid var(--glass-brd);border-radius:12px;background:var(--glass)}',
			'.tk-ns .row{display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:12px}',
			'.tk-ns label{display:block;font-size:12px;color:var(--text2);margin-bottom:4px}',
			// Only number inputs stretch: a bare `input` rule would also blow the checkboxes up to half a row.
			'.tk-ns input[type=number]{width:100%;padding:7px 10px;border-radius:8px;border:1px solid var(--glass-brd);background:var(--surface-2);color:var(--text);font-size:13px}',
			'.tk-ns .chk{display:flex;align-items:center;gap:8px;font-size:12.5px;color:var(--text2);margin-top:11px;cursor:pointer}',
			'.tk-ns .chk input{flex:0 0 auto;width:15px;height:15px;margin:0;accent-color:var(--accent-solid)}',
			'.tk-ns .acts{display:flex;gap:8px;margin-top:12px;align-items:center}',
			'.tk-ns button.save{padding:7px 15px;border-radius:9px;border:0;background:var(--accent-solid);color:var(--on-accent);font-size:13px;font-weight:600;cursor:pointer}',
			'.tk-ns .kw-row{display:flex;align-items:center;gap:6px;margin-top:11px}',
			'.tk-ns .kw-row .chk{margin-top:0}',
			// Secondary stat cards.
			'.tk-cards{display:flex;gap:12px;flex-wrap:wrap;margin-bottom:22px}',
			'.tk-card{flex:1 1 140px;background:var(--glass);border:1px solid var(--glass-brd);border-radius:12px;padding:13px 15px}',
			'.tk-card .k{font-size:11.5px;color:var(--text3);letter-spacing:.3px;text-transform:uppercase}',
			'.tk-card .v{font-size:22px;font-weight:700;color:var(--text);margin-top:5px;font-variant-numeric:tabular-nums}',
			'.tk-card .s{font-size:12px;color:var(--text2);margin-top:3px}',
			'.tk-card.accent .v{color:var(--accent-ink)}',
			'.tk-up{color:var(--red)}.tk-down{color:var(--green)}',
			'.tk-sec{font-size:11.5px;color:var(--text3);text-transform:uppercase;letter-spacing:1px;margin:22px 0 12px;font-weight:600}',
			// Daily chart plus the marker row under the axis. Columns stretch to the full width (fixed
			// 9px columns squeezed a month into the left third); labels thin out on long periods.
			'.tk-chart{display:flex;align-items:flex-end;gap:3px;height:160px;padding:6px 2px 0;border-bottom:1px solid var(--glass-brd)}',
			'.tk-col{flex:1 1 0;min-width:3px;max-width:40px;display:flex;flex-direction:column-reverse;align-items:stretch;height:100%;cursor:default}',
			'.tk-col:hover{background:rgba(127,127,127,.12)}',
			'.tk-seg2{width:100%;min-height:0}',
			'.tk-xrow{display:flex;gap:3px;padding-top:5px}',
			'.tk-x{flex:1 1 0;min-width:3px;max-width:40px;text-align:center;font-size:11px;color:var(--text3);white-space:nowrap;overflow:visible}',
			// The first and last labels hug the inside edge, so they never overhang the page.
			'.tk-x:first-child{text-align:left}.tk-x:last-child{text-align:right;direction:rtl}',
			// 90 to 365 columns at 3px plus a 3px gap is several screens wide: let them shrink to zero.
			'.tk-dai .tk-col,.tk-dai .tk-x,.tk-dai .tk-m{min-width:0}',
			'.tk-mrow{display:flex;gap:3px;margin-top:2px;height:14px}',
			'.tk-m{flex:1 1 0;min-width:3px;max-width:40px;text-align:center;line-height:1;color:var(--accent-ink);cursor:default}',
			'.tk-m svg{width:11px;height:11px;vertical-align:top}',
			'.tk-legend{display:flex;gap:14px;font-size:12px;color:var(--text2);margin-top:9px;flex-wrap:wrap}',
			'.tk-dot{display:inline-block;width:9px;height:9px;border-radius:2px;margin-right:5px;vertical-align:middle}',
			'.tk-grid{display:grid;grid-template-columns:1fr 1fr;gap:26px}',
			'@media(max-width:640px){.tk-grid{grid-template-columns:1fr}}',
			'.tk-blist .row{display:flex;align-items:center;gap:9px;margin-bottom:9px;font-size:13px}',
			'.tk-blist .lab{width:120px;color:var(--text2);flex:0 0 auto;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}',
			'.tk-blist .track{flex:1;height:9px;background:var(--surface-2);border-radius:5px;overflow:hidden}',
			'.tk-blist .fill{height:100%;border-radius:5px}',
			'.tk-blist .val{width:56px;text-align:right;color:var(--text);font-variant-numeric:tabular-nums;flex:0 0 auto}',
			'.tk-tbl{width:100%;border-collapse:collapse;font-size:13px}',
			'.tk-tbl th{text-align:left;color:var(--text3);font-weight:600;font-size:11.5px;padding:5px 8px;border-bottom:1px solid var(--glass-brd)}',
			'.tk-tbl td{padding:7px 8px;border-bottom:1px solid var(--surface-2);font-variant-numeric:tabular-nums}',
			'.tk-tbl td.num{text-align:right;color:var(--link-ink)}',
			'.tk-tbl td.act{text-align:right;width:1%;white-space:nowrap}',
			'.tk-go{padding:3px 10px;border-radius:7px;border:1px solid var(--glass-brd);background:transparent;color:var(--text2);font-size:11.5px;cursor:pointer}',
			'.tk-go:hover{color:var(--text);border-color:var(--accent)}',
			'.tk-go.on{color:var(--green);border-color:var(--green)}',
			'.tk-ins{margin-top:8px}',
			'.tk-ins .item{display:flex;gap:10px;padding:11px 13px;border:1px solid var(--glass-brd);border-radius:10px;background:var(--glass);margin-bottom:9px}',
			'.tk-ins .item.warn{border-left:3px solid var(--red)}',
			'.tk-ins .item.info{border-left:3px solid var(--link-ink)}',
			'.tk-ins .ico{font-size:16px;flex:0 0 auto}',
			'.tk-ins .t{font-weight:600;color:var(--text);font-size:13.5px}',
			'.tk-ins .d{color:var(--text2);font-size:12.5px;margin-top:2px;line-height:1.5}',
			// Saving level: still at the top, but one line. It is a switch touched every few months and
			// does not deserve the whole first screen; clicking opens the three buttons with numbers.
			'.tk-muc{margin-bottom:14px}',
			'.tk-muc-strip{display:flex;align-items:center;gap:9px;width:100%;text-align:left;padding:9px 14px;border-radius:11px;border:1px solid var(--glass-brd);background:var(--glass);color:var(--text2);font-size:13px;cursor:pointer}',
			'.tk-muc-strip:hover{border-color:var(--accent)}',
			'.tk-muc-strip b{color:var(--text)}',
			'.tk-muc-strip .pc{color:var(--accent-ink);font-weight:700}',
			'.tk-muc-strip .sp{margin-left:auto;display:flex;align-items:center;gap:5px;color:var(--text3);font-size:12px}',
			'.tk-muc-body{margin-top:10px}',
			'.tk-muc-list{display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:10px}',
			'.tk-muc-b{position:relative;text-align:left;cursor:pointer;padding:13px 15px;border-radius:12px;border:1px solid var(--glass-brd);background:var(--glass);color:var(--text);transition:.12s}',
			'.tk-muc-b:hover:not(:disabled){border-color:var(--accent)}',
			'.tk-muc-b:disabled{opacity:.55;cursor:default}',
			'.tk-muc-b.on{border-color:var(--accent);background:var(--accent-wash-2,var(--glass))}',
			'.tk-muc-b b{display:block;font-size:14px}',
			'.tk-muc-top{display:flex;align-items:baseline;gap:8px;justify-content:space-between}',
			'.tk-muc-pct{font-size:13px;font-weight:700;color:var(--accent-ink);white-space:nowrap}',
			'.tk-muc-tok{display:block;font-size:11.5px;color:var(--text3);margin:2px 0 5px;font-variant-numeric:tabular-nums}',
			'.tk-muc-b small{display:block;font-size:12px;line-height:1.5;color:var(--text2)}',
			'.tk-muc-now{display:inline-block;margin-top:8px;font-size:11px;padding:1px 8px;border-radius:999px;background:var(--accent-solid);color:var(--on-accent)}',
			'.tk-muc-na{display:inline-block;margin-top:8px;font-size:11px;color:var(--text3)}',
			'.tk-muc-do{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:14px;margin-top:14px;padding:13px 15px;border:1px solid var(--glass-brd);border-radius:12px;background:var(--glass)}',
			'.tk-muc-do .k{font-size:12px;color:var(--text2)}',
			'.tk-muc-do .v{font-size:22px;font-weight:700;font-variant-numeric:tabular-nums;margin-top:3px}',
			'.tk-muc-do .s{font-size:11px;color:var(--text3);margin-top:2px}',
			'.tk-muc-do .pct .v{color:var(--accent-ink)}',
			'.tk-tien{margin-top:10px;padding:13px 15px;border:1px solid var(--glass-brd);border-radius:12px;background:var(--glass)}',
			'.tk-tien-row{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:14px}',
			'.tk-tien .k{font-size:12px;color:var(--text2)}',
			'.tk-tien .v{font-size:22px;font-weight:700;font-variant-numeric:tabular-nums;margin-top:3px}',
			'.tk-tien .s{font-size:11px;color:var(--text3);margin-top:2px}',
			'.tk-tien .tien .v{color:var(--accent2,var(--accent))}',
			'.tk-muc-toast{padding:9px 13px;border-radius:10px;font-size:13px;margin-top:10px;border:1px solid var(--glass-brd)}',
			'.tk-muc-toast.ok{border-color:var(--accent)}',
			'.tk-muc-toast.err{color:var(--red)}',
			// The last 24 hours (last24hHtml).
			'.tg-grid{display:grid;grid-template-columns:1fr 1fr;gap:12px;margin-bottom:6px}',
			'@media(max-width:760px){.tg-grid{grid-template-columns:1fr}}',
			'.tg-card{border:1px solid var(--glass-brd);background:var(--glass);border-radius:14px;padding:14px 16px;min-width:0}',
			'.tg-full{grid-column:1/-1}',
			'.tg-h{display:flex;align-items:baseline;justify-content:space-between;gap:10px;margin-bottom:10px;font-size:14px;font-weight:600;color:var(--text)}',
			'.tg-h b{font-size:16px;font-variant-numeric:tabular-nums}',
			'.tg-now.ok{color:var(--green)}.tg-now.warn{color:var(--accent-ink)}.tg-now.bad{color:var(--red)}',
			'.tg-plot{display:flex;gap:8px;height:150px}',
			'.tg-y{position:relative;width:38px;flex:0 0 auto;font-size:11px;color:var(--text3);font-variant-numeric:tabular-nums}',
			'.tg-y span{position:absolute;right:0;transform:translateY(-50%)}',
			'.tg-box{position:relative;flex:1;min-width:0;border-left:1px solid var(--glass-brd);border-bottom:1px solid var(--glass-brd)}',
			'.tg-box svg{position:absolute;inset:0;width:100%;height:100%}',
			'.tg-area{fill:var(--accent);opacity:.14}.tg-area.ok{fill:var(--green)}.tg-area.bad{fill:var(--red)}',
			'.tg-line{fill:none;stroke:var(--accent);stroke-width:2.2;vector-effect:non-scaling-stroke;stroke-linejoin:round}',
			'.tg-line.ok{stroke:var(--green)}.tg-line.bad{stroke:var(--red)}',
			'.tg-dot{position:absolute;width:10px;height:10px;margin:-5px 0 0 -5px;border-radius:50%;background:var(--accent);box-shadow:0 0 0 3px var(--bg2)}',
			'.tg-dot.ok{background:var(--green)}.tg-dot.bad{background:var(--red)}',
			'.tg-moc{position:absolute;left:0;right:0;border-top:1.5px dashed var(--yellow,#e8b500)}',
			'.tg-moc span{position:absolute;right:4px;bottom:2px;font-size:11px;color:var(--yellow,#e8b500);background:var(--bg2);padding:0 4px;border-radius:4px}',
			'.tg-hover{position:absolute;inset:0;display:flex}',
			'.tg-hover div{flex:1}',
			'.tg-hover div:hover{background:rgba(127,127,127,.12)}',
			'.tg-x{display:flex;margin:5px 0 0 46px;font-size:11px;color:var(--text3)}',
			'.tg-card .tg-bars+.tg-x{margin-left:0}',
			'.tg-x span{flex:1;text-align:left;white-space:nowrap;overflow:visible}',
			'.tg-bars{display:flex;align-items:flex-end;gap:2px;height:150px;border-bottom:1px solid var(--glass-brd)}',
			'.tg-col{flex:1;display:flex;flex-direction:column-reverse;height:100%;cursor:default}',
			'.tg-col div{width:100%;border-radius:2px 2px 0 0}',
			'.tg-col:hover{background:rgba(127,127,127,.12)}',
			'.tg-s{margin-top:10px;font-size:13px;color:var(--text2);line-height:1.5}',
			'.tg-heat{display:grid;grid-template-columns:repeat(24,1fr);gap:3px}',
			'@media(max-width:640px){.tg-heat{grid-template-columns:repeat(12,1fr)}}',
			'.tg-o{height:34px;border-radius:6px;display:flex;align-items:flex-end;justify-content:center;padding-bottom:3px;font-size:10.5px;color:var(--text3);background:var(--surface-2);cursor:default}',
			...heatCells,
			'.tg-thang{display:flex;align-items:center;gap:3px;font-size:11.5px;font-weight:400;color:var(--text3)}',
			'.tg-thang i{display:inline-block;width:12px;height:12px;border-radius:3px}',
			...heatLegend,
		];
	}

	let styled = false;
	function injectCss() {
		if (styled) return;
		styled = true;
		const tag = document.createElement('style');
		tag.textContent = styleRules().join('');
		document.head.appendChild(tag);
	}

	// Opening the page draws straight away from the numbers already indexed, then scans the logs
	// in the background and redraws only if the scan found something.
	//
	// It used to request `/usage/summary?refresh=1`, i.e. wait for a full scan of
	// `~/.claude/projects` before drawing anything. On a real server that folder holds hundreds of
	// files and hundreds of MB, so the page sat on "building the token index" for tens of seconds
	// although last time's numbers were already there.
	function render(el) {
		injectCss();
		view.root = el;
		view.shownKey = null;
		el.innerHTML =
			'<div class="tk-wrap"><div class="cview-placeholder" style="min-height:220px"><div class="ph-ico">' +
			ic('loader', { cls: 'ic-xl ic-spin' }) +
			'</div><div class="dim">' +
			T('usage.dang_dung') +
			'</div></div></div>';
		// The scan starts after the first load, not beside it: run together, it and the six reads
		// fought over one Python core and each read went from 0.05 s to 0.7-1.7 s.
		fetchAndPaint(false).then(() => scanInBackground(el));
	}

	// Did the background scan pick up anything new?
	function scanChangedAnything(result) {
		if (!result || typeof result !== 'object') return false;
		return Boolean(
			result.claude_files || result.codex_files || result.api_events || result.quet_lai,
		);
	}

	function scanInBackground(el) {
		if (view.scanning) return;
		view.scanning = true;
		const done = () => {
			view.scanning = false;
		};
		fetch('/usage/refresh', { method: 'POST' })
			.then((res) => res.json())
			.then((result) => {
				done();
				// The user left (or reopened) the page meanwhile: do not draw over what they see now.
				const stillHere = el.isConnected && view.root === el;
				if (stillHere && scanChangedAnything(result)) fetchAndPaint(false);
			})
			.catch(done);
	}

	// The saving level does not depend on period or provider, so it is fetched once and again
	// only after the user switches level.
	function loadSavingLevels(force) {
		if (view.levels && !force) return Promise.resolve(view.levels);
		return fetch('/runtime/muc')
			.then((res) => res.json())
			.then((data) => (view.levels = data || {}))
			.catch(() => view.levels || null);
	}

	// Loops of every brain, for the background-work table. Toggling a loop refreshes this list
	// on purpose; nothing else needs it again.
	function loadLoops(force) {
		if (view.loops && !force) return Promise.resolve(view.loops);
		return fetch('/viec/all')
			.then((res) => res.json())
			.then((data) => (view.loops = data || {}))
			.catch(() => view.loops || null);
	}

	// fetch resolves on 4xx/5xx, and the login middleware answers 401 with a JSON body. Without
	// this check an expired session would draw "0 tokens / $0.00" everywhere, which looks like an
	// idle month instead of an error.
	function okJson(res) {
		if (res.ok) return res.json();
		const authLost = res.status === 401 || res.status === 403;
		const err = new Error(
			authLost ? T('usage.err.het_phien') : T('usage.err.http', { ma: res.status }),
		);
		err.httpStatus = res.status;
		throw err;
	}

	function showError(message) {
		const root = view.root;
		if (!root) return;
		view.shownKey = null;
		root.innerHTML =
			'<div class="tk-wrap"><div class="cview-placeholder">' +
			'<div class="ph-ico">' +
			ic('chart-column', { cls: 'ic-xl ic-dim' }) +
			'</div>' +
			'<div>' +
			esc(message || T('usage.err.tai')) +
			'</div>' +
			'<button class="tk-mini" data-act="thu-lai" style="margin:12px auto 0">' +
			T('common.retry') +
			'</button>' +
			'</div></div>';
		const retry = root.querySelector('[data-act="thu-lai"]');
		if (retry) retry.onclick = () => render(view.root);
	}

	// Every action ends in a full redraw, which rebuilds the budget form from scratch. Pick up
	// what the user has typed so far so it survives.
	function rememberBudgetForm() {
		const root = view.root;
		if (!root || !root.querySelector('#tk-ns-goi')) return; // form closed, nothing to keep
		const field = (id) => {
			const input = root.querySelector('#' + id);
			return input ? input.value : '';
		};
		const ticked = (id) => {
			const input = root.querySelector('#' + id);
			return Boolean(input && input.checked);
		};
		view.budgetDraft = {
			planPrice: field('tk-ns-goi'),
			monthlyCap: field('tk-ns-tran'),
			windowCap: field('tk-ns-5h'),
			autoBrake: ticked('tk-ns-phanh'),
			weeklyReport: ticked('tk-ns-tuan'),
		};
	}

	const viewKey = () => view.period + '|' + view.provider;

	function fetchAndPaint(rescan) {
		rememberBudgetForm();
		const period = encodeURIComponent(view.period);
		const summaryQuery =
			'?period=' +
			period +
			(view.provider ? '&provider=' + view.provider : '') +
			'&refresh=' +
			(rescan ? 1 : 0);
		const key = viewKey();
		// Numbers for this exact period from an earlier visit: draw them now, redraw when fresh ones
		// arrive. Only when the screen is not already showing this period, otherwise a save toast
		// would flash on the old numbers and be wiped by the second draw.
		const remembered = view.shownKey !== key && view.cache[key];
		if (remembered) {
			view.overview = remembered.overview;
			drawPage(remembered.summary, remembered.insights);
			view.shownKey = key;
		}
		const orNull = () => null;
		return Promise.all([
			fetch('/usage/summary' + summaryQuery).then(okJson),
			fetch('/usage/insights?period=' + period)
				.then(okJson)
				.catch(() => ({ items: [] })),
			fetch('/usage/tong-quan?period=' + period)
				.then(okJson)
				.catch(orNull),
			loadSavingLevels(false),
			loadLoops(false),
			fetch('/cache-keepwarm').then(okJson).catch(orNull),
			fetch('/usage/theo-gio').then(okJson).catch(orNull),
		])
			.then(([summary, insights, overview, , , keepWarm, hourly]) => {
				view.keepWarm = keepWarm || null;
				view.hourly = hourly || null;
				const fresh = {
					summary: summary || {},
					insights: (insights || {}).items || [],
					overview: overview || null,
				};
				view.cache[key] = fresh;
				// The user picked another period while waiting: keep this for later, draw nothing.
				if (key !== viewKey()) return;
				view.overview = fresh.overview;
				drawPage(fresh.summary, fresh.insights);
				view.shownKey = key;
			})
			.catch((err) => {
				// Old numbers on screen beat an error page.
				if (!remembered) showError(err && err.message ? err.message : '');
			});
	}

	// ===== Saving level =====
	// Only what an end user decides: the level name, how much it saves, and real measurements.
	// Allocation in basis points, canary path names and per-turn execution paths belong to
	// whoever runs the machine and stay on the diagnostics endpoint.
	//
	// `do_duoc` is an A/B measurement: average tokens of full-path turns against saving-path turns
	// in the same window. It only exists while both paths run (around a level switch), so it lives
	// in the opened panel.
	//
	// Three grades of confidence, named on screen so the biggest number is not read as a bill:
	// tokens saved in the window are measured, tokens per month are projected at that pace, and
	// money is an estimate from a reference price. On a subscription plan the money is "at API
	// prices", not cash saved.
	function savingsMoneyBlock(measured, levels) {
		const money = measured.tien || {};
		if (!measured.token_tiet_kiem) return '';
		const engine = levels.engine || {};
		const onSubscription = engine.thue_bao === true || engine.loai === 'Gói thuê bao';
		let howPriced = T('usage.gia.pho_bien');
		if (money.nguon_gia === 'tay') howPriced = T('usage.gia.tay');
		else if (money.nguon_gia === 'bang') howPriced = T('usage.gia.bang');
		const hours = measured.gio_do || 24;
		const cell = (cls, label, value, sub) =>
			'<div' +
			(cls ? ' class="' + cls + '"' : '') +
			'><div class="k">' +
			label +
			'</div><div class="v">' +
			value +
			'</div><div class="s">' +
			sub +
			'</div></div>';
		const explain =
			T('usage.tien.note', {
				do_duoc: '<b>' + T('usage.tien.do_duoc') + '</b>',
				uoc_luong: '<b>' + T('usage.tien.uoc_luong') + '</b>',
				gio: hours,
				cach: esc(howPriced),
				gia: money.gia_1m_usd || 0,
			}) +
			(onSubscription
				? ' ' + T('usage.tien.thue_bao', { goi: '<b>' + T('usage.tien.goi') + '</b>' })
				: '') +
			' ' +
			T('usage.tien.hop_dong', {
				a: '<code>gia_input_1m</code>',
				b: '<code>settings.json</code>',
				c: '<code>model</code>',
			});
		return (
			'<div class="tk-tien"><div class="tk-tien-row">' +
			cell(
				'',
				T('usage.tk.tieu_de'),
				fTok(measured.token_tiet_kiem),
				T('usage.tien.token_trong_gio', { gio: hours }),
			) +
			cell('', T('usage.tien.theo_nhip'), fTok(measured.token_thang), T('usage.tien.token_thang')) +
			cell(
				'tien',
				T('usage.tien.quy_ra_tien') + infoBtn(),
				'~' + fCost(money.usd_thang || 0),
				T('usage.tien.moi_thang_gia_api'),
			) +
			'</div>' +
			// How each figure was obtained sits behind the (i) on the money label.
			infoBody(explain) +
			'</div>'
		);
	}

	function tokensPerTurn(n) {
		return T('usage.token_moi_luot', { n: (+n || 0).toLocaleString(LOC()) });
	}

	function levelButton(preset, estimate, isCurrent) {
		const saving =
			preset.id !== 'off' && estimate.phan_tram
				? '<span class="tk-muc-pct">-' + (+estimate.phan_tram || 0) + '% token</span>'
				: '';
		const perTurn =
			estimate.token_moi_request != null
				? '<span class="tk-muc-tok">' + tokensPerTurn(estimate.token_moi_request) + '</span>'
				: '';
		// If the running engine cannot use this level, say so on the button itself: advertising a
		// saving that never arrives teaches people to distrust the whole page.
		const notApplicable =
			estimate.ap_dung === false ? '<span class="tk-muc-na">' + T('usage.muc.na') + '</span>' : '';
		const current = isCurrent
			? '<span class="tk-muc-now">' + T('usage.muc.dang_dung') + '</span>'
			: '';
		return (
			'<button class="tk-muc-b' +
			(isCurrent ? ' on' : '') +
			'" data-muc="' +
			esc(preset.id) +
			'">' +
			'<span class="tk-muc-top"><b>' +
			esc(preset.nhan) +
			'</b>' +
			saving +
			'</span>' +
			perTurn +
			'<small>' +
			esc(estimate.ghi_chu || preset.mo_ta) +
			'</small>' +
			notApplicable +
			current +
			'</button>'
		);
	}

	function measuredHtml(measured, levels) {
		if (!measured.du_du_lieu) return '';
		const hours = measured.gio_do || 24;
		const turns = (count) => T('usage.muc.do_sub', { count: count || 0 });
		return (
			'<div class="tk-muc-do">' +
			'<div><div class="k">' +
			T('usage.muc.day_du') +
			'</div><div class="v">' +
			fTok(measured.tb_cu) +
			'</div><div class="s">' +
			turns(measured.so_luot_cu) +
			'</div></div>' +
			'<div><div class="k">' +
			T('usage.muc.khi_tk') +
			'</div><div class="v">' +
			fTok(measured.tb_moi) +
			'</div><div class="s">' +
			turns(measured.so_luot_moi) +
			'</div></div>' +
			'<div class="pct"><div class="k">' +
			T('usage.muc.giam') +
			'</div><div class="v">' +
			(measured.phan_tram || 0) +
			'%</div><div class="s">' +
			T('usage.muc.do_trong', { gio: hours }) +
			'</div></div>' +
			'</div>' +
			savingsMoneyBlock(measured, levels)
		);
	}

	function levelStripHtml(d) {
		if (!d || !(d.danh_sach || []).length) return '';
		const estimates = (d.uoc_tinh || {}).muc || {};
		let active = null;
		const buttons = d.danh_sach
			.map((preset) => {
				const estimate = estimates[preset.id] || {};
				const isCurrent = preset.id === d.muc;
				if (isCurrent) active = { label: preset.nhan, estimate: estimate };
				return levelButton(preset, estimate, isCurrent);
			})
			.join('');

		// The one-line strip is always there; the body is built only when opened.
		const est = (active && active.estimate) || {};
		const name = esc((active && active.label) || d.muc || '?');
		const strip =
			'<button class="tk-muc-strip" data-act="mo-muc">' +
			ic('zap', { cls: 'ic-sm ic-accent' }) +
			'<span>' +
			T('usage.muc.strip', { ten: '<b>' + name + '</b>' }) +
			(est.phan_tram ? ' <span class="pc">-' + (+est.phan_tram || 0) + '%</span>' : '') +
			(est.token_moi_request != null ? ' · ' + tokensPerTurn(est.token_moi_request) : '') +
			'</span>' +
			'<span class="sp">' +
			(view.levelsOpen ? T('usage.muc.thu_lai') : T('usage.muc.doi')) +
			ic(view.levelsOpen ? 'chevron-up' : 'chevron-down', { cls: 'ic-sm' }) +
			'</span></button>';

		if (!view.levelsOpen)
			return '<div class="tk-muc">' + strip + (view.levelToast || '') + '</div>';
		const body =
			'<div class="tk-muc-body"><div class="tk-muc-list">' +
			buttons +
			'</div>' +
			(view.levelToast ? view.levelToast : '') +
			measuredHtml(d.do_duoc || {}, d) +
			// "Takes effect at once, here is how to undo" sits behind the (i); whether a level was
			// ever chosen is state, so that line stays visible.
			infoPair(T('usage.muc.note', { tat: '<b>' + T('usage.muc.tat') + '</b>' })) +
			(d.tu_chon ? '' : '<div class="tk-muc-chua">' + esc(T('usage.muc.chua_chon')) + '</div>') +
			'</div>';
		return '<div class="tk-muc">' + strip + body + '</div>';
	}

	function toastHtml(kind, html) {
		return '<div class="tk-muc-toast' + (kind ? ' ' + kind : '') + '">' + html + '</div>';
	}

	function wireLevelPicker() {
		const root = view.root;
		if (!root) return;
		const toggle = root.querySelector('[data-act="mo-muc"]');
		if (toggle) {
			toggle.onclick = () => {
				view.levelsOpen = !view.levelsOpen;
				fetchAndPaint(false);
			};
		}
		const buttons = root.querySelectorAll('[data-muc]');
		buttons.forEach((button) => {
			button.onclick = () => {
				const level = button.getAttribute('data-muc');
				buttons.forEach((other) => {
					other.disabled = true;
				});
				const form = new FormData();
				form.append('level', level);
				fetch('/runtime/preset', { method: 'POST', body: form })
					.then((res) => res.json().then((body) => ({ ok: res.ok, j: body })))
					.then((res) => {
						const reply = res.j;
						if (!res.ok || !reply || reply.ok === false) {
							view.levelToast = toastHtml('err', esc((reply && reply.error) || T('usage.muc.err')));
						} else {
							const warnings = (res.j.canh_bao || []).join(' ');
							view.levelToast = toastHtml(
								'ok',
								T('usage.muc.ok', { ten: esc(reply.nhan) }) + (warnings ? ' ' + esc(warnings) : ''),
							);
						}
						return loadSavingLevels(true);
					})
					.catch((err) => {
						view.levelToast = toastHtml(
							'err',
							T('usage.muc.err2') + ' ' + esc(err && err.message ? err.message : err),
						);
					})
					.then(() => fetchAndPaint(false));
			};
		});
	}

	// ===== Summary sentence and the three action tiles =====
	function summaryHtml() {
		const ov = view.overview;
		if (!ov) return '';
		const saving = ov.tiet_kiem || {};
		const notes = [];
		if (saving.suy_doan && saving.token) notes.push(T('usage.hero.suy_doan'));
		if (!((ov.tien || {}).goi || {}).gia_thang_usd) notes.push(T('usage.hero.khai_gia_goi'));
		const sub = notes.length ? '<div class="sub">' + esc(notes.join(' ')) + '</div>' : '';
		return '<div class="tk-hero"><p>' + esc(ov.cau || '') + '</p>' + sub + '</div>';
	}

	function tileHtml(icon, title, body) {
		return (
			'<div class="tk-a"><div class="h">' + ic(icon, { cls: 'ic-sm' }) + title + '</div>' + body
		);
	}
	const subLine = (html, style) =>
		'<div class="s"' + (style ? ' style="' + style + '"' : '') + '>' + html + '</div>';
	const progressBar = (cls, widthPct) =>
		'<div class="track"><div class="fill' +
		(cls ? ' ' + cls : '') +
		'" style="width:' +
		widthPct +
		'%"></div></div>';

	function cashTile() {
		const ov = view.overview;
		if (!ov) return '';
		const budget = ov.ngan_sach || {};
		const cash = (ov.tien || {}).that || {};
		const openrouter = cash.openrouter;
		let body;
		if (budget.co) {
			const cls = budget.muc_do === 'het' ? 'bad' : budget.muc_do === 'sap_het' ? 'warn' : 'ok';
			body =
				'<div class="big ' +
				cls +
				'">' +
				fCost(budget.da_tieu) +
				'</div>' +
				progressBar(cls, Math.min(100, Math.round((budget.ty_le || 0) * 100))) +
				subLine(
					T('usage.tien.tren_tran', { tran: fCost(budget.tran), con: fCost(budget.con) }) +
						(budget.du_bao_vuot ? '. ' + T('usage.tien.se_vuot') : ''),
				);
		} else {
			// Without a cap the tile speaks about the selected period, so it names it; with a cap it
			// speaks about the month, because the cap is monthly. Two meanings in one tile must be said.
			const periodName = (ov.ten_ky || T('usage.tien.ky_nay')).toLowerCase();
			body =
				'<div class="big">' +
				fCost(cash.usd) +
				'</div>' +
				subLine(
					esc(periodName) +
						', ' +
						T('usage.tien.tien_that') +
						(cash.usd ? ' ' + T('usage.tien.nhanh_api') : ', ' + T('usage.tien.chua_tran')),
				);
		}
		if (openrouter && openrouter.remaining != null) {
			const left = '<b style="color:var(--green)">' + fCost(openrouter.remaining) + '</b>';
			body += subLine(T('usage.tien.or_con', { tien: left }));
		}
		if ((budget.dang_phanh || {}).bat) {
			body += subLine(T('usage.tien.dang_phanh'), 'color:var(--accent-ink)');
		}
		const toggleLabel = view.budgetOpen ? T('common.close') : T('usage.tien.dat_ns');
		return (
			tileHtml('shield', T('usage.tien.tieu_de'), body) +
			'<button class="tk-mini" data-act="ns">' +
			toggleLabel +
			'</button></div>'
		);
	}

	// Claude and ChatGPT plans limit usage per rolling window of a few hours, not per day, so
	// "used today" cannot answer "am I about to be blocked".
	//
	// Two different cases, and painting them the same colour would be a lie:
	//   - the user entered their cap: the percentage is of a real limit, red near 100% is right;
	//   - no cap entered: we compare with their own peak, which can never be exceeded, so the
	//     busiest hour ever is automatically 100%. Red there frightens people for nothing; the
	//     token count leads and the percentage is only context.
	function capTile() {
		const ov = view.overview;
		if (!ov) return '';
		const win = ov.cua_so || {};
		const engine = ov.engine || {};
		const onSubscription = engine.thue_bao === true || engine.loai === 'Gói thuê bao';
		const inWindow = T('usage.tran.trong_5h') + ' ';
		let body;
		if (win.tran_khai) {
			const ratio = Math.min(1, win.ty_le || 0);
			const cls = levelClass(ratio);
			body =
				'<div class="big ' +
				cls +
				'">' +
				pct(ratio) +
				'</div>' +
				progressBar(cls, Math.round(ratio * 100)) +
				subLine(fTok(win.tokens) + ' ' + T('usage.tran.tren_khai', { tran: fTok(win.tran_khai) }));
		} else {
			body = '<div class="big">' + fTok(win.tokens) + '</div>';
			if (win.dinh) {
				const ratio = Math.min(1, win.ty_le || 0);
				const versusPeak =
					ratio >= 0.99
						? T('usage.tran.ban_nhat')
						: T('usage.tran.so_dinh', { pc: pct(ratio), dinh: fTok(win.dinh) });
				body += progressBar('', Math.round(ratio * 100)) + subLine(inWindow + versusPeak);
			} else {
				body += subLine(inWindow + T('usage.tran.chua_du_ls'));
			}
			body += subLine(T('usage.tran.khai_tran'));
		}
		if (!onSubscription) body += subLine(T('usage.tran.api_key'));
		return tileHtml('chart-column', T('usage.tran.tieu_de'), body) + '</div>';
	}

	function savingTile() {
		const ov = view.overview;
		if (!ov) return '';
		const saving = ov.tiet_kiem || {};
		const head = (inner) => tileHtml('sparkles', T('usage.tk.tieu_de'), inner) + '</div>';
		if (!saving.du_du_lieu) {
			// "Nothing ran yet" and "you tune by hand, so Naota cannot know what that costs" are two
			// different reasons; merging them would nudge people into turning saving off.
			const why = saving.khong_do_duoc ? T('usage.tk.chinh_tay') : T('usage.tk.chua_luot');
			return head('<div class="big">-</div>' + subLine(why));
		}
		const money = saving.tien || {};
		return head(
			'<div class="big warn">' +
				fTok(saving.token) +
				'</div>' +
				subLine(
					T('usage.tk.qua_luot', { count: saving.so_luot || 0 }) +
						' ' +
						T('usage.tk.che_do', {
							ten: '<b>' + esc(saving.nhan_muc || '') + '</b>',
							pc: saving.phan_tram || 0,
						}),
				) +
				subLine(T('usage.tk.quy_gia', { tien: '<b>' + fCost(money.usd) + '</b>' })),
		);
	}

	function budgetFormHtml() {
		if (!view.budgetOpen) return '';
		const ov = view.overview || {};
		const budget = ov.ngan_sach || {};
		const plan = (ov.tien || {}).goi || {};
		const win = ov.cua_so || {};
		// A value being typed wins over the saved one: typing 30, switching period and finding the
		// box empty again would make anyone stop trusting the form.
		const draft = view.budgetDraft || {};
		const pick = (typed, saved) => (typed != null && typed !== '' ? typed : saved || '');
		const checkedAttr = (typed, fallback) => ((typed != null ? typed : fallback) ? ' checked' : '');
		const numberField = (labelKey, id, step, value, placeholderKey) =>
			'<div><label>' +
			T(labelKey) +
			'</label><input id="' +
			id +
			'" type="number" min="0" step="' +
			step +
			'" value="' +
			esc(value) +
			'" placeholder="' +
			T(placeholderKey) +
			'"></div>';
		const checkbox = (id, checked, labelHtml) =>
			'<label class="chk"><input id="' +
			id +
			'" type="checkbox"' +
			checked +
			'>' +
			labelHtml +
			'</label>';
		return (
			'<div class="tk-ns"><div class="row">' +
			numberField(
				'usage.ns.gia_goi',
				'tk-ns-goi',
				'1',
				pick(draft.planPrice, plan.gia_thang_usd),
				'usage.ns.ph_gia_goi',
			) +
			numberField(
				'usage.ns.tran_api',
				'tk-ns-tran',
				'1',
				pick(draft.monthlyCap, budget.tran),
				'usage.ns.ph_tran_api',
			) +
			numberField(
				'usage.ns.tran_5h',
				'tk-ns-5h',
				'1000',
				pick(draft.windowCap, win.tran_khai),
				'usage.ns.ph_tran_5h',
			) +
			'</div>' +
			checkbox(
				'tk-ns-phanh',
				checkedAttr(draft.autoBrake, budget.tu_phanh),
				T('usage.ns.tu_phanh'),
			) +
			checkbox(
				'tk-ns-tuan',
				checkedAttr(draft.weeklyReport, !!ov.bao_cao_tuan),
				T('usage.ns.bao_cao_tuan'),
			) +
			// Keeps a Claude Code chat's prompt cache warm over a short break (server/cache_keepwarm.py).
			// The (i) sits next to the label because a button inside a label is invalid markup.
			'<div class="kw-row">' +
			checkbox('tk-kw', (view.keepWarm || {}).enabled ? ' checked' : '', T('usage.kw.label')) +
			infoBtn() +
			'</div>' +
			infoBody(esc(T('usage.kw.hint'))) +
			'<div class="acts"><button class="save" data-act="ns-luu">' +
			T('common.save') +
			'</button>' +
			'<button class="tk-mini" data-act="ns">' +
			T('common.cancel') +
			'</button>' +
			infoBtn() +
			'</div>' +
			infoBody(T('usage.ns.hint', { nen: '<b>' + T('usage.ns.viec_nen') + '</b>' })) +
			'</div>'
		);
	}

	// ===== Last 24 hours =====
	// Three questions the daily view cannot answer:
	//   1. Is the 5-hour window rising or falling? Plans block on a sliding window, so the line
	//      and a reference mark show how close the cap is.
	//   2. Which hour this morning burned tokens? The daily chart folds a day into one column.
	//   3. Which hours are busy and which are quiet, so background work can move to quiet ones.
	// There is no official "% of plan" here: Naota never reads the plan's login token, so the mark
	// is either the cap the user entered or the highest level ever reached, and it says which.
	function last24hHtml() {
		const data = view.hourly;
		if (!data || !data.gio_24 || !data.gio_24.length) return '';
		const dayTotal = data.gio_24.reduce((sum, hour) => sum + (hour.total || 0), 0);
		return (
			'<div class="tk-sec">' +
			T('usage.gio.sec') +
			'</div><div class="tg-grid">' +
			'<div class="tg-card">' +
			windowChartHtml(data) +
			'</div>' +
			'<div class="tg-card">' +
			hourlyBarsHtml(data, dayTotal) +
			'</div>' +
			'<div class="tg-card tg-full">' +
			heatmapHtml(data.nhiet_7 || {}) +
			'</div></div>'
		);
	}

	const hourLabel = (hour) => hour + 'h';

	// X axis under an hourly chart: a label every six hours and on the last point.
	function hourAxis(points) {
		const last = points.length - 1;
		const spans = points.map(
			(point, i) => '<span>' + (i % 6 === 0 || i === last ? hourLabel(point.gio) : '') + '</span>',
		);
		return '<div class="tg-x">' + spans.join('') + '</div>';
	}

	const PLOT_W = 600;
	const PLOT_H = 160;

	function windowChartHtml(data) {
		const series = data.cua_so || [];
		const mark = (data.moc && data.moc.tokens) || 0;
		const peak = Math.max.apply(null, series.map((p) => p.tokens || 0).concat([mark, 1]));
		const top = peak * 1.1;
		const W = PLOT_W;
		const H = PLOT_H;
		const coords = series.map((p, i) => [
			(i / Math.max(1, series.length - 1)) * W,
			H - ((p.tokens || 0) / top) * H,
		]);
		const line = coords
			.map((xy, i) => (i ? 'L' : 'M') + xy[0].toFixed(1) + ' ' + xy[1].toFixed(1))
			.join(' ');
		const area = line + ' L' + W + ' ' + H + ' L0 ' + H + ' Z';
		const latest = series.length ? series[series.length - 1].tokens || 0 : 0;
		const ratio = mark ? latest / mark : 0;
		const tone = mark ? levelClass(ratio) : '';
		const markTop = mark ? ((H - (mark / top) * H) / H) * 100 : 0;
		const markName =
			data.moc && data.moc.loai === 'tran' ? T('usage.gio.moc_tran') : T('usage.gio.moc_dinh');
		const hoverCells = series
			.map(
				(p) =>
					'<div title="' +
					esc(hourLabel(p.gio) + ': ' + fTok(p.tokens) + ' ' + T('usage.gio.trong_5h')) +
					'"></div>',
			)
			.join('');
		const end = coords.length ? coords[coords.length - 1] : [W, H];
		const percent = Math.round(ratio * 100);
		let verdict;
		if (!mark) verdict = T('usage.gio.cs_chua_moc');
		else verdict = T(ratio >= 0.9 ? 'usage.gio.cs_sat' : 'usage.gio.cs_on', { pc: percent });
		return (
			'<div class="tg-h"><span>' +
			T('usage.gio.cs_tieu_de') +
			'</span>' +
			'<b class="tg-now ' +
			tone +
			'">' +
			fTok(latest) +
			(mark ? ' · ' + percent + '%' : '') +
			'</b></div>' +
			'<div class="tg-plot">' +
			'<div class="tg-y"><span style="top:0">' +
			fTok(top) +
			'</span><span style="top:50%">' +
			fTok(top / 2) +
			'</span><span style="top:100%">0</span></div>' +
			'<div class="tg-box"><svg viewBox="0 0 ' +
			W +
			' ' +
			H +
			'" preserveAspectRatio="none" aria-hidden="true">' +
			'<path class="tg-area ' +
			tone +
			'" d="' +
			area +
			'"/><path class="tg-line ' +
			tone +
			'" d="' +
			line +
			'"/></svg>' +
			'<span class="tg-dot ' +
			tone +
			'" style="left:' +
			(end[0] / W) * 100 +
			'%;top:' +
			(end[1] / H) * 100 +
			'%"></span>' +
			(mark
				? '<div class="tg-moc" style="top:' +
					markTop +
					'%"><span>' +
					esc(markName) +
					' ' +
					fTok(mark) +
					'</span></div>'
				: '') +
			'<div class="tg-hover">' +
			hoverCells +
			'</div></div></div>' +
			hourAxis(series) +
			'<div class="tg-s">' +
			verdict +
			'</div>'
		);
	}

	// One coloured slice of a stacked column; nothing for an empty value.
	function stackSlice(value, max, color, cls) {
		if (!(value > 0)) return '';
		return (
			'<div ' +
			(cls ? 'class="' + cls + '" ' : '') +
			'style="height:' +
			(value / max) * 100 +
			'%;background:' +
			color +
			'"></div>'
		);
	}
	function engineStack(point, max, cls) {
		return ['claude', 'codex', 'api']
			.map((engine) => stackSlice(point[engine], max, ENGINE_COLORS[engine], cls))
			.join('');
	}

	function hourlyBarsHtml(data, dayTotal) {
		const hours = data.gio_24 || [];
		const max = Math.max.apply(null, hours.map((h) => h.total || 0).concat([1]));
		const columns = hours
			.map((h) => {
				const tip =
					hourLabel(h.gio) +
					': ' +
					fTok(h.total) +
					' token · ' +
					T('usage.gio.luot', { count: h.turns || 0 });
				return '<div class="tg-col" title="' + esc(tip) + '">' + engineStack(h, max) + '</div>';
			})
			.join('');
		let busiest = {};
		for (const h of hours) if ((h.total || 0) > (busiest.total || 0)) busiest = h;
		const caption = busiest.total
			? T('usage.gio.g24_dinh', { gio: hourLabel(busiest.gio), tok: fTok(busiest.total) })
			: T('usage.gio.g24_trong');
		return (
			'<div class="tg-h"><span>' +
			T('usage.gio.g24_tieu_de') +
			'</span><b>' +
			fTok(dayTotal) +
			'</b></div>' +
			'<div class="tg-bars">' +
			columns +
			'</div>' +
			hourAxis(hours) +
			'<div class="tg-s">' +
			caption +
			'</div>'
		);
	}

	/** Start and end hour of the `length`-hour stretch (wrapping past midnight) with the largest
	 *  total when `largest`, the smallest otherwise. The earliest start wins ties. */
	function bestHourSpan(perHour, length, largest) {
		let bestSum = null;
		let bestStart = 0;
		for (let start = 0; start < 24; start++) {
			let sum = 0;
			for (let step = 0; step < length; step++) sum += perHour[(start + step) % 24] || 0;
			const better = bestSum === null || (largest ? sum > bestSum : sum < bestSum);
			if (better) {
				bestSum = sum;
				bestStart = start;
			}
		}
		return { tu: bestStart, den: (bestStart + length) % 24, tong: bestSum };
	}

	function heatmapHtml(heat) {
		const perHour = heat.tb_moi_gio || [];
		const max = Math.max.apply(null, perHour.concat([1]));
		const cells = perHour
			.map((value, hour) => {
				const shade = value ? Math.min(4, 1 + Math.floor((value / max) * 3.999)) : 0;
				const tip = hourLabel(hour) + ': ' + T('usage.gio.nhiet_tip', { tok: fTok(value) });
				return (
					'<div class="tg-o l' +
					shade +
					'" title="' +
					esc(tip) +
					'"><span>' +
					hour +
					'</span></div>'
				);
			})
			.join('');
		let sentence = T('usage.gio.nhiet_chua');
		if (heat.so_ngay) {
			const span = (s) => hourLabel(s.tu) + '-' + hourLabel(s.den);
			sentence = T('usage.gio.nhiet_cau', {
				cao: span(bestHourSpan(perHour, 3, true)),
				vang: span(bestHourSpan(perHour, 4, false)),
				so: heat.so_ngay,
			});
		}
		const legend =
			T('usage.gio.it') +
			' <i class="l1"></i><i class="l2"></i><i class="l3"></i><i class="l4"></i> ' +
			T('usage.gio.nhieu');
		return (
			'<div class="tg-h"><span>' +
			T('usage.gio.nhiet_tieu_de') +
			'</span>' +
			'<span class="tg-thang">' +
			legend +
			'</span></div>' +
			'<div class="tg-heat">' +
			cells +
			'</div>' +
			'<div class="tg-s">' +
			esc(sentence) +
			'</div>'
		);
	}

	function statCard(label, value, sub, accent, extra) {
		return (
			'<div class="tk-card' +
			(accent ? ' accent' : '') +
			'"><div class="k">' +
			esc(label) +
			(extra || '') +
			'</div><div class="v">' +
			value +
			'</div><div class="s">' +
			(sub || '') +
			'</div></div>'
		);
	}

	const emptyNote = () =>
		'<div style="color:var(--text3);font-size:13px">' + T('usage.chua_du_lieu') + '</div>';
	const rightTh = (text) => '<th style="text-align:right">' + text + '</th>';

	function barRows(items, names, colorOf) {
		if (!items || !items.length) return emptyNote();
		const max =
			Math.max.apply(
				null,
				items.map((it) => it.tokens),
			) || 1;
		const rows = items.map((it) => {
			const label = (names && names[it.key]) || shortModel(it.key) || it.key;
			const width = Math.max(2, Math.round((it.tokens / max) * 100));
			const color = colorOf ? colorOf(it.key) : 'var(--accent)';
			return (
				'<div class="row"><div class="lab" title="' +
				esc(label) +
				'">' +
				esc(label) +
				'</div>' +
				'<div class="track"><div class="fill" style="width:' +
				width +
				'%;background:' +
				color +
				'"></div></div>' +
				'<div class="val">' +
				fTok(it.tokens) +
				'</div></div>'
			);
		});
		return '<div class="tk-blist">' + rows.join('') + '</div>';
	}

	// The "biggest spenders" table carries an action button: a table to look at tells you what is
	// expensive but leaves you to find the setting, and most people never go.
	function topTable(items, header, actionFor) {
		if (!items || !items.length) return emptyNote();
		const body = items
			.slice(0, 8)
			.map((it) => {
				const cost = it.cost > 0 ? fCost(it.cost) : '-';
				const action = actionFor ? '<td class="act">' + actionFor(it) + '</td>' : '';
				return (
					'<tr><td>' +
					esc(shortModel(it.key) || it.key) +
					'</td><td class="num">' +
					fTok(it.tokens) +
					'</td><td class="num">' +
					cost +
					'</td>' +
					action +
					'</tr>'
				);
			})
			.join('');
		return (
			'<table class="tk-tbl"><thead><tr><th>' +
			esc(header) +
			'</th>' +
			rightTh('Token') +
			rightTh(T('usage.th.quy_doi')) +
			(actionFor ? '<th></th>' : '') +
			'</tr></thead><tbody>' +
			body +
			'</tbody></table>'
		);
	}

	function brainTable(items) {
		if (!items || !items.length) return emptyNote();
		const body = items
			.slice(0, 8)
			.map(
				(it) =>
					'<tr><td>' +
					esc(it.key) +
					'</td><td class="num">' +
					fTok(it.tokens) +
					'</td><td class="num">' +
					(it.sessions || 0) +
					'</td></tr>',
			)
			.join('');
		return (
			'<table class="tk-tbl"><thead><tr><th>' +
			T('usage.th.brain') +
			'</th>' +
			rightTh('Token') +
			rightTh(T('usage.th.phien')) +
			'</tr></thead><tbody>' +
			body +
			'</tbody></table>'
		);
	}

	// Enabled loops with an off switch right here. This is the one action on the page that is
	// both worth doing and clearly doable: background work spends tokens while nobody watches, and
	// switching a loop off is reversed with one click.
	function loopsHtml() {
		const data = view.loops;
		if (!data || !(data.brains || []).length) return '';
		const all = [];
		for (const brain of data.brains || []) {
			for (const loop of brain.loops || []) {
				all.push({
					brainPath: brain.path,
					brainName: brain.name,
					slug: loop.slug,
					name: loop.name || loop.slug,
					on: !!loop.enabled,
					every: loop.interval_min || 0,
					mode: loop.mode || '',
				});
			}
		}
		if (!all.length) return '';
		// Enabled first; the sort is stable, so each group keeps its brain order.
		all.sort((a, b) => (b.on ? 1 : 0) - (a.on ? 1 : 0));
		const rows = all
			.slice(0, 8)
			.map((loop) => {
				const meta =
					esc(loop.brainName || '') +
					(loop.every ? ' · ' + T('usage.loop.moi_phut', { count: loop.every }) : '') +
					(loop.mode ? ' · ' + esc(loop.mode) : '');
				return (
					'<tr><td>' +
					esc(loop.name) +
					'<div style="font-size:11px;color:var(--text3)">' +
					meta +
					'</div></td>' +
					'<td class="num">' +
					T(loop.on ? 'usage.loop.on' : 'usage.loop.off') +
					'</td>' +
					'<td class="act"><button class="tk-go' +
					(loop.on ? ' on' : '') +
					'" data-loop="' +
					esc(loop.slug) +
					'" data-brain="' +
					esc(loop.brainPath) +
					'">' +
					T(loop.on ? 'usage.loop.btn_tat' : 'usage.loop.btn_bat') +
					'</button></td></tr>'
				);
			})
			.join('');
		return (
			'<div class="tk-sec">' +
			T('usage.sec.viec_nen') +
			'</div>' +
			'<table class="tk-tbl"><thead><tr><th>Loop</th>' +
			rightTh(T('usage.th.trang_thai')) +
			'<th></th></tr></thead><tbody>' +
			rows +
			'</tbody></table>'
		);
	}

	// Engines are compared by tokens per turn and kind of work. Totals do not compare: an engine
	// that runs more work naturally spends more.
	function engineRateHtml() {
		const ov = view.overview;
		if (!ov || !(ov.nhip_engine || []).length) return '';
		const activities = activityNames();
		const rows = ov.nhip_engine
			.slice(0, 6)
			.map((r) => {
				const perTurnCost = r.cost_moi_luot > 0 ? '$' + (+r.cost_moi_luot).toFixed(3) : '-';
				return (
					'<tr><td>' +
					esc(ENGINE_NAMES[r.provider] || r.provider) +
					'</td>' +
					'<td>' +
					esc(activities[r.activity] || r.activity) +
					'</td>' +
					'<td class="num">' +
					fTok(r.moi_luot) +
					'</td>' +
					'<td class="num">' +
					(r.turns || 0) +
					'</td>' +
					'<td class="num">' +
					perTurnCost +
					'</td></tr>'
				);
			})
			.join('');
		return (
			'<div class="tk-sec">' +
			T('usage.sec.engine') +
			'</div>' +
			'<table class="tk-tbl"><thead><tr><th>' +
			T('usage.th.bo_nao') +
			'</th>' +
			'<th>' +
			T('usage.th.viec') +
			'</th>' +
			rightTh(T('usage.th.token_luot')) +
			rightTh(T('usage.th.luot')) +
			rightTh(T('usage.th.quy_doi_luot')) +
			'</tr></thead><tbody>' +
			rows +
			'</tbody></table>'
		);
	}

	// Claude input tokens paid for nothing, by cause (server/usage_waste.py): cache rebuilt after
	// a long pause, cache rebuilt after a model switch, and the share spent on very long contexts.
	// Hidden when there were no Claude requests.
	function wasteTableHtml(waste) {
		if (!waste || !waste.requests) return '';
		const causes = [
			['usage.waste.cold', waste.cold],
			['usage.waste.model_switch', waste.model_switch],
			['usage.waste.long', waste.long],
		];
		const rows = causes
			.map(([labelKey, bucket]) => {
				const b = bucket || {};
				return (
					'<tr><td>' +
					esc(T(labelKey)) +
					'</td>' +
					'<td class="num">' +
					(b.count || 0).toLocaleString(LOC()) +
					'</td>' +
					'<td class="num">' +
					fTok(b.tokens || 0) +
					'</td>' +
					'<td class="num">' +
					(+(b.pct || 0)).toFixed(1) +
					'%</td></tr>'
				);
			})
			.join('');
		return (
			'<div class="tk-sec">' +
			T('usage.sec.waste') +
			infoBtn() +
			'</div>' +
			infoBody(esc(T('usage.waste.hint'))) +
			'<table class="tk-tbl"><thead><tr><th>' +
			T('usage.th.nguyen_nhan') +
			'</th>' +
			rightTh(T('usage.th.lan')) +
			rightTh('Token') +
			rightTh(T('usage.th.ty_le_vao')) +
			'</tr></thead><tbody>' +
			rows +
			'</tbody></table>'
		);
	}

	function filterBarHtml() {
		const periodSelect =
			'<select class="tk-sel" data-period-sel aria-label="' +
			esc(T('usage.ky.chon')) +
			'">' +
			periodOptions()
				.map(
					([id, label]) =>
						'<option value="' +
						id +
						'"' +
						(id === view.period ? ' selected' : '') +
						'>' +
						esc(label) +
						'</option>',
				)
				.join('') +
			'</select>';
		const providerButtons = providerOptions()
			.map(
				([id, label]) =>
					'<button class="' +
					(id === view.provider ? 'on' : '') +
					'" data-prov="' +
					id +
					'">' +
					esc(label) +
					'</button>',
			)
			.join('');
		return (
			'<div class="tk-bar1">' +
			periodSelect +
			'<div class="tk-seg">' +
			providerButtons +
			'</div>' +
			'<button class="tk-refresh" data-act="refresh">' +
			(view.scanning ? T('usage.dang_quet') : T('noti.refresh')) +
			'</button></div>'
		);
	}

	function statCardsHtml(kpi, ov) {
		let change = T('usage.ky_truoc_trong');
		if (kpi.delta_pct != null) {
			const rising = kpi.delta_pct >= 0;
			change =
				'<span class="' +
				(rising ? 'tk-up' : 'tk-down') +
				'">' +
				(rising ? '▲' : '▼') +
				' ' +
				Math.abs(kpi.delta_pct) +
				'%</span> ' +
				T('usage.vs_ky_truoc');
		}
		const cache = ov.cache || {};
		const forecast = ov.du_bao || {};
		return (
			'<div class="tk-cards">' +
			statCard(T('usage.card.tong_token'), fTok(kpi.tokens), change, true, infoBtn()) +
			statCard(
				T('usage.card.so_luot'),
				(kpi.turns || 0).toLocaleString(LOC()),
				T('usage.token_moi_luot', { n: fTok(kpi.avg_per_turn) }),
			) +
			statCard(
				T('usage.card.cache'),
				fCost(cache.usd),
				T('usage.card.cache_sub', { pc: pct(cache.ty_le) }),
			) +
			statCard(
				T('usage.card.phien'),
				kpi.sessions || 0,
				T('usage.card.phien_sub', { n: fTok(kpi.avg_per_session) }),
			) +
			(forecast.co
				? statCard(
						T('usage.card.du_bao'),
						fTok(forecast.tokens),
						T('usage.card.con_ngay', { count: forecast.con_ngay || 0 }),
					)
				: '') +
			'</div>'
		);
	}

	// Daily stacked columns with a marker row under the axis. Without the markers, next month the
	// chart is a step nobody can explain.
	function dailyChartHtml(days, markers) {
		if (!days.length) return '';
		const markersByDay = {};
		for (const m of markers) (markersByDay[m.day] = markersByDay[m.day] || []).push(m);
		const max =
			Math.max.apply(
				null,
				days.map((d) => d.total),
			) || 1;
		const count = days.length;
		const columns = days
			.map((d) => {
				const tip = T('usage.chart.tip', { ngay: d.day, tok: fTok(d.total), count: d.turns || 0 });
				return (
					'<div class="tk-col" title="' +
					esc(tip) +
					'">' +
					engineStack(d, max, 'tk-seg2') +
					'</div>'
				);
			})
			.join('');
		// Long periods thin the labels out, otherwise thirty numbers run together.
		let labelEvery = 1;
		if (count > 120) labelEvery = 30;
		else if (count > 62) labelEvery = 14;
		else if (count > 31) labelEvery = 7;
		else if (count > 16) labelEvery = 3;
		// More than two months: day numbers mean nothing, so each month's first day carries the month
		// name (every other month over a year, or twelve labels collide on a phone).
		const monthEvery = count > 200 ? 2 : 1;
		const monthName = (day, forceFirst) => {
			const month = +day.slice(5, 7);
			const startsMonth = day.slice(8) === '01' && !((month - 1) % monthEvery);
			if (!forceFirst && !startsMonth) return '';
			try {
				return new Date(+day.slice(0, 4), month - 1, 1).toLocaleDateString(LOC(), {
					month: 'short',
				});
			} catch (e) {
				return String(month);
			}
		};
		const labels = days
			.map((d, i) => {
				let text;
				if (count > 62) {
					// The first column always names its month, so a period starting mid-month says which.
					text = monthName(d.day, i === 0 && +d.day.slice(8) < 20);
				} else {
					text = i % labelEvery === 0 || i === count - 1 ? String(+d.day.slice(8)) : '';
				}
				return '<div class="tk-x">' + esc(text) + '</div>';
			})
			.join('');
		const markerCells = days
			.map((d) => {
				const list = markersByDay[d.day];
				if (!list || !list.length) return '<div class="tk-m"></div>';
				const names = list.map((m) => m.nhan || m.loai).join(' · ');
				return (
					'<div class="tk-m" title="' +
					esc(d.day + ': ' + names) +
					'">' +
					ic(MARKER_ICONS[list[0].loai] || 'info', { cls: 'ic-sm ic-accent' }) +
					'</div>'
				);
			})
			.join('');
		// Long periods: the chart, label and marker rows all shrink their columns and gaps together,
		// otherwise they drift apart.
		const rowOpen = (cls) =>
			'<div class="' +
			cls +
			(count > 45 ? ' tk-dai" style="gap:' + (count > 120 ? 0 : 1) + 'px"' : '"') +
			'>';
		const dot = (engine, name) =>
			'<span><span class="tk-dot" style="background:' +
			ENGINE_COLORS[engine] +
			'"></span>' +
			name +
			'</span>';
		const legend =
			'<div class="tk-legend">' +
			dot('claude', 'Claude') +
			dot('codex', 'ChatGPT') +
			dot('api', 'API') +
			'<span>' +
			ic('zap', { cls: 'ic-sm ic-accent' }) +
			' ' +
			T('usage.legend.doi_muc') +
			' · ' +
			ic('brain', { cls: 'ic-sm ic-accent' }) +
			' ' +
			T('usage.legend.doi_nao') +
			'</span></div>';
		return (
			'<div class="tk-sec">' +
			T('usage.sec.theo_ngay') +
			'</div>' +
			rowOpen('tk-chart') +
			columns +
			'</div>' +
			rowOpen('tk-xrow') +
			labels +
			'</div>' +
			rowOpen('tk-mrow') +
			markerCells +
			'</div>' +
			legend
		);
	}

	function breakdownHtml(summary) {
		const section = (title) => '<div class="tk-sec">' + title + '</div>';
		const accent = () => 'var(--accent)';
		return (
			'<div class="tk-grid">' +
			'<div>' +
			section(T('usage.sec.nguon_tieu')) +
			barRows(summary.by_source, sourceNames(), accent) +
			section(T('usage.sec.hoat_dong')) +
			barRows(summary.by_activity, activityNames(), () => 'var(--link-ink)') +
			'</div>' +
			'<div>' +
			section('Provider') +
			barRows(summary.by_provider, ENGINE_NAMES, (key) => ENGINE_COLORS[key] || 'var(--accent)') +
			'</div>' +
			'</div>' +
			'<div class="tk-grid" style="margin-top:6px">' +
			'<div>' +
			section(T('usage.sec.model_ngon')) +
			topTable(
				summary.by_model,
				'Model',
				() => '<button class="tk-go" data-goto="models">' + T('usage.btn_doi_model') + '</button>',
			) +
			'</div>' +
			'<div>' +
			section(T('usage.sec.brain_ngon')) +
			brainTable(summary.by_project) +
			'</div>' +
			'</div>'
		);
	}

	function insightsHtml(insights) {
		if (!insights || !insights.length) return '';
		const items = insights.map((item) => {
			const warn = item.level === 'warn';
			const icon = warn
				? ic('triangle-alert', { cls: 'ic-warn' })
				: ic('lightbulb', { cls: 'ic-accent' });
			return (
				'<div class="item ' +
				(warn ? 'warn' : 'info') +
				'"><div class="ico">' +
				icon +
				'</div>' +
				'<div><div class="t">' +
				esc(item.title) +
				'</div><div class="d">' +
				esc(item.detail) +
				'</div></div></div>'
			);
		});
		return (
			'<div class="tk-sec">' +
			T('usage.sec.de_xuat') +
			'</div><div class="tk-ins">' +
			items.join('') +
			'</div>'
		);
	}

	function drawPage(summary, insights) {
		const root = view.root;
		if (!root) return;
		const ov = view.overview || {};
		const actions =
			'<div class="tk-act">' +
			cashTile() +
			capTile() +
			savingTile() +
			'</div>' +
			(view.budgetToast || '') +
			budgetFormHtml();
		// What the totals include and the two kinds of money: behind the (i) on the total-token card.
		const totalsNote = infoBody(
			T('usage.note', {
				tong: T('usage.card.tong_token'),
				cache: T('usage.card.cache'),
				tien_mat: '<b>' + T('usage.note_tien_mat') + '</b>',
				quy_doi: '<b>' + T('usage.note_quy_doi') + '</b>',
			}),
		);
		// The level strip stays above every number on purpose.
		const parts = [
			levelStripHtml(view.levels),
			filterBarHtml(),
			summaryHtml(),
			actions,
			last24hHtml(),
			statCardsHtml(summary.kpi || {}, ov),
			totalsNote,
			dailyChartHtml(summary.timeseries || [], ov.moc || []),
			wasteTableHtml(summary.waste),
			breakdownHtml(summary),
			loopsHtml(),
			engineRateHtml(),
			insightsHtml(insights),
		];
		root.innerHTML = '<div class="tk-wrap">' + parts.join('') + '</div>';
		// A toast is shown once. Kept around, "switched to Optimal" would follow the user through
		// every period change and refresh until F5, describing something from ten minutes ago.
		view.levelToast = '';
		view.budgetToast = '';
		wirePage();
		wireLevelPicker();
	}

	function postBudget(root, saveButton) {
		saveButton.disabled = true;
		const value = (id) => {
			const input = root.querySelector('#' + id);
			return input ? input.value : '';
		};
		const flag = (id) => {
			const input = root.querySelector('#' + id);
			return input && input.checked ? '1' : '0';
		};
		const form = new FormData();
		// An empty box means "clear", so it goes out as "0": the server reads an empty string as
		// "leave unchanged", which lets saving one field keep the other three.
		form.append('gia_goi_thang_usd', value('tk-ns-goi') || '0');
		form.append('ngan_sach_thang_usd', value('tk-ns-tran') || '0');
		form.append('tran_5h', value('tk-ns-5h') || '0');
		form.append('tu_phanh', flag('tk-ns-phanh'));
		form.append('bao_cao_tuan', flag('tk-ns-tuan') === '1' ? 'auto' : 'off');
		const failed = (detail) => {
			view.budgetToast = toastHtml('err', T('usage.ns.err') + ' ' + esc(detail));
			saveButton.disabled = false;
			fetchAndPaint(false);
		};
		fetch('/usage/ngan-sach', { method: 'POST', body: form })
			.then((res) => res.json().then((body) => ({ ok: res.ok, j: body || {} })))
			.then((res) => {
				// Closing the form quietly on a refusal is the worst failure: the user believes a cap
				// exists that does not. An expired session answers 401 with a JSON body, so `res.ok`
				// has to be checked, not only the body.
				if (!res.ok || res.j.ok === false) {
					failed(res.j.error || T('usage.ns.err_tu_choi'));
					return;
				}
				// The server lists what will not work the way the user expects (no report channel,
				// auto-brake off). Swallowing that would reassure them about something that never runs.
				const warnings = (res.j.canh_bao || []).join(' ');
				view.budgetToast = warnings ? toastHtml('', esc(warnings)) : '';
				view.budgetOpen = false;
				view.budgetDraft = null;
				fetchAndPaint(false);
			})
			.catch((err) => failed(err && err.message ? err.message : err));
	}

	function wirePage() {
		const root = view.root;
		if (!root) return;
		const each = (selector, fn) => root.querySelectorAll(selector).forEach(fn);

		const periodSelect = root.querySelector('[data-period-sel]');
		if (periodSelect) {
			periodSelect.onchange = () => {
				view.period = periodSelect.value;
				fetchAndPaint(false);
			};
		}
		each('[data-prov]', (button) => {
			button.onclick = () => {
				view.provider = button.getAttribute('data-prov');
				fetchAndPaint(false);
			};
		});
		each('[data-goto]', (button) => {
			button.onclick = () => {
				try {
					Alpine.store('nav').go(button.getAttribute('data-goto'));
				} catch (e) {
					/* navigation store not ready yet */
				}
			};
		});
		each('[data-act="ns"]', (button) => {
			button.onclick = () => {
				view.budgetOpen = !view.budgetOpen;
				if (!view.budgetOpen) view.budgetDraft = null; // closing drops whatever was half typed
				fetchAndPaint(false);
			};
		});
		const keepWarm = root.querySelector('#tk-kw');
		if (keepWarm) {
			keepWarm.onchange = () => {
				fetch('/cache-keepwarm', {
					method: 'POST',
					headers: { 'Content-Type': 'application/json' },
					body: JSON.stringify({ enabled: keepWarm.checked }),
				})
					.then(okJson)
					.then((reply) => {
						view.keepWarm = Object.assign({}, view.keepWarm || {}, {
							enabled: !!(reply && reply.enabled),
						});
					})
					.catch(() => {
						keepWarm.checked = !keepWarm.checked;
					});
			};
		}
		const save = root.querySelector('[data-act="ns-luu"]');
		if (save) save.onclick = () => postBudget(root, save);
		each('[data-loop]', (button) => {
			button.onclick = () => {
				button.disabled = true;
				const form = new FormData();
				form.append('slug', button.getAttribute('data-loop'));
				form.append('brain', button.getAttribute('data-brain'));
				fetch('/loops/toggle', { method: 'POST', body: form })
					.then((res) => res.json())
					.then(() => loadLoops(true))
					.then(() => fetchAndPaint(false))
					.catch(() => {
						button.disabled = false;
					});
			};
		});
		const refresh = root.querySelector('[data-act="refresh"]');
		if (refresh) {
			refresh.onclick = () => {
				if (view.scanning) return;
				view.scanning = true;
				refresh.textContent = T('usage.dang_quet');
				const finish = () => {
					view.scanning = false;
					fetchAndPaint(false);
				};
				fetch('/usage/refresh', { method: 'POST' })
					.then((res) => res.json())
					.then(finish)
					.catch(finish);
			};
		}
	}

	// Labels come from window.t() at draw time, so a language switch needs a redraw, but only
	// while the page is actually on screen (no fetches for a closed page).
	window.addEventListener('naota:i18n', () => {
		const root = view.root;
		if (root && root.isConnected) fetchAndPaint(false);
	});

	window.NaotaUsage = { render: render };
})();
