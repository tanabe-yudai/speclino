"""base の Code IR を head の run で再利用するときの、snapshot の付け替え。"""

from __future__ import annotations

from speclino.domain.code_ir import CodeIR, Event, Path, StateUpdate, UnknownCause
from speclino.domain.common import SnapshotRef, SourceRef


def _rebase_ref(ref: SourceRef | None, snapshot_id: str) -> SourceRef | None:
    return ref.model_copy(update={"snapshot_id": snapshot_id}) if ref is not None else None


def _rebase_refs[T: (StateUpdate, Event, UnknownCause)](
    items: list[T], snapshot_id: str
) -> list[T]:
    """`source_ref` を1つ持つ IR 要素のリストの snapshot_id を揃える。

    `Path.state_updates` / `Path.events` / `Path.unknown_causes` / `CodeIR.unknown_causes` で
    共通の形をまとめる。
    """
    return [
        item.model_copy(update={"source_ref": _rebase_ref(item.source_ref, snapshot_id)})
        for item in items
    ]


def _rebase_path(path: Path, snapshot_id: str) -> Path:
    return path.model_copy(
        update={
            "state_updates": _rebase_refs(path.state_updates, snapshot_id),
            "events": _rebase_refs(path.events, snapshot_id),
            "outcome": path.outcome.model_copy(
                update={"source_ref": _rebase_ref(path.outcome.source_ref, snapshot_id)}
            ),
            "unknown_causes": _rebase_refs(path.unknown_causes, snapshot_id),
            "source_refs": [
                r.model_copy(update={"snapshot_id": snapshot_id}) for r in path.source_refs
            ],
        }
    )


def rebase_snapshot(code: CodeIR, snapshot: SnapshotRef) -> CodeIR:
    """S41c: 再利用する base の Code IR の snapshot を head のものに差し替える。

    トップレベルの `snapshot` だけでなく、経路内の各 `source_ref.snapshot_id` も揃える。
    揃えないと、findings の `code_refs` に base の snapshot_id（base_sha）が残ってしまい、
    「再利用の有無で findings が変わらない」（同じ入力 → 同じ結果）という決定性が、
    base_sha と head_sha が異なる通常のケースで壊れる。symbol / path / line 等の中身は変えない
    （どのファイルのどこかという内容は base のまま。「どの run の結果として見せるか」という
    識別子だけを揃える）。
    """
    sid = snapshot.snapshot_id
    return code.model_copy(
        update={
            "snapshot": snapshot,
            "paths": [_rebase_path(p, sid) for p in code.paths],
            "unknown_causes": _rebase_refs(code.unknown_causes, sid),
        }
    )


__all__ = ["rebase_snapshot"]
