"""测试隔离：在导入应用之前把全部运行期路径重定向到临时目录。

这样故障定位的归档、公开目录与数据库不会污染仓库里的 runtime/，
也不会与既有业务库（workbench/triage）混用。
"""
from __future__ import annotations

import os
import tempfile
from pathlib import Path

import pytest

_TEMP_ROOT = Path(tempfile.mkdtemp(prefix="source-locate-test-"))

os.environ["SOURCE_LOCATE_ARCHIVE"] = str(_TEMP_ROOT / "archive")
os.environ["SOURCE_LOCATE_PUBLIC"] = str(_TEMP_ROOT / "public")
os.environ["SOURCE_LOCATE_DB"] = str(_TEMP_ROOT / "locate.sqlite3")
os.environ["WORKBENCH_DB"] = str(_TEMP_ROOT / "workbench.sqlite3")
os.environ["TRIAGE_DB"] = str(_TEMP_ROOT / "triage.sqlite3")
os.environ["SOURCE_LOCATE_HTTP_TIMEOUT"] = "5"


@pytest.fixture(scope="session")
def temp_root() -> Path:
    return _TEMP_ROOT


@pytest.fixture()
def client():
    from fastapi.testclient import TestClient

    from app.main import app
    from app import source_locate

    # 每个用例清空故障库与公开/归档目录，保证用例彼此独立。
    from contextlib import closing

    with closing(source_locate.connect()) as db:
        db.execute("DELETE FROM incidents")
        db.execute("DELETE FROM releases")
    for folder in (
        Path(os.environ["SOURCE_LOCATE_ARCHIVE"]),
        Path(os.environ["SOURCE_LOCATE_PUBLIC"]),
    ):
        if folder.exists():
            for child in folder.iterdir():
                if child.is_dir():
                    import shutil

                    shutil.rmtree(child)
                else:
                    child.unlink()
    with TestClient(app) as test_client:
        yield test_client
