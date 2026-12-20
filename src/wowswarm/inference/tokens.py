"""Token accounting for the Qwen 2.5 text chat template."""

from pathlib import Path

from tokenizers import Tokenizer


class QwenChatTokens:
    """Count a system/user prompt with the Qwen 2.5 tokenizer and generation prefix."""

    def __init__(self, tokenizer_path: str | Path) -> None:
        self._tokenizer = Tokenizer.from_file(str(tokenizer_path))
        if any(
            self._tokenizer.token_to_id(marker) is None for marker in ("<|im_start|>", "<|im_end|>")
        ):
            raise ValueError("expected a Qwen ChatML tokenizer")
        self._tokenizer.no_truncation()
        self._tokenizer.no_padding()

    def __call__(self, messages: list[dict]) -> int:
        if [message["role"] for message in messages] != ["system", "user"]:
            raise ValueError("expected text system and user messages")
        prompt = (
            "".join(
                f"<|im_start|>{message['role']}\n{message['content']}<|im_end|>\n"
                for message in messages
            )
            + "<|im_start|>assistant\n"
        )
        return len(self._tokenizer.encode(prompt, add_special_tokens=False).ids)
