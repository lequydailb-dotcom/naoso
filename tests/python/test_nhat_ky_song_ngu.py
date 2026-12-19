"""Release notes in two languages: CHANGELOG.md (the Vietnamese original) plus
CHANGELOG.en.md.

    python tests/run.py nhat_ky_song_ngu

The Updates page in the app reads CHANGELOG.md; a device set to English sees the
translation from CHANGELOG.en.md for every version that has one. The two files
evolve separately, so this test is the GATE: from the starting version onward,
any version in CHANGELOG.md that is missing from CHANGELOG.en.md is red. Without
it, the English file would quietly stop at whichever version someone last
remembered to translate."""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import re
import sys
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-cl-'))
import localefmt  # noqa: E402
import main  # noqa: E402

failed_labels = []
VIETNAMESE_LETTERS = re.compile('[ăđơưảãạằắẳẵặầấẩẫậẻẽẹềếểễệỉĩịỏõọồốổỗộờớởỡợủũụừứửữựỳỷỹỵ]', re.I)
FIRST_TRANSLATED = (0, 66, 0)  # English translations start at this version


def expect(label, passed, note=''):
    print(f'{"ok  " if passed else "FAIL"} {label}' + ('' if passed else f'  [{note}]'))
    if not passed:
        failed_labels.append(label)


def version_key(version):
    return tuple(int(part) for part in version.split('.'))


def releases_by_version(markdown):
    return {release['version']: release for release in main._parse_changelog(markdown)}


vi_md = (ROOT / 'CHANGELOG.md').read_text(encoding='utf-8')
en_md = (ROOT / 'CHANGELOG.en.md').read_text(encoding='utf-8')
vi_releases = releases_by_version(vi_md)
en_releases = releases_by_version(en_md)

expect('CHANGELOG.en.md đọc ra được phiên bản', len(en_releases) >= 1, len(en_releases))
expect(
    'bản tiếng Anh không có phiên bản lạ (mọi bản đều có trong CHANGELOG.md)',
    set(en_releases) <= set(vi_releases),
    set(en_releases) - set(vi_releases),
)
untranslated = sorted(
    (v for v in vi_releases if version_key(v) >= FIRST_TRANSLATED and v not in en_releases),
    key=version_key,
    reverse=True,
)
expect(
    'CHỐT: mọi phiên bản trong CHANGELOG.md đều có bản tiếng Anh',
    not untranslated,
    'thiếu: ' + ', '.join(untranslated[:5]) + ' - viết thêm khối đó vào CHANGELOG.en.md',
)
mismatched = [
    version
    for version, release in en_releases.items()
    if len(release['sections']) != len(vi_releases[version]['sections'])
    or not all(section['items'] for section in release['sections'])
]
expect(
    'mỗi phiên bản dịch có cùng số nhóm thay đổi và không nhóm nào rỗng',
    not mismatched,
    mismatched[:5],
)
# "Tiếng Việt" is the label of the language switch button in the UI, so it stays as is in
# the English file.
english_body = en_md.split('## [', 1)[1] if '## [' in en_md else ''
english_body = english_body.replace('Tiếng Việt', '')
expect(
    'phần nội dung tiếng Anh không lẫn chữ Việt',
    not VIETNAMESE_LETTERS.search(english_body),
    VIETNAMESE_LETTERS.findall(english_body)[:5],
)
expect('không em dash / en dash', chr(0x2014) not in en_md and chr(0x2013) not in en_md)
expect(
    'hai file có dòng chuyển ngôn ngữ trỏ nhau',
    '(CHANGELOG.en.md)' in vi_md and '(CHANGELOG.md)' in en_md,
)


# Run the real translation overlay offline: the copy on GitHub counts as not downloadable.
async def no_remote_translation(code, refresh=False):
    return {}


main._cl_dich_remote = no_remote_translation
newest = [dict(vi_releases[v]) for v in sorted(vi_releases, key=version_key, reverse=True)[:8]]
newest_versions = [release['version'] for release in newest]
translated = next(v for v in newest_versions if v in en_releases)
not_translated = next((v for v in newest_versions if v not in en_releases), None)

overlaid = asyncio.run(main._cl_theo_ngon_ngu(newest))
expect('không cookie: giữ nguyên tiếng Việt', overlaid == newest)
language_token = localefmt.dat_ngon_ngu_yeu_cau('en')
overlaid = {r['version']: r for r in asyncio.run(main._cl_theo_ngon_ngu(newest))}
localefmt.bo_ngon_ngu_yeu_cau(language_token)
expect(
    f'cookie en: {translated} ra bản tiếng Anh',
    overlaid[translated]['sections'] == en_releases[translated]['sections']
    and overlaid[translated].get('lang') == 'en',
)
if not_translated:
    expect(
        f'cookie en: {not_translated} chưa dịch thì giữ bản tiếng Việt',
        overlaid[not_translated]['sections'] == vi_releases[not_translated]['sections'],
    )
expect(
    'không làm bẩn danh sách gốc (cache) khi phủ bản dịch',
    newest[0]['sections'] == vi_releases[newest[0]['version']]['sections'],
)

print()
if failed_labels:
    print(f'THẤT BẠI {len(failed_labels)}: {failed_labels}')
    sys.exit(1)
print('OK - test_nhat_ky_song_ngu: tất cả pass')
