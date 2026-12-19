/* mcp-form-parse.js
   DOM-free logic behind the "add your own MCP" form on the Connections page.

   People rarely write an MCP config themselves; they copy whatever the provider's page shows. That
   comes in many shapes: Composio gives a URL plus a header name, Cursor or Claude Desktop give an
   `mcpServers` JSON block, other docs print a ready `claude mcp add ...` or `npx ...` command. The
   old form made the user translate all of that into "one header per line", and that translation
   was exactly where they got stuck.

   Given a pasted blob, this module returns a draft for the form:
     { name, transport: "http" | "sse" | "stdio", url, command, args[], headers{}, env{} }
   or null when the text is not recognised.

   Tested with node: tests/js/test_form_them_mcp.js. No em dash anywhere in this file. */
(function () {
	'use strict';

	// Header names providers commonly use for an API key; offered as suggestions for the header box.
	const HEADER_SUGGESTIONS = [
		'Authorization',
		'x-api-key',
		'x-consumer-api-key',
		'api-key',
		'X-Auth-Token',
	];

	// Providers recognised by domain so the right key header can be prefilled. Only providers whose
	// key header is known for sure are listed; for anyone else the user follows their own docs.
	// Entries keep the {host, ten, header} shape that console.js reads.
	const KNOWN_PROVIDERS = [
		{ host: /(^|\.)composio\.dev$/i, ten: 'composio', header: 'x-consumer-api-key' },
	];

	const RUNNER_NAMES = /^(npx|uvx|node|python3?|bunx|pnpm|dlx|docker|run)$/i;
	const OPTIONS_WITH_VALUE = ['--scope', '-s', '--client-id', '--callback-port'];
	const HTTP_TYPES = ['http', 'streamable-http', 'streamablehttp'];

	/* Split a command line into arguments, honouring single and double quotes, so that
	   `--header "Authorization: Bearer x"` stays one argument instead of three. Backslash-newline
	   continuations are joined first. */
	function splitCommand(input) {
		const line = String(input || '').replace(/\\\r?\n/g, ' ');
		const parts = [];
		let token = '';
		let quote = null;
		let sawQuote = false;
		const flush = () => {
			if (!token && !sawQuote) return;
			parts.push(token);
			token = '';
			sawQuote = false;
		};

		for (let pos = 0; pos < line.length; pos++) {
			const ch = line[pos];
			const hasNext = pos + 1 < line.length;
			if (quote) {
				const escapedInDouble =
					ch === '\\' && quote === '"' && hasNext && /["\\$`]/.test(line[pos + 1]);
				if (ch === quote) quote = null;
				else if (escapedInDouble) token += line[++pos];
				else token += ch;
				continue;
			}
			if (ch === '"' || ch === "'") {
				quote = ch;
				sawQuote = true;
			} else if (/\s/.test(ch)) {
				flush();
			} else if (ch === '\\' && hasNext) {
				token += line[++pos];
			} else {
				token += ch;
			}
		}
		flush();
		return parts;
	}

	// Inverse of splitCommand, for showing a saved command in the edit box. Arguments with spaces
	// or quotes are wrapped in double quotes, otherwise a second save would break them apart.
	function joinCommand(command, args) {
		const quoteArg = (value) => {
			const text = String(value);
			if (text === '') return '""';
			if (!/[\s"'\\]/.test(text)) return text;
			return '"' + text.replace(/(["\\])/g, '\\$1') + '"';
		};
		const words = [command || ''].concat(args || []);
		// An empty command is dropped, empty arguments are kept as "".
		return words
			.filter((word, idx) => idx > 0 || word)
			.map(quoteArg)
			.join(' ');
	}

	function hostnameOf(url) {
		try {
			return new URL(url).hostname;
		} catch (err) {
			return '';
		}
	}

	const isUrl = (text) => /^https?:\/\/\S+$/i.test(String(text || '').trim());

	// SSE endpoints almost always end in /sse. Everything else is treated as Streamable HTTP, the
	// current standard, because a wrong SSE guess makes the connection hang without any error.
	function guessTransport(url) {
		let path = '';
		try {
			path = new URL(url).pathname;
		} catch (err) {
			return 'http';
		}
		return /\/sse\/?$/i.test(path) ? 'sse' : 'http';
	}

	// A short default name from the URL: "mcp.composio.dev" becomes "composio".
	function nameFromUrl(url) {
		const host = hostnameOf(url).replace(/^(www|mcp|api|connect|backend)\./i, '');
		const labels = host.split('.');
		const pick = labels.length > 1 ? labels[labels.length - 2] : labels[0];
		return pick || '';
	}

	function providerFor(url) {
		const host = hostnameOf(url);
		return KNOWN_PROVIDERS.find((entry) => entry.host.test(host)) || null;
	}

	// "Key: Value" as [key, value]; null without a colon or with an empty key.
	function parseHeader(raw) {
		const colon = String(raw).indexOf(':');
		if (colon < 0) return null;
		const key = raw.slice(0, colon).trim();
		return key ? [key, raw.slice(colon + 1).trim()] : null;
	}

	const emptyDraft = () => ({
		name: '',
		transport: 'http',
		url: '',
		command: '',
		args: [],
		headers: {},
		env: {},
	});

	function stdioDraft(command, args, name) {
		const draft = emptyDraft();
		draft.transport = 'stdio';
		draft.command = command;
		draft.args = args;
		draft.name = name;
		return draft;
	}

	function withUrl(draft, url) {
		draft.url = url;
		draft.transport = guessTransport(url);
		draft.name = nameFromUrl(url);
		return draft;
	}

	function copyAsStrings(source, target) {
		for (const key of Object.keys(source || {})) target[key] = String(source[key]);
	}

	/* `npx mcp-remote <url> --header "K: V"` is the old bridge for clients that only speak stdio.
	   Naota speaks HTTP itself, so this turns it back into a URL draft: one node process less, and
	   the headers land in the editable header box instead of hiding inside the arguments. */
	function fromMcpRemote(command, args) {
		const words = [command].concat(args || []);
		const at = words.findIndex((word) => /^mcp-remote(@.*)?$/.test(word));
		if (at < 0) return null;
		const draft = emptyDraft();
		const tail = words.slice(at + 1);
		let url = '';
		for (let idx = 0; idx < tail.length; idx++) {
			const word = tail[idx];
			if (word === '--header' && idx + 1 < tail.length) {
				idx += 1;
				const header = parseHeader(tail[idx]);
				if (header) draft.headers[header[0]] = header[1];
			} else if (!url && isUrl(word)) {
				url = word;
			}
		}
		return url ? withUrl(draft, url) : null;
	}

	function transportFromType(declared, url) {
		const kind = String(declared || '').toLowerCase();
		if (kind === 'sse') return 'sse';
		if (HTTP_TYPES.includes(kind)) return 'http';
		return guessTransport(url);
	}

	/* One server entry of a JSON config: {url | serverUrl | httpUrl, type, headers} or
	   {command, args, env}. Null when it holds nothing usable. */
	function fromJsonEntry(name, entry) {
		if (!entry || typeof entry !== 'object') return null;
		const address = entry.url || entry.serverUrl || entry.httpUrl || '';
		if (address) {
			const draft = emptyDraft();
			draft.url = String(address);
			draft.transport = transportFromType(entry.type || entry.transport, draft.url);
			copyAsStrings(entry.headers, draft.headers);
			draft.name = name || nameFromUrl(draft.url);
			return draft;
		}
		if (!entry.command) return null;

		let command = String(entry.command);
		let args = Array.isArray(entry.args) ? entry.args.map(String) : [];
		// A whole command line packed into "command" ("npx -y pkg") is common in the wild.
		if (args.length === 0 && /\s/.test(command)) {
			const pieces = splitCommand(command);
			command = pieces[0];
			args = pieces.slice(1);
		}
		const bridged = fromMcpRemote(command, args);
		if (bridged) {
			if (name) bridged.name = name;
			return bridged;
		}
		const draft = stdioDraft(command, args, name || '');
		copyAsStrings(entry.env, draft.env);
		return draft;
	}

	function parseLenientJson(text) {
		try {
			return JSON.parse(text);
		} catch (err) {
			// The outer braces often get lost in copying (`"composio": {...}`): wrap once and retry.
		}
		try {
			return JSON.parse('{' + text.replace(/,\s*$/, '') + '}');
		} catch (err) {
			return undefined;
		}
	}

	function fromJson(text) {
		const config = parseLenientJson(text);
		if (!config || typeof config !== 'object') return null;

		const servers =
			config.mcpServers ||
			config.servers ||
			(config.mcp && config.mcp.servers) ||
			config.context_servers ||
			null;
		if (servers && typeof servers === 'object') {
			const firstName = Object.keys(servers)[0];
			return firstName ? fromJsonEntry(firstName, servers[firstName]) : null;
		}

		const direct = fromJsonEntry('', config);
		if (direct) return direct;
		// { "name": { url or command ... } } without an mcpServers wrapper.
		const names = Object.keys(config);
		const only = names.length === 1 ? config[names[0]] : null;
		if (only && typeof only === 'object') return fromJsonEntry(names[0], only);
		return null;
	}

	/* `claude mcp add [--transport http] [-H "K: V"] [-e K=V] <name> <url | -- command ...>` and
	   `codex mcp add <name> -- command`, as many providers print them in their docs. */
	function fromMcpAdd(tokens) {
		const addAt = tokens.indexOf('add');
		if (addAt < 0) return null;
		const draft = emptyDraft();
		const words = tokens.slice(addAt + 1);
		const positional = [];
		let transport = '';
		let idx = 0;
		const nextValue = () => words[++idx] || '';

		for (; idx < words.length; idx++) {
			const word = words[idx];
			if (word === '--') {
				const commandLine = words.slice(idx + 1);
				draft.command = commandLine[0] || '';
				draft.args = commandLine.slice(1);
				break;
			}
			if (word === '--transport' || word === '-t') {
				transport = nextValue().toLowerCase();
			} else if (word.startsWith('--transport=')) {
				transport = word.split('=')[1].toLowerCase();
			} else if (word === '--header' || word === '-H') {
				const header = parseHeader(nextValue());
				if (header) draft.headers[header[0]] = header[1];
			} else if (word === '--env' || word === '-e') {
				const pair = nextValue();
				const eq = pair.indexOf('=');
				if (eq > 0) draft.env[pair.slice(0, eq)] = pair.slice(eq + 1);
			} else if (OPTIONS_WITH_VALUE.includes(word)) {
				idx += 1;
			} else if (word.charAt(0) !== '-') {
				positional.push(word);
			}
		}

		draft.name = positional[0] || '';
		if (draft.command) {
			const bridged = fromMcpRemote(draft.command, draft.args);
			if (!bridged) {
				draft.transport = 'stdio';
				return draft;
			}
			bridged.name = draft.name || bridged.name;
			Object.assign(bridged.headers, draft.headers);
			return bridged;
		}
		const target = positional[1];
		if (!target || !isUrl(target)) return null;
		draft.url = target;
		draft.transport =
			transport === 'sse' || transport === 'http' ? transport : guessTransport(target);
		return draft;
	}

	// "npx -y @modelcontextprotocol/server-github" gives "github": the last real argument, with its
	// version, scope and the usual server prefixes or suffixes removed.
	function nameFromCommand(tokens) {
		for (let idx = tokens.length - 1; idx >= 0; idx--) {
			const word = tokens[idx];
			if (!word || word.charAt(0) === '-' || /[=\/\\]$/.test(word)) continue;
			if (RUNNER_NAMES.test(word)) continue;
			const base = word
				.replace(/@[^@\/]*$/, '')
				.split('/')
				.pop()
				.replace(/^(mcp-server-|server-)/, '')
				.replace(/-mcp(-server)?$/, '');
			if (base) return base;
		}
		return '';
	}

	function fromCommandLine(text) {
		const tokens = splitCommand(text);
		if (!tokens.length) return null;
		const isMcpAdd = tokens.length > 2 && tokens[1] === 'mcp' && tokens.indexOf('add') > 1;
		if (isMcpAdd) return fromMcpAdd(tokens);
		const rest = tokens.slice(1);
		return fromMcpRemote(tokens[0], rest) || stdioDraft(tokens[0], rest, nameFromCommand(tokens));
	}

	// The single entry point. Tried in order: JSON, a bare URL, `... mcp add`, any other command.
	function parseConfig(text) {
		const input = String(text || '').trim();
		if (!input) return null;
		const lead = input.charAt(0);
		let draft;
		if (lead === '{' || lead === '"') draft = fromJson(input);
		else if (isUrl(input)) draft = withUrl(emptyDraft(), input.trim());
		else draft = fromCommandLine(input);
		if (!draft) return null;

		// A known provider and no key header yet: add an empty row with the right header name so
		// the user only has to paste the key.
		if (draft.transport !== 'stdio' && draft.url) {
			const provider = providerFor(draft.url);
			if (provider && Object.keys(draft.headers).length === 0) draft.headers[provider.header] = '';
		}
		return draft;
	}

	// An Authorization header whose value is a single bare token (no "Bearer ", "Basic "...) almost
	// certainly lost its scheme prefix. The form warns about it and never changes it itself.
	function missingScheme(headerName, value) {
		if (!/^authorization$/i.test(String(headerName || '').trim())) return false;
		const trimmed = String(value || '').trim();
		return Boolean(trimmed) && !/\s/.test(trimmed);
	}

	const api = {
		docCauHinh: parseConfig,
		tachLenh: splitCommand,
		ghepLenh: joinCommand,
		doanTransport: guessTransport,
		nhaCungCap: providerFor,
		tenTuUrl: nameFromUrl,
		thieuBearer: missingScheme,
		HEADER_GOI_Y: HEADER_SUGGESTIONS,
	};
	if (typeof window !== 'undefined') window.NaotaMcpParse = api;
	if (typeof module !== 'undefined' && module.exports) module.exports = api;
})();
