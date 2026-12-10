# PanDirect

Download [Baidu Netdisk](https://pan.baidu.com) share links from the command line — no official client, no browser, no third-party packages.

```
share URL → verify code → transfer to YOUR netdisk → SMS login → client channel (locatedownload) → parallel range download → verified file
```

## What this is — and is not

PanDirect is a small local client for **your own Baidu account** — not a download-sharing or parser service.

- **Your account, your codes.** Login needs the SMS code sent to *your* phone; shares need *their* extract codes — the same things you would type on the official page. There is no account pool, no shared credentials, no parser backend, and no server component: PanDirect runs entirely on your machine and talks only to Baidu's own endpoints.
- **Why it exists.** The official web client refuses downloads over 50 MB for free accounts and pushes users to install the desktop app. PanDirect speaks that app's own download channel, so people who cannot install it — headless machines, restricted environments, CLI-only workflows — get the capability the desktop app already provides. Nothing more.
- **No speed unlock.** Free accounts download at free speeds; paid speeds stay paid.
- **ToS note.** Any non-official client sits in a gray zone of Baidu's ToS, and aggressive automated use can get accounts restricted. Use it modestly; you are responsible for your account.

## Requirements

- Python ≥ 3.8 (stdlib only — no `pip install`)
- `curl` on PATH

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
  [10/200] 0.31 MB/s  ETA 617s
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

`--threads N` (default 8) sets parallel range connections.

## How it works

1. **Verify** — the extract code is exchanged for a `BDCLND` cookie (used as `sekey`).
2. **Transfer** — files are copied into your own netdisk via `/share/transfer`. Share-state dlinks are server-poisoned for guests and free accounts (`dstime` pinned 2 h in the past → `31360`); your own files get clean URLs.
3. **SMS login** — performed by the tool itself, not a browser: `HttpOnly` stops in-page JavaScript, not your own HTTP client. `BDUSS` arrives in the login response's `Set-Cookie`.
4. **locatedownload** — the official client channel (`clienttype=17`, `netdisk` UA, SHA1-signed request) yields fresh CDN nodes; the 50 MB web-download cap does not apply.
5. **Range download** — parallel 1 MB chunks with per-chunk resume; only `206` responses are accepted; stalled connections are dropped and retried.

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
| stall ~20 s | normal — stalled connections resume automatically |

Windows Git Bash: prefix commands with `MSYS_NO_PATHCONV=1` so `--path` values aren't mangled.

## Agent skill

[`skill/pandirect/`](skill/pandirect/) wraps this CLI as an agent skill (ZCode-style). Copy the folder into your agent's skills directory; it bundles its own copy of the script.

## License

[MIT](LICENSE) — not affiliated with Baidu. "Baidu Netdisk" and related marks belong to Baidu, Inc.
