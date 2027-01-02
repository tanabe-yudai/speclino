"""PR への操作（コメント・レビュー）の参照。"""

from __future__ import annotations

from speclino.domain.common import IRModel


class IssueCommentRef(IRModel):
    """issue_comment(created) イベントから抽出した参照。"""

    repo_full_name: str
    repo_id: int
    installation_id: int
    issue_number: int
    body: str
    author_login: str
    # コメントした人の GitHub ユーザー ID（`comment.user.id`）。承認者は ID で照合する（S61）。
    # ペイロードに無ければ None（照合側で承認しない側に倒す）
    author_id: int | None
    comment_url: str
    is_pull_request: bool
    # issue（PR）の作成者の GitHub ユーザー ID（S70: 自己確定の照合。コメントした人は author_id）。
    # ペイロードに無ければ None（照合できない）
    issue_author_id: int | None = None


class PullRequestReviewRef(IRModel):
    """pull_request_review(submitted) の Approve から抽出した参照。"""

    repo_full_name: str
    repo_id: int
    installation_id: int
    pr_number: int
    # レビューを付けたコミット（`review.commit_id`）。古いコミットへの Approve で新しい変更を
    # 確定しないよう、run の head と照合する
    commit_id: str
    reviewer_login: str
    # レビューした人の GitHub ユーザー ID。承認者は ID で照合する。無ければ None（承認しない側）
    reviewer_id: int | None
    review_url: str
    # PR の作成者の GitHub ユーザー ID（自己確定の照合）。無ければ None
    pr_author_id: int | None = None
