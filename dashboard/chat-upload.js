// chat-upload.js: một lần POST /upload có tiến độ và phát hiện đứng hình, dùng chung cho chat chính
// và chat Team.
//
// Tách khỏi app.js (guiUpload) để chat Team hết chờ mãi một lần tải đã chết. Người dùng báo: "thi
// thoảng gửi ảnh hoặc file lên nó cứ bị quay mãi". fetch trơn không có tiến độ, và khi kết nối chết
// giữa chừng (Wi-Fi chuyển mạng, proxy giữ một socket đã chết) nó quay tới khi trình duyệt bỏ cuộc vài
// phút sau. Ở đây:
//   - tiến độ số byte ĐÃ GỬI (fetch không báo được nên dùng XHR), cộng một lúc riêng "máy chủ đang
//     lưu" khi đã gửi đủ 100%, để người dùng thấy chậm là do mạng hay do máy chủ;
//   - canh ĐỨNG HÌNH thay cho trần cứng: file lớn trên đường truyền chậm vẫn chạy tiếp khi byte còn
//     đi; không byte nào trong STALL_MS thì cắt ("stall"), máy chủ im SERVER_WAIT_MS sau byte cuối thì
//     cắt ("server").
// Nơi gọi tự quyết thử lại (RETRIES là số lần của chat chính: stall và net thì thử lại, server và
// client thì không).
//
// send(fd, onProgress, opt) trả về { status, text } hoặc từ chối bằng một Error có `kind`: "stall",
// "server", "net" hay "client" (trình duyệt ném lỗi lúc dựng request; `detail` giữ thông điệp).
// onProgress(loaded, total) ở mỗi sự kiện tiến độ và onProgress(-1, -1) một lần khi đã gửi hết.
// opt.XHR / opt.clock / opt.stallMs / opt.waitMs / opt.url dành cho test.
(() => {
	'use strict';

	const STALL_MS = 30000; // không byte nào đi trong chừng này: kết nối đã chết
	const SERVER_WAIT_MS = 90000; // đã gửi hết mà máy chủ im chừng này: bỏ cuộc
	const RETRIES = 2; // số lần tự thử lại sau đứng hình hay rớt mạng (ngoài lần đầu)
	const WATCH_EVERY_MS = 2000;

	// Bọc trong hàm là cố ý: gọi một `setInterval` trần cất trong object làm trình duyệt coi object đó
	// là `this` và ném "Illegal invocation" trước khi gửi được gì.
	const realClock = () => ({
		now: () => Date.now(),
		setInterval: (fn, ms) => setInterval(fn, ms),
		clearInterval: (id) => clearInterval(id),
	});

	function uploadError(kind) {
		const error = new Error(kind);
		error.kind = kind;
		return error;
	}

	function send(fd, onProgress, opt) {
		const options = opt || {};
		const Request = options.XHR || XMLHttpRequest;
		const clock = options.clock || realClock();
		const stallMs = options.stallMs || STALL_MS;
		const waitMs = options.waitMs || SERVER_WAIT_MS;
		return new Promise((resolve, reject) => {
			const xhr = new Request();
			let lastActivity = clock.now();
			let allSent = false;
			let settled = false;
			let cutReason = null;
			const cut = (kind) => {
				if (settled) return;
				cutReason = kind;
				try {
					xhr.abort();
				} catch (_ignored) {
					// abort lỗi thì thôi, lần kiểm sau sẽ cắt lại
				}
			};
			const watcher = clock.setInterval(() => {
				const quiet = clock.now() - lastActivity;
				if (!allSent && quiet > stallMs) cut('stall');
				else if (allSent && quiet > waitMs) cut('server');
			}, WATCH_EVERY_MS);
			const settle = (callback, value) => {
				if (settled) return;
				settled = true;
				clock.clearInterval(watcher);
				callback(value);
			};
			xhr.upload.onprogress = (event) => {
				lastActivity = clock.now();
				if (onProgress && event.lengthComputable) onProgress(event.loaded, event.total);
			};
			xhr.upload.onload = () => {
				allSent = true;
				lastActivity = clock.now();
				if (onProgress) onProgress(-1, -1);
			};
			xhr.onload = () => settle(resolve, { status: xhr.status, text: xhr.responseText });
			xhr.onerror = () => settle(reject, uploadError('net'));
			xhr.onabort = () => settle(reject, uploadError(cutReason || 'net'));
			try {
				xhr.open('POST', options.url || '/upload');
				xhr.send(fd);
			} catch (thrown) {
				const error = uploadError('client');
				error.detail = (thrown && thrown.message) || String(thrown);
				settle(reject, error);
			}
		});
	}

	const API = { send, STALL_MS, SERVER_WAIT_MS, RETRIES };
	if (typeof window !== 'undefined') window.NaotaUpload = API;
	if (typeof module !== 'undefined' && module.exports) module.exports = API;
})();
