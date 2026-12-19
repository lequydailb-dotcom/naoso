"""Bundled plugin providing naota_voice_note: a short spoken message attached to an answer.

The idea comes from OpenMausBot's voice notes. server/voice_note.py renders the audio with Edge
TTS into the brain's attachments/voice/ folder; the answer embeds it as a markdown link that the
dashboard shows as an audio player and Telegram delivers as a voice message
(telegram_bot._send_voice). It writes a file, hence min_mode=safe."""

import voice_note

DESCRIPTION = (
    'Ghi một TIN THOẠI ngắn (tối đa 1000 ký tự) thành file mp3 rồi nhúng vào câu trả lời. '
    'Dùng khi user muốn NGHE thay vì đọc ("đọc cho tôi nghe", "gửi tin thoại", báo cáo '
    'buổi sáng để nghe lúc lái xe). Tham số: text (câu cần đọc, văn nói, không markdown), '
    'voice (tuỳ chọn, tên giọng Edge như vi-VN-NamMinhNeural; bỏ trống thì tự chọn theo '
    'ngôn ngữ). Sau khi gọi, nhúng link trả về vào câu trả lời.'
)
PARAMETERS = {
    'type': 'object',
    'properties': {
        'text': {
            'type': 'string',
            'description': 'Câu cần đọc thành tiếng (văn nói, tối đa 1000 ký tự)',
        },
        'voice': {'type': 'string', 'description': 'Tên giọng Edge, bỏ trống để tự chọn'},
    },
    'required': ['text'],
}


def _embed_instructions(made: dict) -> str:
    link = made['rel_path']
    return (
        f'Đã ghi tin thoại ({made["chars"]} ký tự, giọng {made["voice"]}), lưu tại {link}. '
        f'NHÚNG ngay vào câu trả lời bằng đúng dòng này: [🔊 Tin thoại]({link}) '
        'và viết lại nội dung đó bằng chữ ngay dưới để người không nghe được vẫn đọc được.'
    )


def register(ctx):
    async def speak(params, call_ctx):
        params = params or {}
        spoken = str(params.get('text') or '').strip()
        if not spoken:
            return "ERROR: thiếu 'text' (câu cần đọc thành tin thoại)."
        chosen_voice = str(params.get('voice') or '')
        made = await voice_note.make(call_ctx.vault_root, spoken, voice=chosen_voice)
        if made.get('ok'):
            return _embed_instructions(made)
        return 'ERROR: ' + str(made.get('error') or 'không tạo được tin thoại')

    ctx.register_tool(
        name='naota_voice_note',
        description=DESCRIPTION,
        handler=speak,
        min_mode='safe',
        schema=PARAMETERS,
    )
