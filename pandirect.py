#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
PanDirect — download Baidu Netdisk (百度网盘) share links without the
official desktop client, without a browser, and without third-party packages.

Pipeline: share verify -> transfer to YOUR netdisk -> official client download
channel (locatedownload) -> chunked parallel download -> integrity check.

Subcommands
  login --phone 13800138000                    send the SMS login code
  login --phone 13800138000 --code 123456      finish login (cached)
  whoami                                       show cached login status
  get <share_url> [-p CODE] [-o DIR]           transfer + download a share
  get --path /我的资源/xxx.zip [-o DIR]         download a file already in
                                               your own netdisk

WARNING: personal, low-frequency use of YOUR OWN account only. This tool does
NOT unlock paid transfer speeds — free accounts download at free speeds. See
README.md before using.
"""

from __future__ import annotations

import argparse
import hashlib
from http import client as http_client
import ssl
import threading
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import quote, urlencode, urljoin, urlsplit
from urllib.request import Request, urlopen, getproxies, proxy_bypass
from urllib.error import HTTPError, URLError

VERSION = "1.0.1"

UA_BROWSER = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36")
# Official Android client UA — the locatedownload channel checks it.
UA_NETDISK = ("netdisk;P2SP;3.0.0.8;netdisk;11.12.3;ANG-AN00;android-android;"
              "10.0;JSbridge4.4.0;jointBridge;1.1.0;")

STATICPAGE = "https%3A%2F%2Fpassport.baidu.com%2FpassApi%2Fhtml%2F_blank.html"
# locatedownload signing salt (re-implemented from BaiduPCS-Go, see README credits)
SIGN_SALT = b"ebrcUYiuxaZv2XGu7KIYKxUrqfnOfpDF"

CHUNK = 1024 * 1024  # 1 MB ranges: larger ranges get cut mid-flight on free tiers

CONFIG_DIR = os.environ.get("PANDIRECT_CONFIG_DIR", os.path.join(os.path.expanduser("~"), ".pandirect"))
CURL = os.environ.get("PANDIRECT_CURL", "curl")
CRED_FILE = os.path.join(CONFIG_DIR, "credentials.json")
PENDING_FILE = os.path.join(CONFIG_DIR, "pending_login.json")
LOGIN_JAR = os.path.join(CONFIG_DIR, "login.jar")

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def ms() -> int:
    return int(time.time() * 1000)


def die(msg: str) -> "NoReturn":  # type: ignore[name-defined]
    print(f"error: {msg}", file=sys.stderr)
    sys.exit(1)


def need_curl() -> None:
    if shutil.which(CURL) is None:
        die("curl not found on PATH (https://curl.se)")


# ---------------------------------------------------------------- HTTP layer

class Session:
    """Cookie-jar-backed HTTP session (Netscape jar via curl -b/-c)."""

    def __init__(self, jar: str):
        self.jar = jar

    def req(self, args, timeout: int = 30, headers=None, capture=None) -> bytes:
        cmd = [CURL, "-s", "-L", "--max-time", str(timeout),
               "-A", UA_BROWSER, "-b", self.jar, "-c", self.jar]
        for h in headers or []:
            cmd += ["-H", h]
        if capture:
            cmd += ["-D", capture]
        cmd += list(args)
        return subprocess.run(cmd, capture_output=True).stdout


def http(url: str, headers=None, post=None, capture=None, timeout: int = 30) -> bytes:
    """Stateless API request using Python's TLS stack and configured proxies."""
    hs = dict(h.split(":", 1) for h in (headers or []))
    hs = {k: v.strip() for k, v in hs.items()}
    if post is not None:
        hs["Content-Type"] = "application/x-www-form-urlencoded"
    req = Request(url, data=post.encode() if post is not None else None, headers=hs)
    try:
        response = urlopen(req, timeout=timeout)
    except HTTPError as e:
        response = e  # Preserve JSON error bodies, as the curl API helper did.
    except (URLError, OSError):
        die("API connection failed (check network, proxy and TLS configuration)")
    with response:
        if capture:
            with open(capture, "w", encoding="utf-8") as f:
                f.write(str(response.headers))
        return response.read()


def strip_jsonp(text: str) -> str:
    text = text.strip()
    if text.startswith("/**/"):
        text = text[4:]
    m = re.match(r"^[A-Za-z_$][\w$]*\s*\((.*)\)\s*;?\s*$", text, re.S)
    if m and not text.startswith("{"):
        text = m.group(1)
    return text


def jload(raw, default=None):
    try:
        return json.loads(strip_jsonp(raw.decode("utf-8", "replace")))
    except Exception:
        return default


def cookie_from_jar(jar: str, name: str):
    try:
        with open(jar, encoding="utf-8", errors="replace") as f:
            for line in f:
                if line.startswith("#HttpOnly_"):
                    line = line[len("#HttpOnly_"):]
                if line.startswith("#") or not line.strip():
                    continue
                parts = line.rstrip("\n").split("\t")
                if len(parts) >= 7 and parts[5] == name:
                    return parts[6]
    except OSError:
        pass
    return None


# ---------------------------------------------------------------- SMS login

def moonshad(phone: str) -> str:
    """Anti-bot digest used by /v2/api/senddpass (from Baidu's loginv5.js)."""
    h = hashlib.md5((phone + "Moonshadow").encode()).hexdigest()
    for old, new in (("o", "ow"), ("d", "do"), ("a", "ad"),
                     ("h", "ha"), ("s", "sh"), ("n", "ns"), ("m", "mo")):
        h = h.replace(old, new, 1)  # first occurrence only, in this order
    return h


def new_gid() -> str:
    """Random client session id (opaque to the server; regenerated per login)."""
    return str(uuid.uuid4()).upper()


def get_token(s: Session, gid: str) -> str:
    tt = ms()
    url = ("https://passport.baidu.com/v2/api/?getapi&tpl=netdisk&subpro=&apiver=v3"
           f"&tt={tt}&loginVersion=v5&staticpage={STATICPAGE}&charset=utf-8"
           f"&gid={gid}&traceid=&_={tt}")
    d = jload(s.req([url]))
    if not d or str(d.get("errInfo", {}).get("no")) != "0":
        die(f"getapi failed: {str(d)[:200]} "
            "(the staticpage param is mandatory; a fresh BAIDUID fixes 302s)")
    return d["data"]["token"]


def fresh_login_session() -> Session:
    os.makedirs(CONFIG_DIR, exist_ok=True)
    if os.path.exists(LOGIN_JAR):
        os.remove(LOGIN_JAR)
    s = Session(LOGIN_JAR)
    s.req(["-o", os.devnull, "https://www.baidu.com/"])  # seed a fresh BAIDUID
    return s


def send_sms(s: Session, phone: str, gid: str) -> str:
    tt = ms()
    # optional precheck the web client performs; ignore its result
    s.req(["https://passport.baidu.com/v2/?getphonestatus&gid=" + gid +
           f"&phone={phone}&loginVersion=v5&countrycode=&mobileencryption="
           f"&tpl=netdisk&apiver=v3&staticpage={STATICPAGE}&charset=utf-8&tt={tt}&_={tt}"])
    tok = get_token(s, gid)
    tt = ms()
    qs = urlencode({
        "gid": gid, "username": phone, "countrycode": "", "bdstoken": tok,
        "tpl": "netdisk", "loginVersion": "v5", "flag_code": "0",
        "client": "", "mkey": "", "moonshad": moonshad(phone),
        "supportdv": "1", "dv": "", "tt": tt, "staticpage": STATICPAGE,
        "charset": "utf-8", "_": tt,
    })
    d = jload(s.req([f"https://passport.baidu.com/v2/api/senddpass?{qs}"]))
    if not d or d.get("errno") != 0:
        die(f"sending SMS failed: {str(d)[:200]} "
            "(daily SMS caps exist — retry later, or use another number "
            "bound to the same Baidu account)")
    return tok


def submit_sms(s: Session, phone: str, code: str, tok: str, gid: str):
    tt = ms()
    fields = [
        ("username", phone), ("password", code), ("token", tok),
        ("tpl", "netdisk"), ("apiver", "v3"), ("tt", tt),
        ("loginVersion", "v5"), ("traceid", ""), ("gid", gid),
        ("sms", "1"), ("isdpass", "1"), ("countrycode", ""), ("dv", ""),
        ("u", "https%3A%2F%2Fpan.baidu.com%2Fdisk%2Fmain"),
        ("isPhone", "true"), ("quick_user", "1"), ("logLoginType", ""),
        ("ppui_logintime", tt), ("safeflg", "0"), ("client", ""),
        ("bdint_sync_cookie", ""), ("staticpage", STATICPAGE), ("charset", "utf-8"),
    ]
    body = "&".join(f"{k}={v}" for k, v in fields)
    hdrf = os.path.join(CONFIG_DIR, "login_hdr.txt")
    s.req(["-X", "POST", "--data", body, "https://passport.baidu.com/v2/api/?login"],
          headers=["Content-Type: application/x-www-form-urlencoded",
                   "Referer: https://passport.baidu.com/v2/?login&tpl=netdisk"],
          capture=hdrf)
    try:
        with open(hdrf, encoding="utf-8", errors="replace") as f:
            headers = f.read()
        m = re.search(r"BDUSS=([^;\s\r\n]+)", headers)
        if not m:
            die("login rejected — wrong SMS code or it expired (rerun login to resend)")
        st = re.search(r"STOKEN=([^;\s\r\n]+)", headers)
        bduss, stoken = m.group(1), (st.group(1) if st else "")
    finally:
        # The captured response headers carry Set-Cookie credentials; remove
        # them on every path, including the rejected-code exit above.
        try:
            os.remove(hdrf)
        except OSError:
            pass
    # Success: the login jar now holds BDUSS as well, so drop it and keep
    # credentials.json as the only persisted copy. A rejected code raises
    # before this point, leaving the jar in place for an immediate retry
    # with the correct code within the SMS window.
    try:
        os.remove(s.jar)
    except OSError:
        pass
    return bduss, stoken


def get_uid(bduss: str, stoken: str) -> int:
    """Account uid, needed for locatedownload signing."""
    ck = f"BDUSS={bduss}" + (f"; STOKEN={stoken}" if stoken else "")
    d = jload(http("https://pan.baidu.com/rest/2.0/xpan/nas?method=uinfo"
                   "&clienttype=0&app_id=250528&web=1",
                   headers=["Cookie: " + ck, "User-Agent: " + UA_BROWSER]))
    if d and d.get("uk"):
        return int(d["uk"])
    page = http("https://pan.baidu.com/disk/main",
                headers=["Cookie: " + ck, "User-Agent: " + UA_BROWSER]).decode(
                    "utf-8", "replace")
    m = re.search(r'"uk"\s*:\s*"?(\d{3,})"?', page)
    if m:
        return int(m.group(1))
    die("could not determine account uid (xpan uinfo failed) — "
        "check credentials.json and retry login")


def load_creds():
    try:
        with open(CRED_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def save_creds(creds: dict) -> None:
    """Persist credentials owner-only (0o600), including on overwrite."""
    fd = os.open(CRED_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        # The O_CREAT mode is ignored when the file already exists, so re-tighten
        # files written permissively by earlier versions.
        os.fchmod(fd, 0o600)
    except (AttributeError, OSError):
        pass  # Windows: the OS enforces per-user access to the profile dir
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(creds, f)


def cmd_login(args) -> None:
    os.makedirs(CONFIG_DIR, exist_ok=True)
    phone = (args.phone or "").strip()
    if not phone:
        die("--phone is required (the number bound to your Baidu account)")

    if args.code:
        try:
            with open(PENDING_FILE, encoding="utf-8") as f:
                p = json.load(f)
        except Exception:
            die("no pending SMS — run `login --phone ...` first to send one")
        if p.get("phone") != phone:
            die("phone differs from the pending SMS run")
        if time.time() - p.get("ts", 0) > 600:
            die("SMS expired (~10 min) — rerun login without --code to resend")
        s = Session(LOGIN_JAR)
        bduss, stoken = submit_sms(s, phone, args.code.strip(), p["token"], p["gid"])
        uid = get_uid(bduss, stoken)
        save_creds({"bduss": bduss, "stoken": stoken, "uid": uid,
                    "phone": phone, "saved_at": int(time.time())})
        os.remove(PENDING_FILE)
        print(f"login OK (uid={uid}) — credentials cached at {CRED_FILE}")
        return

    # send a fresh code unless one was sent moments ago
    try:
        with open(PENDING_FILE, encoding="utf-8") as f:
            p = json.load(f)
        if p.get("phone") == phone and time.time() - p.get("ts", 0) < 600:
            print(f"SMS already sent to {phone}. "
                  "Rerun with --code <6-digit-code> (valid ~10 min).")
            return
    except Exception:
        pass

    s = fresh_login_session()
    gid = new_gid()
    tok = send_sms(s, phone, gid)
    with open(PENDING_FILE, "w", encoding="utf-8") as f:
        json.dump({"phone": phone, "token": tok, "gid": gid, "ts": time.time()}, f)

    if sys.stdin.isatty():
        try:
            code = input(f"SMS sent to {phone}. Enter the 6-digit code: ").strip()
        except EOFError:
            code = ""
        if code:
            bduss, stoken = submit_sms(s, phone, code, tok, gid)
            uid = get_uid(bduss, stoken)
            save_creds({"bduss": bduss, "stoken": stoken, "uid": uid,
                        "phone": phone, "saved_at": int(time.time())})
            os.remove(PENDING_FILE)
            print(f"login OK (uid={uid}) — credentials cached at {CRED_FILE}")
            return
    print(f"SMS sent to {phone}. Next: pandirect.py login --phone {phone} --code XXXXXX")


def cmd_whoami(_args) -> None:
    creds = load_creds()
    if not creds:
        die(f"not logged in — credentials not found at {CRED_FILE}")
    ck = (f"BDUSS={creds['bduss']}" +
          (f"; STOKEN={creds['stoken']}" if creds.get("stoken") else ""))
    d = jload(http("https://pan.baidu.com/rest/2.0/xpan/nas?method=uinfo"
                   "&clienttype=0&app_id=250528&web=1",
                   headers=["Cookie: " + ck, "User-Agent: " + UA_BROWSER]))
    ok = bool(d and d.get("errno", 0) == 0)
    age_d = (time.time() - creds.get("saved_at", 0)) / 86400
    print(f"phone: {creds.get('phone')}  uid: {creds.get('uid')}  "
          f"saved {age_d:.0f}d ago  session: {'valid' if ok else 'INVALID (re-login)'}")
    if d and d.get("name"):
        print(f"netdisk name: {d['name']}")


# ------------------------------------------------------------- share resolve

def share_code_from_url(url: str) -> str:
    m = re.search(r"pan\.baidu\.com/(?:s/([A-Za-z0-9_-]+)|share/init\?surl=([A-Za-z0-9_-]+))",
                  url or "")
    if not m:
        die(f"cannot parse share id from url: {url!r}")
    return m.group(1) or m.group(2)


BLOCK_RE = re.compile(r"\{[^{}]*?\"fs_id\"\s*:\s*(\d+)[^{}]*\}", re.S)


def _unesc(s):
    try:
        return json.loads('"' + s + '"')
    except Exception:
        return s


def parse_files(html: str):
    out, seen = [], set()
    for m in BLOCK_RE.finditer(html):
        fs = int(m.group(1))
        if fs in seen:
            continue
        seen.add(fs)
        b = m.group(0)

        def g(pat, default=None):
            mm = re.search(pat, b)
            return mm.group(1) if mm else default

        name = g(r'"server_filename"\s*:\s*"((?:[^"\\]|\\.)*)"') \
            or g(r'"path"\s*:\s*"((?:[^"\\]|\\.)*)"') \
            or f"file_{fs}"
        out.append({
            "fs_id": fs,
            "name": _unesc(name).split("/")[-1],
            "size": int(g(r'"size"\s*:\s*(\d+)', "0")),
            "isdir": int(g(r'"isdir"\s*:\s*(\d+)', "0")),
        })
    return out


def resolve_share(share_url: str, pwd: str):
    full = share_code_from_url(share_url)
    surl = full[1:] if full.startswith("1") else full
    tmp = tempfile.mkdtemp(prefix="bpdl_share_")
    s = Session(os.path.join(tmp, "cookies"))
    s.req(["-o", os.devnull, "https://pan.baidu.com/"])  # BAIDUID

    if pwd:
        ok, last = False, None
        for cand in (surl, full):  # community convention: try stripped first
            u = (f"https://pan.baidu.com/share/verify?surl={cand}&t={ms()}"
                 "&channel=chunlei&web=1&app_id=250528&clienttype=0")
            d = jload(s.req(["-X", "POST", "--data", f"pwd={pwd}&vcode=", u],
                            headers=["Content-Type: application/x-www-form-urlencoded",
                                     f"Referer: https://pan.baidu.com/s/{full}"]))
            last = d
            if d and d.get("errno") == 0:
                ok = True
                break
        if not ok:
            die(f"share code verification failed: "
                f"{(last or {}).get('show_msg') or (last or {}).get('errmsg') or 'wrong code?'}")

    html = s.req([f"https://pan.baidu.com/s/{full}"],
                 headers=["Referer: https://pan.baidu.com/"]).decode("utf-8", "replace")

    def first(pat):
        m = re.search(pat, html)
        return m.group(1) if m else None

    shareid = first(r'"shareid"\s*:\s*"?(\d+)"?')
    share_uk = first(r'"share_uk"\s*:\s*"?(\d+)"?')
    if not shareid or not share_uk:
        if "share/init" in html or "提取码" in html:
            die("this share needs an extract code — pass it with -p/--pwd")
        die("could not parse shareid/share_uk from the share page — "
            "Baidu may have changed the page template (see README troubleshooting)")
    sekey = first(r'"currentSekey"\s*:\s*"([^"]+)"') \
        or cookie_from_jar(os.path.join(tmp, "cookies"), "BDCLND")
    if not sekey:
        die("no sekey found (BDCLND cookie missing)")
    files = parse_files(html)
    return {"shareid": shareid, "uk": share_uk, "sekey": sekey,
            "files": files, "tmp": tmp}


def pan_cookie(creds: dict, sekey: str = None) -> str:
    parts = [f"BDUSS={creds['bduss']}"]
    if creds.get("stoken"):
        parts.append(f"STOKEN={creds['stoken']}")
    if sekey:
        parts.append(f"BDCLND={sekey}")
    return "; ".join(parts)


# ------------------------------------------------------------- transfer & dl

def transfer(creds: dict, share: dict, fs_ids, dest: str = "/"):
    q = urlencode({"ondup": "newcopy", "async": "1", "shareid": share["shareid"],
                   "from": share["uk"], "sekey": share["sekey"],
                   "channel": "chunlei", "web": "1", "app_id": "250528",
                   "bdstoken": "", "clienttype": "0"})
    body = ("fsidlist=" + quote("[" + ",".join(str(i) for i in fs_ids) + "]")
            + "&path=" + quote(dest) + "&type=1")
    d = jload(http(f"https://pan.baidu.com/share/transfer?{q}", post=body,
                   headers=["User-Agent: " + UA_BROWSER,
                            "Cookie: " + pan_cookie(creds, share["sekey"]),
                            "Referer: https://pan.baidu.com/"]))
    if not d or d.get("errno") != 0:
        die(f"transfer failed: {str(d)[:200]} "
            "(free accounts have monthly transfer quotas)")
    items = d.get("extra", {}).get("list", [])
    return [{"from_fs_id": it.get("from_fs_id"), "to": it.get("to"),
             "to_fs_id": it.get("to_fs_id")} for it in items]


def locatedownload(creds: dict, path: str):
    bduss = creds["bduss"]
    uid = int(creds["uid"])
    t = int(time.time())
    devuid = hashlib.md5(bduss.encode()).hexdigest().upper() + "|0"
    h = hashlib.sha1()
    h.update(hashlib.sha1(bduss.encode()).hexdigest().encode())
    h.update(str(uid).encode())
    h.update(SIGN_SALT)
    h.update(str(t).encode())
    h.update(devuid.encode())
    qs = urlencode({"ant": "1", "check_blue": "1", "es": "1", "esl": "1",
                    "app_id": "250528", "method": "locatedownload", "path": path,
                    "ver": "4.0", "clienttype": "17", "channel": "0",
                    "apn_id": "1_0", "freeisp": "0", "queryfree": "0", "use": "0",
                    "time": str(t), "rand": h.hexdigest(),
                    "devuid": devuid, "cuid": devuid})
    d = jload(http(f"https://d.pcs.baidu.com/rest/2.0/pcs/file?{qs}", post="",
                   headers=["User-Agent: " + UA_NETDISK,
                            "Cookie: " + f"BDUSS={bduss}"]))
    if not d or not d.get("urls"):
        die(f"locatedownload failed: {str(d)[:250]}")
    urls = [u["url"] for u in d["urls"] if u.get("url")]
    if not urls:
        die("locatedownload returned no CDN nodes")
    return urls


def url_size(url: str):
    m = re.search(r"[?&]size=(\d+)", url)
    return int(m.group(1)) if m else None


class RangeError(Exception):
    """A response cannot safely be used as the requested file range."""


class RangeHTTPError(RangeError):
    def __init__(self, status):
        self.status = status
        super().__init__(f"expected HTTP 206, received {status}")


def validate_range(status, headers, start, end, total):
    if status != 206:
        raise RangeHTTPError(status)
    value = headers.get("content-range", "")
    match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", value.strip())
    if not match or tuple(map(int, match.groups())) != (start, end, total):
        raise RangeError("Content-Range does not match the requested file interval")
    if headers.get("content-encoding", "identity").lower() != "identity":
        raise RangeError("encoded response cannot be used as a byte range")
    length = headers.get("content-length")
    if length is not None and (not length.isdigit() or int(length) != end - start + 1):
        raise RangeError("Content-Length does not match the requested interval")


def _trusted_redirect(original, target):
    before, after = urlsplit(original), urlsplit(target)
    if after.scheme not in ("http", "https") or after.username or after.password:
        return False
    if before.scheme == "https" and after.scheme != "https":
        return False
    host = after.hostname or ""
    return host == before.hostname or any(host == d or host.endswith("." + d)
                                          for d in ("baidu.com", "baidupcs.com"))


class HTTPRangeClient:
    """One worker owns one reusable connection; no shared socket or file offset."""

    def __init__(self, creds, reuse=True, timeout=20):
        self.cookie = "BDUSS=" + creds["bduss"]
        self.reuse, self.timeout = reuse, timeout
        self.conn, self.origin = None, None
        self.context = ssl.create_default_context()
        self.connections = 0
        self.requests = 0

    def close(self):
        if self.conn is not None:
            self.conn.close()
        self.conn, self.origin = None, None

    def fetch(self, url, start, end, total, path, stop):
        original = url
        for _ in range(6):
            parsed = urlsplit(url)
            if parsed.scheme not in ("http", "https") or not parsed.hostname:
                raise RangeError("unsupported download URL")
            proxies = getproxies()
            if (proxies.get(parsed.scheme) or proxies.get("all")) and not proxy_bypass(parsed.hostname):
                raise RuntimeError("HTTP backend requires a direct connection; use --backend curl for a proxy")
            origin = (parsed.scheme, parsed.hostname, parsed.port)
            if self.conn is None or self.origin != origin:
                self.close()
                if parsed.scheme == "https":
                    self.conn = http_client.HTTPSConnection(parsed.hostname, parsed.port,
                                                           timeout=self.timeout, context=self.context)
                else:
                    self.conn = http_client.HTTPConnection(parsed.hostname, parsed.port, timeout=self.timeout)
                self.origin = origin
            try:
                if self.conn.sock is None:
                    self.connections += 1
                self.requests += 1
                target = parsed.path or "/"
                if parsed.query:
                    target += "?" + parsed.query
                self.conn.request("GET", target, headers={
                    "User-Agent": UA_NETDISK, "Cookie": self.cookie,
                    "Range": f"bytes={start}-{end}", "Accept-Encoding": "identity",
                    "Connection": "keep-alive" if self.reuse else "close",
                })
                response = self.conn.getresponse()
                headers = {k.lower(): v for k, v in response.getheaders()}
                if response.status in (301, 302, 303, 307, 308):
                    target = urljoin(url, headers.get("location", ""))
                    self.close()
                    if target == url or not _trusted_redirect(original, target):
                        raise RangeError("unsafe or missing download redirect")
                    url = target
                    continue
                validate_range(response.status, headers, start, end, total)
                remaining = end - start + 1
                started = time.monotonic()
                with open(path, "ab") as f:
                    while remaining:
                        if stop.is_set():
                            raise RangeError("download cancelled")
                        if time.monotonic() - started > 180:
                            raise TimeoutError("range transfer timed out")
                        data = response.read1(min(64 * 1024, remaining))
                        if not data:
                            raise RangeError("range response ended early")
                        f.write(data)
                        remaining -= len(data)
                # Complete the HTTP message (including chunked trailers) before reuse.
                if response.read(1):
                    raise RangeError("range response contains excess data")
                response.close()
                if not self.reuse:
                    self.close()
                return
            except BaseException:
                self.close()
                raise
        raise RangeError("too many download redirects")


class CurlRangeClient:
    def __init__(self, creds, **_):
        self.creds = creds
        self.connections = 0
        self.requests = 0

    def close(self):
        pass

    def fetch(self, url, start, end, total, path, stop):
        body, header_path = path + ".response", path + ".headers"
        self.requests += 1
        self.connections += 1
        try:
            result = subprocess.run(
                [CURL, "-sS", "-L", "--max-redirs", "5", "--connect-timeout", "20",
                 "--max-time", "180", "--speed-time", "20", "--speed-limit", "1000",
                 "--max-filesize", str(end - start + 1),
                 "-A", UA_NETDISK, "-H", f"Cookie: BDUSS={self.creds['bduss']}",
                 "-H", "Accept-Encoding: identity", "-r", f"{start}-{end}",
                 "-D", header_path, "-o", body, "-w", "%{http_code}", url],
                capture_output=True)
            raw = b""
            if os.path.exists(header_path):
                with open(header_path, "rb") as f:
                    raw = f.read()
            blocks = [b for b in re.split(rb"\r?\n\r?\n", raw) if b.startswith(b"HTTP/")]
            headers = {}
            if blocks:
                for line in blocks[-1].decode("latin1").splitlines()[1:]:
                    if ":" in line:
                        k, v = line.split(":", 1)
                        headers[k.lower()] = v.strip()
            try:
                status = int(result.stdout.strip())
            except ValueError:
                status = 0
            validate_range(status, headers, start, end, total)
            size = os.path.getsize(body) if os.path.exists(body) else 0
            if not 0 < size <= end - start + 1 or result.returncode not in (0, 18, 28):
                raise RangeError(f"curl transfer failed (exit {result.returncode})")
            with open(body, "rb") as src, open(path, "ab") as dst:
                shutil.copyfileobj(src, dst)
            if size != end - start + 1:
                raise RangeError("range response ended early")
        finally:
            for name in (body, header_path):
                if os.path.exists(name):
                    os.remove(name)


def _file_hash(path, algorithm="sha256"):
    h = hashlib.new(algorithm)
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def _write_json_atomic(path, data):
    with open(path + ".tmp", "w", encoding="utf-8") as f:
        json.dump(data, f, sort_keys=True)
    os.replace(path + ".tmp", path)


class DownloadLock:
    """An OS lock is released after crashes; the lock file contains no credentials."""
    def __init__(self, path):
        self.path = path

    def __enter__(self):
        self.file = open(self.path, "a+b")
        try:
            if os.fstat(self.file.fileno()).st_size == 0:
                self.file.write(b"0")
                self.file.flush()
            self.file.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self.file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.file.close()
            raise RuntimeError("another download is using this output path") from None
        return self

    def __exit__(self, *_):
        if os.name == "nt":
            import msvcrt
            self.file.seek(0)
            msvcrt.locking(self.file.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(self.file, fcntl.LOCK_UN)
        self.file.close()


def download_parallel(creds: dict, urls, total: int, out_path: str, threads: int = 8,
                      *, backend="http", chunk_size=CHUNK, source_id=None,
                      expected_md5=None, reuse_connections=True, max_attempts=12,
                      refresh_urls=None):
    if total < 0 or chunk_size <= 0 or not 1 <= threads <= 32 or not urls or max_attempts < 1:
        raise ValueError("invalid file size, chunk size, thread count or URL list")
    if backend not in ("http", "curl"):
        raise ValueError("unknown download backend")
    if backend == "curl":
        need_curl()
    out_path = os.path.abspath(out_path)
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    cache = out_path + ".pandirect"
    # Hash the identity so neither signed URLs nor account/path metadata is persisted.
    identity = hashlib.sha256((source_id or json.dumps(urls)).encode()).hexdigest()
    spec = {"version": 1, "identity": identity, "total": total, "chunk_size": chunk_size}
    manifest_path = os.path.join(cache, "progress.json")
    n = (total + chunk_size - 1) // chunk_size
    started = time.monotonic()
    stats = {"backend": backend, "threads": threads, "chunk_size": chunk_size,
             "bytes_downloaded": 0, "bytes_received": 0, "bytes_resumed": 0, "retries": 0,
             "requests": 0, "connections": 0, "chunks": n, "url_refreshes": 0}
    url_lock = threading.Lock()
    url_state = {"urls": list(urls), "generation": 0}

    def refresh_if_stale(generation):
        if refresh_urls is None:
            return False
        # Only one worker refreshes a generation. Others adopt its result.
        with url_lock:
            if generation != url_state["generation"]:
                return True
            if stats["url_refreshes"] >= 2:
                return False
            fresh = list(refresh_urls())
            if not fresh:
                raise RuntimeError("download URL refresh returned no nodes")
            url_state["urls"] = fresh
            url_state["generation"] += 1
            stats["url_refreshes"] += 1
            return True
    with DownloadLock(out_path + ".pandirect.lock"):
        if os.path.exists(out_path):
            raise RuntimeError("output file already exists; choose another output path")
        os.makedirs(cache, exist_ok=True)
        manifest = dict(spec, completed={})
        if os.path.exists(manifest_path):
            try:
                with open(manifest_path, encoding="utf-8") as f:
                    manifest = json.load(f)
            except (OSError, ValueError):
                raise RuntimeError("resume metadata is damaged; use another output path") from None
            if not isinstance(manifest, dict) or not isinstance(manifest.get("completed"), dict):
                raise RuntimeError("resume metadata is damaged; use another output path")
            if any(manifest.get(k) != v for k, v in spec.items()):
                raise RuntimeError("resume data belongs to another file or chunk size; use another output path")
        _write_json_atomic(manifest_path, manifest)
        pending, completed = [], 0
        for i in range(n):
            path = os.path.join(cache, f"c_{i}")
            size = min(chunk_size, total - i * chunk_size)
            if (os.path.exists(path) and os.path.getsize(path) == size
                    and manifest["completed"].get(str(i)) == _file_hash(path)):
                stats["bytes_resumed"] += size
                completed += 1
            else:
                if os.path.exists(path):
                    os.remove(path)
                manifest["completed"].pop(str(i), None)
                pending.append(i)
        _write_json_atomic(manifest_path, manifest)
        print(f"downloading {total:,} bytes — {n} chunks x {threads} threads ({backend}); "
              f"resumed {stats['bytes_resumed']:,} bytes -> {out_path}")
        tasks, lock, stop = iter(pending), threading.Lock(), threading.Event()
        errors = []
        last_print = [time.monotonic()]

        def worker(worker_id):
            nonlocal completed
            client = (HTTPRangeClient if backend == "http" else CurlRangeClient)(
                creds, reuse=reuse_connections)
            try:
                while not stop.is_set():
                    with lock:
                        i = next(tasks, None)
                    if i is None:
                        return
                    base = i * chunk_size
                    end = min(base + chunk_size, total) - 1
                    want = end - base + 1
                    path = os.path.join(cache, f"c_{i}")
                    last_error = "unknown transfer error"
                    complete = False
                    for attempt in range(max_attempts):
                        if stop.is_set():
                            return
                        cur = os.path.getsize(path) if os.path.exists(path) else 0
                        refreshed = False
                        with url_lock:
                            nodes = url_state["urls"]
                            generation = url_state["generation"]
                            # Keep each worker on its node, enabling connection reuse.
                            url = nodes[(worker_id + attempt) % len(nodes)]
                        try:
                            client.fetch(url, base + cur, end, total, path, stop)
                            complete = os.path.getsize(path) == want
                        except (RangeError, OSError, http_client.HTTPException) as e:
                            last_error = str(e) if isinstance(e, RangeError) else type(e).__name__
                            if isinstance(e, RangeHTTPError) and e.status in (401, 403, 404, 410):
                                refreshed = refresh_if_stale(generation)
                                if refreshed:
                                    client.close()
                            # Only validated response prefixes can have been appended.
                        now = os.path.getsize(path) if os.path.exists(path) else 0
                        with lock:
                            stats["bytes_received"] += max(0, now - cur)
                        if complete:
                            break
                        # A full file after a framing error is not a completed range.
                        if now >= want:
                            os.remove(path)
                        if attempt + 1 < max_attempts:
                            with lock:
                                stats["retries"] += 1
                            if not refreshed and stop.wait(min(0.4 * 2 ** min(attempt, 4), 6.4)):
                                return
                    if not complete:
                        with lock:
                            errors.append(f"chunk {i}: {last_error}")
                        stop.set()
                        return
                    digest = _file_hash(path)
                    with lock:
                        manifest["completed"][str(i)] = digest
                        stats["bytes_downloaded"] += want
                        _write_json_atomic(manifest_path, manifest)
                        completed += 1
                        now = time.monotonic()
                        if now - last_print[0] >= 5 or completed == n:
                            speed = stats["bytes_downloaded"] / max(now - started, 1e-6) / 1048576
                            print(f"  [{completed}/{n}] {speed:.2f} MiB/s; retries {stats['retries']}")
                            last_print[0] = now
            finally:
                client.close()
                with lock:
                    stats["requests"] += client.requests
                    stats["connections"] += client.connections

        with ThreadPoolExecutor(max_workers=threads) as executor:
            futures = [executor.submit(worker, i) for i in range(min(threads, len(pending)))]
            try:
                for future in as_completed(futures):
                    future.result()
            except BaseException:
                stop.set()
                raise
        if errors:
            raise RuntimeError(errors[0] + f"; verified chunks retained in {cache}")
        stage = os.path.join(cache, "assembled")
        with open(stage, "wb") as dst:
            for i in range(n):
                with open(os.path.join(cache, f"c_{i}"), "rb") as src:
                    shutil.copyfileobj(src, dst)
        verify_output(stage, total, expected_md5=expected_md5)
        os.replace(stage, out_path)
        shutil.rmtree(cache)
    stats["seconds"] = time.monotonic() - started
    stats["mib_per_second"] = stats["bytes_downloaded"] / max(stats["seconds"], 1e-6) / 1048576
    print(f"downloaded in {stats['seconds']:.1f}s ({stats['mib_per_second']:.2f} MiB/s new data; "
          f"{stats['connections']} connections, {stats['requests']} requests)")
    return stats


def verify_output(path: str, expect: int = None, *, expected_md5=None) -> None:
    sz = os.path.getsize(path)
    if expect is not None and sz != expect:
        raise RuntimeError(f"size mismatch: got {sz:,}, expected {expect:,}")
    print(f"size check OK ({sz:,} bytes)")
    if expected_md5:
        if _file_hash(path, "md5").lower() != expected_md5.lower():
            raise RuntimeError("file MD5 does not match the remote metadata")
        print("MD5 check OK")
    with open(path, "rb") as f:
        head = f.read(4)
    if head == b"PK\x03\x04":
        import zipfile
        try:
            with zipfile.ZipFile(path) as z:
                bad = z.testzip()
        except Exception as e:
            raise RuntimeError(f"ZIP validation failed: {type(e).__name__}") from None
        if bad is not None:
            raise RuntimeError("ZIP CRC validation failed")
        print("zip CRC check OK (all entries)")


def unique_out(outdir: str, name: str) -> str:
    base, ext = os.path.splitext(name)
    p = os.path.join(outdir, name)
    i = 1
    while os.path.exists(p):
        p = os.path.join(outdir, f"{base} ({i}){ext}")
        i += 1
    return p


def own_file_metadata(creds, path):
    query = urlencode({"target": json.dumps([path], ensure_ascii=False), "dlink": 0,
                       "web": 1, "app_id": 250528, "clienttype": 0})
    data = jload(http("https://pan.baidu.com/api/filemetas?" + query,
                      headers=["Cookie: " + pan_cookie(creds), "User-Agent: " + UA_BROWSER]))
    items = (data or {}).get("info") or []
    if not data or data.get("errno") != 0 or len(items) != 1 or items[0].get("errno", 0):
        die("could not read file metadata for safe download/resume")
    meta = items[0]
    if meta.get("isdir") or not meta.get("fs_id") or meta.get("size") is None:
        die("download requires metadata for a regular file")
    return meta


def file_identity(creds, metadata):
    return json.dumps([creds["uid"], metadata["fs_id"], metadata.get("path"),
                       metadata["size"], metadata.get("server_mtime"), metadata.get("md5")])


def fetch_one(creds, urls, size, out_path, threads, print_urls, *,
              backend="http", chunk_size=CHUNK, metadata=None) -> None:
    if print_urls:
        for u in urls:
            print(u)
        print(f"# request with: User-Agent: {UA_NETDISK}  Cookie: BDUSS=<yours>", file=sys.stderr)
        return
    identity = None
    expected_md5 = None
    if metadata:
        identity = file_identity(creds, metadata)
        expected_md5 = metadata.get("md5")
        # Some responses do not provide an ordinary MD5; don't invent a checksum.
        if not expected_md5 or not re.fullmatch(r"[0-9a-fA-F]{32}", expected_md5):
            expected_md5 = None
    def refresh():
        fresh_meta = own_file_metadata(creds, metadata["path"])
        if file_identity(creds, fresh_meta) != identity:
            raise RuntimeError("remote file changed while downloading; cached chunks were retained")
        return locatedownload(creds, metadata["path"])

    download_parallel(creds, urls, size, out_path, threads, backend=backend,
                      chunk_size=chunk_size, source_id=identity, expected_md5=expected_md5,
                      refresh_urls=refresh if metadata and metadata.get("path") else None)


def cmd_get(args) -> None:
    creds = load_creds()
    if not creds:
        die(f"not logged in — run `pandirect.py login --phone <number>` first "
            f"(credentials expected at {CRED_FILE})")
    os.makedirs(args.outdir, exist_ok=True)

    if args.path:  # file already in the user's own netdisk
        urls = locatedownload(creds, args.path)
        metadata = own_file_metadata(creds, args.path) if not args.print_urls else None
        size = metadata["size"] if metadata else url_size(urls[0])
        if size is None:
            die("cannot determine download size")
        name = args.path.rstrip("/").split("/")[-1]
        out = unique_out(args.outdir, name or "file")
        fetch_one(creds, urls, size, out, args.threads, args.print_urls,
                  backend=args.backend, chunk_size=args.chunk_size * CHUNK, metadata=metadata)
        if not args.print_urls:
            print(f"saved: {out}")
        return

    if not args.url:
        die("a share url is required (or use --path for your own netdisk files)")
    share = resolve_share(args.url, args.pwd)
    try:
        if args.list:
            if not share["files"]:
                die("no files parsed from the share page")
            print(f"{'DIR' if False else 'TYPE':<5}{'SIZE':>12}  FS_ID  NAME")
            for f in share["files"]:
                print(f"{'dir' if f['isdir'] else 'file':<5}{f['size']:>12,}  "
                      f"{f['fs_id']}  {f['name']}")
            return
        files = [f for f in share["files"] if not f["isdir"]]
        if not files:
            die("no downloadable files in this share (folder shares are not "
                "supported yet — only individual files can be downloaded)")
        if any(f["isdir"] for f in share["files"]):
            print("note: folders in this share were skipped (folder downloads are not supported)", file=sys.stderr)
        print(f"transferring {len(files)} file(s) into your netdisk ({args.dest})…", file=sys.stderr)
        items = transfer(creds, share, [f["fs_id"] for f in files], args.dest)
        by_from = {it["from_fs_id"]: it for it in items}
        for f in files:
            it = by_from.get(f["fs_id"])
            if not it or not it.get("to"):
                die(f"transfer result missing for {f['name']}")
            urls = locatedownload(creds, it["to"])
            metadata = own_file_metadata(creds, it["to"]) if not args.print_urls else None
            size = metadata["size"] if metadata else (url_size(urls[0]) or f["size"])
            if size is None:
                die(f"cannot determine size for {f['name']}")
            out = unique_out(args.outdir, f["name"])
            fetch_one(creds, urls, size, out, args.threads, args.print_urls,
                      backend=args.backend, chunk_size=args.chunk_size * CHUNK, metadata=metadata)
            if not args.print_urls:
                print(f"saved: {out}")
    finally:
        shutil.rmtree(share["tmp"], ignore_errors=True)


# ------------------------------------------------------------------------ CLI

def main() -> None:
    p = argparse.ArgumentParser(prog="pandirect.py", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--version", action="version", version=VERSION)
    sub = p.add_subparsers(dest="cmd", required=True)

    pl = sub.add_parser("login", help="SMS login with your own account")
    pl.add_argument("--phone", help="phone number bound to the Baidu account")
    pl.add_argument("--code", help="6-digit SMS code received after the first call")

    sub.add_parser("whoami", help="show cached login status")

    pg = sub.add_parser("get", help="transfer + download a share, or fetch an own file")
    pg.add_argument("url", nargs="?", help="pan.baidu.com share url")
    pg.add_argument("-p", "--pwd", help="share extract code (提取码), if any")
    pg.add_argument("-o", "--outdir", default=".", help="output directory")
    pg.add_argument("--path", help="absolute netdisk path of a file you own")
    pg.add_argument("--dest", default="/", help="netdisk folder to transfer into")
    pg.add_argument("--list", action="store_true", help="list share files and exit")
    pg.add_argument("--print-urls", action="store_true",
                    help="print download urls (for aria2/IDM) instead of downloading")
    pg.add_argument("--threads", type=int, choices=range(1, 33), default=8, metavar="1..32",
                    help="parallel range threads (default: 8)")
    pg.add_argument("--backend", choices=("http", "curl"), default="http",
                    help="HTTP reuses connections; curl supports configured proxies")
    pg.add_argument("--chunk-size", type=int, choices=range(1, 65), default=1, metavar="MiB",
                    help="range size in MiB (default: 1; changing it cannot reuse old chunks)")

    args = p.parse_args()
    if args.cmd == "login":
        need_curl()
        cmd_login(args)
    elif args.cmd == "whoami":
        cmd_whoami(args)
    elif args.cmd == "get":
        if not args.path or args.backend == "curl":
            need_curl()
        try:
            cmd_get(args)
        except (RuntimeError, ValueError, OSError) as e:
            die(str(e))
        except KeyboardInterrupt:
            die("download interrupted; verified chunks have been retained for resume")


if __name__ == "__main__":
    main()
