"""Credential exchange done by the server, so connecting never sends the user to a terminal.

Some providers offer no OAuth and instead want a value the user creates turned into a token (for
example a Google App Password becoming a Google master token). That step is usually one HTTP call,
which the server can make on the user's behalf.

A catalog entry opts in under `auth`:

    "exchange": {
      "handler": "google_master_token",          name of an entry in HANDLERS below
      "inputs":  ["google_email", "app_password"],
      "output":  "master_token",
      "drop":    ["app_password"]                removed before saving, never written to disk
    }

If the `output` value was pasted already, the exchange is skipped. That fallback matters: Google
often refuses sign-ins from data-center IPs, so people running Naota on a VPS fetch the token on a
home machine and paste it in.

Security rules:
- Fields listed in `drop` are removed whether the exchange succeeds or fails.
- Values the user typed never appear in error messages or logs.
- A catalog can only name handlers registered in this module; neither the catalog nor anyone able
  to edit its JSON can make the server run arbitrary code.
"""

# Any Android device id will do; Google only uses it to tell devices apart.
_ANDROID_ID = '0123456789abcdef'


def _say(vi: str, en: str) -> str:
    """Error text for the connect form, in the interface language (see `localefmt.chu`)."""
    import localefmt

    return localefmt.chu(vi, en)


def _blank(value) -> bool:
    return not str(value or '').strip()


def _network_error(service_vi: str, service_en: str, exc: Exception, where_vi: str, where_en: str):
    kind = type(exc).__name__
    return None, _say(
        f'Không gọi được máy chủ {service_vi} ({kind}). Kiểm tra mạng{where_vi} rồi thử lại.',
        f"Could not reach {service_en}'s server ({kind}). Check the network{where_en} and try again.",
    )


def _google_unreachable(exc: Exception):
    return _network_error(
        'Google', 'Google', exc, ' của máy chạy Naota', ' of the machine running Naota'
    )


def _google_error_code(reply: dict) -> str:
    return str(reply.get('Error') or reply.get('error') or '').strip()


# Messages for known refusal codes of perform_master_login.
_BAD_AUTH = (
    'Google từ chối đăng nhập. Ba khả năng: (1) sai email hoặc App Password, tạo lại chuỗi mới ở '
    'myaccount.google.com/apppasswords; (2) Google đã siết đường App Password với tài khoản này, '
    'dùng đường lui oauth_token theo hướng dẫn trong form (mở accounts.google.com/EmbeddedSetup); '
    '(3) Naota chạy trên VPS bị Google chặn IP trung tâm dữ liệu, lấy token ở máy cá nhân rồi dán '
    'vào ô Master token hoặc oauth_token.',
    'Google rejected the sign-in. Three possibilities: (1) wrong email or App Password, create a '
    'new one at myaccount.google.com/apppasswords; (2) Google has tightened the App Password '
    'route for this account, use the oauth_token fallback as the form explains (open '
    'accounts.google.com/EmbeddedSetup); (3) Naota runs on a VPS whose data-center IP Google '
    'blocks, get the token on a personal machine and paste it into the Master token or '
    'oauth_token box.',
)
_NEEDS_BROWSER = (
    'Google đòi xác minh thêm bằng trình duyệt. Đăng nhập tài khoản này trên trình duyệt một lần, '
    'xác nhận cảnh báo bảo mật, rồi thử lại.',
    'Google wants extra verification in a browser. Sign in to this account in a browser once, '
    'confirm the security alert, then try again.',
)
_NO_TWO_STEP = (
    'Tài khoản chưa bật xác minh 2 bước nên chưa tạo được App Password. Bật 2 bước rồi tạo lại '
    'chuỗi.',
    '2-Step Verification is off for this account, so no App Password can be created. Turn it '
    'on and create the password again.',
)
_LOGIN_REFUSALS = {
    'BadAuthentication': _BAD_AUTH,
    'NeedsBrowser': _NEEDS_BROWSER,
    'DeviceManagementRequiredOrSyncDisabled': _NEEDS_BROWSER,
    'NotAvailable': _NO_TWO_STEP,
}


def _from_oauth_cookie(gpsoauth, email: str, cookie: str):
    """Exchange a one-time oauth_token cookie (EmbeddedSetup page) for a master token."""
    try:
        reply = gpsoauth.exchange_token(email, cookie, _ANDROID_ID)
    except Exception as exc:
        return _google_unreachable(exc)
    master = reply.get('Token')
    if master:
        return master, ''
    code = _google_error_code(reply)
    return None, _say(
        f'Google từ chối oauth_token (mã: {code or "không rõ"}). Cookie này dùng MỘT lần và hết '
        'hạn nhanh: mở lại accounts.google.com/EmbeddedSetup trong tab ẩn danh, lấy cookie '
        'oauth_token MỚI rồi dán và bấm Kết nối ngay.',
        f'Google rejected the oauth_token (code: {code or "unknown"}). This cookie works ONCE and '
        'expires fast: reopen accounts.google.com/EmbeddedSetup in a private tab, take a NEW '
        'oauth_token cookie, paste it and click Connect right away.',
    )


def _from_app_password(gpsoauth, email: str, password: str):
    """Sign in with a 16-character App Password and return the master token."""
    if len(password) != 16:
        size = len(password)
        return None, _say(
            f'App Password phải đúng 16 ký tự (đang nhận {size}). Đây KHÔNG phải mật khẩu Gmail '
            'thường, mà là chuỗi Google sinh ra ở myaccount.google.com/apppasswords.',
            f'The App Password must be exactly 16 characters (got {size}). It is NOT your normal '
            'Gmail password but the string Google generates at myaccount.google.com/apppasswords.',
        )
    try:
        reply = gpsoauth.perform_master_login(email, password, _ANDROID_ID)
    except Exception as exc:
        return _google_unreachable(exc)
    master = reply.get('Token')
    if master:
        return master, ''
    code = _google_error_code(reply)
    known = _LOGIN_REFUSALS.get(code)
    if known:
        return None, _say(*known)
    return None, _say(
        f'Google từ chối đăng nhập (mã: {code or "không rõ"}). Thử tạo lại App Password, hoặc lấy '
        'master token ở máy cá nhân rồi dán thẳng vào ô Master token.',
        f'Google rejected the sign-in (code: {code or "unknown"}). Try creating a new App '
        'Password, or get the master token on a personal machine and paste it into the Master '
        'token box.',
    )


def _google_master_token(fields):
    """Google master token from an App Password OR an oauth_token cookie. Returns (token, error).

    Google keeps narrowing the App Password route (perform_master_login can answer
    BadAuthentication for a correct password on some accounts). The gkeepapi community fallback:
    sign in at accounts.google.com/EmbeddedSetup in a browser, copy the oauth_token cookie
    (oauth2_4/...) and trade it through gpsoauth.exchange_token. The cookie is single-use and is
    never stored.
    """
    try:
        import gpsoauth
    except ImportError:
        return None, _say(
            'Máy chủ Naota thiếu thư viện gpsoauth. Chạy: pip install -r requirements.txt rồi khởi '
            'động lại Naota.',
            'The Naota server is missing the gpsoauth library. Run: pip install -r '
            'requirements.txt and restart Naota.',
        )

    email = str(fields.get('google_email') or '').strip()
    # Google shows the App Password as four groups of four letters; people paste the spaces too.
    password = str(fields.get('app_password') or '').replace(' ', '').strip()
    cookie = str(fields.get('oauth_token') or '').strip()
    if not email:
        return None, _say('Cần điền Email Google.', 'Enter the Google email.')
    if cookie:
        return _from_oauth_cookie(gpsoauth, email, cookie)
    if not password:
        return None, _say(
            'Cần App Password, hoặc oauth_token lấy từ trình duyệt theo hướng dẫn trong form (một '
            'trong hai).',
            'An App Password is needed, or an oauth_token taken from the browser as the form '
            'explains (one of the two).',
        )
    return _from_app_password(gpsoauth, email, password)


def _apify_verify_token(fields):
    """Check an Apify Personal API token against the API before a virtual connector is saved."""
    import httpx

    token = str(fields.get('apify_token') or fields.get('apify_token_raw') or '').strip()
    if not token:
        return None, _say('Cần dán Apify Personal API token.', 'Paste an Apify Personal API token.')
    try:
        reply = httpx.get(
            'https://api.apify.com/v2/users/me',
            headers={'Authorization': f'Bearer {token}'},
            timeout=15,
        )
    except Exception as exc:
        return _network_error('Apify', 'Apify', exc, '', '')
    status = reply.status_code
    if status == 200:
        return token, ''
    if status == 401 or status == 403:
        return None, _say(
            'Apify từ chối token này. Copy lại Personal API token tại '
            'console.apify.com/settings/integrations rồi thử lại.',
            'Apify rejected this token. Copy the Personal API token again at '
            'console.apify.com/settings/integrations and try again.',
        )
    return None, _say(
        f'Apify trả HTTP {status}. Thử lại sau ít phút.',
        f'Apify returned HTTP {status}. Try again in a few minutes.',
    )


# The only code a catalog may point at.
HANDLERS = dict(
    google_master_token=_google_master_token,
    apify_verify_token=_apify_verify_token,
)

# Older naota.facebook-monitor packs declare only the apify_token field and no exchange. Their
# virtual connector cannot be dialled by validate_connection, so the token is verified here.
_FACEBOOK_MONITOR_EXCHANGE = dict(
    handler='apify_verify_token',
    inputs=['apify_token'],
    output='apify_token',
    skip_if_output=False,
)


def _exchange_spec(connector) -> dict:
    conn = connector or {}
    spec = (conn.get('auth') or {}).get('exchange') or {}
    if not spec and conn.get('id') == 'facebook-monitor':
        return _FACEBOOK_MONITOR_EXCHANGE
    return spec


def _missing_inputs(connector, fields: dict, inputs: list) -> list:
    """Labels of required inputs left blank. Inputs marked optional in auth.fields may stay empty,
    the handler checks the combination itself (Google Keep: App Password OR oauth_token)."""
    declared = (connector or {}).get('auth') or {}
    by_key = {item.get('key'): item for item in declared.get('fields') or []}
    labels = []
    for key in inputs:
        meta = by_key.get(key) or {}
        if _blank(fields.get(key)) and not meta.get('optional'):
            labels.append(meta.get('label') or key)
    return labels


def run(connector, fields):
    """Run the connector's credential exchange, if it declares one. Returns (new_fields, error).

    The returned dict is always a copy with the `drop` fields removed, error or not, so a caller
    can never save by accident something that had to be thrown away.
    """
    result = dict(fields or {})
    spec = _exchange_spec(connector)
    if not spec:
        return result, ''

    to_drop = list(spec.get('drop') or [])

    def scrubbed():
        for name in to_drop:
            result.pop(name, None)
        return result

    output_key = str(spec.get('output') or '')
    inputs = list(spec.get('inputs') or [])
    # A conversion (Google) is skipped once its output exists; a validation (Apify) still checks
    # the final value, feeding it in as the first input when that input is empty.
    if output_key and not _blank(result.get(output_key)):
        if spec.get('skip_if_output') is not False:
            return scrubbed(), ''
        if inputs and _blank(result.get(inputs[0])):
            result[inputs[0]] = str(result.get(output_key) or '').strip()

    missing = _missing_inputs(connector, result, inputs)
    if missing:
        names = ', '.join(missing)
        return scrubbed(), _say(f'Thiếu: {names}.', f'Missing: {names}.')

    handler = HANDLERS.get(str(spec.get('handler') or ''))
    if not handler:
        return scrubbed(), _say(
            'Bản Naota này chưa biết cách đổi credential cho connector đó. Cập nhật Naota rồi '
            'thử lại.',
            'This Naota version does not know how to exchange credentials for that connector. '
            'Update Naota and try again.',
        )

    try:
        value, problem = handler({key: result.get(key) for key in inputs})
    except Exception as exc:
        kind = type(exc).__name__
        return scrubbed(), _say(
            f'Lỗi khi đổi credential ({kind}).',
            f'Error while exchanging credentials ({kind}).',
        )
    if problem or not value:
        fallback = _say('Không đổi được credential.', 'Could not exchange the credentials.')
        return scrubbed(), problem or fallback

    result[output_key] = value
    return scrubbed(), ''
