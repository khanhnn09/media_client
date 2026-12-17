"""Đổi tài khoản Muse trên CÙNG profile bằng chuỗi cookie (2026-12-17).

Người dùng dán chuỗi dạng `hatch_sess=...; datr=...; hatch_native_auth_device=...`
(copy từ DevTools/extension của 1 trình duyệt đã đăng nhập tài khoản khác).
Tool xoá MỌI cookie + site data của muse.ai VÀ phiên Meta (*.meta.com) trong Chrome của profile rồi nạp
cookie mới qua CDP — Chrome vẫn giữ nguyên proxy/fingerprint/cookie Google…,
chỉ đổi tài khoản Muse.

Thuộc tính cookie lấy theo cookie THẬT của muse.ai (đo trên profile đang đăng
nhập): `hatch_sess`/`hatch_gw`/`hatch_vml`/`datr` → `.muse.ai` Lax; `__Host-*`
và `hatch_native_auth_*` → host-only `muse.ai` Strict; tất cả Secure + HttpOnly
(trừ vài cookie giao diện như `theme`/`wd`/`dpr`/`_fbp`).

Chuỗi cookie được lưu `muse_cookies.json` (gitignore) theo profile, cờ `pending`
= chưa nạp. Nạp ngay nếu Chrome của profile đang mở; không thì nạp lúc làn Muse
khởi động lần tới.
"""
import json
import threading
import time
from pathlib import Path

_FILE = Path(__file__).resolve().parent.parent / 'muse_cookies.json'
_LOCK = threading.Lock()

MUSE_ORIGIN = 'https://muse.ai'
REQUIRED = 'hatch_sess'
_NOT_HTTPONLY = {'theme', 'wd', 'dpr', '_fbp', 'layout_state'}
_YEAR = 365 * 24 * 3600


# ── lưu trữ ─────────────────────────────────────────────────────────────────
def _load() -> dict:
    try:
        return json.loads(_FILE.read_text('utf-8'))
    except Exception:
        return {}


def _save(data: dict):
    tmp = _FILE.with_suffix('.tmp')
    tmp.write_text(json.dumps(data, ensure_ascii=False), 'utf-8')
    tmp.replace(_FILE)


def store(profile_id, cookie: str):
    with _LOCK:
        d = _load()
        d[str(profile_id)] = {'cookie': cookie, 'pending': True, 'updated_at': time.time()}
        _save(d)


def pending_cookie(profile_id) -> str:
    e = _load().get(str(profile_id)) or {}
    return e.get('cookie', '') if e.get('pending') else ''


def mark_applied(profile_id):
    with _LOCK:
        d = _load()
        e = d.get(str(profile_id))
        if e:
            e['pending'] = False
            e['applied_at'] = time.time()
            _save(d)


def info(profile_id) -> dict:
    e = _load().get(str(profile_id)) or {}
    return {'pending': bool(e.get('pending')), 'updatedAt': e.get('updated_at'),
            'appliedAt': e.get('applied_at')}


# ── phân tích chuỗi ──────────────────────────────────────────────────────────
def parse_cookie_string(raw: str) -> list:
    """Nhận `a=b; c=d` (có thể có tiền tố `Cookie:`, xuống dòng) hoặc JSON mảng
    `[{name, value}, ...]` (export từ extension). Trả [(name, value)]."""
    raw = (raw or '').strip()
    if not raw:
        return []
    if raw.startswith('['):
        try:
            return [(str(c['name']).strip(), str(c['value']))
                    for c in json.loads(raw) if c.get('name')]
        except Exception:
            pass
    if raw.lower().startswith('cookie:'):
        raw = raw[7:]
    out, seen = [], set()
    for part in raw.replace('\n', ';').split(';'):
        if '=' not in part:
            continue
        name, value = part.split('=', 1)
        name, value = name.strip(), value.strip()
        if not name or name in seen:
            continue
        seen.add(name)
        out.append((name, value))
    return out


def validate(raw: str) -> tuple:
    """(cookies, lỗi). Bắt buộc có hatch_sess — thiếu nó thì không đăng nhập được."""
    cookies = parse_cookie_string(raw)
    if not cookies:
        return [], 'Không đọc được cookie nào (dạng đúng: tên=giá trị; tên2=giá trị2)'
    names = {n for n, _ in cookies}
    if REQUIRED not in names:
        return cookies, f'Thiếu cookie {REQUIRED} — đây là cookie phiên đăng nhập Muse'
    return cookies, ''


def cookie_params(name: str, value: str) -> dict:
    p = {'name': name, 'value': value, 'path': '/', 'secure': True,
         'httpOnly': name not in _NOT_HTTPONLY,
         'expires': time.time() + _YEAR}
    if name.startswith('__Host-') or name.startswith('hatch_native_auth'):
        p['url'] = MUSE_ORIGIN + '/'       # host-only (không Domain) — bắt buộc với __Host-
        p['sameSite'] = 'Strict'
    else:
        p['domain'] = '.muse.ai'
        p['sameSite'] = 'Lax'
    return p


# Muse đăng nhập qua tài khoản Meta: còn phiên Meta (cookie `fs`… trên auth.meta.com/
# accountscenter.meta.com) thì muse.ai tự đăng nhập lại tài khoản CŨ, ghi đè hatch_sess vừa
# nạp (đã gặp thật 2026-12-17). Nên xoá cả phiên Meta; Facebook/Google giữ nguyên.
_WIPE_DOMAINS = ('muse.ai', 'meta.com')
_WIPE_ORIGINS = ('https://muse.ai', 'https://auth.meta.com', 'https://accountscenter.meta.com',
                 'https://www.meta.com')


def _is_muse_domain(domain: str) -> bool:
    d = (domain or '').lstrip('.').lower()
    return any(d == x or d.endswith('.' + x) for x in _WIPE_DOMAINS)


_STORAGE_TYPES = ('local_storage,session_storage,indexeddb,cache_storage,service_workers,'
                  'websql,file_systems,shader_cache,storage_buckets')

# ⚠️ Muse giữ thông tin đăng nhập ở IndexedDB (hatch-cvm-credentials…) và tự cấp lại phiên
# tài khoản CŨ từ đó dù cookie đã đổi (đã gặp thật 2026-12-17). Xoá bằng JS ngay trong
# trang muse.ai cho chắc (lệnh CDP clearDataForOrigin lỗi thì chỉ im lặng).
_WIPE_JS = r"""(async()=>{const o={idb:[],ls:0,sw:0,caches:0};
try{for(const d of (await indexedDB.databases()))if(d.name){
  await new Promise(r=>{const q=indexedDB.deleteDatabase(d.name);q.onsuccess=q.onerror=q.onblocked=()=>r();});
  o.idb.push(d.name);}}catch(e){o.idbErr=String(e)}
try{o.ls=localStorage.length;localStorage.clear();sessionStorage.clear()}catch(e){}
try{for(const r of (await navigator.serviceWorker.getRegistrations())){await r.unregister();o.sw++}}catch(e){}
try{for(const k of (await caches.keys())){await caches.delete(k);o.caches++}}catch(e){}
return JSON.stringify(o)})()"""


def _wipe_page_storage(send) -> dict:
    """Chỉ chạy khi tab đang ở muse.ai (IndexedDB/localStorage gắn theo origin của trang)."""
    try:
        href = ((send('Runtime.evaluate', {'expression': 'location.origin', 'returnByValue': True})
                 or {}).get('result') or {}).get('value') or ''
        if 'muse.ai' not in href:
            return {'skipped': href}
        r = send('Runtime.evaluate', {'expression': _WIPE_JS, 'awaitPromise': True,
                                      'returnByValue': True}) or {}
        return json.loads((r.get('result') or {}).get('value') or '{}')
    except Exception as e:
        return {'error': str(e)}


def apply(send, cookies: list) -> dict:
    """Xoá cookie + site data muse.ai rồi nạp `cookies`. `send(method, params)` gửi
    lệnh CDP tới 1 PAGE target (Network.* không có ở browser target)."""
    cur = (send('Network.getAllCookies', {}) or {}).get('cookies') or []
    removed = 0
    for c in cur:
        if not _is_muse_domain(c.get('domain')):
            continue
        try:
            send('Network.deleteCookies', {'name': c['name'], 'domain': c['domain'],
                                           'path': c.get('path') or '/'})
            removed += 1
        except Exception:
            pass
    wiped = _wipe_page_storage(send)
    for origin in _WIPE_ORIGINS:   # localStorage/IndexedDB của tài khoản cũ (hatch-*, Meta)
        for types in ('all', _STORAGE_TYPES):
            try:
                send('Storage.clearDataForOrigin', {'origin': origin, 'storageTypes': types})
                break
            except Exception:
                continue
    failed = []
    for name, value in cookies:
        try:
            r = send('Network.setCookie', cookie_params(name, value)) or {}
            if r.get('success') is False:
                failed.append(name)
        except Exception:
            failed.append(name)
    now = (send('Network.getCookies', {'urls': [MUSE_ORIGIN + '/']}) or {}).get('cookies') or []
    got = {c['name']: c['value'] for c in now}
    ok = got.get(REQUIRED) == dict(cookies).get(REQUIRED)
    return {'removed': removed, 'set': len(cookies) - len(failed), 'failed': failed,
            'sessionOk': ok, 'storage': wiped}


def _on_muse(send) -> bool:
    try:
        v = ((send('Runtime.evaluate', {'expression': 'location.origin+"|"+document.readyState',
                                        'returnByValue': True}) or {}).get('result') or {}).get('value') or ''
        return v.startswith(MUSE_ORIGIN + '|') and not v.endswith('loading')
    except Exception:
        return False


def apply_on_port(port: int, cookies: list) -> dict:
    """Nạp vào Chrome đang mở (login browser) qua cổng DevTools: dùng tab muse.ai
    nếu có (rồi nạp lại tab đó), không thì tab đầu tiên."""
    from .cdp_tab import CdpTab, list_targets
    pages = [t for t in list_targets(port) if t.get('type') == 'page']
    if not pages:
        raise RuntimeError('Chrome không có tab nào')
    muse = [t for t in pages if 'muse.ai' in (t.get('url') or '')]
    t = (muse or pages)[0]
    tab = CdpTab(port, t['id']).connect()
    try:
        send = lambda m, p: tab.send(m, p, timeout=20)
        # Dữ liệu trang (IndexedDB…) chỉ xoá được khi tab ĐANG ở muse.ai — login browser vừa
        # mở thường còn ở new-tab (đã gặp: bỏ qua xoá IndexedDB → vẫn vào tài khoản cũ).
        if not _on_muse(send):
            try:
                send('Page.navigate', {'url': MUSE_ORIGIN + '/'})
            except Exception:
                pass
            for _ in range(40):
                time.sleep(0.5)
                if _on_muse(send):
                    break
        res = apply(send, cookies)
        try:
            tab.send('Page.navigate', {'url': MUSE_ORIGIN + '/'}, timeout=20)
        except Exception:
            pass
        return res
    finally:
        tab.close()

