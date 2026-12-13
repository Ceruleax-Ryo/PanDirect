<h1 align="center">PanDirect</h1>

<p align="center">Download files and folders from Baidu Netdisk without the desktop client.</p>

<p align="center">
  <a href="https://github.com/Ceruleax-Ryo/PanDirect/releases/latest/download/pandirect-cli.zip">Download CLI</a>
  &nbsp;·&nbsp; <a href="https://github.com/Ceruleax-Ryo/PanDirect/blob/main/docs/cli.md">CLI reference</a>
  &nbsp;·&nbsp; <a href="#agent-skill">Agent skill</a>
  &nbsp;·&nbsp; <a href="https://github.com/Ceruleax-Ryo/PanDirect/releases/latest">Releases</a>
</p>

PanDirect is a single Python script. Preview a shared folder, select the files you need and resume interrupted downloads. You can also download files directly from your own netdisk.

## Quick start

Extract the CLI archive and open a terminal in the extracted directory. You’ll need Python 3.8+ and `curl` on your `PATH`. No third-party Python packages are required.

Sign in with your own Baidu account and enter the SMS code when prompted.

```sh
python pandirect.py login --phone "<number>"
```

Preview a share, then download your selection. Omit `-p` for open shares.

```sh
python pandirect.py get "<share-url>" -p "<code>" --list
python pandirect.py get "<share-url>" -p "<code>" -o downloads/
```

A single file downloads directly. For folders and multi-file shares, PanDirect asks which files to save. Previewing leaves your netdisk unchanged. Downloading a shared file creates a copy in your netdisk unless PanDirect can reuse an existing one.

## Working with folders

Filter a folder in your netdisk by filename. This example selects PDFs, skips names starting with `draft` and preserves relative paths.

```sh
python pandirect.py get --path "/Reports" --include "*.pdf" --exclude "draft*" -o downloads/
```

If a download stops, keep the adjacent `.pandirect/` directory and rerun the command for the unfinished files. PanDirect reuses verified chunks and checks each file before saving it.

## Agent skill

The optional [agent skill](https://github.com/Ceruleax-Ryo/PanDirect/releases/latest/download/pandirect-skill.zip) lets you ask an agent to preview a share, narrow the list and download the files you approve. Extract it into your agent’s skills directory. It uses the same script and saved login as the CLI.

---

[MIT License](LICENSE) · PanDirect is an independent project unaffiliated with Baidu. Your account’s speed and transfer limits apply.

Signing and endpoint code adapted from [BaiduPCS-Go](https://github.com/qjfoidnh/BaiduPCS-Go), with additional reference to [baiduwp-php](https://github.com/yuantuo666/baiduwp-php).
