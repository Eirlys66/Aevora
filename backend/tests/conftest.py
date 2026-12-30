"""测试公共夹具。

注意：环境变量必须在 import ``app.main`` **之前**设置，
因为 ``app.main`` 在模块级就调用了 ``create_app()``。
"""

from __future__ import annotations

import os
import shutil
import tempfile
import sys
from pathlib import Path

_TESTS_DIR = Path(__file__).resolve().parent
for _p in (_TESTS_DIR, _TESTS_DIR / 'migrations', _TESTS_DIR / 'studio', _TESTS_DIR / 'regressions'):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

TEST_ROOT = Path(tempfile.mkdtemp(prefix="aevora-test-"))
os.environ["AEVORA_ROOT"] = str(TEST_ROOT)
os.environ["AEVORA_DB_PATH"] = str(TEST_ROOT / "data" / "aevora.db")
os.environ["AEVORA_PROJECTS_DIR"] = str(TEST_ROOT / "projects")
os.environ["AEVORA_ARTIFACTS_DIR"] = str(TEST_ROOT / "artifacts")
os.environ["AEVORA_FRONTEND_DIST"] = str(TEST_ROOT / "no-frontend")
os.environ["AEVORA_OWNER_TIMEZONE"] = "Asia/Shanghai"
os.environ["AEVORA_API_TOKEN"] = "unit-test-access-token"

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from starlette.datastructures import State  # noqa: E402

from app.config import get_settings  # noqa: E402
from app.db import init_db  # noqa: E402
from app.main import create_app  # noqa: E402


@pytest.fixture(autouse=True)
def model_window_metadata(monkeypatch):
    # Test model endpoints are fake; production validates the real /models
    # metadata on startup/save, while individual validation tests override this.
    from app import model_profiles
    monkeypatch.setattr(model_profiles, "fetch_provider_window", lambda profile: 10_000_000)


@pytest.fixture()
def settings():
    s = get_settings()
    s.ensure_dirs()
    return s


@pytest.fixture(scope="session")
def empty_database(tmp_path_factory):
    """Only snapshot the pristine schema, after init_db closes its last connection."""
    path = tmp_path_factory.mktemp("schema") / "empty.db"
    init_db(path)
    wal = Path(f"{path}-wal")
    assert not wal.exists() or wal.stat().st_size == 0, "uncheckpointed schema"
    return path.read_bytes()


@pytest.fixture()
def isolated_settings(settings, empty_database):
    """Fresh test storage without requiring an HTTP client or another test first."""
    # Profiles and learned estimator coefficients are test data too. Keeping
    # them between otherwise fresh clients makes capacity tests order-dependent.
    for name in ("model_profiles.json", "model_api_presets.json", "token_calibration.json", ".token_calibration.lock", "tool_secrets.json"):
        (settings.db_path.parent / name).unlink(missing_ok=True)
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(str(settings.db_path) + suffix)
        if candidate.exists():
            candidate.unlink()
    shutil.rmtree(settings.db_path.parent / "chatgpt", ignore_errors=True)
    shutil.rmtree(settings.projects_dir, ignore_errors=True)
    shutil.rmtree(settings.db_path.parent / "memories", ignore_errors=True)
    shutil.rmtree(settings.db_path.parent / "tool_secrets", ignore_errors=True)
    # 产物也要清：否则上一个用例传的文件会漂到下一个用例里，
    # "磁盘上有没有多余文件"这类断言就失效了。
    shutil.rmtree(settings.artifacts_dir, ignore_errors=True)
    shutil.rmtree(settings.daily_media_dir, ignore_errors=True)
    settings.ensure_dirs()
    settings.db_path.write_bytes(empty_database)
    return settings


@pytest.fixture(scope="session")
def application_for_settings():
    """Reuse route construction only while the same immutable Settings is active."""
    previous = app = None

    def get_app(settings):
        nonlocal previous, app
        if previous is not settings:
            app = create_app()
            previous = settings
        else:
            # create_app checks this on every construction, even without lifespan.
            from app.model_profiles import validate_saved_profiles
            validate_saved_profiles(settings)
        return app

    return get_app


@pytest.fixture()
def client(isolated_settings, application_for_settings):
    """每个测试一份干净的数据库、项目目录与产物目录。"""
    settings = isolated_settings

    app = application_for_settings(settings)
    # Preserve startup/recovery and shutdown, with a fresh HTTP session per case.
    try:
        with TestClient(app, headers={"Authorization": f"Bearer {settings.api_token}"}) as test_client:
            yield test_client
    finally:
        app.dependency_overrides.clear()
        app.state = State()
        app.openapi_schema = None
        app.middleware_stack = None


def pytest_addoption(parser):
    group = parser.getgroup("aevora suites")
    group.addoption("--include-historical", action="store_true",
                    help="Include retained historical migration/compatibility tests")
    group.addoption("--historical-only", action="store_true",
                    help="Run only retained historical migration/compatibility tests")


def pytest_collection_modifyitems(config, items):
    from suite_policy import is_historical

    if config.getoption("--include-historical") and config.getoption("--historical-only"):
        raise pytest.UsageError("Choose --include-historical or --historical-only, not both")
    selected, deselected = [], []
    for item in items:
        historical = is_historical(item.path.name, item.originalname or item.name)
        if historical:
            item.add_marker(pytest.mark.historical)
        keep = (historical if config.getoption("--historical-only") else
                config.getoption("--include-historical") or not historical)
        (selected if keep else deselected).append(item)
    items[:] = selected
    if deselected:
        config.hook.pytest_deselected(items=deselected)


@pytest.fixture()
def project(client):
    response = client.post("/api/projects", json={"name": "demo", "goal": "验证骨架"})
    assert response.status_code == 201, response.text
    return response.json()


@pytest.fixture()
def task(client, project):
    response = client.post(
        f"/api/projects/{project['id']}/tasks",
        json={"title": "第一个任务", "goal": "把链路跑通", "done_criteria": "有作业记录"},
    )
    assert response.status_code == 201, response.text
    return response.json()

