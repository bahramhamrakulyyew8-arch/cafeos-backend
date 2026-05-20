"""
Конфигурация тестов: подменяем PostgreSQL engine на SQLite in-memory
ДО импорта моделей.
"""
import sys
import os
import types

# Путь к cafe_server/
_root = os.path.join(os.path.dirname(__file__), "..")
if _root not in sys.path:
    sys.path.insert(0, _root)

from sqlalchemy import create_engine
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import sessionmaker

# Создаём фейковый модуль database ДО того как models.py его импортирует
_test_engine = create_engine("sqlite:///:memory:")
_Base = declarative_base()
_TestSession = sessionmaker(bind=_test_engine)

_fake_db = types.ModuleType("database")
_fake_db.engine = _test_engine
_fake_db.Base = _Base
_fake_db.SessionLocal = _TestSession
_fake_db.get_db = lambda: None  # не используется в тестах напрямую
sys.modules["database"] = _fake_db
