"""共享 pytest 夹具：每个测试使用独立临时 SQLite 库。"""
import os
import sys
import tempfile

import pytest

# 兼容 `pytest tests/` 与 `python -m pytest tests/` 两种启动方式：
# 保证仓库根目录（含 app 包）在 sys.path 上。
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from app import create_app  # noqa: E402


@pytest.fixture()
def app():
    tmp = tempfile.mkdtemp(prefix="orienteering-judging-")
    application = create_app(db_path=os.path.join(tmp, "test.db"))
    application.config["TESTING"] = True
    yield application


@pytest.fixture()
def client(app):
    return app.test_client()
