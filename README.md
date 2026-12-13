<h1 align="center">PanDirect</h1>

<p align="center">An agent skill and CLI for downloading files from Baidu Netdisk.</p>

<p align="center">
  <strong><a href="https://github.com/Ceruleax-Ryo/PanDirect/releases/latest/download/pandirect-skill.zip">Download the skill</a></strong>
  &nbsp;·&nbsp; <a href="https://github.com/Ceruleax-Ryo/PanDirect/releases/latest/download/pandirect-cli.zip">Download the CLI</a>
  &nbsp;·&nbsp; <a href="https://github.com/Ceruleax-Ryo/PanDirect/blob/main/docs/cli.md">CLI reference</a>
</p>

## Ask your agent

Give your agent a share link or a folder path. It can search nested folders, summarize the matches and ask which files to save.

> **You** · Find the PDFs in this share. Skip drafts and show me the sizes first.
>
> **Agent** · I found two PDFs. `guide.pdf` is 2 MiB and `slides.pdf` is 16 MiB. Which would you like to download?
>
> **You** · Just the guide, please. Save it in `downloads/`.
>
> **Agent** · Saved `downloads/guide.pdf`. The file passed verification.

Previewing a share leaves your netdisk unchanged. When you download a file, PanDirect reuses a matching copy in your account when possible. Otherwise, it saves a copy to your netdisk first.

## Install the skill

You need Python 3.8+ and `curl` on your `PATH`. No desktop client or third-party Python packages are required.

1. Extract `pandirect-skill.zip` into your agent’s skills directory.
2. Open a terminal in the extracted `pandirect/` folder and sign in with your own Baidu account.

```sh
python scripts/pandirect.py login --phone "<number>"
```

Enter the SMS code in your terminal. Keep it out of chat. You can now ask your agent to preview a share or browse a folder in your netdisk.

## Use the CLI

The CLI and skill share a saved login. Run these commands from the extracted CLI directory. Skip the first command if you are already signed in.

```sh
python pandirect.py login --phone "<number>"
python pandirect.py get "<share-url>" -p "<code>" --list
python pandirect.py get "<share-url>" -p "<code>" -o downloads/
```

Omit `-p` for open shares. A single file downloads directly. For folders and multi-file shares, choose files at the prompt. If a download stops, rerun the same command to resume verified chunks.

[Skill instructions](https://github.com/Ceruleax-Ryo/PanDirect/blob/main/skill/pandirect/SKILL.md) · [Releases and checksums](https://github.com/Ceruleax-Ryo/PanDirect/releases/latest)

---

[MIT License](LICENSE) · PanDirect is an independent project unaffiliated with Baidu. Your account’s speed and transfer limits apply.

Signing and endpoint code adapted from [BaiduPCS-Go](https://github.com/qjfoidnh/BaiduPCS-Go), with additional reference to [baiduwp-php](https://github.com/yuantuo666/baiduwp-php).
