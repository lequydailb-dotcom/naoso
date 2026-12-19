"""Facebook Pages over the Graph API with the owner's own app (BYO). Run by hand or in CI:

    python tests/run.py meta_pages

Offline: the plugin's _get/_post/_post_file/... helpers are swapped for fakes. Covers the bundled
plugin: every tool is registered with the right min_mode (reads readonly, posting and replying
full), the not-connected gate, Page selection (a single Page is picked on its own, several need a
name), posting with the Page token, replies, reading comments with the Page guessed from post_id,
scheduling, edit/delete, the Messenger card as the only connection, several sign-ins at once, and
fb_pages_list never leaking a Page access_token.
"""

from _paths import ROOT  # noqa: E402  (also puts server/ on sys.path, see tests/python/_paths.py)

import asyncio
import importlib.util
import json
import os
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-metapages-'))

PLUGIN_FILE = ROOT / 'system' / 'plugins' / 'meta-pages-graph' / 'plugin.py'
VN_ZONE = ZoneInfo('Asia/Ho_Chi_Minh')

failed = []


def check(label, passed):
    print(f'{"ok  " if passed else "FAIL "}{label}')
    if not passed:
        failed.append(label)


def load_plugin(module_name):
    """A fresh copy of the plugin module, so each section patches its own globals."""
    spec = importlib.util.spec_from_file_location(module_name, str(PLUGIN_FILE))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def says_ok(reply):
    return '"ok": true' in reply.lower()


# The connector template `facebook-pages` moved out of `system/mcp-catalog.json` into the
# `naota.facebook-pages` pack of the store repo (vuongtex/naota-store), together with the checks on
# its shape (provider, scopes, fields, default_perm, tool classes, warning text); `tools/kiem-tra.py`
# there runs them on every Pull Request. A copy here would only guard a snapshot, since the store
# can change that data without a new Naota release. The plugin below is app code, so it stays here.


class Registry:
    """Collects what the plugin registers, keyed by tool name."""

    def __init__(self):
        self.by_name = {}

    def register_tool(
        self, name, description, handler, schema=None, min_mode='readonly', check_fn=None, **extra
    ):
        self.by_name[name] = {'handler': handler, 'min_mode': min_mode, 'check_fn': check_fn}


READ_TOOLS = (
    'fb_pages_list',
    'fb_page_posts',
    'fb_page_comments',
    'fb_page_scheduled',
    'fb_page_insights',
)
WRITE_TOOLS = (
    'fb_page_post',
    'fb_page_photo',
    'fb_page_album',
    'fb_page_video',
    'fb_page_edit',
    'fb_page_delete',
    'fb_page_reply',
)

plugin = load_plugin('meta_pages_graph_test')
registry = Registry()
plugin.register(registry)
# The handler section swaps _rupload for a fake; the streaming check at the end needs this one.
genuine_rupload = plugin._rupload
modes = {name: tool['min_mode'] for name, tool in registry.by_name.items()}
check('the plugin registers all 12 tools', set(modes) == set(READ_TOOLS) | set(WRITE_TOOLS))
check('read tools are readonly', all(modes[name] == 'readonly' for name in READ_TOOLS))
check(
    'write tools (post/photo/album/video/edit/delete/reply) need full',
    all(modes[name] == 'full' for name in WRITE_TOOLS),
)

plugin._connected_id = lambda: None
plugin._messenger_pages = lambda: []
check(
    'the gate blocks while no Fanpage is connected', 'Chưa nối Fanpage' in (plugin._check() or '')
)


class NoVault:
    vault_root = None


async def single_connection_handlers():
    """One facebook-pages sign-in; every Graph call is answered by fakes."""
    plugin._connected_id = lambda: 'cfbp'

    async def user_token():
        return 'USERTOK'

    plugin._token = user_token

    last = {}
    shop_a = {
        'id': 'P1',
        'name': 'Shop A',
        'category': 'Retail',
        'access_token': 'PTOKA',
        'tasks': ['MANAGE', 'CREATE_CONTENT'],
    }
    accounts = {'data': [shop_a]}

    async def graph_get(path, params, token):
        last['get'] = (path, params, token)
        if path == 'me/accounts':
            return accounts
        if path.endswith('/comments'):
            return {'data': [{'id': 'c1', 'message': 'hay qua', 'from': {'name': 'Khach'}}]}
        if path.endswith('/feed'):
            return {'data': [{'id': 'P1_10', 'message': 'hi', 'permalink_url': 'http://x'}]}
        return {'data': []}

    async def graph_post(path, data, token):
        last['post'] = (path, data, token)
        return {'id': 'NEWID'}

    plugin._get = graph_get
    plugin._post = graph_post

    def posted(path, **fields):
        sent_path, sent, sent_token = last['post']
        same_fields = all(sent.get(key) == value for key, value in fields.items())
        return sent_path == path and sent_token == 'PTOKA' and same_fields

    listing = await plugin._list({}, None)
    check('fb_pages_list names the Page', 'Shop A' in listing)
    check('fb_pages_list never shows the Page access_token', 'PTOKA' not in listing)

    page_id, page_token, _name, problem = await plugin._resolve_page({}, 'USERTOK')
    check(
        '_resolve_page picks the only Page and its Page token',
        (page_id, page_token, problem) == ('P1', 'PTOKA', None),
    )

    await plugin._posts({}, None)
    check(
        'fb_page_posts reads P1/feed with the Page token, not the user token',
        last['get'][0] == 'P1/feed' and last['get'][2] == 'PTOKA',
    )

    await plugin._comments({'post_id': 'P1_10'}, None)
    check(
        'fb_page_comments reads <post>/comments with the Page token',
        last['get'][0] == 'P1_10/comments' and last['get'][2] == 'PTOKA',
    )
    check(
        'fb_page_comments without post_id is an ERROR',
        (await plugin._comments({}, None)).startswith('ERROR'),
    )

    published = await plugin._publish({'message': 'Xin chao ca nha'}, None)
    check(
        'fb_page_post sends the message to P1/feed with the Page token',
        posted('P1/feed', message='Xin chao ca nha'),
    )
    check('fb_page_post answers ok with the post id', says_ok(published) and 'NEWID' in published)
    check(
        'fb_page_post with neither message nor link is an ERROR',
        (await plugin._publish({}, None)).startswith('ERROR'),
    )

    replied = await plugin._reply({'comment_id': 'c1', 'message': 'Cam on ban'}, None)
    check(
        'fb_page_reply posts to c1/comments with the Page token',
        posted('c1/comments', message='Cam on ban'),
    )
    check('fb_page_reply answers ok with the reply id', says_ok(replied) and 'NEWID' in replied)
    check(
        'fb_page_reply without a message is an ERROR',
        (await plugin._reply({'comment_id': 'c1'}, None)).startswith('ERROR'),
    )
    check(
        'fb_page_reply without comment_id or post_id is an ERROR',
        (await plugin._reply({'message': 'hi'}, None)).startswith('ERROR'),
    )

    # A photo given as a link needs no vault.
    by_link = await plugin._publish_photo(
        {'photo': 'https://ex.com/a.jpg', 'message': 'cap'}, NoVault()
    )
    check(
        'fb_page_photo with a link posts url + caption to P1/photos with the Page token',
        posted('P1/photos', url='https://ex.com/a.jpg', caption='cap'),
    )
    check('fb_page_photo answers ok', says_ok(by_link))
    check(
        'fb_page_photo without a photo is an ERROR',
        (await plugin._publish_photo({}, NoVault())).startswith('ERROR'),
    )

    # A photo given as a vault file goes up as multipart.
    vault = Path(tempfile.mkdtemp(prefix='naota-fbvault-'))
    (vault / 'attachments').mkdir()
    (vault / 'attachments' / 'a.jpg').write_bytes(b'img')

    class InVault:
        vault_root = str(vault)

    uploads = {}

    async def graph_post_file(path, file_path, data, token, base=plugin.GRAPH, timeout=900):
        uploads['args'] = (path, str(file_path), data, token, base)
        return {'id': 'PH1', 'post_id': 'P1_PH'}

    plugin._post_file = graph_post_file
    from_file = await plugin._publish_photo({'photo': 'attachments/a.jpg'}, InVault())
    up_path, up_file, _data, up_token, _base = uploads['args']
    check(
        'fb_page_photo with a vault file uploads that file with the Page token',
        up_path == 'P1/photos' and up_file.endswith('a.jpg') and up_token == 'PTOKA',
    )
    check(
        'fb_page_photo with a file answers ok with the photo id',
        says_ok(from_file) and 'PH1' in from_file,
    )
    outside = await plugin._publish_photo({'photo': '../ben-ngoai.jpg'}, InVault())
    check('fb_page_photo refuses a file outside the vault', outside.startswith('ERROR'))
    nowhere = await plugin._publish_photo({'photo': 'attachments/a.jpg'}, NoVault())
    check(
        'fb_page_photo with a file path but no vault or staging is an ERROR',
        nowhere.startswith('ERROR'),
    )

    # Files pasted into the chat box land in STATE_DIR/.staging and must be postable (a real
    # report: the owner's own photo was refused because no working vault could be found).
    import config

    state_dir = Path(config.STATE_DIR)
    staged = state_dir / '.staging' / 'up_x'
    staged.mkdir(parents=True, exist_ok=True)
    (staged / 'demo.jpg').write_bytes(b'img')
    absolute = await plugin._publish_photo({'photo': str(staged / 'demo.jpg')}, NoVault())
    check('fb_page_photo posts an absolute path inside staging', says_ok(absolute))
    relative = await plugin._publish_photo({'photo': 'up_x/demo.jpg'}, NoVault())
    check('fb_page_photo posts a path relative to staging', says_ok(relative))
    settings_file = await plugin._publish_photo(
        {'photo': str(state_dir / 'settings.json')}, NoVault()
    )
    check(
        'fb_page_photo refuses a STATE_DIR file outside .staging',
        settings_file.startswith('ERROR'),
    )

    # Video: a link becomes file_url, a vault file goes to the graph-video host.
    video_link = await plugin._publish_video(
        {'video': 'https://ex.com/v.mp4', 'message': 'mo ta', 'title': 'T'}, NoVault()
    )
    sent_path, sent, _tok = last['post']
    check(
        'fb_page_video with a link posts file_url + description + title to P1/videos',
        sent_path == 'P1/videos'
        and (sent.get('file_url'), sent.get('description'), sent.get('title'))
        == ('https://ex.com/v.mp4', 'mo ta', 'T'),
    )
    check('fb_page_video answers ok (Facebook keeps processing it)', says_ok(video_link))
    (vault / 'clip.mp4').write_bytes(b'vid')
    await plugin._publish_video({'video': 'clip.mp4'}, InVault())
    check(
        'fb_page_video with a file uploads through the graph-video host',
        uploads['args'][0] == 'P1/videos' and uploads['args'][4] == plugin.GRAPH_VIDEO,
    )
    check(
        'fb_page_video without a video is an ERROR',
        (await plugin._publish_video({}, NoVault())).startswith('ERROR'),
    )

    # A cover image rides in the same multipart request, as the field `thumb`.
    multipart = {}

    async def graph_multipart(path, files, data, token, base=plugin.GRAPH, timeout=900):
        named = {field: str(where) for field, where in (files or {}).items()}
        multipart['args'] = (path, named, dict(data or {}), token, base)
        return {'id': 'V1'}

    plugin._post_multipart = graph_multipart
    (vault / 'bia.jpg').write_bytes(b'jpg')
    with_cover = await plugin._publish_video(
        {'video': 'clip.mp4', 'thumbnail': 'bia.jpg'}, InVault()
    )
    mp_path, mp_files, mp_data, _tok, mp_base = multipart['args']
    check(
        'fb_page_video(file+thumbnail): source + thumb in one upload to graph-video',
        mp_path == 'P1/videos'
        and set(mp_files) == {'source', 'thumb'}
        and mp_files['thumb'].endswith('bia.jpg')
        and mp_base == plugin.GRAPH_VIDEO
        and '"thumbnail"' in with_cover,
    )
    await plugin._publish_video(
        {'video': 'https://ex.com/v.mp4', 'thumbnail': 'bia.jpg'}, InVault()
    )
    _path, mp_files, mp_data, _tok, _base = multipart['args']
    check(
        'fb_page_video(URL+thumbnail): file_url plus the thumb file',
        set(mp_files) == {'thumb'} and mp_data.get('file_url') == 'https://ex.com/v.mp4',
    )
    cover_link = await plugin._publish_video(
        {'video': 'clip.mp4', 'thumbnail': 'https://ex.com/a.jpg'}, InVault()
    )
    check('fb_page_video refuses a cover given as a link', cover_link.startswith('ERROR'))
    (vault / 'bia.gif').write_bytes(b'gif')
    cover_gif = await plugin._publish_video(
        {'video': 'clip.mp4', 'thumbnail': 'bia.gif'}, InVault()
    )
    check('fb_page_video refuses a cover that is not jpg/png', cover_gif.startswith('ERROR'))

    # reel=true runs start, rupload, thumbnails (is_preferred), then finish as PUBLISHED.
    reel_calls = []

    async def reel_post(path, data, token):
        fields = dict(data or {})
        reel_calls.append(('post', path, fields))
        if fields.get('upload_phase') == 'start':
            return {'video_id': 'R1'}
        return {'success': True}

    async def reel_rupload(video_id, path, url, token):
        reel_calls.append(('rupload', video_id, str(path)))
        return {'success': True}

    async def reel_post_file(path, file_path, data, token, base=plugin.GRAPH, timeout=900):
        reel_calls.append(('file', path, dict(data or {})))
        return {'success': True}

    plugin._post, plugin._rupload, plugin._post_file = reel_post, reel_rupload, reel_post_file
    reel = await plugin._publish_video(
        {'video': 'clip.mp4', 'thumbnail': 'bia.jpg', 'reel': True, 'message': 'mo ta'}, InVault()
    )
    expected_steps = [
        ('post', 'P1/video_reels'),
        ('rupload', 'R1'),
        ('file', 'R1/thumbnails'),
        ('post', 'P1/video_reels'),
    ]
    check(
        'fb_page_video(reel) goes start, rupload, thumbnails, finish',
        [(kind, target) for kind, target, _extra in reel_calls] == expected_steps,
    )
    cover_fields, finish_fields = reel_calls[2][2], reel_calls[3][2]
    check(
        'fb_page_video(reel): preferred cover, then PUBLISHED with the description',
        cover_fields.get('is_preferred') == 'true'
        and finish_fields.get('video_state') == 'PUBLISHED'
        and finish_fields.get('description') == 'mo ta',
    )
    check(
        'fb_page_video(reel) reports the cover as attached', 'đã gắn' in reel and '"reel"' in reel
    )
    plugin._post, plugin._post_file = graph_post, graph_post_file

    # Album: each photo goes up with published=false, then ONE /feed post gathers them.
    sent_log = []

    async def logging_post(path, data, token):
        sent_log.append((path, dict(data or {}), token))
        return {'id': f'M{len(sent_log)}'}

    def media_id(fields, slot):
        return json.loads(fields.get(f'attached_media[{slot}]', '{}')).get('media_fbid')

    plugin._post = logging_post
    album = await plugin._publish_album(
        {'photos': ['https://ex.com/1.jpg', 'attachments/a.jpg'], 'message': 'Bộ ảnh'}, InVault()
    )
    first_path, first_fields, _tok = sent_log[0]
    check(
        'fb_page_album uploads a linked photo with published=false',
        first_path == 'P1/photos'
        and first_fields.get('url') == 'https://ex.com/1.jpg'
        and first_fields.get('published') == 'false',
    )
    check(
        'fb_page_album uploads a file photo through _post_file with published=false',
        uploads['args'][0] == 'P1/photos' and uploads['args'][2].get('published') == 'false',
    )
    feed_path, feed_fields, _tok = sent_log[-1]
    check(
        'fb_page_album ends with one P1/feed post carrying the message and every photo',
        feed_path == 'P1/feed'
        and feed_fields.get('message') == 'Bộ ảnh'
        and (media_id(feed_fields, 0), media_id(feed_fields, 1)) == ('M1', 'PH1'),
    )
    check(
        'fb_page_album answers ok with the photo count', says_ok(album) and '"photos": 2' in album
    )
    lone = await plugin._publish_album({'photos': ['https://ex.com/1.jpg']}, NoVault())
    check(
        'fb_page_album with one photo is an ERROR pointing to fb_page_photo',
        lone.startswith('ERROR'),
    )
    eleven = [f'https://ex.com/{n}.jpg' for n in range(11)]
    too_many = await plugin._publish_album({'photos': eleven}, NoVault())
    check(
        'fb_page_album with 11 photos is an ERROR naming the limit of 10',
        too_many.startswith('ERROR') and '10' in too_many,
    )
    sent_log.clear()
    await plugin._publish_album({'photos': 'https://ex.com/1.jpg, https://ex.com/2.jpg'}, NoVault())
    check(
        'fb_page_album also reads photos as a comma separated string',
        len(sent_log) == 3 and sent_log[-1][0] == 'P1/feed',
    )

    # Scheduling: the post waits in the Page's own schedule instead of going out now.
    plugin._owner_tz = lambda: VN_ZONE
    later = int(time.time()) + 3 * 86400
    sent_log.clear()
    scheduled = await plugin._publish({'message': 'Sale cuối tuần', 'schedule_at': later}, None)
    path, fields, token = sent_log[-1]
    check(
        'scheduled fb_page_post: P1/feed with published=false, scheduled_publish_time, SCHEDULED',
        path == 'P1/feed'
        and token == 'PTOKA'
        and fields.get('published') == 'false'
        and fields.get('scheduled_publish_time') == str(later)
        and fields.get('unpublished_content_type') == 'SCHEDULED',
    )
    check(
        'scheduled fb_page_post answers scheduled with a readable time',
        all(
            part in scheduled for part in ('"scheduled": true', '"scheduled_for"', 'fb_page_delete')
        ),
    )
    sent_log.clear()
    await plugin._publish({'message': 'Đăng ngay'}, None)
    now_fields = sent_log[-1][1]
    check(
        'without a schedule the post goes out now, with no schedule fields',
        'published' not in now_fields and 'scheduled_publish_time' not in now_fields,
    )

    # A time without a zone is read in the owner's zone.
    wall_clock = datetime.fromtimestamp(later, VN_ZONE).replace(second=0, microsecond=0)
    stamp, problem = plugin._parse_schedule({'schedule_at': wall_clock.strftime('%Y-%m-%dT%H:%M')})
    check(
        'schedule_at in ISO with no zone means Vietnam time',
        problem is None and stamp == int(wall_clock.timestamp()),
    )
    spaced, _problem = plugin._parse_schedule(
        {'schedule_at': wall_clock.strftime('%Y-%m-%d %H:%M')}
    )
    check('schedule_at with a space instead of T is understood', spaced == stamp)
    from_millis, _problem = plugin._parse_schedule({'schedule_at': str(later * 1000)})
    check('schedule_at in milliseconds becomes seconds', from_millis == later)
    check(
        'an empty schedule_at means post now',
        plugin._parse_schedule({'schedule_at': ''}) == (None, None),
    )
    _stamp, too_soon = plugin._parse_schedule({'schedule_at': int(time.time()) + 300})
    check(
        'schedule_at under 10 minutes away is an ERROR stating the 10 minute rule',
        bool(too_soon) and too_soon.startswith('ERROR') and '10 phút' in too_soon,
    )
    _stamp, unreadable = plugin._parse_schedule({'schedule_at': 'thứ hai tuần sau'})
    check(
        'an unreadable schedule_at is an ERROR with an example',
        bool(unreadable) and unreadable.startswith('ERROR') and '2026-11-25T09:00' in unreadable,
    )
    sent_log.clear()
    near = await plugin._publish({'message': 'x', 'schedule_at': int(time.time()) + 60}, None)
    check('a time too close never reaches Facebook', near.startswith('ERROR') and not sent_log)

    # A scheduled album uploads temporary photos and puts the schedule on the /feed post.
    sent_log.clear()
    uploads.clear()
    scheduled_album = await plugin._publish_album(
        {
            'photos': ['https://ex.com/1.jpg', 'attachments/a.jpg'],
            'message': 'Album',
            'schedule_at': later,
        },
        InVault(),
    )
    first_path, first_fields, _tok = sent_log[0]
    check(
        'scheduled album: the linked photo goes up published=false + temporary=true',
        first_path == 'P1/photos'
        and first_fields.get('published') == 'false'
        and first_fields.get('temporary') == 'true',
    )
    file_fields = uploads['args'][2]
    check(
        'scheduled album: the file photo goes up temporary=true',
        file_fields.get('temporary') == 'true' and file_fields.get('published') == 'false',
    )
    feed_path, feed_fields, _tok = sent_log[-1]
    check(
        'scheduled album: one /feed post with every photo and the time',
        feed_path == 'P1/feed'
        and feed_fields.get('scheduled_publish_time') == str(later)
        and media_id(feed_fields, 1) == 'PH1'
        and '"photos": 2' in scheduled_album
        and '"scheduled": true' in scheduled_album,
    )
    sent_log.clear()
    await plugin._publish_album(
        {'photos': ['https://ex.com/1.jpg', 'https://ex.com/2.jpg']}, NoVault()
    )
    check('an album posted now does not mark photos temporary', 'temporary' not in sent_log[0][1])

    # A scheduled single photo follows Meta's documented route: temporary upload, then one /feed.
    sent_log.clear()
    scheduled_photo = await plugin._publish_photo(
        {'photo': 'https://ex.com/1.jpg', 'message': 'Một ảnh', 'schedule_at': later},
        NoVault(),
    )
    check(
        'scheduled fb_page_photo: temporary upload, then /feed with the time and caption',
        len(sent_log) == 2
        and sent_log[0][1].get('temporary') == 'true'
        and sent_log[1][0] == 'P1/feed'
        and sent_log[1][1].get('message') == 'Một ảnh'
        and sent_log[1][1].get('scheduled_publish_time') == str(later)
        and '"scheduled": true' in scheduled_photo,
    )

    # fb_page_scheduled lists waiting posts sorted by publish time, with a readable time.
    seen = {}

    async def schedule_get(path, params, token):
        seen['call'] = (path, params, token)
        if path == 'me/accounts':
            return accounts
        waiting = [
            {'id': 'P1_B', 'message': 'sau', 'scheduled_publish_time': later + 3600},
            {'id': 'P1_A', 'message': 'trước', 'scheduled_publish_time': float(later)},
        ]
        return {'data': waiting}

    plugin._get = schedule_get
    queue_text = await plugin._scheduled({}, None)
    plugin._get = graph_get
    check(
        'fb_page_scheduled reads P1/scheduled_posts with the Page token',
        seen['call'][0] == 'P1/scheduled_posts' and seen['call'][2] == 'PTOKA',
    )
    queue = json.loads(queue_text)
    check(
        'fb_page_scheduled sorts by publish time and adds scheduled_for',
        [row['id'] for row in queue['data']] == ['P1_A', 'P1_B']
        and queue['data'][0].get('scheduled_for')
        and queue['count'] == 2,
    )
    check('fb_page_scheduled never shows the token', 'PTOKA' not in queue_text)

    # fb_page_edit changes the message of a live post; the Page comes from post_id.
    sent_log.clear()
    edited = await plugin._edit_post({'post_id': 'P1_10', 'message': 'Nội dung sửa lại'}, None)
    path, fields, token = sent_log[-1]
    check(
        'fb_page_edit posts the NEW message to the post id with the Page token',
        path == 'P1_10' and fields.get('message') == 'Nội dung sửa lại' and token == 'PTOKA',
    )
    check('fb_page_edit answers ok', says_ok(edited))
    check(
        'fb_page_edit without a message is an ERROR',
        (await plugin._edit_post({'post_id': 'P1_10'}, None)).startswith('ERROR'),
    )
    check(
        'fb_page_edit without post_id is an ERROR',
        (await plugin._edit_post({'message': 'x'}, None)).startswith('ERROR'),
    )

    # fb_page_delete cannot be undone, so the post is read FIRST; a post that cannot be read
    # must never get a DELETE (no blind delete on a wrong id).
    deleted = []

    async def graph_delete(path, token):
        deleted.append((path, token))
        return {'success': True}

    async def get_known_post(path, params, token):
        if path == 'P1_99':
            return {'error': {'message': 'Unsupported get request'}}
        if path == 'P1_10':
            return {
                'id': 'P1_10',
                'message': 'Bài cũ cần xoá',
                'created_time': '2026-07-28T01:00:00+0000',
            }
        return await graph_get(path, params, token)

    plugin._delete = graph_delete
    plugin._get = get_known_post
    gone = await plugin._delete_post({'post_id': 'P1_10'}, None)
    check(
        'fb_page_delete sends DELETE for that post_id with the Page token',
        bool(deleted) and deleted[-1] == ('P1_10', 'PTOKA'),
    )
    check(
        'fb_page_delete answers ok and quotes what was deleted',
        says_ok(gone) and 'Bài cũ cần xoá' in gone,
    )
    check('fb_page_delete says it cannot be restored', 'KHÔNG khôi phục' in gone)
    deletes_so_far = len(deleted)
    unreadable_post = await plugin._delete_post({'post_id': 'P1_99'}, None)
    check(
        'fb_page_delete on an unreadable post is an ERROR and sends no DELETE',
        unreadable_post.startswith('ERROR') and len(deleted) == deletes_so_far,
    )
    check(
        'fb_page_delete without post_id is an ERROR',
        (await plugin._delete_post({}, None)).startswith('ERROR'),
    )
    plugin._get = graph_get

    # Several Pages: no name gives an error listing them; a name picks the right one.
    accounts['data'].append(
        {'id': 'P2', 'name': 'Shop B', 'category': 'Retail', 'access_token': 'PTOKB'}
    )
    *_unused, ambiguous = await plugin._resolve_page({}, 'USERTOK')
    check(
        '_resolve_page with several Pages and no choice is an ERROR listing them',
        bool(ambiguous)
        and ambiguous.startswith('ERROR')
        and 'Shop A' in ambiguous
        and 'Shop B' in ambiguous,
    )
    page_id, page_token, _name, problem = await plugin._resolve_page({'page': 'Shop B'}, 'USERTOK')
    check(
        '_resolve_page matches a Page by name',
        (page_id, page_token, problem) == ('P2', 'PTOKB', None),
    )

    check(
        '_fmt turns a Graph error into an ERROR line',
        plugin._fmt({'error': {'message': 'boom'}}).startswith('ERROR: Facebook API: boom'),
    )


asyncio.run(single_connection_handlers())


# With no facebook-pages connection, the Pages of the Messenger card are used instead.
messenger_plugin = load_plugin('meta_pages_graph_msc')
import channel_accounts  # noqa: E402

MESSENGER_PAGE = '1234567890123'
_account, _err = channel_accounts.create_account(
    {
        'channel': 'messenger',
        'token': f'{MESSENGER_PAGE} EAApagetokenmessenger{"x" * 40} {"d" * 32}',
        'external_id': MESSENGER_PAGE,
        'meta': {'bot_name': 'Shop Messenger'},
        'label': 'Shop Messenger',
    }
)


async def messenger_card_only():
    p = messenger_plugin
    p._connected_id = lambda: None
    check('one connection: the gate passes with a Page on the Messenger card', p._check() is None)
    token = await p._token()
    check('one connection: _token points at the Messenger card', token == p.MESSENGER)
    pages, problem = await p._pages(token)
    only = pages[0] if pages and len(pages) == 1 else {}
    check(
        'one connection: the Page comes from the Messenger account, with its Page token',
        problem is None
        and (only.get('id'), only.get('name')) == (MESSENGER_PAGE, 'Shop Messenger')
        and only.get('access_token', '').startswith('EAApagetokenmessenger'),
    )

    gets, last_post = [], {}

    async def graph_get(path, params, token):
        gets.append(path)
        return {'data': []}

    async def graph_post(path, data, token):
        last_post['call'] = (path, data, token)
        return {'id': 'NEW'}

    p._get, p._post = graph_get, graph_post
    await p._publish({'message': 'Chào cả nhà'}, None)
    path, _data, token = last_post['call']
    check(
        'one connection: posting uses the Page token and never calls /me/accounts',
        path == f'{MESSENGER_PAGE}/feed'
        and token.startswith('EAApagetokenmessenger')
        and 'me/accounts' not in gets,
    )
    listing = await p._list({}, None)
    check(
        'one connection: fb_pages_list shows the Page and never its token',
        'Shop Messenger' in listing and 'EAApagetokenmessenger' not in listing,
    )
    denied = p._fmt({'error': {'code': 200, 'message': '(#200) not allowed'}})
    check(
        'one connection: a missing posting permission says how to fix it',
        'pages_manage_posts' in denied,
    )

    # A real facebook-pages connection still takes precedence.
    p._connected_ids = lambda: ['cfbp']
    import oauth_mcp

    async def bearer(connection_id):
        return {'Authorization': 'Bearer USERTOK2'}

    saved = oauth_mcp.auth_headers
    oauth_mcp.auth_headers = bearer
    try:
        check(
            'one connection: an existing facebook-pages connection still wins',
            await p._token() == 'USERTOK2',
        )
    finally:
        oauth_mcp.auth_headers = saved


asyncio.run(messenger_card_only())


# Several facebook-pages connections: every enabled sign-in is used, a disabled one never.
multi_plugin = load_plugin('meta_pages_graph_multi')


def pages_reply(*pages):
    return {'data': [{'id': pid, 'name': name, 'access_token': tok} for pid, name, tok in pages]}


async def several_connections():
    import mcp_store
    import oauth_mcp

    p = multi_plugin
    connections = [
        {'id': 'A', 'connector_id': 'facebook-pages', 'enabled': True},
        {'id': 'B', 'connector_id': 'facebook-pages', 'enabled': True},
        {'id': 'C', 'connector_id': 'facebook-pages', 'enabled': True},  # never signed in
        {'id': 'X', 'connector_id': 'google-sheets', 'enabled': True},
    ]
    signed_in = {'A', 'B', 'X'}
    by_user_token = {
        'TOKA': pages_reply(('PA', 'Shop A', 'PTOKA'), ('PS', 'Shared', 'PTOKS_A')),
        'TOKB': pages_reply(('PB', 'Shop B', 'PTOKB'), ('PS', 'Shared', 'PTOKS_B')),
    }
    requests = []

    async def bearer(connection_id):
        return {'Authorization': f'Bearer TOK{connection_id}'}

    async def graph_get(path, params, token):
        requests.append((path, token))
        if path != 'me/accounts':
            return {'data': [{'id': path, 'message': 'post'}]}
        return by_user_token.get(token, {'error': {'message': 'bad token'}})

    saved = (mcp_store.list_connections, oauth_mcp.status, oauth_mcp.auth_headers)
    mcp_store.list_connections = lambda: [dict(row) for row in connections]
    oauth_mcp.status = lambda cid: {'connected': cid in signed_in}
    oauth_mcp.auth_headers = bearer
    p._get = graph_get
    p._messenger_pages = lambda: []
    try:
        check(
            'several connections: every enabled, signed-in one is used, in order',
            p._connected_ids() == ['A', 'B'] and p._connected_id() == 'A',
        )
        tokens = await p._token()
        check('several connections: one token per connection', tokens == ('TOKA', 'TOKB'))
        pages, problem = await p._pages(tokens)
        check(
            'several connections: the Pages of both sign-ins, a shared Page once',
            problem is None and [page['id'] for page in pages] == ['PA', 'PS', 'PB'],
        )
        listing = await p._list({}, None)
        check(
            'several connections: fb_pages_list shows both and no token',
            'Shop A' in listing
            and 'Shop B' in listing
            and 'PTOK' not in listing
            and 'TOKA' not in listing,
        )
        requests.clear()
        feed = await p._posts({'page_id': 'PB'}, None)
        check(
            'several connections: a Page of the SECOND connection is read with its own Page token',
            ('PB/feed', 'PTOKB') in requests and not feed.startswith('ERROR'),
        )

        # Switching A off: its token is never sent and its Pages disappear.
        connections[0]['enabled'] = False
        requests.clear()
        check('a disabled connection is skipped', p._connected_ids() == ['B'])
        check(
            'a disabled connection: the remaining one gives a plain token',
            await p._token() == 'TOKB',
        )
        listing = await p._list({}, None)
        check(
            'a disabled connection: its token is never sent and its Pages are not listed',
            'Shop B' in listing
            and 'Shop A' not in listing
            and 'TOKA' not in {token for _path, token in requests},
        )

        # Everything off, and no Messenger card either: nothing is connected.
        connections[1]['enabled'] = False
        check(
            'every connection disabled: not connected',
            p._connected_id() is None
            and await p._token() is None
            and 'Chưa nối Fanpage' in (p._check() or ''),
        )

        # One broken sign-in leaves the other's Pages; two broken ones surface the error.
        connections[0]['enabled'] = connections[1]['enabled'] = True
        pages, problem = await p._pages(('TOKBAD', 'TOKB'))
        check(
            "one failing sign-in does not hide the other's Pages",
            problem is None and [page['id'] for page in pages] == ['PB', 'PS'],
        )
        pages, problem = await p._pages(('TOKBAD', 'TOKBAD2'))
        check(
            'every sign-in failing: the error is reported',
            pages is None and 'bad token' in str(problem),
        )
    finally:
        mcp_store.list_connections, oauth_mcp.status, oauth_mcp.auth_headers = saved


asyncio.run(several_connections())


async def gather(stream):
    return [piece async for piece in stream]


def rupload_streams_the_file():
    """A Reel upload reads the file in pieces (a 1GB video must not sit in memory) and sends its size."""
    import httpx

    captured = {}

    def answer(request):
        captured.update(body=request.read(), headers=dict(request.headers), url=str(request.url))
        return httpx.Response(200, json={'success': True})

    RealClient = httpx.AsyncClient

    class MockedClient(RealClient):
        def __init__(self, *args, **kwargs):
            kwargs['transport'] = httpx.MockTransport(answer)
            super().__init__(*args, **kwargs)

    payload = bytes(range(256)) * 9000  # about 2.3MB, so more than two pieces
    with tempfile.TemporaryDirectory() as folder:
        clip = Path(folder) / 'clip.mp4'
        clip.write_bytes(payload)
        pieces = asyncio.run(gather(plugin._file_chunks(clip)))
        httpx.AsyncClient = MockedClient
        try:
            result = asyncio.run(genuine_rupload('R9', clip, '', 'tok'))
        finally:
            httpx.AsyncClient = RealClient
    check(
        'rupload: the file is read in pieces, not whole',
        len(pieces) == 3 and b''.join(pieces) == payload,
    )
    check(
        'rupload: the whole file arrives with its size',
        result.get('success')
        and captured.get('body') == payload
        and captured['headers'].get('file_size') == str(len(payload)),
    )
    api_version = plugin.GRAPH.rsplit('/', 1)[-1]
    check(
        'rupload: same API version as GRAPH', captured.get('url', '').endswith(f'{api_version}/R9')
    )


rupload_streams_the_file()

if failed:
    print(f'\nFAIL - {len(failed)} test: {failed}')
    sys.exit(1)
print('\nOK - test_meta_pages: tất cả pass')
