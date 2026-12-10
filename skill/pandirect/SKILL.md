---
name: pandirect
description: Download files from Baidu Netdisk (百度网盘) share links without the official client or a browser, or fetch files from the user's own netdisk. Use when the user provides a pan.baidu.com share URL (often with a 提取码/extract code) and wants it downloaded, or asks to 下载/保存 a file from 百度网盘 by netdisk path. Triggers on: pan.baidu.com links, "百度网盘 下载", "网盘分享 提取码", "save this cloud-share link".
---

# Baidu Netdisk downloader (PanDirect)

`scripts/pandirect.py` (Python 3.8+, `curl` on PATH) downloads share links by
transferring the file into the user's OWN netdisk first, then fetching it
through the official client download channel. Uses only the user's own
account (SMS login) and official endpoints — no account pool, no parser
backend, no server component. Free-tier speed limits are NOT bypassed —
large downloads take a while at free speeds.

## Login (once per account; credentials cached in ~/.pandirect/)

1. Run `python scripts/pandirect.py whoami`. If it reports a valid session,
   skip to Download.
2. Otherwise ask the user for the phone number bound to their Baidu account.
3. Run `python scripts/pandirect.py login --phone <phone>` → prints `SMS sent`.
4. Ask the user for the 6-digit code from the SMS they just received
   (valid ~10 minutes; resend by re-running step 3). Never store or repeat
   the code back.
5. Run `python scripts/pandirect.py login --phone <phone> --code <code>`
   → prints `login OK`.

## Download

```
python scripts/pandirect.py get "<share_url>" -p <extract_code> -o <output_dir>
```

- No extract code on the share → omit `-p`.
- File already in the user's netdisk → use `--path "/netdisk/path/file"`.
- List a share without transferring anything → add `--list`.
- Folder shares are unsupported; tell the user, download the files it contains.
- Relay the final `saved: <path>` line to the user, plus any warnings.
- The default HTTP download backend reuses connections. Use `--backend curl`
  when a configured HTTP/HTTPS proxy is needed. `--threads` defaults to 8 and
  `--chunk-size` to 1 MiB; measure before increasing either.
- On failure, rerun the same command and output directory to reuse verified
  chunks. Keep `<filename>.pandirect/`; changing the file identity or chunk size
  requires a separate output path. A `.pandirect.lock` file may remain normally.
- ZIP/MD5 validation errors are failures. Do not report an unverified file as
  downloaded successfully.

## Rules

- User's OWN account only, low frequency — free accounts have monthly
  transfer quotas. Never batch many files in parallel.

## Common errors

| Message | Meaning / action |
|---|---|
| `login rejected` | wrong/expired SMS code — resend via step 3 |
| `senddpass` errno 50030–50035 | SMS daily cap — try later |
| verify errno `-12` / `105` | wrong extract code |
| transfer errno `12` | not logged in — re-login |
| transfer quota error | monthly free-account transfer quota exhausted |
| `31360 expire time out` | file not in the user's netdisk — retransfer |
| `31045` / `31326` on download | request assembly failed — tool bug, don't retry-loop |
