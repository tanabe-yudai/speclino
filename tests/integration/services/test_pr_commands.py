"""PR コメント・レビュー・再実行の webhook: 受理しない経路と、書き込みを 1 つにまとめる性質。"""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine

from speclino.api.deps import AppState
from speclino.db.models import Approval, AuditEvent, Project, Question, ReviewRun
from speclino.db.repositories import QuestionRepository
from speclino.settings import Settings
from tests.integration.services.conftest import (
    build_state,
    open_client,
    project_id_of,
    register_repo,
    repo_id_of,
    set_project_approvers,
)
from tests.integration.services.test_api_flow import SECRET, comment_payload, pr_payload, signed

_DATABASE_URL = os.environ.get("SPECLINO_DATABASE_URL")
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(_DATABASE_URL is None, reason="SPECLINO_DATABASE_URL が未設定"),
]
BASE, HEAD, NEW_HEAD = "a" * 40, "b" * 40, "c" * 40
SPEC_HASH = "sha256:" + "0" * 64


@dataclass
class RecordingQueue:
    """enqueue された run を記録するだけで、実行しない。"""

    run_ids: list[uuid.UUID] = field(default_factory=list)

    async def enqueue(self, run_id: uuid.UUID) -> None:
        self.run_ids.append(run_id)


@dataclass
class Ctx:
    client: httpx.AsyncClient
    state: AppState
    queue: RecordingQueue
    repo: str
    engine: AsyncEngine

    async def post(
        self, payload: dict[str, Any], event: str, delivery: str | None = None
    ) -> dict[str, Any]:
        raw, headers = signed(payload, event, delivery)
        res = await self.client.post("/webhooks/github", content=raw, headers=headers)
        assert res.status_code == 200, res.text
        body: dict[str, Any] = res.json()
        return body

    async def open_pr(self, number: int, head: str = HEAD) -> uuid.UUID:
        res = await self.post(pr_payload(self.repo, head, BASE, number), "pull_request")
        return uuid.UUID(res["run_id"])

    async def comment(self, number: int, body: str, login: str = "approver") -> dict[str, Any]:
        return await self.post(comment_payload(self.repo, number, body, login), "issue_comment")

    async def ask(self, run_id: uuid.UUID, head: str = HEAD) -> uuid.UUID:
        async with self.state.session_factory() as s, s.begin():
            q = await QuestionRepository(s).add(
                run_id=run_id,
                requirement_id="R-1",
                head_sha=head,
                text="どれですか",
                options={"options": ["yes", "no"]},
            )
            return q.id

    async def question(self, question_id: uuid.UUID) -> Question:
        async with self.state.session_factory() as s:
            q = await s.get(Question, question_id)
            assert q is not None
            return q

    async def runs(self) -> list[ReviewRun]:
        pid = await project_id_of(self.engine, self.repo)
        async with self.state.session_factory() as s:
            stmt = select(ReviewRun).where(ReviewRun.project_id == pid)
            return list((await s.execute(stmt.order_by(ReviewRun.created_at))).scalars())

    async def approvals(self) -> list[Approval]:
        pid = await project_id_of(self.engine, self.repo)
        async with self.state.session_factory() as s:
            return list(
                (await s.execute(select(Approval).where(Approval.project_id == pid))).scalars()
            )

    async def command_audits(self, number: int) -> list[AuditEvent]:
        async with self.state.session_factory() as s:
            stmt = select(AuditEvent).where(AuditEvent.target == f"{self.repo}#{number}")
            return list((await s.execute(stmt.order_by(AuditEvent.ts))).scalars())


@pytest_asyncio.fixture
async def ctx(engine: AsyncEngine, tmp_path: Path) -> AsyncIterator[Ctx]:
    repo = f"e2e/cmd-{uuid.uuid4().hex[:8]}"
    await register_repo(engine, repo)
    await set_project_approvers(engine, repo, ["approver"])
    settings = Settings(env="local", role="all", github_webhook_secret=SECRET)
    state = build_state(engine, tmp_path, settings=settings)
    queue = RecordingQueue()
    state.queue = queue
    async with open_client(state) as c:
        yield Ctx(c, state, queue, repo, engine)


def rerun_payload(repo: str, event: str, head: str, numbers: list[int]) -> dict[str, Any]:
    suite = {"head_sha": head, "pull_requests": [{"number": n} for n in numbers]}
    return {
        "action": "rerequested",
        "installation": {"id": 1},
        "repository": {"full_name": repo, "id": repo_id_of(repo)},
        event: {"id": 9, "check_suite": suite} if event == "check_run" else suite,
    }


@pytest.mark.parametrize("event", ["check_run", "check_suite"])
async def test_rerun_creates_a_run_per_pr(ctx: Ctx, event: str) -> None:
    """再実行は PR ごとに run を作り、base は同じ PR の前の run から引き継ぐ。"""
    first = await ctx.open_pr(1)
    res = await ctx.post(rerun_payload(ctx.repo, event, HEAD, [1, 2]), event)
    runs = await ctx.runs()
    assert [(r.pr_number, r.base_sha, r.trigger) for r in runs[1:]] == [
        (1, BASE, "rerequested"),
        (2, None, "rerequested"),
    ]
    assert res == {"status": "queued", "run_id": str(runs[-1].id)}
    assert ctx.queue.run_ids == [first, runs[1].id, runs[2].id]


async def test_rerun_without_pr_creates_one_run(ctx: Ctx) -> None:
    res = await ctx.post(rerun_payload(ctx.repo, "check_suite", HEAD, []), "check_suite")
    (run,) = await ctx.runs()
    assert (run.pr_number, run.base_sha, run.head_sha) == (None, None, HEAD)
    assert res["run_id"] == str(run.id)


async def test_comment_without_command_or_pr_is_ignored(ctx: Ctx) -> None:
    await ctx.open_pr(1)
    ignored = {"status": "ignored", "reason": "コマンドなし"}
    assert await ctx.comment(1, "LGTM") == ignored
    on_issue = comment_payload(ctx.repo, 1, f"/speclino approve-spec {SPEC_HASH}", "approver")
    del on_issue["issue"]["pull_request"]
    assert await ctx.post(on_issue, "issue_comment") == ignored
    assert await ctx.command_audits(1) == [] and await ctx.approvals() == []
    assert len(await ctx.runs()) == 1


async def test_rerun_command_is_open_to_anyone(ctx: Ctx) -> None:
    first = await ctx.open_pr(1)
    res = await ctx.comment(1, "/speclino rerun", "stranger")
    assert res["commands"] == [{"kind": "rerun", "accepted": True}]
    runs = await ctx.runs()
    assert [(r.trigger, r.head_sha, r.base_sha) for r in runs[1:]] == [("comment", HEAD, BASE)]
    assert ctx.queue.run_ids == [first, uuid.UUID(res["run_id"])]


async def test_accepted_command_without_run_starts_nothing(ctx: Ctx) -> None:
    """検査の無い PR では、承認は記録するが run は作らない。"""
    res = await ctx.comment(5, f"/speclino approve-spec {SPEC_HASH}")
    assert res == {
        "status": "handled",
        "commands": [{"kind": "approve-spec", "accepted": True}],
    }
    assert [(a.target, a.approver) for a in await ctx.approvals()] == [(SPEC_HASH, "approver")]
    assert await ctx.runs() == [] and ctx.queue.run_ids == []


async def test_each_command_is_authorized_and_audited(ctx: Ctx) -> None:
    """1 つのコメントに複数のコマンドがあれば、それぞれ判定して監査に残し、run は 1 つだけ作る。"""
    await ctx.open_pr(1)
    other = "sha256:" + "1" * 64
    commands = [f"/speclino approve-spec {t}" for t in ("bad", SPEC_HASH, other)]
    res = await ctx.comment(1, "\n".join(commands))
    assert [r["accepted"] for r in res["commands"]] == [False, True, True]
    audits = await ctx.command_audits(1)
    assert sorted(a.decision for a in audits) == ["accepted", "accepted", "rejected"]
    assert {(a.actor, a.action) for a in audits} == {("approver", "command.approve-spec")}
    assert {a.target for a in await ctx.approvals()} == {SPEC_HASH, other}
    assert len(await ctx.runs()) == 2


@pytest.mark.parametrize(
    "command",
    [
        f"/speclino approve-spec {SPEC_HASH}",
        "/speclino attest",
        f"/speclino attest fp {SPEC_HASH}",
        "/speclino answer Q-00000000 yes",
    ],
)
async def test_unregistered_repo_has_no_approver(ctx: Ctx, command: str) -> None:
    """登録されていないリポジトリのコメントは承認者がいない。project も作らない。"""
    unknown = f"{ctx.repo}-unknown"
    res = await ctx.post(comment_payload(unknown, 1, command, "approver"), "issue_comment")
    assert res["status"] == "handled"
    assert [(r["accepted"], r["reason"]) for r in res["commands"]] == [
        (False, "approver は承認者ではない（監査に記録）")
    ]
    async with ctx.state.session_factory() as s:
        stmt = select(Project).where(Project.repo_full_name == unknown)
        assert (await s.execute(stmt)).first() is None


async def test_review_on_unregistered_repo_is_ignored(ctx: Ctx) -> None:
    unknown = f"{ctx.repo}-unknown"
    payload = {
        "action": "submitted",
        "installation": {"id": 1},
        "repository": {"full_name": unknown, "id": repo_id_of(unknown)},
        "pull_request": {"number": 1, "user": {"login": "dev", "id": 5}},
        "review": {
            "state": "approved",
            "commit_id": HEAD,
            "user": {"login": "approver", "id": 6},
            "html_url": "https://r/1",
        },
    }
    res = await ctx.post(payload, "pull_request_review")
    assert res == {"status": "ignored", "reason": "登録されていないリポジトリ"}


async def test_attest_needs_a_workspace(ctx: Ctx) -> None:
    """project があってもワークスペースに属さなければ、個別の確定は記録しない。"""
    await ctx.open_pr(1)
    async with ctx.state.session_factory() as s, s.begin():
        project = await s.get(Project, await project_id_of(ctx.engine, ctx.repo))
        assert project is not None
        team, project.team = project.team, None
    try:
        res = await ctx.comment(1, f"/speclino attest fp {SPEC_HASH}")
    finally:
        async with ctx.state.session_factory() as s, s.begin():
            project = await s.get(Project, await project_id_of(ctx.engine, ctx.repo))
            assert project is not None
            project.team = team
    assert res["status"] == "handled"
    assert res["commands"] == [
        {
            "kind": "attest",
            "accepted": False,
            "reason": "ワークスペースに登録されていないリポジトリ",
        }
    ]


async def test_answer_with_unknown_option_keeps_the_question_open(ctx: Ctx) -> None:
    qid = await ctx.ask(await ctx.open_pr(1))
    res = await ctx.comment(1, f"/speclino answer Q-{str(qid)[:8]} maybe")
    assert res["commands"] == [
        {"kind": "answer", "accepted": False, "reason": "選択肢は ['yes', 'no'] のいずれか"}
    ]
    q = await ctx.question(qid)
    assert (q.status, q.answer) == ("open", None)
    assert len(await ctx.runs()) == 1


async def test_answer_from_another_pr_is_rejected(ctx: Ctx) -> None:
    qid = await ctx.ask(await ctx.open_pr(1))
    await ctx.open_pr(2)
    short = str(qid)[:8]
    res = await ctx.comment(2, f"/speclino answer Q-{short} yes")
    assert res["commands"] == [
        {"kind": "answer", "accepted": False, "reason": f"未回答の質問 Q-{short} が無い"}
    ]
    assert (await ctx.question(qid)).status == "open"


async def test_answer_after_new_head_is_stale(ctx: Ctx) -> None:
    """質問の後に head が変わっていれば、回答は stale として残し、再開しない。"""
    qid = await ctx.ask(await ctx.open_pr(1))
    await ctx.open_pr(1, NEW_HEAD)
    res = await ctx.comment(1, f"/speclino answer Q-{str(qid)[:8]} yes")
    assert res["status"] == "handled"
    assert res["commands"] == [
        {
            "kind": "answer",
            "accepted": False,
            "reason": "質問後に head が変わったため再確認が必要（stale）",
        }
    ]
    q = await ctx.question(qid)
    assert (q.status, q.answer) == ("stale", {"option": "yes", "by": "approver", "stale": True})
    assert len(await ctx.runs()) == 2


async def test_answer_starts_a_child_run(ctx: Ctx) -> None:
    parent = await ctx.open_pr(1)
    qid = await ctx.ask(parent)
    res = await ctx.comment(1, f"/speclino answer Q-{str(qid)[:8]} yes")
    assert res["commands"] == [
        {"kind": "answer", "accepted": True, "parent_run_id": str(parent)},
    ]
    q = await ctx.question(qid)
    assert (q.status, q.answer) == (
        "answered",
        {"option": "yes", "by": "approver", "url": "https://c/1"},
    )
    child = (await ctx.runs())[-1]
    assert (str(child.id), child.parent_run_id) == (res["run_id"], parent)


async def test_failure_leaves_nothing_and_redelivery_succeeds(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch
) -> None:
    """run を作れなければ、承認・監査・重複排除の記録も残らず、同じ配信をやり直せる。"""
    first = await ctx.open_pr(1)
    payload = comment_payload(ctx.repo, 1, f"/speclino approve-spec {SPEC_HASH}", "approver")
    delivery = uuid.uuid4().hex

    async def fail(*args: object, **kwargs: object) -> uuid.UUID:
        raise RuntimeError("run を作れない")

    with monkeypatch.context() as m:
        m.setattr(ctx.state.service, "create_run_in", fail)
        with pytest.raises(RuntimeError, match="run を作れない"):
            await ctx.post(payload, "issue_comment", delivery)
    assert await ctx.approvals() == [] and await ctx.command_audits(1) == []
    assert ctx.queue.run_ids == [first]

    res = await ctx.post(payload, "issue_comment", delivery)
    assert res["status"] == "queued"
    assert len(await ctx.approvals()) == 1 and len(await ctx.command_audits(1)) == 1
    assert ctx.queue.run_ids == [first, uuid.UUID(res["run_id"])]


async def test_enqueue_failure_lets_the_delivery_be_retried(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch
) -> None:
    """キューに入れられなければ配信の記録を消す。再配信で作り直し、前の run は置き換える。"""
    await ctx.open_pr(1)
    payload = comment_payload(ctx.repo, 1, f"/speclino approve-spec {SPEC_HASH}", "approver")
    delivery = uuid.uuid4().hex

    async def fail(run_id: uuid.UUID) -> None:
        raise RuntimeError("キューに入れられない")

    with monkeypatch.context() as m:
        m.setattr(ctx.queue, "enqueue", fail)
        with pytest.raises(RuntimeError, match="キューに入れられない"):
            await ctx.post(payload, "issue_comment", delivery)
    res = await ctx.post(payload, "issue_comment", delivery)
    assert res["status"] == "queued"
    assert [r.exec_state for r in await ctx.runs()] == ["superseded", "superseded", "queued"]
    assert (await ctx.post(payload, "issue_comment", delivery))["status"] == "duplicate"
