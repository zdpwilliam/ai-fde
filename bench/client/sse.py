"""SSE 增量解析器（零依赖）。

设计约束来自实测：压测会把服务打到极限，TCP 分片不会与事件边界对齐。
因此解析器必须是「喂 chunk、吐完整事件」的增量状态机，
未完成的事件必须留在 buffer 里等下一个 chunk —— 绝不能把残包当完整事件。
"""
from __future__ import annotations

from typing import List


class SSEParser:
    __slots__ = ("_buf", "_data_lines")

    def __init__(self) -> None:
        self._buf = ""
        self._data_lines: List[str] = []

    def reset(self) -> None:
        self._buf = ""
        self._data_lines = []

    @property
    def buffered(self) -> str:
        """尚未产出为完整事件的残留文本，用于断流诊断。"""
        pending = "".join(f"data: {line}\n" for line in self._data_lines)
        return pending + self._buf

    def feed(self, chunk: str) -> List[str]:
        """喂入一段文本，返回本次新增的完整事件 data 载荷（可能 0 个或多个）。"""
        if not chunk:
            return []
        self._buf += chunk
        events: List[str] = []

        while True:
            idx = self._buf.find("\n")
            if idx < 0:
                break
            line = self._buf[:idx]
            self._buf = self._buf[idx + 1:]
            if line.endswith("\r"):
                line = line[:-1]

            if line == "":
                # 空行 = 事件边界。没有 data 的事件（纯注释/心跳）不产出。
                if self._data_lines:
                    events.append("\n".join(self._data_lines))
                    self._data_lines = []
                continue

            if line.startswith(":"):
                continue  # 注释 / keep-alive

            field, sep, value = line.partition(":")
            if not sep:
                field, value = line, ""
            if value.startswith(" "):
                value = value[1:]
            if field == "data":
                self._data_lines.append(value)
            # 其他字段（event/id/retry）对本压测无用，忽略

        return events
