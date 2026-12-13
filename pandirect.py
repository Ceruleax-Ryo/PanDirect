#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
PanDirect — download Baidu Netdisk files from the command line.
Shared files are transferred into your own netdisk before downloading.
Preview folders and multi-file shares with get --list or select files interactively.
"""

from __future__ import annotations

import argparse
from contextlib import redirect_stdout
from fnmatch import fnmatchcase
import posixpath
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
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from urllib.parse import quote, unquote, urlencode, urljoin, urlsplit
from urllib.request import Request, urlopen, getproxies, proxy_bypass
from urllib.error import HTTPError, URLError

VERSION = "1.1.1"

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


class CliError(SystemExit):
    def __init__(self, message, code=1, **details):
        super().__init__(code)
        self.message = message
        self.details = details

    def __str__(self):
        return self.message


def die(msg, code=1, **details):
    raise CliError(msg, code, **details)


def need_curl() -> None:
    if shutil.which(CURL) is None:
        die("curl not found. Check PATH or set PANDIRECT_CURL.")


# ---------------------------------------------------------------- HTTP layer

class Session:
    """Cookie-jar-backed HTTP session (Netscape jar via curl -b/-c)."""

    def __init__(self, jar: str):
        self.jar = jar

    def req(self, args, timeout: int = 30, headers=None, login_body=None) -> bytes:
        cmd = [CURL, "-s", "-L", "--max-time", str(timeout),
               "-A", UA_BROWSER, "-b", self.jar]
        if login_body is None:
            cmd += ["-c", self.jar]
        else:
            # Final login request: keep the code off argv and response cookies off disk.
            cmd += ["--data-binary", "@-", "-D", "-", "-o", os.devnull]
        for h in headers or []:
            cmd += ["-H", h]
        return subprocess.run(cmd + list(args), input=login_body, capture_output=True).stdout


def http(url: str, headers=None, post=None, timeout: int = 30) -> bytes:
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
        die("Connection failed. Check the network, proxy and TLS settings.")
    with response:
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
        die("Could not start login. Try again later.")
    return d["data"]["token"]


def fresh_login_session() -> Session:
    os.makedirs(CONFIG_DIR, mode=0o700, exist_ok=True)
    with private_file(LOGIN_JAR):
        pass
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
        die("Could not send SMS. Check the phone number and daily SMS limit.")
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
    headers = s.req(["https://passport.baidu.com/v2/api/?login"], login_body=body.encode(),
                    headers=["Content-Type: application/x-www-form-urlencoded",
                             "Referer: https://passport.baidu.com/v2/?login&tpl=netdisk"]).decode("latin1")
    m = re.search(r"BDUSS=([^;\s]+)", headers)
    if not m:
        die("Invalid or expired SMS code. Check the code and try again.")
    st = re.search(r"STOKEN=([^;\s]+)", headers)
    bduss, stoken = m.group(1), (st.group(1) if st else "")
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


def private_file(path):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        if os.name == "posix":
            os.fchmod(fd, 0o600)
        return os.fdopen(fd, "w", encoding="utf-8")
    except BaseException:
        os.close(fd)
        raise


def save_creds(creds: dict) -> None:
    with private_file(CRED_FILE) as f:
        json.dump(creds, f)


def cmd_login(args):
    os.makedirs(CONFIG_DIR, mode=0o700, exist_ok=True)
    phone = (args.phone or "").strip()
    if not phone:
        die("Use --phone with the number linked to your account.", 2)

    def finish(session, code, token, gid):
        bduss, stoken = submit_sms(session, phone, code, token, gid)
        uid = get_uid(bduss, stoken)
        save_creds({"bduss": bduss, "stoken": stoken, "uid": uid,
                    "phone": phone, "saved_at": int(time.time())})
        os.remove(PENDING_FILE)
        print("Login successful. Session saved.")
        return {"status": "logged_in"}

    if args.code:
        try:
            with open(PENDING_FILE, encoding="utf-8") as f:
                p = json.load(f)
        except (OSError, ValueError):
            die("Run login --phone first to request a code.", 3)
        if p.get("phone") != phone or time.time() - p.get("ts", 0) > 600:
            die("Phone mismatch or expired SMS code. Start login again.", 3)
        code = sys.stdin.readline() if args.code == "-" else args.code
        if not code.strip():
            die("Missing verification code on stdin.", 2)
        return finish(Session(LOGIN_JAR), code.strip(), p["token"], p["gid"])

    # send a fresh code unless one was sent moments ago
    try:
        with open(PENDING_FILE, encoding="utf-8") as f:
            p = json.load(f)
        if p.get("phone") == phone and time.time() - p.get("ts", 0) < 600:
            print("SMS sent. Run login again with --code to finish.")
            return {"status": "sms_pending"}
    except (OSError, ValueError):
        pass

    s = fresh_login_session()
    gid = new_gid()
    tok = send_sms(s, phone, gid)
    with private_file(PENDING_FILE) as f:
        json.dump({"phone": phone, "token": tok, "gid": gid, "ts": time.time()}, f)

    if not args.non_interactive and sys.stdin.isatty():
        try:
            code = input("SMS sent. Enter the six-digit code: ").strip()
        except EOFError:
            code = ""
        if code:
            return finish(s, code, tok, gid)
    print("SMS sent. Run login again with --code to finish.")
    return {"status": "sms_pending"}


def require_account():
    creds = load_creds()
    if not creds:
        die("Not logged in. Run pandirect.py login --phone <number> first.", 3)
    return creds


def cmd_whoami(_args):
    creds = require_account()
    ck = (f"BDUSS={creds['bduss']}" +
          (f"; STOKEN={creds['stoken']}" if creds.get("stoken") else ""))
    d = jload(http("https://pan.baidu.com/rest/2.0/xpan/nas?method=uinfo"
                   "&clienttype=0&app_id=250528&web=1",
                   headers=["Cookie: " + ck, "User-Agent: " + UA_BROWSER]))
    if not isinstance(d, dict) or not d:
        die("Could not check session status. Check your connection and retry.")
    if d.get("errno", 0) != 0:
        die("Session verification failed. Log in again.", 3)
    print(f"Logged in as {d.get('name', '')}  uid={creds.get('uid')}")
    return {"status": "valid", "uid": str(creds.get("uid"))}


# ------------------------------------------------------------- share resolve

def share_code_from_url(url: str) -> str:
    m = re.search(r"pan\.baidu\.com/(?:s/([A-Za-z0-9_-]+)|share/init\?surl=([A-Za-z0-9_-]+))",
                  url or "")
    if not m:
        die("Unrecognized Baidu Netdisk share URL.", 2)
    return m.group(1) or m.group(2)


def resolve_share(share_url: str, pwd: str, tmp: str):
    full = share_code_from_url(share_url)
    surl = full[1:] if full.startswith("1") else full
    s = Session(os.path.join(tmp, "cookies"))
    s.req(["-o", os.devnull, "https://pan.baidu.com/"])  # BAIDUID

    if pwd:
        ok = False
        for cand in (surl, full):  # community convention: try stripped first
            u = (f"https://pan.baidu.com/share/verify?surl={cand}&t={ms()}"
                 "&channel=chunlei&web=1&app_id=250528&clienttype=0")
            d = jload(s.req(["-X", "POST", "--data", f"pwd={pwd}&vcode=", u],
                            headers=["Content-Type: application/x-www-form-urlencoded",
                                     f"Referer: https://pan.baidu.com/s/{full}"]))
            if d and d.get("errno") == 0:
                ok = True
                break
        if not ok:
            die("Share verification failed. Check the extract code and expiration date.")

    html = s.req([f"https://pan.baidu.com/s/{full}"],
                 headers=["Referer: https://pan.baidu.com/"]).decode("utf-8", "replace")

    def first(pat):
        m = re.search(pat, html)
        return m.group(1) if m else None

    shareid = first(r'"shareid"\s*:\s*"?(\d+)"?')
    share_uk = first(r'"share_uk"\s*:\s*"?(\d+)"?')
    if not shareid or not share_uk:
        if "share/init" in html or "提取码" in html:
            die("This share requires an extract code. Supply it with -p.")
        die("Could not read the share page. Check the link.")
    sekey = first(r'"currentSekey"\s*:\s*"([^"]+)"') \
        or cookie_from_jar(os.path.join(tmp, "cookies"), "BDCLND")
    if not sekey:
        die("Missing share details. Check the link and extract code.")
    return {"shareid": shareid, "uk": share_uk, "sekey": sekey,
            "referer": f"https://pan.baidu.com/s/{full}", "root": embedded_root(html)}


def embedded_root(html):
    """Use the share page only when it explicitly contains the complete root list."""
    match = re.search(r'"file_list"\s*:\s*', html)
    if match:
        try:
            data, _ = json.JSONDecoder().raw_decode(html, match.end())
            if isinstance(data, dict) and isinstance(data.get("list"), list):
                if data["list"] and int(data.get("total", -1)) == len(data["list"]):
                    return data["list"]
        except (ValueError, TypeError):
            pass
    return None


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
                   "from": share["uk"], "sekey": unquote(share["sekey"]),
                   "channel": "chunlei", "web": "1", "app_id": "250528",
                   "bdstoken": "", "clienttype": "0"})
    body = ("fsidlist=" + quote("[" + ",".join(str(i) for i in fs_ids) + "]")
            + "&path=" + quote(dest) + "&type=1")
    d = jload(http(f"https://pan.baidu.com/share/transfer?{q}", post=body,
                   headers=["User-Agent: " + UA_BROWSER,
                            "Cookie: " + pan_cookie(creds, share["sekey"]),
                            "Referer: https://pan.baidu.com/"]))
    if not isinstance(d, dict) or not isinstance(d.get("errno"), int):
        die("Unexpected transfer response. Check your netdisk before retrying.")
    if d["errno"] != 0:
        die(f"Transfer failed (errno={d['errno']}). Check your netdisk before retrying.")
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
        die("Could not get download URLs. Check your session and netdisk path.")
    urls = [u["url"] for u in d["urls"] if u.get("url")]
    if not urls:
        die("No download nodes available.")
    return urls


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


def progress_line(done, total, resumed, elapsed, retries):
    fraction = done / total if total else 1
    filled = int(fraction * 20)
    rate = max(0, done - resumed) / max(elapsed, 0.001)
    eta = "--:--:--"
    if rate or done == total:
        seconds = int((total - done) / rate) if rate else 0
        eta = f"{seconds // 3600:02}:{seconds // 60 % 60:02}:{seconds % 60:02}"
    return (f"[{'#' * filled}{'-' * (20 - filled)}] {fraction:6.1%}  "
            f"{format_size(rate)}/s  ETA {eta}  retries {retries}")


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
    journal_path = os.path.join(cache, "chunks.log")
    n = (total + chunk_size - 1) // chunk_size
    started = time.monotonic()
    stats = {"backend": backend, "threads": threads, "chunk_size": chunk_size,
             "bytes_downloaded": 0, "bytes_received": 0, "bytes_resumed": 0, "retries": 0,
             "requests": 0, "connections": 0, "chunks": n, "url_refreshes": 0}
    url_lock = threading.Lock()
    url_state = {"urls": list(urls), "generation": 0, "unproductive": 0}

    def refresh_if_stale(generation):
        if refresh_urls is None:
            return False
        # Only one worker refreshes a generation. Others adopt its result.
        with url_lock:
            if generation != url_state["generation"]:
                return True
            # Limit consecutive refreshes without a successful chunk, even on long downloads.
            if url_state["unproductive"] >= 2:
                return False
            fresh = list(refresh_urls())
            if not fresh:
                raise RuntimeError("download URL refresh returned no nodes")
            url_state["urls"] = fresh
            url_state["generation"] += 1
            url_state["unproductive"] += 1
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
            # Replay only against a matching snapshot. A torn last record is not committed.
            if os.path.exists(journal_path):
                with open(journal_path, "rb") as journal:
                    for line in journal:
                        record = re.fullmatch(rb"([0-9]{1,20}):([0-9a-f]{64})\n", line)
                        if record and int(record[1]) < n:
                            manifest["completed"][record[1].decode()] = record[2].decode()
        elif os.path.exists(journal_path):
            raise RuntimeError("missing resume metadata; use another output path")
        pending = []
        for i in range(n):
            path = os.path.join(cache, f"c_{i}")
            size = min(chunk_size, total - i * chunk_size)
            if (os.path.exists(path) and os.path.getsize(path) == size
                    and manifest["completed"].get(str(i)) == _file_hash(path)):
                stats["bytes_resumed"] += size
            else:
                if os.path.exists(path):
                    os.remove(path)
                manifest["completed"].pop(str(i), None)
                pending.append(i)
        # Checkpoint once per start, before truncating the replayed journal.
        _write_json_atomic(manifest_path, manifest)
        print(f"Downloading {format_size(total)} with {threads} threads ({backend}), resumed {format_size(stats['bytes_resumed'])}")
        tasks, lock, stop = iter(pending), threading.Lock(), threading.Event()
        errors = []
        active = {}

        def progress(final=False):
            with lock:
                done = stats["bytes_downloaded"] + stats["bytes_resumed"]
                # Also show partial blocks during long reads, even before the first chunk completes.
                for path, want in active.items():
                    try:
                        partial = os.path.getsize(path)
                    except OSError:
                        partial = 0
                    if backend == "curl":
                        try:
                            partial += os.path.getsize(path + ".response")
                        except OSError:
                            pass
                    done += min(want, partial)
                line = progress_line(done, total, stats["bytes_resumed"],
                                     time.monotonic() - started, stats["retries"])
            live = sys.stderr.isatty()
            print(("\r" if live else "") + line, end="\n" if final or not live else "",
                  file=sys.stderr, flush=True)

        def worker(worker_id):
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
                    with lock:
                        active[path] = want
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
                            if (attempt + 1 < max_attempts and isinstance(e, RangeHTTPError)
                                    and e.status in (401, 403, 404, 410)):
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
                    with url_lock:
                        if generation == url_state["generation"]:
                            url_state["unproductive"] = 0
                    with lock:
                        journal.write(f"{i}:{digest}\n".encode("ascii"))
                        journal.flush()
                        stats["bytes_downloaded"] += want
                        active.pop(path)
            finally:
                client.close()
                with lock:
                    stats["requests"] += client.requests
                    stats["connections"] += client.connections

        with open(journal_path, "wb") as journal, ThreadPoolExecutor(max_workers=threads) as executor:
            futures = {executor.submit(worker, i) for i in range(min(threads, len(pending)))}
            try:
                last_print = time.monotonic()
                interval = 0.5 if sys.stderr.isatty() else 5
                while futures:
                    finished, futures = wait(futures, timeout=interval, return_when=FIRST_COMPLETED)
                    for future in finished:
                        future.result()
                    if futures and time.monotonic() - last_print >= interval:
                        progress()
                        last_print = time.monotonic()
            except BaseException:
                stop.set()
                raise
        if errors:
            raise RuntimeError(errors[0] + f"; verified chunks retained in {cache}")
        progress(final=True)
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
    print(f"Finished in {stats['seconds']:.1f}s, average {stats['mib_per_second']:.2f} MiB/s")
    return stats


def verify_output(path: str, expect: int = None, *, expected_md5=None) -> None:
    sz = os.path.getsize(path)
    if expect is not None and sz != expect:
        raise RuntimeError(f"size mismatch: got {sz:,}, expected {expect:,}")
    print(f"Size verified ({sz:,} bytes)")
    if expected_md5:
        if _file_hash(path, "md5").lower() != expected_md5.lower():
            raise RuntimeError("file MD5 does not match the remote metadata")
        print("MD5 verified")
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


def file_metas(creds, paths):
    query = urlencode({"target": json.dumps(paths, ensure_ascii=False), "dlink": 0,
                       "web": 1, "app_id": 250528, "clienttype": 0})
    return jload(http("https://pan.baidu.com/api/filemetas?" + query,
                      headers=["Cookie: " + pan_cookie(creds), "User-Agent: " + UA_BROWSER]))


def own_file_metadata(creds, path, *, allow_dir=False, after_transfer=False):
    # A new transfer may not be visible yet. Never repeat the transfer itself.
    for delay in ((0, 0.5, 1.0) if after_transfer else (0,)):
        if delay:
            time.sleep(delay)
        data = file_metas(creds, [path])
        items = (data or {}).get("info") or []
        if not data or data.get("errno") != 0 or data.get("info") != []:
            break
    if not data or data.get("errno") != 0 or len(items) != 1 or items[0].get("errno", 0):
        die("Could not read file metadata. Check your netdisk path and session.")
    meta = items[0]
    if allow_dir and int(meta.get("isdir", 0)):
        return meta
    if int(meta.get("isdir", 0)) or not meta.get("fs_id") or meta.get("size") is None:
        die("Missing file size or ID.")
    return meta


def file_identity(creds, metadata):
    return json.dumps([creds["uid"], metadata["fs_id"], metadata.get("path"),
                       metadata["size"], metadata.get("server_mtime"), metadata.get("md5")])


def fetch_one(creds, urls, size, out_path, threads, print_urls, *,
              backend="http", chunk_size=CHUNK, metadata=None):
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

    return download_parallel(creds, urls, size, out_path, threads, backend=backend,
                      chunk_size=chunk_size, source_id=identity, expected_md5=expected_md5,
                      refresh_urls=refresh if metadata and metadata.get("path") else None)


# -------------------------------------------------------- discovery & selection

PAGE_SIZE = 100


def list_directory(creds, share, directory):
    """The share root has no dir. All other directories use their remote path."""
    query = {"web": 1, "app_id": 250528, "clienttype": 0, "order": "name",
             "desc": 0, "num": PAGE_SIZE, "page": 1}
    if share:
        if directory is None and share.get("root") is not None:
            yield from share["root"]
            return
        endpoint = "share/list"
        query.update(shareid=share["shareid"], uk=share["uk"], root=int(directory is None))
    else:
        endpoint = "api/list"
    if directory is not None:
        query["dir"] = directory
    headers = ["User-Agent: " + UA_BROWSER,
               "Referer: " + (share["referer"] if share else "https://pan.baidu.com/"),
               "Cookie: " + pan_cookie(creds, share["sekey"] if share else None)]
    while True:
        url = f"https://pan.baidu.com/{endpoint}?{urlencode(query)}"
        data = jload(http(url, headers=headers))
        if not isinstance(data, dict) or data.get("errno") != 0 or not isinstance(data.get("list"), list):
            errno = data.get("errno") if isinstance(data, dict) else None
            die(f"Could not list {directory or 'share root'} (errno={errno}). Check your link or session.")
        entries = data["list"]
        yield from entries
        more = data.get("has_more", data.get("hasmore"))
        has_next = bool(int(more)) if more is not None else len(entries) >= PAGE_SIZE
        if not entries or not has_next:
            return
        query["page"] += 1


def checked_name(name):
    if (not isinstance(name, str) or name in ("", ".", "..") or
            re.search(r'[\\/:\x00-\x1f\x7f]', name) or name.endswith((" ", ".")) or
            (os.name == "nt" and (re.search(r'[<>"|?*]', name) or
                                  re.match(r'(?i)^(con|prn|aux|nul|com\d|lpt\d)(\.|$)', name)))):
        die(f"Unsupported local file name {name!r}")
    return name


def file_entry(raw, path):
    return {"id": str(int(raw["fs_id"])), "path": path, "size": int(raw["size"])}


def discover(creds, share, path):
    """Keep relative display/output paths separate from the service's absolute paths."""
    if not share and path != "/":
        meta = own_file_metadata(creds, path, allow_dir=True)
        if not int(meta.get("isdir", 0)):
            return [file_entry(meta, checked_name(posixpath.basename(path)))], False
    directories = [(path, "")]
    files, seen = [], set()
    folder = not share
    while directories:
        directory, prefix = directories.pop()
        for raw in list_directory(creds, share, directory):
            key = int(raw["fs_id"])
            if key in seen:
                die("Repeated file ID. The directory may have changed. Preview it again.")
            seen.add(key)
            name = checked_name(raw.get("server_filename") or posixpath.basename(raw["path"]))
            relative = posixpath.join(prefix, name)
            if int(raw["isdir"]):
                folder = True
                remote = raw.get("path") or posixpath.join(directory or "/", name)
                directories.append((remote, relative))
            else:
                item = file_entry(raw, relative)
                if share and re.fullmatch(r"[0-9a-zA-Z]{32}", raw.get("md5") or ""):
                    item["content_id"] = raw["md5"]
                files.append(item)
    files.sort(key=lambda item: item["path"])
    return files, folder or len(files) > 1


def matches(path, patterns):
    return any(fnmatchcase(path if "/" in pattern else posixpath.basename(path), pattern)
               for pattern in patterns)


def format_size(size):
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if size < 1024 or unit == "TiB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{size} B"
        size /= 1024


def summary(files):
    return {"count": len(files), "bytes": sum(f["size"] for f in files)}


def show_files(files):
    for index, item in enumerate(files, 1):
        print(f"{index:>4}  {format_size(item['size']):>11}  {item['path']}  (ID {item['id']})")
    print(f"{len(files)} file(s), {format_size(summary(files)['bytes'])}")


def parse_numbers(text, count):
    if text.lower() == "all":
        return set(range(1, count + 1))
    numbers = set()
    for part in text.replace("，", ",").split(","):
        match = re.fullmatch(r"(\d+)(?:\s*-\s*(\d+))?", part.strip())
        if not match:
            raise ValueError("Enter numbers or ranges such as 1,3-5.")
        start, end = int(match[1]), int(match[2] or match[1])
        if not 1 <= start <= end <= count:
            raise ValueError(f"Use ascending ranges between 1 and {count}.")
        numbers.update(range(start, end + 1))
    return numbers


SELECTION_PROMPTS = {
    "en": {
        "select": "Select numbers (1,3-5), type all, or press Enter to cancel: ",
        "confirm": "Proceed to {action} {count} file(s) ({size})? [y/N] ",
        "cancel": "Cancelled.", "transfer": "transfer to {dest} and ",
        "urls": "print URLs for", "download": "download",
    },
    "zh": {
        "select": "输入序号（如 1,3-5），all 全选，回车取消：",
        "confirm": "确认{action} {count} 个文件（{size}）？[y/N] ",
        "cancel": "已取消。", "transfer": "转存到 {dest} 并",
        "urls": "获取下载链接", "download": "下载",
        "invalid": "请选择列表中的序号或范围，如 1,3-5。",
    },
}


def choose_files(args, files, needs_choice):
    if not files:
        die("No matching files.", 4, status="empty")
    if args.select:
        ids = {value.strip() for value in args.select.split(",")}
        if not ids.issubset({item["id"] for item in files}):
            die("Unknown file ID. Run --list again.", 2)
        return [item for item in files if item["id"] in ids]
    if args.all or not needs_choice:
        return files
    if not args.json:
        show_files(files)
    if args.non_interactive or not sys.stdin.isatty():
        die("Confirm your selection with --select ID,ID or --all for every match.", 4,
            status="selection_required", files=files, **summary(files))
    prompts = SELECTION_PROMPTS[args.lang]
    try:
        while True:
            text = input(prompts["select"]).strip()
            if not text or text.lower() == "q":
                die(prompts["cancel"], 4, status="cancelled")
            try:
                selected = parse_numbers(text, len(files))
                break
            except ValueError as exc:
                print(prompts.get("invalid", str(exc)), file=sys.stderr)
        chosen = [item for i, item in enumerate(files, 1) if i in selected]
        action = prompts["urls" if args.print_urls else "download"]
        if args.url:
            action = prompts["transfer"].format(dest=args.dest) + action
        size = format_size(summary(chosen)["bytes"])
        question = prompts["confirm"].format(action=action, count=len(chosen), size=size)
        if input(question).strip().lower() in ("y", "yes"):
            return chosen
    except EOFError:
        pass
    die(prompts["cancel"], 4, status="cancelled")


def output_path(outdir, relative):
    root = os.path.realpath(outdir)
    parts = [checked_name(part) for part in relative.split("/")]
    parent = os.path.realpath(os.path.join(root, *parts[:-1]))
    if os.path.commonpath([root, parent]) != root:
        die("Local subdirectory points outside the output directory.")
    return unique_out(parent, parts[-1])


def existing_copy(creds, item, dest, out):
    """Reuse verified content, preferring the exact remote identity of a partial download."""
    snapshot = out and os.path.join(out + ".pandirect", "progress.json")
    identity = None
    if snapshot and os.path.isdir(os.path.dirname(snapshot)):
        try:
            with open(snapshot, encoding="utf-8") as f:
                identity = json.load(f)["identity"]
            if not isinstance(identity, str) or not identity:
                raise ValueError
        except (OSError, ValueError, KeyError, TypeError):
            die("Could not verify partial download metadata. No transfer attempted.")
    if not item.get("content_id"):
        if identity:
            die("Cannot verify the share against the partial download. Resume with --path.")
        return None

    def matches_copy(meta):
        if (not meta.get("fs_id") or int(meta.get("isdir", 0)) or
                int(meta.get("size", -1)) != item["size"] or
                meta.get("md5") != item["content_id"]):
            return False
        return not identity or hashlib.sha256(file_identity(creds, meta).encode()).hexdigest() == identity

    name = posixpath.basename(item["path"])
    # The service may redirect transfers to its default resources folder.
    dest = posixpath.normpath(dest)
    folders = [dest, "/我的资源"] if dest == "/" else [dest]
    paths = [posixpath.join(folder, name) for folder in folders]
    data = file_metas(creds, paths)
    rows = (data or {}).get("info") or []
    if (not data or data.get("errno") not in (0, 12) or len(rows) != len(paths)
            or any(row.get("errno", 0) not in (0, -9) for row in rows)):
        die("Could not check existing copies. No transfer attempted.")
    found = [row for row in rows if not row.get("errno")]
    if (len({row.get("path") for row in found}) != len(found) or
            any(row.get("path") not in paths or not row.get("fs_id") or row.get("size") is None
                for row in found)):
        die("Could not check existing copies. No transfer attempted.")
    for row in found:
        if matches_copy(row):
            return row

    # A previous transfer may have been renamed after a collision.
    stem, ext = posixpath.splitext(name)
    numbered = re.compile(re.escape(stem) + r" ?\([0-9]+\)" + re.escape(ext))
    for row in found:
        folder = posixpath.dirname(row["path"])
        for candidate in list_directory(creds, None, folder):
            path = candidate["path"]
            if (posixpath.dirname(path) == folder and numbered.fullmatch(posixpath.basename(path))
                    and candidate.get("md5") == item["content_id"]):
                meta = own_file_metadata(creds, path)
                if matches_copy(meta):
                    return meta
    if identity:
        die("No matching remote copy for this partial download. Resume with --path.")
    return None


def run_batch(args, creds, share, files, directory):
    results = []
    for index, item in enumerate(files, 1):
        result = dict(item)
        results.append(result)
        print(f"[{index}/{len(files)}] {item['path']}", file=sys.stderr)
        try:
            out = output_path(args.outdir, item["path"]) if not args.print_urls else None
            meta = existing_copy(creds, item, args.dest, out) if share else None
            if meta:
                remote = meta["path"]
                result["reused_from"] = remote
                expected_id = meta["fs_id"]
                print(f"Reusing {remote}", file=sys.stderr)
            elif share:
                entries = transfer(creds, share, [int(item["id"])], args.dest)
                dest = next((x for x in entries if str(x["from_fs_id"]) == item["id"]), None)
                if not dest or not dest.get("to"):
                    die("Transfer result missing. Check your netdisk before retrying.")
                remote = dest["to"]
                result["transferred_to"] = remote
                print(f"Transferred to {remote}", file=sys.stderr)
                expected_id = dest.get("to_fs_id")
            else:
                remote = posixpath.join(args.path, item["path"]) if directory else args.path
                expected_id = item["id"]
            if meta is None:
                meta = own_file_metadata(creds, remote, after_transfer=bool(share))
            if (expected_id and str(meta["fs_id"]) != str(expected_id)) or int(meta["size"]) != item["size"]:
                die("File changed since preview. Run --list again.")
            urls = locatedownload(creds, remote)
            stats = fetch_one(creds, urls, item["size"], out, args.threads, args.print_urls,
                              backend=args.backend, chunk_size=args.chunk_size * CHUNK, metadata=meta)
            if args.print_urls:
                result["status"] = "urls_printed"
            else:
                result.update(status="saved", output=out, stats=stats)
                print(f"saved: {out}")
        except (CliError, RuntimeError, ValueError, OSError, http_client.HTTPException) as exc:
            result.update(status="failed", error=str(exc))
            print(f"Failed: {item['path']} · {exc}", file=sys.stderr)
    failed = sum(r["status"] == "failed" for r in results)
    report = dict(results=results, failed=failed, **summary(files))
    if failed:
        die(f"{failed} of {len(files)} task(s) failed.", 5 if failed < len(files) else 1, **report)
    print(f"Completed {len(files)} task(s).", file=sys.stderr)
    return report


def cmd_get(args):
    if bool(args.path) == bool(args.url) or (args.path and not args.path.startswith("/")):
        die("Provide a share URL or an absolute netdisk path with --path.", 2)
    if (args.list and (args.select or args.all or args.print_urls)) or (args.json and args.print_urls):
        die("Use --list alone for previews. --print-urls is incompatible with --json.", 2)
    if args.select is not None and not args.select.strip():
        die("--select requires file IDs.", 2)
    if args.path:
        args.path = posixpath.normpath(args.path)
    creds = require_account()
    if args.url or (args.backend == "curl" and not args.list):
        need_curl()
    with tempfile.TemporaryDirectory(prefix="pandirect-") as tmp:
        share = resolve_share(args.url, args.pwd, tmp) if args.url else None
        files, needs_choice = discover(creds, share, args.path)
        files = [item for item in files
                 if (not args.include or matches(item["path"], args.include))
                 and not matches(item["path"], args.exclude)]
        if args.list:
            if not args.json:
                show_files(files)
            return dict(files=files, requires_selection=needs_choice, **summary(files))
        with redirect_stdout(sys.stderr if args.print_urls else sys.stdout):
            chosen = choose_files(args, files, needs_choice)
        return run_batch(args, creds, share, chosen, directory=needs_choice and not share)


# ------------------------------------------------------------------------ CLI

class Parser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, allow_abbrev=False, **kwargs)

    def error(self, message):
        die(f"Invalid arguments: {message}", 2)


def build_parser():
    p = Parser(prog="pandirect.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--version", action="version", version=VERSION)
    sub = p.add_subparsers(dest="cmd", required=True)
    login = sub.add_parser("login", help="Log in with SMS")
    login.add_argument("--phone", required=True, help="Phone number linked to your Baidu account")
    login.add_argument("--code", help="SMS verification code (use - to read from stdin)")
    whoami = sub.add_parser("whoami", help="Check your session")
    get = sub.add_parser("get", help="Preview or download files and folders")
    for parser in (login, whoami, get):
        parser.add_argument("--json", action="store_true", help="Run without prompts and write one JSON object to stdout")
        parser.add_argument("--non-interactive", action="store_true", help="Never read terminal input")
    get.add_argument("url", nargs="?", help="Baidu Netdisk share URL")
    get.add_argument("-p", "--pwd", help="Share extract code")
    get.add_argument("--path", help="Absolute path in your netdisk")
    get.add_argument("-o", "--outdir", default=".", help="Local output directory (default current directory)")
    get.add_argument("--dest", default="/", help="Transfer destination in your netdisk (default /)")
    get.add_argument("--list", action="store_true", help="Preview files without transferring or downloading")
    get.add_argument("--lang", choices=tuple(SELECTION_PROMPTS), default="en",
                     help="Language for interactive selection prompts (default en)")
    get.add_argument("--include", action="append", default=[], metavar="GLOB", help="Include matching files (repeatable)")
    get.add_argument("--exclude", action="append", default=[], metavar="GLOB", help="Exclude matching files (repeatable)")
    selection = get.add_mutually_exclusive_group()
    selection.add_argument("--select", metavar="ID,ID", help="Confirm comma-separated file IDs from --list")
    selection.add_argument("--all", action="store_true", help="Confirm all matching files")
    get.add_argument("--print-urls", action="store_true", help="Print download URLs only (shares still require transfer)")
    get.add_argument("--threads", type=int, choices=range(1, 33), default=8, metavar="1..32",
                     help="Connections per file (default 8)")
    get.add_argument("--backend", choices=("http", "curl"), default="http", help="Use http by default or curl for proxy support")
    get.add_argument("--chunk-size", type=int, choices=range(1, 65), default=1, metavar="MiB",
                     help="Range size (default 1 MiB, keep unchanged for resume)")
    return p


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    as_json = "--json" in argv
    try:
        args = build_parser().parse_args(argv)
        args.non_interactive = args.non_interactive or args.json
        with redirect_stdout(sys.stderr if args.json else sys.stdout):
            if args.cmd == "login":
                need_curl()
                result = cmd_login(args)
            elif args.cmd == "whoami":
                result = cmd_whoami(args)
            else:
                result = cmd_get(args)
        if args.json:
            print(json.dumps({"ok": True, "code": 0, **result}, ensure_ascii=False))
        return 0
    except CliError as exc:
        code, message, details = exc.code, exc.message, exc.details
    except KeyboardInterrupt:
        code, message, details = 130, "Interrupted. Verified chunks are available for resume.", {}
    except (KeyError, TypeError, AttributeError, IndexError):
        code, message, details = 1, "Unexpected netdisk response. Preview the files again.", {}
    except (RuntimeError, ValueError, OSError, http_client.HTTPException) as exc:
        code, message, details = 1, str(exc), {}
    if as_json:
        print(json.dumps({"ok": False, "code": code, "error": message, **details}, ensure_ascii=False))
    else:
        print(message if code == 4 else f"Error: {message}", file=sys.stderr)
    return code


if __name__ == "__main__":
    sys.exit(main())
