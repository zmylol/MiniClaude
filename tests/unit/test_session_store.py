from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import pytest

from mini_claude.core.session.model import Session
from mini_claude.core.session.store import SessionStore


# 功能：验证 SessionStore 初始化时自动创建 sessions 根目录
# 设计：传入 tmp_path 下不存在的目录，断言目录被创建，覆盖首次启动 daemon 的冷路径
def test_store_creates_root(tmp_path: Path) -> None:
    root = tmp_path / "sessions"
    SessionStore(root)
    assert root.exists()


# 功能：验证 session meta 写入后能完整读回
# 设计：构造含 run_ids 的 Session，经过 JSON 文件往返后断言字段保持，覆盖 meta.json 的持久化契约
def test_meta_roundtrip(tmp_path: Path) -> None:
    store = SessionStore(tmp_path)
    session = Session(
        id="sess-1",
        mode="chat",
        status="waiting_for_input",
        title="hello",
        created_at="t1",
        updated_at="t2",
        run_ids=["run-1"],
    )
    store.write_meta(session)
    loaded = store.read_meta("sess-1")
    assert loaded == session


# 功能：验证含 tool_use/tool_result block 的 thread 消息能按 Anthropic 格式读回
# 设计：追加 assistant tool_use 和 user tool_result，读取时应剥离 ts/run_id，只保留 API messages 所需字段
def test_thread_message_roundtrip_with_tool_blocks(tmp_path: Path) -> None:
    store = SessionStore(tmp_path)
    store.append_message("sess-1", "user", "read file")
    store.append_message(
        "sess-1",
        "assistant",
        [{"type": "tool_use", "id": "t1", "name": "read_file", "input": {"path": "x"}}],
        run_id="run-1",
    )
    store.append_message(
        "sess-1",
        "user",
        [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}],
        run_id="run-1",
    )

    messages = store.read_messages("sess-1")
    assert messages == [
        {"role": "user", "content": "read file"},
        {
            "role": "assistant",
            "content": [
                {"type": "tool_use", "id": "t1", "name": "read_file", "input": {"path": "x"}}
            ],
        },
        {
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}],
        },
    ]


# 功能：验证 thread 尾部孤儿 tool_use 会被裁掉
# 设计：构造一条未配对 tool_result 的 assistant tool_use，读取时只返回最后一次配平之前的消息，避免 API 报 messages.invalid
def test_read_messages_trims_orphan_tool_use_tail(tmp_path: Path) -> None:
    store = SessionStore(tmp_path)
    store.append_message("sess-1", "user", "hello")
    store.append_message(
        "sess-1",
        "assistant",
        [{"type": "tool_use", "id": "orphan", "name": "read_file", "input": {}}],
        run_id="run-1",
    )
    assert store.read_messages("sess-1") == [{"role": "user", "content": "hello"}]


# 功能：验证 notes.md 不存在时读为空，追加笔记后能读到内容和 run_id
# 设计：先读空状态再追加，覆盖 chat 第一轮前和 note_save 调用后的两个关键状态
def test_notes_read_and_append(tmp_path: Path) -> None:
    store = SessionStore(tmp_path)
    assert store.read_notes("sess-1") == ""
    store.append_note("sess-1", "Python 3.12", "run-1")
    notes = store.read_notes("sess-1")
    assert "Python 3.12" in notes
    assert "run-1" in notes


# 功能：压缩写入中断时读者仍可读取完整的原会话，未完成的新版本被清理。
# 设计：先写一条新消息，序列化下一条时模拟磁盘写满，同时从原路径读取会话。
def test_compaction_failure_keeps_readable_thread(tmp_path: Path) -> None:
    store = SessionStore(tmp_path)
    store.append_message("s", "user", "original")
    original = store.read_messages("s")
    observed = []

    # 在处理第二条消息时记录读者看到的版本，然后模拟写入异常。
    def fail_second_row(row: dict) -> dict:
        if row["role"] == "assistant":
            observed.extend(store.read_messages("s"))
            raise OSError("disk full")
        return row

    with patch("mini_claude.core.session.store.without_tool_images", side_effect=fail_second_row):
        with pytest.raises(OSError, match="disk full"):
            store.write_compacted("s", [
                {"role": "user", "content": "summary"}, {"role": "assistant", "content": "answer"}
            ])
    assert observed == original
    assert store.read_messages("s") == original
    assert [p.name for p in store.session_dir("s").iterdir()] == ["thread.jsonl"]


# 功能：同一秒内连续压缩两次，两个备份各自保留对应的前一版本。
# 设计：冻结墙钟并在两次替换间追加消息，按备份内容验证每次快照独立。
def test_each_compaction_preserves_a_distinct_backup(tmp_path: Path) -> None:
    store = SessionStore(tmp_path)
    store.append_message("s", "user", "original")
    with patch("mini_claude.core.session.store.datetime", wraps=datetime) as clock:
        clock.now.return_value = datetime(2026, 1, 1, tzinfo=UTC)
        store.write_compacted("s", [{"role": "user", "content": "first"}])
        store.append_message("s", "assistant", "after first")
        store.write_compacted("s", [{"role": "user", "content": "second"}])
    backups = sorted(
        [json.loads(line)["content"] for line in p.read_text().splitlines()]
        for p in store.session_dir("s").glob("thread_*.jsonl.bak")
    )
    assert backups == [["first", "after first"], ["original"]]
    assert store.read_messages("s") == [{"role": "user", "content": "second"}]


# 功能：发布新版本失败时保留原会话，重试不会读到临时内容。
# 设计：在备份写完后模拟原子替换失败，再取消故障重试同一操作。
def test_compaction_can_retry_failed_replace(tmp_path: Path) -> None:
    store = SessionStore(tmp_path)
    store.append_message("s", "user", "old")
    messages = [{"role": "user", "content": "new"}]
    with patch.object(Path, "replace", side_effect=OSError("replace failed")):
        with pytest.raises(OSError, match="replace failed"):
            store.write_compacted("s", messages)
    assert store.read_messages("s") == [{"role": "user", "content": "old"}]
    assert [p.name for p in store.session_dir("s").iterdir()] == ["thread.jsonl"]
    store.write_compacted("s", messages)
    assert store.read_messages("s") == messages
