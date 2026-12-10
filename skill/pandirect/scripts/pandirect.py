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
from urllib.parse import quote, urlencode

VERSION = "0.1.0"

UA_BROWSER = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36")
# Official Android client UA — the locatedownload channel checks it.
UA_NETDISK = ("netdisk;P2SP;3.0.0.8;netdisk;11.12.3;ANG-AN00;android-android;"
              "10.0;JSbridge4.4.0;jointBridge;1.1.0;")

STATICPAGE = "https%3A%2F%2Fpassport.baidu.com%2FpassApi%2Fhtml%2F_blank.html"
# locatedownload signing salt (re-implemented from BaiduPCS-Go, see README credits)
SIGN_SALT = b"ebrcUYiuxaZv2XGu7KIYKxUrqfnOfpDF"

CHUNK = 1024 * 1024  # 1 MB ranges: larger ranges get cut mid-flight on free tiers

CONFIG_DIR = os.path.join(os.path.expanduser("~"), ".pandirect")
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
    if shutil.which("curl") is None:
        die("curl not found on PATH (https://curl.se)")


# ---------------------------------------------------------------- HTTP layer

class Session:
    """Cookie-jar-backed HTTP session (Netscape jar via curl -b/-c)."""

    def __init__(self, jar: str):
        self.jar = jar

    def req(self, args, timeout: int = 30, headers=None, capture=None) -> bytes:
        cmd = ["curl", "-s", "-L", "--max-time", str(timeout),
               "-A", UA_BROWSER, "-b", self.jar, "-c", self.jar]
        for h in headers or []:
            cmd += ["-H", h]
        if capture:
            cmd += ["-D", capture]
        cmd += list(args)
        return subprocess.run(cmd, capture_output=True).stdout


def http(url: str, headers=None, post=None, capture=None, timeout: int = 30) -> bytes:
    """Single request without a cookie jar (auth via explicit Cookie header)."""
    cmd = ["curl", "-s", "-L", "--max-time", str(timeout)]
    for h in headers or []:
        cmd += ["-H", h]
    if capture:
        cmd += ["-D", capture]
    if post is not None:
        cmd += ["-X", "POST", "-H", "Content-Type: application/x-www-form-urlencoded",
                "--data", post]
    cmd.append(url)
    return subprocess.run(cmd, capture_output=True).stdout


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
    headers = open(hdrf, encoding="utf-8", errors="replace").read()
    m = re.search(r"BDUSS=([^;\s\r\n]+)", headers)
    if not m:
        die("login rejected — wrong SMS code or it expired (rerun login to resend)")
    st = re.search(r"STOKEN=([^;\s\r\n]+)", headers)
    return m.group(1), (st.group(1) if st else "")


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
        with open(CRED_FILE, "w", encoding="utf-8") as f:
            json.dump({"bduss": bduss, "stoken": stoken, "uid": uid,
                       "phone": phone, "saved_at": int(time.time())}, f)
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
            with open(CRED_FILE, "w", encoding="utf-8") as f:
                json.dump({"bduss": bduss, "stoken": stoken, "uid": uid,
                           "phone": phone, "saved_at": int(time.time())}, f)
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


def download_parallel(creds: dict, urls, total: int, out_path: str, threads: int = 8):
    tmpd = tempfile.mkdtemp(prefix="bpdl_dl_")
    n = (total + CHUNK - 1) // CHUNK
    print(f"downloading {total:,} bytes — {n} chunks x {threads} threads -> {out_path}")

    def fetch(i: int):
        base = i * CHUNK
        end = min(base + CHUNK, total) - 1
        want = end - base + 1
        cp = os.path.join(tmpd, f"c_{i}")
        for attempt in range(12):
            cur = os.path.getsize(cp) if os.path.exists(cp) else 0
            if cur >= want:
                return i, os.path.getsize(cp) == want
            part = cp + ".p"
            url = urls[(i + attempt) % len(urls)]
            r = subprocess.run(
                ["curl", "-s", "-L", "--max-time", "180",
                 "--speed-time", "20", "--speed-limit", "1000",
                 "-A", UA_NETDISK, "-H", f"Cookie: BDUSS={creds['bduss']}",
                 "-r", f"{base + cur}-{end}", "-o", part,
                 "-w", "%{http_code}", url],
                capture_output=True)
            code = (r.stdout or b"").decode().strip()
            psz = os.path.getsize(part) if os.path.exists(part) else 0
            accept = psz > 0 and (code == "206" or (code == "200" and cur == 0))
            if accept:
                with open(part, "rb") as p:
                    data = p.read(want - cur)
                with open(cp, "ab") as f:
                    f.write(data)
                os.remove(part)
                if os.path.getsize(cp) >= want:
                    return i, os.path.getsize(cp) == want
            elif os.path.exists(part):
                os.remove(part)
            time.sleep(0.4)
        return i, (os.path.getsize(cp) == want if os.path.exists(cp) else False)

    t0 = time.time()
    done, failed = 0, []
    try:
        with ThreadPoolExecutor(max_workers=threads) as ex:
            futs = [ex.submit(fetch, i) for i in range(n)]
            for fut in as_completed(futs):
                i, ok = fut.result()
                done += 1
                if not ok:
                    failed.append(i)
                if done % 10 == 0 or done == n:
                    spd = done * CHUNK / 1024 / 1024 / max(time.time() - t0, 1e-6)
                    eta = (n - done) * CHUNK / 1024 / 1024 / max(spd, 0.01)
                    print(f"  [{done}/{n}] {spd:.2f} MB/s  ETA {eta:.0f}s"
                          f"{'  FAILED:' + str(failed) if failed else ''}")
        if failed:
            die(f"chunks failed after retries: {failed[:10]}{' ...' if len(failed) > 10 else ''}")
        with open(out_path, "wb") as f:
            for i in range(n):
                with open(os.path.join(tmpd, f"c_{i}"), "rb") as c:
                    f.write(c.read())
    finally:
        shutil.rmtree(tmpd, ignore_errors=True)
    dt = time.time() - t0
    print(f"downloaded in {dt:.0f}s ({total / 1024 / 1024 / max(dt, 1e-6):.2f} MB/s average)")


def verify_output(path: str, expect: int = None) -> None:
    sz = os.path.getsize(path)
    if expect is not None and sz != expect:
        die(f"size mismatch: got {sz:,}, expected {expect:,}")
    print(f"size check OK ({sz:,} bytes)")
    with open(path, "rb") as f:
        head = f.read(4)
    if head[:4] == b"PK\x03\x04":
        try:
            import zipfile
            with zipfile.ZipFile(path) as z:
                bad = z.testzip()
            print("zip CRC check: " + ("OK (all entries)" if bad is None
                                        else f"CORRUPT entry {bad}"))
        except Exception as e:
            print(f"zip CRC check skipped: {e}")


def unique_out(outdir: str, name: str) -> str:
    base, ext = os.path.splitext(name)
    p = os.path.join(outdir, name)
    i = 1
    while os.path.exists(p):
        p = os.path.join(outdir, f"{base} ({i}){ext}")
        i += 1
    return p


def fetch_one(creds, urls, size, out_path, threads, print_urls) -> None:
    if print_urls:
        for u in urls:
            print(u)
        print(f"# request with: User-Agent: {UA_NETDISK}  Cookie: BDUSS=<yours>")
        return
    download_parallel(creds, urls, size, out_path, threads)
    verify_output(out_path, size)


def cmd_get(args) -> None:
    creds = load_creds()
    if not creds:
        die(f"not logged in — run `pandirect.py login --phone <number>` first "
            f"(credentials expected at {CRED_FILE})")
    os.makedirs(args.outdir, exist_ok=True)

    if args.path:  # file already in the user's own netdisk
        urls = locatedownload(creds, args.path)
        size = url_size(urls[0])
        if not size:
            die("node URL lacks a size param — cannot verify download")
        name = args.path.rstrip("/").split("/")[-1]
        out = unique_out(args.outdir, name or "file")
        fetch_one(creds, urls, size, out, args.threads, args.print_urls)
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
                "supported yet — v0.1 handles files only)")
        if any(f["isdir"] for f in share["files"]):
            print("note: folders in this share were skipped (unsupported in v0.1)")
        print(f"transferring {len(files)} file(s) into your netdisk ({args.dest})…")
        items = transfer(creds, share, [f["fs_id"] for f in files], args.dest)
        by_from = {it["from_fs_id"]: it for it in items}
        for f in files:
            it = by_from.get(f["fs_id"])
            if not it or not it.get("to"):
                die(f"transfer result missing for {f['name']}")
            urls = locatedownload(creds, it["to"])
            size = url_size(urls[0]) or f["size"]
            if not size:
                die(f"cannot determine size for {f['name']}")
            out = unique_out(args.outdir, f["name"])
            fetch_one(creds, urls, size, out, args.threads, args.print_urls)
            if not args.print_urls:
                print(f"saved: {out}")
    finally:
        shutil.rmtree(share["tmp"], ignore_errors=True)


# ------------------------------------------------------------------------ CLI

def main() -> None:
    need_curl()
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
    pg.add_argument("--threads", type=int, default=8, help="parallel range threads")

    args = p.parse_args()
    if args.cmd == "login":
        cmd_login(args)
    elif args.cmd == "whoami":
        cmd_whoami(args)
    elif args.cmd == "get":
        cmd_get(args)


if __name__ == "__main__":
    main()
