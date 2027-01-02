"""PR のコメント（`/speclino …`）と Approve の処理: 承認者の照合・承認・確定・回答・再検査の run。

呼び出し側のトランザクションの中で書き込み、enqueue はしない（commit のあとで呼び出し側が行う）。
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from speclino.db.models import Project
from speclino.db.repositories import (
    ApprovalRepository,
    AuditRepository,
    ProjectRepository,
    QuestionRepository,
    ReviewRunRepository,
)
from speclino.domain.pull_request import IssueCommentRef, PullRequestReviewRef
from speclino.services.approvals import attest_disposition, authorize_command, parse_commands
from speclino.services.attestations import (
    NOT_IN_PR_REASON,
    BulkAttest,
    attest,
    attest_all_in_pr,
    in_pr_findings,
    same_github_user,
)
from speclino.services.review_run_service import ReviewRunService


async def handle_comment(
    service: ReviewRunService, session: AsyncSession, cm: IssueCommentRef
) -> tuple[dict[str, Any], list[uuid.UUID]]:
    commands = parse_commands(cm.body)
    if not commands or not cm.is_pull_request:
        return {"status": "ignored", "reason": "コマンドなし"}, []
    results: list[dict[str, Any]] = []
    # ID で引く（名前で引くと、旧名を再利用した別リポジトリから旧 project の承認者・質問に
    # 触れられる）。コメントからは project を作らない: 見つからなければ承認者はいない。
    project = await ProjectRepository(session).get_by_github_id(cm.repo_id)
    # 承認者は project ごとの設定だけ。全体共通の承認者は、どのリポジトリでも承認できて
    # しまうため持たない（S52）。照合はコメントした人の GitHub ユーザー ID で行う（S61）。
    settings = project.settings if project is not None else {}
    audit = AuditRepository(session)
    latest = (
        await ReviewRunRepository(session).latest_run_for_pr(project.id, cm.issue_number)
        if project
        else None
    )
    for cmd in commands:
        decision = authorize_command(
            cmd, cm.author_login, author_id=cm.author_id, settings=settings
        )
        await audit.record(
            cm.author_login,
            f"command.{cmd.kind}",
            f"{cm.repo_full_name}#{cm.issue_number}",
            "accepted" if decision.accepted else "rejected",
            {"args": list(cmd.args), "reason": decision.reason, "url": cm.comment_url},
        )
        if not decision.accepted:
            results.append({"kind": cmd.kind, "accepted": False, "reason": decision.reason})
            continue
        if cmd.kind == "approve-spec" and project is not None:
            await ApprovalRepository(session).add(
                project_id=project.id,
                kind="approve_spec",
                target=cmd.args[0],
                content_hash=None,
                approver=cm.author_login,
                comment_url=cm.comment_url,
            )
        if cmd.kind == "attest" and not cmd.args:
            outcome = await _record_bulk_attestation(session, cm, project)
            results.append({"kind": cmd.kind, **outcome})
            continue
        if cmd.kind == "attest":
            outcome = await _record_attestation(session, cmd.args, cm, project)
            results.append({"kind": cmd.kind, **outcome})
            continue
        if cmd.kind == "answer":
            outcome = await _record_answer(session, cmd.args, cm, project, latest)
            results.append({"kind": cmd.kind, **outcome})
            continue
        results.append({"kind": cmd.kind, "accepted": True})
    # 承認・回答・再実行のあとは最新 head で再検証する（回答は親 run を持つ子 run として）
    if project is not None and latest is not None and any(r["accepted"] for r in results):
        answered = [r for r in results if r["kind"] == "answer" and r["accepted"]]
        run_id = await service.create_run_in(
            session,
            project=project,
            head_sha=latest.head_sha,
            base_sha=latest.base_sha,
            pr_number=cm.issue_number,
            trigger="comment",
            parent_run_id=answered[0]["parent_run_id"] if answered else None,
        )
        return {"status": "queued", "run_id": str(run_id), "commands": results}, [run_id]
    return {"status": "handled", "commands": results}, []


async def handle_review_approval(
    service: ReviewRunService, session: AsyncSession, rv: PullRequestReviewRef
) -> tuple[dict[str, Any], list[uuid.UUID]]:
    """承認者の PR の Approve を、その PR の要確認の確定として扱う（PR コメントと同じ規則）。

    project は ID で引き、作らない（コメントと同じ）。確定が 1 件以上あれば、その PR の最新の
    head で再検査し、ゲートのコメントと Check を更新させる。
    """
    project = await ProjectRepository(session).get_by_github_id(rv.repo_id)
    if project is None:
        return {"status": "ignored", "reason": "登録されていないリポジトリ"}, []
    outcome = await attest_all_in_pr(
        session,
        project=project,
        req=BulkAttest(
            source="pr_review",
            pr_number=rv.pr_number,
            commit_id=rv.commit_id,
            actor_login=rv.reviewer_login,
            actor_id=rv.reviewer_id,
            url=rv.review_url,
            pr_author_id=rv.pr_author_id,
        ),
    )
    result: dict[str, Any] = {
        "accepted": outcome.accepted,
        "reason": outcome.reason,
        "attested": [a.fingerprint for a in outcome.attested],
        "self_attested": [a.self_attested for a in outcome.attested],
    }
    if outcome.recheck is None:
        return {"status": "handled", **result}, []
    run_id = await service.create_run_in(
        session,
        project=project,
        head_sha=outcome.recheck.head_sha,
        base_sha=outcome.recheck.base_sha,
        pr_number=rv.pr_number,
        trigger="pr_review",
    )
    return {"status": "queued", "run_id": str(run_id), **result}, [run_id]


async def _record_bulk_attestation(
    session: AsyncSession, cm: IssueCommentRef, project: Project | None
) -> dict[str, Any]:
    """引数なしの `/speclino attest`: PR の最新の検査の要確認をすべて確定する（Approve と共通）。

    確定できないとき（検査中・未検査のコミットがある、確定するものが無い）は理由を応答と監査に
    残す（他のコマンドと同じく、webhook はコメントを書かない）。
    """
    if project is None:
        return {"accepted": False, "reason": "ワークスペースに登録されていないリポジトリ"}
    outcome = await attest_all_in_pr(
        session,
        project=project,
        req=BulkAttest(
            source="pr_comment_all",
            pr_number=cm.issue_number,
            commit_id=None,
            actor_login=cm.author_login,
            actor_id=cm.author_id,
            url=cm.comment_url,
            pr_author_id=cm.issue_author_id,
        ),
    )
    return {
        "accepted": outcome.accepted,
        "reason": outcome.reason,
        "attested": [a.fingerprint for a in outcome.attested],
        "self_attested": [a.self_attested for a in outcome.attested],
    }


async def _record_attestation(
    session: AsyncSession, args: tuple[str, ...], cm: IssueCommentRef, project: Project | None
) -> dict[str, Any]:
    """`/speclino attest <指紋> <sha256:hash> [ack]` を確定として記録する（S70）。

    承認者の照合は `authorize_command`（GitHub のユーザー ID で照合、S61）で済んでいる。確定は
    ワークスペースに属するので、ワークスペースに登録されていないリポジトリでは記録しない。actor は
    `github:<ユーザー ID>`（ログイン名は変えられ、別人に再利用されうるので識別に使わない）。
    ログイン名は監査の詳細に残す。
    確定できるのはこの PR の最新の完了した run の指摘（指紋と hash）だけ。無ければ記録せず、
    監査に拒否を残して応答で知らせる（answer の S52 と同じく、webhook はコメントを書かない）。
    """
    if project is None or project.team is None:
        return {"accepted": False, "reason": "ワークスペースに登録されていないリポジトリ"}
    if cm.author_id is None:
        # authorize_command が ID の無いコメントを承認しないので来ないが、ログイン名には戻さない
        return {"accepted": False, "reason": "コメントした人の GitHub ユーザー ID が無い"}
    actor = f"github:{cm.author_id}"
    # このコメントの PR の検査に出た指紋だけ（他の PR の指摘をここで確定させない。S52 と同じ考え方）
    if not await in_pr_findings(
        session,
        project_id=project.id,
        pr_number=cm.issue_number,
        fingerprint=args[0],
        content_hash=args[1],
    ):
        await AuditRepository(session).record(
            actor,
            "attestation.record",
            f"{project.team}:{args[0]}",
            "rejected",
            {
                "actor_login": cm.author_login,
                "content_hash": args[1],
                "via": f"pr_comment:{cm.comment_url}",
                "reason": NOT_IN_PR_REASON,
                "pr_number": cm.issue_number,
            },
        )
        return {"accepted": False, "reason": NOT_IN_PR_REASON}
    saved = await attest(
        session,
        fingerprint=args[0],
        content_hash=args[1],
        disposition=attest_disposition(args),
        actor=actor,
        actor_login=cm.author_login,
        workspace=project.team,
        project_id=project.id,
        via=f"pr_comment:{cm.comment_url}",
        # PR の作成者が自分で確定した（GitHub の ID で照合。拒否はせず印を残す。照合不可は None）
        self_attested=same_github_user(cm.author_id, cm.issue_author_id),
    )
    return {
        "accepted": True,
        "disposition": saved.disposition,
        "self_attested": saved.self_attested,
    }


async def _record_answer(
    session: AsyncSession,
    args: tuple[str, ...],
    cm: IssueCommentRef,
    project: Project | None,
    latest: Any,
) -> dict[str, Any]:
    """`/speclino answer Q-<id> <選択肢>`。head が変わっていれば stale（FR 015）。

    質問はこのコメントが付いた PR のもの（同じ project・同じ PR 番号の run の質問）に限る。
    短縮 ID は全体で引けるため、照合しないと別リポジトリの質問に回答でき、その run を親に
    した子 run で回答を取り込ませられる（S52）。見つからない場合と同じ応答にして、他の
    リポジトリの質問の有無を漏らさない。
    """
    qid, option = args[0].removeprefix("Q-"), args[1]
    qrepo = QuestionRepository(session)
    q = await qrepo.find_by_short_id(qid)
    run = await ReviewRunRepository(session).get(q.run_id) if q is not None else None
    if (
        q is None
        or run is None
        or project is None
        or run.project_id != project.id
        or run.pr_number != cm.issue_number
    ):
        return {"accepted": False, "reason": f"未回答の質問 Q-{qid} が無い"}
    options = q.options.get("options") or []
    if option not in options:
        return {"accepted": False, "reason": f"選択肢は {options} のいずれか"}
    if latest is not None and latest.head_sha != q.head_sha:
        await qrepo.set_answer(
            q.id, {"option": option, "by": cm.author_login, "stale": True}, "stale"
        )
        return {"accepted": False, "reason": "質問後に head が変わったため再確認が必要（stale）"}
    await qrepo.set_answer(
        q.id, {"option": option, "by": cm.author_login, "url": cm.comment_url}, "answered"
    )
    return {"accepted": True, "parent_run_id": q.run_id}
