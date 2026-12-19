"""Masked fixtures from real webhook deliveries, and a rule check against them (spec §16.6, §17).

    .venv/bin/python tools/webhook_capture.py export --state-dir <STATE_DIR> --event ev_... --expect run \\
        --out tests/fixtures/webhooks/captured/poscake-order.json
    .venv/bin/python tools/webhook_capture.py check --config hook.json tests/fixtures/webhooks/captured/*.json

`export` takes one stored event (the body byte for byte, plus the headers Naota keeps) and writes
a fixture in which every customer field and every credential is replaced while the structure
survives: the same paths, the same number/text/boolean types, the same array lengths, so rules see
what they saw on the real delivery. Run it on STAGING and read the file before committing it.

`check` runs each fixture through the rules of a hook configuration (`{"rules": {...}}`, the
Advanced box of the dashboard) and compares the decision with the fixture's `expect` (run,
filtered, invalid, duplicate). It writes nothing, sends nothing and calls no model. Exit code 0
when every fixture gets the decision it expects.

Left to the owner: capturing the deliveries (staging-pilot-pack.md, part 0), setting `expect` on
each one, and reading every exported file before it enters the repository.
"""

from __future__ import annotations

import argparse
import json
import sys
from decimal import Decimal
from pathlib import Path
from typing import Optional

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'server'))

import webhook_rules  # noqa: E402

# Header names whose value is a credential or a signature: always written as REDACTED.
_CREDENTIAL_HEADERS = frozenset(
    {
        'authorization',
        'cookie',
        'x-naota-token',
        'x-hub-signature',
        'x-hub-signature-256',
        'x-shopify-hmac-sha256',
        'stripe-signature',
        'x-webhook-signature',
    }
)
_PLACEHOLDER_MAX = 12
_DECISIONS = ('run', 'filtered', 'invalid', 'duplicate')
_DEFAULT_TYPE = 'application/json'


def _triggers():
    import webhook_triggers

    return webhook_triggers


def _show_capture(value):
    """The value as a fixture may show it: Decimals as plain numbers, e-mails and phones masked.

    Masking keeps the text's shape (digits become 0, `***` becomes `xxx`)."""
    if isinstance(value, Decimal):
        whole = value == value.to_integral_value()
        return int(value) if whole else float(value)
    if not isinstance(value, str):
        return value
    masked = _triggers()._show_view(value)
    if masked == value:
        return value
    return masked.replace('•', '0').replace('***', 'xxx')


def scrub(v, key: str = '', pii: bool = False, product: bool = False):
    """Same shape and types, no customer data.

    The dashboard's allowlist (`webhook_triggers.keep_leaf`) decides what survives: ids, statuses,
    product names, amounts, times. Any other text becomes a placeholder of its length class, any
    other number 0, and every credential REDACTED."""
    triggers = _triggers()

    def conceal(leaf, secret):
        if secret:
            return 'REDACTED'
        if isinstance(leaf, str):
            # An empty text stays empty, so `empty` rules still see it as empty.
            return 'x' * min(len(leaf), _PLACEHOLDER_MAX) if leaf else ''
        return 0 if triggers._is_num(leaf) else leaf

    return triggers._payload_walk(v, key, 0, pii, False, product, conceal, _show_capture)


def _children(node):
    if isinstance(node, dict):
        return node.values()
    if isinstance(node, list):
        return node
    return ()


def _as_dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def _collect_paths(node, found: list) -> None:
    """Every `path` string, plus `business_paths`/`paths` lists, anywhere inside `node`."""
    if isinstance(node, dict):
        for name, child in node.items():
            if name == 'path' and isinstance(child, str):
                found.append(child)
            elif name in ('business_paths', 'paths') and isinstance(child, list):
                found.extend(item for item in child if isinstance(item, str))
            else:
                _collect_paths(child, found)
        return
    for child in _children(node):
        _collect_paths(child, found)


def _action_conditions(actions):
    return [action.get('when') for action in actions or [] if isinstance(action, dict)]


def rule_paths(rules: dict, actions: Optional[list] = None) -> list:
    """The payload paths a hook's rules read: filter and `when` paths, schema fields, mapping
    sources and business key parts. A fixture must keep them, or it stops getting the decision
    the real event got."""
    config = _as_dict(rules)
    found: list = []
    _collect_paths(config.get('filter'), found)
    _collect_paths(config.get('dedup') or config.get('business_key'), found)
    fields = _as_dict(config.get('schema')).get('fields')
    if isinstance(fields, dict):
        found.extend(fields)
    for source in _as_dict(config.get('mapping')).values():
        if isinstance(source, str):
            found.append(source)
        elif isinstance(source, dict) and isinstance(source.get('path'), str):
            found.append(source['path'])
    correlation = config.get('correlation')
    if isinstance(correlation, str):
        found.append(correlation)
    # An action's own `when` reads the payload as well.
    for condition in _action_conditions(actions):
        _collect_paths(condition, found)
    return sorted(set(found))


def _collect_conditions(node, by_path: dict) -> None:
    if isinstance(node, dict) and isinstance(node.get('path'), str) and 'op' in node:
        by_path.setdefault(node['path'], []).append(node)
    for child in _children(node):
        _collect_conditions(child, by_path)


def rule_operands(rules: dict, actions: Optional[list] = None) -> dict:
    """{path: [condition, ...]} for the filter and every action `when`: the owner's own constants."""
    by_path: dict = {}
    top = (rules or {}).get('filter') if isinstance(rules, dict) else None
    for node in [top, *_action_conditions(actions)]:
        _collect_conditions(node, by_path)
    return by_path


def _case_sensitive(condition) -> bool:
    flag = condition.get('case_sensitive', condition.get('case', True))
    if isinstance(flag, str):
        return flag != 'insensitive'
    return bool(flag)


def _op_of(condition) -> str:
    return str(condition.get('op') or 'eq')


def _operand_text(raw: str, conds: list):
    """A stand-in for a text the rules compare, built from the owner's constants, not the customer's.

    A candidate is taken only when EVERY condition on that path answers the same for it as for
    the real value (case, starts_with, ends_with, ne and stacked conditions included). The real
    value itself qualifies only when it is one of the owner's `eq`/`in` constants and survives
    e-mail and phone masking unchanged. Nothing qualifying: None, and the path is not kept."""

    def answers(text):
        return [
            webhook_rules._test_one(_op_of(cond), text, cond.get('value'), _case_sensitive(cond))
            for cond in conds
        ]

    expected = answers(raw)
    constants = []
    for cond in conds:
        listed = cond.get('value')
        values = listed if isinstance(listed, list) else [listed]
        constants.extend((_op_of(cond), item) for item in values if isinstance(item, str) and item)

    def of_op(name):
        return [item for op, item in constants if op == name]

    candidates = []
    owner_listed = any(op in ('eq', 'in') and item == raw for op, item in constants)
    if owner_listed and _show_capture(raw) == raw:
        candidates.append(raw)
    candidates.extend(item for _, item in constants)
    candidates.append(
        ' '.join(of_op('starts_with')[:1] + of_op('contains') + of_op('ends_with')[:1])
    )
    # Last resort: the scrub's own placeholder, in case the rules do not match it either way.
    candidates.append('x' * min(max(len(raw), 1), _PLACEHOLDER_MAX))
    for candidate in candidates:
        # Never a value masking would alter, even one the owner listed (it could be an e-mail).
        if not candidate or _show_capture(candidate) != candidate:
            continue
        if answers(candidate) == expected:
            return candidate
    return None


class _Restorer:
    """Writes real values back into a scrubbed payload, one rule path at a time."""

    def __init__(self, triggers, raw):
        self.t = triggers
        self.raw = raw
        self.operands = []  # the owner's conditions on the path being restored
        self.complete = True  # False once some leaf of the current path could not be kept

    def _words(self, name):
        return self.t._key_words(name)

    def _names_products(self, name) -> bool:
        return bool(self._words(name) & self.t._PRODUCT_PARENTS) or str(name).lower() in (
            self.t._PRODUCT_PARENTS
        )

    def forbidden(self, segments) -> bool:
        """Does the path cross an identity number, a customer block or a credential?"""
        t = self.t
        in_product = False
        for segment in segments:
            if not isinstance(segment, str):
                continue
            lowered = segment.lower()
            if t.is_ident_key(segment) or any(mark in lowered for mark in t._SECRET_KEYS):
                return True
            if t.is_pii_key(segment):
                forms = t._key_forms(segment)
                matched = [mark for mark in t._PII_KEYS if any(mark in form for form in forms)]
                # Inside a product, a plain `name` is the product's name, unless the key also
                # says phone, Vietnamese "ten" or "by".
                product_name = (
                    in_product
                    and matched == ['name']
                    and not (self._words(segment) & {'tel', 'ten', 'by'})
                )
                if not product_name:
                    return True
            in_product = in_product or self._names_products(segment)
        return False

    def _leaf_allowed(self, key, value, in_product) -> bool:
        if isinstance(value, (dict, list)) or self._words(key) & self.t._LINK_WORDS:
            return False
        if isinstance(value, str):
            if value.startswith(('http://', 'https://')) and '?' in value:
                return False
            # Texts pass the same ALLOWLIST as the scrub: a denylist cannot know every key that
            # holds a name (`ho_va_ten`, free text in `message`).
            if not self.t.keep_leaf(key, value, False, False, in_product):
                return False
            # A text masking would change is not written altered (the fixture would get another
            # decision while claiming to keep the path); the path is reported as not kept.
            return _show_capture(value) == value
        return True  # numbers and booleans the rules compare go back as they were

    def _leaf(self, current, real, key, in_product):
        if self._leaf_allowed(key, real, in_product):
            return _show_capture(real)
        stand_in = None
        if isinstance(real, str) and self.operands and not (self._words(key) & self.t._LINK_WORDS):
            stand_in = _operand_text(real, self.operands)
        if stand_in is None:
            self.complete = False
            return current
        return stand_in

    def put(self, current, real, segments, key, in_product=False):
        if not segments:
            return self._leaf(current, real, key, in_product)
        head, tail = segments[0], segments[1:]
        both_lists = isinstance(real, list) and isinstance(current, list)
        if head == webhook_rules.WILD:
            if not both_lists:
                return current
            inner = in_product or self._names_products(key)
            return [self.put(c, r, tail, key, inner) for c, r in zip(current, real)]
        if isinstance(head, int):
            inner = in_product or self._names_products(key)
            if both_lists and head < len(real) and head < len(current):
                current = list(current)
                current[head] = self.put(current[head], real[head], tail, key, inner)
            return current
        if (
            isinstance(real, dict)
            and isinstance(current, dict)
            and head in real
            and head in current
        ):
            current = dict(current)
            sub_part = in_product and (
                not tail
                or bool(self._words(head) & self.t._PRODUCT_SUB)
                or head.lower() in self.t._PRODUCT_SUB
            )
            current[head] = self.put(current[head], real[head], tail, head, sub_part)
        return current


def restore_paths(scrubbed, raw, paths: list, operands: Optional[dict] = None) -> tuple:
    """Write back, at each path the rules read, the value as received, so the fixture gets the
    real event's decision.

    Only single values go back (an object or a list keeps its scrubbed shape), never under an
    identity number, a customer block or a credential, never a link, and a kept text still loses
    any e-mail or phone inside it. Returns (payload, kept, refused)."""
    restorer = _Restorer(_triggers(), raw)
    conditions = operands or {}
    payload, kept, refused = scrubbed, [], []
    for path in paths:
        try:
            segments = webhook_rules.parse_path(path)
        except webhook_rules.RuleError:
            refused.append(path)
            continue
        if restorer.forbidden(segments):
            refused.append(path)
            continue
        restorer.complete = True
        restorer.operands = conditions.get(path) or []
        attempt = restorer.put(payload, raw, segments, '')
        if restorer.complete:
            payload = attempt
            kept.append(path)
        else:
            refused.append(path)
    return payload, kept, refused


def _masked_headers(headers) -> dict:
    return {
        name: 'REDACTED' if name.lower() in _CREDENTIAL_HEADERS else value
        for name, value in (headers or {}).items()
    }


def _read_json_file(path) -> object:
    return json.loads(Path(path).read_text(encoding='utf-8'))


def export(
    state_dir: Path, eid: str, expect: str, out: Path, config: Optional[dict] = None
) -> dict:
    import webhook_store

    store = webhook_store.Store(state_dir / 'webhook_events.sqlite3')
    try:
        event = store.get(eid, True)
        if event is None:
            raise SystemExit(f'no event {eid} in {state_dir}')
        content_type = event.get('content_type') or ''
        document, kind = webhook_rules.parse_payload(bytes(event.get('body') or b''), content_type)
        if kind not in ('json', 'form'):
            raise SystemExit(f'event {eid} is {kind}: only JSON and form bodies are exported')
        headers = _masked_headers(event.get('headers'))
        payload, kept, refused = scrub(document), [], []
        if config:
            rules, actions = config.get('rules') or {}, config.get('actions')
            payload, kept, refused = restore_paths(
                payload, document, rule_paths(rules, actions), rule_operands(rules, actions)
            )
        fixture = dict(
            name=out.stem,
            origin=f'CAPTURED on staging from event {eid}, customer fields and credentials replaced',
            content_type=content_type or _DEFAULT_TYPE,
            headers=headers,
            payload=payload,
            expect=expect,
            kept_for_rules=kept,
            not_kept=refused,
        )
    finally:
        store.close()
    out.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(fixture, ensure_ascii=False, indent=1, default=str)
    out.write_text(text + '\n', encoding='utf-8')
    return fixture


def check(config: dict, fixtures: list) -> list:
    rules = webhook_rules.validate(config.get('rules') or {})
    report = []
    for path in fixtures:
        fixture = _read_json_file(path)
        body = json.dumps(fixture['payload'], ensure_ascii=False).encode('utf-8')
        content_type = fixture.get('content_type') or _DEFAULT_TYPE
        verdict = webhook_rules.evaluate(rules, body, content_type)
        expected = fixture.get('expect')
        report.append(
            dict(
                fixture=str(path),
                expect=expected,
                decision=verdict['decision'],
                reason=verdict.get('reason', ''),
                ok=expected in (None, '', verdict['decision']),
            )
        )
    return report


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description='Masked fixtures from real webhook deliveries, and rule checks on them.'
    )
    commands = parser.add_subparsers(dest='cmd', required=True)
    exporting = commands.add_parser('export')
    for flag in ('--state-dir', '--event'):
        exporting.add_argument(flag, required=True)
    exporting.add_argument('--expect', required=True, choices=_DECISIONS)
    exporting.add_argument('--out', required=True)
    exporting.add_argument(
        '--config',
        help='the hook\'s {"rules": ...}: the paths they read keep their value (never an '
        'identity, customer or credential path)',
    )
    checking = commands.add_parser('check')
    checking.add_argument(
        '--config', required=True, help='a JSON file with the hook\'s {"rules": ...}'
    )
    checking.add_argument('fixtures', nargs='+')
    return parser


def _report_line(row) -> str:
    status = 'ok   ' if row['ok'] else 'FAIL '
    why = f' ({row["reason"]})' if row['reason'] else ''
    return f'{status}{row["fixture"]}: expected {row["expect"]}, got {row["decision"]}{why}'


def main(argv=None) -> int:
    args = _parser().parse_args(argv)
    if args.cmd == 'export':
        config = _read_json_file(args.config) if args.config else None
        fixture = export(Path(args.state_dir), args.event, args.expect, Path(args.out), config)
        print(
            f'written {args.out}: read it before committing (headers {sorted(fixture["headers"])};'
            f' kept for the rules {fixture["kept_for_rules"]}; not kept {fixture["not_kept"]})'
        )
        return 0
    results = check(_read_json_file(args.config), args.fixtures)
    for row in results:
        print(_report_line(row))
    return 0 if all(row['ok'] for row in results) else 1


if __name__ == '__main__':
    raise SystemExit(main())
