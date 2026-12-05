"""Module-level regexes compiled on first use instead of at import.

``lazy_compile(pattern, flags)`` returns a stand-in that compiles on the first attribute access
(``.search``, ``.sub``, ``.pattern`` ...) and then caches that attribute on itself, so later calls
cost one instance-dict lookup, the same as a bound method on a real ``re.Pattern``. Use it for big
module-level patterns that most processes import but never run (redaction, skill and approval
scanners): ``import run_agent`` compiled about a thousand of them.

Not a drop-in for every use: ``re.sub(lazy, ...)``, ``isinstance(x, re.Pattern)`` and
``match.re is lazy`` need the real object, which ``.compiled()`` returns.
"""

from __future__ import annotations

import re


class LazyPattern:
    """``re.compile(pattern, flags)`` deferred until first use. Thread-safe: a race compiles twice,
    and ``re``'s own cache hands both callers the same pattern."""

    def __init__(self, pattern: str, flags: int = 0) -> None:
        self._lazy_args = (pattern, flags)

    def compiled(self) -> re.Pattern:
        try:
            return self.__dict__["_lazy_rx"]
        except KeyError:
            rx = self.__dict__["_lazy_rx"] = re.compile(*self._lazy_args)
            return rx

    def __getattr__(self, name: str):
        # Only reached for names not yet cached on the instance.
        if name.startswith("_lazy") or name.startswith("__"):
            raise AttributeError(name)
        value = getattr(self.compiled(), name)
        self.__dict__[name] = value
        return value

    def __repr__(self) -> str:
        return f"LazyPattern({self._lazy_args[0]!r}, {self._lazy_args[1]!r})"


def lazy_compile(pattern: str, flags: int = 0) -> re.Pattern[str]:
    """Typed as ``re.Pattern`` because it is used as one; see the module docstring for the limits."""
    return LazyPattern(pattern, flags)  # type: ignore[return-value]


def real_pattern(rx: re.Pattern[str]) -> re.Pattern[str]:
    """The compiled ``re.Pattern`` behind ``rx`` (``rx`` itself when it is not lazy), e.g. for ``match.re is``."""
    return rx.compiled() if isinstance(rx, LazyPattern) else rx
