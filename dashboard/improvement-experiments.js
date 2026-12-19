/* Owner-driven experiment panel. Loading old records only displays them; every write
   needs a click, and nothing here resumes work on its own. */
(function () {
	'use strict';

	const SAFE_REF = /^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$/;
	const REQUEST_TIMEOUT_MS = 30000;
	const DUMP_LIMIT = 32768;
	const OUTCOME_LABELS = {
		keep_base: 'outcome_keep_base',
		candidate_staged: 'outcome_staged',
		invalid_output: 'outcome_invalid',
		native_incomplete: 'outcome_native_incomplete',
		operation_recorded: 'outcome_recorded',
	};
	const SETTLED_PHASES = [
		'completed',
		'cancelled',
		'rejected',
		'inconclusive',
		'stale',
		'stopping',
	];
	const BINDABLE_PHASES = ['proposed', 'proposing', 'probing', 'comparing'];
	const REPORT_SPLITS = [
		['tuning', 'tuning_result'],
		['qualification', 'final_result'],
		['regression', 'regression_result'],
	];
	const COMPARISON_STEPS = [
		['view-freeze', 'freeze_view'],
		['view-evidence', 'view_evidence'],
		['next', 'run_trial'],
		['report', 'publish_report'],
	];

	const label = (key) => t('improve.' + key);
	const isRef = (value) => typeof value === 'string' && SAFE_REF.test(value);
	const refused = () => ({ status: 400 });

	function make(tag, text, actionName) {
		const element = document.createElement(tag);
		if (text != null) element.textContent = String(text);
		if (actionName) element.setAttribute('data-action', actionName);
		return element;
	}

	function makeButton(text, actionName, onClick) {
		const element = make('button', text, actionName);
		element.type = 'button';
		element.onclick = onClick;
		return element;
	}

	function addExplainer(container, key) {
		const toggle = makeButton(label('explanation'), 'experiment-explanation', null);
		toggle.className = 'info-i with-text';
		toggle.setAttribute('aria-expanded', 'false');
		const panel = make('div', label(key));
		panel.className = 'info-body';
		panel.hidden = true;
		container.append(toggle, panel);
	}

	// A labelled text box, or a select when choices ([value, labelKey] pairs) are given.
	function addField(container, key, actionName, choices) {
		const wrapper = make('label', label(key));
		const control = make(choices ? 'select' : 'input', null, actionName);
		if (choices) {
			choices.forEach(([value, optionKey]) => {
				const option = make('option', label(optionKey));
				option.value = value;
				control.append(option);
			});
			control.value = choices[0][0];
		} else {
			control.type = 'text';
			control.maxLength = 128;
			control.autocomplete = 'off';
		}
		wrapper.append(control);
		container.append(wrapper);
		return control;
	}

	function addLine(container, key, value) {
		container.append(make('p', label(key) + ': ' + String(value ?? label('unknown'))));
	}

	// Focusable, size-capped JSON dump; textContent keeps hostile strings inert.
	function makeDump(value, actionName, pretty) {
		const text = pretty
			? JSON.stringify(value, null, 2).slice(0, DUMP_LIMIT)
			: JSON.stringify(value);
		const block = make('pre', text, actionName);
		block.tabIndex = 0;
		return block;
	}

	function mount({ parent, brain, context, isCurrent, review, refreshCandidates }) {
		const panel = make('section');
		panel.className = 'improvement-experiment-controls';
		parent.append(panel);

		const state = {
			closed: false,
			version: 1,
			requests: new Set(),
			intents: new Map(),
			experiment: null,
			preview: null,
			consents: [],
			outcomes: [],
			rows: [],
			busy: false,
			acknowledged: new Set(),
			loadVersion: 0,
		};
		const experimentPath = '/improvement-experiments/' + encodeURIComponent(context.experiment_id);

		const isLive = (version = state.version) =>
			!state.closed && state.version === version && (!isCurrent || isCurrent());

		panel.append(make('h3', label('experiment_title')));
		addExplainer(panel, 'compose_scope_hint');
		const statusLine = make('p', label('loading'), 'experiment-status');
		statusLine.setAttribute('role', 'status');
		panel.append(statusLine);

		function dispose() {
			state.closed = true;
			state.version += 1;
			panel.replaceChildren();
			panel.remove();
			state.requests.forEach((controller) => controller.abort());
			state.requests.clear();
			state.preview = null;
			state.rows = [];
			state.consents = [];
			state.outcomes = [];
			state.intents.clear();
		}

		function withBrain(path) {
			const joiner = path.includes('?') ? '&' : '?';
			return path + joiner + 'brain=' + encodeURIComponent(brain);
		}

		async function call(path, body) {
			const startedAt = state.version;
			if (!isLive(startedAt)) throw Error('stale_panel');
			const controller = new AbortController();
			state.requests.add(controller);
			const timer = setTimeout(() => controller.abort(), REQUEST_TIMEOUT_MS);
			const options = { credentials: 'same-origin', signal: controller.signal };
			if (body !== undefined) {
				options.method = 'POST';
				options.headers = { 'Content-Type': 'application/json' };
				options.body = JSON.stringify(body);
			}
			try {
				const response = await fetch(withBrain(path), options);
				const payload = await response.json();
				if (!isLive(startedAt)) throw Error('stale_panel');
				if (response.ok && payload.ok === true) return payload;
				const problem = Error('unavailable');
				problem.status = response.status;
				throw problem;
			} finally {
				clearTimeout(timer);
				state.requests.delete(controller);
			}
		}

		function showFailure(problem) {
			if (!isLive()) return;
			let key = 'unavailable';
			if (problem.status === 409) key = 'stale';
			else if (problem.status === 400) key = 'rejected';
			statusLine.textContent = label(key);
		}

		// One idempotent intent per action name. When an answer was lost the exact same
		// body (event key included) is replayed later, even if newer metadata moved on.
		async function sendIntent(name, path, payload) {
			let intent = state.intents.get(name);
			if (!intent) {
				const eventKey = 'experiment-ui-' + crypto.randomUUID();
				intent = { path, body: { ...payload, event_key: eventKey } };
				state.intents.set(name, intent);
			}
			try {
				const data = await call(intent.path, intent.body);
				state.intents.delete(name);
				return data.result;
			} catch (problem) {
				// Creating an experiment is a single metadata transaction, so a clear
				// 400/403 on the very first try may be fixed and resent with a new key.
				// Every other failure, or any after an uncertain one, keeps the intent.
				const correctable =
					name === 'experiment-create' &&
					!intent.uncertain &&
					(problem.status === 400 || problem.status === 403);
				if (correctable) state.intents.delete(name);
				else intent.uncertain = true;
				throw problem;
			}
		}

		function writeButton(textKey, name, buildBody, onDone, settings = {}) {
			const { path = experimentPath + '/' + name, enabled = true, refresh = true } = settings;
			const control = makeButton(label(textKey), name, async () => {
				if (!isLive() || control.disabled || state.busy || state.acknowledged.has(name)) return;
				state.busy = true;
				control.disabled = true;
				// A snapshot that began before this write must not overwrite its result.
				state.loadVersion += 1;
				const startedAt = state.version;
				let accepted = false;
				try {
					const result = await sendIntent(name, path, buildBody());
					if (!isLive(startedAt)) return;
					accepted = true;
					state.acknowledged.add(name);
					statusLine.textContent = label('write_acknowledged');
					if (onDone) await onDone(result);
					if (!isLive(startedAt)) return;
					if (refresh) {
						await load();
						if (refreshCandidates && isLive(startedAt)) await refreshCandidates();
					}
					if (isLive(startedAt)) {
						state.acknowledged.delete(name);
						render();
					}
				} catch (problem) {
					if (!isLive(startedAt)) return;
					if (accepted) {
						statusLine.textContent = label('write_refresh_required');
					} else {
						showFailure(problem);
						control.disabled = false;
					}
				} finally {
					if (isLive(startedAt)) state.busy = false;
				}
			});
			control.disabled = !enabled || state.acknowledged.has(name);
			return control;
		}

		const refreshButton = makeButton(label('refresh'), 'experiment-refresh', async () => {
			if (!isLive() || refreshButton.disabled || state.busy) return;
			refreshButton.disabled = true;
			try {
				state.preview = null;
				evidenceArea.replaceChildren();
				render();
				await load();
			} catch (problem) {
				showFailure(problem);
			} finally {
				if (isLive()) refreshButton.disabled = false;
			}
		});
		panel.append(refreshButton);

		const body = make('div');
		const evidenceArea = make('div');
		panel.append(body, evidenceArea);

		const atGeneration = () => ({ expected_generation: state.experiment.generation });

		function grantMatches() {
			const saved = state.context;
			if (state.policy?.mode !== 'suggest' || saved?.grant_status !== 'active') return false;
			if (context.base_generation !== context.current_generation) return false;
			if (saved.experiment_id !== context.experiment_id || saved.context_id !== context.context_id)
				return false;
			return saved.target_generations?.[context.target_id] === context.base_generation;
		}

		const isRunning = () =>
			grantMatches() && ['proposing', 'probing', 'comparing'].includes(state.experiment?.phase);

		function showEvidence(result) {
			evidenceArea.replaceChildren();
			// Only the evidence the owner asked for, capped and shown as text. The
			// dependency verdict is never inferred from the semantic projection.
			addLine(evidenceArea, 'verdict', result.verdict);
			addLine(evidenceArea, 'native_verdict', result.native_verdict);
			addLine(evidenceArea, 'dependency_verdict', null);
			evidenceArea.append(makeDump(result, 'experiment-evidence', true));
		}

		function showReport(report) {
			evidenceArea.replaceChildren();
			const summary = report.summary;
			addLine(evidenceArea, 'report_complete', summary?.complete);
			addLine(evidenceArea, 'mechanical_verdict', summary?.mechanical_verdict);
			addLine(evidenceArea, 'business_eligibility', summary?.business_eligibility);
			REPORT_SPLITS.forEach(([split, headingKey]) => {
				const counts = summary?.outcomes?.[split] ?? label('unknown');
				evidenceArea.append(make('h4', label(headingKey)), make('pre', JSON.stringify(counts)));
			});
			evidenceArea.append(makeDump(report, 'experiment-evidence', true));
		}

		function timeoutIsValid(raw) {
			const seconds = Number(raw);
			return Number.isInteger(seconds) && seconds >= 1 && seconds <= 300;
		}

		function renderCreateForm() {
			body.append(make('p', label('prepared_refs_required')));
			const targetReady =
				state.context?.target_generations?.[context.target_id] === context.base_generation;
			if (!grantMatches() || !targetReady || !Number.isSafeInteger(state.context.generation))
				return;
			const contractInput = addField(body, 'contract_ref', 'contract-ref');
			const casesInput = addField(body, 'case_set_ref', 'case-set-ref');
			const bundleInput = addField(body, 'base_bundle_ref', 'base-bundle-ref');
			const budgetInput = addField(body, 'budget', 'candidate-budget', [
				['2', 'budget_two'],
				['3', 'budget_three'],
			]);
			const repeatInput = addField(body, 'repeat_policy', 'repeat-policy', [
				['feasibility', 'repeat_feasibility'],
				['pilot', 'repeat_pilot'],
			]);
			const timeoutInput = addField(body, 'timeout_seconds', 'experiment-timeout');
			Object.assign(timeoutInput, { type: 'number', min: '1', max: '300', value: '60' });

			const buildCreate = () => {
				const refs = [contractInput.value, casesInput.value, bundleInput.value];
				const budgetOk = budgetInput.value === '2' || budgetInput.value === '3';
				if (!refs.every(isRef) || !budgetOk || !timeoutIsValid(timeoutInput.value)) throw refused();
				const request = {
					experiment_id: context.experiment_id,
					contract_id: contractInput.value,
					case_set_id: casesInput.value,
					base_bundle_id: bundleInput.value,
					expected_context_generation: state.context.generation,
					repeat_policy: repeatInput.value,
					timeout_seconds: Number(timeoutInput.value),
				};
				if (budgetInput.value === '3') request.candidate_policy = 'two_proposals_and_one_compose';
				return request;
			};
			body.append(
				writeButton('create_experiment', 'experiment-create', buildCreate, null, {
					path: '/improvement-experiments',
				}),
			);
		}

		function renderComposeSection(canCompose) {
			state.outcomes.forEach((outcome) => {
				body.append(
					make('p', label(OUTCOME_LABELS[outcome.status] || 'unknown'), 'compose-outcome'),
				);
				addLine(body, 'operation_status', outcome.operation_status);
				addLine(body, 'operation_ref', outcome.operation_id);
			});
			state.operations.forEach((operation) => {
				addLine(body, 'operation_status', operation.kind + ' · ' + operation.status);
			});

			const keepPreview = (result) => {
				state.preview = result;
				state.acknowledged.delete('compose-preview');
				render();
			};
			body.append(
				writeButton('compose_preview', 'compose-preview', atGeneration, keepPreview, {
					enabled: canCompose,
					refresh: false,
				}),
			);
			const preview = state.preview;
			if (preview) {
				addLine(body, 'input_ref', preview.input_hash);
				addLine(body, 'basis_ref', preview.basis_hash);
				preview.candidate_refs
					.concat(preview.tuning_refs)
					.forEach((ref) => body.append(makeDump(ref, 'compose-input-ref', false)));
			}

			const activeConsent = state.consents.find((saved) => saved.status === 'active');
			state.consents.forEach((saved) => {
				const isActive = saved.status === 'active';
				addLine(
					body,
					'compose_consent_status',
					label(isActive ? 'consent_active' : 'consent_revoked'),
				);
				addLine(body, 'consent_generation', saved.generation);
				addLine(body, 'consent_experiment_generation', saved.experiment_generation);
				if (!isActive) return;
				const revokeBody = () => ({
					authorization_id: saved.authorization_id,
					expected_generation: saved.generation,
				});
				body.append(
					writeButton(
						'compose_revoke',
						'compose-revoke-' + saved.authorization_id,
						revokeBody,
						null,
						{
							path: experimentPath + '/compose-revoke',
						},
					),
				);
			});

			const hasPreview = !!preview;
			body.append(
				writeButton(
					'compose_consent',
					'compose-consent',
					atGeneration,
					(result) => {
						state.consents = [result];
						render();
					},
					{
						path: experimentPath + '/compose-authorize',
						enabled: canCompose && hasPreview && !activeConsent,
					},
				),
			);
			const runBody = () => ({
				authorization_id: activeConsent.authorization_id,
				expected_generation: activeConsent.experiment_generation,
			});
			body.append(
				writeButton(
					'compose_run',
					'compose-run',
					runBody,
					(result) => {
						state.outcomes = [result];
						render();
					},
					{
						path: experimentPath + '/compose',
						enabled: canCompose && hasPreview && !!activeConsent,
					},
				),
			);
		}

		function renderCandidate(row) {
			const card = make('div');
			card.className = 'experiment-candidate';
			const budget = state.immutable.multiple_tests;
			const candidateBody = () => ({ ...atGeneration(), candidate_id: row.candidate_id });
			card.append(make('h4', label('proposal') + ' ' + row.ordinal));
			if (row.ordinal === 3 && budget === 2) card.append(make('p', label('draft_unevaluated')));
			addLine(card, 'semantic_receipts', row.receipts.length);
			card.append(make('p', label('semantic_pending')));
			card.append(
				makeButton(label('review'), 'experiment-review-' + row.candidate_id, () => {
					if (isLive() && !state.busy) return review(row.candidate_id);
				}),
			);
			const reviewPending = state.operations.some(
				(operation) => operation.kind === 'semantic' && operation.candidate_id === row.candidate_id,
			);
			card.append(
				writeButton('semantic_review', 'semantic-review-' + row.candidate_id, candidateBody, null, {
					path: experimentPath + '/semantic-review',
					enabled: isRunning() && row.receipts.length === 0 && !reviewPending,
				}),
			);
			card.append(
				writeButton(
					'semantic_evidence',
					'semantic-evidence-' + row.candidate_id,
					candidateBody,
					showEvidence,
					{
						path: experimentPath + '/semantic-evidence',
						enabled: grantMatches(),
						refresh: false,
					},
				),
			);
			const authority = row.edit_authority;
			if (authority?.status === 'active') {
				const bindBody = () => ({
					...atGeneration(),
					candidate_id: row.candidate_id,
					authority_id: authority.authority_id,
				});
				const canBind =
					grantMatches() &&
					BINDABLE_PHASES.includes(state.experiment.phase) &&
					row.ordinal <= budget;
				card.append(
					writeButton('bind_candidate', 'bind-' + row.candidate_id, bindBody, null, {
						path: experimentPath + '/bind',
						enabled: canBind,
					}),
				);
			}
			body.append(card);
		}

		function render() {
			body.replaceChildren();
			addLine(body, 'policy_mode', state.policy?.mode);
			body.append(make('p', label('native_unverified')), make('p', label('activation_unknown')));
			const experiment = state.experiment;
			if (!experiment) {
				renderCreateForm();
				return;
			}
			const budget = state.immutable.multiple_tests;
			addLine(body, 'experiment_phase', experiment.phase);
			addLine(body, 'generation', experiment.generation);
			addLine(body, 'budget', budget);
			body.append(make('p', label(budget === 3 ? 'budget_three_saved' : 'budget_two_saved')));
			const canCompose =
				(experiment.phase === 'probing' || experiment.phase === 'comparing') &&
				grantMatches() &&
				state.outcomes.length === 0;
			renderComposeSection(canCompose);
			state.rows.forEach(renderCandidate);
			renderComparison();
		}

		function renderComparison() {
			const box = make('details');
			box.append(make('summary', label('comparison_controls')));
			addExplainer(box, 'comparison_hint');
			body.append(box);
			const trialAllowed = state.capabilities?.trial === true;
			if (!trialAllowed) box.append(make('p', label('trial_unavailable')));

			const budget = state.immutable.multiple_tests;
			const choices = state.rows
				.filter((row) => row.ordinal <= budget)
				.map((row) => [String(row.ordinal), 'proposal']);
			if (choices.length > 0) {
				const ordinalInput = addField(box, 'proposal', 'comparison-ordinal', choices);
				const picked = () => Number(ordinalInput.value);
				box.append(
					writeButton(
						'select_candidate',
						'select-candidate',
						() => ({ ...atGeneration(), choice: 'candidate', ordinal: picked() }),
						null,
						{ path: experimentPath + '/select', enabled: isRunning() },
					),
				);
				['tuning', 'final'].forEach((kind) => {
					box.append(
						writeButton(
							'freeze_' + kind,
							'freeze-' + kind,
							() => ({ ...atGeneration(), ordinal: picked(), kind }),
							(result) => {
								state.comparison = result.comparison_id;
							},
							{ path: experimentPath + '/freeze', enabled: grantMatches() },
						),
					);
				});
			}
			const canKeepBase = grantMatches() && !SETTLED_PHASES.includes(state.experiment.phase);
			box.append(
				writeButton(
					'select_keep_base',
					'select-keep-base',
					() => ({ ...atGeneration(), choice: 'keep_base', ordinal: null }),
					null,
					{ path: experimentPath + '/select', enabled: canKeepBase },
				),
			);

			const comparisonInput = addField(box, 'comparison_ref', 'comparison-ref');
			comparisonInput.value = state.comparison || '';
			const comparisonBody = () => {
				if (!isRef(comparisonInput.value)) throw refused();
				return { ...atGeneration(), comparison_id: comparisonInput.value };
			};
			COMPARISON_STEPS.forEach(([name, textKey]) => {
				const afterStep = (result) => {
					if (result.report_id) state.report = result.report_id;
					if (name === 'view-evidence') showEvidence(result);
				};
				box.append(
					writeButton(textKey, name, comparisonBody, afterStep, {
						enabled: grantMatches() && (name !== 'next' || trialAllowed),
						refresh: name !== 'view-evidence',
					}),
				);
			});

			const reportInput = addField(box, 'report_ref', 'report-ref');
			reportInput.value = state.report || '';
			const readButton = makeButton(label('read_report'), 'read-report', async () => {
				if (!isLive() || state.busy || readButton.disabled) return;
				readButton.disabled = true;
				try {
					const reportId = reportInput.value;
					if (!isRef(reportId)) throw refused();
					const encoded = encodeURIComponent(reportId);
					const report = (await call('/improvement-comparison-reports/' + encoded)).report;
					if (report.experiment_id !== context.experiment_id) throw { status: 403 };
					// Missing, unknown or losing results are shown exactly as stored.
					showReport(report);
					try {
						const pilot = (await call('/improvement-pilot-reports/' + encoded)).pilot;
						addLine(evidenceArea, 'pilot_conclusion', label('conclusion_' + pilot.conclusion));
						if (pilot.win_rate_interval) {
							addLine(evidenceArea, 'win_rate_interval', pilot.win_rate_interval.join(' - '));
						}
					} catch (_) {
						// Without a pilot conclusion the plain report stays as the evidence.
					}
				} catch (problem) {
					showFailure(problem);
				} finally {
					if (isLive()) readButton.disabled = false;
				}
			});
			box.append(readButton);
		}

		// A 403 on an optional record means "not visible yet", not a broken panel.
		async function optional(path, key) {
			try {
				return (await call(path))[key];
			} catch (problem) {
				if (problem.status !== 403) throw problem;
				return null;
			}
		}

		async function readExperimentDetails() {
			const immutable = (await call(experimentPath + '/policy')).policy;
			const consents = (await call(experimentPath + '/compose-consents')).consents;
			const outcomes = (await call(experimentPath + '/compose-outcomes')).outcomes;
			const operations = (await call(experimentPath + '/operations')).operations;
			const listPath =
				'/improvement-candidates?experiment_id=' + encodeURIComponent(context.experiment_id);
			const rows = (await call(listPath)).candidates;
			for (const row of rows) {
				const historyPath =
					'/improvement-candidates/' + encodeURIComponent(row.candidate_id) + '/semantic-history';
				row.receipts = (await call(historyPath)).receipts;
			}
			return { immutable, consents, outcomes, operations, rows };
		}

		async function load() {
			const ticket = ++state.loadVersion;
			const coveredAcks = Array.from(state.acknowledged);
			const superseded = () => !isLive() || ticket !== state.loadVersion;
			try {
				evidenceArea.replaceChildren();
				const policyReply = await call('/improvement-policy');
				const savedContext = await optional(
					'/improvement-contexts/' + encodeURIComponent(context.experiment_id),
					'context',
				);
				const experiment = await optional(experimentPath, 'experiment');
				const details = experiment
					? await readExperimentDetails()
					: { immutable: null, consents: [], outcomes: [], operations: [], rows: [] };
				if (superseded()) return;
				const tooMany =
					details.rows.length > 3 ||
					details.consents.length > 100 ||
					details.outcomes.length > 1 ||
					details.operations.length > 6;
				if (tooMany) throw Error('bounded_metadata_required');
				if (state.preview && state.preview.generation !== experiment?.generation)
					state.preview = null;
				Object.assign(state, details, {
					policy: policyReply.policy,
					capabilities: policyReply.capabilities,
					context: savedContext,
					experiment,
				});
				// Clear only the acknowledgements this snapshot already covers. Uncertain
				// intents live elsewhere and are never resent from here.
				coveredAcks.forEach((name) => state.acknowledged.delete(name));
				render();
				statusLine.textContent = label('metadata_loaded');
			} catch (problem) {
				if (superseded()) return;
				throw problem;
			}
		}

		const ready = load().catch(showFailure);
		return { ready, dispose };
	}

	window.NaotaImprovementExperiments = { mount };
})();
