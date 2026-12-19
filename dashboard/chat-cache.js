/* chat-cache.js: the tail of recently opened chats, stored in this browser (window.NaotaChatCache).

   The complaint: "load lịch sử chuyển từ hội thoại này sang hội thoại khác bị delay mấy giây". app.js already
   keeps the tail of a few chats in memory so going back to one paints at once, but that memory is empty after
   each reload and on any phone that just woke the tab, so the first switch to every chat waited on the server
   again (a round trip through Cloudflare, longer when the server was busy).

   This is the copy that survives: IndexedDB, one record per chat ({id, sess, at}), at most MAX chats (the least
   recently opened leave first), nothing older than MAX_AGE. At start app.js loads all of them into its memory
   map, and it stores every fresh copy it receives. The cache is only ever a first paint: app.js still asks the
   server and redraws when the answer differs.

   Since this keeps chat text on the device, signing out wipes it (console.js). Any failure (private mode,
   blocked storage, full quota) falls back to the old behaviour: nothing stored, nothing thrown. */
(() => {
	'use strict';

	const DB_NAME = 'naota-chat-cache';
	const STORE_NAME = 'chats';
	const LIMIT = 50;
	const DAY_MS = 24 * 3600 * 1000;
	const MAX_AGE_MS = 7 * DAY_MS;
	const PRUNE_DELAY_MS = 2000;

	let dbPromise = null;
	let pruneHandle = 0;

	const stamp = (record) => record.at || 0;
	const newestFirst = (a, b) => stamp(b) - stamp(a);

	const connect = () => {
		dbPromise =
			dbPromise ||
			new Promise((resolve) => {
				const fail = () => resolve(null);
				try {
					if (typeof indexedDB === 'undefined' || !indexedDB) return fail();
					const request = indexedDB.open(DB_NAME, 1);
					request.onupgradeneeded = () => {
						const db = request.result;
						if (!db.objectStoreNames.contains(STORE_NAME)) {
							db.createObjectStore(STORE_NAME, { keyPath: 'id' });
						}
					};
					request.onsuccess = () => resolve(request.result);
					request.onerror = fail;
					request.onblocked = fail;
				} catch (err) {
					fail();
				}
			});
		return dbPromise;
	};

	// Run `work(store, result)` in one transaction; resolves with result.v once it completes, null on any failure.
	const transact = (mode, work) =>
		connect().then(
			(db) =>
				db &&
				new Promise((resolve) => {
					const fail = () => resolve(null);
					try {
						const transaction = db.transaction(STORE_NAME, mode);
						const result = { v: null };
						work(transaction.objectStore(STORE_NAME), result);
						transaction.oncomplete = () => resolve(result.v);
						transaction.onerror = fail;
						transaction.onabort = fail;
					} catch (err) {
						fail();
					}
				}),
			() => null,
		);

	// Ids to delete so that no more than `max` records stay and none is older than `maxAge`. Pure, for the node test.
	const toDrop = (records, now, max, maxAge) => {
		const kept = [];
		const doomed = [];
		for (const record of records || []) {
			const fresh = !!record && !!record.id && now - stamp(record) <= maxAge;
			if (fresh) kept.push(record);
			else doomed.push(record && record.id);
		}
		kept.sort(newestFirst);
		for (const extra of kept.slice(max)) doomed.push(extra.id);
		return doomed.filter(Boolean);
	};

	const readAll = (store, result) => {
		const request = store.getAll();
		request.onsuccess = () => {
			result.v = request.result || [];
		};
	};

	// Every stored chat, newest first: [{id, sess, at}].
	const all = () =>
		transact('readonly', readAll).then((rows) => {
			const now = Date.now();
			const usable = (rows || []).filter(
				(row) => row && row.id && row.sess && now - stamp(row) <= MAX_AGE_MS,
			);
			return usable.sort(newestFirst);
		});

	const prune = () =>
		transact('readwrite', (store) => {
			const request = store.getAll();
			request.onsuccess = () => {
				for (const id of toDrop(request.result, Date.now(), LIMIT, MAX_AGE_MS)) {
					try {
						store.delete(id);
					} catch (err) {
						// A record that cannot be deleted now goes on the next prune.
					}
				}
			};
		});

	const pruneSoon = () => {
		if (pruneHandle) return;
		pruneHandle = setTimeout(() => {
			pruneHandle = 0;
			prune();
		}, PRUNE_DELAY_MS);
	};

	const put = (id, sess, at) => {
		// An error answer from the server is never worth a first paint.
		const storable = id && sess && !sess.error;
		if (!storable) return Promise.resolve(null);
		const record = { id: String(id), sess, at: at || Date.now() };
		return transact('readwrite', (store) => store.put(record)).then((value) => {
			pruneSoon();
			return value;
		});
	};

	const del = (id) =>
		id ? transact('readwrite', (store) => store.delete(String(id))) : Promise.resolve(null);

	const clear = () => transact('readwrite', (store) => store.clear());

	const api = { all, put, del, clear, toDrop, MAX: LIMIT, MAX_AGE: MAX_AGE_MS };
	if (typeof window !== 'undefined') window.NaotaChatCache = api;
	if (typeof module !== 'undefined' && module.exports) module.exports = api;
})();
