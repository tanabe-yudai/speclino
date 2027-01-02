"""services 統合テスト共通の準備（Postgres エンジンと後片付け、アプリの組み立て）。"""

from __future__ import annotations

import json
import os
import uuid
import zlib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest_asyncio
from sqlalchemy import text as sql_text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine

from speclino.adapters.localgit.local_code_host import LocalCodeHost
from speclino.adapters.queue.inprocess import InProcessQueue
from speclino.adapters.storage.fs import FileSystemBlobStore
from speclino.api.app import create_app
from speclino.api.deps import AppState
from speclino.db.models import Base
from speclino.services.cost_guard import CostGuard
from speclino.services.review_run_service import ReviewRunConfig, ReviewRunService
from speclino.settings import Settings

_DATABASE_URL = os.environ.get("SPECLINO_DATABASE_URL")


def login_id(login: str) -> int:
    """テスト用の GitHub ユーザー ID（ログイン名から決まる固定値）。コメントのペイロードも使う。"""
    return zlib.crc32(f"user:{login}".encode())


async def set_project_approvers(engine: AsyncEngine, repo: str, approvers: list[str]) -> None:
    """project の承認者を設定する（PR コマンドの承認者は project ごとの設定だけ。S52）。

    照合は GitHub のユーザー ID だけで行うので（S61）、`login_id` の ID も一緒に保存する。
    """
    async with engine.begin() as conn:
        result = await conn.execute(
            sql_text(
                "UPDATE projects SET settings = settings || CAST(:patch AS jsonb) "
                "WHERE repo_full_name = :repo"
            ),
            {
                "patch": json.dumps(
                    {"approvers": approvers, "approver_ids": [login_id(a) for a in approvers]}
                ),
                "repo": repo,
            },
        )
        assert result.rowcount == 1, f"{repo} の project が無い"


E2E_TEAM = "e2e-ws"


def repo_id_of(repo: str) -> int:
    """テスト用のリポジトリ ID（名前から決まる固定値）。webhook のペイロードもこれを使う。"""
    return zlib.crc32(repo.encode())


async def register_repo(
    engine: AsyncEngine,
    repo: str,
    members: dict[str, str] | None = None,
    team: str = E2E_TEAM,
    legacy: bool = False,
) -> None:
    """ワークスペースを作り、メンバーを入れ、repo をそのワークスペースに登録する（S53）。

    API で run が見えるのは登録済みリポジトリだけなので、API を通すテストはこれを先に呼ぶ。
    project がまだ無ければ作る（本番では webhook か管理 CLI が作る）。members は uid → role。
    dev 認証の既定の利用者は "dev"。github_repo_id は `repo_id_of(repo)`。legacy=True なら
    ID を埋めない（S53 より前に作られた行の再現）。
    """
    github_repo_id = None if legacy else repo_id_of(repo)
    members = {"dev": "member"} if members is None else members
    async with engine.begin() as conn:
        await conn.execute(
            sql_text(
                "INSERT INTO teams (team, approvers) VALUES (:t, '[]') ON CONFLICT DO NOTHING"
            ),
            {"t": team},
        )
        for uid, role in members.items():
            await conn.execute(
                sql_text(
                    "INSERT INTO workspace_members (team, uid, role) VALUES (:t, :u, :r) "
                    "ON CONFLICT (team, uid) DO UPDATE SET role = EXCLUDED.role"
                ),
                {"t": team, "u": uid, "r": role},
            )
        await conn.execute(
            sql_text(
                "INSERT INTO projects (id, repo_full_name, default_branch, settings) "
                "VALUES (gen_random_uuid(), :r, 'main', '{}') ON CONFLICT DO NOTHING"
            ),
            {"r": repo},
        )
        await conn.execute(
            sql_text(
                "UPDATE projects SET team = :t, "
                "github_repo_id = COALESCE(:gid, github_repo_id) WHERE repo_full_name = :r"
            ),
            {"t": team, "r": repo, "gid": github_repo_id},
        )


async def project_id_of(engine: AsyncEngine, repo: str) -> uuid.UUID:
    """repo の project の ID（run は project の ID で作る。S53）。"""
    async with engine.connect() as conn:
        pid = (
            await conn.execute(
                sql_text("SELECT id FROM projects WHERE repo_full_name = :r"), {"r": repo}
            )
        ).scalar_one()
    return uuid.UUID(str(pid))


def build_state(
    engine: AsyncEngine,
    tmp_path: Path,
    *,
    host: LocalCodeHost | None = None,
    settings: Settings | None = None,
    config: ReviewRunConfig | None = None,
    cost_guard: CostGuard | None = None,
) -> AppState:
    """ローカルの部品でアプリの状態を組み立てる。

    enqueue した run はその場で最後まで実行する。既定は、リポジトリもエージェントも無い構成。
    """
    host = host or LocalCodeHost(repos={})
    factory = async_sessionmaker(engine, expire_on_commit=False)
    queue = InProcessQueue(lambda run_id: service.execute(run_id), immediate=True)
    blobs = FileSystemBlobStore(tmp_path / "blobs")
    config = config or ReviewRunConfig(agent_enabled=False)
    service = ReviewRunService(factory, host, queue, blobs, config, cost_guard=cost_guard)
    settings = settings or Settings(env="local", role="all")
    return AppState(settings, engine, factory, host, queue, blobs, service)


@asynccontextmanager
async def open_client(
    state: AppState, base_url: str = "http://t", headers: dict[str, str] | None = None
) -> AsyncIterator[httpx.AsyncClient]:
    """state のアプリを起動し、そこにつながる HTTP クライアントを渡す。"""
    app = create_app(state.settings, state)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=base_url, headers=headers
        ) as client,
    ):
        yield client


@pytest_asyncio.fixture
async def engine() -> AsyncIterator[AsyncEngine]:
    assert _DATABASE_URL is not None
    eng = create_async_engine(_DATABASE_URL)
    async with eng.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield eng
    async with eng.begin() as conn:
        # 依存順に消す（projects ← review_runs ← findings / run_events / audit_events / approvals）
        pid = "SELECT id FROM projects WHERE repo_full_name LIKE 'e2e/%' OR team LIKE 'e2e-%'"
        rid = f"SELECT id FROM review_runs WHERE project_id IN ({pid})"
        # 知識レジストリ（S62）。projects と teams より先に消す
        ws = "SELECT team FROM teams WHERE team LIKE 'e2e-%'"
        await conn.execute(
            sql_text(
                "DELETE FROM artifact_revisions WHERE artifact_id IN "
                f"(SELECT id FROM artifacts WHERE workspace IN ({ws}))"
            )
        )
        for table in ("artifacts", "bundles", "knowledge_fetches", "attestations", "sync_plans"):
            await conn.execute(sql_text(f"DELETE FROM {table} WHERE workspace IN ({ws})"))
        await conn.execute(sql_text(f"DELETE FROM sync_tokens WHERE team IN ({ws})"))
        await conn.execute(
            sql_text(
                "DELETE FROM audit_events WHERE (action LIKE 'knowledge.%' "
                "OR action = 'attestation.record') AND target LIKE 'e2e-%'"
            )
        )
        # LLM 支援の評価の記録（S70）。テストはモデル名を fake- で始める
        await conn.execute(sql_text("DELETE FROM llm_assessments WHERE key LIKE '%\"fake-%'"))
        for table, col, sub in (
            ("findings", "run_id", rid),
            ("run_events", "run_id", rid),
            ("evidence", "run_id", rid),
            ("tool_executions", "run_id", rid),
            ("questions", "run_id", rid),
            ("cost_ledger", "run_id", rid),
            ("audit_events", "run_id", rid),
            ("agent_supplements", "run_id", rid),
            ("review_runs", "project_id", pid),
            ("approvals", "project_id", pid),
            ("projects", "id", pid),
        ):
            await conn.execute(sql_text(f"DELETE FROM {table} WHERE {col} IN ({sub})"))
        # チーム規約・ワークスペースのテストは e2e- で始まるチームを使う
        await conn.execute(sql_text("DELETE FROM a2a_tasks WHERE owner LIKE 'e2e-%'"))
        # A2A の監査は run に紐づかない（target がワークスペース）
        await conn.execute(
            sql_text("DELETE FROM audit_events WHERE action LIKE 'a2a.%' AND target LIKE 'e2e-%'")
        )
        await conn.execute(
            sql_text(
                "DELETE FROM audit_events WHERE action = 'workspace.create' AND target LIKE 'e2e-%'"
            )
        )
        for table in (
            "mcp_tokens",
            "repo_link_attempts",
            "workspace_invitations",
            "policy_revisions",
            "workspace_members",
            "teams",
        ):
            await conn.execute(sql_text(f"DELETE FROM {table} WHERE team LIKE 'e2e-%'"))
        # プロフィールのテストは e2e- で始まる uid を使う
        await conn.execute(sql_text("DELETE FROM user_profiles WHERE uid LIKE 'e2e-%'"))
    await eng.dispose()
