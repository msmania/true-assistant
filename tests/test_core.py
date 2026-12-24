import asyncio

import pytest
from botocore.exceptions import ClientError

from assistant.bot import split_message
from assistant.memory import MemoryStore, build_server
from assistant.sessions import SessionMap


class FakeS3:
    def __init__(self):
        self.objects = {}

    def put_object(self, Bucket, Key, Body, ContentType):
        self.objects[Key] = Body

    def get_object(self, Bucket, Key):
        if Key not in self.objects:
            raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
        import io
        return {"Body": io.BytesIO(self.objects[Key])}

    def delete_object(self, Bucket, Key):
        self.objects.pop(Key, None)

    def get_paginator(self, name):
        objects = self.objects

        class P:
            def paginate(self, Bucket):
                yield {"Contents": [{"Key": k} for k in objects]}

        return P()


def test_store_roundtrip():
    s = MemoryStore(FakeS3(), "b")
    assert s.read("index.md") is None
    s.write("topics/food.md", "tea — 日本語")
    s.write("index.md", "x")
    assert s.read("topics/food.md") == "tea — 日本語"
    assert s.list() == ["index.md", "topics/food.md"]
    s.delete("topics/food.md")
    assert s.list() == ["index.md"]


@pytest.mark.parametrize("key", ["../x.md", "/a.md", "a.txt", "a//b.md", "a b.md", ""])
def test_store_rejects_bad_keys(key):
    with pytest.raises(ValueError):
        MemoryStore(FakeS3(), "b").write(key, "x")


def test_tools():
    store = MemoryStore(FakeS3(), "b")
    server = build_server(store)
    assert server["type"] == "sdk"
    from assistant import memory
    # call handlers through the store-facing tool objects
    tools = {}
    orig = memory.create_sdk_mcp_server
    memory.create_sdk_mcp_server = lambda name, tools=None: tools
    try:
        tools = {t.name: t.handler for t in build_server(store)}
    finally:
        memory.create_sdk_mcp_server = orig
    run = asyncio.run
    assert "empty" in run(tools["memory_list"]({}))["content"][0]["text"]
    assert not run(tools["memory_write"]({"path": "a.md", "content": "hi"}))["is_error"]
    assert run(tools["memory_read"]({"path": "a.md"}))["content"][0]["text"] == "hi"
    assert run(tools["memory_read"]({"path": "b.md"}))["is_error"]
    assert run(tools["memory_write"]({"path": "../a.md", "content": "x"}))["is_error"]
    assert not run(tools["memory_append"]({"path": "a.md", "content": "more"}))["is_error"]
    assert not run(tools["memory_append"]({"path": "new.md", "content": "first"}))["is_error"]
    assert store.read("a.md") == "hi\nmore" and store.read("new.md") == "first"
    store.delete("new.md")
    assert not run(tools["memory_delete"]({"path": "a.md"}))["is_error"]
    assert store.list() == []


def test_session_map(tmp_path):
    p = tmp_path / "sessions.json"
    m = SessionMap(p)
    assert m.get(1) is None
    m.set(1, "abc")
    assert SessionMap(p).get(1) == "abc"
    m.clear(1)
    assert SessionMap(p).get(1) is None


def test_split_message():
    assert split_message("hi") == ["hi"]
    assert split_message("") == []
    text = "\n".join(["x" * 50] * 100)
    chunks = split_message(text)
    assert all(len(c) <= 2000 for c in chunks)
    assert "\n".join(chunks) == text
    assert [len(c) for c in split_message("y" * 4500)] == [2000, 2000, 500]
