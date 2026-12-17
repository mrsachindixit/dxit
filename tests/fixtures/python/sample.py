"""A fixture for the Python outline: decorators, async, nested classes and functions."""

import functools
from typing import Generic, TypeVar

MAX_SIZE = 10
DEFAULT_NAME: str = "x"
A = B = 3
FIRST, SECOND = 1, 2
lower_case = 4
TABLE = {
    "a": 1,
    "b": 2,
}

T = TypeVar("T")


def plain(a, b=2, *args, **kwargs):
    return a + b


@functools.lru_cache(maxsize=None)
@staticmethod
def decorated(x: int) -> int:
    return x


async def fetch(url: str,  # the address
                timeout: float = 1.0,
                ) -> bytes:
    return b""


class Outer(Generic[T], metaclass=type):
    """Outer class."""

    LIMIT = 5

    def __init__(self, value: T) -> None:
        self.value = value

    @property
    def name(self) -> str:
        return "outer"

    async def run(self):
        def helper():
            return 1
        return helper()

    class Inner:
        def method(self):
            pass
        # a comment after the last statement

    # trailing comment of Outer


if MAX_SIZE > 1:
    def conditional():
        pass
else:
    def conditional():
        return None

try:
    import json
except ImportError:  # pragma: no cover
    class json:
        pass


def plain(a):
    return a
