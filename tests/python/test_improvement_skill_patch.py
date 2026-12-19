"""Checks for the skill body patch validator.

A proposal may only swap one byte range inside the body of a SKILL.md. The validator must keep
every other byte (frontmatter, CRLF, BOM, non-ASCII text), report the result as unreviewed and
never claim the change is safe or better.
"""

from _paths import ROOT, SERVER  # noqa: F401

import copy
import hashlib
import importlib.util
import unittest

from improvement_blobs import MAX_ASSET_BYTES

if importlib.util.find_spec('improvement_skill_patch'):
    import improvement_skill_patch as PATCH
else:
    PATCH = None


SKILL_FILE = (
    b'---\r\n'
    b'name: Report\r\n'
    b'description: Original routing\r\n'
    b'disabled: false\r\n'
    b'---\r\n'
    b'Owner rule.\r\n'
    b'Old step.\r\n'
    b'Keep suffix.\r\n'
)
OLD_LINE = b'Old step.'


def sha(data):
    """Hex SHA-256 of a byte string, the form the validator uses for every hash."""
    return hashlib.sha256(data).hexdigest()


# Field overrides that each turn an otherwise valid proposal into a rejected one.
BROKEN_PROPOSAL_FIELDS = (
    {'before_hash': 'b' * 64},
    {'version': True},
    {'start': True},
    {'end': False},
    {'start': -1},
    {'end': len(SKILL_FILE) + 1},
    {'end': SKILL_FILE.index(OLD_LINE) - 1},
    {'operation': 'replace_file'},
    {'path': 'helpers/a.py'},
    {'model': 'other'},
    {'target_id': '../target'},
    {'base_revision_id': []},
    {'angle': 'routing'},
    {'replacement': 123},
    {'replacement': 'bad\x00text'},
    {'replacement': '\ud800'},
)

# Manifest values that are empty, too long or point at evidence the patch may not cite.
OUT_OF_BOUNDS_FIELDS = (
    {'replacement': 'x' * MAX_ASSET_BYTES},
    {'hypothesis': ' '},
    {'expected_behavior': 'x' * 4001},
    {'possible_regressions': []},
    {'possible_regressions': ['']},
    {'possible_regressions': ['a'] * 17},
    {'evidence_refs': [{'kind': 'qualification', 'id': 'case-2'}]},
    {'evidence_refs': [{'kind': 'tuning_trial', 'id': 'a', 'path': 'secret'}]},
    {'evidence_refs': [{'kind': 'owner_request', 'id': '../file'}]},
)

# Frontmatter layouts the validator refuses to guess about.
UNCLEAR_FRONTMATTER = (
    b'---\nname: X\nNo closing delimiter',
    b'---\nname: X\n---not-close\n---\nBody',
    b'---\nname: X\nname: Y\n---\nBody',
    b'---\n- sequence\n---\nBody',
    b'---\nname: [broken\n---\nBody',
    b'\xef\xbb\xbf---\nname: X\n---\nBody',
    b'---\nname: &name X\ndescription: *name\n---\nBody',
)

# Paths a replacement must not introduce: the dependency list of the skill stays as it was.
NEW_DEPENDENCY_PATHS = (
    'scripts/new.py',
    '../helpers/leak.sh',
    '.claude/skills/new/SKILL.md',
    'skills/other/SKILL.md',
    'references/new.md',
    'C:\\private\\script.py',
    'helpers\\new.txt',
)


class SkillPatchTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(PATCH, 'Byte-preserving skill body patch validation is absent')
        self.base = SKILL_FILE
        self.start = SKILL_FILE.index(OLD_LINE)
        self.end = self.start + len(OLD_LINE)

    def patch(self, base=None, **changes):
        """A well-formed proposal that replaces the old step; keyword args override fields."""
        source = self.base if base is None else base
        proposal = dict(
            version=1,
            target_id='it-test',
            base_revision_id='ir-test',
            before_hash=sha(source),
            operation='replace_body_region',
            start=self.start,
            end=self.end,
            replacement='Verify the subtotal.',
            hypothesis='A subtotal check catches omitted rows.',
            failure_signature='Missing row in total.',
            expected_behavior='Every authorized row contributes once.',
            possible_regressions=['Duplicate subtotal.'],
            evidence_refs=[],
            angle='execution',
        )
        proposal.update(changes)
        return proposal

    def check(self, base, proposal, region=None):
        return PATCH.validate_body_patch(base, proposal, region)

    def assertRejected(self, base, proposal, region=None):
        with self.assertRaises(ValueError):
            self.check(base, proposal, region)

    def test_preserves_exact_prefix_suffix_frontmatter_crlf_and_non_ascii(self):
        new_text = 'Kiểm tổng, đừng đoán.\r\nGiữ nguồn.'
        want = SKILL_FILE[: self.start] + new_text.encode('utf-8') + SKILL_FILE[self.end :]

        outcome = self.check(SKILL_FILE, self.patch(replacement=new_text))
        self.assertEqual(outcome['content'], want)
        self.assertEqual(outcome['content_hash'], sha(want))
        self.assertEqual(outcome['byte_size'], len(want))
        self.assertEqual(outcome['edit_status'], 'awaiting_exact_diff')
        self.assertEqual(outcome['semantic_status'], 'unreviewed')
        self.assertNotIn('safe', outcome)

        layout = PATCH.body_layout(SKILL_FILE)
        body_at = layout['body_start']
        self.assertEqual(body_at, SKILL_FILE.index(b'Owner rule.'))
        self.assertEqual(layout['prefix_hash'], sha(SKILL_FILE[:body_at]))

    def test_region_must_be_explicit_host_selected_and_contains_entire_replacement(self):
        host_region = dict(start=self.start, end=self.end, before_hash=sha(SKILL_FILE))
        outcome = self.check(SKILL_FILE, self.patch(), host_region)
        self.assertEqual(outcome['edit_status'], 'within_owner_region')
        self.assertEqual(outcome['semantic_status'], 'unreviewed')

        # Each bad region differs from the host one in exactly one way.
        tweaks = (
            ('start', self.start + 1),
            ('end', self.end - 1),
            ('before_hash', 'a' * 64),
            ('start', True),
            ('end', len(SKILL_FILE) + 1),
            ('extra', 'caller authority'),
        )
        for key, value in tweaks:
            bad_region = dict(host_region)
            bad_region[key] = value
            with self.subTest(region=bad_region):
                self.assertRejected(SKILL_FILE, self.patch(), bad_region)

    def test_keep_base_is_valid_without_inventing_an_improvement(self):
        outcome = self.check(SKILL_FILE, self.patch(replacement='Old step.'))
        self.assertEqual(outcome['content'], SKILL_FILE)
        self.assertTrue(outcome['keep_base'])
        self.assertEqual(outcome['semantic_status'], 'unreviewed')

    def test_rejects_frontmatter_description_or_metadata_edit(self):
        for token in (b'name', b'Original routing', b'disabled', b'---'):
            at = SKILL_FILE.index(token)
            with self.subTest(token=token):
                self.assertRejected(SKILL_FILE, self.patch(start=at, end=at + len(token)))

    def test_rejects_stale_digest_closed_fields_boolean_offsets_and_wrong_surfaces(self):
        for override in BROKEN_PROPOSAL_FIELDS:
            with self.subTest(changes=repr(override)):
                self.assertRejected(SKILL_FILE, self.patch(**override))

    def test_rejects_split_utf8_codepoint_and_preserves_bom_plain_text(self):
        line = 'Đếm đầy đủ.'
        doc = ('\ufeffOriginal routing\r\n' + line + '\r\nSuffix').encode('utf-8')
        at = doc.index('Đ'.encode())
        proposal = self.patch(doc, start=at, end=at + len(line.encode()), replacement='Đối chiếu.')

        outcome = self.check(doc, proposal)
        self.assertTrue(outcome['content'].startswith(b'\xef\xbb\xbfOriginal routing\r\n'))
        # Offsets that land inside the two-byte letter must be refused at either edge.
        self.assertRejected(doc, dict(proposal, start=at + 1))
        self.assertRejected(doc, dict(proposal, end=at + 1))

    def test_rejects_ambiguous_yaml_layout_without_rewriting_it(self):
        for doc in UNCLEAR_FRONTMATTER:
            with self.subTest(base=doc), self.assertRaises(ValueError):
                PATCH.body_layout(doc)

    def test_freezes_implicit_routing_description_without_blocking_later_body(self):
        # With no description field, the first body line serves as the routing text.
        docs = (
            b'Original routing\nOld step.\n',
            b'\n  Original routing\nOld step.\n',
            b'---\nname: X\n---\n\nOriginal routing\nOld step.\n',
        )
        for doc in docs:
            route_at = doc.index(b'Original routing')
            with self.subTest(base=doc):
                self.assertRejected(doc, self.patch(doc, start=route_at, end=route_at + 3))
            step_at = doc.index(b'Old step.')
            outcome = self.check(doc, self.patch(doc, start=step_at, end=step_at + 9))
            self.assertEqual(outcome['content'][:step_at], doc[:step_at])

    def test_empty_implicit_description_cannot_become_a_new_route(self):
        for doc in (b'', b'\n  \n', b'---\nname: X\n---\n'):
            tail = len(doc)
            with self.subTest(base=doc):
                self.assertRejected(doc, self.patch(doc, start=tail, end=tail))

    def test_known_dependency_reference_inventory_cannot_change(self):
        for path in NEW_DEPENDENCY_PATHS:
            with self.subTest(reference=path):
                self.assertRejected(SKILL_FILE, self.patch(replacement='Run ' + path))

        cited = b'Use scripts/existing.py once.'
        doc = SKILL_FILE.replace(OLD_LINE, cited)
        outcome = self.check(
            doc,
            self.patch(
                doc,
                end=self.start + len(cited),
                replacement='First validate. Use scripts/existing.py once.',
            ),
        )
        self.assertEqual(outcome['reference_inventory'], ['scripts/existing.py'])
        self.assertEqual(outcome['dependency_status'], 'unresolved')

    def test_bounded_output_and_manifest_values(self):
        for override in OUT_OF_BOUNDS_FIELDS:
            with self.subTest(changes=list(override)):
                self.assertRejected(SKILL_FILE, self.patch(**override))

        # The validator must read the proposal without mutating it.
        accepted = self.patch(evidence_refs=[{'kind': 'owner_request', 'id': 'owner-event-1'}])
        snapshot = copy.deepcopy(accepted)
        self.check(SKILL_FILE, accepted)
        self.assertEqual(accepted, snapshot)


if __name__ == '__main__':
    unittest.main()
