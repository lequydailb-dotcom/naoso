"""Bundled plugin: pictures through the signed-in ChatGPT plan (OAuth), for every engine.

`naota_generate_image` hands the request to image_gen.generate_chatgpt (Codex Responses with the
image_generation tool) on the ChatGPT plan the owner already signed in with, so whichever engine
hears "make a picture of ..." (Claude Code, Codex or an API model) can do it.

- min_mode=safe: it writes a file and spends quota, so the suggest level blocks it.
- check_fn: with ChatGPT not connected the tool says how to connect, instead of failing obscurely.

`naota_describe_image` lends eyes to engines that cannot look at a picture themselves: the hub
passes only text and the six API engines send no images, so ChatGPT looks at the image in the
brain and puts it into words (see server/image_vision.py). It only reads: min_mode=readonly."""

import image_gen
import image_vision
import openai_oauth

_NOT_CONNECTED = (
    'Chưa kết nối ChatGPT (OAuth). Vào trang Model đăng nhập ChatGPT rồi thử lại - '
    'tạo ảnh dùng chính gói ChatGPT, không cần API key.'
)

_GENERATE_DESCRIPTION = (
    'Tạo hoặc SỬA ẢNH bằng gói ChatGPT đang đăng nhập (không cần API key). Tham số: prompt '
    '(mô tả, bắt buộc), images (danh sách đường dẫn ảnh MẪU trong brain - ChatGPT sẽ NHÌN THẤY '
    'ảnh thật để sửa/dựng theo, dùng khi cần giữ đúng sản phẩm, nhãn, khuôn mặt, bố cục), '
    'aspect_ratio (square|landscape|portrait), quality (low|medium|high). Người dùng đưa ảnh '
    "và bảo 'dựng theo ảnh này' thì PHẢI truyền đường dẫn ảnh đó vào images, đừng tả lại ảnh "
    'bằng lời. Sau khi gọi, NHÚNG ![](đường-dẫn) trả về vào câu trả lời.'
)

_DESCRIBE_DESCRIPTION = (
    'VIEW an image: ChatGPT (the signed-in plan) looks at the real image and describes it in '
    'words, copying any text and numbers verbatim. Use it when you cannot open an image file '
    'yourself (the file-reading tool reads text only). Images: paths inside the brain, or the '
    "path of an image the user just attached in the owner's chat. Params: images (up to 4), "
    'question (what to look for, optional).'
)


def _string_list(description: str) -> dict:
    return {'type': 'array', 'items': {'type': 'string'}, 'description': description}


def _choice(options: list, description: str) -> dict:
    return {'type': 'string', 'enum': options, 'description': description}


_GENERATE_SCHEMA = {
    'type': 'object',
    'properties': {
        'prompt': {'type': 'string', 'description': 'Mô tả ảnh cần tạo (càng rõ càng tốt)'},
        'aspect_ratio': _choice(
            ['square', 'landscape', 'portrait'], 'Tỉ lệ khung ảnh, mặc định square'
        ),
        'quality': _choice(['low', 'medium', 'high'], 'Chất lượng/độ chi tiết, mặc định medium'),
        'images': _string_list(
            'Đường dẫn ảnh MẪU trong brain (vd attachments/chai.jpg) để ChatGPT nhìn và dựng '
            'theo. Tối đa 4 ảnh, mỗi ảnh dưới 12MB.'
        ),
    },
    'required': ['prompt'],
}

_DESCRIBE_SCHEMA = {
    'type': 'object',
    'properties': {
        'images': _string_list(
            'Image paths in the brain (e.g. attachments/zalo/abc.jpg) or of an image just '
            'attached in the chat. At most 4.'
        ),
        'question': {
            'type': 'string',
            'description': "What to find in the image (optional), e.g. 'the invoice total'",
        },
    },
    'required': ['images'],
}


def _chatgpt_problem():
    """None when the ChatGPT plan is connected, otherwise the sentence the tool shows instead."""
    try:
        connected = openai_oauth.status().get('connected')
    except Exception as exc:
        return f'Không kiểm tra được kết nối ChatGPT: {exc}'
    return None if connected else _NOT_CONNECTED


def _image_paths(params: dict, *keys: str) -> list:
    """Image paths from the first key that holds any. Engines send either one string or a list,
    and insisting on one shape breaks every so often, so both are taken."""
    found = next((params.get(key) for key in keys if params.get(key)), None) or []
    if isinstance(found, str):
        found = [found]
    return [str(item).strip() for item in found if str(item or '').strip()]


async def _generate(args, call):
    params = args or {}
    prompt = str(params.get('prompt') or '').strip()
    if prompt == '':
        return "ERROR: thiếu 'prompt' (mô tả ảnh cần tạo)."
    outcome = await image_gen.generate_chatgpt(
        prompt,
        str(params.get('aspect_ratio') or 'square'),
        str(params.get('quality') or 'medium'),
        vault_root=call.vault_root,
        # `images`: sample pictures in the brain the result should follow.
        images=_image_paths(params, 'images', 'image'),
    )
    if not outcome.get('ok'):
        return 'ERROR: ' + str(outcome.get('error') or 'tạo ảnh thất bại')
    saved_at = outcome['rel_path']
    samples = outcome.get('refs')
    followed = f' (dựng theo {samples} ảnh mẫu bạn gửi)' if samples else ''
    made = f'Đã tạo ảnh ({outcome["size"]}, chất lượng {outcome["quality"]}){followed}'
    return (
        f'{made}, lưu tại {saved_at}. HÃY NHÚNG ngay vào câu trả lời cho người dùng bằng cú pháp '
        f'markdown: ![{prompt[:40]}]({saved_at})'
    )


async def _describe(args, call):
    params = args or {}
    paths = _image_paths(params, 'images', 'image', 'path')
    if not paths:
        return "ERROR: thiếu 'images' (đường dẫn ảnh trong brain, vd attachments/abc.jpg)."
    question = str(params.get('question') or '')
    seen = await image_vision.describe_images(paths, question, vault_root=call.vault_root)
    if not seen.get('ok'):
        return 'ERROR: ' + str(seen.get('error') or 'không xem được ảnh')
    return f'ChatGPT đã xem {seen["count"]} ảnh:\n{seen["text"]}'


def register(ctx):
    tools = (
        ('naota_generate_image', _GENERATE_DESCRIPTION, _generate, 'safe', _GENERATE_SCHEMA),
        ('naota_describe_image', _DESCRIBE_DESCRIPTION, _describe, 'readonly', _DESCRIBE_SCHEMA),
    )
    for name, description, handler, min_mode, schema in tools:
        ctx.register_tool(
            name=name,
            description=description,
            handler=handler,
            min_mode=min_mode,
            check_fn=_chatgpt_problem,
            schema=schema,
        )
