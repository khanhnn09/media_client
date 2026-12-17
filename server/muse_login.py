"""Tự đăng nhập muse.ai (tài khoản Meta) + dọn màn hình chào cho profile Muse MỚI.

Luồng chạy THEO TRẠNG THÁI: mỗi vòng đọc trang đang hiện gì rồi làm đúng bước đó, nên
profile ĐÃ đăng nhập sẵn thì vòng đầu thấy giao diện chat và thoát ngay (không gõ gì).

  email     → ô "Mobile number or email"  → gõ email, bấm Continue
  email_code→ "Enter your code to log in" → bấm "Use password instead" (không đọc được mail)
  password  → ô Password                  → gõ mật khẩu đã lưu, bấm Next
  method    → "Confirm your Meta Account" → chọn Authenticator App, bấm Next
  totp      → "Confirmation code"         → gõ mã sinh từ khoá 2FA đã lưu, bấm Next
  app       → đã vào giao diện Muse       → xong

Sau khi vào được: tắt popup quảng cáo extension/app và trả lời câu Muse hỏi tên (chọn "Muse").
Selector ưu tiên `autocomplete`/`data-pel-click`/`type` (không đổi theo ngôn ngữ giao diện);
chữ trên nút chỉ dùng khi không có gì khác, kèm cả bản tiếng Việt.
"""
from __future__ import annotations

import json
import random
import time

_STATE_JS = r"""(function(){
  function vis(e){ if(!e) return false; var r=e.getBoundingClientRect(); return r.width>0 && r.height>0; }
  var txt = ((document.body && document.body.innerText) || '').normalize('NFC');
  var inputs = Array.from(document.querySelectorAll('input')).filter(vis);
  var btns = Array.from(document.querySelectorAll('button,[role=button]')).filter(vis);
  function hasBtn(re){ return btns.some(function(b){ return re.test((b.innerText||'').trim().normalize('NFC')); }); }
  if (document.querySelector('textarea') || document.querySelector('[data-pel-click="system_nav_item_click"]'))
    return 'app';
  if (inputs.some(function(i){ return i.type === 'password'; })) return 'password';
  var otp = inputs.find(function(i){ return (i.autocomplete||'').indexOf('one-time-code') >= 0; });
  if (otp) return hasBtn(/use password instead|dùng mật khẩu/i) ? 'email_code' : 'totp';
  if (inputs.some(function(i){ return i.type === 'radio'; }) &&
      /authenticat|xác thực|recovery code|mã khôi phục/i.test(txt)) return 'method';
  if (inputs.some(function(i){ return (i.autocomplete||'').indexOf('username') >= 0; })) return 'email';
  return 'unknown';
})()"""

# Toạ độ tâm phần tử theo selector / theo chữ trên nút (chỉ phần tử đang hiện).
_RECT_SEL_JS = r"""(function(sel){
  var e = Array.from(document.querySelectorAll(sel)).find(function(x){ var r=x.getBoundingClientRect(); return r.width>0&&r.height>0; });
  if (!e) return null; e.scrollIntoView({block:'center'}); var r=e.getBoundingClientRect();
  return [r.x+r.width/2, r.y+r.height/2];
})(%s)"""

_RECT_BTN_JS = r"""(function(src){
  var re = new RegExp(src, 'i');
  var e = Array.from(document.querySelectorAll('button,[role=button]')).find(function(b){
    var r=b.getBoundingClientRect(); return r.width>0 && r.height>0 && re.test((b.innerText||'').trim().normalize('NFC')); });
  if (!e) return null; var r=e.getBoundingClientRect(); return [r.x+r.width/2, r.y+r.height/2];
})(%s)"""

_RECT_AUTH_RADIO_JS = r"""(function(){
  var rs = Array.from(document.querySelectorAll('input[type=radio]'));
  var r = rs.find(function(x){ var l=(x.closest('label')||x.parentElement.parentElement||x).innerText||'';
                               return /authenticat|xác thực/i.test(l); });
  if (!r) return null; if (r.checked) return 'checked';
  var el = r.closest('label') || r; var b = el.getBoundingClientRect();
  return [b.x+Math.min(20,b.width/2), b.y+b.height/2];
})()"""

# Nút gợi ý tên của Muse ("What would you like to call me?") — nút không aria-label nằm trong
# tin của trợ lý, chữ là 1 từ. Đã trả lời thì Muse khoá (disabled) các nút → bỏ qua. Ưu tiên "Muse" (tên tool đang giả định khi đọc chat).
_NAME_PICK_JS = r"""(function(){
  var log = document.querySelector('[role=log]'); if (!log) return null;
  var txt = (log.innerText||'').normalize('NFC');
  if (!/call me|gọi tôi|đặt tên/i.test(txt)) return null;
  var bs = Array.from(log.querySelectorAll('button')).filter(function(b){
    var r=b.getBoundingClientRect(); var t=(b.innerText||'').trim();
    return r.width>100 && !b.disabled && b.getAttribute('aria-disabled')!=='true' && !b.getAttribute('aria-label') && /^[A-Za-zÀ-ỹ]{2,20}$/.test(t); });
  if (!bs.length) return null;
  var b = bs.find(function(x){ return x.innerText.trim()==='Muse'; }) || bs[0];
  b.scrollIntoView({block:'center'}); var r=b.getBoundingClientRect();
  return {name: b.innerText.trim(), xy: [r.x+r.width/2, r.y+r.height/2]};
})()"""

# Nút X của các popup quảng cáo: extension/app Muse, "Connect to shop smarter… (Walmart, Expedia…)".
_POPUP_CLOSE_SEL = ('[data-pel-click="connector_announcement_dismiss"],'
                    '[data-pel-click="app_upsell_promo_close_click"]')

# Chỉ trả toạ độ nút NẾU nó đang nằm TRÊN CÙNG (không bị modal khác như form Họ/Tên đè lên).
_RECT_TOPMOST_SEL_JS = r"""(function(sel){
  var els = Array.from(document.querySelectorAll(sel));
  for (var i = 0; i < els.length; i++) {
    var e = els[i], r = e.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) continue;
    var cx = r.x + r.width/2, cy = r.y + r.height/2;
    var top = document.elementFromPoint(cx, cy);
    if (top && (top === e || e.contains(top))) return [cx, cy];
  }
  return null;
})(%s)"""

# Form hỏi Họ/Tên trên tài khoản mới (`aria-modal="true"`, input firstName/lastName + nút Tiếp tục/Continue).
_NAME_FORM_JS = r"""(function(){
  function vis(e){ if(!e) return false; var r=e.getBoundingClientRect(); return r.width>0 && r.height>0; }
  var fn = document.querySelector('input[name="firstName"], input[autocomplete="given-name"]');
  var ln = document.querySelector('input[name="lastName"], input[autocomplete="family-name"]');
  return {fn: vis(fn), ln: vis(ln)};
})()"""

_NAME_FORM_SUBMIT_JS = r"""(function(){
  var inp = document.querySelector('input[name="firstName"], input[autocomplete="given-name"], input[name="lastName"], input[autocomplete="family-name"]');
  var form = inp && (inp.closest('form') || inp.closest('[role=dialog]') || (inp.parentElement && inp.parentElement.parentElement && inp.parentElement.parentElement.parentElement));
  if (!form) return null;
  var b = form.querySelector('button[type="submit"]') || Array.from(form.querySelectorAll('button')).find(function(x){
    return /continue|tiếp tục|save|lưu|submit|gửi/i.test((x.innerText||'').trim().normalize('NFC'));
  });
  if (!b || b.disabled || b.getAttribute('aria-disabled') === 'true') return null;
  var r = b.getBoundingClientRect();
  if (r.width <= 0 || r.height <= 0) return null;
  return {xy: [r.x + r.width/2, r.y + r.height/2], txt: (b.innerText||'').trim()};
})()"""

_RAND_FIRST_NAMES = ('Alex', 'Sam', 'Jordan', 'Taylor', 'Morgan', 'Casey', 'Riley', 'Jamie', 'Minh', 'Linh', 'An', 'Khoa')
_RAND_LAST_NAMES = ('Nguyen', 'Tran', 'Le', 'Pham', 'Smith', 'Miller', 'Clark', 'Lewis', 'Walker', 'Hall')

_WAIT_CHANGE_SECS = 20     # chờ trang đổi sang bước kế sau mỗi lần bấm
_MAX_STEPS = 12


class MuseLogin:
    def __init__(self, tab, profile: dict, log):
        self.tab = tab
        self.profile = profile or {}
        self.log = log

    # ── tiện ích CDP ──
    def _ev(self, js, timeout=20):
        return self.tab.evaluate(js, timeout=timeout, await_promise=False)

    def state(self) -> str:
        try:
            return self._ev(_STATE_JS) or 'unknown'
        except Exception:
            return 'unknown'

    def _click_xy(self, xy):
        x, y = xy
        for t in ('mouseMoved', 'mousePressed', 'mouseReleased'):
            self.tab.send('Input.dispatchMouseEvent', {
                'type': t, 'x': x, 'y': y, 'button': 'none' if t == 'mouseMoved' else 'left',
                'buttons': 1 if t == 'mousePressed' else 0, 'clickCount': 1}, timeout=10)

    def _click_sel(self, sel) -> bool:
        xy = self._ev(_RECT_SEL_JS % json.dumps(sel))
        if not xy:
            return False
        self._click_xy(xy)
        return True

    def _click_btn(self, pattern) -> bool:
        xy = self._ev(_RECT_BTN_JS % json.dumps(pattern))
        if not xy:
            return False
        self._click_xy(xy)
        return True

    def _type_into(self, sel, text) -> bool:
        if not self._click_sel(sel):
            return False
        time.sleep(0.3)
        # xoá giá trị cũ (lần thử trước) bằng Ctrl+A rồi gõ đè
        for t in ('keyDown', 'keyUp'):
            self.tab.send('Input.dispatchKeyEvent', {'type': t, 'key': 'a', 'code': 'KeyA',
                                                     'windowsVirtualKeyCode': 65, 'modifiers': 2}, timeout=10)
        self.tab.send('Input.insertText', {'text': text}, timeout=10)
        time.sleep(0.4)
        return True

    def _wait_change(self, old: str) -> str:
        end = time.time() + _WAIT_CHANGE_SECS
        st = old
        while time.time() < end:
            time.sleep(1)
            st = self.state()
            if st != old and st != 'unknown':
                return st
        return st

    def _totp(self) -> str:
        secret = (self.profile.get('account_totp_secret') or '').replace(' ', '').upper()
        if not secret:
            return ''
        import pyotp
        left = 30 - int(time.time()) % 30
        if left < 6:                       # mã sắp hết hạn → chờ mã mới cho chắc
            time.sleep(left + 1)
        return pyotp.TOTP(secret).now()

    # ── luồng đăng nhập ──
    def ensure_logged_in(self) -> bool:
        """True nếu đang/đã vào giao diện Muse. Profile đã đăng nhập → trả True ngay, không gõ gì."""
        email = (self.profile.get('account_email') or '').strip()
        password = self.profile.get('account_password') or ''
        last, repeat = None, 0
        for _ in range(_MAX_STEPS):
            st = self.state()
            if st == 'app':
                return True
            repeat = repeat + 1 if st == last else 0
            last = st
            if repeat >= 2:
                self.log('error', f'[muse-login] Kẹt ở bước "{st}" sau 3 lần thử — dừng tự đăng nhập')
                return False
            if st == 'email':
                if not email:
                    self.log('error', '[muse-login] Profile chưa có email — không tự đăng nhập được')
                    return False
                self.log('info', f'[muse-login] Nhập email {email}')
                self._type_into('input[autocomplete*="username"]', email)
                self._click_btn(r'^(continue|tiếp tục)$')
            elif st == 'email_code':
                self.log('info', '[muse-login] Muse gửi mã qua email → chọn "Use password instead"')
                self._click_btn(r'use password instead|dùng mật khẩu')
            elif st == 'password':
                if not password:
                    self.log('error', '[muse-login] Profile chưa có mật khẩu — không tự đăng nhập được')
                    return False
                self.log('info', '[muse-login] Nhập mật khẩu đã lưu')
                self._type_into('input[type=password]', password)
                self._click_btn(r'^(next|tiếp|tiếp theo|log in|đăng nhập)$')
            elif st == 'method':
                r = self._ev(_RECT_AUTH_RADIO_JS)
                if r is None:
                    self.log('error', '[muse-login] Không thấy lựa chọn Authenticator App')
                    return False
                if r != 'checked':
                    self._click_xy(r)
                    time.sleep(0.5)
                self.log('info', '[muse-login] Chọn Authenticator App')
                self._click_btn(r'^(next|tiếp|tiếp theo)$')
            elif st == 'totp':
                code = self._totp()
                if not code:
                    self.log('error', '[muse-login] Meta đòi mã 2FA nhưng profile chưa có khoá 2FA')
                    return False
                self.log('info', '[muse-login] Nhập mã 2FA từ khoá đã lưu')
                self._type_into('input[autocomplete*="one-time-code"]', code)
                self._click_btn(r'^(next|tiếp|tiếp theo|submit|gửi|xác nhận|confirm)$')
            else:
                self.log('warn', '[muse-login] Không nhận ra màn hình đăng nhập — chờ trang nạp')
            self._wait_change(st)
        self.log('error', '[muse-login] Quá số bước — chưa vào được Muse')
        return False

    # ── màn hình chào sau đăng nhập ──
    def fill_name_form(self) -> bool:
        """Tài khoản mới có thể bật modal hỏi Họ/Tên (firstName/lastName) đè kín khung chat → điền ngẫu nhiên
        và bấm Tiếp tục/Continue để không chắn bước gửi task hoặc bấm Save video."""
        try:
            st = self._ev(_NAME_FORM_JS) or {}
            if not (st.get('fn') or st.get('ln')):
                return False
            first = random.choice(_RAND_FIRST_NAMES)
            last = random.choice(_RAND_LAST_NAMES)
            if st.get('ln'):
                self._type_into('input[name="lastName"], input[autocomplete="family-name"]', last)
            if st.get('fn'):
                self._type_into('input[name="firstName"], input[autocomplete="given-name"]', first)
            time.sleep(0.35)
            sub = self._ev(_NAME_FORM_SUBMIT_JS)
            if sub and sub.get('xy'):
                self._click_xy(sub['xy'])
                self.log('info', f'[muse-login] Muse hiện form Họ/Tên → tự điền "{first} {last}" và bấm "{sub.get("txt")}"')
                time.sleep(1.2)
                return True
            self.log('warn', f'[muse-login] Đã điền "{first} {last}" vào form Họ/Tên nhưng nút Tiếp tục chưa bấm được')
        except Exception as e:
            self.log('warn', f'[muse-login] Điền form Họ/Tên lỗi: {e}')
        return False

    def dismiss_popups(self) -> int:
        """Xử lý modal Họ/Tên (nếu có) trước, rồi tắt các popup quảng cáo đang nằm trên cùng (kiểm tra
        elementFromPoint để không bấm trượt vào nền sau modal). Rẻ — gọi được trước mỗi lần gửi/tải."""
        n = 0
        try:
            if self.fill_name_form():
                n += 1
            for _ in range(4):
                xy = self._ev(_RECT_TOPMOST_SEL_JS % json.dumps(_POPUP_CLOSE_SEL))
                if not xy:
                    break
                self._click_xy(xy)
                n += 1
                self.log('info', '[muse-login] Tắt popup quảng cáo (extension/app/connect to shop)')
                time.sleep(0.4)
        except Exception as e:
            self.log('warn', f'[muse-login] Tắt popup lỗi: {e}')
        return n

    def dismiss_onboarding(self):
        """Tắt popup quảng cáo extension/app + trả lời câu hỏi tên. An toàn khi gọi lặp lại."""
        try:
            self.dismiss_popups()
            pick = self._ev(_NAME_PICK_JS)
            if pick and pick.get('xy'):
                self._click_xy(pick['xy'])
                self.log('info', f'[muse-login] Muse hỏi tên → chọn "{pick.get("name")}"')
                time.sleep(3)
        except Exception as e:
            self.log('warn', f'[muse-login] Dọn màn hình chào lỗi: {e}')
