"""Interpret explicit Codex tool results without treating receipt as success."""
import json
import re
from typing import Any


def decode_codex_result(output: Any) -> Any:
    if isinstance(output, str):
        try:
            return json.loads(output)
        except (ValueError, TypeError):
            return output
    if isinstance(output, dict) and isinstance(output.get("content"), list):
        return decode_codex_result(output["content"])
    if isinstance(output, list):
        texts = [x.get("text", "") for x in output if isinstance(x, dict) and isinstance(x.get("text"), str)]
        if len(texts) == 1:
            return decode_codex_result(texts[0])
    return output


def codex_receipt(output: Any) -> bool:
    output = decode_codex_result(output)
    return isinstance(output, dict) and output.get("accepted") is True and "answers" not in output


def codex_result_ok(output: Any) -> bool | None:
    output = decode_codex_result(output)
    if isinstance(output, dict):
        code = output.get("exit_code")
        if isinstance(code, int) and not isinstance(code, bool):
            return code == 0
        if isinstance(output.get("success"), bool):
            return output["success"]
        return None
    if isinstance(output, list):
        results = [codex_result_ok(x.get("text", x)) for x in output if isinstance(x, dict)]
        if False in results:
            return False
        return True if results and all(r is True for r in results) else None
    if isinstance(output, str):
        codes = re.findall(r"(?m)^Process exited with code (-?\d+)\s*$", output)
        if codes:
            return all(int(code) == 0 for code in codes)
    return None
