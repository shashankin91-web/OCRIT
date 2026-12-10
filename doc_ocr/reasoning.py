"""A model's reasoning ("thinking"): removed from its answers, and tracked so /health can say if it is on.

Every request asks for thinking off (chat_template_kwargs.enable_thinking=false). A Qwen "Thinking" model
ignores that, and a server may reject the flag. Reasoning costs output tokens (long pages and tables get
cut short) and, without vLLM's reasoning parser, it arrives inside the answer: "<think>...</think>" or,
when the chat template already opened the tag, only "...</think>".
"""
from __future__ import annotations

import logging
import re
import threading

log = logging.getLogger(__name__)

_BLOCK = re.compile(r"<think>.*?</think>", re.S | re.I)
_TO_END_TAG = re.compile(r"^.*?</think>", re.S | re.I)  # the opening tag was in the prompt template
_UNCLOSED = re.compile(r"<think>.*\Z", re.S | re.I)  # reasoning cut off before it ended
_TAG = re.compile(r"</?think>", re.I)


def strip_reasoning(text: str | None) -> tuple[str, bool]:
    """(answer without reasoning, whether there was reasoning)"""
    text = text or ""
    had = bool(_TAG.search(text))
    if had:
        text = _BLOCK.sub("", text)
        text = _TO_END_TAG.sub("", text, count=1)
        text = _UNCLOSED.sub("", text)
    return text.strip(), had


def reasoning_field(message: dict) -> bool:
    """vLLM with a reasoning parser puts the reasoning in its own field."""
    return any(isinstance(message.get(k), str) and message.get(k).strip() for k in ("reasoning_content", "reasoning"))


class ThinkingStatus:
    """What the model server did with "thinking off", and whether replies still held reasoning."""

    def __init__(self, label: str):
        self.label = label
        self.flag = "not used yet"
        self.replies_with_reasoning = 0
        self._lock = threading.Lock()
        self._warned = False

    def accepted(self) -> None:
        if self.flag == "not used yet":
            self.flag = "accepted"

    def rejected(self, detail: str) -> None:
        with self._lock:
            first = self.flag != "rejected"
            self.flag = "rejected"
        if first:
            log.warning("%s model server rejected 'enable_thinking: false'; requests go without it, so the model "
                        "may think (slower, long pages can be cut short). Server said: %s", self.label, detail[:200])

    def saw_reasoning(self) -> None:
        with self._lock:
            self.replies_with_reasoning += 1
            warn, self._warned = not self._warned, True
        if warn:
            log.warning("%s model returned reasoning although thinking was switched off (a 'Thinking' model "
                        "ignores the switch). The reasoning is removed from the text, but it uses output tokens "
                        "and can cut long pages short: serve the non-thinking (Instruct) model.", self.label)

    def as_dict(self) -> dict:
        if self.replies_with_reasoning:
            thinking = "on"
        elif self.flag == "accepted":
            thinking = "off"
        else:
            thinking = "unknown"
        return {"thinking": thinking, "thinking_off_flag": self.flag,
                "replies_with_reasoning": self.replies_with_reasoning}
