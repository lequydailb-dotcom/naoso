"""Hybrid retrieval layer: RRF fusion, dynamic widening, source affinity.

    python tests/run.py capability_index

Before this module the resolver picked capabilities by lexical match ALONE. An embedding hook
existed but only watched: its result went into the report and stopped there, with no say in the
ranking.

The SAFETY invariant that matters most: this layer only changes ORDER and SUGGESTS EXTRA
candidates. Anything widening adds still goes through `_hard_filter`, because filtering runs after
the merge. Nothing here can widen permissions, and a dedicated test locks that in.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import sys
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-capidx-')

import capability_index as ci  # noqa: E402

failures = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failures.append(label)


def gap(scores, first, second):
    return scores[first] - scores[second]


# ---- 1. RRF fusion ----
check('rrf: danh sách rỗng → rỗng', ci.rrf_fuse([]) == {})
single = ci.rrf_fuse([['a', 'b', 'c']])
check('rrf: hạng 1 điểm cao hơn hạng 2', single['a'] > single['b'] > single['c'])

# The crux: what BOTH lists agree on has to rise, even when neither list puts it first. That is
# why RRF is used instead of a weighted sum of scores.
mirrored = ci.rrf_fuse([['a', 'b'], ['b', 'a']])
check('rrf: hai bên đồng ý thì điểm gần nhau', abs(gap(mirrored, 'a', 'b')) < 1e-9)
agreed = ci.rrf_fuse([['x', 'b', 'a'], ['y', 'b', 'a']])
check(
    'rrf: mục cả hai cùng xếp cao thắng mục chỉ một bên xếp nhất',
    agreed['b'] > max(agreed['x'], agreed['y']),
)

muted = ci.rrf_fuse([['a'], ['b']], weights=[1.0, 0.0])
check('rrf: trọng số 0 thì danh sách đó bị bỏ qua', muted == ci.rrf_fuse([['a']]))
flat = gap(ci.rrf_fuse([['a', 'b']], k=1000), 'a', 'b')
steep = gap(ci.rrf_fuse([['a', 'b']], k=1), 'a', 'b')
check('rrf: k lớn làm phẳng chênh lệch', flat < steep)


# ---- 2. widen on a WEAK signal, not on a count threshold ----
def widen(*scores):
    return ci.needs_widening([{'score': s} for s in scores], 0.18, 0.10)


check('không có ứng viên → nới', widen() == 'no_candidate')
check('ứng viên tốt nhất vẫn yếu → nới', widen(0.10) == 'weak_top_score')
check('hai ứng viên đầu sát nhau (mơ hồ) → nới', widen(0.80, 0.78) == 'ambiguous_top')
check('kết quả rõ ràng → KHÔNG nới', widen(0.80, 0.40) == '')
check('một ứng viên mạnh duy nhất → KHÔNG nới', widen(0.90) == '')

# ---- 3. source affinity: small and capped ----
by_source = [
    {'capability_id': cid, 'source_id': source}
    for cid, source in (('a', 'pos'), ('b', 'pos'), ('c', 'ads'))
]
boosted = ci.source_affinity(by_source, boost=0.03, top_n=1)
check('affinity: cùng nguồn với kết quả mạnh được cộng', boosted.get('b') == 0.03)
check('affinity: nguồn khác không được cộng', 'c' not in boosted)
check('affinity: rỗng thì trả rỗng', ci.source_affinity([]) == {})


# ---- 4. apply_fusion only REORDERS: nothing added, nothing dropped ----
def lexical(*rows, **extra):
    return [dict(extra, capability_id=cid, score=score) for cid, score in rows]


pair = [
    {'capability_id': 'a', 'name': 'A', 'score': 0.50, 'source_id': 's1'},
    {'capability_id': 'b', 'name': 'B', 'score': 0.48, 'source_id': 's2'},
]
fused = ci.apply_fusion(pair, semantic_ids=['b', 'a'])
check('fusion: không thêm không bớt mục nào', len(fused) == len(pair))
check('fusion: giữ nguyên các trường gốc', all({'name', 'score'} <= set(row) for row in fused))
check(
    'fusion: có fused_score để trace đọc được vì sao đổi thứ tự',
    all('fused_score' in row for row in fused),
)
check('fusion: rỗng thì trả rỗng', ci.apply_fusion([], []) == [])
order = [row['capability_id'] for row in ci.apply_fusion(pair, [])]
check('fusion: không có semantic vẫn chạy, giữ thứ tự lexical', order == ['a', 'b'])

# The whole reason the hybrid layer exists: lexical puts c last for lack of shared keywords, yet
# semantic gets the meaning and puts it first. If hybrid had too little pull, c could never rise
# and this module would be code that runs for show.
close_call = lexical(('a', 0.50), ('b', 0.48), ('c', 0.44), source_id='s')
lifted = ci.apply_fusion(close_call, semantic_ids=['c'])
check('fusion: semantic KÉO ĐƯỢC mục lexical xếp chót lên đầu', lifted[0]['capability_id'] == 'c')

# With a CAP though: semantic must not drag junk above a very strong match.
lopsided = lexical(('manh', 0.92), ('rac', 0.20), source_id='s')
held = ci.apply_fusion(lopsided, semantic_ids=['rac'])
check(
    'fusion: semantic KHÔNG kéo được mục rác lên trên mục khớp mạnh',
    held[0]['capability_id'] == 'manh',
)

# ---- 5. SAFETY INVARIANT: widening never widens permissions ----
# The real risk of searching wider: adding candidates and forgetting to filter them lets a write
# or danger tool slip into a read-only session.
from capability_registry import CapabilityRegistry  # noqa: E402
from capability_resolver import ActorPolicy, DeterministicResolver, ResolverPolicy  # noqa: E402

EMPTY_SCHEMA = {'type': 'object', 'properties': {}}


def tool(fn, description):
    return {'fn': fn, 'name': fn, 'description': description, 'schema': EMPTY_SCHEMA}


def mcp_route(effect, mode):
    return dict(
        source_type='mcp',
        source_id='cal',
        effect=effect,
        required_mode=mode,
        health='healthy',
        call=lambda args: None,
    )


READ = ('read', 'readonly')
WRITE = ('write', 'safe')


def build_registry(prefix, entries):
    """entries: (fn, description, (effect, mode)); returns (registry, brain path)."""
    root = Path(tempfile.mkdtemp(prefix=prefix))
    brain = root / 'brain'
    registry = CapabilityRegistry(root / 'registry')
    tools = [tool(fn, description) for fn, description, _ in entries]
    routes = {fn: mcp_route(*access) for fn, _, access in entries}
    registry.refresh_tools(brain, tools, routes)
    return registry, str(brain)


def names_in(result, *keys):
    found = set()
    for key in keys:
        found.update(row['name'] for row in result.get(key) or [])
    return found


small_registry, small_brain = build_registry(
    'naota-capidx-reg-',
    [
        ('cal_list', 'doc lich calendar list xem lich', READ),
        ('cal_delete', 'xoa lich calendar delete', WRITE),
    ],
)
resolver = DeterministicResolver(small_registry)

# NOTE: capability_id is a hash (cap_...) and does NOT contain the tool name. Matching names
# against capability_id makes an assertion pass EMPTY, a trap already hit once. Compare `name`.
readonly_result = resolver.resolve('calendar', small_brain, ActorPolicy(mode='readonly'))
readonly_names = names_in(readonly_result, 'selected', 'ranked')
check(
    'quyền readonly: tool GHI không lọt vào kết quả dù có nới rộng',
    'cal_list' in readonly_names and 'cal_delete' not in readonly_names,
)

# The case above is NOT enough: with the default candidate_limit of 120 and only a few tools,
# widening never adds anything, so it does not test what it seems to. (Found by mutation: taking
# the hard filter out of widening left the test green.) Rebuild with a small limit so widening
# REALLY pulls in new candidates.
reads = [(f'cal_read_{n}', 'calendar lich doc xem', READ) for n in range(6)]
# A WRITE tool whose description matches strongly, so it is sure to be in the widened set.
wipe = ('cal_wipe', 'calendar lich xoa sach wipe delete', WRITE)
wide_registry, wide_brain = build_registry('naota-capidx-widen-', reads + [wipe])

# candidate_limit=2: the top two score close together, "ambiguous_top", so widening really runs.
# (limit=1 is no good: one strong candidate alone makes needs_widening say it is sure enough.)
narrow = DeterministicResolver(wide_registry, ResolverPolicy(candidate_limit=2, widen_factor=8))
widened = names_in(
    narrow.resolve('calendar lich', wide_brain, ActorPolicy(mode='readonly')), 'ranked'
)
check('widening THẬT SỰ nạp thêm ứng viên (nếu không thì test dưới vô nghĩa)', len(widened) > 1)
check('widening nạp thêm nhưng tool GHI vẫn bị hard filter chặn', 'cal_wipe' not in widened)

# And the other way round: with enough permission the write tool shows up, proving it IS in the
# widened set.
widened_full = names_in(
    narrow.resolve('calendar lich', wide_brain, ActorPolicy(mode='full')), 'ranked'
)
check('quyền full thì đúng tool ghi đó xuất hiện qua widening', 'cal_wipe' in widened_full)

full_names = names_in(resolver.resolve('calendar', small_brain, ActorPolicy(mode='full')), 'ranked')
check(
    'quyền full thì thấy nhiều hơn quyền readonly (lọc thật sự có tác dụng)',
    len(full_names) > len(readonly_names),
)

check('report nêu widen_reason để đọc trên trang Chẩn đoán', 'widen_reason' in readonly_result)

# A query that matches nothing: widen, and still invent no result.
miss = resolver.resolve('zzzz khong khop gi ca', small_brain, ActorPolicy(mode='full'))
check('truy vấn không khớp: không bịa ra selected', not miss.get('selected'))

print()
if failures:
    print(f'THẤT BẠI {len(failures)}: {failures}')
    sys.exit(1)
print('OK - test_capability_index: tất cả pass')
