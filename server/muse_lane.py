"""Profile loại "Muse AI" (`worker_mode='muse'`, https://muse.ai) — 2026-10-11.

Muse AI là MỘT LOẠI PROFILE độc lập như VEO/Flow, Gemini… (KHÔNG phải làn tab phụ như
Omni): profile loại này mở Chrome, vào muse.ai bằng TAB CHÍNH (profile phải đã đăng nhập
Muse) và chạy `MuseLane` làm việc duy nhất — nhận task ẢNH + VIDEO của project bật
"Muse AI" rồi tạo bằng giao diện chat (xem `worker._run_muse_loop`).

VÌ SAO DOM mà không phải API: Muse là agent chạy trên VM riêng, mọi tin nhắn đi qua
WebSocket mã hóa (xem tests/utils/muse_dom.py) — không có endpoint REST để gọi.

Heartbeat bằng machine code `selenium-<id>-muse` (taskMode `all`) — backend giao đúng task
ảnh/video của project bật `enable_muse` (`heartbeat.py`), cạnh tranh cùng hàng đợi với các
máy khác qua `FOR UPDATE SKIP LOCKED`.

Chạy theo LÔ (batch): nhận tối đa `muse_batch_size` task → gửi lần lượt vào chat →
chờ đủ kết quả → tải về → upload → nghỉ cho đủ `muse_batch_gap_secs` kể từ lúc gửi
lô → lô kế. Tab điều khiển qua websocket CDP (`cdp_tab.py`).

Prompt gửi Muse = <tiền tố tạo ảnh/video> + prompt task + <hậu tố tỉ lệ khung hình>
(sửa ở tab Cài đặt "Muse AI"). Mặc định tiền tố:
  "I want to create a video of " / "I want to create an image of ".

Gán kết quả về đúng task (ĐÃ KIỂM CHỨNG trên Muse thật, 2026-10-11): Muse gộp nhiều yêu
cầu thành 1 tin trả lời ("Here are both videos.") nên KHÔNG dựa vào vị trí được, nhưng nó
tự đặt tên file theo MÃ ĐẦU PROMPT: prompt "CUE_346. Style…" → file
`media-generation-cue-346-golden-scroll-0-<uuid>.mp4`, "CUE_345…" → `…cue-345-boy-dusty-path…`.
Prompt gửi Muse luôn mang `TASK_<id>:` (cùng quy ước VEO) ngay sau tiền tố, nên gán theo:
  1. `task-<id>` (slug của `TASK_<id>`) có trong tên media;
  2. mã đầu prompt gốc (`CUE_346`/`SCENE_380` → `cue-346`/`scene-380`) có trong tên media;
  3. thứ tự xuất hiện — CHỈ khi tắt `muse_name_token` và prompt không có mã nào (không đảm bảo).
⚠️ Chưa kiểm chứng Muse có đặt tên file chứa `task-<id>` không (mới thấy nó lấy mã CUE trong prompt).
"""
from __future__ import annotations

import base64
import json
import re
import shutil
import tempfile
import threading
import time
import unicodedata
from pathlib import Path

from .cdp_tab import CdpTab, CdpError, debug_port_of
from .config import FLOW_SERVER, POLL_INTERVAL, req_lib
from .local_settings import get_local_settings
from .managers import pm
from .run_hours import in_run_hours

MUSE_URL = 'https://muse.ai/'
BUSY_LABELS = ['Dừng', 'Dừng nhiệm vụ', 'Stop', 'Stop task', 'Stop generating', 'Stop response']
VIDEO_MODES = ('textToVideo', 'imageToVideo', 'componentsToVideo', 'frameToVideo')

_ACCOUNT_BACKOFF_SECS = 600


# ── Dựng prompt (hàm thuần, test được) ───────────────────────────────────────
def is_video_task(task: dict) -> bool:
    return (task.get('mode') or '') in VIDEO_MODES


def build_prompt(task: dict, settings: dict | None = None, with_token: bool = True) -> str:
    """<tiền tố ảnh|video> + prompt + <hậu tố tỉ lệ> (+ mã gán kết quả)."""
    s = settings if settings is not None else get_local_settings()
    video = is_video_task(task)
    prefix = str(s.get('muse_prefix_video' if video else 'muse_prefix_image') or '')
    if prefix and not prefix.endswith((' ', '\n')):
        prefix += ' '
    body = (task.get('prompt_text') or task.get('title') or '').strip()
    ratio = (task.get('aspect_ratio') or '').strip()
    suffix = ''
    tpl = str(s.get('muse_aspect_suffix') or '')
    # Hậu tố prompt: {ratio} = tỉ lệ project, {task} = TASK_<id>, {kind} = video|image.
    # Template có {ratio} mà task không có tỉ lệ thì bỏ cả hậu tố (giữ hành vi cũ).
    if tpl and (ratio or '{ratio}' not in tpl):
        suffix = (tpl.replace('{ratio}', ratio).replace('{task}', task_token(task))
                  .replace('{kind}', 'video' if video else 'image'))
    # `TASK_<id>:` như VEO — mã để gán kết quả về đúng task (Muse đặt tên file theo mã đầu prompt).
    if with_token and s.get('muse_name_token', 1) and not _TASK_LEAD.match(body):
        body = f'{task_token(task)}: {body}'
    return f'{prefix}{body}{suffix}'


_TASK_LEAD = re.compile(r'^\s*TASK_\d+')


def task_token(task: dict) -> str:
    return f'TASK_{task.get("id")}'


def task_slug(task: dict) -> str:
    """Slug tên file ứng với `TASK_<id>` → `task-<id>`."""
    return f'task-{task.get("id")}'


_LEAD_ID = re.compile(r'^\s*([A-Za-z]+_\d+)')


def lead_slug(task: dict) -> str:
    """Mã đầu prompt dạng slug tên file Muse: "CUE_346. Style…" → "cue-346"; không có → ''."""
    m = _LEAD_ID.match((task.get('prompt_text') or task.get('title') or ''))
    return m.group(1).lower().replace('_', '-') if m else ''


_WORD = re.compile(r'[a-z0-9]{4,}')


def _no_zero(text: str) -> str:
    """Bỏ số 0 đứng đầu sau dấu gạch: "cue-074" → "cue-74" (Muse có thể đặt tên file không có số 0)."""
    return re.sub(r'-0+(?=\d)', '-', text)


def assign_media(tasks: list, media: list, order_fallback: bool = False, wrong_kind: bool = False) -> dict:
    """Gán media mới (list {kind,label,src}, theo thứ tự xuất hiện) cho task: theo
    `task-<id>` rồi mã đầu prompt gốc trong nhãn; `order_fallback` mới gán theo thứ tự
    (cùng loại ảnh/video) cho task KHÔNG có mã nào. Trả {task_id: media}.

    `wrong_kind=True`: ngược lại — tìm media KHỚP MÃ task nhưng SAI LOẠI (task video mà Muse tạo ảnh, hoặc ngược
    lại) để báo lỗi; không dùng thứ tự."""
    out: dict = {}

    def kind_ok(t, m) -> bool:
        return (is_video_task(t) == (m.get('kind') == 'video')) != wrong_kind
    left = list(media)
    leads = [lead_slug(t) for t in tasks if lead_slug(t)]
    for t in tasks:
        ls = lead_slug(t)
        if ls and leads.count(ls) > 1:
            ls = ''                  # mã đầu prompt trùng giữa 2 task (khác project) → không dùng
        keys = [k for k in (task_slug(t), ls) if k]
        hit = None
        want_kind = ('video' if is_video_task(t) else 'image')    # task video CHỈ nhận video, task ảnh CHỈ nhận ảnh
        if wrong_kind:
            want_kind = 'image' if want_kind == 'video' else 'video'
        for k in keys:                       # mã đầu prompt trước, rồi mã m<id>
            k = _no_zero(k)
            hit = next((m for m in left
                        if m.get('kind') == want_kind and re.search(r'(?<![a-z0-9])' + re.escape(k) + r'(?![a-z0-9])',
                                     _no_zero((m.get('label') or '').lower().replace('_', '-')))), None)
            if hit:
                break
        if hit:
            out[t['id']] = hit
            left.remove(hit)
    # Nhãn không có mã (Muse cắt tên file) → dùng tin nhắn liền trước ô media. Chỉ gán khi ctx
    # chỉ khớp ĐÚNG 1 task cùng loại (tin nhắn nhắc nhiều mã thì bỏ qua, tránh gán nhầm).
    for m in list(left):
        ctx = _no_zero((m.get('ctx') or '').lower().replace('_', '-'))
        if not ctx:
            continue
        cands = []
        for t in tasks:
            if t['id'] in out or not kind_ok(t, m):
                continue
            ks = [task_slug(t)]          # CHỈ TASK_<id>: mã CUE_xx có thể trùng giữa các project
            if any(re.search(r'(?<![a-z0-9])' + re.escape(k) + r'(?![a-z0-9])', ctx) for k in ks):
                cands.append(t)
        if len(cands) == 1:
            out[cands[0]['id']] = m
            left.remove(m)
    # Tin "TASK_<id> created successfully." đứng SAU ô media (do hậu tố prompt yêu cầu) — chỉ dùng khi chưa gán
    # được bằng nhãn/tin trước (Muse có lúc ghi nhầm mã trong tin này nên là tín hiệu yếu nhất).
    for m in list(left):
        after = (m.get('after') or '').lower().replace('_', '-')
        mm = re.search(r'(?<![a-z0-9])task-(\d+)(?![a-z0-9])', after)
        if not mm:
            continue
        t = next((x for x in tasks if x['id'] not in out and str(x['id']) == mm.group(1)
                  and kind_ok(x, m)), None)
        if t:
            out[t['id']] = m
            left.remove(m)
    if order_fallback and not wrong_kind:
        for t in tasks:
            if t['id'] in out or lead_slug(t):
                continue                 # task có mã đầu chỉ nhận media ĐÚNG mã, không đoán theo thứ tự
            want = 'video' if is_video_task(t) else 'image'
            for m in left:
                if m.get('kind') == want:
                    out[t['id']] = m
                    left.remove(m)
                    break
    return out


# ── Muse TỪ CHỐI tạo (trả lời bằng chữ thay vì media) ────────────────────────
# Ví dụ: "I wasn't able to generate TASK_5539: CUE_294 (…). If you'd like, I can try …"
#        "I can't generate TASK_5515: CUE_282 as written." / "…TASK_5551: CUE_300 or TASK_5553: …"
_REFUSAL_RE = re.compile(
    r"(?:I\s+(?:wasn['’]t|was\s+not|am\s+not|['’]m\s+not)\s+able\s+to|I\s+(?:can['’]t|cannot|couldn['’]t|could\s+not)|"
    r"I['’]m\s+unable\s+to|I\s+am\s+unable\s+to|unable\s+to)\s+(?:generate|create|make|produce)"
    # Tiếng Việt: "không thể tạo/dựng/sinh/thực hiện", "chưa thể tạo", "không tạo được", "từ chối tạo"
    r"|(?:không|chưa)\s+(?:thể|có\s+thể|được\s+phép)\s+(?:tạo|dựng|sinh|thực\s+hiện)"
    r"|không\s+(?:tạo|dựng|sinh|thực\s+hiện)\s+được"
    r"|từ\s+chối\s+(?:tạo|dựng|sinh)", re.I)
# Nhãn vai trò thay đổi theo ngôn ngữ giao diện Muse (EN: "User message:", VI: "Tin nhắn của người dùng:").
_MSG_SPLIT = re.compile(r'(User message|Assistant message|Tin nhắn của người dùng|Tin nhắn của Assistant)\s*:')


def _role(label: str) -> str:
    l = (label or '').lower()
    return 'user' if l.startswith('user') or 'người dùng' in l else 'assistant'


def _blocks(page_text: str) -> list:
    parts = _MSG_SPLIT.split(page_text or '')
    return [(_role(parts[i]), parts[i + 1].strip()) for i in range(1, len(parts) - 1, 2)]


def err_regex(tid) -> 're.Pattern':
    """`TASK_<id> error creating media; reason: ...` — định dạng lỗi do hậu tố prompt yêu cầu."""
    return re.compile(r'TASK_%s(?!\d)\s*[:\-]?\s*error\s+creating\s+media\s*[;:,.\-]*\s*(?:reason\s*[:\-]?\s*)?([^\n]*)'
                      % re.escape(str(tid)), re.I)


def find_replies(page_text: str, ids) -> dict:
    """{task_id: nội dung chữ Muse trả lời} cho task chưa có media: các tin TRỢ LÝ nằm sau tin người dùng
    gần nhất chứa `TASK_<id>`, tới trước tin người dùng kế tiếp; bỏ tin nhắc mã TASK của task KHÁC trong lô."""
    blocks = _blocks(page_text)
    idset = {str(i) for i in ids}
    out = {}
    for tid in ids:
        tok = re.compile(r'TASK_%s(?!\d)' % re.escape(str(tid)))
        last_user = -1
        for i, (role, txt) in enumerate(blocks):
            if role == 'user' and tok.search(txt):
                last_user = i
        if last_user < 0:
            continue
        texts = []
        for role, txt in blocks[last_user + 1:]:
            if role == 'user':
                break
            if not txt:
                continue
            others = {m for m in re.findall(r'TASK_(\d+)', txt)} - {str(tid)}
            if others & idset:
                continue                    # tin này nói về task khác trong lô
            texts.append(' '.join(txt.split()))
        if texts:
            out[tid] = ' '.join(texts)[:600]
    return out


def find_refusals(page_text: str, ids) -> dict:
    """{task_id: nội dung tin Muse từ chối}. Chỉ tính tin TRỢ LÝ nằm SAU tin người dùng gần nhất
    chứa `TASK_<id>` (task gửi lại thì lời từ chối cũ không tính) và câu từ chối phải nhắc `TASK_<id>`."""
    blocks = _blocks(page_text)                    # [(role, text)]
    out = {}
    for tid in ids:
        tok = re.compile(r'TASK_%s(?!\d)' % re.escape(str(tid)))
        last_user = -1
        for i, (role, txt) in enumerate(blocks):
            if role == 'user' and tok.search(txt):
                last_user = i
        if last_user < 0:
            continue
        errm = err_regex(tid)
        for role, txt in blocks[last_user + 1:]:
            if role != 'assistant':
                continue
            em = errm.search(txt)
            if em:                                  # đúng format lỗi do hậu tố prompt yêu cầu
                out[tid] = ' '.join(txt.split())[:800]      # lưu TOÀN BỘ chữ của tin báo lỗi
                break
            for m in _REFUSAL_RE.finditer(txt):
                seg_end = len(txt)
                for sep in ('. ', chr(10)):
                    k = txt.find(sep, m.end() + 20)
                    if k != -1:
                        seg_end = min(seg_end, k)
                if tok.search(txt[m.start():seg_end]):
                    out[tid] = txt[:600]
                    break
            if tid in out:
                break
    # Dự phòng KHÔNG phụ thuộc nhãn vai trò: giao diện/ngôn ngữ khác có thể không có "User message"/
    # "Tin nhắn của …" nên không tách được tin. Quét thẳng cả trang tìm `TASK_<id> error creating media;
    # reason: …`; bỏ qua chỗ chính là câu mẫu trong prompt (`<short reason>`) và tin cũ nằm TRƯỚC lần gửi
    # gần nhất của task (prompt có `TASK_<id>:`).
    text = page_text or ''
    for tid in ids:
        if tid in out:
            continue
        sent = text.rfind('TASK_%s:' % tid)
        for m in err_regex(tid).finditer(text):
            reason = m.group(1).strip()
            if 'short reason' in reason.lower() or reason.startswith('<'):
                continue                              # câu mẫu trong chính prompt
            if m.start() < sent:
                continue                              # tin lỗi cũ, trước lần gửi này
            # Không có nhãn để biết tin kết thúc ở đâu → lấy từ chỗ khớp tới hết đoạn (tối đa 800 ký tự).
            tail = text[m.start():m.start() + 800].split('\n\n')[0]
            out[tid] = ' '.join(tail.split())
            break
    return out


# ── JS chạy trong trang Muse ─────────────────────────────────────────────────
_STATE_JS = """(function(){
  var ta = document.querySelector('textarea');
  var busy = Array.from(document.querySelectorAll('button')).some(function(b){
    return %s.indexOf(b.getAttribute('aria-label')||'') >= 0; });
  var txt = (document.body && document.body.innerText) || '';
  return {url: location.href, ready: !!ta, busy: busy,
          login: !ta && /Đăng nhập|Đăng ký|Log in|Sign in|Sign up|waitlist|danh sách chờ/i.test(txt),
          error: /Đã xảy ra lỗi|Something went wrong|An error occurred/i.test(txt) && !ta,
          vis: document.visibilityState};
})()""" % json.dumps(BUSY_LABELS)

_MEDIA_JS = """(function(){
  var out = [];
  // Nhãn đổi theo ngôn ngữ giao diện Muse: "Mở video …"/"Open animated video …",
  // "Mở hình ảnh đã tạo …"/"Open generated image …" — nhận cả hai, phân loại theo thẻ con.
  var LAB = /^(Mở |Open |View |Xem )|image|hình ảnh|video/i;
  // Muse cắt tên file ở ~30 ký tự đầu prompt nên mã TASK_/CUE_ có thể KHÔNG nằm trong nhãn.
  // Ngữ cảnh = tin prompt người dùng liền trước ô media (xem ctxOf).
  var CODE = /TASK_\\d+/;
  function roleOf(p){
    var r = p.getAttribute && p.getAttribute('data-message-role');
    if (!r && p.querySelector) { var q = p.querySelector('[data-message-role]'); r = q ? q.getAttribute('data-message-role') : ''; }
    if (r) return r;
    return /^\\s*(Bạn|You|Tin nhắn của người dùng|User message)\\s*:/i.test(p.innerText || '') ? 'user' : 'assistant';
  }
  // (2026-12-17) Muse trả 1 trong 2 kiểu:
  //   (a) tin prompt người dùng → ô media → "TASK_x created successfully."
  //   (b) "TASK_x created successfully." → ô media (đã gặp thật trên lô 2 video 2026-12-17)
  // Đi ngược từ ô media: gặp tin người dùng hoặc tin trợ lý chứa TASK_<id> (kể cả "created successfully")
  // đứng ngay trước ô media thì lấy; chỉ dừng khi chạm ô media trước đó hoặc tin báo lỗi.
  function ctxOf(el){
    var log = el.closest('[role=log]');
    var msg = el;
    while (log && msg.parentElement && msg.parentElement !== log) msg = msg.parentElement;
    if (!log || msg.parentElement !== log) return '';
    var p = msg.previousElementSibling, n = 0;
    while (p && n < 4) {
      var t = (p.innerText || '');
      if (roleOf(p) === 'user') return CODE.test(t) ? t.slice(0, 400) : '';
      if (p.querySelector('[data-hatch-video-wrapper],img[src^="blob:"]')
          || /error creating/i.test(t)) return '';
      if (CODE.test(t)) return t.slice(0, 400);
      p = p.previousElementSibling; n++;
    }
    return '';
  }
  // Tin báo SAU ô media: "TASK_<id> created successfully.". Dừng khi gặp tin người dùng kế tiếp, ô media
  // kế tiếp, HOẶC tin trợ lý mà ngay sau nó lại là 1 ô media khác (khi đó tin ấy là tiêu đề của ô media sau,
  // không phải của ô này — đã gặp thật 2026-12-17: Video 1 có after="TASK_2 created successfully.").
  function afterOf(el){
    var log = el.closest('[role=log]');
    var msg = el;
    while (log && msg.parentElement && msg.parentElement !== log) msg = msg.parentElement;
    if (!log || msg.parentElement !== log) return '';
    var p = msg.nextElementSibling, n = 0;
    while (p && n < 3) {
      var t = (p.innerText || '');
      if (/^\\s*(Bạn|You|Tin nhắn của người dùng|User message)\\s*:/i.test(t)) return '';
      if (p.querySelector('[data-hatch-video-wrapper],img[src^="blob:"]')) return '';
      if (/TASK_\\d+/.test(t)) {
        var nx = p.nextElementSibling;
        if (nx && nx.querySelector && nx.querySelector('[data-hatch-video-wrapper],img[src^="blob:"]')) return '';
        return t.slice(0, 200);
      }
      p = p.nextElementSibling; n++;
    }
    return '';
  }
  document.querySelectorAll('[aria-label]').forEach(function(b){
    var l = b.getAttribute('aria-label') || '';
    if (!LAB.test(l)) return;
    var v = b.querySelector('video');
    var vsrc = v ? (v.currentSrc || v.src || '') : '';
    // (2026-12-12) Muse đổi giao diện: ô video giờ chỉ hiện ẢNH POSTER (data-hatch-video-wrapper,
    // data-hatch-video-ready="false"), thẻ <video> chỉ được tạo khi chuột rê vào. Nhận diện video theo
    // thuộc tính wrapper / nhãn "video", KHÔNG theo sự có mặt của thẻ <video> nữa.
    var isVid = !!v || b.getAttribute('data-hatch-video-wrapper') === 'true'
                || /animated video|^(Mở |Open |Xem |View )video/i.test(l);
    var i = b.querySelector('img[src^="blob:"]');
    var poster = b.getAttribute('data-hatch-video-poster') || (isVid && i ? i.src : '');
    if (isVid) {
      // `src` = khoá ỔN ĐỊNH = nhãn ô (tên file có uuid). Sau khi tải lại trang, ô video có thể chỉ là ô
      // xám + "0:10", CHƯA có poster lẫn <video> — nên không dùng poster làm khoá. Link video thật nằm ở
      // `video` (rỗng nếu chưa tạo); `poster` chỉ để tham khảo.
      out.push({kind:'video', label:l, src:'video:' + l, video:vsrc, poster:poster,
                ctx: ctxOf(b), after: afterOf(b)});
      return;
    }
    if (!i) return;
    out.push({kind:'image', label:l, src:i.src, ctx: ctxOf(b), after: afterOf(b)});
  });
  return out;
})()"""

# Tình trạng nạp các ô media: tổng số ô + số ô ảnh/poster CHƯA tải xong (img chưa complete/naturalWidth=0).
# Ô video mới hiện có thể chưa có cả <img> poster (data-hatch-video-poster rỗng) — cũng tính là chưa xong.
_MEDIA_LOAD_JS = """(function(){
  var cells = Array.from(document.querySelectorAll('[aria-label]')).filter(function(b){
    var l = b.getAttribute('aria-label') || '';
    return b.getAttribute('data-hatch-video-wrapper') === 'true'
           || /animated video|^(Mở |Open |Xem |View )(video|hình ảnh|generated image|image)/i.test(l);
  });
  var pending = 0;
  cells.forEach(function(b){
    if (b.getAttribute('data-hatch-video-wrapper') === 'true') {
      // Ô video: dấu hiệu đã dựng xong là có thời lượng ("0:10") hoặc đã có <video>. Poster có thể
      // không bao giờ tải (đã gặp thật) nên KHÔNG chờ poster.
      if (!b.querySelector('video') && !/\\d+:\\d{2}/.test(b.innerText || '')) pending++;
      return;
    }
    var i = b.querySelector('img');
    if (!i || !i.complete || !i.naturalWidth) pending++;
  });
  return {n: cells.length, pending: pending};
})()"""
# Bắt file Muse tạo khi bấm "Download": ghi lại blob (URL.createObjectURL) + thẻ <a download> và bắt lỗi
# console (`Failed to download video` / `over Noise`) để fail-fast thay vì chờ 90s vô ích.
# Khi `window.__museDlBlock = true` (chế độ đọc blob qua CDP): chặn tải xuống đĩa & giữ blob không cho revoke.
# Khi `window.__museDlBlock = false` (chế độ tải thẳng ra đĩa qua CDP setDownloadBehavior): cho Chrome ghi thẳng
# file MP4 ra thư mục tạm (< 50ms, không phải mã hoá base64 15-30MB qua WebSocket CDP).
_DL_HOOK_JS = """(function(){
  window.__museDl = [];
  window.__museDlErr = [];
  if (window.__museDlHook3) return true;
  window.__museDlHook3 = 1;
  if (!window.__museDlHook2) {
    window.__museDlHook2 = 1;
    var oc = URL.createObjectURL;
    URL.createObjectURL = function(o){ var u = oc.apply(this, arguments);
      try { window.__museDl.push({u:u, type:(o && o.type) || '', size:(o && o.size) || 0}); } catch(e) {}
      return u; };
    var ac = HTMLAnchorElement.prototype.click;
    HTMLAnchorElement.prototype.click = function(){
      if (this.download) {
        window.__museDl.push({u:this.href, type:'anchor', name:this.download});
        if (window.__museDlBlock) return;
      }
      return ac.apply(this, arguments); };
    var rv = URL.revokeObjectURL;
    window.__museRevoke = rv;
    URL.revokeObjectURL = function(u){ if (window.__museDlBlock) return; return rv.apply(this, arguments); };
  }
  var ce = console.error;
  console.error = function(){
    try {
      var s = Array.from(arguments).map(function(a){
        if (a instanceof Error) return a.message || String(a);
        if (a && typeof a === 'object') return (a.error && (a.error.message || String(a.error))) || a.message || '';
        return String(a || '');
      }).join(' ');
      if (/Failed to download video|over Noise|EctoCopyButton/i.test(s)) window.__museDlErr.push(s.slice(0, 300));
    } catch(e) {}
    return ce.apply(this, arguments);
  };
  return true;
})()"""
# Chữ thông báo NGOÀI khung chat (banner/toast/hộp thoại/vùng ô nhập) — vd "Bạn đã đạt đến giới hạn sử dụng"
# có thể không hiện thành tin trả lời gắn task. Bỏ khung chat ([role=log]) và thanh bên (lịch sử chat có tên
# do prompt sinh ra) để không bắt nhầm chữ cũ.
_PAGE_NOTICE_JS = """(function(){
  var out = [];
  function txt(e){ return (e && e.innerText || '').trim(); }
  document.querySelectorAll('[role=alert],[role=status],[role=dialog],[role=alertdialog],[data-sonner-toast],[aria-live]')
    .forEach(function(e){ if (!e.closest('[role=log]')) out.push(txt(e)); });
  var ta = document.querySelector('textarea');
  if (ta) {
    var c = ta;
    for (var i = 0; i < 6 && c.parentElement; i++) {
      var p = c.parentElement;
      if (p.querySelector('[role=log]') || p.querySelector('nav,aside')) break;
      c = p;
    }
    out.push(txt(c));
  } else {
    var main = document.querySelector('main') || document.body;
    var clone = main.cloneNode(true);
    clone.querySelectorAll('[role=log],nav,aside').forEach(function(e){ e.remove(); });
    out.push((clone.innerText || clone.textContent || '').trim().slice(0, 3000));
  }
  return out.filter(Boolean).join('\\n').slice(0, 5000);
})()"""

# Chữ chat có nhãn vai trò CHUẨN HOÁ, dựng theo thuộc tính `data-message-role` của từng tin (không phụ
# thuộc nhãn hiển thị). Tin đã render dùng nhãn "Bạn:"/"Muse:", tin ảo hoá dùng "Tin nhắn của …:" —
# trước đây chỉ nhận dạng được loại sau nên tách tin sai với các tin MỚI NHẤT.
_CHAT_TEXT_JS = r"""(function(){
  var items = document.querySelectorAll('[role=log] [data-message-item]');
  if (!items.length) return (document.body && document.body.innerText) || '';
  var LBL = /(^|\n)\s*(Tin nhắn của người dùng|Tin nhắn của Assistant|User message|Assistant message|Bạn|You|Muse)\s*:\s*/g;
  var out = [];
  items.forEach(function(m){
    var role = m.getAttribute('data-message-role') === 'user' ? 'User message: ' : 'Assistant message: ';
    var t = (m.innerText || '').replace(LBL, '$1').trim();
    if (t) out.push(role + t);
  });
  return out.join('\n');
})()"""

# Các tin TRỢ LÝ nằm sau tin người dùng cuối cùng: [{id, text}]. Dùng để bắt thông báo hết giới hạn
# ("Bạn đã đạt đến giới hạn sử dụng…" — tin của Muse kèm nút "Nâng cấp") kể cả khi không có task chờ.
_TAIL_ASSISTANT_JS = r"""(function(){
  var items = Array.from(document.querySelectorAll('[role=log] [data-message-item]'));
  var out = [];
  for (var i = items.length - 1; i >= 0; i--) {
    var m = items[i];
    if (m.getAttribute('data-message-role') === 'user') break;
    out.unshift({id: m.getAttribute('data-message-id') || '', text: (m.innerText || '').trim().slice(0, 600)});
  }
  return out;
})()"""

_SCROLL_BOTTOM_JS = """(function(){
  var log = document.querySelector('[role=log]');
  var el = log; while (el && el.scrollHeight <= el.clientHeight + 4) el = el.parentElement;
  (el || document.scrollingElement).scrollTop = 1e9; return true;})()"""

# Khung chat Muse cuộn kiểu column-reverse: scrollTop 0 = cuối, âm = lên trên.
_SCROLLER_JS = ("var log=document.querySelector('[role=log]');var el=log;"
                "while(el&&el.scrollHeight<=el.clientHeight+4)el=el.parentElement;el=el||document.scrollingElement;")
_SCROLL_POS_JS = "(function(v){" + _SCROLLER_JS + "if(v!==null)el.scrollTop=v;return [el.scrollTop,el.scrollHeight];})(%s)"
_SCROLL_UP_JS = "(function(){" + _SCROLLER_JS + "el.scrollTop=el.scrollTop-0.8*el.clientHeight;return el.scrollTop;})()"

_FOCUS_JS ="(function(){var t=document.querySelector('textarea'); if(!t) return false; t.focus(); return true;})()"
_CLEAR_JS = ("(function(){var t=document.querySelector('textarea'); if(!t) return false;"
             "var d=Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype,'value');"
             "d.set.call(t,''); t.dispatchEvent(new Event('input',{bubbles:true})); t.focus(); return true;})()")
_REMOVE_SEL = ('button[aria-label="Remove attachment"], button[aria-label="Remove file"], '
               'button[aria-label="Gỡ file đính kèm"], button[aria-label="Gỡ tệp đính kèm"], '
               'button[aria-label="Xóa tệp đính kèm"], button[aria-label="Xóa tệp"]')
_ATTACHED_JS = "document.querySelectorAll('%s').length" % _REMOVE_SEL.replace("'", "\'")
_CLEAR_ATTACH_JS = ("(function(){var n=0;document.querySelectorAll('%s').forEach(function(b){b.click();n++;});return n;})()"
                    % _REMOVE_SEL.replace("'", "\'"))
_FETCH_JS = """new Promise(function(res){
  fetch(%s).then(function(r){return r.blob();}).then(function(b){
    var fr = new FileReader();
    fr.onload = function(){ res({type:b.type, size:b.size, b64:String(fr.result).split(',')[1]}); };
    fr.onerror = function(){ res({error:'FileReader'}); };
    fr.readAsDataURL(b);
  }).catch(function(e){ res({error:String(e)}); });
})"""


_MIN_VIDEO_BYTES = 100 * 1024


def _video_check(r: dict) -> str:
    """Kiểm tra file video đọc về (từ đĩa `{'bytes': ...}` hoặc `_FETCH_JS` `{'b64': ...}`).
    Trả '' nếu đạt, ngược lại là lý do.
    Đạt khi: đọc không lỗi, MIME là video/*, ≥100KB, và đúng file MP4 (hộp 'ftyp' ở byte 4-8)."""
    if not r or r.get('error') or (not r.get('b64') and not r.get('bytes')):
        return f'đọc lỗi ({(r or {}).get("error") or "rỗng"})'
    mime = (r.get('type') or '').lower()
    if mime and not mime.startswith('video/') and not mime.startswith('application/octet'):
        return f'không phải video ({mime})'
    raw = r.get('bytes')
    if raw is not None:
        head = raw[:16]
        size = len(raw)
    else:
        try:
            head = base64.b64decode(r['b64'][:24])
        except Exception:
            return 'dữ liệu hỏng'
        size = r.get('size') or len(r['b64']) * 3 // 4
    if size < _MIN_VIDEO_BYTES:
        return f'file quá nhỏ ({size} byte)'
    if head[4:8] != b'ftyp':
        return 'không phải file MP4 (thiếu ftyp)'
    return ''


class MuseLane:
    # Lỗi tài khoản/vùng vĩnh viễn → tắt profile ngay, KHÔNG hẹn tự bật lại sau 24h (đã gặp 19 task cháy
    # liên tiếp trên #127 ngày 2026-12-17: "video generation isn't available in this account's country or region").
    _PERM_STOP_RE = re.compile(
        r"country or region|isn['’]t available in this account|not available in your (?:country|region)|"
        r"không khả dụng ở quốc gia|khu vực của tài khoản", re.I)
    _NOISE_FAIL_STOP_STREAK = 2     # 2 video liên tiếp lỗi kênh Noise → proxy quá chậm, tắt profile tránh đốt quota

    def __init__(self, worker):
        self._late: dict = {}        # task hết giờ chờ nhưng CHƯA báo lỗi — còn chờ nền (tránh giao trùng sang tài khoản khác)
        self._recover_due = True      # quét media đã tạo mà chưa nhận: lúc khởi động + mỗi lần nạp lại chat
        self.w = worker
        self.profile_id = worker.profile_id
        self.machine_code = f'{worker.machine_code}-muse'
        self.handle = None
        self.tab: CdpTab | None = None
        self._thread = None
        self._halt = threading.Event()
        self._backoff_until = 0.0
        self.need_login = False
        self.done_count = 0
        self.error_count = 0
        self.inflight = 0
        self._seen: set = set()      # src blob đã xử lý — không gán lại cho lô sau
        self._noise_fail_streak = 0
        self._last_dl_noise_err = False
        self._dl_retries: dict = {}  # tid → số lần đã đẩy sang _late để thử tải lại
        self._uploads: list = []     # các luồng upload chạy nền (pipelining)
        self._upload_lock = threading.Lock()
        self._display_name = ''
        self._display_name_at = 0.0
        self._dl_dir: Path | None = None
        self._dl_disk_ok: bool | None = None

    # ── tiện ích ────────────────────────────────────────────────────────────
    def _log(self, level, msg):
        self.w._log(level, f'[muse] {msg}')

    def _stopped(self) -> bool:
        return self.w._stop.is_set() or self._halt.is_set()

    def _active_uploads(self) -> int:
        with self._upload_lock:
            self._uploads = [t for t in self._uploads if t.is_alive()]
            return len(self._uploads)

    def _wait_uploads(self, timeout: float = 60.0):
        deadline = time.time() + timeout
        while True:
            with self._upload_lock:
                alive = [t for t in self._uploads if t.is_alive()]
                self._uploads = alive
            if not alive or time.time() >= deadline:
                return
            alive[0].join(timeout=max(0.2, min(2.0, deadline - time.time())))

    @property
    def busy(self) -> bool:
        return self.inflight > 0 or self._active_uploads() > 0

    @property
    def running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def _settings(self) -> dict:
        return get_local_settings()

    def _batch_size(self) -> int:
        try:
            return max(1, min(int(self._settings().get('muse_batch_size') or 1), 5))
        except Exception:
            return 1

    # ── khởi động (LUỒNG CHÍNH, có Selenium) ─────────────────────────────────
    def start(self) -> bool:
        """Vào muse.ai ở TAB CHÍNH của profile, gắn CDP rồi chạy làn ở thread riêng."""
        d = self.w.driver
        try:
            d.get(MUSE_URL)
            self.handle = d.current_window_handle
        except Exception as e:
            self._log('error', f'Không mở được muse.ai: {e}')
            return False
        from .chrome_utils import _chrome_debug_port
        port = debug_port_of(d, _chrome_debug_port(self.profile_id))
        self.tab = CdpTab(port, self.handle)
        try:
            self.tab.connect()
            self.tab.send('Emulation.setFocusEmulationEnabled', {'enabled': True}, timeout=10)
        except Exception as e:
            self._log('error', f'Không gắn được CDP vào tab Muse (port {port}): {e}')
            return False
        self._thread = threading.Thread(target=self._loop, daemon=True,
                                        name=f'muse-{self.profile_id}')
        self._thread.start()
        # Heartbeat giữ ấm TÁCH RIÊNG vòng chính: gửi task/chờ kết quả/tải file có thể chặn >30s,
        # khi đó máy bị coi offline → reaper thu hồi NGAY task đang tạo và giao cho tài khoản khác
        # (chạy trùng, có task ra 3 video). Luồng này heartbeat đều mỗi POLL_INTERVAL bất kể.
        self._ka_thread = threading.Thread(target=self._keepalive_loop, daemon=True,
                                           name=f'muse-ka-{self.profile_id}')
        self._ka_thread.start()
        self._log('ok', f'Tab Muse sẵn sàng — nhận task ẢNH + VIDEO ({self.machine_code})')
        return True

    def _keepalive_loop(self):
        # Gửi keepalive đều mỗi 5s (ngưỡng offline của backend là 30s) và KHÔNG gọi pm.get() ở mỗi nhịp
        # (tránh nghẽn HTTP khi chạy 5-10 profile song song → rớt ngưỡng 30s gây chạy trùng task).
        step = max(2, min(int(POLL_INTERVAL), 5))
        while not self._halt.wait(step):
            try:
                running = (getattr(self, 'inflight', 0) or 0) + len(self._late) + self._active_uploads()
                self._heartbeat(running=running, keepalive_only=True)
            except Exception:
                pass

    def stop(self):
        self._halt.set()
        self._wait_uploads(timeout=30.0)
        try:
            if self.tab:
                self.tab.close()
        except Exception:
            pass
        if self._dl_dir is not None:
            try:
                shutil.rmtree(self._dl_dir, ignore_errors=True)
            except Exception:
                pass
            self._dl_dir = None

    # ── heartbeat riêng ──────────────────────────────────────────────────────
    def _cached_profile(self, refresh: bool = False) -> dict:
        now = time.time()
        if refresh or not self._display_name or (now - self._display_name_at) > 120:
            prof = pm.get(self.profile_id) or self.w.profile or {}
            nm = (prof.get('display_name') or '').strip() or prof.get('profile_name', '')
            if nm:
                self._display_name = nm
            self._display_name_at = now
            return prof
        return self.w.profile or {}

    def _heartbeat(self, running: int = 0, keepalive_only: bool = False) -> list:
        try:
            profile = self._cached_profile(refresh=not keepalive_only)
            name = (profile.get('display_name') or '').strip() or profile.get('profile_name', '') or self._display_name
            body = {'machineCode': self.machine_code, 'runningCount': running, 'waitingCount': 0,
                    'taskMode': 'all', 'displayName': f'[MUSE] {name}',
                    'machineType': 'selenium_profile', 'maxConcurrent': self._batch_size()}
            outside = not keepalive_only and not in_run_hours(profile)
            if keepalive_only or outside:
                body['keepaliveOnly'] = True
            r = self.w._req('POST', f'{FLOW_SERVER}/api/media/heartbeat', quiet=True, body=body) or {}
            if keepalive_only or outside:
                return []
            tasks = r.get('tasks') or ([r['task']] if r.get('task') else [])
            if tasks:
                self._log('info', f'← Heartbeat: nhận {len(tasks)} task '
                                  f'({", ".join("#%s" % t["id"] for t in tasks)})')
            return tasks
        except Exception as e:
            self._log('warn', f'Heartbeat lỗi: {e}')
            return []

    # ── nhật ký task đã gửi (sống qua restart) để nhận lại kết quả sót ─────────
    def _sent_path(self) -> Path:
        return Path(__file__).resolve().parent.parent / 'data' / f'muse_sent_{self.profile_id}.json'

    def _sent_load(self) -> dict:
        try:
            d = json.loads(self._sent_path().read_text(encoding='utf-8'))
            cut = time.time() - 3 * 86400
            return {k: v for k, v in d.items() if v.get('ts', 0) > cut}
        except Exception:
            return {}

    def _sent_save(self, d: dict):
        try:
            pth = self._sent_path()
            pth.parent.mkdir(parents=True, exist_ok=True)
            keep = dict(sorted(d.items(), key=lambda kv: kv[1].get('ts', 0))[-300:])
            pth.write_text(json.dumps(keep, ensure_ascii=False), encoding='utf-8')
        except Exception:
            pass

    def _sent_add(self, task: dict):
        d = self._sent_load()
        d[str(task['id'])] = {'id': task['id'], 'mode': task.get('mode'), 'ts': time.time(),
                              'prompt_text': (task.get('prompt_text') or task.get('title') or '')[:160]}
        self._sent_save(d)

    def _sent_drop(self, tid):
        d = self._sent_load()
        if d.pop(str(tid), None) is not None:
            self._sent_save(d)

    def _recover_existing(self):
        """Vào lại chat: media nào Muse ĐÃ tạo (nhãn khớp mã task đã gửi) mà chưa upload về
        thì tải + cập nhật task (kể cả task đã bị báo lỗi timeout)."""
        stubs = list(self._sent_load().values())
        if not stubs:
            return
        media = [m for m in self._media() if m['src'] not in self._seen]
        got = assign_media(stubs, media, order_fallback=False) if media else {}
        rest = [t for t in stubs if t['id'] not in got]
        used = {id(m) for m in got.values()}
        wrong = self._reject_wrong_kind(rest, [m for m in media if id(m) not in used])
        rest = [t for t in rest if t['id'] not in wrong]
        for tid, reply in (self._refusals([t['id'] for t in rest]) if rest else {}).items():
            self._reject(next(t for t in rest if t['id'] == tid), reply)
        if not got:
            return
        self._log('info', f'♻ Phát hiện {len(got)} kết quả đã tạo mà chưa cập nhật — nhận lại…')
        for tid, m in got.items():
            task = next(t for t in stubs if t['id'] == tid)
            try:
                self._finish(task, m)
                self._seen.add(m['src'])
                self._sent_drop(tid)
            except Exception as e:
                self._log('error', f'✘ Nhận lại task #{tid} lỗi: {e}')

    def _refusals(self, ids) -> dict:
        try:
            text = self.tab.evaluate(_CHAT_TEXT_JS, timeout=30, await_promise=False) or ''
        except Exception:
            return {}
        out = find_refusals(text, list(ids))
        # Tin trả lời chứa từ khóa dừng (vd "Bạn đã đạt đến giới hạn sử dụng") không mang câu từ chối
        # nên find_refusals bỏ qua → chỉ được xét khi task hết giờ chờ. Bắt ngay tại đây.
        rest = [i for i in ids if i not in out]
        if rest and self._stop_keywords():
            for tid, reply in find_replies(text, rest).items():
                if self._stop_keyword_hit(reply):
                    out[tid] = reply
        return out

    @staticmethod
    def _norm(text: str) -> str:
        return unicodedata.normalize('NFC', text or '').lower()

    def _stop_keywords(self) -> list:
        try:
            raw = get_local_settings().get('muse_stop_keywords') or []
        except Exception:
            return []
        return [k for k in (self._norm(str(x)).strip() for x in raw) if k]

    # Cảnh báo sắp hết ("Bạn đã dùng được 91% giới hạn sử dụng…") KHÔNG phải hết lượt — bỏ câu đó trước
    # khi dò từ khóa dừng, kẻo tắt profile sớm khi vẫn còn lượt.
    _USAGE_WARN_RE = re.compile(r'[^.!?\n]*(?:đã\s+dùng\s+(?:được\s+)?|đã\s+sử\s+dụng\s+|used\s+)\d+\s*%[^.!?\n]*[.!?]?',
                                re.I)

    def _stop_keyword_hit(self, text: str):
        low = self._USAGE_WARN_RE.sub(' ', self._norm(text))
        return next((k for k in self._stop_keywords() if k in low), None)

    def _check_page_notice(self) -> bool:
        """Thông báo ngoài khung chat (banner giới hạn sử dụng, toast lỗi…) chứa từ khóa dừng → tắt
        profile. Trả True nếu đã kích hoạt dừng."""
        if getattr(self, '_stop_triggered', False):
            return True
        try:
            text = self.tab.evaluate(_PAGE_NOTICE_JS, timeout=20, await_promise=False) or ''
            # Tin Muse cuối khung chat (sau tin người dùng cuối). Chỉ xét tin XUẤT HIỆN SAU khi làn khởi
            # động: tin hết giới hạn CŨ còn nằm cuối chat (vd vừa tự bật lại sau khi reset lượt) không
            # được làm dừng ngay — nếu vẫn hết lượt thật, Muse sẽ trả tin mới và lúc đó mới dừng.
            tail = self.tab.evaluate(_TAIL_ASSISTANT_JS, timeout=20, await_promise=False) or []
            known = self.__dict__.get('_tail_known')
            if known is None:
                self._tail_known = {m.get('id') for m in tail}
            else:
                fresh = [m.get('text') or '' for m in tail if m.get('id') not in known]
                if fresh:
                    text = (text + '\n' + '\n'.join(fresh)).strip()
        except Exception:
            return False
        m_perm = self._PERM_STOP_RE.search(self._norm(text))
        hit = m_perm.group(0) if m_perm else self._stop_keyword_hit(text)
        if not hit:
            return False
        line = next((ln for ln in text.splitlines() if hit in self._norm(ln)), text)[:300]
        self._log('error', f'⛔ Muse hiện thông báo: "{line.strip()}"')
        self._check_stop_keywords(text)
        return True

    def _replies(self, ids) -> dict:
        try:
            text = self.tab.evaluate(_CHAT_TEXT_JS, timeout=30, await_promise=False) or ''
        except Exception:
            return {}
        return find_replies(text, list(ids))

    _WRONG_KIND_GRACE = 20      # giây chờ media ĐÚNG loại sau khi thấy media sai loại (Muse có thể tạo ảnh rồi mới ra video)

    def _reject_wrong_kind(self, tasks: list, media: list) -> set:
        """Task video mà Muse tạo ẢNH (hoặc ngược lại): media khớp mã task nhưng SAI LOẠI. Sau
        `_WRONG_KIND_GRACE` giây vẫn chưa có media đúng loại → báo lỗi 'tạo sai' + đá về draft. Trả tập id đã xử lý."""
        if not tasks or not media:
            return set()
        seen = self.__dict__.setdefault('_wrong_seen', {})
        done = set()
        now = time.time()
        for tid, m in assign_media(tasks, media, wrong_kind=True).items():
            first = seen.setdefault((tid, m['src']), now)
            if now - first < self._WRONG_KIND_GRACE:
                continue
            task = next(t for t in tasks if t['id'] == tid)
            want = 'video' if is_video_task(task) else 'image'
            made = 'image' if want == 'video' else 'video'
            self._seen.add(m['src'])
            seen.pop((tid, m['src']), None)
            self._reject(task, f'Muse tạo sai loại: đã tạo {made} thay vì {want}', kind='wrong')
            done.add(tid)
        return done

    def _expire(self, tid, task: dict, default_msg: str):
        """Hết hạn mà không có media: có chữ Muse trả lời (không phải ảnh/video) → lưu chữ đó làm lỗi
        (đá về draft); không có gì → báo lỗi hết giờ như cũ."""
        reply = self._replies([tid]).get(tid)
        if reply:
            self._reject(task, reply, kind='text')
        else:
            self._log('error', f'✘ Task #{tid}: {default_msg}')
            self._report_error(tid, default_msg)

    def _reject(self, task: dict, reply: str, kind: str = 'refuse'):
        """Muse từ chối tạo (trả lời chữ): lưu lý do vào lịch sử lỗi của task + ĐÁ VỀ DRAFT."""
        tid = task['id']
        reply = ' '.join((reply or '').split())
        self._check_stop_keywords(reply)
        if kind == 'wrong':
            self._log('error', f'✘ Task #{tid}: {reply} — đá về draft')
        else:
            self._log('error', f'✘ Task #{tid}: Muse từ chối tạo — đá về draft. Muse nói: {reply[:300]}')
        self.error_count += 1
        try:
            pm.bump_task_stat(self.profile_id, 'error')
        except Exception:
            pass
        try:
            from .config import LOGS_DIR
            d = Path(LOGS_DIR) / 'muse_refused'
            d.mkdir(parents=True, exist_ok=True)
            (d / f'task_{tid}.json').write_text(json.dumps(
                {'taskId': tid, 'profile': self.profile_id, 'reply': reply, 'mode': task.get('mode'),
                 'prompt': task.get('prompt_text') or task.get('title') or '',
                 'at': time.strftime('%Y-%m-%d %H:%M:%S')}, ensure_ascii=False, indent=1), encoding='utf-8')
        except Exception:
            pass
        try:
            if kind == 'wrong':
                msg = f'[Muse] {reply}'
            elif 'error creating media' in reply.lower():
                msg = f'[Muse] {reply}'
            elif kind == 'text':
                msg = f'[Muse] Hết giờ chờ, Muse chỉ trả lời bằng chữ (không có ảnh/video): {reply}'
            else:
                msg = f'[Muse] Muse từ chối tạo: {reply}'
            self.w._req('POST', f'{FLOW_SERVER}/api/media/task/error',
                        body={'taskId': tid, 'machineCode': self.machine_code, 'toDraft': True,
                              'errorMessage': msg[:1000]})
        except Exception as e:
            self._log('warn', f'Báo draft về server lỗi: {e}')
        self._sent_drop(tid)

    def _poll_late(self):
        """Task hết giờ chờ trong lô nhưng còn trong `_late`: nhận kết quả nếu Muse tạo xong muộn,
        ghi nhận từ chối, hoặc báo lỗi khi quá hạn ân hạn."""
        if not self._late:
            return
        tasks = [t for t, _ in self._late.values()]
        media = [m for m in self._media() if m['src'] not in self._seen]
        got = assign_media(tasks, media, order_fallback=False) if media else {}
        for tid, m in got.items():
            task = self._late.pop(tid)[0]
            try:
                self._finish(task, m)
                self._seen.add(m['src'])
                self._sent_drop(tid)
            except Exception as e:
                self._log('error', f'✘ Task #{tid}: {e}')
                self._report_error(tid, str(e))
                if not getattr(self, '_stop_triggered', False):
                    self._report_profile_alert('download_failed', f'Task #{tid}: {e}')
        used = {id(m) for m in got.values()}
        for tid in self._reject_wrong_kind([t for t, _ in self._late.values()],
                                           [m for m in media if id(m) not in used]):
            self._late.pop(tid, None)
        rest = {tid: v for tid, v in self._late.items()}
        for tid, reply in self._refusals(list(rest)).items():
            if tid in self._late:
                self._reject(self._late.pop(tid)[0], reply)
        now = time.time()
        for tid, (t, dl) in list(self._late.items()):
            if now >= dl:
                self._late.pop(tid, None)
                self._expire(tid, t, 'Hết thời gian chờ kết quả từ Muse (kể cả chờ nền)')

    def _report_profile_alert(self, alert_type: str, message: str):
        """(2026-12-17) Đẩy cảnh báo lỗi profile (`download_failed` / `region_blocked`) lên backend
        ToolSub để hiện khung thông báo trên cùng giao diện web (Nano Banana Pro / các trang project)."""
        try:
            p = self._cached_profile()
            cname = ''
            try:
                from .client_identity import get_identity
                cname = (get_identity() or {}).get('client_name') or ''
            except Exception:
                pass
            self.w._req('POST', f'{FLOW_SERVER}/api/media/profile_alert', quiet=True, body={
                'profileId': self.profile_id,
                'profileName': p.get('profile_name') or f'profile-{self.profile_id}',
                'displayName': p.get('display_name') or '',
                'machineCode': self.machine_code,
                'clientName': cname,
                'alertType': alert_type,
                'message': str(message)[:1000],
            })
        except Exception:
            pass

    def _stop_profile(self, reason: str, schedule_resume: bool = True, alert_type: str | None = None):
        """Tắt profile (`enabled=0`) và dừng worker; `schedule_resume=True` hẹn tự bật lại sau
        `muse_resume_hours` (dùng cho hết limit theo ngày/tuần; lỗi chặn vùng / proxy hỏng thì False)."""
        if getattr(self, '_stop_triggered', False):
            return
        self._stop_triggered = True
        self._log('error', f'⛔ {reason} → tắt profile (enabled=0) và dừng worker')
        if alert_type:
            self._report_profile_alert(alert_type, reason)
        pid = self.profile_id

        def _do():
            if schedule_resume:
                try:
                    hrs = float(get_local_settings().get('muse_resume_hours') or 0)
                    if hrs > 0:
                        from . import muse_resume
                        muse_resume.schedule(pid, hrs)
                        self._log('info', f'⏳ Tự bật lại profile sau {hrs:g} giờ')
                except Exception as e:
                    self._log('warn', f'Hẹn giờ bật lại lỗi: {e}')
            try:
                pm.update(pid, enabled=0)
            except Exception as e:
                self._log('warn', f'Tắt profile lỗi: {e}')
            try:
                from .dispatcher import _stop_worker
                _stop_worker(pid)
            except Exception as e:
                self._log('warn', f'Dừng worker lỗi: {e}')
        threading.Thread(target=_do, daemon=True).start()

    def _check_stop_keywords(self, text: str):
        """Lỗi trả về chứa từ khóa dừng (`muse_stop_keywords` hoặc chặn vùng tài khoản) → TẮT profile."""
        try:
            if getattr(self, '_stop_triggered', False):
                return
            m_perm = self._PERM_STOP_RE.search(self._norm(text))
            if m_perm:
                self._stop_profile(f'Tài khoản bị chặn vùng/tính năng ("{m_perm.group(0)}")',
                                   schedule_resume=False, alert_type='region_blocked')
                return
            hit = self._stop_keyword_hit(text)
            if not hit:
                return
            self._stop_profile(f'Lỗi chứa từ khóa "{hit}"', schedule_resume=True)
        except Exception:
            pass

    def _report_error(self, task_id, message: str):
        self._check_stop_keywords(message)
        self.error_count += 1
        try:
            pm.bump_task_stat(self.profile_id, 'error')
        except Exception:
            pass
        try:
            self.w._req('POST', f'{FLOW_SERVER}/api/media/task/error',
                        # toDraft: MỌI lỗi của làn Muse đá task về DRAFT (kèm lý do) thay vì tự quay lại
                        # hàng chờ — retry tự động làm Muse tạo lại (tốn quota, chạy trùng); người dùng
                        # xem lý do ở lịch sử lỗi rồi tự bấm chạy lại khi muốn.
                        body={'taskId': task_id, 'machineCode': self.machine_code, 'toDraft': True,
                              'errorMessage': f'[Muse] {message}'[:1000]})
        except Exception:
            pass

    # ── vòng lặp ────────────────────────────────────────────────────────────
    def _loop(self):
        stop = self._halt
        while not self._stopped():
            try:
                if self._apply_pending_cookie():
                    continue
                if self.need_login or time.time() < self._backoff_until:
                    self._heartbeat(keepalive_only=True)
                    if self.need_login and self._ensure_page():
                        self.need_login = False
                    stop.wait(POLL_INTERVAL)
                    continue
                if not self._ensure_page():
                    self._heartbeat(keepalive_only=True)
                    stop.wait(POLL_INTERVAL)
                    continue
                from .state import _muse_rescan_pids
                if self.profile_id in _muse_rescan_pids:
                    try:
                        from .state import _muse_rescan_count
                        self.rescan_recent(int(_muse_rescan_count.get(self.profile_id, 30)))
                    except Exception as e:
                        self._log('error', f'Quét lại task gần nhất lỗi: {e}')
                    finally:
                        _muse_rescan_pids.discard(self.profile_id)
                    self._close_browser = True
                    self._log('info', 'Quét lại xong — tắt profile')
                    break
                if self._recover_due:
                    self._recover_due = False
                    try:
                        self._recover_existing()
                    except Exception as e:
                        self._log('warn', f'Quét kết quả sót lỗi: {e}')
                if self._late:
                    self._poll_late()
                if self._check_page_notice():
                    break
                tasks = self._heartbeat(running=len(self._late))
                if not tasks:
                    stop.wait(POLL_INTERVAL)
                    continue
                t0 = time.time()
                self._run_batch(tasks, bg_upload=True)
                gap = float(self._settings().get('muse_batch_gap_secs') or 0)
                left = gap - (time.time() - t0)
                if left > 0:
                    self._log('info', f'⏳ Nghỉ {left:.0f}s cho đủ khoảng cách giữa 2 lô ({gap:.0f}s)')
                    while left > 0 and not self._stopped():
                        self._heartbeat(running=len(self._late) + self._active_uploads(), keepalive_only=True)
                        step = min(left, POLL_INTERVAL)
                        stop.wait(step)
                        left -= step
            except Exception as e:
                self._log('error', f'Vòng lặp lỗi: {e}')
                stop.wait(POLL_INTERVAL)
        self._wait_uploads(timeout=60.0)
        self._log('info', f'Làn Muse dừng (xong {self.done_count}, lỗi {self.error_count})')

    def _apply_pending_cookie(self) -> bool:
        """Đổi tài khoản bằng cookie (server/muse_cookie.py). Chỉ nạp khi làn RẢNH
        (không task đang tạo/chờ nền — kết quả của tài khoản cũ sẽ không thấy được
        ở tài khoản mới); trong lúc chờ thì không nhận task mới. Trả True nếu vừa xử lý."""
        from . import muse_cookie
        raw = muse_cookie.pending_cookie(self.profile_id)
        if not raw:
            return False
        if self.inflight or self._late or self._active_uploads():
            if self._late:
                self._poll_late()
            self._heartbeat(keepalive_only=True)
            if not getattr(self, '_cookie_wait_logged', False):
                self._cookie_wait_logged = True
                self._log('info', f'🔑 Có cookie tài khoản mới — chờ {len(self._late)} task đang chờ kết quả xong rồi mới đổi')
            self._halt.wait(POLL_INTERVAL)
            return True
        self._cookie_wait_logged = False
        cookies, err = muse_cookie.validate(raw)
        if err:
            self._log('error', f'🔑 Cookie không hợp lệ: {err} — bỏ qua')
            muse_cookie.mark_applied(self.profile_id)
            return False
        try:
            res = muse_cookie.apply(lambda m, p: self.tab.send(m, p, timeout=20), cookies)
        except Exception as e:
            self._log('error', f'🔑 Nạp cookie lỗi: {e} — thử lại sau')
            self._halt.wait(POLL_INTERVAL)
            return True
        muse_cookie.mark_applied(self.profile_id)
        self._log('info', f'🔑 Đã đổi tài khoản bằng cookie: xoá {res["removed"]} cookie cũ, '
                          f'nạp {res["set"]}/{len(cookies)} cookie mới'
                          + (f' (lỗi: {", ".join(res["failed"])})' if res['failed'] else '')
                          + f'; dữ liệu trang đã xoá: {res.get("storage")}')
        self._seen = set()
        self._recover_due = True
        self._onboard_done = False
        self.need_login = False
        self._backoff_until = 0.0
        self._stop_triggered = False
        try:
            self.tab.navigate(MUSE_URL, wait=40)
        except Exception:
            pass
        time.sleep(3)
        st = self._state()
        for _ in range(10):
            if st.get('ready'):
                break
            time.sleep(1.5)
            st = self._state()
        if st.get('ready'):
            self._log('info', '🔑 Cookie mới đăng nhập muse.ai thành công')
        else:
            self._log('warn', '🔑 Nạp cookie xong nhưng muse.ai chưa vào được chat — cookie có thể '
                              'đã hết hạn/bị đăng xuất. Tool sẽ thử đăng nhập bằng email/mật khẩu '
                              'đã lưu của profile (tài khoản CŨ) nếu có.')
        return True

    def _state(self) -> dict:
        return self.tab.evaluate(_STATE_JS, timeout=20, await_promise=False) or {}

    def _ensure_page(self) -> bool:
        """Tab còn sống + đang ở chat Muse đã đăng nhập (có textarea)."""
        try:
            st = self._state()
            url = st.get('url') or ''
            if 'muse.ai' not in url or '/library' in url or '/feed' in url or st.get('error'):
                self.tab.navigate(MUSE_URL, wait=40)
                self._recover_due = True
                time.sleep(2)
                st = self._state()
            if not st.get('ready'):
                for _ in range(10):         # SPA nạp muộn
                    time.sleep(1.5)
                    st = self._state()
                    if st.get('ready'):
                        break
            if not st.get('ready'):
                # Chưa đăng nhập → tự đăng nhập bằng email/mật khẩu/2FA đã lưu (server/muse_login.py).
                from .muse_login import MuseLogin
                ml = MuseLogin(self.tab, self.w.profile, self._log)
                if ml.state() != 'app' and ml.ensure_logged_in():
                    self._onboard_done = False
                    for _ in range(10):
                        time.sleep(1.5)
                        st = self._state()
                        if st.get('ready'):
                            break
            if not st.get('ready'):
                self._log('warn', 'Chưa thấy ô chat Muse — chưa đăng nhập muse.ai trong profile này '
                                  'hoặc trang lỗi; chờ đăng nhập/nạp lại')
                self.need_login = bool(st.get('login')) or True
                return False
            from .muse_login import MuseLogin
            ml = MuseLogin(self.tab, self.w.profile, self._log)
            if not getattr(self, '_onboard_done', False):
                # Màn hình chào lần đầu: popup quảng cáo + câu hỏi đặt tên cho Muse.
                self._onboard_done = True
                ml.dismiss_onboarding()
            else:
                ml.dismiss_popups()          # popup (vd "Connect to shop") có thể hiện muộn
            try:
                self.tab.send('Page.bringToFront', timeout=10)
            except Exception:
                pass
            return True
        except CdpError as e:
            self._log('warn', f'Tab Muse không phản hồi: {e}')
            return False

    # ── một lô ──────────────────────────────────────────────────────────────
    def _media(self) -> list:
        return self.tab.evaluate(_MEDIA_JS, timeout=20, await_promise=False) or []

    def _run_batch(self, tasks: list, bg_upload: bool = False):
        self.inflight = len(tasks)
        try:
            self._run_batch_inner(tasks, bg_upload=bg_upload)
        finally:
            self.inflight = 0

    def _cold_start_wait(self):
        """Lần gửi đầu sau khi profile vừa khởi động: chờ ô chat gõ được (tín hiệu `ready`) rồi chờ thêm
        `muse_first_send_delay_secs` giây cho trang ổn định mới gửi. Chỉ làm 1 lần mỗi lần khởi động."""
        if not getattr(self, '_cold', True):
            return
        self._cold = False
        delay = max(0.0, float(self._settings().get('muse_first_send_delay_secs') or 0))
        if delay <= 0:
            return
        t0 = time.time()
        while not self._stopped() and time.time() - t0 < 60:
            try:
                if self._state().get('ready'):
                    break
            except Exception:
                pass
            time.sleep(1)
        self._log('info', f'⏳ Profile vừa khởi động — chờ thêm {delay:.0f}s cho trang Muse ổn định rồi mới gửi task')
        self.w._stop.wait(delay)

    _RECOVER_RECENT_MEDIA = 10      # số ô media (ảnh + video) mới nhất được soi lại trước mỗi lô

    def _wait_media_loaded(self, timeout: float = 20):
        """KHÔNG tải lại trang (chỉ tải lại khi test thủ công). Cuộn chat xuống cuối rồi chờ các ô media
        đang có nạp xong: số ô ổn định 3 lần đọc liên tiếp và không còn ảnh/poster nào đang tải."""
        end = time.time() + timeout
        last, stable = None, 0
        while time.time() < end and not self._stopped():
            try:
                self.tab.evaluate(_SCROLL_BOTTOM_JS, timeout=10, await_promise=False)
                st = self.tab.evaluate(_MEDIA_LOAD_JS, timeout=10, await_promise=False) or {}
            except Exception:
                st = {}
            n, pending = st.get('n', 0), st.get('pending', 0)
            stable = stable + 1 if (n == last and pending == 0) else 0
            last = n
            if stable >= 3:
                return
            time.sleep(1)

    def _recover_for_batch(self, tasks: list) -> list:
        """Trước khi gửi: quét media Muse ĐÃ CÓ trên trang (vd video tạo xong nhưng trước đây bị báo nhầm
        'sai loại'), ô nào khớp ĐÚNG `TASK_<id>` của task đang nhận thì tải về luôn, không gửi lại Muse.
        Chỉ dùng mã TASK_<id> (mã CUE_xx trùng được giữa các project). Task đã có kết quả sẵn (người dùng
        bấm Render lại để lấy bản MỚI) thì bỏ qua. Trả danh sách task còn phải gửi."""
        def has_result(t):
            rf = t.get('result_files')
            if isinstance(rf, str):
                try:
                    rf = json.loads(rf)
                except Exception:
                    rf = None
            return bool(rf)
        cands = [t for t in tasks if not has_result(t)]
        if not cands:
            return tasks
        try:
            self._wait_media_loaded()
            # Chỉ 10 ô media (ảnh lẫn video) mới nhất trên trang (DOM theo thứ tự thời gian) — không quét cả lịch sử chat.
            media = self._media()[-self._RECOVER_RECENT_MEDIA:]
            media = [m for m in media if m['src'] not in self._seen]
        except Exception as e:
            self._log('warn', f'Quét video Muse có sẵn lỗi: {e}')
            return tasks
        if not media:
            return tasks
        # Bỏ mã đầu prompt (CUE_xx) để assign_media chỉ khớp theo task-<id>.
        strict = [dict(t, prompt_text='', title='') for t in cands]
        found = assign_media(strict, media)
        if not found:
            return tasks
        self._log('info', f'♻ Thấy {len(found)} kết quả Muse đã tạo sẵn cho task trong lô — tải về, không gửi lại')
        done = set()
        for t in cands:
            m = found.get(t['id'])
            if not m:
                continue
            try:
                self._finish(t, m)
                self._seen.add(m['src'])
                done.add(t['id'])
            except Exception as e:
                self._log('warn', f'Task #{t["id"]}: tải kết quả có sẵn lỗi ({e}) — gửi lại Muse')
        return [t for t in tasks if t['id'] not in done]

    def _run_batch_inner(self, tasks: list, bg_upload: bool = False):
        for t in tasks:
            try:
                self.w._req('POST', f'{FLOW_SERVER}/api/media/task/processing',
                            body={'taskId': t['id'], 'machineCode': self.machine_code})
            except Exception:
                pass
        self._cold_start_wait()
        tasks = self._recover_for_batch(tasks)
        if not tasks:
            return
        baseline = {m['src'] for m in self._media()} | self._seen
        sent = []
        task_gap = max(0, float(self._settings().get('muse_task_gap_secs') or 0))
        for i, t in enumerate(tasks):
            if i and task_gap and not self._stopped():
                self._log('info', f'⏳ Chờ {task_gap:.0f}s trước task kế trong lô…')
                self.w._stop.wait(task_gap)
            if self._stopped():
                self._report_error(t['id'], 'Worker dừng trước khi gửi task')
                continue
            try:
                self._send(t)
                self._sent_add(t)
                sent.append(t)
            except Exception as e:
                self._log('error', f'✘ Task #{t["id"]}: gửi vào chat lỗi: {e}')
                self._report_error(t['id'], f'Gửi vào chat Muse lỗi: {e}')
        if not sent:
            return
        s = self._settings()
        timeout = max(int(s.get('muse_image_timeout') or 300) if not any(is_video_task(t) for t in sent)
                      else int(s.get('muse_video_timeout') or 600), 60)
        grace = max(0, int(s.get('muse_late_grace_secs') or 0))
        pending = {t['id']: t for t in sent}
        t_start = time.time()
        last_ka = time.time()
        finished: set = set()
        while pending and not self._stopped() and time.time() - t_start < timeout:
            time.sleep(1)
            new = [m for m in self._media() if m['src'] not in baseline]
            got = assign_media(list(pending.values()), new,
                               order_fallback=not s.get('muse_name_token', 1))
            for tid, m in got.items():
                if tid in pending and (time.time() - t_start > 4):
                    task = pending.pop(tid)
                    # Tải NGAY khi từng video/ảnh vừa xuất hiện (không chờ cả lô xong hết — tránh khoảng
                    # lặng dài và tránh ô video bị đẩy khỏi vùng ảo hoá [role=log] khi tin sau xuất hiện).
                    try:
                        self._finish(task, m, bg_upload=bg_upload)
                        baseline.add(m['src'])
                        self._seen.add(m['src'])
                        if not bg_upload or m.get('kind') != 'video':
                            self._sent_drop(tid)
                        finished.add(tid)
                    except Exception as e:
                        if not self._last_dl_noise_err and grace and self._dl_retries.get(tid, 0) < 1 and not self._stopped():
                            self._dl_retries[tid] = self._dl_retries.get(tid, 0) + 1
                            self._late[tid] = (task, time.time() + min(grace, 180))
                            self._log('warn', f'⏳ Task #{tid}: video đã có nhưng tải lỗi tạm ({e}) — giữ chờ nền để thử tải lại')
                        else:
                            baseline.add(m['src'])
                            self._log('error', f'✘ Task #{tid}: {e}')
                            self._report_error(tid, str(e))
                            if not getattr(self, '_stop_triggered', False):
                                self._report_profile_alert('download_failed', f'Task #{tid}: {e}')
                    if self._stopped():
                        break
            if self._stopped():
                break
            if pending:
                used = {id(m) for m in got.values()}
                for tid in self._reject_wrong_kind(list(pending.values()), [m for m in new if id(m) not in used]):
                    pending.pop(tid, None)
            if pending:
                for tid, reply in self._refusals(list(pending)).items():
                    if tid in pending and tid not in finished:
                        self._reject(pending.pop(tid), reply)
            if time.time() - last_ka >= POLL_INTERVAL:
                self._heartbeat(running=len(pending) + self._active_uploads(), keepalive_only=True)
                last_ka = time.time()
                if pending and self._check_page_notice():
                    # Hết lượt: các task chưa có kết quả trả về draft kèm lý do, rồi dừng.
                    for tid in list(pending):
                        self._report_error(tid, 'Muse báo hết giới hạn sử dụng trước khi tạo xong')
                    pending.clear()
                    break
        for tid, t in pending.items():
            if grace and not self._stopped():
                # KHÔNG báo lỗi ngay: báo lỗi → server giao lại cho tài khoản khác trong khi Muse vẫn
                # đang tạo ⇒ chạy trùng. Giữ task ở trạng thái đang xử lý, chờ nền thêm `grace` giây.
                self._late[tid] = (t, time.time() + grace)
                self._log('warn', f'⏳ Task #{tid}: chưa có kết quả sau {timeout}s — chờ nền thêm {grace}s '
                                  f'(chưa báo lỗi để không bị giao trùng)')
                continue
            self._expire(tid, t, f'Hết {timeout}s chưa có kết quả từ Muse')

    def _dismiss_blockers(self):
        """Dọn nhanh modal Họ/Tên hoặc popup quảng cáo bật muộn trước khi thao tác click/đính file/Save."""
        if not getattr(self.tab, 'port', None):
            return
        try:
            from .muse_login import MuseLogin
            MuseLogin(self.tab, self.w.profile, self._log).dismiss_popups()
        except Exception:
            pass

    # ── gửi 1 task vào chat ───────────────────────────────────────────────────
    def _send(self, task: dict):
        refs = self._download_refs(task)
        try:
            self._dismiss_blockers()
            if refs:
                self._attach(refs)
            text = build_prompt(task, self._settings())
            self._log('info', f'▶ Task #{task["id"]} mode={task.get("mode")} ref={len(refs)} "{text[:90]}"')
            if not self.tab.evaluate(_CLEAR_JS, timeout=15, await_promise=False):
                raise RuntimeError('Không thấy ô chat (textarea)')
            self.tab.send('Input.insertText', {'text': text}, timeout=20)
            time.sleep(0.35)
            for typ in ('keyDown', 'keyUp'):
                self.tab.send('Input.dispatchKeyEvent', {
                    'type': typ, 'key': 'Enter', 'code': 'Enter', 'windowsVirtualKeyCode': 13,
                    'nativeVirtualKeyCode': 13, **({'text': '\r'} if typ == 'keyDown' else {})}, timeout=10)
            time.sleep(1.2)        # cho React nhả ô nhập trước khi gửi tin kế tiếp
        finally:
            for p in refs:
                try:
                    Path(p).unlink()
                except Exception:
                    pass

    def _download_refs(self, task: dict) -> list:
        sm = task.get('source_media') or []
        if isinstance(sm, str):
            try:
                sm = json.loads(sm)
            except Exception:
                sm = []
        out = []
        for i, m in enumerate(sm[:4]):
            u = (m.get('url') if isinstance(m, dict) else str(m or '')).strip()
            if not u:
                continue
            if u.startswith('/'):
                u = f'{FLOW_SERVER}{u}'
            r = req_lib.get(u, timeout=60)
            r.raise_for_status()
            ctype = ((getattr(r, 'headers', None) or {}).get('content-type') or '').lower()
            ext = 'jpg' if 'jpeg' in ctype else 'webp' if 'webp' in ctype else 'png'
            f = Path(tempfile.gettempdir()) / f'muse_ref_{task["id"]}_{i}.{ext}'
            f.write_bytes(r.content)
            out.append(str(f))
        return out

    def _attach(self, paths: list):
        """Đính file qua CDP `DOM.setFileInputFiles` lên `input[type=file]` (input có sẵn trong DOM).
        Thử tối đa 2 lần: lúc profile mới đăng nhập, Muse hay nổ `HatchErrorBoundary` làm remount
        input trong 15-40s đầu (gặp thật ở 3/5 profile mới 2026-12-17) → chờ 3s rồi đính lại."""
        for attempt in range(2):
            if attempt > 0:
                self._log('warn', 'Đính ảnh tham chiếu lần 1 chưa ăn (Muse đang nạp VM?) — thử lại sau 3s')
                time.sleep(3)
                self._dismiss_blockers()
            # Xoá ảnh còn sót từ task trước (Muse giữ file đính cho tới khi gửi/gỡ).
            if self.tab.evaluate(_CLEAR_ATTACH_JS, timeout=10, await_promise=False):
                time.sleep(0.5)
            self.tab.send('DOM.enable', timeout=10)
            doc = self.tab.send('DOM.getDocument', {'depth': 0}, timeout=15)
            node = self.tab.send('DOM.querySelector', {
                'nodeId': doc['root']['nodeId'], 'selector': 'input[type=file]'}, timeout=15)
            if not node.get('nodeId'):
                if attempt == 0:
                    continue
                raise RuntimeError('Không thấy input[type=file] để đính ảnh tham chiếu')
            self.tab.send('DOM.setFileInputFiles', {'nodeId': node['nodeId'], 'files': paths}, timeout=30)
            checks = 20 if attempt == 0 else 24
            for _ in range(checks):
                if self.tab.evaluate(_ATTACHED_JS, timeout=10, await_promise=False):
                    return
                time.sleep(0.5)
        raise RuntimeError('Đính ảnh tham chiếu không thành công (không thấy nút gỡ đính kèm)')

    def _ensure_media_in_dom(self, label: str) -> bool:
        """Khung chat ảo hoá chỉ giữ ~2 ô gần đáy — nếu ô media cần tải đã bị đẩy lên trên thì cuộn
        ngược lên tối đa 6 bước để đưa nó lại vào DOM trước khi bấm Save/Xem to."""
        if not label or not getattr(self.tab, 'port', None):
            return True
        chk = ("(function(l){return Array.from(document.querySelectorAll('[aria-label]'))"
               ".some(function(e){return e.getAttribute('aria-label')===l;});})(%s)" % json.dumps(label))
        try:
            if self.tab.evaluate(chk, timeout=10, await_promise=False):
                return True
            for _ in range(6):
                self.tab.evaluate(_SCROLL_UP_JS, timeout=10, await_promise=False)
                time.sleep(0.5)
                if self.tab.evaluate(chk, timeout=10, await_promise=False):
                    return True
        except Exception:
            pass
        return False

    def _ensure_dl_dir(self) -> Path | None:
        """Bật tải thẳng ra thư mục tạm trên đĩa qua CDP `Browser.setDownloadBehavior` (thay cho đẩy
        15-30MB base64 qua WebSocket CDP). Trả Path nếu bật được, None để fallback sang đọc blob."""
        if not getattr(self.tab, 'port', None):
            return None
        if self._dl_disk_ok is False:
            return None
        if self._dl_dir is None:
            self._dl_dir = Path(tempfile.mkdtemp(prefix=f'muse_dl_{self.profile_id}_'))
        if self._dl_disk_ok is True:
            return self._dl_dir
        for method, params in (
            ('Browser.setDownloadBehavior', {'behavior': 'allow', 'downloadPath': str(self._dl_dir)}),
            ('Page.setDownloadBehavior', {'behavior': 'allow', 'downloadPath': str(self._dl_dir)}),
        ):
            try:
                self.tab.send(method, params, timeout=10)
                self._dl_disk_ok = True
                return self._dl_dir
            except Exception:
                continue
        self._dl_disk_ok = False
        return None

    # ── nhận kết quả ──────────────────────────────────────────────────────────
    def _cdp_click(self, x: float, y: float):
        for t in ('mouseMoved', 'mousePressed', 'mouseReleased'):
            self.tab.send('Input.dispatchMouseEvent', {
                'type': t, 'x': x, 'y': y, 'button': 'none' if t == 'mouseMoved' else 'left',
                'buttons': 1 if t == 'mousePressed' else 0, 'clickCount': 1}, timeout=10)

    def _escape(self):
        for t in ('keyDown', 'keyUp'):
            try:
                self.tab.send('Input.dispatchKeyEvent', {'type': t, 'key': 'Escape', 'code': 'Escape',
                                                         'windowsVirtualKeyCode': 27}, timeout=10)
            except Exception:
                pass

    def _download_video(self, media: dict, timeout: float = 90):
        """Lấy video qua menu của tin nhắn Muse: "More options" › "Save/Download".
        - Ưu tiên chế độ ghi thẳng xuống đĩa qua CDP `setDownloadBehavior` → trả `{'bytes', 'type', 'size'}`
          (< 50ms, không đẩy 15-30MB base64 qua WebSocket CDP).
        - Dự phòng chế độ bắt blob (`window.__museDlBlock = true`) → trả blob URL (`str`).
        - Bắt lỗi console `Failed to download video` / `over Noise` để fail-fast ngay lập tức thay vì chờ
          đủ 90s vô ích (đặt `self._last_dl_noise_err = True`). Trả '' nếu không lấy được."""
        self._last_dl_noise_err = False
        sel = json.dumps(media.get('label') or '')
        msg = ("var l=%s;var b=Array.from(document.querySelectorAll('[aria-label]'))"
               ".find(function(e){return e.getAttribute('aria-label')===l;}); if(!b) return null;"
               "var log=b.closest('[role=log]'); var msg=b;"
               "while(log&&msg.parentElement&&msg.parentElement!==log) msg=msg.parentElement;" % sel)
        dl_dir = self._ensure_dl_dir()
        disk_mode = dl_dir is not None
        if disk_mode:
            for f in list(dl_dir.iterdir()):
                try:
                    f.unlink()
                except Exception:
                    pass
        try:
            self.tab.evaluate(_DL_HOOK_JS, timeout=10, await_promise=False)
            self.tab.evaluate('window.__museDlBlock = ' + ('false' if disk_mode else 'true'),
                              timeout=10, await_promise=False)
            btn_js = ("(function(){" + msg + "var m=Array.from(msg.querySelectorAll("
                "'button[data-pel-click=\"chat_message_overflow_open\"],button[aria-label=\"More options\"],"
                "button[aria-label=\"Tùy chọn khác\"],button[aria-label=\"Thêm tùy chọn\"],"
                "button[aria-label=\"Lựa chọn khác\"],button[aria-haspopup=\"menu\"]')).find(function(e){"
                "var r=e.getBoundingClientRect();return r.width>0&&r.height>0;});"
                "if(!m) return null; %s var q=m.getBoundingClientRect();"
                "return [q.x+q.width/2, q.y+q.height/2, q.top>=0 && q.bottom<=window.innerHeight];})()")
            # Mục tải: data-pel-click="media_download" (chữ hiện "Save"/"Download"/"Lưu"/"Tải xuống").
            item_js = ("(function(){var x=document.querySelector('[role=menuitem][data-pel-click=\"media_download\"]')"
                       "||Array.from(document.querySelectorAll('[role=menuitem]')).find(function(e){"
                       "return /^\\s*(download|save|tải xuống|tải về|lưu)\\s*$/i.test((e.innerText||'').normalize('NFC'));});"
                       "if(!x) return null; var q=x.getBoundingClientRect(); return [q.x+q.width/2, q.y+q.height/2];})()")
            item = None
            for attempt in range(3):
                # Nút đã nằm gọn trong màn hình thì không cần cuộn + chờ 0.8s (tiết kiệm ~0.7s/video).
                st0 = self.tab.evaluate(btn_js % "", timeout=10, await_promise=False)
                if not st0:
                    self._log('warn', 'Tải video: không thấy nút "More options" của tin nhắn chứa video')
                    return ''
                if st0[2] and attempt == 0:
                    pos = st0[:2]
                    time.sleep(0.12)
                else:
                    if not self.tab.evaluate(btn_js % "m.scrollIntoView({block:'center'});", timeout=10,
                                             await_promise=False):
                        return ''
                    time.sleep(0.35)
                    st1 = self.tab.evaluate(btn_js % "", timeout=10, await_promise=False)
                    if not st1:
                        continue
                    pos = st1[:2]
                self._cdp_click(*pos)
                for _ in range(15):
                    time.sleep(0.12)
                    item = self.tab.evaluate(item_js, timeout=10, await_promise=False)
                    if item:
                        break
                if item:
                    break
                self._escape()
                self._dismiss_blockers()
            if not item:
                names = self.tab.evaluate("Array.from(document.querySelectorAll('[role=menuitem]'))"
                                          ".map(function(e){return (e.innerText||'').trim();})",
                                          timeout=10, await_promise=False)
                self._log('warn', f'Tải video: menu không có mục Download (thấy: {names})')
                self._escape()
                return ''
            # Xoá các blob/lỗi ghi được trước lúc bấm — chỉ giữ dữ liệu tạo sau cú bấm.
            self.tab.evaluate('window.__museDl = []; window.__museDlErr = []', timeout=10, await_promise=False)
            self._cdp_click(*item)
            end = time.time() + timeout
            fname = (media.get('label') or '').rsplit(' ', 1)[-1].strip().lower()
            avatar_js = ("Array.from(document.querySelectorAll('video[data-hatch-avatar-layer]'))"
                         ".map(function(v){return v.currentSrc||v.src||'';})")
            blob_seen_at = None
            last_disk_size = {}
            while time.time() < end and not self._stopped():
                # 1. Fail-fast ngay nếu Muse báo lỗi tải Noise/video (đỡ chờ thừa 30-95s!)
                errs = self.tab.evaluate('window.__museDlErr || []', timeout=10, await_promise=False) or []
                if errs:
                    msg_err = str(errs[-1])
                    self._last_dl_noise_err = ('noise' in msg_err.lower() or 'failed to download video' in msg_err.lower())
                    self._log('warn', f'Tải video: Muse báo lỗi sớm ({msg_err[:180]}) — dừng chờ ngay')
                    return ''
                # 2. Chế độ đĩa (nhanh nhất): đọc file MP4 Chrome vừa ghi xong trong dl_dir
                if disk_mode:
                    cands = [p for p in dl_dir.iterdir()
                             if p.is_file() and not p.name.endswith(('.crdownload', '.tmp', '.part'))]
                    pick = next((p for p in cands if fname and p.name.lower() == fname), None) \
                        or next((p for p in cands if p.suffix.lower() == '.mp4'), None)
                    if pick is not None:
                        try:
                            sz = pick.stat().st_size
                            if sz >= _MIN_VIDEO_BYTES and last_disk_size.get(pick.name) == sz:
                                raw = pick.read_bytes()
                                try:
                                    pick.unlink()
                                except Exception:
                                    pass
                                return {'bytes': raw, 'type': 'video/mp4', 'size': len(raw)}
                            last_disk_size[pick.name] = sz
                        except OSError:
                            pass
                else:
                    # 3. Chế độ blob dự phòng
                    got = self.tab.evaluate('window.__museDl', timeout=10, await_promise=False) or []
                    anchors = [g for g in got if g.get('type') == 'anchor' and g.get('u')]
                    anc = next((g for g in anchors if fname and (g.get('name') or '').lower() == fname), None) \
                        or next((g for g in anchors if (g.get('name') or '').lower().endswith('.mp4')), None)
                    if anc:
                        return anc['u']
                    avatars = set(self.tab.evaluate(avatar_js, timeout=10, await_promise=False) or [])
                    vids = [g for g in got if (g.get('type') or '').startswith('video/') and g.get('u') not in avatars]
                    if vids:
                        blob_seen_at = blob_seen_at or time.time()
                        if time.time() - blob_seen_at >= 2.0:
                            return max(vids, key=lambda g: g.get('size') or 0)['u']
                time.sleep(0.15)
            self._log('warn', f'Tải video: đã bấm Download nhưng {timeout:.0f}s không thấy Muse tạo file')
            return ''
        except Exception as e:
            self._log('warn', f'Tải video qua menu Download lỗi: {e}')
            return ''
        finally:
            try:
                self.tab.evaluate('window.__museDlBlock = false', timeout=10, await_promise=False)
            except Exception:
                pass

    def _viewer_video(self, media: dict, timeout: float = 25) -> dict | None:
        """Bấm vào ô video để Muse mở màn xem to (dialog có tên file + thẻ <video> blob thật), đọc file ngay
        khi dialog còn mở (đóng thì blob có thể bị thu hồi) rồi Escape. Trả kết quả `_FETCH_JS`
        ({type,size,b64}) hoặc None. Dùng khi nút Save hỏng."""
        label = media.get('label') or ''
        fname = label.rsplit(' ', 1)[-1].strip()
        find = ("var l=%s;var b=Array.from(document.querySelectorAll('[aria-label]'))"
                ".find(function(e){return e.getAttribute('aria-label')===l;});" % json.dumps(label))
        try:
            if not self.tab.evaluate("(function(){" + find + "if(!b) return false;"
                                     "b.scrollIntoView({block:'center'}); return true;})()",
                                     timeout=10, await_promise=False):
                self._log('warn', 'Xem to: không thấy ô video trên trang')
                return None
            time.sleep(0.8)
            pos = self.tab.evaluate("(function(){" + find + "if(!b) return null; var r=b.getBoundingClientRect();"
                                    "return [r.left+r.width/2, r.top+r.height/2];})()",
                                    timeout=10, await_promise=False)
            if not pos:
                return None
            self._cdp_click(*pos)
            # Video của màn xem to: ưu tiên nằm trong dialog có tên file, rồi tới video trong chính ô vừa bấm.
            pick = ("(function(){var f=%s;" % json.dumps(fname.lower()) + find +
                    "function ok(v){return v&&!v.hasAttribute('data-hatch-avatar-layer')&&v.readyState>=1"
                    "&&/^blob:/.test(v.currentSrc||v.src||'');}"
                    "var ds=Array.from(document.querySelectorAll('[role=dialog]')).filter(function(d){"
                    "return f&&(d.innerText||'').toLowerCase().indexOf(f)!==-1;});"
                    "for(var i=0;i<ds.length;i++){var v=Array.from(ds[i].querySelectorAll('video')).find(ok);"
                    "if(v) return v.currentSrc||v.src;}"
                    "if(b){var w=Array.from(b.querySelectorAll('video')).find(ok); if(w) return w.currentSrc||w.src;}"
                    "if(ds.length){var a=Array.from(document.querySelectorAll('video')).filter(ok);"
                    "if(a.length===1) return a[0].currentSrc||a[0].src;}"
                    "return '';})()")
            end = time.time() + timeout
            src = ''
            while time.time() < end and not self._stopped():
                src = self.tab.evaluate(pick, timeout=10, await_promise=False) or ''
                if src:
                    break
                time.sleep(1)
            if not src:
                self._log('warn', 'Xem to: không thấy thẻ video trong màn xem to')
                return None
            r = self.tab.evaluate(_FETCH_JS % json.dumps(src), timeout=240) or {}
            if r.get('error') or not r.get('b64') or not (r.get('type') or '').startswith('video/'):
                self._log('warn', f'Xem to: đọc video lỗi ({r.get("error") or r.get("type")})')
                return None
            self._log('info', f'Lấy video qua màn xem to ({(r.get("size") or 0) // 1024}KB)')
            return r
        except Exception as e:
            self._log('warn', f'Xem to lỗi: {e}')
            return None
        finally:
            try:
                self._escape()
            except Exception:
                pass

    def _mount_video(self, media: dict, timeout: float = 25) -> str:
        """Muse chỉ tạo thẻ <video> khi chuột THẬT rê vào ô video (sự kiện JS giả không đủ — đã thử).
        Cuộn ô vào giữa màn hình, CHỜ poster của ô nạp xong (ô video nạp chậm, rê chuột lúc chưa xong thì
        Muse không tạo video), rồi rê chuột bằng CDP `Input.dispatchMouseEvent`, chờ thẻ video có src."""
        sel = json.dumps(media.get('label') or '')
        find = ("(function(){var l=%s;var b=Array.from(document.querySelectorAll('[aria-label]'))"
                ".find(function(e){return e.getAttribute('aria-label')===l;});" % sel)
        loaded = find + ("if(!b) return false; b.scrollIntoView({block:'center'}); var i=b.querySelector('img');"
                         "return !!(b.querySelector('video') || (i && i.complete && i.naturalWidth));})()")
        t_load = time.time() + 15
        while time.time() < t_load and not self.tab.evaluate(loaded, timeout=10, await_promise=False):
            time.sleep(0.5)
        rect = self.tab.evaluate(find + "if(!b) return null; b.scrollIntoView({block:'center'});"
                                 "var r=b.getBoundingClientRect(); return [r.left+r.width/2, r.top+r.height/2];})()",
                                 timeout=10, await_promise=False)
        if not rect:
            return ''
        time.sleep(0.4)
        pos = find + "if(!b) return null; var r=b.getBoundingClientRect(); return [r.left+r.width/2, r.top+r.height/2];})()"
        read = find + "if(!b) return ''; var v=b.querySelector('video'); return v ? (v.currentSrc||v.src||'') : '';})()"
        end = time.time() + timeout
        while time.time() < end:
            # Đo lại vị trí mỗi vòng (ô khác nạp xong làm layout xê dịch); đưa chuột RA ngoài rồi VÀO lại
            # để chắc chắn phát sinh sự kiện "đi vào" mới.
            rect = self.tab.evaluate(pos, timeout=10, await_promise=False) or rect
            self.tab.send('Input.dispatchMouseEvent', {
                'type': 'mouseMoved', 'x': 2, 'y': 2, 'button': 'none'}, timeout=10)
            time.sleep(0.2)
            for dx in (0, 6):
                self.tab.send('Input.dispatchMouseEvent', {
                    'type': 'mouseMoved', 'x': rect[0] + dx, 'y': rect[1], 'button': 'none'}, timeout=10)
            for _ in range(4):
                src = self.tab.evaluate(read, timeout=10, await_promise=False) or ''
                if src:
                    return src
                time.sleep(0.5)
        return ''

    def rescan_recent(self, count: int = 30):
        """(2026-12-16) Quét lại `count` task gần nhất trong khung chat Muse: cuộn từ cuối lên, mỗi ô media
        gán theo TASK_<id> của tin prompt ngay trước nó; task nào server CHƯA có kết quả thì tải về. Khung chat
        ảo hoá (chỉ render phần đang nhìn thấy) nên phải cuộn từng đoạn và xử lý ô nào đang hiện."""
        self._log('info', f'🔁 Quét lại {count} task gần nhất trên Muse…')
        self._wait_media_loaded()
        seen: dict = {}            # tid → kết quả ('có sẵn' | 'tải xong' | 'lỗi …')
        got = 0
        same = 0
        while not self._stopped() and len(seen) < count:
            for m in (self._media() or []):
                if len(seen) >= count:
                    break
                ids = re.findall(r'TASK_(\d+)', m.get('ctx') or '') or \
                    re.findall(r'(?<![a-z0-9])task-(\d+)(?![a-z0-9])', (m.get('label') or '').lower())
                if len(set(ids)) != 1 or ids[0] in seen:
                    continue
                tid = ids[0]
                try:
                    r = req_lib.get(f'{FLOW_SERVER}/api/media/task/{tid}/status', timeout=15).json()
                except Exception as e:
                    seen[tid] = f'lỗi đọc trạng thái: {e}'
                    continue
                if not r.get('success', True) or r.get('status') is None:
                    seen[tid] = 'không có trên server'
                    continue
                if r.get('hasResult'):
                    seen[tid] = 'có sẵn'
                    continue
                pos = self.tab.evaluate(_SCROLL_POS_JS % 'null', timeout=10, await_promise=False)
                task = {'id': int(tid), 'mode': 'textToVideo' if m.get('kind') == 'video' else 'textToImage'}
                try:
                    self._finish(task, m)
                    seen[tid] = 'tải xong'
                    got += 1
                except Exception as e:
                    seen[tid] = f'lỗi: {e}'
                    self._log('warn', f'Quét lại: task #{tid} tải lỗi: {e}')
                if pos is not None:      # _finish cuộn tới ô media — trả lại chỗ đang quét
                    self.tab.evaluate(_SCROLL_POS_JS % pos[0], timeout=10, await_promise=False)
                    time.sleep(0.8)
            before = self.tab.evaluate(_SCROLL_POS_JS % 'null', timeout=10, await_promise=False)
            self.tab.evaluate(_SCROLL_UP_JS, timeout=10, await_promise=False)
            time.sleep(1.2)
            after = self.tab.evaluate(_SCROLL_POS_JS % 'null', timeout=10, await_promise=False)
            same = same + 1 if before == after else 0
            if same >= 3:
                break                     # đã lên tới đầu cuộc trò chuyện
        have = sum(1 for v in seen.values() if v == 'có sẵn')
        bad = {k: v for k, v in seen.items() if v not in ('có sẵn', 'tải xong')}
        self._log('ok', f'🔁 Quét lại xong {len(seen)} task: tải thêm {got}, đã có sẵn {have}'
                  + (f', lỗi/bỏ qua {len(bad)}: ' + '; '.join(f'#{k} {v}' for k, v in list(bad.items())[:10]) if bad else ''))
        dl_bad = {k: v for k, v in bad.items() if str(v).startswith('lỗi:')}
        if dl_bad and not getattr(self, '_stop_triggered', False):
            sample = '; '.join(f'#{k} {v}' for k, v in list(dl_bad.items())[:3])
            self._report_profile_alert('download_failed', f'Quét lại không tải được {len(dl_bad)} task: {sample}')

    def _upload_video_async(self, tid, data: bytes):
        """Upload video ở luồng nền để giải phóng tab Muse nhận/gửi task kế tiếp ngay lập tức."""
        def _run():
            try:
                self.w._upload_video_result(tid, data, source='muse', machine_code=self.machine_code)
                self.done_count += 1
                self._sent_drop(tid)
                try:
                    pm.bump_task_stat(self.profile_id, 'done')
                except Exception:
                    pass
                self._log('ok', f'✔ Task #{tid} xong (video, {len(data) // 1024}KB)')
            except Exception as e:
                self._log('error', f'✘ Task #{tid}: upload video lỗi: {e}')
                self._report_error(tid, f'Upload video lỗi: {e}')
        t = threading.Thread(target=_run, daemon=True, name=f'muse-up-{self.profile_id}-{tid}')
        with self._upload_lock:
            self._uploads.append(t)
        t.start()

    def _finish(self, task: dict, media: dict, bg_upload: bool = False):
        tid = task['id']
        want = 'video' if is_video_task(task) else 'image'
        if media.get('kind') != want:
            raise RuntimeError(f'Muse trả {media.get("kind")} nhưng task cần {want} — không cập nhật')
        self._last_dl_noise_err = False
        self._dismiss_blockers()
        src = media['src']
        if media['kind'] == 'video':
            self._ensure_media_in_dom(media.get('label') or '')
            # Thử lần lượt từng cách; cách nào ra file KHÔNG đạt `_video_check()` thì chuyển cách kế tiếp:
            # thẻ <video> có sẵn → nút Save → màn xem to (2026-12-17) → rê chuột.
            r, fails = None, []
            for name in ('video', 'save', 'viewer', 'hover'):
                if self._stopped():
                    break
                got, blob = None, ''
                try:
                    if name == 'viewer':
                        got = self._viewer_video(media)
                    elif name == 'save':
                        dl = self._download_video(media)
                        if isinstance(dl, dict):
                            got = dl
                        elif dl:
                            blob = dl
                            got = self.tab.evaluate(_FETCH_JS % json.dumps(blob), timeout=240) or {}
                    else:
                        blob = media.get('video') if name == 'video' else self._mount_video(media)
                        if blob:
                            got = self.tab.evaluate(_FETCH_JS % json.dumps(blob), timeout=240) or {}
                finally:
                    if name == 'save' and blob:
                        try:    # blob do tool giữ lại (không cho Muse thu hồi) — đọc xong thì thu hồi
                            self.tab.evaluate('(window.__museRevoke||URL.revokeObjectURL).call(URL, %s)'
                                              % json.dumps(blob), timeout=10, await_promise=False)
                        except Exception:
                            pass
                if got is None:
                    fails.append(f'{name}: {"lỗi kênh Noise" if (name == "save" and self._last_dl_noise_err) else "không ra file"}')
                    if name == 'save' and self._last_dl_noise_err:
                        # Kênh Noise bị timeout cứng 60s (proxy quá chậm) — viewer/hover cũng dùng Noise nên
                        # bỏ qua luôn để không đốt thêm ~70s vô ích.
                        self._noise_fail_streak += 1
                        if self._noise_fail_streak >= self._NOISE_FAIL_STOP_STREAK:
                            self._stop_profile(
                                f'Proxy quá chậm / lỗi tải video qua Noise {self._noise_fail_streak} lần liên tiếp — '
                                f'đổi proxy nhanh hơn (≥200 KB/s) rồi dùng "Quét lại 30 task" để lấy lại video đã tạo',
                                schedule_resume=False, alert_type='download_failed')
                        break
                    continue
                bad = _video_check(got)
                if bad:
                    fails.append(f'{name}: {bad}')
                    self._log('warn', f'Task #{tid}: lấy video bằng "{name}" không đạt ({bad}) — thử cách khác')
                    continue
                if name != 'video':
                    mode_tag = 'save-disk' if (name == 'save' and got.get('bytes') is not None) else name
                    self._log('info', f'Task #{tid}: lấy video bằng "{mode_tag}"')
                r = got
                self._noise_fail_streak = 0
                break
            if r is None:
                raise RuntimeError('Không lấy được file video từ Muse — ' + '; '.join(fails))
        else:
            r = self.tab.evaluate(_FETCH_JS % json.dumps(src), timeout=240) or {}
            if r.get('error') or not r.get('b64'):
                raise RuntimeError(f'Tải kết quả lỗi: {r.get("error") or "rỗng"}')
        mime = (r.get('type') or '').lower()
        if mime and not mime.startswith(want + '/') and not mime.startswith('application/octet'):
            raise RuntimeError(f'File tải về là {mime} nhưng task cần {want} — không cập nhật')
        data = r['bytes'] if r.get('bytes') is not None else base64.b64decode(r['b64'])
        if media['kind'] == 'video':
            if bg_upload:
                self._upload_video_async(tid, data)
                return
            self.w._upload_video_result(tid, data, source='muse', machine_code=self.machine_code)
        else:
            ext = 'webp' if 'webp' in (r.get('type') or '') else 'jpg' if 'jpeg' in (r.get('type') or '') else 'png'
            url = f'{FLOW_SERVER}/api/media/task/{tid}/upload_result'
            resp = req_lib.post(url, files=[('files', (f'task{tid}_muse.{ext}', data, r.get('type') or 'image/png'))],
                                data={'source': 'muse', 'machineCode': self.machine_code}, timeout=120)
            resp.raise_for_status()
        self.done_count += 1
        try:
            pm.bump_task_stat(self.profile_id, 'done')
        except Exception:
            pass
        self._log('ok', f'✔ Task #{tid} xong ({media["kind"]}, {len(data) // 1024}KB)')
