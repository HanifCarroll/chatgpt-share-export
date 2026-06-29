# ChatGPT Share Export CLI

Convert a public ChatGPT shared-conversation link into readable Markdown, JSON, or plain text.

## Usage

```sh
./chatgpt-share-export.py "https://chatgpt.com/share/..." -o conversation.md
```

Formats:

```sh
./chatgpt-share-export.py "https://chatgpt.com/share/..." --format markdown
./chatgpt-share-export.py "https://chatgpt.com/share/..." --format json
./chatgpt-share-export.py "https://chatgpt.com/share/..." --format text
```

It also accepts saved HTML:

```sh
./chatgpt-share-export.py saved-share-page.html -o conversation.md
```

Tool/plugin messages are skipped by default:

```sh
./chatgpt-share-export.py "https://chatgpt.com/share/..." --include-tools
```

## Notes

- The script uses only Python standard-library modules.
- It works by decoding the compact indexed payload embedded in public ChatGPT share pages.
- It will fail if the share link is private, expired, blocked, or requires login.
