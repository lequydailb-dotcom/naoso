/* team-github.js - the GitHub repos attached to a team chat.
 *
 * A team chat is just a conversation (team.session_id), so it shares the main composer's server routes
 * (github-connect.js):
 *   GET  /github/session/{sid}?brain=       repos on the team chat, with branch and status icon
 *   POST /github/session/{sid}/repos        add=<name>: attach another one (cloned if missing, in its own worktree)
 *   POST /github/session/{sid}/detach       full_name: remove one; refused while work would be lost, unless force
 * The Work/Help steps of a job edit the team's worktree; when the JOB finishes, Naota checks, commits, pushes and
 * opens the PR (server: main._team_job_done). This file draws the picker teams.js opens from its "+" menu and chip.
 * The pure helpers are exported for node tests. The em dash character must never appear here.
 */
(function () {
	'use strict';

	// ---- pure helpers ----
	function shortName(full, max) {
		var tail = String(full || '')
			.split('/')
			.pop();
		if (tail.length <= max) return tail;
		return tail.slice(0, max - 1) + '…';
	}
	// Text of the chip: the first repo's short name, then "+N" for the rest.
	function chipText(names, max) {
		var repos = (names || []).filter(Boolean);
		if (!repos.length) return '';
		var others = repos.length - 1;
		return shortName(repos[0], max) + (others > 0 ? ' +' + others : '');
	}
	// With the Naota app sign-in, a repo shows up only after the app is allowed to see it, so the "+" row opens the
	// app's GitHub page to tick more (the same row as the main composer, github-connect.js). A pasted token already
	// sees every repo: no link, and the row leads to Connections.
	function addReposUrl(st) {
		var viaApp = st && st.source === 'app' && st.install_url;
		return viaApp ? String(st.install_url) : '';
	}
	var pure = { shortName: shortName, chipText: chipText, addReposUrl: addReposUrl };
	if (typeof module !== 'undefined' && module.exports) module.exports = pure;
	if (typeof document === 'undefined') return;

	var ESCAPES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };

	function tw(key, vars) {
		return window.t ? window.t(key, vars) : key;
	}
	function esc(value) {
		return String(value == null ? '' : value).replace(/[&<>"']/g, function (ch) {
			return ESCAPES[ch];
		});
	}
	function enc(value) {
		return encodeURIComponent(value == null ? '' : String(value));
	}
	function call(url, fields) {
		var options = { credentials: 'same-origin' };
		if (fields) {
			var form = new FormData();
			Object.keys(fields).forEach(function (key) {
				form.append(key, fields[key] == null ? '' : fields[key]);
			});
			options.method = 'POST';
			options.body = form;
		}
		return fetch(url, options)
			.then(function (r) {
				return r.json().catch(function () {
					return { ok: false };
				});
			})
			.catch(function () {
				return { ok: false, error: tw('gh.err_net') };
			});
	}
	function sessionUrl(sid, suffix) {
		return '/github/session/' + enc(sid) + suffix;
	}

	// The repos on a team chat as {repos: [...], icon}, or null when the server could not be reached.
	function load(sid, brain) {
		if (!sid) return Promise.resolve({ repos: [] });
		return call(sessionUrl(sid, '?brain=' + enc(brain))).then(function (reply) {
			if (!reply || reply.ok === false) return null;
			return { repos: reply.repos || [], icon: reply.icon || null };
		});
	}
	// Add one repo to the chat and keep the others (the list's "+"), or take one off (its X). The server refuses a
	// removal while the chat's worktree has unsaved work (code "work_at_risk"); `force` means remove it anyway.
	function add(sid, brain, name) {
		return call(sessionUrl(sid, '/repos'), { brain: brain, add: name });
	}
	function detach(sid, brain, name, force) {
		var fields = { brain: brain, full_name: name, force: force ? '1' : '' };
		return call(sessionUrl(sid, '/detach'), fields);
	}

	function emptyNote(text) {
		return '<div class="cp-empty">' + text + '</div>';
	}
	function menuButton(attr, label) {
		return (
			'<button type="button" class="cp-mi" ' +
			attr +
			'="1"><span class="cp-mi-lbl">' +
			esc(label) +
			'</span></button>'
		);
	}
	function leaveToConnections(opts) {
		opts.close();
		if (opts.connections) opts.connections();
	}

	// The picker drawn into `box`. opts: {sid(), brain(), current() -> [full names], changed(view), close(),
	// connections()}. The list is the main chat's (github-connect.js, NaotaGithubRepos.list): a chosen repo shows an
	// X, any other repo is one tap away, and every change is a request of its own.
	// 2026-11-15: `opts.save(names)` stands in for the chat routes, so this same picker sets the repos of a PROJECT or
	// an ASSISTANT (the sessions-ui.js drawer). It returns a promise of the server's reply ({ok, repos} or {ok: false,
	// error}). A check that fails (network, an expired Naota session, a reply that is not JSON) reads "Could not
	// check" with a retry, following the main composer (github-connect.js, NaotaGithubRepos.statusState); it used to
	// read "not connected", as if GitHub were really signed out.
	function panel(box, opts, fresh) {
		box.innerHTML = '<div class="cp-empty pg-loading">' + esc(tw('gh.loading')) + '</div>';
		call(fresh ? '/github/status?refresh=1' : '/github/status').then(function (st) {
			if (!box.isConnected) return;
			var G = window.NaotaGithubRepos;
			var state = G && G.statusState ? G.statusState(st) : 'unknown';
			if (state === 'unknown') {
				var why = G && G.whyText ? G.whyText(st) : tw('gh.err_net');
				box.innerHTML =
					emptyNote(esc(tw('gh.panel_unknown')) + '<br>' + esc(why)) +
					menuButton('data-tg-retry', tw('common.retry'));
				box.querySelector('[data-tg-retry]').onclick = function () {
					panel(box, opts, true);
				};
			} else if (state === 'off') {
				box.innerHTML =
					emptyNote(esc(tw('gh.panel_not_connected'))) +
					menuButton('data-tg-conn', tw('gh.open_connections'));
				box.querySelector('[data-tg-conn]').onclick = function () {
					leaveToConnections(opts);
				};
			} else {
				list(box, opts, addReposUrl(st));
			}
		});
	}

	function list(box, opts, addUrl) {
		var G = window.NaotaGithubRepos;
		if (!G || !G.list) {
			box.innerHTML = emptyNote(esc(tw('gh.err_net')));
			return;
		}
		var chosen = function () {
			return (opts.current() || []).slice();
		};
		// A project or an assistant stores only names: there is no worktree, so a removal cannot lose anything.
		var store = function (names) {
			return Promise.resolve(opts.save(names)).then(function (reply) {
				if (reply && reply.ok !== false && opts.changed) {
					opts.changed({ repos: reply.repos || [], icon: reply.icon || null });
				}
				return reply || { ok: false };
			});
		};
		// A chat: once the change is made, read its repos again so the chip and the list match the server.
		var onChat = function (change) {
			var sid = opts.sid();
			if (!sid) return Promise.resolve({ ok: false });
			return change(sid).then(function (reply) {
				if (!reply || reply.ok === false) return reply || { ok: false };
				return load(sid, opts.brain()).then(function (view) {
					if (view && opts.changed) opts.changed(view);
					return { ok: true };
				});
			});
		};
		G.list(box, {
			brain: opts.brain,
			current: chosen,
			addUrl: addUrl,
			ask: opts.ask || null,
			add: function (name) {
				if (opts.save) {
					var now = chosen();
					return store(now.indexOf(name) < 0 ? now.concat([name]) : now);
				}
				return onChat(function (sid) {
					return add(sid, opts.brain(), name);
				});
			},
			remove: function (name, force) {
				if (opts.save) {
					return store(
						chosen().filter(function (other) {
							return other !== name;
						}),
					);
				}
				return onChat(function (sid) {
					return detach(sid, opts.brain(), name, force);
				});
			},
			connections: function () {
				leaveToConnections(opts);
			},
		});
	}

	// Status of the team chat's pushed work, shown in the same detail box as a private chat (github-connect.js).
	function openStatus(sid) {
		var repos = window.NaotaGithubRepos;
		if (repos && repos.openDetail) repos.openDetail(sid);
	}

	window.NaotaTeamGithub = {
		load: load,
		panel: panel,
		detach: detach,
		openStatus: openStatus,
		chipText: chipText,
		shortName: shortName,
	};
})();
