#!/usr/bin/env python3
"""
Export a public ChatGPT share URL or saved share-page HTML to readable text.

The ChatGPT share page stores conversation data in a compact indexed React
Router payload. This CLI extracts that payload, resolves the references, and
emits Markdown, JSON, or plain text.
"""

from __future__ import annotations

import argparse
import ast
import contextlib
import datetime as dt
import json
import re
import signal
import sys
import urllib.error
import urllib.parse
import urllib.request
from functools import lru_cache
from pathlib import Path
from typing import Any


USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126 Safari/537.36"
)


class ExportError(RuntimeError):
    pass


@contextlib.contextmanager
def deadline(seconds: int):
    if not hasattr(signal, "SIGALRM"):
        yield
        return

    def raise_timeout(_signum: int, _frame: Any) -> None:
        raise TimeoutError(f"Timed out after {seconds} seconds")

    previous_handler = signal.getsignal(signal.SIGALRM)
    previous_timer = signal.setitimer(signal.ITIMER_REAL, seconds)
    signal.signal(signal.SIGALRM, raise_timeout)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous_handler)
        if previous_timer[0] > 0:
            signal.setitimer(signal.ITIMER_REAL, previous_timer[0], previous_timer[1])


def is_url(source: str) -> bool:
    parsed = urllib.parse.urlparse(source)
    return parsed.scheme in {"http", "https"}


def read_source(source: str, timeout: int) -> str:
    if is_url(source):
        req = urllib.request.Request(source, headers={"User-Agent": USER_AGENT})
        try:
            with deadline(timeout):
                with urllib.request.urlopen(req, timeout=timeout) as response:
                    encoding = response.headers.get_content_charset() or "utf-8"
                    return response.read().decode(encoding, errors="replace")
        except TimeoutError as exc:
            raise ExportError(str(exc)) from exc
        except urllib.error.URLError as exc:
            raise ExportError(f"Could not fetch URL: {exc}") from exc

    path = Path(source).expanduser()
    if not path.exists():
        raise ExportError(f"Source file does not exist: {path}")
    return path.read_text(encoding="utf-8", errors="replace")


def extract_enqueue_chunks(html: str) -> list[str]:
    chunks: list[str] = []
    pattern = re.compile(
        r"window\.__reactRouterContext\.streamController\.enqueue\("
        r"(?P<literal>\"(?:\\.|[^\"\\])*\")"
        r"\);",
        re.DOTALL,
    )

    for match in pattern.finditer(html):
        literal = match.group("literal")
        try:
            chunks.append(json.loads(literal))
        except json.JSONDecodeError:
            try:
                chunks.append(ast.literal_eval(literal))
            except (SyntaxError, ValueError) as exc:
                raise ExportError("Found a stream chunk but could not decode it.") from exc

    if not chunks:
        raise ExportError(
            "No ChatGPT shared-conversation payload found. "
            "The link may be private, expired, blocked, or require login."
        )

    return chunks


def load_indexed_payload(chunks: list[str]) -> list[Any]:
    for chunk in chunks:
        stripped = chunk.strip()
        if not stripped.startswith("["):
            continue
        try:
            payload = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if isinstance(payload, list) and payload:
            return payload

    raise ExportError("No JSON conversation payload found in stream chunks.")


def resolve_indexed_payload(payload: list[Any]) -> Any:
    resolving: set[int] = set()

    @lru_cache(maxsize=None)
    def resolve_index(index: int) -> Any:
        if index < 0:
            return None
        if index >= len(payload):
            raise ExportError(f"Payload reference points outside the payload: {index}")
        if index in resolving:
            return "<cycle>"

        resolving.add(index)
        try:
            return resolve_value(payload[index])
        finally:
            resolving.remove(index)

    def resolve_value(value: Any) -> Any:
        if isinstance(value, dict):
            resolved: dict[Any, Any] = {}
            for raw_key, raw_value in value.items():
                if (
                    isinstance(raw_key, str)
                    and raw_key.startswith("_")
                    and raw_key[1:].lstrip("-").isdigit()
                ):
                    key = resolve_index(int(raw_key[1:]))
                else:
                    key = raw_key

                val = resolve_index(raw_value) if isinstance(raw_value, int) else resolve_value(raw_value)
                resolved[key] = val
            return resolved

        if isinstance(value, list):
            return [
                resolve_index(item) if isinstance(item, int) else resolve_value(item)
                for item in value
            ]

        return value

    return resolve_index(0)


def find_shared_conversation(root: Any) -> dict[str, Any]:
    try:
        loader_data = root["loaderData"]
    except (TypeError, KeyError) as exc:
        raise ExportError("Payload did not contain loaderData.") from exc

    if not isinstance(loader_data, dict):
        raise ExportError("loaderData had an unexpected shape.")

    for route_data in loader_data.values():
        if not isinstance(route_data, dict) or "serverResponse" not in route_data:
            continue
        response = route_data["serverResponse"]
        if isinstance(response, dict) and isinstance(response.get("data"), dict):
            data = response["data"]
            if "linear_conversation" in data:
                return data

    raise ExportError("Could not find a shared conversation in the payload.")


def render_part(part: Any) -> str:
    if part is None:
        return ""
    if isinstance(part, str):
        return part
    if isinstance(part, dict):
        if isinstance(part.get("text"), str):
            return part["text"]
        if isinstance(part.get("content"), str):
            return part["content"]
        return json.dumps(part, ensure_ascii=False, sort_keys=True)
    return str(part)


def extract_messages(conversation: dict[str, Any], include_tools: bool) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = []
    nodes = conversation.get("linear_conversation") or []

    for node in nodes:
        if not isinstance(node, dict):
            continue
        message = node.get("message")
        if not isinstance(message, dict):
            continue

        author = message.get("author") or {}
        role = author.get("role") or author.get("name") or "unknown"
        if role == "tool" and not include_tools:
            continue

        content = message.get("content") or {}
        parts = content.get("parts") or []
        text = "\n".join(
            rendered for rendered in (render_part(part).strip() for part in parts) if rendered
        ).strip()
        if not text:
            continue

        messages.append(
            {
                "index": len(messages) + 1,
                "id": message.get("id"),
                "role": role,
                "content_type": content.get("content_type"),
                "created_at": message.get("create_time"),
                "updated_at": message.get("update_time"),
                "content": text,
            }
        )

    return messages


def format_timestamp(timestamp: Any) -> str | None:
    if not isinstance(timestamp, (int, float)):
        return None
    return (
        dt.datetime.fromtimestamp(timestamp, tz=dt.timezone.utc)
        .replace(microsecond=0)
        .isoformat()
    )


def role_label(role: str) -> str:
    return role.replace("_", " ").title()


def build_document(conversation: dict[str, Any], messages: list[dict[str, Any]], source: str | None) -> dict[str, Any]:
    return {
        "title": conversation.get("title") or "ChatGPT conversation",
        "source": source,
        "conversation_id": conversation.get("conversation_id"),
        "created_at": format_timestamp(conversation.get("create_time")),
        "updated_at": format_timestamp(conversation.get("update_time")),
        "message_count": len(messages),
        "messages": messages,
    }


def render_markdown(document: dict[str, Any]) -> str:
    lines: list[str] = [f"# {document['title']}", ""]
    if document.get("source"):
        lines.append(f"Source: {document['source']}")
    if document.get("conversation_id"):
        lines.append(f"Conversation ID: {document['conversation_id']}")
    if document.get("created_at"):
        lines.append(f"Created: {document['created_at']}")
    if document.get("updated_at"):
        lines.append(f"Updated: {document['updated_at']}")
    lines.append(f"Messages: {document['message_count']}")

    for message in document["messages"]:
        lines.extend(
            [
                "",
                "",
                f"## {message['index']}. {role_label(message['role'])}",
                "",
                message["content"],
            ]
        )

    lines.append("")
    return "\n".join(lines)


def render_text(document: dict[str, Any]) -> str:
    lines: list[str] = [document["title"], "=" * len(document["title"]), ""]
    for message in document["messages"]:
        lines.extend(
            [
                f"[{message['index']}] {role_label(message['role'])}",
                "-" * (len(str(message["index"])) + len(message["role"]) + 4),
                message["content"],
                "",
            ]
        )
    return "\n".join(lines)


def write_output(text: str, output: str | None) -> None:
    if output:
        Path(output).expanduser().write_text(text, encoding="utf-8")
        return
    sys.stdout.write(text)


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Export a public ChatGPT share URL or saved share-page HTML to Markdown, JSON, or text."
    )
    parser.add_argument("source", help="ChatGPT share URL or local HTML file path")
    parser.add_argument(
        "-f",
        "--format",
        choices=("markdown", "json", "text"),
        default="markdown",
        help="Output format. Default: markdown",
    )
    parser.add_argument("-o", "--output", help="Write output to this file instead of stdout")
    parser.add_argument(
        "--include-tools",
        action="store_true",
        help="Include tool/plugin messages when present. They are skipped by default.",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=30,
        help="Fetch timeout in seconds for URLs. Default: 30",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv or sys.argv[1:])

    try:
        html = read_source(args.source, args.timeout)
        chunks = extract_enqueue_chunks(html)
        payload = load_indexed_payload(chunks)
        root = resolve_indexed_payload(payload)
        conversation = find_shared_conversation(root)
        messages = extract_messages(conversation, include_tools=args.include_tools)
        document = build_document(
            conversation,
            messages,
            source=args.source if is_url(args.source) else str(Path(args.source).expanduser()),
        )

        if args.format == "json":
            output = json.dumps(document, ensure_ascii=False, indent=2) + "\n"
        elif args.format == "text":
            output = render_text(document)
        else:
            output = render_markdown(document)

        write_output(output, args.output)
        return 0
    except ExportError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
