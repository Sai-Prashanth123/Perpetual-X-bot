"""Our own direct model calls (intent reading, task splitting), with the same key pool Hermes uses:
a key that is out of credit or rejected is skipped for an hour and the next key is tried."""

import time

from .settings import env

KEY_NAMES = ("ANTHROPIC_API_KEY", "ANTHROPIC_API_KEY_2", "ANTHROPIC_API_KEY_3")
COOLDOWN_S = 3600
_bad = {}                                 # key -> time it failed


def keys():
    out = []
    for name in KEY_NAMES:
        k = env(name)
        if k and k not in out:
            out.append(k)
    return out


def _dead_key(e):
    status = getattr(e, "status_code", None)
    text = str(e).lower()
    return status in (401, 403) or (status == 400 and ("credit balance" in text or "billing" in text))


class _Messages:
    def __init__(self, pool):
        self.pool = pool

    def create(self, **kw):
        import anthropic
        now = time.time()
        ks = self.pool.keys
        usable = [k for k in ks if now - _bad.get(k, 0) > COOLDOWN_S] or ks   # all cooling: try anyway
        last = None
        for k in usable:
            try:
                c = anthropic.Anthropic(api_key=k, timeout=self.pool.timeout, max_retries=self.pool.max_retries)
                return c.messages.create(**kw)
            except anthropic.APIStatusError as e:
                if not _dead_key(e):
                    raise
                _bad[k] = time.time()
                last = e
        raise last


class _Pool:
    def __init__(self, ks, timeout, max_retries):
        self.keys, self.timeout, self.max_retries = ks, timeout, max_retries
        self.messages = _Messages(self)


def client(timeout=30, max_retries=1):
    """An Anthropic-like client (only .messages.create) over every configured key, or None without keys."""
    ks = keys()
    return _Pool(ks, timeout, max_retries) if ks else None
