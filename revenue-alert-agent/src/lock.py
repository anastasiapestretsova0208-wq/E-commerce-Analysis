"""Lock-файл: два запуски (за розкладом чи вручну) не йдуть одночасно."""

import msvcrt
from collections.abc import Iterator
from contextlib import contextmanager

from src.config import Config


class LockedError(RuntimeError):
    pass


@contextmanager
def run_lock(cfg: Config) -> Iterator[None]:
    """Файл лежить поруч з inbox, бо саме inbox спільний для основного й демо-запуску.

    Блокує сама Windows, тож після збою чи вимкнення живлення блокування зникає: видаляти файл не треба.
    """
    with (cfg.inbox.parent / "agent.lock").open("a+b") as handle:
        handle.seek(0)
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            raise LockedError("інший запуск ще триває, цей пропущено") from None
        try:
            yield
        finally:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
