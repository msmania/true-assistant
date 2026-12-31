"""Long-term memory: markdown objects in an S3-compatible bucket (R2).

The bucket is the source of truth; nothing is cached locally. The agent
reaches it through the tools built by `build_server`.
"""

import asyncio
import re

import boto3
from botocore.exceptions import ClientError
from claude_agent_sdk import create_sdk_mcp_server, tool

INDEX_KEY = "index.md"
_KEY_RE = re.compile(r"^[A-Za-z0-9_\-]+(/[A-Za-z0-9_\-]+)*\.md$")


class MemoryStore:
    def __init__(self, client, bucket: str):
        self._s3 = client
        self._bucket = bucket

    @classmethod
    def from_config(cls, cfg) -> "MemoryStore":
        client = boto3.client(
            "s3",
            endpoint_url=cfg.r2_endpoint,
            aws_access_key_id=cfg.r2_access_key_id,
            aws_secret_access_key=cfg.r2_secret_access_key,
            region_name="auto",
        )
        return cls(client, cfg.r2_bucket)

    @staticmethod
    def check_key(key: str) -> str:
        if not _KEY_RE.match(key):
            raise ValueError(
                f"invalid memory path {key!r}: use names like 'topics/food.md' "
                "(letters, digits, '-', '_', '/' and a .md extension)"
            )
        return key

    def list(self) -> list[str]:
        keys: list[str] = []
        pages = self._s3.get_paginator("list_objects_v2").paginate(Bucket=self._bucket)
        for page in pages:
            keys += [o["Key"] for o in page.get("Contents", [])]
        return sorted(keys)

    def read(self, key: str) -> str | None:
        try:
            obj = self._s3.get_object(Bucket=self._bucket, Key=self.check_key(key))
        except ClientError as e:
            if e.response["Error"]["Code"] in ("NoSuchKey", "404"):
                return None
            raise
        return obj["Body"].read().decode("utf-8")

    def write(self, key: str, content: str) -> None:
        self._s3.put_object(
            Bucket=self._bucket,
            Key=self.check_key(key),
            Body=content.encode("utf-8"),
            ContentType="text/markdown; charset=utf-8",
        )

    def append(self, key: str, content: str) -> None:
        old = self.read(key)
        self.write(key, content if old is None else old.rstrip("\n") + "\n" + content)

    def delete(self, key: str) -> None:
        self._s3.delete_object(Bucket=self._bucket, Key=self.check_key(key))


def _text(text: str, is_error: bool = False) -> dict:
    return {"content": [{"type": "text", "text": text}], "is_error": is_error}


def build_server(store: MemoryStore, read_only: bool = False):
    """Expose the store to the agent as an in-process MCP server."""

    async def call(fn, *args):
        try:
            return await asyncio.to_thread(fn, *args)
        except ValueError as e:
            return e

    @tool("memory_list", "List the paths of all memory files.", {})
    async def memory_list(args):
        keys = await call(store.list)
        return _text("\n".join(keys) or "(memory is empty)")

    @tool("memory_read", "Read one memory file.", {"path": str})
    async def memory_read(args):
        out = await call(store.read, args["path"])
        if isinstance(out, ValueError):
            return _text(str(out), True)
        if out is None:
            return _text(f"{args['path']} does not exist", True)
        return _text(out)

    @tool(
        "memory_append",
        "Add text to the end of one memory file, creating it if needed. "
        "Existing content is kept. This is the normal way to save something.",
        {"path": str, "content": str},
    )
    async def memory_append(args):
        out = await call(store.append, args["path"], args["content"])
        if isinstance(out, ValueError):
            return _text(str(out), True)
        return _text(f"appended to {args['path']}")

    @tool(
        "memory_write",
        "Replace one memory file with the full content given. There is no undo: "
        "read the file first and carry over every line that is still true.",
        {"path": str, "content": str},
    )
    async def memory_write(args):
        out = await call(store.write, args["path"], args["content"])
        if isinstance(out, ValueError):
            return _text(str(out), True)
        return _text(f"wrote {args['path']}")

    @tool("memory_delete", "Delete one memory file.", {"path": str})
    async def memory_delete(args):
        out = await call(store.delete, args["path"])
        if isinstance(out, ValueError):
            return _text(str(out), True)
        return _text(f"deleted {args['path']}")

    tools = [memory_list, memory_read]
    if not read_only:
        tools += [memory_append, memory_write, memory_delete]
    return create_sdk_mcp_server("memory", tools=tools)
