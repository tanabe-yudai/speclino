"""run の実行の途中で失敗・追い越し・費用切れが起きたときに、何が保存され公開されるか。

実 PostgreSQL ＋ ローカル git（GitHub なし）。`SPECLINO_DATABASE_URL` が未設定なら skip。
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine

from speclino.adapters.llm.scripted import ScriptedJsonLlm, ScriptedLlm, call, text
from speclino.adapters.localgit.local_code_host import LocalCodeHost
from speclino.api.deps import AppState
from speclino.db.models import AuditEvent, FindingRecord, ReviewRun, RunEvent
from speclino.db.repositories import (
    FindingRepository,
    ReviewRunRepository,
    RunEventRepository,
)
from speclino.domain.finding import Findings
from speclino.services import review_run_service
from speclino.services.cost_guard import CostGuard, InMemoryLedger
from speclino.services.knowledge_inputs import make_knowledge_resolver
from speclino.services.replay_service import DETERMINISTIC_FINDINGS, replay_bundle
from speclino.services.review_run_service import ReviewRunConfig
from speclino.services.spec_pr_bot import SPEC_BOT_MARKER
from tests.agent.test_investigation import DEEP_SERVICE
from tests.integration.services.conftest import (
    build_state,
    project_id_of,
    register_repo,
    repo_id_of,
)
from tests.integration.services.test_replay_bundle import approve_orders_knowledge
from tests.integration.services.test_review_run_service import git, make_demo_repo

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(os.environ.get("SPECLINO_DATABASE_URL") is None, reason="DB 未設定"),
]

RULE = "R-CANCEL-04"
RESOLVE_STEPS = [[call("analyze_focus", rule_id=RULE, depth=4)], [text("深さ 4 で確認した")]]


class HookedHost(LocalCodeHost):
    """head のスナップショットを取る直前に 1 回だけ割り込め、コメントの更新を数えるリポジトリ。"""

    before_snapshot: Callable[[], Awaitable[object]] | None = None
    comment_upserts: int = 0

    async def upsert_comment(self, repo: str, issue_number: int, marker: str, body: str) -> int:
        self.comment_upserts += 1
        return await super().upsert_comment(repo, issue_number, marker, body)

    async def fetch_snapshot(self, repo: str, sha: str, dest_dir: Path) -> Path:
        hook, self.before_snapshot = self.before_snapshot, None
        if hook is not None:
            await hook()
        return await super().fetch_snapshot(repo, sha, dest_dir)


@dataclass
class Demo:
    """在庫復元をヘルパーの奥に隠した head。既定の深さでは R-CANCEL-04 が UNKNOWN になる。"""

    engine: AsyncEngine
    tmp: Path
    slug: str
    repo: str
    host: HookedHost
    base: str
    head: str

    def state(self, config: ReviewRunConfig, guard: CostGuard | None = None) -> AppState:
        return build_state(self.engine, self.tmp, host=self.host, config=config, cost_guard=guard)

    async def run(self, state: AppState, pr_number: int = 1) -> uuid.UUID:
        return await state.service.create_run(
            project_id=await project_id_of(self.engine, self.repo),
            head_sha=self.head,
            base_sha=self.base,
            pr_number=pr_number,
            trigger="test",
        )

    def artifacts(self, run_id: uuid.UUID) -> Path:
        return self.tmp / "blobs" / "runs" / str(run_id)


@pytest_asyncio.fixture
async def demo(engine: AsyncEngine, tmp_path: Path) -> Demo:
    ScriptedLlm.reset()
    slug = f"e2e-stg-{uuid.uuid4().hex[:8]}"
    repo = f"e2e/{slug}"
    await register_repo(engine, repo, {"owner1": "owner"}, team=slug)
    root = tmp_path / "repo"
    base, _, _ = make_demo_repo(root)
    git(root, "checkout", "-q", "-b", "deep", base)
    (root / "examples" / "orders" / "app" / "service.py").write_text(DEEP_SERVICE)
    git(root, "commit", "-qam", "head: restore behind helpers")
    head = git(root, "rev-parse", "HEAD")
    host = HookedHost(repos={repo: root}, repo_ids={repo: repo_id_of(repo)})
    return Demo(engine, tmp_path, slug, repo, host, base, head)


async def _load(
    state: AppState, run_id: uuid.UUID
) -> tuple[ReviewRun, dict[str, FindingRecord], list[RunEvent]]:
    async with state.session_factory() as s:
        run = await ReviewRunRepository(s).get(run_id)
        assert run is not None
        findings = await FindingRepository(s).list_for_run(run_id)
        events = await RunEventRepository(s).list_for_run(run_id)
    return run, {f.requirement_id: f for f in findings}, list(events)


# ---------------------------------------------------------------- 実行の失敗


async def test_unexpected_error_is_published_as_an_incomplete_check(
    demo: Demo, monkeypatch: pytest.MonkeyPatch
) -> None:
    """検査の途中の予期しない例外は、適合ではなく失敗として記録・公開する。"""

    def boom(_req: object) -> object:
        raise RuntimeError("boom")

    monkeypatch.setattr(review_run_service, "run_check", boom)
    state = demo.state(ReviewRunConfig(agent_enabled=False))
    run_id = await demo.run(state)
    run, findings, events = await _load(state, run_id)
    assert (run.exec_state, run.gate_status) == ("failed", None)
    assert run.manifest is None and run.artifacts_uri is None and findings == {}
    assert events[-1].payload == {
        "exec_state": "failed",
        "gate": None,
        "error": "実行障害: RuntimeError: boom",
        "publish": "publish",
    }
    check = demo.host.checks[1]
    assert (check["status"], check["conclusion"]) == ("completed", "action_required")
    assert (check["title"], check["summary"]) == (
        "検証を完了できなかった",
        "実行障害: RuntimeError: boom",
    )
    assert demo.host.comments == []


async def test_failure_after_the_check_keeps_what_was_decided(
    demo: Demo, monkeypatch: pytest.MonkeyPatch
) -> None:
    """成果物の保存で失敗しても、そこまでに決まった判定は保存する。ゲートは公開しない。"""
    state = demo.state(ReviewRunConfig(agent_enabled=False))
    put = state.blobs.put
    keys: list[str] = []

    async def fail_on_second(key: str, data: bytes) -> str:
        keys.append(key)
        if len(keys) == 2:
            raise OSError("disk full")
        return await put(key, data)

    monkeypatch.setattr(state.blobs, "put", fail_on_second)
    run_id = await demo.run(state)
    run, findings, events = await _load(state, run_id)
    assert (run.exec_state, run.gate_status) == ("failed", None)
    assert findings[RULE].verdict == "UNKNOWN"
    assert run.manifest is not None and run.manifest["gate"]["status"] == "fail"
    # 1 つ目は保存できているので、場所は残る
    assert run.artifacts_uri is not None and run.artifacts_uri.endswith(str(run_id))
    assert events[-1].payload["error"] == "実行障害: OSError: disk full"
    assert events[-1].payload["gate"] == "fail"
    assert demo.host.checks[1]["title"] == "検証を完了できなかった"
    assert demo.host.comments == []


# ---------------------------------------------------------------- 古い run


async def test_run_overtaken_while_running_is_not_published(demo: Demo) -> None:
    """実行中に同じ PR の新しい run ができたら、古い run は結果を残すだけで公開しない。"""
    state = demo.state(ReviewRunConfig(agent_enabled=False, spec_llm=ScriptedJsonLlm("呼ばれない")))
    newer: list[uuid.UUID] = []

    async def overtake() -> None:
        newer.append(await demo.run(state))

    demo.host.before_snapshot = overtake
    old = await demo.run(state)
    run, findings, events = await _load(state, old)
    assert run.exec_state == "superseded" and run.gate_status == "fail"
    assert findings[RULE].verdict == "UNKNOWN", "結果は履歴に残す"
    assert events[-1].payload["publish"] == "superseded"
    by_run = {c["external_id"]: c for c in demo.host.checks.values()}
    stale, current = by_run[str(old)], by_run[str(newer[0])]
    assert (stale["conclusion"], stale["title"]) == ("cancelled", "古い実行")
    assert stale["summary"] == "push により新しい run に置き換えられた"
    assert current["conclusion"] == "failure"
    assert demo.host.comment_upserts == 1, "PR コメントは新しい run だけが書く"
    async with state.session_factory() as s:
        audits = (
            await s.scalars(select(AuditEvent).where(AuditEvent.action == "publish.skip"))
        ).all()
    [skip] = [a for a in audits if a.run_id == old]
    assert (skip.decision, skip.detail) == ("skipped", {"reason": stale["summary"]})


# ---------------------------------------------------------------- 費用


async def test_agent_is_not_started_when_the_budget_is_used_up(demo: Demo) -> None:
    """費用の枠が無ければエージェントを呼ばず、未解決のまま完了する。"""
    ledger = InMemoryLedger([])
    config = ReviewRunConfig(model=ScriptedLlm(steps=RESOLVE_STEPS))
    state = demo.state(config, CostGuard(ledger, Decimal("0")))
    run, findings, events = await _load(state, await demo.run(state))
    assert (run.exec_state, run.gate_status) == ("completed", "fail")
    assert findings[RULE].verdict == "UNKNOWN"
    assert ScriptedLlm.requests == [] and ledger.rows == []
    assert [e.type for e in events] == ["state"] * 3


async def test_agent_cost_is_recorded(demo: Demo) -> None:
    """調査で使ったトークンの費用を台帳に足す。"""
    ledger = InMemoryLedger([])
    pricing = {"scripted": (Decimal("1"), Decimal("1"))}
    config = ReviewRunConfig(model=ScriptedLlm(steps=RESOLVE_STEPS))
    state = demo.state(config, CostGuard(ledger, Decimal("10"), pricing=pricing))
    run, findings, _ = await _load(state, await demo.run(state))
    assert (run.exec_state, run.gate_status) == ("completed", "pass")
    assert findings[RULE].verdict == "VERIFIED_IN_SCOPE"
    # 2 回の応答 ×（入力 1000 + 出力 200 トークン）
    assert ledger.rows == [(datetime.now(UTC).date(), Decimal("0.0024"))]


class _BrokenLedger(InMemoryLedger):
    async def add(self, day: date, *_args: Any) -> None:
        raise RuntimeError("ledger down")


async def test_cost_record_failure_fails_the_run_with_the_investigated_findings(
    demo: Demo,
) -> None:
    """費用を記録できなければ run は失敗になる。判定は調査後の値で残る。"""
    config = ReviewRunConfig(model=ScriptedLlm(steps=RESOLVE_STEPS))
    state = demo.state(config, CostGuard(_BrokenLedger([]), Decimal("10")))
    run, findings, events = await _load(state, await demo.run(state))
    assert (run.exec_state, run.gate_status, run.artifacts_uri) == ("failed", None, None)
    assert findings[RULE].verdict == "VERIFIED_IN_SCOPE"
    assert run.manifest is not None and run.manifest["gate"]["status"] == "pass"
    assert events[-1].payload["error"] == "実行障害: RuntimeError: ledger down"
    assert any(e.type == "agent.end" for e in events)


# ---------------------------------------------------------------- 仕様 PR bot


@pytest.mark.parametrize("target", ["collect_spec_changes", "generate_candidates"])
async def test_spec_bot_failure_is_only_recorded(
    demo: Demo, monkeypatch: pytest.MonkeyPatch, target: str
) -> None:
    """bot の入力の収集・候補の作成の失敗は、run の結果と Check を変えずにイベントに残す。"""

    def boom(*_args: object) -> object:
        raise ValueError("bad spec")

    monkeypatch.setattr(review_run_service, target, boom)
    if target == "generate_candidates":  # 候補の作成には、仕様の変更が要る
        root = demo.host.repos[demo.repo]
        md = root / "specs" / "orders-cancel.md"
        md.write_text(md.read_text() + "\n")
        git(root, "commit", "-qam", "spec: touch")
        demo.head = git(root, "rev-parse", "HEAD")
    state = demo.state(ReviewRunConfig(agent_enabled=False, spec_llm=ScriptedJsonLlm("{}")))
    run, _, events = await _load(state, await demo.run(state))
    [ev] = [e for e in events if e.type == "spec_bot"]
    collected = target == "collect_spec_changes"
    error = "RuntimeError: ValueError: bad spec" if collected else "ValueError: bad spec"
    assert ev.payload == {"status": "error", "error": error}
    assert events[-1] is ev
    assert not any(SPEC_BOT_MARKER in c["body"] for c in demo.host.comments)

    # bot を動かさない run（別の PR）と、結果も Check も同じ
    state.service.config.spec_llm = None
    without, _, _ = await _load(state, await demo.run(state, pr_number=2))
    assert (run.exec_state, run.gate_status) == (without.exec_state, without.gate_status)
    with_bot, ref = demo.host.checks[1], demo.host.checks[2]
    for key in ("status", "conclusion", "title", "summary", "text"):
        assert with_bot[key] == ref[key]


# ---------------------------------------------------------------- 成果物と replay


async def test_replay_matches_a_run_whose_verdict_the_agent_changed(demo: Demo) -> None:
    """調査で判定が変わっても、worker が調査前の判定も保存するので replay は一致する。"""
    pid = str(await project_id_of(demo.engine, demo.repo))
    config = ReviewRunConfig(model=ScriptedLlm(steps=RESOLVE_STEPS))
    state = demo.state(config)
    f = state.session_factory
    await approve_orders_knowledge(f, demo.slug, pid, demo.host.repos[demo.repo])
    config.resolve_knowledge = make_knowledge_resolver(f)
    run_id = await demo.run(state)
    run, findings, _ = await _load(state, run_id)
    assert run.exec_state == "completed" and findings[RULE].verdict == "VERIFIED_IN_SCOPE"

    out = demo.artifacts(run_id)
    before, after = (
        Findings.model_validate_json((out / name).read_text())
        for name in (DETERMINISTIC_FINDINGS, "findings.json")
    )
    assert {x.verdict for x in before.findings if x.requirement_id == RULE} == {"UNKNOWN"}
    assert {x.verdict for x in after.findings if x.requirement_id == RULE} == {"VERIFIED_IN_SCOPE"}
    head_root = await demo.host.fetch_snapshot(demo.repo, demo.head, demo.tmp / "head")
    base_root = await demo.host.fetch_snapshot(demo.repo, demo.base, demo.tmp / "base")
    async with f() as s:
        res = await replay_bundle(
            s, out, project_id=pid, repo_root=head_root, base_root=base_root, trusted_root=base_root
        )
    assert res.identical, res.differences
    assert res.compared > 0
