"""After a Naota restart a Zalo @mention of the account itself is still recognised, without the bot
answering more group messages than before.

python tests/run.py zalo_self_mention_restart     (offline)
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import json
import os
import stat
import tempfile
import time
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-zalo-self-')
import zalo_personal_channel as zc  # noqa: E402

failures = []


def check(name, ok):
    print(('ok   ' if ok else 'FAIL ') + name)
    if not ok:
        failures.append(name)


workdir = Path(tempfile.mkdtemp(prefix='naota-self-id-test-'))
zc._SELF_ID_PATH = workdir / 'self-ids.json'
CONN = 'conn-lynx'
OWN_UID = '912345678901234567'
OTHER_UID = '823456789012345678'
GROUP = '776655443322110099'
OTHER_NAMES = ('Lynx',)
NOBODY = (False, False)
MIKA_TAG = {'text': '@Mika cười giè', 'metadata': {'mentions': [OWN_UID]}}


def forget_identity():
    """What a process restart does to the in-memory identity."""
    zc._ID_MINH.clear()


def group_echo(uid, name, self_flag=None):
    echo = {'from': uid, 'threadId': GROUP, 'threadType': 1, 'senderName': name}
    if self_flag is not None:
        echo['isSelf'] = self_flag
    zc._hoc_danh_tinh(CONN, echo)


def addressed(text, mentions=None):
    metadata = {'mentions': mentions} if mentions is not None else {}
    return zc.nhan_dien_goi(CONN, {'text': text, 'metadata': metadata}, OTHER_NAMES)


def learning_from_echoes():
    # Only a trusted echo in a group may become a saved identity.
    forget_identity()
    group_echo(OWN_UID, 'Mika', self_flag=True)
    check('a trusted echo of our own group message is cached', zc._cached_self_uid(CONN) == OWN_UID)
    if os.name == 'posix':
        check(
            'the identity cache is readable by its owner only',
            stat.S_IMODE(zc._SELF_ID_PATH.stat().st_mode) == 0o600,
        )

    forget_identity()
    tagged, is_reply = zc.nhan_dien_goi(CONN, MIKA_TAG, ten_khac=OTHER_NAMES)
    check('after a restart a real mention of Mika is still aimed at Mika', tagged and not is_reply)

    forget_identity()
    check(
        'tagging another person is not tagging the bot',
        addressed('@Đạt cười giè', [OTHER_UID]) == NOBODY,
    )
    check(
        'a plain-text @Mika without a structured mention is not trusted',
        addressed('@Mika cười giè') == NOBODY,
    )
    nearby_uid = OWN_UID[:-1] + '8'
    check(
        'a long id that is merely close is not treated as equal',
        addressed('@Mika', [nearby_uid]) == NOBODY,
    )
    check(
        'a mention list that includes Mika among others is recognised',
        addressed('@Đạt @Mika giúp với', [OTHER_UID, OWN_UID])[0],
    )


def private_echo_is_not_trusted():
    # Our own echo in a private chat cannot safely tell us the account uid.
    forget_identity()
    zc._SELF_ID_PATH.unlink()
    zc._hoc_danh_tinh(
        CONN,
        {
            'from': OTHER_UID,
            'threadId': '999999999999999999',
            'threadType': 0,
            'senderName': 'Someone',
            'isSelf': True,
        },
    )
    check('an echo in a private chat is not cached', not zc._SELF_ID_PATH.exists())


def conflicting_identity_fails_closed():
    # A different confirmed uid wipes the cached one rather than guessing.
    forget_identity()
    group_echo(OWN_UID, 'Mika', self_flag=True)
    forget_identity()
    zc.nhan_dien_goi(CONN, MIKA_TAG, OTHER_NAMES)  # loads the cached identity back
    group_echo(OTHER_UID, 'Other', self_flag=True)
    check(
        'a disagreement clears the saved uid',
        zc._cached_self_uid(CONN) == '' and zc._ID_MINH[CONN]['uid'] == '',
    )
    check(
        'after a conflict the stale id is not learned again',
        zc.nhan_dien_goi(CONN, MIKA_TAG, OTHER_NAMES) == NOBODY,
    )


def stale_or_broken_cache():
    forget_identity()
    month_old = {CONN: {'uid': OWN_UID, 'ts': time.time() - 31 * 86400}}
    zc._SELF_ID_PATH.write_text(json.dumps(month_old), encoding='utf-8')
    check('an expired self id is ignored', zc._cached_self_uid(CONN) == '')
    zc._SELF_ID_PATH.write_text('not-json', encoding='utf-8')
    check('an unreadable cache is ignored', zc._cached_self_uid(CONN) == '')


def write_session_accounts(home, accounts):
    registry = home / '.zalo-agent-cli' / 'accounts.json'
    registry.write_text(json.dumps({'accounts': accounts}), encoding='utf-8')


def session_registry():
    # Before any echo and with no cache, the connection's session folder names its single account.
    home = workdir / 'session-home'
    (home / '.zalo-agent-cli').mkdir(parents=True)
    write_session_accounts(home, [{'ownId': OWN_UID, 'name': 'Mika Shop'}])
    genuine_lookup = zc.ket_noi_theo_id
    zc.ket_noi_theo_id = (
        lambda cid: {'id': cid, 'env': {'HOME': str(home)}} if cid == CONN else None
    )
    forget_identity()
    zc._SELF_ID_PATH.unlink(missing_ok=True)
    check(
        'a structured tag of the bot is recognised through the session registry before any echo',
        addressed('@Mika Shop giá bao nhiêu', [OWN_UID])[0],
    )
    forget_identity()
    check(
        "the registry's display name recognises a typed tag of the bot",
        addressed('@Mika Shop giá bao nhiêu')[0],
    )
    forget_identity()
    check(
        'a tag of somebody else still is not the bot', addressed('@Đạt ơi', [OTHER_UID]) == NOBODY
    )

    # When echoes disagree, the registry decides only with an id the echoes actually showed.
    forget_identity()
    group_echo(OWN_UID, 'Mika Shop')
    group_echo(OTHER_UID, 'Other')
    check(
        "disagreeing echoes are settled by the registry's own id",
        zc.nhan_dien_goi(CONN, MIKA_TAG, OTHER_NAMES)[0] and zc._ID_MINH[CONN]['uid'] == OWN_UID,
    )
    forget_identity()
    group_echo(OTHER_UID, 'Other')
    group_echo('834567890123456789', 'X')
    zc.nhan_dien_goi(CONN, MIKA_TAG, OTHER_NAMES)
    check(
        'a registry id that no echo showed does not settle a disagreement',
        not zc._ID_MINH[CONN]['uid'],
    )

    # Two accounts in one folder, or no folder at all: still unknown, as before.
    write_session_accounts(
        home, [{'ownId': OWN_UID, 'name': 'Mika Shop'}, {'ownId': OTHER_UID, 'name': 'Other'}]
    )
    forget_identity()
    check(
        'a folder holding two accounts names nobody',
        zc.nhan_dien_goi(CONN, MIKA_TAG, OTHER_NAMES) == NOBODY,
    )
    zc.ket_noi_theo_id = lambda cid: {'id': cid, 'env': {}}
    forget_identity()
    check(
        'a connection without its own session folder names nobody',
        zc.nhan_dien_goi(CONN, MIKA_TAG, OTHER_NAMES) == NOBODY,
    )
    zc.ket_noi_theo_id = genuine_lookup


learning_from_echoes()
private_echo_is_not_trusted()
conflicting_identity_fails_closed()
stale_or_broken_cache()
session_registry()

print()
if failures:
    print(f'{len(failures)} FAIL')
    raise SystemExit(1)
print('ALL PASS')
