"""测试公共夹具。

注意：环境变量必须在 import ``app.main`` **之前**设置，
因为 ``app.main`` 在模块级就调用了 ``create_app()``。
"""

from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path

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


@pytest.fixture()
def client(settings):
    """每个测试一份干净的数据库、项目目录与产物目录。"""
    # Profiles and learned estimator coefficients are test data too. Keeping
    # them between otherwise fresh clients makes capacity tests order-dependent.
    for name in ("model_profiles.json", "token_calibration.json", ".token_calibration.lock", "tool_secrets.json"):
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
    init_db(settings.db_path)

    app = create_app()
    with TestClient(app, headers={"Authorization": f"Bearer {settings.api_token}"}) as test_client:
        yield test_client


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


@pytest.fixture()
def low_risk_proposal(client, task):
    response = client.post(
        f"/api/tasks/{task['id']}/proposals",
        json={
            "goal": "在项目目录内加一个 README",
            "scope": "只改 README.md",
            "capabilities": ["read_project_files", "write_project_files"],
            "done_criteria": "README 存在且内容非空",
            "risk_notes": "无",
        },
    )
    assert response.status_code == 201, response.text
    return response.json()
