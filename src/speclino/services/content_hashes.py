"""内容だけから決まるハッシュ。検査と知識の登録・再現が、同じ計算を使う。"""

from __future__ import annotations

import json

from speclino.domain.policy import PolicyPackage
from speclino.spec import content_hash


def canonical_json(data: object) -> str:
    return json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def policy_package_hash(package: PolicyPackage) -> str:
    """規約パッケージの内容だけから決定的なハッシュを作る（S42）。

    `check_pipeline` がチーム規約から `RunInputs.team_policy_hash` を作るのに使い、
    `replay_service` は DB から解決した改訂に対して同じ関数を呼んで manifest の値と比較する。
    対象リポジトリのスナップショットが無くても再現できることが目的なので、`package` 単体
    （team / revision を含まない）から計算する。
    """
    return content_hash(canonical_json(package.model_dump(mode="json")))


__all__ = ["canonical_json", "policy_package_hash"]
