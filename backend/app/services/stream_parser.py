"""基于 9 字符滑动缓冲的 reply/state 流式标签分离器。"""


class StreamProtocolError(ValueError):
    """模型未遵守流式标签协议。"""


class StreamTagParser:
    """仅输出 reply 正文，state 始终静默收集，任何标签都不进入 delta。"""

    WINDOW_SIZE = 9

    def __init__(self) -> None:
        self._buffer = ""
        self._phase = "before_reply"
        self._reply_parts: list[str] = []
        self._state_parts: list[str] = []

    @property
    def reply(self) -> str:
        return "".join(self._reply_parts).strip()

    @property
    def state_text(self) -> str:
        return "".join(self._state_parts).strip()

    @staticmethod
    def _safe_prefix_length(buffer: str) -> int:
        """保留末尾 8 字符，使跨 chunk 的 8 字符闭合标签不会被提前推流。"""
        return max(0, len(buffer) - (StreamTagParser.WINDOW_SIZE - 1))

    def _append_reply(self, text: str) -> str | None:
        if not self._reply_parts and not text.strip():
            self._reply_parts.append(text)
            return None
        if not "".join(self._reply_parts).strip():
            text = text.lstrip()
        if not text:
            return None
        self._reply_parts.append(text)
        return text

    def feed(self, chunk: str) -> list[str]:
        """消费任意模型 chunk，返回可立即发送的正文 delta 列表。"""
        self._buffer += chunk
        deltas: list[str] = []
        while True:
            if self._phase == "before_reply":
                position = self._buffer.find("<reply>")
                if position < 0:
                    safe_length = self._safe_prefix_length(self._buffer)
                    if self._buffer[:safe_length].strip():
                        raise StreamProtocolError("模型在 <reply> 前输出了多余内容")
                    self._buffer = self._buffer[safe_length:]
                    break
                if self._buffer[:position].strip():
                    raise StreamProtocolError("模型在 <reply> 前输出了多余内容")
                self._buffer = self._buffer[position + len("<reply>"):]
                self._phase = "in_reply"
                continue

            if self._phase == "in_reply":
                position = self._buffer.find("</reply>")
                early_state = self._buffer.find("<state>")
                nested_reply = self._buffer.find("<reply>")
                if early_state >= 0 and (position < 0 or early_state < position):
                    raise StreamProtocolError("模型未闭合 <reply> 就开始 <state>")
                if nested_reply >= 0:
                    raise StreamProtocolError("模型输出了嵌套 <reply> 标签")
                if position < 0:
                    safe_length = self._safe_prefix_length(self._buffer)
                    safe_text = self._buffer[:safe_length]
                    self._buffer = self._buffer[safe_length:]
                    delta = self._append_reply(safe_text)
                    if delta:
                        deltas.append(delta)
                    break
                delta = self._append_reply(self._buffer[:position])
                if delta:
                    deltas.append(delta)
                self._buffer = self._buffer[position + len("</reply>"):]
                self._phase = "after_reply"
                continue

            if self._phase == "after_reply":
                position = self._buffer.find("<state>")
                if position < 0:
                    safe_length = self._safe_prefix_length(self._buffer)
                    if self._buffer[:safe_length].strip():
                        raise StreamProtocolError("模型在 <reply> 与 <state> 之间输出了多余内容")
                    self._buffer = self._buffer[safe_length:]
                    break
                if self._buffer[:position].strip():
                    raise StreamProtocolError("模型在 <reply> 与 <state> 之间输出了多余内容")
                self._buffer = self._buffer[position + len("<state>"):]
                self._phase = "in_state"
                continue

            if self._phase == "in_state":
                position = self._buffer.find("</state>")
                if position < 0:
                    break
                self._state_parts.append(self._buffer[:position])
                self._buffer = self._buffer[position + len("</state>"):]
                self._phase = "finished"
                continue

            if self._phase == "finished":
                if self._buffer.strip():
                    raise StreamProtocolError("模型在 </state> 后输出了多余内容")
                self._buffer = ""
                break

            raise StreamProtocolError("未知流式解析状态")

        if len(self._state_parts) == 1 and len(self._state_parts[0]) > 32_768:
            raise StreamProtocolError("模型 state 内容超过大小限制")
        return deltas

    def finalize(self) -> tuple[str, str]:
        """流结束后要求两个标签均完整闭合，绝不补造追问或状态。"""
        self.feed("")
        if self._phase != "finished" or not self.reply or not self.state_text:
            raise StreamProtocolError("模型输出缺少完整闭合的 <reply> 或 <state> 结构")
        return self.reply, self.state_text
