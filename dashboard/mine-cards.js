// mine-cards.js: thẻ việc dưới một lời nhắc thuộc "Của tôi" trong chat.
//
// chat-render.js vẽ thẻ ([tên](#mt=...)): một ô tick, tên việc, một nút mở. File này lo việc ô tick làm,
// và chỉ được nạp (nhóm "theviec" của nap-cham.js) lần đầu có thẻ hiện ra, để gói lúc khởi động gọn.
//
// - toggle(btn): POST /my-tasks/check (hay /uncheck khi đã tick), đúng các lời gọi của trang Công việc.
// - hydrate(): thẻ được vẽ từ chữ của lời nhắc, mà chữ đó không biết các lần tick sau này (ở đây hay ở
//   trang Công việc), nên thẻ luôn mở đầu là chưa tick: hỏi kho một lần cho mỗi bộ não rồi hiện đúng.
// - done(task, day): thói quen hay việc lặp giữ mỗi ngày một dấu tick trong done_dates; việc một lần
//   thì xong là xong hẳn.
(() => {
	'use strict';

	const translate = (key) => (typeof window !== 'undefined' && window.t ? window.t(key) : key);

	function done(task, day) {
		if (!task) return false;
		if (!task.repeat) return task.status === 'done';
		return Boolean(day && task.done_dates && task.done_dates[day]);
	}

	function brainOf(card) {
		const raw = card.getAttribute('data-brain') || 'brain';
		try {
			return decodeURIComponent(raw);
		} catch (_badEscape) {
			return raw;
		}
	}

	function show(card, ticked) {
		card.classList.toggle('on', ticked);
		const box = card.querySelector('.nt-mt-ck');
		if (!box) return;
		const label = translate(ticked ? 'crender.mine_uncheck' : 'crender.mine_check');
		box.setAttribute('aria-checked', String(ticked));
		box.setAttribute('aria-label', label);
		box.title = label;
	}

	async function postTick(card, ticked) {
		const route = ticked ? '/my-tasks/uncheck' : '/my-tasks/check';
		const body = {
			brain: brainOf(card),
			id: card.getAttribute('data-id'),
			date: card.getAttribute('data-date'),
		};
		const reply = await fetch(route, {
			method: 'POST',
			headers: { 'Content-Type': 'application/json' },
			body: JSON.stringify(body),
		});
		const answer = await reply.json().catch(() => ({}));
		return Boolean(reply.ok && answer && answer.ok);
	}

	// Bấm nhanh hai lần cũng không sao: lần bấm thứ hai bị bỏ khi lần đầu còn đang chờ.
	function toggle(btn) {
		const card = btn.closest('.nt-mt');
		if (!card || btn.getAttribute('aria-busy') === 'true') return;
		const ticked = btn.getAttribute('aria-checked') === 'true';
		btn.setAttribute('aria-busy', 'true');
		card.setAttribute('data-st', '1');
		const failed = () => {
			btn.removeAttribute('aria-busy');
			btn.title = translate('crender.mine_done_fail');
		};
		postTick(card, ticked).then((ok) => {
			if (!ok) return failed();
			btn.removeAttribute('aria-busy');
			show(card, !ticked);
		}, failed);
	}

	function refreshBrain(brain, cards) {
		fetch('/my-tasks?brain=' + encodeURIComponent(brain))
			.then((reply) => reply.json())
			.then((answer) => {
				const byId = new Map();
				for (const task of (answer && answer.tasks) || [])
					if (task && task.id) byId.set(task.id, task);
				for (const card of cards) {
					const task = byId.get(card.getAttribute('data-id'));
					if (task) show(card, done(task, card.getAttribute('data-date')));
				}
			})
			.catch(() => {
				for (const card of cards) card.removeAttribute('data-st');
			});
	}

	function hydrate() {
		const pending = new Map();
		for (const card of document.querySelectorAll('.nt-mt:not([data-st])')) {
			card.setAttribute('data-st', '1');
			const brain = brainOf(card);
			if (!pending.has(brain)) pending.set(brain, []);
			pending.get(brain).push(card);
		}
		pending.forEach((cards, brain) => refreshBrain(brain, cards));
	}

	const api = { toggle, hydrate, done };
	if (typeof window !== 'undefined') window.NaotaMineCards = api;
	if (typeof module !== 'undefined' && module.exports) module.exports = api;
})();
