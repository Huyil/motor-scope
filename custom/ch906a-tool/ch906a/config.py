"""安全策略配置。

默认**禁止**打开远端测量（``SENSE 1``）。原因：没有接 Sense 四线时开启远端
测量，输出端可能出现远高于设定值的电压（实测瞬间可到 21 V）。

只有手动把配置文件里的 ``allow_remote_sense`` 改成 ``true`` 才会解锁。
配置文件查找顺序（先找到先用）：

1. ``--config PATH`` 指定的文件；
2. 环境变量 ``CH906A_CONFIG`` 指定的文件；
3. 当前目录 ``ch906a.conf``；
4. 源码目录 ``ch906a.conf``；
5. 用户目录 ``~/.ch906a.conf``。

都没有时使用内置默认值（锁定）。
"""

from __future__ import annotations

import configparser
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from .protocol import ProtocolError

CONFIG_FILENAME = "ch906a.conf"
ENV_CONFIG = "CH906A_CONFIG"

_TRUTHY = {"1", "true", "yes", "on", "是", "开"}
_FALSY = {"0", "false", "no", "off", "否", "关"}

SENSE_LOCKED_MESSAGE = (
    "远端测量已被安全策略锁定为关闭。\n"
    "原因：未接 Sense 四线时开启远端测量，输出瞬间可能升到 21V 高压。\n"
    "如已正确接好 Sense 线并确认要使用，请编辑 ch906a.conf（或用 --config 指定文件），\n"
    "把 [safety] 下的 allow_remote_sense 改为 true。"
)


class ConfigError(ProtocolError):
    """安全策略配置文件无法读取或内容非法。"""


class SafetyError(ProtocolError):
    """操作被安全策略拒绝。"""


@dataclass(frozen=True)
class SafetyConfig:
    allow_remote_sense: bool = False
    source: Optional[Path] = None


def candidate_paths(explicit: Optional[os.PathLike | str] = None) -> list[Path]:
    """返回按优先级排列的配置文件路径列表。"""
    if explicit:
        return [Path(explicit).expanduser()]

    paths: list[Path] = []
    env_path = os.environ.get(ENV_CONFIG)
    if env_path:
        paths.append(Path(env_path).expanduser())
    paths.append(Path.cwd() / CONFIG_FILENAME)
    # 源码运行时：ch906a/config.py 的上一级就是项目根目录
    paths.append(Path(__file__).resolve().parent.parent / CONFIG_FILENAME)
    paths.append(Path.home() / CONFIG_FILENAME)
    return paths


def _parse_bool(raw: str, path: Path) -> bool:
    value = raw.strip().lower()
    if value in _TRUTHY:
        return True
    if value in _FALSY:
        return False
    raise ConfigError(
        f"配置文件 {path} 中的 allow_remote_sense 取值非法：{raw!r}\n"
        "应为 true 或 false。"
    )


def _read_config(path: Path) -> SafetyConfig:
    parser = configparser.ConfigParser(interpolation=None)
    try:
        with path.open("r", encoding="utf-8") as handle:
            parser.read_file(handle)
    except (OSError, UnicodeError, configparser.Error) as exc:
        raise ConfigError(f"读取安全策略配置 {path} 失败：{exc}") from exc

    raw = parser.get("safety", "allow_remote_sense", fallback="false")
    return SafetyConfig(_parse_bool(raw, path), path)


def load_safety_config(
    explicit: Optional[os.PathLike | str] = None,
) -> SafetyConfig:
    """读取安全策略；未找到配置文件时返回锁定默认值。"""
    if explicit:
        path = Path(explicit).expanduser()
        if not path.is_file():
            raise ConfigError(f"指定的安全策略配置文件不存在：{path}")
        return _read_config(path)

    env_path = os.environ.get(ENV_CONFIG)
    if env_path:
        path = Path(env_path).expanduser()
        if not path.is_file():
            raise ConfigError(f"环境变量 {ENV_CONFIG} 指定的配置文件不存在：{path}")
        return _read_config(path)

    for path in candidate_paths():
        if path.is_file():
            return _read_config(path)

    return SafetyConfig(allow_remote_sense=False)
