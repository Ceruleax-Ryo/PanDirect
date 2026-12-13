# CLI reference

Run these commands from the [PanDirect](../README.md) repository or the extracted CLI package. In the installed skill directory, use `scripts/pandirect.py` in place of `pandirect.py`.

## Sign in

```sh
python pandirect.py login --phone "<number>"
python pandirect.py whoami
```

Enter the SMS code at the prompt. For automation, request a code with `login --phone "<number>" --non-interactive`, then repeat the command with `--code -` to read one line from stdin. A code passed directly as an argument may appear in shell history or process listings.

PanDirect stores the session in `~/.pandirect/credentials.json`. Delete this file to sign out locally. Set `PANDIRECT_CONFIG_DIR` to use a different configuration directory.

## Preview and select files

Use a share URL or an absolute path in your own netdisk. `--list` scans nested folders without transferring or downloading files.

```sh
python pandirect.py get "<share-url>" -p "<code>" --list
python pandirect.py get --path "/Reports" --include "*.pdf" --exclude "draft*" --list
```

```text
   1      2.0 MiB  docs/guide.pdf  (ID 8101)
   2     16.0 MiB  docs/slides.pdf  (ID 8102)
2 file(s), 18.0 MiB
```

**In a terminal**, omit `--list` and choose by row number. Enter `1,3-5` for a selection, `all` for every match or press Enter to cancel. Use `--lang zh` for Chinese selection prompts.

**In a script**, use the file IDs from the preview. The following command downloads the guide and preserves its relative path as `downloads/docs/guide.pdf`.

```sh
python pandirect.py get --path "/Reports" --select 8101 -o downloads/
```

Folders and multi-file shares require confirmation even when filters leave one match. `--all` confirms every current match, including files added since the preview.

| Option | Behavior |
| --- | --- |
| `-p`, `--pwd` | Supply a share extract code. Omit for open shares. |
| `--include` | Include files matching any supplied pattern. Repeat for multiple patterns. |
| `--exclude` | Exclude matches even if included. Repeat for multiple patterns. |
| `-o`, `--outdir` | Set the local output directory. Defaults to the current directory. |
| `--dest` | Choose a netdisk folder for shared files. Defaults to `/`. |

Patterns are case-sensitive. A pattern containing `/` matches the relative path. Other patterns match the filename. In Windows Git Bash, prefix commands using `--path` with `MSYS_NO_PATHCONV=1`.

## Resume and verify downloads

PanDirect downloads files sequentially using parallel connections for each file. It preserves existing output files and verifies size, remote MD5 when available and ZIP integrity where applicable.

To resume an interrupted download, keep the adjacent `<filename>.pandirect/` directory and repeat the command with the same file, output path and chunk size. For a batch, select only the unfinished file IDs. A `.pandirect.lock` file can remain after exit without an active lock.

For shares, PanDirect looks for a copy with the same size and remote content ID in the destination. With the default destination, it also checks the service’s resources folder. Resuming requires the same remote file identity. If PanDirect cannot verify a copy, check `transferred_to` or `reused_from` before retrying with `--path`. A different local filename will use a separate cache.

| Option | Default | Behavior |
| --- | --- | --- |
| `--threads` | `8` | Set 1–32 parallel connections per file. |
| `--chunk-size` | `1` | Set the range size in MiB. Larger ranges are experimental. |
| `--backend` | `http` | Reuse direct HTTP connections or select `curl` for proxy support. |

Set `PANDIRECT_CURL` to select a curl executable. Run `python pandirect.py get --help` for the full option list.

## Automate downloads

Add `--json` after a subcommand to disable prompts and write one JSON object to stdout. Diagnostics and progress go to stderr. `--non-interactive` disables prompts while keeping the usual text output.

```sh
python pandirect.py get --path "/Reports" --list --json
python pandirect.py get --path "/Reports" --select 8101 --json
```

When `requires_selection` is true, ask the user to choose from `files`. Keep IDs as strings to preserve precision. Check each entry in `results` for its `status`, `output` or `error`.

| Exit code | Meaning |
| --- | --- |
| `0` | Success. A login result of `sms_pending` still requires a code. |
| `1` | The request failed or every selected file failed. |
| `2` | Invalid arguments or unknown file ID. |
| `3` | Login required or session verification failed. |
| `4` | Selection required, cancelled or empty. |
| `5` | Some files failed. Retry only the failed entries. |
| `130` | Interrupted. |

## Test and build from source

```sh
python -m unittest discover -s tests -v
python tools/build.py
```

The build packages the root `pandirect.py` in both `dist/pandirect-skill.zip` and `dist/pandirect-cli.zip` and writes `dist/SHA256SUMS.txt`. For a bounded network benchmark, see `python tools/benchmark.py --help`.
