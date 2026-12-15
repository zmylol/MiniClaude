import base64
import json
from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from PIL import Image
from pydantic import ValidationError

from mini_claude.core.config import MiniConfig
from mini_claude.core.runner import AgentRunner
from mini_claude.core.task.manager import TaskManager
from mini_claude.core.tools.builtin import read_window
from mini_claude.core.tools.builtin.read_window import ReadWindowParams, ReadWindowTool


# 生成指定大小的灰度 PNG。
def grayscale_png(width: int, height: int) -> bytes:
    out = BytesIO()
    Image.new("L", (width, height)).save(out, format="PNG")
    return out.getvalue()


PNG = grayscale_png(1, 1)


# 按 Peekaboo 的 JSON 协议构造同一应用的窗口清单。
def inventory(*titles: str, completeness: str = "complete") -> bytes:
    rows = [{"window_title": title, "window_id": i} for i, title in enumerate(titles, 1)]
    rows.append({"window_id": 99})  # 清单也可能包含无标题的窗口。
    owner = {"app_name": "TextEdit", "pid": 42, "bundle_id": "com.apple.TextEdit"}
    return json.dumps({"data": {
        "target_application_info": owner, "windows": rows, "inventory_completeness": completeness,
    }}).encode()


@pytest.mark.parametrize("app,completeness", [("TextEdit", "complete"), ("com.apple.TextEdit", "partial")])
# 功能：按应用名或标识读取标题完全匹配的窗口，保留末尾空格。
# 设计：清单含相似及无标题窗口，分别使用完整和部分清单核对实际截图参数和图像。
async def test_reads_only_named_window_and_returns_its_png(monkeypatch, app, completeness):
    command = AsyncMock(side_effect=[inventory("Draft", "Draft ", completeness=completeness), PNG])
    monkeypatch.setattr(read_window, "_peekaboo", command)
    result = await ReadWindowTool().invoke({"app": app, "window_title": "Draft "})
    assert not result.is_error
    assert command.await_args_list[0].args == ("window", "list", "--app", app, "--json")
    args = command.await_args_list[1].args
    assert args[:7] == ("see", "--mode", "window", "--pid", "42", "--window-id", "2")
    assert args[-2:] == ("--path", "-")
    assert result.content_blocks[0]["source"] == {
        "type": "base64", "media_type": "image/png", "data": base64.b64encode(PNG).decode()
    }
    assert "'Draft '" in result.content
    assert "iVBOR" not in result.content


@pytest.mark.parametrize("app,titles", [
    ("Text", ("Draft",)), ("TextEdit", ("Draft copy",)), ("TextEdit", ("Draft", "Draft")),
])
# 功能：应用名称不匹配、标题不完整或重名时拒绝截图。
# 设计：固定返回看似接近的枚举结果，断言程序只读取了清单。
async def test_missing_or_ambiguous_target_does_not_capture(monkeypatch, app, titles):
    command = AsyncMock(return_value=inventory(*titles, completeness="partial"))
    monkeypatch.setattr(read_window, "_peekaboo", command)
    result = await ReadWindowTool().invoke({"app": app, "window_title": "Draft"})
    assert result.is_error
    assert command.await_count == 1


@pytest.mark.parametrize("key", ["app", "window_title"])
# 功能：空白应用名或标题在请求授权前校验失败。
# 设计：直接验证工具参数模型，覆盖纯空白值。
def test_blank_window_selector_is_invalid(key):
    params = {"app": "TextEdit", "window_title": "Draft", key: " \t "}
    with pytest.raises(ValidationError):
        ReadWindowParams.model_validate(params)


@pytest.mark.parametrize("bad_png", [
    b"unexpected private stdout", PNG[:8], PNG[:-1], PNG[:33] + PNG[-12:],
    PNG[:-13] + bytes([PNG[-13] ^ 1]) + PNG[-12:],
], ids=["text", "signature-only", "truncated", "no-pixels", "bad-checksum"])
# 功能：拒绝不完整或数据损坏的 PNG，模型只收到工具错误。
# 设计：分别截断文件、移除像素数据或破坏其校验和，检查错误不会回显私有内容。
async def test_bad_image_is_not_sent_to_the_model(monkeypatch, bad_png):
    command = AsyncMock(side_effect=[inventory("Draft"), bad_png])
    monkeypatch.setattr(read_window, "_peekaboo", command)
    result = await ReadWindowTool().invoke({"app": "TextEdit", "window_title": "Draft"})
    assert result.is_error
    assert result.content_blocks is None
    assert "private" not in result.content


@pytest.mark.parametrize("width,height,accepted", [(8192, 1, True), (8193, 1, False), (1, 8193, False)])
# 功能：单边超过模型像素上限时返回可恢复错误。
# 设计：使用体积很小的窄长 PNG，让尺寸上限与文件大小上限独立取值。
def test_image_dimensions(width, height, accepted):
    error = read_window._png_error(grayscale_png(width, height))
    if accepted:
        assert error is None
    else:
        assert error and "8192" in error


@pytest.mark.parametrize("offset,expected_error", [(0, False), (-1, True)])
# 功能：图片恰好达到限制时接受，超出限制时返回可读错误。
# 设计：缩小大小阈值，用同一张小图片验证边界并避免分配大缓冲区。
def test_image_size_limit(monkeypatch, offset, expected_error):
    monkeypatch.setattr(read_window, "_MAX_PNG_BYTES", len(PNG) + offset)
    assert (read_window._png_error(PNG) is not None) == expected_error


@pytest.mark.parametrize("diagnostic,expected", [
    ("Unknown capture error.", "Peekaboo see failed"),
    ("Screen capture is unavailable while the macOS GUI session is locked.", "Unlock the Mac"),
])
# 功能：锁屏时提示解锁，其他截图错误保留通用诊断，两种情况都隐藏 stderr 的私有内容。
# 设计：启动会返回真实窗口清单的测试命令，仅在截图阶段输出标记和诊断并失败。
async def test_capture_command_failure_omits_unrelated_window_data(
    monkeypatch, tmp_path: Path, diagnostic, expected,
):
    binary = tmp_path / "peekaboo"
    binary.write_text(
        "#!/bin/sh\n"
        f"if [ \"$1\" = window ]; then echo '{inventory('Draft').decode()}'; exit 0; fi\n"
        f"echo 'private diagnostics: {diagnostic} private details' >&2\nexit 1\n"
    )
    binary.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path))
    result = await ReadWindowTool().invoke({"app": "TextEdit", "window_title": "Draft"})
    assert result.is_error
    assert result.error_type == "tool_error"
    assert expected in result.content
    assert "private" not in result.content
    assert result.content_blocks is None


# 功能：桌面工具只在 macOS 上安装了 Peekaboo 且符合当前工具名单时注册。
# 设计：通过守护进程使用的注册入口变更平台、可执行程序和白名单，覆盖正常入口。
def test_runner_registers_available_read_window(monkeypatch, tmp_path):
    runner = AgentRunner(MiniConfig())
    tasks = TaskManager(tmp_path)
    monkeypatch.setattr("mini_claude.core.runner.sys.platform", "darwin")
    monkeypatch.setattr("mini_claude.core.runner.shutil.which", lambda name: "/bin/peekaboo")
    assert isinstance(runner._build_registry(tasks).get("read_window"), ReadWindowTool)
    assert runner._build_registry(tasks, tool_whitelist=["read_file"]).get("read_window") is None
    monkeypatch.setattr("mini_claude.core.runner.sys.platform", "linux")
    assert runner._build_registry(tasks).get("read_window") is None
    monkeypatch.setattr("mini_claude.core.runner.sys.platform", "darwin")
    monkeypatch.setattr("mini_claude.core.runner.shutil.which", lambda name: None)
    assert runner._build_registry(tasks).get("read_window") is None
