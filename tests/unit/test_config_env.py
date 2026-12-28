from __future__ import annotations

from pathlib import Path

import pytest

from mini_claude.core.config import get_config


def _write_env(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")


# 功能：验证 .env 文件中的值被正确加载并覆盖内建默认值
# 设计：写 .env 到临时目录并 chdir 进去，清除同名系统环境变量排除干扰，确认 .env 加载路径有效
def test_dotenv_base_loaded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env_file = tmp_path / ".env"
    _write_env(env_file, "MINI_PORT=9999\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("MINI_PORT", raising=False)

    cfg = get_config()

    assert cfg.port == 9999


# 功能：验证系统环境变量的优先级高于 .env 文件中的值
# 设计：.env 写 9999，系统环境变量写 8888，确认最终值为 8888，对应四级优先链的顶层约束
def test_system_env_overrides_dotenv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env_file = tmp_path / ".env"
    _write_env(env_file, "MINI_PORT=9999\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MINI_PORT", "8888")

    cfg = get_config()

    assert cfg.port == 8888


# 功能：验证 .env 文件不存在时静默跳过，使用内建默认值（不抛异常）
# 设计：chdir 到空目录，清除系统环境变量，确认 get_config() 不因 .env 缺失而崩溃，默认端口为 7437
def test_missing_env_file_silent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("MINI_PORT", raising=False)

    cfg = get_config()

    assert cfg.port == 7437


# 功能：验证 .env 中设置的 MINI_CONFIG 能正确影响 TOML 配置文件的加载路径
# 设计：.env 指向自定义 TOML 文件，TOML 中写入不同端口，确认 .env 在 TOML 加载前被读取（优先级链的正确顺序）
def test_dotenv_before_toml_mini_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    toml_path = tmp_path / "custom.toml"
    toml_path.write_bytes(b'[core]\nport = 5555\n')

    env_file = tmp_path / ".env"
    _write_env(env_file, f"MINI_CONFIG={toml_path}\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("MINI_CONFIG", raising=False)
    monkeypatch.delenv("MINI_PORT", raising=False)

    cfg = get_config()

    assert cfg.port == 5555


# 功能：验证同一变量经过完整四级优先链后，最终值为最高优先级来源（系统环境变量）
# 设计：同时设置默认值(7437)/TOML(6000)/.env(7000)/系统环境变量(8000)，确认最终值为 8000，是优先级链的综合正确性验证
def test_priority_chain_full(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # 默认值：7437
    # TOML：6000
    # .env：7000
    # 系统环境变量：8000（最高）
    toml_path = tmp_path / "mini.toml"
    toml_path.write_bytes(b'[core]\nport = 6000\n')

    env_file = tmp_path / ".env"
    _write_env(env_file, "MINI_PORT=7000\n")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MINI_CONFIG", str(toml_path))
    monkeypatch.setenv("MINI_PORT", "8000")

    cfg = get_config()

    assert cfg.port == 8000


# 功能：默认由用户审批，允许本机 .env 启用模型审批，系统环境变量可切回人工。
# 设计：在空目录依次读取三层配置，预先登记变量以便测试结束后还原 dotenv 的写入。
def test_permission_reviewer_priority(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MINI_PERMISSION_REVIEWER", "user")
    monkeypatch.delenv("MINI_PERMISSION_REVIEWER")
    assert get_config().permission.reviewer == "user"

    _write_env(tmp_path / ".env", "MINI_PERMISSION_REVIEWER=auto_review\n")
    assert get_config().permission.reviewer == "auto_review"
    monkeypatch.setenv("MINI_PERMISSION_REVIEWER", "user")
    assert get_config().permission.reviewer == "user"


# 功能：非法审批模式阻止启动，并指出需要修改的环境变量。
# 设计：用拼错的模式名验证配置错误不会静默打开或关闭自动审核。
def test_invalid_permission_reviewer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MINI_PERMISSION_REVIEWER", "auto")
    with pytest.raises(SystemExit, match="MINI_PERMISSION_REVIEWER"):
        get_config()


# 功能：默认使用 Anthropic，切换接口后仅在没有显式模型时选用对应的默认模型。
# 设计：逐层覆盖接口，再将原默认模型显式写入 TOML，区分未配置与同名模型两种情况。
def test_llm_provider_priority(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "config.toml"
    monkeypatch.setenv("MINI_CONFIG", str(path))
    monkeypatch.delenv("MINI_LLM_PROVIDER", raising=False)
    monkeypatch.delenv("MINI_LLM_DEFAULT_MODEL", raising=False)
    llm = get_config().llm
    assert (llm.provider, llm.default_model) == ("anthropic", "claude-sonnet-4-6")

    path.write_text('[llm]\nprovider = "openai"\n')
    llm = get_config().llm
    assert (llm.provider, llm.default_model) == ("openai", "gpt-4.1-mini")

    monkeypatch.setenv("MINI_LLM_PROVIDER", "anthropic")
    assert get_config().llm.default_model == "claude-sonnet-4-6"
    path.write_text('[llm]\ndefault_model = "claude-sonnet-4-6"\n')
    monkeypatch.setenv("MINI_LLM_PROVIDER", "openai")
    llm = get_config().llm
    assert (llm.provider, llm.default_model) == ("openai", "claude-sonnet-4-6")
    monkeypatch.setenv("MINI_LLM_DEFAULT_MODEL", "local-model")
    assert get_config().llm.default_model == "local-model"


# 功能：拒绝无效接口名，并指出对应的配置项。
# 设计：分别从环境变量和 TOML 传入非法值，避免静默使用其他接口。
def test_invalid_llm_provider(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "config.toml"
    monkeypatch.setenv("MINI_CONFIG", str(path))
    monkeypatch.setenv("MINI_LLM_PROVIDER", "unknown")
    with pytest.raises(SystemExit, match="MINI_LLM_PROVIDER"):
        get_config()
    monkeypatch.delenv("MINI_LLM_PROVIDER")
    path.write_text('[llm]\nprovider = 1\n')
    with pytest.raises(SystemExit, match=r"llm\.provider"):
        get_config()
