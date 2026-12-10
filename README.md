# PanDirect

**Version 1.0.0**

Download [Baidu Netdisk](https://pan.baidu.com) share links from the command line — no official client, no browser, no third-party packages.

```
SMS login → share URL → verify code → transfer to YOUR netdisk → client channel (locatedownload) → parallel range download → verified file
```

## What this is — and is not

PanDirect is a small local client for **your own Baidu account** — not a download-sharing or parser service.

- **Your account, your codes.** Login needs the SMS code sent to *your* phone; shares need *their* extract codes — the same things you would type on the official page. There is no account pool, no shared credentials, no parser backend, and no server component: PanDirect runs entirely on your machine and talks only to Baidu's own endpoints.
- **Why it exists.** The official web client refuses downloads over 50 MB for free accounts and pushes users to install the desktop app. PanDirect speaks that app's own download channel, so people who cannot install it — headless machines, restricted environments, CLI-only workflows — get the capability the desktop app already provides. Nothing more.
- **No speed unlock.** Free accounts download at free speeds; paid speeds stay paid.
- **ToS note.** Any non-official client sits in a gray zone of Baidu's ToS, and aggressive automated use can get accounts restricted. Use it modestly; you are responsible for your account.

## Requirements

- Python ≥ 3.8 (stdlib only — no `pip install`)
- `curl` on PATH for SMS login, share resolution, or the optional curl download backend.
  Downloading an own-netdisk file (`--path`) and `whoami` use Python HTTP/TLS.

## Login (once per account)

```console
$ python pandirect.py login --phone 13800138000
SMS sent to 13800138000. Next: pandirect.py login --phone 13800138000 --code 482913

$ python pandirect.py login --phone 13800138000 --code 482913
login OK (uid=1234567890) — credentials cached at ~/.pandirect/credentials.json
```

Enter the 6-digit code from the SMS (valid ~10 min). In an interactive terminal the first command prompts for it directly. Credentials stay valid for months; check with `whoami`, log out by deleting the file.

## Download

```console
$ python pandirect.py get "https://pan.baidu.com/s/1AbCdEfGhIjKlMnOpQr" -p 1a2b -o downloads/
transferring 1 file(s) into your netdisk (/)…
downloading 209,715,200 bytes — 200 chunks x 8 threads
  [10/200] 0.31 MiB/s; retries 0
  …
size check OK (209,715,200 bytes)
saved: downloads/example.zip
```

Files are transferred into your netdisk first (`--dest` sets the folder; with the default `/`, Baidu lands them in `/我的资源/`) — that step is required, see [How it works](#how-it-works).

## Commands

| Command | Purpose |
|---|---|
| `login --phone <n>` | send the SMS code (prompts for it interactively) |
| `login --phone <n> --code <c>` | complete login |
| `whoami` | show cached login status |
| `get <url> [-p <code>] [-o dir]` | transfer + download a share |
| `get <url> --list` | list share files, transfer nothing |
| `get --path "/netdisk/path/file.zip"` | download a file already in your netdisk |
| `get … --print-urls` | print CDN URLs (for aria2/IDM) instead of downloading |

`--threads N` (1–32, default 8) sets parallel range connections.

`--backend http` (default) uses one persistent HTTP connection per worker, with
normal TLS certificate validation. This backend currently requires a direct
connection; use `--backend curl` when a configured HTTP/HTTPS proxy is required.
`--chunk-size N` chooses the range size in MiB (default 1). Larger ranges are
experimental: some nodes may terminate them early. More threads do not unlock
account-level speed limits.

Own-file metadata supplies the file size, remote identity and, when present,
MD5 checksum. All download responses must match the exact requested
`Content-Range`; a server ignoring Range is rejected instead of silently
producing an incorrect file.

Completed chunks are saved next to the destination in `<filename>.pandirect/`.
Run the same command again to resume. Cached chunks are SHA-256 checked before
reuse; remote file identity and chunk size must match. Incomplete chunks can
resume during the same run, but only completed, verified chunks survive a
restart. Changing thread count or backend is allowed when resuming; changing
chunk size requires another output directory (or explicitly removing the old
resume directory). The output is published only after size, available remote
MD5, and applicable ZIP checks pass. ZIP validation errors fail the download.
A tiny `<filename>.pandirect.lock` file remains for OS-managed process locking;
its mere presence does not mean a download is still active.

`PANDIRECT_CONFIG_DIR` overrides the credentials directory. `PANDIRECT_CURL`
selects a particular curl executable. Neither the resume metadata nor the
benchmark report contains account cookies or signed URLs.

## How it works

1. **Verify** — the extract code is exchanged for a `BDCLND` cookie (used as `sekey`).
2. **Transfer** — files are copied into your own netdisk via `/share/transfer`. Share-state dlinks are server-poisoned for guests and free accounts (`dstime` pinned 2 h in the past → `31360`); your own files get clean URLs.
3. **SMS login** — performed by the tool itself, not a browser: `HttpOnly` stops in-page JavaScript, not your own HTTP client. `BDUSS` arrives in the login response's `Set-Cookie`.
4. **locatedownload** — the official client channel (`clienttype=17`, `netdisk` UA, SHA1-signed request) yields fresh CDN nodes; the 50 MB web-download cap does not apply.
5. **Range download** — parallel 1 MiB chunks by default, persistent connections and verified-chunk resume; only exact `206` ranges are accepted. Failed requests are retried with backoff and node rotation. HTTP 401/403/404/410 responses trigger at most two coordinated URL refreshes per download; the remote file identity is checked again before refreshing so changed files cannot be mixed into an existing task.

Signing recipe and endpoints re-implemented in Python from [BaiduPCS-Go](https://github.com/qjfoidnh/BaiduPCS-Go); see also [baiduwp-php](https://github.com/yuantuo666/baiduwp-php).

## Troubleshooting

| Error | Meaning |
|---|---|
| `getapi` 302 | missing `staticpage` param or rate-limited BAIDUID — wait and retry |
| `senddpass` `50030`–`50035` | SMS daily cap for this number — try later |
| `login rejected` | wrong/expired code — rerun `login` to resend |
| verify errno `-12` / `105` | wrong extract code |
| transfer errno `12` | not logged in; free accounts also have monthly transfer quotas |
| `31360 expire time out` | poisoned/stale dlink — file not in your netdisk |
| `31045 user not exists` | BDUSS cookie missing on the download request |
| `31326 hitcode:…` | non-`netdisk` User-Agent on the CDN request |
| stall ~20 s | the HTTP backend times out stalled socket reads and retries; the curl backend uses its low-speed threshold |

Windows Git Bash: prefix commands with `MSYS_NO_PATHCONV=1` so `--path` values aren't mangled.

## Testing and measuring throughput

```console
python -m unittest discover -s tests -v
python tools/benchmark.py --path "/netdisk/path/file.zip" --sample-mib 16 --rounds 2 --json benchmark.json
```

The benchmark downloads bounded ranges from one already-owned file, sequentially
compares 1/4/8 workers and 4-worker fresh versus reused connections, then reverses
case order in the second round. Each case has a 30-second transfer budget
(`--max-seconds`), plus at most a socket-read timeout to stop.
`--chunk-kib` allows testing smaller ranges without changing production defaults. It checks that sampled content is consistent.
It does not transfer shares or modify remote files. Default traffic is at most 128 MiB
plus metadata requests (less for small files or when time budgets are reached). The fresh-connection control uses
Python HTTP, **not** the historical curl implementation. Repeated ranges may
benefit from CDN caches; short samples cannot establish sustained account limits.

Tests cover ignored ranges, mismatched response headers, interrupted reads,
cross-run resume, corrupt cached chunks, MD5 and ZIP verification, keep-alive,
concurrent output locking, coordinated URL refresh, changed remote files, and the curl fallback against a local HTTP server.

## Agent skill

[`skill/pandirect/`](skill/pandirect/) wraps this CLI as an agent skill (ZCode-style). Copy the folder into your agent's skills directory; it bundles its own copy of the script.

## License

[MIT](LICENSE) — not affiliated with Baidu. "Baidu Netdisk" and related marks belong to Baidu, Inc.
