# PanDirect

Download [Baidu Netdisk](https://pan.baidu.com) files from the command line using your own account. Supports parallel downloads, connection reuse, resumable transfers and file verification.

## Requirements

- Python 3.8+; no third-party Python packages.
- `curl` on PATH for SMS login, share links and the optional curl download backend.

Download and extract the latest [release](https://github.com/Ceruleax-Ryo/PanDirect/releases/latest), then run the commands below from the project directory.

## Quick start

Log in with the phone number linked to your Baidu account:

```sh
python pandirect.py login --phone <phone>
```

Enter the SMS code when prompted. In a non-interactive terminal, complete login with:

```sh
python pandirect.py login --phone <phone> --code <sms-code>
```

Download a shared file, or a file already in your netdisk:

```sh
python pandirect.py get "https://pan.baidu.com/s/<share-id>" -p <extract-code> -o downloads/
python pandirect.py get --path "/netdisk/path/file.zip" -o downloads/
```

Omit `-p` for shares without an extract code. Shared files are transferred into your own netdisk before downloading.

## Commands and options

| Command | Description |
|---|---|
| `whoami` | Check the cached login session |
| `get <url> --list` | List a share without transferring files |
| `get … --print-urls` | Print CDN URLs for an external downloader; the indicated User-Agent and your BDUSS cookie are also required |
| `get --help` | Show all download options |

| Option | Default | Description |
|---|---|---|
| `-o, --outdir` | Current directory | Local output directory |
| `--dest` | `/` | Netdisk destination for transferred shares |
| `--threads` | `8` | Parallel connections, from 1 to 32 |
| `--chunk-size` | `1` | Range size in MiB; larger values are experimental |
| `--backend` | `http` | Python HTTP with connection reuse; choose `curl` for proxy support |

## Resume and configuration

To resume a failed download, rerun the command with the same file, output directory and chunk size. Keep the adjacent `<filename>.pandirect/` directory: it stores verified, completed chunks. Thread count and backend may change between runs. The `.pandirect.lock` file can remain after exit without an active lock.

Files are published only after size, available remote MD5 and applicable ZIP checks pass. Existing output files are preserved.

Credentials are stored in `~/.pandirect/credentials.json`; delete it to log out. Set `PANDIRECT_CONFIG_DIR` to use another configuration directory, or `PANDIRECT_CURL` to select a curl executable.

On Windows Git Bash, prefix commands with `MSYS_NO_PATHCONV=1` when using `--path`.

## Limitations

- Individual files only; folders are skipped.
- Download speeds remain subject to account and service limits.
- The default HTTP download backend requires a direct connection. Use `--backend curl` with a proxy.
- This unofficial client is not affiliated with Baidu. Automated use may be restricted by the service; use your own account responsibly.

## Development

```sh
python -m unittest discover -s tests -v
python tools/benchmark.py --path "/netdisk/path/file.zip" --json benchmark.json
```

The benchmark compares connection reuse and concurrency using bounded range downloads. Defaults: up to 128 MiB of file data, a 30-second budget per case, plus any pending read timeout. Short samples do not establish sustained download speed. See `python tools/benchmark.py --help` for options.

To use PanDirect as an agent skill, copy [`skill/pandirect/`](skill/pandirect/) into your agent's skills directory.

## License and credits

[MIT](LICENSE). Signing and endpoint implementation adapted from [BaiduPCS-Go](https://github.com/qjfoidnh/BaiduPCS-Go); additional reference: [baiduwp-php](https://github.com/yuantuo666/baiduwp-php).
