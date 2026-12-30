"""工作区 Git 信息探测（分支/提交/脏状态）与接口本机守卫。"""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from app import workspace_info as wi
from app.workspace_info import _parse_status, checkout_branch, list_branches, workspace_info


def _req(host: str) -> Request:
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/api/workspace/info",
            "headers": [],
            "client": (host, 12345),
        }
    )


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        [
            "git",
            "-C",
            str(cwd),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "-c",
            "commit.gpgsign=false",
            *args,
        ],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


@pytest.fixture()
def git_repo(tmp_path: Path) -> Path:
    wi.clear_cache()
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "symbolic-ref", "HEAD", "refs/heads/main")
    (repo / "a.txt").write_text("one\n", encoding="utf-8")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-q", "-m", "init commit")
    return repo


def test_workspace_info_clean_repo(git_repo: Path):
    info = workspace_info(str(git_repo), use_cache=False)
    assert info["exists"] is True
    assert info["is_git"] is True
    assert info["branch"] == "main"
    assert info["detached"] is False
    assert info["clean"] is True
    assert info["dirty"]["total"] == 0
    assert len(info["commit"]) >= 1
    assert info["commit_subject"] == "init commit"
    assert info["commit_at"]
    assert Path(info["root"]).resolve() == git_repo.resolve()
    assert info["error"] == ""


def test_workspace_info_dirty_counts(git_repo: Path):
    (git_repo / "a.txt").write_text("changed\n", encoding="utf-8")
    (git_repo / "b.txt").write_text("untracked\n", encoding="utf-8")
    (git_repo / "c.txt").write_text("staged\n", encoding="utf-8")
    _git(git_repo, "add", "c.txt")

    info = workspace_info(str(git_repo), use_cache=False)

    assert info["clean"] is False
    assert info["dirty"]["staged"] == 1
    assert info["dirty"]["unstaged"] == 1
    assert info["dirty"]["untracked"] == 1
    assert info["dirty"]["total"] == 3


def test_workspace_info_detached_head(git_repo: Path):
    _git(git_repo, "checkout", "-q", "--detach")
    info = workspace_info(str(git_repo), use_cache=False)
    assert info["is_git"] is True
    assert info["detached"] is True
    assert info["branch"] == ""
    assert info["commit"]


def test_workspace_info_non_git_dir(tmp_path: Path):
    plain = tmp_path / "plain"
    plain.mkdir()
    info = workspace_info(str(plain), use_cache=False)
    assert info["exists"] is True
    assert info["is_git"] is False
    assert info["error"] == ""


def test_workspace_info_missing_dir(tmp_path: Path):
    info = workspace_info(str(tmp_path / "missing"), use_cache=False)
    assert info["exists"] is False
    assert info["is_git"] is False


def test_list_and_checkout_branches(git_repo: Path):
    _git(git_repo, "branch", "feature/x")
    listing = list_branches(str(git_repo))
    assert listing["is_git"] is True
    assert listing["current"] == "main"
    assert listing["detached"] is False
    names = [item["name"] for item in listing["branches"]]
    assert "main" in names and "feature/x" in names
    assert next(item for item in listing["branches"] if item["name"] == "main")["current"] is True
    assert all(item["current"] is False for item in listing["branches"] if item["name"] != "main")

    result = checkout_branch(str(git_repo), "feature/x")
    assert result["changed"] is True
    assert result["branch"] == "feature/x"
    assert workspace_info(str(git_repo), use_cache=False)["branch"] == "feature/x"
    assert list_branches(str(git_repo))["current"] == "feature/x"

    again = checkout_branch(str(git_repo), "feature/x")
    assert again["changed"] is False
    assert again["branch"] == "feature/x"


def test_checkout_branch_rejects_invalid_and_unknown(git_repo: Path):
    with pytest.raises(ValueError):
        checkout_branch(str(git_repo), "-b")
    with pytest.raises(ValueError):
        checkout_branch(str(git_repo), "does-not-exist")
    with pytest.raises(ValueError):
        checkout_branch(str(git_repo), "")


def test_checkout_branch_dirty_conflict_keeps_branch(git_repo: Path):
    _git(git_repo, "checkout", "-q", "-b", "other")
    (git_repo / "a.txt").write_text("other\n", encoding="utf-8")
    _git(git_repo, "add", "a.txt")
    _git(git_repo, "commit", "-q", "-m", "change a")
    _git(git_repo, "checkout", "-q", "main")
    (git_repo / "a.txt").write_text("local dirty\n", encoding="utf-8")

    with pytest.raises(RuntimeError):
        checkout_branch(str(git_repo), "other")
    assert workspace_info(str(git_repo), use_cache=False)["branch"] == "main"
    assert (git_repo / "a.txt").read_text(encoding="utf-8") == "local dirty\n"


def test_branches_non_git_dir(tmp_path: Path):
    plain = tmp_path / "plain"
    plain.mkdir()
    listing = list_branches(str(plain))
    assert listing["is_git"] is False
    assert listing["branches"] == []
    with pytest.raises(ValueError):
        checkout_branch(str(plain), "main")


def test_workspace_info_empty_path():
    info = workspace_info("", use_cache=False)
    assert info["exists"] is False
    assert info["path"] == ""


def test_parse_status_branch_and_ab():
    parsed = _parse_status(
        "\n".join(
            [
                "# branch.oid abcdef1234567890",
                "# branch.head feature/x",
                "# branch.upstream origin/feature/x",
                "# branch.ab +2 -1",
                "1 .M N... 100644 100644 100644 hash hash a.txt",
                "1 A. N... 000000 100644 100644 hash hash c.txt",
                "? b.txt",
                "u UU N... 100644 100644 100644 100644 hash hash hash conflict.txt",
            ]
        )
    )
    assert parsed["head"] == "feature/x"
    assert parsed["detached"] is False
    assert parsed["ahead"] == 2 and parsed["behind"] == 1
    assert parsed["staged"] == 1 and parsed["unstaged"] == 1
    assert parsed["untracked"] == 1 and parsed["unmerged"] == 1
    assert parsed["changed"] == 4


def test_endpoint_guard_requires_token_and_registered_workspace(monkeypatch, tmp_path: Path):
    """C3：/api/workspace/* 需有效令牌（loopback 不再可信）+ 已登记/已信任工作区。"""
    from app.api import workspace as ws_api
    from app.api.workspace import workspace_info_endpoint
    from app.api_auth import get_active_token
    from app.permission.paths import canonical_path

    from app.permission import profile

    monkeypatch.setattr(wi, "_run_git", lambda path, args: (1, "", "not a git repository"))
    monkeypatch.setattr(
        ws_api, "_registered_workspace_keys", lambda: {canonical_path(tmp_path)}
    )
    # 严格档：未登记/未信任工作区 403；日常档：不要求信任，任意存在的目录可读
    monkeypatch.setattr(profile, "strict_mode_enabled", lambda settings: True)

    def _authed_req(host: str, token: str | None = None):
        token = get_active_token() if token is None else token
        headers = (
            [(b"authorization", f"bearer {token}".encode())] if token else []
        )
        return Request(
            {
                "type": "http",
                "method": "GET",
                "path": "/api/workspace/info",
                "headers": headers,
                "client": (host, 12345),
            }
        )

    ok = workspace_info_endpoint(
        _authed_req("127.0.0.1"), path=str(tmp_path), refresh=True
    )
    assert ok["path"]

    # 没有令牌：即使 loopback 也 401
    with pytest.raises(HTTPException) as exc:
        workspace_info_endpoint(_authed_req("127.0.0.1", token=""), path=str(tmp_path))
    assert exc.value.status_code == 401
    # 令牌错误同样 401
    with pytest.raises(HTTPException) as exc:
        workspace_info_endpoint(
            _authed_req("127.0.0.1", token="wrong"), path=str(tmp_path)
        )
    assert exc.value.status_code == 401

    # 未登记/未信任工作区：严格档下带令牌也 403
    other = tmp_path / "other"
    other.mkdir()
    with pytest.raises(HTTPException) as exc:
        workspace_info_endpoint(_authed_req("127.0.0.1"), path=str(other))
    assert exc.value.status_code == 403
    # 日常档：无需信任，读取工作区信息直接可用
    monkeypatch.setattr(profile, "strict_mode_enabled", lambda settings: False)
    ok2 = workspace_info_endpoint(
        _authed_req("127.0.0.1"), path=str(other), refresh=True
    )
    assert ok2["path"] == str(other)
