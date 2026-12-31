import logging

import pytest

from sibot import tg
from sibot.game import Game


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(Game, "TIME_SCALE", 0.004)
    monkeypatch.setattr(tg, "RETRY_MARGIN", 0)
    monkeypatch.setattr(tg, "MINUTE", 0)  # время ускорено, минутный лимит проверяет свой тест


@pytest.fixture(autouse=True)
def no_errors(caplog):
    """Ни один тест не должен молча оставить ошибку в логе."""
    yield
    bad = [r for r in caplog.get_records("call") if r.levelno >= logging.ERROR]
    assert not bad, "\n".join(f"{r.getMessage()} {r.exc_text or ''}" for r in bad)
