from __future__ import annotations

import asyncio
import base64
import json
from io import BytesIO

from PIL import Image
from pydantic import BaseModel, ConfigDict, Field, field_validator

from mini_claude.core.tools.base import BaseTool, ToolResult

_MAX_PNG_BYTES = 32 * 1024 * 1024  # DeepSeek 内联图片大小上限
_PNG_END = b"\x00\x00\x00\x00IEND\xaeB\x60\x82"


class ReadWindowParams(BaseModel):
    model_config = ConfigDict(extra="forbid")
    app: str = Field(pattern=r"^[^-\x00][^\x00]*$", description="Application name or bundle ID")
    window_title: str = Field(min_length=1, description="Full, exact window title")

    @field_validator("app", "window_title")
    @classmethod
    # 拒绝纯空白输入，保留合法名称中的全部字符供审批和匹配使用。
    def require_nonblank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Provide the application and full window title.")
        return value


# 检查截图完整性和模型尺寸限制，无需解压像素。
def _png_error(png: bytes) -> str | None:
    if len(png) > _MAX_PNG_BYTES:
        return "Screenshot exceeds the 32 MiB image limit. Resize the window and try again."
    invalid = "Peekaboo returned an incomplete or corrupt PNG screenshot."
    # Pillow 校验到 IEND 即返回，截断的尾块需单独检查。
    if not png.endswith(_PNG_END):
        return invalid
    too_large = "Screenshot exceeds 8192 pixels on one side. Resize the window and try again."
    try:
        with Image.open(BytesIO(png), formats=("PNG",)) as image:
            if max(image.size) > 8192:
                return too_large
            image.verify()
    except Image.DecompressionBombError:
        return too_large
    except (OSError, SyntaxError, IndexError):
        return invalid
    return None


# 运行 Peekaboo，取消时回收进程；识别锁屏诊断，避免回显原始错误输出。
async def _peekaboo(*args: str) -> bytes:
    process = await asyncio.create_subprocess_exec(
        "peekaboo", *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        output, stderr = await process.communicate()
    except asyncio.CancelledError:
        if process.returncode is None:
            process.kill()
        await process.communicate()
        raise
    if process.returncode:
        if b"Screen capture is unavailable while the macOS GUI session is locked." in stderr:
            raise OSError("Unlock the Mac and retry the window capture.")
        raise OSError(
            f"Peekaboo {args[0]} failed (exit {process.returncode}). Check the application "
            "and window are open and run 'peekaboo permissions status'."
        )
    return output


class ReadWindowTool(BaseTool):
    params_model = ReadWindowParams
    name = "read_window"
    description = (
        "Read a fresh screenshot of a named macOS application window. "
        "Ask for the application and full window title when unspecified. "
        "The screenshot is sent to the configured vision model."
    )
    input_schema = ReadWindowParams.model_json_schema()

    # 精确匹配应用和窗口标题，只将该窗口的 PNG 放入模型消息。
    async def invoke(self, params: dict[str, object]) -> ToolResult:
        target = ReadWindowParams.model_validate(params)
        try:
            inventory = await _peekaboo("window", "list", "--app", target.app, "--json")
            data = json.loads(inventory)["data"]
            owner = data["target_application_info"]
            identifiers = (owner["app_name"], owner.get("bundle_id") or "")
            if target.app.casefold() not in (name.casefold() for name in identifiers):
                return ToolResult(
                    "Specify the exact application name or bundle ID.",
                    is_error=True, error_type="schema_error",
                )
            window_ids = [
                row["window_id"] for row in data["windows"]
                if row.get("window_title") == target.window_title
            ]
            if len(window_ids) != 1:
                return ToolResult(
                    "Expected exactly one window with the supplied title. Check the full title.",
                    is_error=True, error_type="schema_error",
                )
            pid, window_id = owner["pid"], window_ids[0]
            if not all(type(value) is int and value > 0 for value in (pid, window_id)):
                raise ValueError("invalid process or window ID")
            png = await _peekaboo(
                "see", "--mode", "window", "--pid", str(pid), "--window-id", str(window_id),
                "--no-elements", "--format", "png", "--path", "-",
            )
        except (AttributeError, KeyError, TypeError, ValueError):
            return ToolResult(
                "Invalid Peekaboo window inventory.", is_error=True, error_type="tool_error"
            )
        except OSError as exc:
            return ToolResult(str(exc), is_error=True, error_type="tool_error")

        error = _png_error(png)
        if error:
            return ToolResult(error, is_error=True, error_type="tool_error")
        return ToolResult(
            content=f"Captured {target.app} window {target.window_title!r}.",
            content_blocks=[{
                "type": "image",
                "source": {
                    "type": "base64", "media_type": "image/png",
                    "data": base64.b64encode(png).decode("ascii"),
                },
            }],
        )
