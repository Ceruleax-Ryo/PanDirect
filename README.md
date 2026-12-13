# PanDirect

Download files and folders from Baidu Netdisk with a single Python script. Pick the files you want, track progress and resume interrupted downloads. No desktop client or third-party Python packages required.

PanDirect uses your own account. Shared downloads reuse a matching file in your netdisk when possible. Otherwise, **a copy is saved to your netdisk**. Account speed and transfer limits still apply.

## Quick start

Use Python 3.8+ and `curl` on `PATH`. Run these commands from the project directory. Older releases may have fewer options.

```sh
python pandirect.py login --phone <number>
python pandirect.py whoami
python pandirect.py get "https://pan.baidu.com/s/<share-id>" -p <code> -o downloads/
python pandirect.py get --path "/Reports/summary.pdf" -o downloads/
```

Enter the SMS code when prompted. For automation, repeat `login` with `--code -` to read one line from stdin. Passing a code directly as an argument can expose it in shell history and process listings. Omit `-p` for shares without an extract code.

## Choose files

A single file downloads directly. Folders and multi-file shares require confirmation, even when filtering leaves one match. Use `--list` to preview without transferring or downloading anything.

```sh
python pandirect.py get --path "/Reports" --include "*.pdf" --exclude "draft*" --list
python pandirect.py get --path "/Reports" --include "*.pdf" --exclude "draft*"
```

```text
   1      2.0 MiB  docs/guide.pdf  (ID 8101)
   2     16.0 MiB  docs/slides.pdf  (ID 8102)
Select numbers (1,3-5), type all, or press Enter to cancel: 1
Proceed to download 1 file(s) (2.0 MiB)? [y/N] y
```

- At the prompt, enter row numbers or ranges. Press Enter to cancel. `--lang zh` enables Chinese selection prompts.
- On the command line, use `--select 8101,8102` with **file IDs** from a preview. `--all` confirms every current match.
- Repeat `--include` to match any pattern. `--exclude` takes priority. Patterns are case-sensitive and match filenames or relative paths if they contain `/`.
- Files download one at a time with parallel connections. Local folders keep their relative paths. `--dest` sets the netdisk folder for shared files (default `/`).

## Automation

Add `--json` after any subcommand for one JSON result on stdout. Progress goes to stderr. Both `--json` and `--non-interactive` disable prompts.

```sh
python pandirect.py get --path "/Reports" --list --json
python pandirect.py get --path "/Reports" --select 8101 --json
```

If `requires_selection` is true, ask the user to choose from `files`. Keep IDs as strings. Check `results` for each file's `status`, `output` or `error`.

| Exit | Meaning |
| --- | --- |
| `0` | Success. For login, `sms_pending` means a code is still required |
| `1` | Request failed or every file failed |
| `2` | Invalid arguments or unknown file ID |
| `3` | Login required or session verification failed |
| `4` | Selection required, cancelled or empty |
| `5` | Some files failed. Retry only those files |
| `130` | Interrupted |

## Resume and configuration

Keep `<filename>.pandirect/` next to the output file. Resume with the same remote file, local path and `--chunk-size` (default 1 MiB). For shares, rerun the original command to keep the local filename. PanDirect checks the destination and, for the default destination, the service’s resources folder. Reuse requires matching size and remote content ID. A partial download also requires the same remote file identity. If this check fails, use `--path` with the reported `transferred_to` or `reused_from` path. Existing files are preserved. The adjacent `.pandirect.lock` file can remain after exit without an active lock. Downloads are checked for size, available MD5 and applicable ZIP integrity.

The default HTTP backend reuses connections with `--threads 8`. Choose `--backend curl` for proxy support. Run `python pandirect.py get --help` for all options. In Windows Git Bash, prefix commands using `--path` with `MSYS_NO_PATHCONV=1`.

Delete `~/.pandirect/credentials.json` to remove the cached login. Set `PANDIRECT_CONFIG_DIR` to change the configuration directory or `PANDIRECT_CURL` to choose a curl executable.

## Development

```sh
python -m unittest discover -s tests -v
python tools/build.py
```

The build writes `dist/SHA256SUMS.txt` and packages the same `pandirect.py` in `dist/pandirect-cli.zip` and `dist/pandirect-skill.zip`. To install the agent skill, extract the latter into your agent's skills directory. Tests and developer tools stay out of both packages.

For an optional, bounded download benchmark, see `python tools/benchmark.py --help`.

## License and credits

[MIT](LICENSE). PanDirect is an unofficial client and is not affiliated with Baidu. Use your own account and follow the service terms. Signing and endpoint implementation adapted from [BaiduPCS-Go](https://github.com/qjfoidnh/BaiduPCS-Go), with additional reference to [baiduwp-php](https://github.com/yuantuo666/baiduwp-php).
