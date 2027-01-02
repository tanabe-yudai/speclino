"""GitHub Webhook（web ロール）。署名検証 → delivery_id 重複排除 → run 作成 or コマンド処理。

Check の作成・更新は鍵を持つ worker が行う。ここでは DB への記録とキュー投入だけ。

重複排除の記録と、その配信で行う DB の書き込み（project の解決・承認・回答・run の作成）は
1 つのトランザクションにする（S53）。処理が途中で失敗すれば記録も残らず、再配信で処理し直せる。
キュー投入は commit のあとで行い、失敗したら記録を消して 500 を返す（再配信で同じ PR の run を
作り直しても、`supersede_open_runs` が古い run を superseded にするので二重に公開されない）。

project はペイロードの `repository.id` で決める。名前は改名後に別リポジトリへ再利用されうるため、
名前で引くと別リポジトリの承認者・質問・run に触れてしまう。
"""

from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from speclino.adapters.github.types import WebhookEvent
from speclino.adapters.github.webhook import (
    extract_comment,
    extract_pr,
    extract_rerun,
    extract_review_approval,
    parse_event,
    verify_signature,
)
from speclino.api.deps import AppState, get_state
from speclino.api.errors import api_error, error_responses
from speclino.db.repositories import ReviewRunRepository, WebhookDeliveryRepository
from speclino.services.pr_commands import handle_comment, handle_review_approval
from speclino.services.workspaces import resolve_github_project

router = APIRouter(prefix="/webhooks", tags=["webhooks"])


@router.post("/github", responses=error_responses(401))
async def github_webhook(request: Request, state: AppState = Depends(get_state)) -> dict[str, Any]:
    body = await request.body()
    secret = state.settings.github_webhook_secret
    must_verify = state.settings.env != "local" or bool(secret)
    if must_verify and (
        not secret or not verify_signature(secret, body, request.headers.get("X-Hub-Signature-256"))
    ):
        raise api_error(401, "invalid_signature", "署名が不正")
    event = parse_event(dict(request.headers), body)
    async with state.session_factory() as session, session.begin():
        deliveries = WebhookDeliveryRepository(session)
        if not await deliveries.mark_if_new(event.delivery_id, event.event, event.action):
            return {"status": "duplicate", "delivery_id": event.delivery_id}
        result, queued = await _dispatch(state, session, event)
    try:
        for run_id in queued:
            await state.queue.enqueue(run_id)
    except Exception:
        async with state.session_factory() as session, session.begin():
            await WebhookDeliveryRepository(session).forget(event.delivery_id)
        raise
    return result


async def _dispatch(
    state: AppState, session: AsyncSession, event: WebhookEvent
) -> tuple[dict[str, Any], list[uuid.UUID]]:
    """イベントごとの DB の書き込み。戻り値は応答と、commit 後に enqueue する run。"""
    if event.event == "pull_request" and (pr := extract_pr(event.payload)) is not None:
        project = await resolve_github_project(
            session,
            github_repo_id=pr.repo_id,
            repo_full_name=pr.repo_full_name,
            installation_id=pr.installation_id,
            actor="webhook",
        )
        run_id = await state.service.create_run_in(
            session,
            project=project,
            head_sha=pr.head_sha,
            base_sha=pr.base_sha,
            pr_number=pr.pr_number,
            trigger=f"pull_request.{event.action}",
            pr_author_id=pr.author_id,
        )
        return {"status": "queued", "run_id": str(run_id), "fork": pr.is_fork}, [run_id]

    if event.event in ("check_run", "check_suite") and (rr := extract_rerun(event.payload)):
        project = await resolve_github_project(
            session,
            github_repo_id=rr.repo_id,
            repo_full_name=rr.repo_full_name,
            installation_id=rr.installation_id,
            actor="webhook",
        )
        runs = ReviewRunRepository(session)
        queued: list[uuid.UUID] = []
        for pr_number in rr.pr_numbers or [None]:  # type: ignore[list-item]
            latest = await runs.latest_run_for_pr(project.id, pr_number)
            queued.append(
                await state.service.create_run_in(
                    session,
                    project=project,
                    head_sha=rr.head_sha,
                    base_sha=latest.base_sha if latest else None,
                    pr_number=pr_number,
                    trigger="rerequested",
                )
            )
        return {"status": "queued", "run_id": str(queued[-1])}, queued

    if event.event == "issue_comment" and (cm := extract_comment(event.payload)) is not None:
        return await handle_comment(state.service, session, cm)

    if (
        event.event == "pull_request_review"
        and (rv := extract_review_approval(event.payload)) is not None
    ):
        return await handle_review_approval(state.service, session, rv)

    return {"status": "ignored", "event": event.event, "action": event.action}, []
