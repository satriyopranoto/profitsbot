"""profits_client.py — klien API Profits (Phintraco) — READ-ONLY.

Auth flow (dari RE bundle JS + capture request asli app via CDP):
  1. POST /identity/login {username, password} -> {token:{accessToken, refreshToken, accessExpired}}
     - password DIENKRIPSI: CryptoJS.AES.encrypt(password, "1231231231231231")
       = OpenSSL salted: prefix "Salted__" + salt(8B) + AES-256-CBC, KDF EvpKDF
       D_i = MD5(D_{i-1} || password || salt), blok terakhir saja (32B key + 16B iv)
     - header authorization: "Bearer" TANPA spasi saat belum ada token!
  2. POST /identity/socket-token/market -> {data: <key>} (Bearer accessToken)
  3. WS  wss://stream.profits.co.id?key=<key>
"""
import base64
import hashlib
import json
import os
import time
import urllib.request
import urllib.error

from Crypto.Cipher import AES

API_BASE = "https://next-dev.profits.co.id/api"
SOCKET_URL = "wss://stream.profits.co.id"  # + path /market (harga) atau /trade (portfolio)
PASS_KEY = "1231231231231231"  # passphrase CryptoJS dari bundle (vA)


def crypto_js_encrypt(plaintext, passphrase):
    """Reproduce CryptoJS.AES.encrypt(plain, pass).toString() (OpenSSL salted).

    KDF CryptoJS EvpKDF (TERVERIFIKASI vs crypto-js asli + decrypt request app):
      D_i = MD5(D_{i-1} || password || salt), D_{-1} = b"", blok TERAKHIR saja.
    Salt acak 8 byte -> output "U2FsdGVkX1..." (base64 Salted__+salt+ct).
    """
    salt = os.urandom(8)
    d = b""
    last = b""
    pw = passphrase.encode()
    while len(d) < 48:  # 32 key + 16 iv
        last = hashlib.md5(last + pw + salt).digest()  # D_i = MD5(D_{i-1} || password || salt) — blok terakhir saja!
        d += last
    key, iv = d[:32], d[32:48]
    pad = 16 - len(plaintext) % 16
    data = plaintext.encode() + bytes([pad]) * pad
    ct = AES.new(key, AES.MODE_CBC, iv).encrypt(data)
    return base64.b64encode(b"Salted__" + salt + ct).decode()


def crypto_js_decrypt(cipher_b64, passphrase):
    """Decrypt OpenSSL salted ala CryptoJS (untuk verifikasi/riset)."""
    raw = base64.b64decode(cipher_b64)
    assert raw[:8] == b"Salted__", "bukan format OpenSSL salted"
    salt, ct = raw[8:16], raw[16:]
    d = b""
    last = b""
    pw = passphrase.encode()
    while len(d) < 48:
        last = hashlib.md5(last + pw + salt).digest()
        d += last
    key, iv = d[:32], d[32:48]
    pt = AES.new(key, AES.MODE_CBC, iv).decrypt(ct)
    return pt[:-pt[-1]].decode()

_session = None  # {accessToken, refreshToken, accessExpired}
_trade_session = None  # {accessToken, refreshToken, ...} dari /identity/trade/login (PIN)

# ── Device trust (MFA, app >= 1.6.0 / 27-Nov-2026) ───────────────────────────
# Login baru mengirim `deviceKey` (device id yang pernah di-trust). Device baru:
# server balas data.newDevice {key, otpExpire, emailHint, trusted:false} TANPA token;
# OTP dikirim ke email -> POST /identity/otp/validate-device {deviceKey,username,otp,trust}
# -> setelah trust, login ulang dgn deviceKey yang sama TIDAK minta OTP lagi.
DEVICE_STORE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".device_keys.json")
APP_VERSION = "1.6.0"
APP_BUILD = "c4342fe.2026-11-27"


def _load_device_keys():
    try:
        with open(DEVICE_STORE, encoding="utf-8") as f:
            return json.load(f) or {}
    except Exception:
        return {}


def _save_device_key(username, key):
    d = _load_device_keys()
    d[str(username).strip().lower()] = key
    try:
        with open(DEVICE_STORE, "w", encoding="utf-8") as f:
            json.dump(d, f, indent=2)
    except Exception:
        pass


def _device_key(username):
    return _load_device_keys().get(str(username).strip().lower(), "")


def _app_extra():
    """Mirror E2() bundle: os/model/platform/appVersion/buildRev/next."""
    import platform as _pf
    return {
        "os": _pf.system() or "Windows",
        "model": "Edge",
        "platform": "DESKTOP",
        "appVersion": APP_VERSION,
        "buildRev": APP_BUILD,
        "next": True,
    }


def load_env(path=".env"):
    """Parse .env sederhana -> os.environ (tanpa dependensi).

    FIX 30-Sep-2026: komentar inline (` # ...`) DIPOTONG. Sebelumnya nilai ikut
    memuat komentar sehingga `int(os.environ.get(...))` meledak (ValueError) —
    padahal template/.env memakai komentar setelah nilai.
    Aturan aman:
      - `#` dipotong HANYA kalau di luar tanda kutip DAN didahului spasi (jadi
        password yang memuat `#` tanpa spasi tetap utuh);
      - nilai ber-quote `"a # b"` tetap utuh.
    """
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            out, q = [], None
            for i, ch in enumerate(v):
                if ch in "\"'":
                    q = None if q == ch else (ch if q is None else q)
                if ch == "#" and q is None and i > 0 and v[i - 1] in " \t":
                    break
                out.append(ch)
            v = "".join(out).strip().strip('"').strip("'")
            os.environ.setdefault(k.strip(), v)


def _req(method, path, payload=None, token=None, app_header=False, extra=None):
    url = API_BASE + path
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "X-HEADER": "t",
        "X-APP-VERSION": "1.3.3",
        "X-APP-BUILD-REV": "8c9ca94.2026-08-10",
        "X-APP-PLATFORM": "windows",
    }
    # PENTING (capture request asli app): tanpa token -> "Bearer" (TANPA spasi);
    # dengan token -> "Bearer <token>".
    headers["Authorization"] = f"Bearer {token}" if token else "Bearer"
    if extra:
        headers.update(extra)
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")
        return {"success": False, "status": e.code, "message": body[:300]}
    except Exception as e:
        return {"success": False, "message": str(e)}


_pending_device = None  # newDevice dari login terakhir (butuh OTP)


def login(username, password, device_key=None):
    """POST /identity/login.

    MFA (app 1.6.0+): kirim `deviceKey` device yang sudah di-trust. Device baru
    -> server balas `data.newDevice` (key/otpExpire/emailHint/trusted) TANPA token.
    Pakai `login_with_otp()` untuk menyelesaikan OTP + trust otomatis.
    """
    global _session, _pending_device
    _session = None
    _pending_device = None
    enc = crypto_js_encrypt(password, PASS_KEY)
    dk = _device_key(username) if device_key is None else device_key
    r = _req("POST", "/identity/login", {
        "username": username,
        "password": enc,
        "deviceKey": dk,
        "extra": _app_extra(),
        "isDesktop": True,
    })
    d = r.get("data") or {}
    nd = d.get("newDevice")
    if nd:
        _pending_device = nd
        # Kasus app: trusted=true tapi token belum keluar -> login ulang sekali.
        if nd.get("trusted"):
            r2 = _req("POST", "/identity/login", {
                "username": username, "password": enc,
                "deviceKey": nd.get("key") or dk,
                "extra": _app_extra(), "isDesktop": True,
            })
            d2 = r2.get("data") or {}
            tok2 = d2.get("token") or {}
            if tok2.get("accessToken"):
                _session = tok2
                return r2
        return r
    tok = d.get("token") or r.get("token")
    if isinstance(tok, dict) and tok.get("accessToken"):
        _session = tok
    return r


def validate_device(username, device_key, otp, trust=True):
    """POST /identity/otp/validate-device {deviceKey, username, otp, trust}."""
    return _req("POST", "/identity/otp/validate-device", {
        "deviceKey": device_key,
        "username": username,
        "otp": str(otp),
        "trust": bool(trust),
    })


def resend_device_otp(username, device_key):
    """POST /identity/otp/resend-device {deviceKey, username}."""
    return _req("POST", "/identity/otp/resend-device", {
        "deviceKey": device_key,
        "username": username,
    })


def _api_ok(r):
    """API ini TIDAK selalu mengirim field `success` (SPA menambahkannya di client).

    Sukses = tidak ada `errors`, `message` kosong (atau `success: true`).
    Gagal contoh: {"errors":null,"message":"Invalid otp","data":null}
    """
    if not isinstance(r, dict):
        return False
    if r.get("success") is True:
        return True
    if r.get("errors"):
        return False
    return not (r.get("message") or "").strip()


def login_with_otp(username, password, otp=None, trust=True, prompt=None,
                   max_attempts=3, log=print):
    """Login + tangani MFA email OTP; simpan deviceKey setelah trust.

    OTP pertama bisa dari argumen/`PROFITS_OTP`, atau `prompt(hint, expire)` /
    input() interaktif. Setelah validate sukses + trust, login ulang dengan
    deviceKey yang sama -> sesi langsung keluar tanpa OTP (device trusted).
    """
    r = login(username, password)
    if _session:
        return r
    nd = _pending_device
    if not nd:
        return r  # error lain (password salah / lock / rate limit)
    key = nd.get("key") or _device_key(username)
    hint = nd.get("emailHint") or "email terdaftar"
    exp = int(nd.get("otpExpire") or 300)
    code = (otp or os.environ.get("PROFITS_OTP") or "").strip()
    if not code:
        log(f"[MFA] OTP dikirim SEKARANG ({time.strftime('%H:%M:%S')}) ke {hint}; "
            f"berlaku {exp//60} mnt. Pakai email yang masuk SETELAH waktu itu — "
            f"kode lama sudah tidak berlaku (tiap login bikin deviceKey baru).")
    for attempt in range(1, max_attempts + 1):
        if not code:
            msg = f"OTP ({hint}) percobaan {attempt}/{max_attempts} — ketik 'r' utk kirim ulang"
            if prompt is not None:
                code = (prompt(msg) or "").strip()
            else:
                try:
                    code = input(f"[MFA] {msg}: ").strip()
                except (EOFError, KeyboardInterrupt):
                    code = ""
        if code.lower() in ("r", "resend"):
            rs = resend_device_otp(username, key)
            log(f"[MFA] kirim ulang OTP ({time.strftime('%H:%M:%S')}): "
                f"{'OK' if _api_ok(rs) else (rs.get('message') or rs)[:120] if isinstance(rs.get('message') or rs, str) else rs}")
            code = ""
            continue
        if not code:
            log("[MFA] OTP tidak diberikan — login dibatalkan")
            return {"success": False, "message": "OTP_REQUIRED",
                    "data": {"newDevice": nd}}
        v = validate_device(username, key, code, trust=trust)
        if _api_ok(v):
            log("[MFA] OTP diterima — simpan deviceKey & login ulang")
            _save_device_key(username, key)
            r2 = login(username, password, device_key=key)
            if _session:
                log("[MFA] device trusted — login OK (deviceKey disimpan)")
                return r2
            log(f"[MFA] validate OK tapi login belum keluar token: {str(r2)[:200]}")
            return r2
        msg = v.get("message") or v.get("errors") or str(v)
        if isinstance(msg, str) and msg:
            msg = msg[:140]
        log(f"[MFA] OTP ditolak: {msg}")
        code = ""
    return {"success": False, "message": "OTP_FAILED", "data": {"newDevice": nd}}


def get_user_detail():
    if not _session:
        return {"success": False, "message": "belum login"}
    return _req("GET", "/identity/user-detail", token=_session.get("accessToken"))


def generate_market_token():
    """POST /identity/socket-token/market -> {data: <key>}"""
    if not _session:
        return {"success": False, "message": "belum login"}
    return _req("POST", "/identity/socket-token/market", token=_session.get("accessToken"))


def trade_login(pin):
    """POST /identity/trade/login {pin} — login trading (utk order nanti).

    Hasil disimpan ke _trade_session (token utk /portfolio/* & order).
    Struktur respons: {data:{token:{...}}} atau {data:{...}} — parse fleksibel.
    """
    global _trade_session
    if not _session:
        return {"success": False, "message": "belum login"}
    r = _req("POST", "/identity/trade/login", {"pin": pin},
             token=_session.get("accessToken"))
    tok = (r.get("data") or {}).get("token") or (r.get("data") if isinstance(r.get("data"), dict) and r.get("data").get("accessToken") else None)
    if tok:
        _trade_session = tok
    return r


if __name__ == "__main__":
    import sys
    load_env()
    u = os.environ.get("PROFITS_USERNAME") or sys.argv[1]
    p = os.environ.get("PROFITS_PASSWORD") or sys.argv[2]
    pin = os.environ.get("PROFITS_PIN") or (sys.argv[3] if len(sys.argv) > 3 else "")
    print("== login ==")
    r = login(u, p)
    if not _session:
        print("  GAGAL:", r)
        sys.exit(1)
    t = _session
    print(f"  OK: accessToken={str(t.get('accessToken'))[:24]}... "
          f"expires_in={t.get('accessExpired')} refresh={bool(t.get('refreshToken'))}")
    print("== user-detail ==")
    print(" ", json.dumps(get_user_detail(), ensure_ascii=False)[:600])
    print("== socket-token/market ==")
    st = generate_market_token()
    key = st.get("data") if st.get("success") else (st.get("data") or "")
    print("  key:", str(key)[:40], "... msg:", st.get("message"))
    if pin:
        print("== trade/login (PIN) ==")
        tr = trade_login(pin)
        print("  ", json.dumps(tr, ensure_ascii=False)[:400])
