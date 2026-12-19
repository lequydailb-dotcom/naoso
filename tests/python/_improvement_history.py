"""Verbatim sources of improvement-schema versions that never shipped, kept for migration tests.

Schemas 7 to 10 were built on the M2D1 engineering branch and were never released alone: the
branch was squash-merged into main, so those commits cannot be reached from main and CI's shallow
checkout cannot `git show` them. The files under fixtures/ were copied byte for byte from the
named commits, and the SHA-256 values below pin them, so an edited fixture fails loudly instead
of quietly testing something else. They are stored as .py.txt so nothing imports or lints them as
live code. Readers of released versions are still fetched from their release commits by CI."""

from __future__ import annotations

import hashlib
import sys
import types
from pathlib import Path

FIXTURE_DIR = Path(__file__).with_name('fixtures') / 'improvement_history'
COMMIT_ALIASES = {
    '79e5985c': '79e5985c',
    '3fad8de8': '3fad8de8',
    'c93cb71825accbb7f07cb5633902d706ce0f51c9': 'c93cb718',
    'c93cb718': 'c93cb718',
    'dbdec4eb622bc46a0b025753a079b5f8821ef4a6': 'dbdec4eb',
    'dbdec4eb': 'dbdec4eb',
}
PINNED_SHA256 = {
    (
        '3fad8de8',
        'improvement_store',
    ): '6951a65738070fd3a344141b66071f615e97e590a51dcbccfe46f0a5fb9a2255',
    (
        '79e5985c',
        'improvement_candidate_schema',
    ): '6d29c83299ecc9e081912f4b3cf6f549890f71abeeb3af9684e9d3f0e66ee5da',
    (
        '79e5985c',
        'improvement_case_schema',
    ): '54554b40dc20e58d37cdcb3964fc8384ff11ae95683277352a949ad37dad6865',
    (
        '79e5985c',
        'improvement_experiment_schema',
    ): 'ac545c99df80d3bdcfef74951bd1b7342827de62820cbedd0c832b3f19abe61d',
    (
        '79e5985c',
        'improvement_operation_schema',
    ): '53bcada765678337712051b950b26cbb285b548c66c30e07526471f808530512',
    (
        '79e5985c',
        'improvement_store',
    ): '20b4c26c59b265ded362a0f2ead2688e6018552623cc0dd7ac08cd0e6b0dcaf3',
    (
        '79e5985c',
        'improvement_trial_schema',
    ): 'ac7066cdac48cf35213ed2591ed462d53d4f22955ea127904f568c69643dcae1',
    (
        '79e5985c',
        'improvement_view_schema',
    ): '50b6f5c5e7a210adb76df3271d593ea5b7f53a403078145906d7f30dc3f7d172',
    (
        'c93cb718',
        'improvement_recipe_schema',
    ): 'd3ebd255ea94e9074149d691c37451e57c61851e2108ce684784ac897f561b21',
    (
        'c93cb718',
        'improvement_store',
    ): '2cb145a20e271352e9c06a3313caa69844cfa8dae55ef15401c3d53ced7d1a06',
    (
        'dbdec4eb',
        'improvement_improver_inputs',
    ): 'cb1f6798af6e44f8801334231eb7113383ebbb6faff6a6586e9ab1e7ec1fb458',
}


def source(rev: str, module_file: str) -> bytes:
    short_id = COMMIT_ALIASES[rev]
    blob = (FIXTURE_DIR / short_id / (module_file + '.py.txt')).read_bytes()
    if hashlib.sha256(blob).hexdigest() != PINNED_SHA256[(short_id, module_file)]:
        raise AssertionError(f'historical fixture {short_id}/{module_file} changed')
    return blob


def load(rev: str, module_file: str, mod_name: str):
    mod = types.ModuleType(mod_name)
    sys.modules[mod_name] = mod
    short_id = COMMIT_ALIASES[rev]
    exec(
        compile(source(rev, module_file), f'{short_id}/server/{module_file}.py', 'exec'),
        mod.__dict__,
    )
    return mod
