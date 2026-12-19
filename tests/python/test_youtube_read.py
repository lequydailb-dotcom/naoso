# -*- coding: utf-8 -*-
"""Kiểm phần đọc video YouTube (module youtube_read và plugin đóng gói sẵn youtube-read).

    python tests/run.py youtube

Không ra mạng: mọi request đều đi vào httpx.MockTransport, nên chạy được trên CI không có mạng.
Thứ được kiểm là mã của Naota (lấy mã video, chọn phụ đề, nối lời thoại, cắt theo giới hạn ký tự,
nói đúng lỗi), không phải chuyện YouTube hôm nay còn chạy hay không.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - đưa server/ vào sys.path
import asyncio
import contextlib
import json
import os
import sys
import tempfile
import time
import types

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-yt-test-'))

import httpx  # noqa: E402
import youtube_read as yt  # noqa: E402

VIDEO_ID = 'dQw4w9WgXcQ'
SHORT_LINK = 'https://youtu.be/dQw4w9WgXcQ'
TITLE = 'Cách bán hàng trên TikTok'

# clientName trong body request -> tên ngắn mà youtube_read dùng.
CLIENT_SHORT_NAMES = {
    'VISIONOS': 'visionos',
    'TVHTML5_SIMPLY': 'tv_simply',
    'TVHTML5': 'tv',
    'IOS': 'ios',
    'ANDROID': 'android',
    'MWEB': 'mweb',
    'WEB_EMBEDDED_PLAYER': 'web_embedded',
    'WEB': 'web',
}
CLIENT_ORDER = ['visionos', 'tv_simply', 'tv', 'ios', 'android', 'web_embedded', 'mweb', 'web']


# ---- dữ liệu giả ----
def player_payload(captions=True, status='OK', reason='', asr_only=False):
    """playerResponse giả: tuỳ chọn có phụ đề người làm (vi), luôn kèm phụ đề máy nghe (en)."""
    payload = {
        'playabilityStatus': {'status': status, 'reason': reason},
        'videoDetails': {
            'title': TITLE,
            'author': 'Kênh Thử',
            'lengthSeconds': '600',
            'shortDescription': 'Mô tả video mẫu.',
        },
    }
    if not captions:
        return payload
    human_vi = {
        'baseUrl': 'https://timedtext/vi',
        'languageCode': 'vi',
        'name': {'simpleText': 'Tiếng Việt'},
    }
    auto_en = {
        'baseUrl': 'https://timedtext/en-asr',
        'languageCode': 'en',
        'kind': 'asr',
        'vssId': 'a.en',
        'name': {'simpleText': 'English (auto)'},
    }
    tracks = [auto_en] if asr_only else [human_vi, auto_en]
    payload['captions'] = {
        'playerCaptionsTracklistRenderer': {
            'captionTracks': tracks,
            'translationLanguages': [{'languageCode': 'vi'}, {'languageCode': 'ja'}],
        }
    }
    return payload


def robot_suspected():
    """Ca hay gặp nhất trên VPS: YouTube nghi IP máy chủ là robot."""
    return player_payload(
        captions=False, status='LOGIN_REQUIRED', reason="Sign in to confirm you're not a bot"
    )


def json3_body(count=6, step_s=30):
    events = []
    for index in range(count):
        events.append({'tStartMs': index * step_s * 1000, 'segs': [{'utf8': f'cau so {index}'}]})
    return {'events': events}


def client_of(request: httpx.Request) -> str:
    """Đọc từ body request xem client nào đang gọi."""
    try:
        body = json.loads(request.content.decode('utf-8'))
        return CLIENT_SHORT_NAMES.get(body['context']['client']['clientName'], '?')
    except Exception:
        return '?'


def fake_youtube(
    player=None,
    caption_body=None,
    player_status=200,
    caption_status=200,
    log=None,
    per_client=None,
):
    """MockTransport đóng vai YouTube; `log` (nếu có) nhận lại từng request đã gửi.

    `per_client` = {tên client: player dict hoặc mã HTTP}, khoá '*' là mặc định, để mô phỏng
    YouTube xử mỗi client một kiểu, đúng như khi nó siết dần từng đường ngoài đời.
    """

    def player_reply(request):
        if per_client is not None:
            chosen = per_client.get(client_of(request), per_client.get('*'))
            if isinstance(chosen, int):
                return httpx.Response(chosen, text='nope')
            if chosen is not None:
                return httpx.Response(200, json=chosen)
        if player_status != 200:
            return httpx.Response(player_status, text='nope')
        return httpx.Response(200, json=player if player is not None else player_payload())

    def caption_reply():
        if caption_status != 200:
            return httpx.Response(caption_status, text='nope')
        if isinstance(caption_body, str):
            return httpx.Response(200, text=caption_body)
        return httpx.Response(200, json=caption_body if caption_body is not None else json3_body())

    def handler(request: httpx.Request) -> httpx.Response:
        if log is not None:
            log.append(request)
        url = str(request.url)
        if 'youtubei/v1/player' in url:
            return player_reply(request)
        if 'timedtext' in url:
            return caption_reply()
        if '/watch' in url:
            return httpx.Response(200, text='<html>khong co gi</html>')
        if url.rstrip('/') in ('https://www.youtube.com', 'https://youtube.com'):
            return httpx.Response(200, text='var x={"visitorData":"CgtWSVNJVE9SX0dJRA%3D%3D"};')
        return httpx.Response(404, text='?')

    return httpx.MockTransport(handler)


async def read_via(transport, target=VIDEO_ID, **options):
    async with httpx.AsyncClient(transport=transport) as session:
        return await yt.read(target, client=session, **options)


async def self_check_via(transport, target=SHORT_LINK):
    async with httpx.AsyncClient(transport=transport) as session:
        return await yt.tu_kiem(target, client=session)


@contextlib.contextmanager
def ytdlp_replaced(stand_in):
    original = yt._ytdlp
    yt._ytdlp = stand_in
    try:
        yield
    finally:
        yt._ytdlp = original


def refuse_connection(request):
    raise httpx.ConnectError('khong noi duoc')


async def ytdlp_without_captions(url, notes, timeout_s=75.0):
    notes.append('yt-dlp: (giả lập) không có phụ đề')
    return None


# ---- 1-4: hàm thuần ----
def video_id_parsing():
    accepted = [
        'https://www.youtube.com/watch?v=dQw4w9WgXcQ',
        'http://youtube.com/watch?v=dQw4w9WgXcQ&list=PL123&t=42',
        'https://youtu.be/dQw4w9WgXcQ?si=abcd',
        'https://youtu.be/dQw4w9WgXcQ',
        'https://www.youtube.com/shorts/dQw4w9WgXcQ',
        'https://m.youtube.com/watch?v=dQw4w9WgXcQ',
        'https://music.youtube.com/watch?v=dQw4w9WgXcQ',
        'https://www.youtube.com/live/dQw4w9WgXcQ',
        'https://www.youtube.com/embed/dQw4w9WgXcQ',
        'https://www.youtube-nocookie.com/embed/dQw4w9WgXcQ',
        'dQw4w9WgXcQ',
        # link chèn giữa câu, có dấu chấm câu ngay sau
        'em tóm tắt hộ https://youtu.be/dQw4w9WgXcQ. cảm ơn',
        'xem cái này nhé www.youtube.com/watch?v=dQw4w9WgXcQ nha',
    ]
    for pasted in accepted:
        assert yt.parse_video_id(pasted) == VIDEO_ID, (pasted, yt.parse_video_id(pasted))
    rejected = (
        '',
        None,
        'https://vimeo.com/12345',
        'https://www.youtube.com/@kenh',
        'https://youtu.be/short',
        'chỉ là chữ thôi',
    )
    for junk in rejected:
        assert yt.parse_video_id(junk) is None, junk


def track_choice():
    # Phụ đề người làm thắng phụ đề máy nghe; ngôn ngữ được xin thắng ngôn ngữ mặc định.
    tracks = player_payload()['captions']['playerCaptionsTracklistRenderer']['captionTracks']
    assert yt.pick_track(tracks)['languageCode'] == 'vi'
    assert yt.pick_track(tracks, 'en')['languageCode'] == 'en'
    assert yt.pick_track([]) is None
    both_vi = [
        {'baseUrl': 'u1', 'languageCode': 'vi', 'kind': 'asr', 'vssId': 'a.vi'},
        {'baseUrl': 'u2', 'languageCode': 'vi', 'vssId': '.vi'},
    ]
    assert yt.pick_track(both_vi)['baseUrl'] == 'u2', 'bản người làm phải được chọn trước'
    only_auto_ja = [{'baseUrl': 'u3', 'languageCode': 'ja', 'kind': 'asr'}]
    assert yt.pick_track(only_auto_ja, 'vi')['baseUrl'] == 'u3', 'thiếu vi/en thì lấy cái có'


def legacy_xml():
    # XML kiểu cũ: phải giải mã thực thể HAI lượt và bỏ thẻ lồng bên trong.
    xml = (
        '<transcript><text start="0.5" dur="2">xin ch&amp;#224;o</text>'
        '<text start="3.25" dur="2">c&#225;i <b>n&#224;y</b> hay</text></transcript>'
    )
    lines = yt.parse_xml(xml)
    assert lines == [(0.5, 'xin chào'), (3.25, 'cái này hay')], lines


def transcript_formatting():
    # Gom khối, gắn mốc giờ, gộp dòng lặp của phụ đề máy nghe.
    grouped = yt.format_transcript([(0, 'a'), (5, 'a'), (10, 'b'), (100, 'c')])
    assert '[0:00] a b' in grouped['text'] and '[1:40] c' in grouped['text'], grouped['text']
    assert grouped['truncated'] is False
    plain = yt.format_transcript([(0, 'a'), (100, 'b')], timestamps=False)
    assert '[' not in plain['text'] and plain['text'].splitlines()[0] == 'a'
    # start_s bỏ qua phần lần trước đã đọc
    resumed = yt.format_transcript([(0, 'dau'), (600, 'cuoi')], start_s=300)
    assert 'dau' not in resumed['text'] and 'cuoi' in resumed['text']
    # Cắt theo giới hạn ký tự và chỉ ra chỗ đọc tiếp. Các dòng phải khác nhau, nếu không luật
    # chống lặp của phụ đề máy nghe sẽ gộp chúng lại.
    long_lines = [(i * 60, f'cau {i:03d} ' + 'x' * 190) for i in range(20)]
    capped = yt.format_transcript(long_lines, max_chars=1000)
    assert capped['truncated'] and 0 < capped['next_start_s'] <= 20 * 60, capped['next_start_s']
    assert len(capped['text']) <= 1400, len(capped['text'])


# ---- 5-13: đường đọc chính và plugin ----
async def full_read_path():
    sent = []
    result = await read_via(fake_youtube(log=sent), SHORT_LINK)
    assert result['ok'] and result['code'] == 'ok', result
    assert result['title'] == TITLE and result['author'] == 'Kênh Thử'
    assert result['duration_s'] == 600 and result['video_id'] == VIDEO_ID
    assert result['lang'] == 'vi' and 'cau so 0' in result['transcript'], result['transcript'][:200]
    player_calls = [req for req in sent if 'youtubei/v1/player' in str(req.url)]
    caption_calls = [req for req in sent if 'timedtext' in str(req.url)]
    assert player_calls and caption_calls, [str(req.url) for req in sent]
    assert 'fmt=json3' in str(caption_calls[0].url), str(caption_calls[0].url)
    first_player_url = str(player_calls[0].url)
    assert (
        'key=' not in first_player_url and 'prettyPrint=false' in first_player_url
    ), first_player_url
    rendered = yt.render(result)
    assert 'LỜI THOẠI' in rendered and 'cau so 5' in rendered and 'Kênh Thử' in rendered

    # Xin đọc tiếp quá cuối video: phải báo đã hết, không trả một khối rỗng.
    result = await read_via(fake_youtube(), start_min=99)
    assert result['ok'] and result['code'] == 'exhausted' and result['transcript'] == '', result
    assert 'đã đọc HẾT' in yt.render(result)


async def fallbacks_and_errors():
    # json3 hỏng thì tự chuyển sang XML thay vì bỏ cuộc.
    sent = []
    xml_caption = '<text start="1" dur="2">du phong xml</text>'
    result = await read_via(fake_youtube(caption_body=xml_caption, log=sent))
    assert result['ok'] and 'du phong xml' in result['transcript'], result
    assert len(sent) >= 3, 'phải thử json3 trước rồi mới tới xml'

    # Không có phụ đề: không ok, nhưng giữ metadata và dặn model đừng bịa.
    result = await read_via(
        fake_youtube(player=player_payload(captions=False)), cho_phep_ytdlp=False
    )
    assert result['ok'] is False and result['code'] == 'no_captions', result
    assert result['title'], 'phải còn tiêu đề để Naota nói đúng video đang bàn'
    rendered = yt.render(result)
    assert 'KHÔNG đọc được' in rendered and 'ĐỪNG bịa' in rendered.replace('đừng bịa', 'ĐỪNG bịa')
    assert 'Mô tả video' in rendered

    # Video giới hạn tuổi hoặc đã gỡ: nêu đúng lý do cụ thể.
    age_gate = player_payload(status='LOGIN_REQUIRED', reason='Sign in to confirm your age')
    result = await read_via(fake_youtube(player=age_gate), cho_phep_ytdlp=False)
    assert result['code'] == 'unavailable' and 'giới hạn tuổi' in result['error'], result
    result = await read_via(
        fake_youtube(player=player_payload(status='ERROR')), cho_phep_ytdlp=False
    )
    assert result['code'] == 'unavailable' and 'không tồn tại' in result['error'], result

    # Chặn hết (InnerTube 403, trang watch trống): phải báo bị chặn chứ không im.
    result = await read_via(fake_youtube(player_status=403), cho_phep_ytdlp=False)
    assert result['ok'] is False and result['code'] == 'blocked', result
    assert any('403' in str(note) for note in result['notes']), result['notes']
    assert 'CHẶN MÁY CHỦ' in yt.render(result)
    assert result['da_ket_noi'] > 0, 'YouTube CÓ trả lời (403) nên không phải mạng hỏng'

    # Link không phải YouTube: trả lỗi gọn, không văng.
    result = await yt.read('https://example.com/abc', cho_phep_ytdlp=False)
    assert result['ok'] is False and result['code'] == 'bad_url', result


async def watch_page_scrape():
    # InnerTube chết hẳn thì cào trang watch để lấy playerResponse.
    embedded = json.dumps(player_payload())

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if 'youtubei/v1/player' in url:
            return httpx.Response(500, text='down')
        if '/watch' in url:
            page = '<script>var ytInitialPlayerResponse = ' + embedded + ';var x=1;</script>'
            return httpx.Response(200, text=page)
        return httpx.Response(200, json=json3_body())

    result = await read_via(httpx.MockTransport(handler))
    assert result['ok'] and result['title'] == TITLE, result


async def bundled_plugin():
    """Plugin có sẵn, đã bật, chạy ở mức chỉ đọc (loop suggest vẫn tóm tắt được video)."""
    import plugins_host

    plugins_host.invalidate()
    by_slug = {item['slug']: item for item in plugins_host.describe(None)}
    assert 'youtube-read' in by_slug, sorted(by_slug)
    info = by_slug['youtube-read']
    assert info['enabled'] and info['loaded'], info
    assert info['min_mode'] == 'readonly'
    tools, route = plugins_host.plugin_tools('suggest', None)
    tool_names = {tool['fn'] for tool in tools}
    assert 'naota_youtube_read' in tool_names, 'tool phải dùng được cả ở chế độ suggest'
    call_tool = route['naota_youtube_read']['call']
    empty_call = await call_tool({})
    assert empty_call.startswith('ERROR:'), empty_call
    description = next(tool for tool in tools if tool['fn'] == 'naota_youtube_read')['description']
    assert 'WebFetch' in description, 'mô tả phải ngăn engine CLI rẽ nhầm sang WebFetch'

    # Đường plugin -> module -> render vẫn thông: tham số tới đúng, kết quả ra chữ.
    received = {}

    async def stub_read(url, lang=None, timestamps=True, start_min=0.0, max_chars=0):
        received.update(url=url, lang=lang, timestamps=timestamps, start_min=start_min)
        return {
            'ok': True,
            'code': 'ok',
            'title': 'Video thử',
            'url': url,
            'transcript': '[0:00] noi dung that',
            'track': 'Tiếng Việt (vi, người làm)',
        }

    real_read = yt.read
    yt.read = stub_read
    try:
        output = await call_tool(
            {'url': SHORT_LINK, 'lang': 'en', 'start_min': 12, 'timestamps': False}
        )
    finally:
        yt.read = real_read
    assert (
        received['lang'] == 'en'
        and received['start_min'] == 12.0
        and received['timestamps'] is False
    ), received
    assert 'noi dung that' in output and 'Video thử' in output, output


# ---- 14-22: chống bị chặn (ca thật làm hỏng việc đọc video trên VPS) ----
async def anti_blocking():
    # Hai client đầu bị nghi robot, client thứ ba vẫn chạy: phải đọc được.
    # Bản cũ dừng luôn ở client đầu nên hỏng đúng ca này.
    sent = []
    staggered = {
        'visionos': robot_suspected(),
        'tv_simply': robot_suspected(),
        'tv': player_payload(),
    }
    result = await read_via(fake_youtube(per_client=staggered, log=sent), cho_phep_ytdlp=False)
    assert result['ok'] and result['code'] == 'ok', result
    assert result['source'] == 'innertube/tv', result.get('source')
    assert 'cau so 0' in result['transcript']
    tried = [client_of(req) for req in sent if 'youtubei' in str(req.url)]
    assert tried[:3] == ['visionos', 'tv_simply', 'tv'], tried

    # Mọi client đều bị nghi robot: báo đúng là IP bị chặn, tuyệt đối không nói video riêng tư
    # (người dùng sẽ đi mở quyền cho một video vốn đã công khai).
    result = await read_via(fake_youtube(per_client={'*': robot_suspected()}), cho_phep_ytdlp=False)
    assert result['ok'] is False and result['code'] == 'blocked', result
    assert 'robot' in result['error'] and 'không hề riêng tư' in result['error'], result['error']
    assert 'riêng tư.' not in result['error'], result['error']

    # Video ĐÃ GỠ là sự thật về chính video, nên thắng lý do "nghi robot" (chỉ là chuyện của IP).
    removed_on_web = {'*': robot_suspected(), 'web': player_payload(captions=False, status='ERROR')}
    result = await read_via(fake_youtube(per_client=removed_on_web), cho_phep_ytdlp=False)
    assert result['code'] == 'unavailable' and 'không tồn tại' in result['error'], result


def ytdlp_info_conversion():
    # Chuyển info của yt-dlp sang dạng captionTracks (hàm thuần, không cần cài yt-dlp).
    info = {
        'title': 'Video từ yt-dlp',
        'uploader': 'Kênh X',
        'duration': 754.2,
        'description': 'mô tả',
        'is_live': False,
        'subtitles': {
            'vi': [
                {'ext': 'vtt', 'url': 'https://timedtext/vi?fmt=vtt&v=1'},
                {'ext': 'json3', 'url': 'https://timedtext/vi?fmt=json3&v=1'},
            ],
            'live_chat': [{'ext': 'json', 'url': 'https://x/live'}],
        },
        'automatic_captions': {
            'en': [{'ext': 'srv3', 'url': 'https://timedtext/en?fmt=srv3'}],
            'ja': [{'ext': 'vtt'}],
        },
    }
    converted = yt._tu_ytdlp_info(info)
    assert (
        converted['meta']['title'] == 'Video từ yt-dlp' and converted['meta']['duration_s'] == 754
    )
    by_lang = {track['languageCode']: track for track in converted['tracks']}
    assert set(by_lang) == {'vi', 'en'}, sorted(by_lang)  # bỏ live_chat, ja thiếu url cũng bỏ
    assert 'fmt=' not in by_lang['vi']['baseUrl'], by_lang['vi']['baseUrl']
    assert by_lang['vi']['kind'] == '' and by_lang['en']['kind'] == 'asr'


async def ytdlp_rescue():
    # yt-dlp đỡ khi mọi đường Naota tự viết đều bị chặn.
    async def ytdlp_success(url, notes, timeout_s=75.0):
        notes.append('yt-dlp: (giả lập)')
        return yt._tu_ytdlp_info(
            {
                'title': 'Cứu bởi yt-dlp',
                'uploader': 'Kênh Y',
                'duration': 300,
                'subtitles': {'vi': [{'ext': 'json3', 'url': 'https://timedtext/vi?fmt=json3'}]},
            }
        )

    all_robot = {'*': robot_suspected()}
    with ytdlp_replaced(ytdlp_success):
        result = await read_via(fake_youtube(per_client=all_robot))
    assert result['ok'] and result['source'] == 'yt-dlp', result
    assert result['title'] == 'Cứu bởi yt-dlp' and 'cau so 0' in result['transcript'], result
    assert 'Đọc được qua: yt-dlp' in yt.render(result)

    # yt-dlp cũng thua: vẫn báo lỗi tử tế, không văng, không im.
    async def ytdlp_blocked(url, notes, timeout_s=75.0):
        notes.append('yt-dlp: RuntimeError: chặn nốt')
        return None

    with ytdlp_replaced(ytdlp_blocked):
        result = await read_via(fake_youtube(per_client=all_robot))
    assert result['ok'] is False and result['code'] == 'blocked', result
    assert 'yt-dlp' in yt.render(result), 'phải nói rằng đã thử cả yt-dlp'


async def client_roster_and_deadline():
    # Bỏ fmt khỏi URL phụ đề mà giữ nguyên các tham số khác.
    assert yt._bo_fmt('https://a/b?v=1&fmt=vtt&k=2') == 'https://a/b?v=1&k=2'
    assert yt._bo_fmt('https://a/b?v=1') == 'https://a/b?v=1'
    assert yt._them_tham_so('https://a/b?v=1', fmt='json3') == 'https://a/b?v=1&fmt=json3'
    assert yt._them_tham_so('https://a/b', fmt='json3', tlang='') == 'https://a/b?fmt=json3'

    # Dàn client: đủ, đúng thứ tự chịu đòn, và client nhúng có khai embedUrl.
    roster = yt._clients()
    assert [entry[0] for entry in roster] == CLIENT_ORDER, [entry[0] for entry in roster]
    embedded = next(entry for entry in roster if entry[0] == 'web_embedded')
    # embedUrl phải là một trang ngoài YouTube: khai youtube.com là bị từ chối (yt-dlp dùng
    # reddit.com, ghi chú "Can be any valid non-YouTube URL"). Bản trước khai sai chỗ này.
    embed_url = embedded[1]['context']['thirdParty']['embedUrl']
    assert embed_url and 'youtube.com' not in embed_url, embed_url
    assert embedded[2].get('Referer') == embed_url
    for _name, payload, _headers in roster:
        client_ctx = payload['context']['client']
        assert (
            client_ctx['hl'] == 'en'
            and client_ctx['timeZone'] == 'UTC'
            and client_ctx['utcOffsetMinutes'] == 0
        )
        assert 'gl' not in client_ctx, 'yt-dlp không gửi gl thì mình cũng không gửi'
    warn_if_client_versions_drift()

    # Danh sách client ghim cho yt-dlp phải trống để yt-dlp tự chọn theo bản nó đang bảo trì.
    # Bản trước ghim tv_embedded, tên này yt-dlp đã xoá, tức tự tay tắt luôn đường dự phòng.
    assert yt._YTDLP_CLIENTS == [], yt._YTDLP_CLIENTS

    # Hết giờ tổng thì DỪNG, không cố gọi hết các client. Thiếu chốt này thì một lần mạng nuốt
    # gói có thể treo lượt chat vài phút.
    sent = []
    async with httpx.AsyncClient(transport=fake_youtube(log=sent)) as session:
        payload, source = await yt._player_response(
            session, VIDEO_ID, [], [], han=time.monotonic() - 1
        )
    assert payload is None and source == '' and sent == [], 'đã hết giờ mà vẫn gọi mạng'
    assert yt.TONG_TIMEOUT_S <= 120, 'giới hạn tổng không được dài hơn một lượt chat chịu nổi'


def warn_if_client_versions_drift():
    """So phiên bản client với yt-dlp đang cài. Chỉ in cảnh báo, không làm đỏ test.

    yt-dlp nâng phiên bản client theo lịch riêng; bắt CI đỏ vì việc đó là đổ lỗi sai chỗ và
    rốt cuộc người ta sẽ tắt test đi.
    """
    try:
        from yt_dlp.extractor.youtube._base import INNERTUBE_CLIENTS as installed
    except Exception:
        installed = None
    if not installed:
        return
    drift = []
    for name, ctx, _number, _label in yt._CLIENT_SPECS:
        if name not in installed:
            drift.append(f'{name}: yt-dlp đã bỏ client này')
            continue
        theirs = installed[name]['INNERTUBE_CONTEXT']['client']['clientVersion']
        if ctx['clientVersion'] != theirs:
            drift.append(f"{name}: {ctx['clientVersion']} vs yt-dlp {theirs}")
    if drift:
        print('       LƯU Ý dàn client đã lệch so với yt-dlp đang cài, nên cập nhật:')
        for line in drift:
            print(f'         - {line}')


# ---- 23-29: chống phụ thuộc ngôn ngữ (ca đã hỏng thật trên VPS) ----
def unplayable(status_block):
    return yt._khong_xem_duoc({'playabilityStatus': status_block})


async def language_independence():
    # Lý do tiếng Việt vẫn phải được nhận ra là "nghi robot". Bản cũ hỏi bằng hl=vi nên nhận
    # câu tiếng Việt, mà bộ dò chỉ biết tiếng Anh, thế là báo nhầm thành "video riêng tư".
    kind, reason = unplayable(
        {'status': 'LOGIN_REQUIRED', 'reason': 'Đăng nhập để xác nhận bạn không phải robot'}
    )
    assert kind == 'robot', f'lý do tiếng Việt bị xếp nhầm thành {kind!r}'
    assert 'không hề riêng tư' in reason, reason

    # Lớp phòng thủ chính: luôn hỏi YouTube bằng tiếng Anh để lý do trả về ổn định.
    # Bộ chữ tiếng Việt bên trên chỉ là lưới thứ hai.
    assert yt.HL_HOI == 'en'
    sent = []
    await read_via(fake_youtube(log=sent), lang='vi', cho_phep_ytdlp=False)
    bodies = [json.loads(req.content.decode('utf-8')) for req in sent if 'youtubei' in str(req.url)]
    assert bodies, 'không thấy request InnerTube nào'
    assert bodies and all(
        body['context']['client']['hl'] == 'en' for body in bodies
    ), 'vẫn còn hỏi InnerTube bằng tiếng của người dùng'

    # Giới hạn tuổi nhận ra qua cờ cấu trúc, kể cả khi không chữ nào khớp.
    kind, _ = unplayable(
        {
            'status': 'LOGIN_REQUIRED',
            'reason': '以下の動画は年齢制限があります',
            'desktopLegacyAgeGateReason': 1,
        }
    )
    assert kind == 'tuoi', kind

    # Đòi đăng nhập mà không rõ lý do: nói thật là chưa phân biệt được, không đoán bừa.
    # Đoán "riêng tư" thì người dùng đi mở quyền vô ích; đoán "robot" thì họ thử lại mãi
    # một video không bao giờ vào được. Cả hai đều tệ hơn nói thật.
    kind, reason = unplayable({'status': 'LOGIN_REQUIRED', 'reason': 'Sign in'})
    assert kind == 'dang_nhap', kind
    assert 'Hai khả năng' in reason and 'ẩn danh' in reason, reason

    # Lý do nằm trong errorScreen chứ không ở reason vẫn phải đọc ra được.
    split_runs = [{'text': 'Sign in to confirm you'}, {'text': "'re not a bot"}]
    kind, _ = unplayable(
        {
            'status': 'LOGIN_REQUIRED',
            'errorScreen': {'playerErrorMessageRenderer': {'reason': {'runs': split_runs}}},
        }
    )
    assert kind == 'robot', kind

    # Khi hỏng thì phần chẩn đoán phải hiện ra. Bản trước dặn "chỉ nói khi người dùng hỏi" nên
    # model giấu đi, và sự cố thật trên VPS không để lại chút bằng chứng nào.
    result = await read_via(fake_youtube(per_client={'*': robot_suspected()}), cho_phep_ytdlp=False)
    rendered = yt.render(result)
    assert 'ĐÃ THỬ NHỮNG ĐƯỜNG SAU' in rendered and 'chép nguyên khối' in rendered, rendered
    assert 'chỉ nói khi người dùng hỏi' not in rendered
    for name in CLIENT_ORDER:
        assert name in rendered, f'phần chẩn đoán thiếu đường {name}'
    assert 'youtube_read.py' in rendered, 'phải chỉ tới lệnh tự kiểm'

    # Lệnh tự kiểm phải liệt kê đủ từng đường, kể cả đường hỏng. Client giả và yt-dlp giả giữ
    # cho ca này không ra mạng (bản nháp đầu của nó từng gọi mạng thật, đúng lỗi vừa bị cấm).
    with ytdlp_replaced(ytdlp_without_captions):
        report = await self_check_via(
            fake_youtube(per_client={'*': robot_suspected(), 'web': player_payload()})
        )
    assert 'TU KIEM' in report and 'KET LUAN' in report and VIDEO_ID in report
    assert 'visitorData' in report, 'báo cáo phải nói có lấy được visitorData hay không'
    for name in CLIENT_ORDER:
        assert name in report, f'báo cáo thiếu đường {name}'
    assert 'Trang watch' in report and 'yt-dlp' in report
    assert 'LAY DUOC phu de' in report, 'client web đọc được thì kết luận phải nói như vậy'
    assert 'robot' in report, 'phải in phân loại của từng đường để còn lần ra nguyên nhân'


# ---- 30-35: chống chẩn đoán mù (do một vòng audit đối kháng tìm ra) ----
async def blind_spots():
    # Lỗi nặng nhất: khi nghi robot, YouTube trả response KHÔNG có videoDetails lẫn captions.
    # Bản trước lọc bỏ response thiếu hai khoá đó TRƯỚC khi phân loại, nên chẩn đoán rỗng và
    # người dùng chỉ nhận câu chung chung "chặn máy chủ hoặc mạng hỏng".
    bare_robot = {
        'responseContext': {},
        'trackingParams': 'x',
        'playabilityStatus': {
            'status': 'LOGIN_REQUIRED',
            'reason': "Sign in to confirm you're not a bot",
        },
    }
    result = await read_via(fake_youtube(per_client={'*': bare_robot}), cho_phep_ytdlp=False)
    assert result['code'] == 'blocked' and 'robot' in result['error'], result
    assert 'không hề riêng tư' in result['error'], result['error']
    robot_notes = [note for note in result['notes'] if 'robot' in str(note)]
    assert len(robot_notes) >= len(CLIENT_ORDER), result['notes']

    # Có client xem được video thì lời than của client khác không còn là chẩn đoán:
    # video không bị chặn, chỉ là không có phụ đề.
    readable_on_web = {'*': robot_suspected(), 'web': player_payload(captions=False)}
    result = await read_via(fake_youtube(per_client=readable_on_web), cho_phep_ytdlp=False)
    assert result['code'] == 'no_captions', f'{result["code"]}: {result.get("error")}'
    assert result['title'], 'đọc được tiêu đề rồi mà còn báo bị chặn là vô lý'

    # Tuỳ chọn yt-dlp phải có ignore_no_formats_error. Thiếu dòng này thì trên máy chủ bị nghi
    # robot yt-dlp văng lỗi lúc dựng format và vứt luôn phụ đề đã lấy được.
    options, converted = ytdlp_sync_with_fake_module()
    assert options.get('ignore_no_formats_error') is True, options
    assert options.get('writesubtitles') and options.get('writeautomaticsub'), options
    assert 'extractor_args' not in options, 'thôi ghim client cho yt-dlp'
    assert converted['tracks'] and converted['meta']['title'] == 'T'

    # render không được nói đã thử yt-dlp khi nó chưa hề chạy. Nói sai ở đây làm người dùng mất
    # cả buổi: họ tưởng hết cách trong khi chỉ cần cài thêm một gói.
    assert 'CHƯA CÀI' in yt._cau_ytdlp({'ytdlp': 'chua_cai'}).upper()
    assert 'pip install' in yt._cau_ytdlp({'ytdlp': 'chua_cai'})
    assert 'chưa được chạy' in yt._cau_ytdlp({'ytdlp': 'bo_qua'})
    assert 'đều bị từ chối' in yt._cau_ytdlp({'ytdlp': 'da_chay'})
    result = await read_via(fake_youtube(per_client={'*': robot_suspected()}), cho_phep_ytdlp=False)
    assert result['ytdlp'] == 'tat'
    assert 'đã thử đủ' not in yt.render(result), 'yt-dlp đang tắt thì không được khoe đã thử'

    # Đặt tham số URL phải THAY giá trị cũ chứ không nối thêm: baseUrl hay có sẵn fmt=srv3, nối
    # thêm thì YouTube lấy giá trị đầu và trả XML, phí một vòng mạng.
    assert yt._them_tham_so('https://a/b?fmt=srv3&v=1', fmt='json3') == 'https://a/b?v=1&fmt=json3'
    assert yt._them_tham_so('https://a/b?v=1', c='WEB') == 'https://a/b?v=1&c=WEB'

    # Track đòi token chứng thực nhận ra qua exp=xpe/xpv; còn track khác thì né nó.
    assert yt._can_pot('https://t/x?exp=xpe&v=1') and not yt._can_pot('https://t/x?v=1')
    token_and_plain = [
        {'baseUrl': 'https://t/a?exp=xpv', 'languageCode': 'vi'},
        {'baseUrl': 'https://t/b', 'languageCode': 'vi'},
    ]
    assert yt.pick_track(token_and_plain)['baseUrl'] == 'https://t/b', 'phải né track đòi token'


def ytdlp_sync_with_fake_module():
    """Chạy yt._ytdlp_sync với một module yt_dlp giả; trả (tuỳ chọn đã nhận, kết quả)."""
    captured = {}

    class RecordingYoutubeDL:
        def __init__(self, opts):
            captured.update(opts)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def extract_info(self, url, download=False):
            return {
                'title': 'T',
                'subtitles': {'vi': [{'ext': 'json3', 'url': 'https://timedtext/vi'}]},
            }

    stand_in = types.ModuleType('yt_dlp')
    stand_in.YoutubeDL = RecordingYoutubeDL
    previous = sys.modules.get('yt_dlp')
    sys.modules['yt_dlp'] = stand_in
    try:
        converted = yt._ytdlp_sync('https://www.youtube.com/watch?v=x')
    finally:
        if previous is not None:
            sys.modules['yt_dlp'] = previous
        else:
            sys.modules.pop('yt_dlp', None)
    return captured, converted


# ---- 36-42: chống tự tin sai (vòng hai, có một regression của chính vòng sửa trước) ----
async def false_confidence():
    # Regression: metadata yt-dlp đắp vào không chứng minh được "có client xem được".
    # Ca thật: cả 8 client bị nghi robot, yt-dlp chỉ lấy được tiêu đề. Bản trước nhìn vào
    # title nên tuyên bố "video KHÔNG có phụ đề", còn sai tự tin hơn lỗi gốc.
    async def ytdlp_metadata_only(url, notes, timeout_s=75.0):
        notes.append('yt-dlp: (giả lập) vào được nhưng không có track')
        return {
            'tracks': [],
            'translations': [],
            'meta': {'title': 'Video công khai bình thường', 'author': 'K', 'duration_s': 60},
        }

    with ytdlp_replaced(ytdlp_metadata_only):
        result = await read_via(fake_youtube(per_client={'*': robot_suspected()}))
    assert result['code'] == 'blocked', f'{result["code"]}: {result.get("error")}'
    assert 'KHÔNG có phụ đề' not in (result.get('error') or ''), result['error']
    assert 'robot' in result['error'], result['error']

    # Mạng máy chủ hỏng thì không được đổ cho YouTube: người dùng sẽ đi thuê proxy dân cư
    # chỉ để chữa một sợi cáp đứt.
    result = await read_via(httpx.MockTransport(refuse_connection), cho_phep_ytdlp=False)
    assert result['code'] == 'network', f'{result["code"]}: {result.get("error")}'
    assert result['da_ket_noi'] == 0
    rendered = yt.render(result)
    assert 'MẠNG RA NGOÀI' in result['error'] and 'ĐANG CHẶN MÁY CHỦ' not in rendered, rendered

    # notes phải giữ nguyên văn chuỗi reason: bằng chứng quý nhất cho người sửa từ xa.
    result = await read_via(fake_youtube(per_client={'*': robot_suspected()}), cho_phep_ytdlp=False)
    assert any("Sign in to confirm you're not a bot" in str(n) for n in result['notes']), result[
        'notes'
    ]
    assert any('status=LOGIN_REQUIRED' in str(n) for n in result['notes']), result['notes']


async def self_check_reports():
    # Tự kiểm bị ngắt giữa chừng vẫn phải trả phần đã gom được.
    player_hits = {'count': 0}

    def interrupted(request: httpx.Request) -> httpx.Response:
        if 'youtubei' in str(request.url):
            player_hits['count'] += 1
            if player_hits['count'] >= 2:
                raise KeyboardInterrupt('nguoi dung bam Ctrl-C')
            return httpx.Response(200, json=player_payload())
        return httpx.Response(200, text='x')

    with ytdlp_replaced(ytdlp_without_captions):
        report = await self_check_via(httpx.MockTransport(interrupted))
    assert isinstance(report, str), 'tu_kiem không được để lỗi thoát ra ngoài'
    assert 'DUNG GIUA CHUNG' in report and 'visionos' in report, report[-600:]
    assert 'KET_LUAN=' in report

    # reason in nguyên văn, không cắt, và có dòng kết luận cho máy đọc.
    full_reason = (
        "Sign in to confirm you're not a bot. This helps protect our community. Learn more"
    )
    long_reason_player = player_payload(captions=False, status='LOGIN_REQUIRED', reason=full_reason)
    with ytdlp_replaced(ytdlp_without_captions):
        report = await self_check_via(fake_youtube(per_client={'*': long_reason_player}))
    assert full_reason in report, 'chuỗi reason bị cắt đúng phần đáng giá nhất'
    assert 'KET_LUAN=CHAN_MAY_CHU' in report, report[-500:]

    # Video đối chứng xem được thì không được kết luận máy chủ bị chặn. Phải xét theo
    # playabilityStatus chứ không theo số phụ đề, kẻo video đối chứng tình cờ không có phụ đề.
    def only_this_video_broken(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if 'youtubei' in url:
            body = json.loads(request.content.decode('utf-8'))
            if body.get('videoId') == yt.VIDEO_DOI_CHUNG:
                return httpx.Response(
                    200, json=player_payload(captions=False)
                )  # xem được, không phụ đề
            return httpx.Response(200, json=player_payload(captions=False, status='ERROR'))
        if '/watch' in url:
            return httpx.Response(200, text='<html></html>')
        return httpx.Response(200, text='{"visitorData":"abc123456789"}')

    with ytdlp_replaced(ytdlp_without_captions):
        report = await self_check_via(
            httpx.MockTransport(only_this_video_broken), 'https://youtu.be/AbCdEfGh123'
        )
    assert 'KET_LUAN=LOI_O_VIDEO' in report, report[-700:]

    # Không đường nào kết nối được: kết luận là mạng hỏng, không phải YouTube chặn.
    with ytdlp_replaced(ytdlp_without_captions):
        report = await self_check_via(httpx.MockTransport(refuse_connection))
    assert 'KET_LUAN=MANG_HONG' in report, report[-500:]


async def main():
    video_id_parsing()
    track_choice()
    legacy_xml()
    transcript_formatting()
    await full_read_path()
    await fallbacks_and_errors()
    await watch_page_scrape()
    await bundled_plugin()
    await anti_blocking()
    ytdlp_info_conversion()
    await ytdlp_rescue()
    await client_roster_and_deadline()
    await language_independence()
    await blind_spots()
    await false_confidence()
    await self_check_reports()
    print('OK - test_youtube_read: tất cả assertion pass')


if __name__ == '__main__':
    asyncio.run(main())
