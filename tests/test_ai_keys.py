"""Offline: our direct model calls skip a key that's out of credit and use the next one.

    uv run --no-project --with anthropic --with httpx tests/test_ai_keys.py
"""

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
os.environ.update(ANTHROPIC_API_KEY="k1", ANTHROPIC_API_KEY_2="k2")
import anthropic  # noqa: E402
import httpx  # noqa: E402
from perpetual_core import ai  # noqa: E402


def check(cond, msg):
    if not cond:
        raise SystemExit(f"FAIL: {msg}")
    print(f"ok   {msg}")


def err(cls, status, message):
    req = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    return cls(message, response=httpx.Response(status, request=req), body=None)


used = []
behaviour = {}


class Fake:
    def __init__(self, api_key, **_):
        self.key = api_key
        self.messages = self

    def create(self, **_):
        used.append(self.key)
        e = behaviour.get(self.key)
        if e:
            raise e
        return f"answer from {self.key}"


anthropic.Anthropic = Fake
behaviour["k1"] = err(anthropic.BadRequestError, 400, "Your credit balance is too low to access the Anthropic API.")
c = ai.client(timeout=5)
check(c.messages.create(model="m", messages=[]) == "answer from k2", "key 1 out of credit: key 2 answers")
used.clear()
c.messages.create(model="m", messages=[])
check(used == ["k2"], "the empty key is skipped for an hour (no wasted call)")

ai._bad.clear()
behaviour["k1"] = err(anthropic.BadRequestError, 400, "messages: field required")
try:
    c.messages.create(model="m", messages=[])
    check(False, "a real request error is raised")
except anthropic.BadRequestError:
    check(True, "a real request error is raised, not hidden by trying other keys")

os.environ.pop("ANTHROPIC_API_KEY")
os.environ.pop("ANTHROPIC_API_KEY_2")
check(ai.client() is None, "no keys: no client (callers fall back)")
print("all good")
