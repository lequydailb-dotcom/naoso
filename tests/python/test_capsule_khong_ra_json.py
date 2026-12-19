"""Turning on token saving must NOT turn the answer into a JSON block.

    python tests/run.py capsule_khong_ra_json

Seen in the chat on a phone: where a greeting should have been, this showed up
verbatim:

    { "channel": "dashboard", "language": "match_user",
    "must_report_missing_evidence": true, "no_false_action_claim": true, "type":
    "text", "content": "Chào anh Nguyen Van A!" }

The cause: the capsule pasted that object straight into the prompt under the
label `Output contract: {...}`. Put a JSON object right where the model is about
to answer, and a weaker model reads it as "emit this object", which it then did,
stuffing its reply into the "content" field.

This was the WORST of the three bugs in that screenshot: the other two only made
the screen look bad, while this one made the token-saving feature itself produce
garbage. Turning it on broke answers, so it was better left off.

The object is still kept in CompileResult.output_contract for traces; only the
part GIVEN TO THE MODEL is now written as prose. Machines read data, models read
words.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import sys
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-capsule-'))

import context_compiler as cc  # noqa: E402

_failed_names = []


def check(name, cond) -> None:
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        _failed_names.append(name)


compiler_src = (ROOT / 'server' / 'context_compiler.py').read_text(encoding='utf-8')
contract_text = cc.ContextCompiler._output_contract_text

# Part 1: nowhere is the contract JSON pasted into the prompt. All three places
# that build a system prompt used to do it; missing one leaves a path that still
# produces garbage.
check(
    "CANARY: no 'Output contract: ' label with JSON left in the prompt",
    'Output contract: "' not in compiler_src,
)
check(
    'and no json.dumps(output_contract) where the prompt is built',
    'json.dumps(output_contract' not in compiler_src,
)
check('a function writes the contract as WORDS', '_output_contract_text' in compiler_src)
# Count by prefix rather than the full call: the function now also takes
# `request.lang` (the answer language on the token-saving path) and will gain
# more parameters. Pinning the whole call would fail on every new parameter for
# a reason unrelated to what this check guards.
check(
    'all three prompt builders use that function',
    compiler_src.count('self._output_contract_text(request.channel') >= 3,
)

# Part 2: the instructions must forbid wrapping in JSON BY NAME. "Answer in
# prose" alone is not enough: a model that has just seen an object tends to copy
# it, so it has to be told plainly not to wrap.
dashboard_text = contract_text('dashboard')
lowered = dashboard_text.casefold()
check('wrapping in JSON is forbidden by name', 'never wrap the answer' in lowered)
check('JSON is named so the ban is unambiguous', 'JSON' in dashboard_text)
check('repeating these instructions is forbidden', 'never repeat these rules' in lowered)
check(
    "the reply-in-the-user's-language rule is kept",
    "Reply in the user's language" in dashboard_text,
)
check('the say-what-is-missing rule is kept', 'missing' in lowered)
check('the no-false-claims-of-done rule is kept', 'evidence' in lowered)
check('the channel is named', 'Dashboard' in dashboard_text)
check('the Telegram channel gets its own wording', 'Telegram' in contract_text('telegram'))
check('an unknown channel does not crash', isinstance(contract_text(''), str))

for json_mark in ('{', '}', '":'):
    check(
        f'CANARY: the instructions contain no JSON mark {json_mark!r}',
        json_mark not in dashboard_text,
    )
check('NO em dash', '\u2014' not in dashboard_text)

# Part 3: the object itself is still there for MACHINES. Dropping it would lose
# trace data and break the places that check the contract.
contract = cc.ContextCompiler._output_contract('dashboard')
check('the contract object still exists', isinstance(contract, dict))
CONTRACT_FIELDS = (
    'type',
    'language',
    'channel',
    'must_report_missing_evidence',
    'no_false_action_claim',
)
for field in CONTRACT_FIELDS:
    check(f"field '{field}' is kept", field in contract)
check('the capsule still carries the object out', 'output_contract: dict' in compiler_src)

# Part 4: the Core Contract must not point at a name that no longer exists. A
# line like "Answer per the output contract" would point at nothing, since no
# block has that name any more, and a model hunting for something missing is
# invited to make it up.
check(
    "CANARY: the Core Contract no longer points at 'output contract'",
    'output contract' not in cc.CORE_CONTRACT.casefold(),
)
check('it points at the How to answer section instead', 'How to answer' in cc.CORE_CONTRACT)
check('and that section really is in the instructions', 'How to answer' in dashboard_text)

print()
if _failed_names:
    print(f'THẤT BẠI {len(_failed_names)}: {_failed_names}')
    sys.exit(1)
print('OK - test_capsule_khong_ra_json: tất cả pass')
