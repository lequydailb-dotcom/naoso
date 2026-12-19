// chat-zoom.js: nút "phóng to" khung chat.
//
// Ngày trước: nút dựng một lớp nổi đè lên cockpit, MƯỢN đúng các node #chatArea/#attachBar/#modelBar/
// #hudVoice của HUD rồi trả lại khi bấm Esc. Lớp đó sống song song với trang "Trò chuyện" (renderChat
// trong console.js), trang vốn mượn ĐÚNG bốn node ấy và có sẵn cột lịch sử. Hai chỗ tranh nhau một bộ
// node nên phải rải các đoạn "đang mở thì thu lại" khắp navigateTo/openFilesAt/renderChat, còn người
// dùng thì có hai khung chat trông na ná mà cư xử khác nhau (một cái Esc là thoát, một cái là trang
// thật).
//
// Bây giờ: bỏ hẳn lớp nổi. Phóng to nghĩa là CHUYỂN sang trang Trò chuyện; ở đó có nút thu nhỏ để về
// màn Naota. Một khung chat, một lối vào, hết tranh node.
//
// Vẫn giữ tên window.NaotaChatStage vì console.js và sessions-ui.js còn gọi: isOpen() giờ luôn trả
// false nên các đoạn "thu lại" ở nơi khác tự thành vô hại, khỏi phải sửa lan ra.
(() => {
	'use strict';

	const NARROW_PX = 860;

	function navStore() {
		try {
			const alpine = window.Alpine;
			return (alpine && alpine.store && alpine.store('nav')) || null;
		} catch (_notReady) {
			return null;
		}
	}

	function goTo(id) {
		const nav = navStore();
		if (!nav) return false;
		if (nav.active === id) return true;
		try {
			nav.go(id);
		} catch (_failed) {
			return false;
		}
		return true;
	}

	const expand = () => goTo('chat');
	const goHome = () => goTo('home');
	const onChatPage = () => {
		const nav = navStore();
		return Boolean(nav && nav.active === 'chat');
	};

	function wireButton() {
		const button = document.getElementById('chatZoomBtn');
		if (button) button.addEventListener('click', () => expand());
	}

	if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', wireButton);
	else wireButton();

	window.NaotaChatStage = {
		expand,
		// Không còn lớp nổi để thu; xem isOpen().
		collapse: () => {},
		toggle: () => (onChatPage() ? goHome() : expand()),
		// Luôn false: không còn lớp nổi nào mượn node của HUD. Các chỗ gọi "isOpen() thì collapse()"
		// nhờ vậy thành không làm gì, thay vì đá người dùng về trang chủ.
		isOpen: () => false,
		// Nút "Lịch sử" trên đầu: sang trang Trò chuyện, nơi cột lịch sử nằm cố định bên trái (màn hẹp
		// thì mở ngăn kéo).
		showSide() {
			const moved = expand();
			setTimeout(() => {
				const page = document.getElementById('chatPage');
				if (page && window.innerWidth < NARROW_PX) page.classList.add('side-open');
			}, 60);
			return moved;
		},
		goHome,
	};
})();
