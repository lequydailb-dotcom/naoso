// brain-view.js: nút điều khiển các lớp thông tin phủ trên bộ não.
// Nút mắt chỉ ẩn nhãn thư mục/% và thanh Agents/Skills/Workflows; đồ thị và trạng thái vẫn còn.
(() => {
	const STORAGE_KEY = 'naota.brainOverlaysHidden';
	const HIDDEN_CLASS = 'brain-overlays-hidden';
	const tr = (key) => window.t(key);

	function storedHidden() {
		try {
			return localStorage.getItem(STORAGE_KEY) === '1';
		} catch (_blocked) {
			return false;
		}
	}

	function remember(hidden) {
		try {
			localStorage.setItem(STORAGE_KEY, hidden ? '1' : '0');
		} catch (_blocked) {
			// trình duyệt chặn bộ nhớ thì chỉ không nhớ được thôi
		}
	}

	function setupOverlayToggle(root, button) {
		const show = (hidden, persist) => {
			root.classList.toggle(HIDDEN_CLASS, hidden);
			button.setAttribute('aria-pressed', String(hidden));
			button.setAttribute(
				'aria-label',
				tr(hidden ? 'bview.overlay_show_aria' : 'orb.overlay_aria'),
			);
			button.title = tr(hidden ? 'bview.overlay_show_title' : 'orb.overlay_title');
			if (persist) remember(hidden);
		};
		const isHidden = () => root.classList.contains(HIDDEN_CLASS);

		show(storedHidden(), false);
		// Từ điển i18n tải bằng fetch, tức là về SAU DOMContentLoaded. Lần show() ở trên chạy ngay nên
		// window.t() lúc đó trả về chính cái khoá, và aria-label/title của nút mắt kẹt lại đúng chuỗi
		// "bview.overlay_show_aria". Nghe "naota:i18n" để ghi lại bằng chữ thật; sự kiện này cũng bắn
		// khi người dùng đổi ngôn ngữ giao diện.
		window.addEventListener('naota:i18n', () => show(isHidden(), false));
		button.addEventListener('click', () => show(!isHidden(), true));
		// Mở Naota ở nhiều tab thì các tab theo nhau.
		window.addEventListener('storage', (event) => {
			if (event.key === STORAGE_KEY) show(event.newValue === '1', false);
		});
	}

	// Nút timelapse "cuộc đời bộ não": chiếu lại các note mọc dần theo thời gian tạo.
	function setupTimelapse() {
		const button = document.getElementById('graphTimelapseBtn');
		if (!button) return;
		const markPlaying = (playing) => {
			button.classList.toggle('playing', Boolean(playing));
			button.setAttribute('aria-pressed', String(Boolean(playing)));
			button.title = tr(playing ? 'bview.timelapse_stop_title' : 'orb.timelapse_title');
		};

		button.addEventListener('click', () => {
			const graph = window.__naotaGraph;
			if (!graph || typeof graph.startTimelapse !== 'function') {
				button.title = tr('bview.graph_not_ready');
				return;
			}
			// Đang chạy thì dừng; sự kiện kết thúc sẽ tự trả nút về trạng thái nghỉ.
			if (graph.timelapseRunning) graph.stopTimelapse();
			else if (graph.startTimelapse()) markPlaying(true);
		});
		// Hết phim (hay bấm dừng) thì nút về nghỉ.
		window.addEventListener('naota-timelapse-end', () => markPlaying(false));
		// Cùng lý do với nút mắt: chú thích do JS ghi phải ghi lại khi từ điển về hay đổi ngôn ngữ.
		window.addEventListener('naota:i18n', () => markPlaying(button.classList.contains('playing')));
	}

	function init() {
		const root = document.querySelector('.hud-center');
		const button = document.getElementById('brainOverlayToggle');
		if (!root || !button) return;
		setupOverlayToggle(root, button);
		setupTimelapse();
	}

	if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
	else init();
})();
