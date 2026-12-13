---
name: pandirect
description: Preview, select and download Baidu Netdisk files from pan.baidu.com share links or paths in the user's own netdisk. Use when the user asks to list or download shared files, folders or selected items without the desktop client.
---

# PanDirect

Use `scripts/pandirect.py` from the installed skill directory. It requires Python 3.8+ and curl for share links. Use the user's own account. Account limits apply.

## Preview and confirm

1. Run `python scripts/pandirect.py whoami --json`. If login is required, have the user run `python scripts/pandirect.py login --phone <number>` in their own terminal. Keep verification codes and credentials out of chat.
2. Preview with `python scripts/pandirect.py get "<share-url>" -p <code> --list --json`. Omit `-p` for an open share. For personal files, replace the URL and code with `--path "/netdisk/path"`.
3. Show relative paths, sizes and the total. For long lists, summarize by folder or file type and offer to narrow the list with `--include` or `--exclude`.
4. If `requires_selection` is true, ask which files the user wants before transferring anything. Explain that downloading a share can create copies in their netdisk. Keep IDs as strings. Translate the user's choices into the exact IDs from `files`, never display positions.
5. Run the same query with `--select ID,ID -o "<output>" --json` in place of `--list --json`. Use `--all` only when the user explicitly confirms every match. If the list changes, preview again and ask about the changed selection.

## Report the outcome

Read one JSON object from stdout. Progress goes to stderr. Report each saved path and any failures. Exit 4 means selection is required, cancelled or empty. Exit 5 means some files failed. Inspect `results` before retrying and skip completed files.

For partial downloads, retry the original selected ID and output directory to preserve the local filename. If the remote copy cannot be verified, check `transferred_to` or `reused_from` before retrying with `--path`. Reuse the same local parent directory, filename and chunk size to resume verified chunks. Keep the adjacent `.pandirect/` directory. Never report a failed verification as a saved file.
