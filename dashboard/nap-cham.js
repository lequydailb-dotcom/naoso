// nap-cham.js: nạp code của một trang lúc cần tới.
//
// Đo thật: khi mở app, 72% JS được tải và đọc mà không chạy, vì đó là code của các trang khác (Nhóm,
// Hội thoại, Chatbot, Store, Thống kê, Webhook...). Các file LỚN chỉ một trang dùng không còn nằm
// trong index.html; danh sách của chúng ở khối <script id="naota-lazy"> (máy chủ gắn khoá ?v= như
// mọi file khác).
//
// CSS riêng của trang (inbox-v5.css, inbox-compact.css của Hội thoại) đi chung nhóm, đứng trước JS,
// và trang chỉ vẽ khi nó đã áp xong. Nó nạp sau style.css/console.css, đúng chỗ cũ cuối index.html,
// nên thứ tự ưu tiên của kiểu không đổi.
//
// Có hai đường nạp, để không chỗ nào gặp "module chưa sẵn sàng":
// - TRANG: renderPage trong console.js chờ `NaotaNapCham.cho(nhóm)` rồi mới vẽ. Chỗ gọi chéo (thông
//   báo mở một nhóm Teams, nút Store ở trang Cộng sự...) cũng chờ đúng nhóm mình cần.
// - NỀN: trang mở xong và rảnh thì nạp dần mọi nhóm còn lại. Nên thường lúc người dùng bấm sang
//   trang khác thì code đã có sẵn, chỉ là nó không còn chặn lúc mở app.
//
// File trong nhóm chạy ĐÚNG thứ tự khai (nhóm sau dựa được vào nhóm trước). Một file hỏng thì nhóm
// vẫn báo xong để trang tự hiện câu "chưa sẵn sàng" như cũ, không bị treo.
(() => {
	'use strict';

	let groups = null; // tên nhóm -> [url]
	const fileLoads = {}; // url -> Promise
	const groupLoads = {}; // tên nhóm -> Promise
	const finished = {}; // tên nhóm -> true khi mọi file đã chạy

	function table() {
		if (groups) return groups;
		try {
			groups = JSON.parse(document.getElementById('naota-lazy').textContent || '{}');
		} catch (_bad) {
			groups = {};
		}
		return groups;
	}

	// .css thành <link> (báo xong khi kiểu đã áp, để trang không vẽ lúc chưa có kiểu); .js thành <script>.
	function loadFile(url) {
		if (!fileLoads[url]) {
			fileLoads[url] = new Promise((resolve) => {
				const isCss = /\.css(\?|$)/.test(url);
				const el = document.createElement(isCss ? 'link' : 'script');
				if (isCss) {
					el.rel = 'stylesheet';
					el.href = url;
				} else {
					el.src = url;
					el.async = false;
				}
				el.onload = () => resolve(true);
				el.onerror = () => {
					delete fileLoads[url];
					resolve(false);
				};
				(isCss ? document.head : document.body).appendChild(el);
			});
		}
		return fileLoads[url];
	}

	// Nạp một nhóm (hay một mảng nhóm); Promise xong khi mọi file đã chạy. Mọi file của nhóm được xin
	// CÙNG LÚC: trước đây file nào cũng chờ file trước, nên trang năm file tốn năm lượt đi về nối nhau
	// (qua Cloudflare dễ tới một giây). Thứ tự chạy vẫn giữ: thẻ script chèn theo thứ tự khai với
	// async=false thì trình duyệt tải song song nhưng chạy đúng thứ tự chèn. CSS vẫn vào trước.
	function cho(ten) {
		if (Array.isArray(ten)) return Promise.all(ten.map(cho));
		const urls = table()[ten];
		if (!urls) return Promise.resolve(false);
		if (!groupLoads[ten]) {
			groupLoads[ten] = Promise.all(urls.map(loadFile)).then(() => {
				finished[ten] = true;
				return true;
			});
		}
		return groupLoads[ten];
	}

	function daXong(ten) {
		if (Array.isArray(ten)) return ten.every(daXong);
		return Boolean(finished[ten]) || !table()[ten];
	}

	// Nạp nhóm rồi gọi fn, cho chỗ gọi chéo sang module của trang khác (bấm thông báo, nút Store...).
	// Nhóm đã có thì gọi NGAY trong cú bấm, để việc trình duyệt chỉ cho làm trong cú bấm (mở cửa sổ,
	// chọn file) vẫn chạy được.
	function goi(ten, fn) {
		if (!daXong(ten)) return cho(ten).then(() => fn());
		try {
			return Promise.resolve(fn());
		} catch (error) {
			return Promise.reject(error);
		}
	}

	// Trang hay mở nhất được nạp nền trước; trước đây trang Công việc là nhóm cuối cùng.
	const UU_TIEN = ['congviec', 'teams', 'nhiemvu', 'hoithoai'];
	const rank = (name) => {
		const at = UU_TIEN.indexOf(name);
		return at < 0 ? 99 : at;
	};

	function loadAllInBackground() {
		const order = Object.keys(table()).sort((a, b) => rank(a) - rank(b));
		order.reduce((previous, name) => previous.then(() => cho(name)), Promise.resolve());
	}

	function scheduleBackground() {
		const start = () =>
			setTimeout(() => {
				(window.requestIdleCallback || setTimeout)(loadAllInBackground, { timeout: 4000 });
			}, 600);
		if (document.readyState === 'complete') start();
		else window.addEventListener('load', start);
	}

	window.NaotaNapCham = { cho, goi, daXong, nhom: () => table() };
	scheduleBackground();
})();
