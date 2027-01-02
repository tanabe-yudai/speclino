"""S65: bundle を固定した run（services/check_pipeline.py の knowledge 経路）。DB は使わない。

`ResolvedKnowledge` を直接組み立てて渡す（DB からの解決は worker と統合テストの範囲）。
対象は examples/orders の複製（tmp_path）。
"""

from __future__ import annotations

import json
import shutil
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml

from speclino.domain.domain_spec import DomainSpec
from speclino.domain.knowledge import (
    ArtifactRevision,
    ArtifactScope,
    Bundle,
    BundleMember,
    ResolvedKnowledge,
    SpecContent,
)
from speclino.domain.policy import (
    PolicyApplicability,
    PolicyPackage,
    PolicyRevision,
    PolicyRule,
    PolicyVerifierRef,
)
from speclino.domain.spec_ir import SpecIR
from speclino.services import check_pipeline, uml_obligations
from speclino.services.check_pipeline import CheckRequest, run_check, write_result
from speclino.services.knowledge_inputs import bundle_hash
from speclino.services.knowledge_registry import content_hash as artifact_hash
from speclino.spec import load_domain, load_spec_ir
from speclino.spec.uml import PARSER_VERSION, compile_spec

REPO = Path(__file__).resolve().parents[3]
ORDERS = REPO / "examples" / "orders"
DOMAIN = load_domain(ORDERS / ".speclino" / "domain.yaml")
PROJECT = "11111111-1111-4111-8111-111111111111"
NOW = datetime(2026, 10, 5, 12, 0, tzinfo=UTC)


def block(*lines: str) -> str:
    return "```mermaid\n" + "\n".join(lines) + "\n```\n"


CLASSES = block(
    "%%@ id: vocab",
    "classDiagram",
    "    class OrderService {",
    "        +cancel_order(user, order)",
    "    }",
    "    class Inventory {",
    "        +restore(items)",
    "    }",
    "    class Audit {",
    "        +record(actor_id, action)",
    "    }",
    "    class Actor {",
    "        bool is_admin",
    "    }",
    "    class Order {",
    "        OrderStatus status",
    "    }",
    "    class OrderStatus {",
    "        <<enumeration>>",
    "        PENDING",
    "        SHIPPED",
    "        CANCELLED",
    "    }",
)


def sequence(entry: str = "OrderService.cancel_order") -> str:
    return block(
        "%%@ id: cancel",
        f"%%@ entry: {entry}",
        "sequenceDiagram",
        "    participant S as OrderService",
        "    participant I as Inventory",
        "    participant A as Audit",
        "    opt [o1] before.actor.is_admin and before.order.status == OrderStatus.PENDING",
        "        S->>I: [m1] restore(items)",
        "        S->>A: [m2] record(actor_id, action)",
        "    end",
    )


STATES = block(
    "%%@ id: status",
    "%%@ attribute: order.status",
    "stateDiagram-v2",
    "    [*] --> PENDING",
    "    PENDING --> CANCELLED: [t1] cancel",
    "    PENDING --> SHIPPED: [t2] ship",
)


def make_repo(root: Path, *, admin_only_restore: bool = False) -> Path:
    """examples/orders を根に持つ複製。bindings に図の名前の対応（上書き）を足す。"""
    app = root / "examples" / "orders" / "app"
    app.mkdir(parents=True)
    (root / "examples" / "__init__.py").write_text("")
    (root / "examples" / "orders" / "__init__.py").write_text("")
    for name in ("__init__.py", "models.py", "inventory.py", "audit.py", "service.py"):
        shutil.copy(ORDERS / "app" / name, app / name)
    shutil.copytree(ORDERS / ".speclino", root / ".speclino")
    shutil.copytree(ORDERS / "specs", root / "specs")
    if admin_only_restore:
        svc = app / "service.py"
        svc.write_text(
            svc.read_text().replace(
                "    inventory.restore(order.items)\n",
                "    if user.is_admin:\n        inventory.restore(order.items)\n",
            )
        )
    path = root / ".speclino" / "bindings.yaml"
    data = yaml.safe_load(path.read_text())
    data["behaviors"]["OrderService.cancel_order"] = data["behaviors"]["cancel_order"]
    ops = data["operations"]
    ops["Inventory.restore"] = dict(ops["inventory_restore_command"])
    ops["Audit.record"] = dict(ops["audit_record_command"])
    path.write_text(yaml.safe_dump(data, allow_unicode=True))
    return root


def spec_revision(
    name: str,
    markdown: str,
    *,
    domain: DomainSpec | None = DOMAIN,
    legacy: list[SpecIR] | None = None,
    scope: ArtifactScope | None = None,
) -> ArtifactRevision:
    result = compile_spec(markdown, domain=domain, legacy_ir=legacy or [])
    assert result.compiled is not None, result.diagnostics
    content = SpecContent(
        kind="spec",
        markdown=markdown,
        domain=domain,
        legacy_ir=legacy or [],
        scope=scope or ArtifactScope(projects=[PROJECT]),
        compiled=result.compiled,
    )
    return ArtifactRevision(
        artifact_id=f"00000000-0000-4000-8000-{abs(hash(name)) % 10**12:012d}",
        workspace="w",
        kind="spec",
        name=name,
        revision=1,
        status="active",
        content=content,
        content_hash=artifact_hash(content),
        author="a",
        approver="b",
        created_at=NOW,
    )


def knowledge(
    *specs: ArtifactRevision, policy: PolicyRevision | None = None, generation: int = 3
) -> ResolvedKnowledge:
    bundle = Bundle(
        workspace="w",
        generation=generation,
        policy_revision=policy.revision if policy else None,
        members=[
            BundleMember(
                artifact_id=s.artifact_id,
                kind="spec",
                name=s.name,
                revision=s.revision,
                content_hash=s.content_hash,
            )
            for s in specs
        ],
        scope_hash="sha256:" + "0" * 64,
        signature="hmac-sha256:test",
        created_at=NOW,
    )
    return ResolvedKnowledge(bundle=bundle, specs=list(specs), policy=policy)


def request(root: Path, k: ResolvedKnowledge | None, **kw: Any) -> CheckRequest:
    """既定の信頼側は root 自身（デフォルトブランチの先端を検査する run と同じ）。"""
    base: dict[str, Any] = {
        "repo_root": root,
        "head_sha": "WORKTREE",
        "source_roots": (".",),
        "knowledge": k,
        "now": NOW,
        "run_id": "r1",
        "trusted_root": root,
        "trusted_sha": "trusted",
    }
    base.update(kw)
    return CheckRequest(**base)


UML = "# 注文の取消\n\n" + CLASSES + "\n" + sequence() + "\n" + STATES


def by_req(findings: list[Any]) -> dict[str, Any]:
    return {f.requirement_id: f for f in findings}


def test_bundle_specs_replace_git_specs(tmp_path: Path) -> None:
    """bundle の run はリポジトリの specs/ を読まず、bundle の仕様だけで判定する。"""
    root = make_repo(tmp_path / "repo")
    res = run_check(request(root, knowledge(spec_revision("orders-uml", UML))))
    ids = {f.requirement_id for f in res.findings.findings}
    assert not any(i.startswith("R-CANCEL-") for i in ids)  # Git の旧形式の仕様は読まない
    assert res.spec_irs == []
    assert {"vocab#OrderService", "cancel#OrderService.cancel_order", "status"} <= ids
    assert "KNOWLEDGE-LOCK-001" in ids


def test_sequence_obligation_verified_and_violated(tmp_path: Path) -> None:
    good = run_check(request(make_repo(tmp_path / "g"), knowledge(spec_revision("u", UML))))
    f = by_req(good.findings.findings)["cancel#OrderService.cancel_order"]
    assert f.verdict == "VERIFIED_IN_SCOPE", f.message
    assert f.behavior_id == "OrderService.cancel_order"
    # bindings の別名のキー（Inventory.restore）が解析器のイベントの操作 ID にそろうので、呼出しを
    # 見落とさない（ずれると「呼んでいない」の偽の VIOLATED になる）

    bad_root = make_repo(tmp_path / "b", admin_only_restore=True)
    # 管理者だけが在庫を戻す実装は、図の条件（管理者・PENDING）では満たすので違反にならない。
    # 条件を所有者側にした図で違反を確かめる
    owner_seq = sequence().replace(
        "before.actor.is_admin and before.order.status == OrderStatus.PENDING",
        "not before.actor.is_admin and before.order.status == OrderStatus.PENDING",
    )
    md = "# 注文の取消\n\n" + CLASSES + "\n" + owner_seq
    bad = run_check(request(bad_root, knowledge(spec_revision("u", md))))
    f = by_req(bad.findings.findings)["cancel#OrderService.cancel_order"]
    assert (f.verdict, f.category) == ("VIOLATED", "missing_effect"), f.message


def test_unbound_entry_is_unknown(tmp_path: Path) -> None:
    md = (
        "# x\n\n"
        + CLASSES.replace(
            "+cancel_order(user, order)", "+cancel_order(user, order)\n        +refund(order)"
        )
        + "\n"
        + sequence("OrderService.refund")
    )
    res = run_check(request(make_repo(tmp_path / "r"), knowledge(spec_revision("u", md))))
    f = by_req(res.findings.findings)["cancel#OrderService.refund"]
    assert (f.verdict, f.category) == ("UNKNOWN", "unsupported_analysis")
    assert "対応する振る舞いが無い" in f.message
    assert res.gate.status == "fail"


def test_unbound_operation_is_unknown(tmp_path: Path) -> None:
    root = make_repo(tmp_path / "r")
    path = root / ".speclino" / "bindings.yaml"
    data = yaml.safe_load(path.read_text())
    del data["operations"]["Audit.record"]
    path.write_text(yaml.safe_dump(data, allow_unicode=True))
    res = run_check(request(root, knowledge(spec_revision("u", UML))))
    f = by_req(res.findings.findings)["cancel#OrderService.cancel_order"]
    assert f.verdict == "UNKNOWN" and "Audit.record" in f.message


def test_state_machine_checked_per_behavior(tmp_path: Path) -> None:
    res = run_check(request(make_repo(tmp_path / "r"), knowledge(spec_revision("u", UML))))
    status = [f for f in res.findings.findings if f.requirement_id == "status"]
    assert {f.behavior_id for f in status} == {"cancel_order", "OrderService.cancel_order"}
    assert all(f.verdict == "VERIFIED_IN_SCOPE" for f in status), [f.message for f in status]


def test_checker_exception_is_unknown_and_gate_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*_a: object, **_k: object) -> list[object]:
        raise RuntimeError("壊れた")

    monkeypatch.setattr(uml_obligations, "check_structure", boom)
    res = run_check(
        request(
            make_repo(tmp_path / "r"),
            knowledge(spec_revision("u", UML)),
            github_repo_id=None,
        )
    )
    f = by_req(res.findings.findings)["vocab#OrderService"]
    assert f.verdict == "UNKNOWN" and "壊れた" in f.message
    assert res.gate.status == "fail"


@pytest.mark.parametrize(
    ("target", "requirement_id"),
    [
        ("check_trace", "cancel#OrderService.cancel_order"),
        ("check_state_machine", "status"),
        ("RelationChecker.check", "vocab#r1"),
    ],
)
def test_every_diagram_checker_exception_is_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target: str, requirement_id: str
) -> None:
    """順序・遷移・関係の検査器の例外も、その義務だけを UNKNOWN にする。"""

    def boom(*_a: object, **_k: object) -> list[object]:
        raise RuntimeError("壊れた")

    classes = CLASSES.replace("\n```", "\n    OrderService ..> Inventory : [r1] 在庫\n```")
    md = "# 注文の取消\n\n" + classes + "\n" + sequence() + "\n" + STATES
    req = request(make_repo(tmp_path / "r"), knowledge(spec_revision("u", md)))
    normal = run_check(req).findings.findings
    monkeypatch.setattr(f"{uml_obligations.__name__}.{target}", boom)
    res = run_check(req)
    assert [f for f in res.findings.findings if f.requirement_id != requirement_id] == [
        f for f in normal if f.requirement_id != requirement_id
    ]
    broken = [f for f in res.findings.findings if "検査器の例外" in f.message]
    assert broken and {f.requirement_id for f in broken} == {requirement_id}
    assert all(f.verdict == "UNKNOWN" and "壊れた" in f.message for f in broken)


def test_analysis_exception_is_unknown_and_not_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """解析の例外は、その振る舞いを使う義務を UNKNOWN にする。同じ振る舞いは解析し直さない。"""
    analyzed: list[str] = []

    def boom(_root: object, behavior_id: str, *_a: object, **_k: object) -> object:
        analyzed.append(behavior_id)
        raise RuntimeError("解析器が壊れた")

    monkeypatch.setattr(uml_obligations, "analyze_repo", boom)
    res = run_check(request(make_repo(tmp_path / "r"), knowledge(spec_revision("u", UML))))
    findings = [
        f
        for f in res.findings.findings
        if f.requirement_id in ("cancel#OrderService.cancel_order", "status")
    ]
    assert all(f.verdict == "UNKNOWN" for f in findings)
    failed = [f.behavior_id for f in findings if "RuntimeError: 解析器が壊れた" in f.message]
    assert failed == ["OrderService.cancel_order", "OrderService.cancel_order", "cancel_order"]
    assert sorted(analyzed) == ["OrderService.cancel_order", "cancel_order"]
    unbound = [f.behavior_id for f in findings if "図の遷移を行うコードが対応に無い" in f.message]
    assert unbound == ["status"]
    assert by_req(findings)["cancel#OrderService.cancel_order"].message.startswith(
        "振る舞い OrderService.cancel_order を解析できない"
    )


def test_analysis_is_shared_only_between_specs_with_the_same_domain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """同じ振る舞いの解析結果は、domain が同じ仕様の間でだけ使い回す。"""
    analyzed: list[str] = []
    analyze = uml_obligations.analyze_repo

    def record(root: Path, behavior_id: str, *a: Any, **k: Any) -> Any:
        analyzed.append(behavior_id)
        return analyze(root, behavior_id, *a, **k)

    monkeypatch.setattr(uml_obligations, "analyze_repo", record)
    md = "# 注文の取消\n\n" + CLASSES + "\n" + sequence()
    root = make_repo(tmp_path / "r")
    name, variable = next(iter(DOMAIN.variables.items()))
    wider = DOMAIN.model_copy(update={"variables": {**DOMAIN.variables, f"{name}_other": variable}})
    same = knowledge(spec_revision("u", md), spec_revision("v", md))
    run_check(request(root, same))
    assert analyzed == ["OrderService.cancel_order"]
    analyzed.clear()
    run_check(
        request(root, knowledge(spec_revision("u", md), spec_revision("v", md, domain=wider)))
    )
    assert analyzed == ["OrderService.cancel_order"] * 2


def test_approved_spec_without_compiled_result_is_unknown(tmp_path: Path) -> None:
    rev = spec_revision("u", UML)
    rev = rev.model_copy(update={"content": rev.content.model_copy(update={"compiled": None})})
    res = run_check(request(make_repo(tmp_path / "r"), knowledge(rev)))
    f = by_req(res.findings.findings)["spec:u"]
    assert f.verdict == "UNKNOWN" and "u@1 に変換結果（compiled）が無い" in f.message
    assert f.id in [b.id for b in res.gate.blocking]
    assert res.gate.status == "fail"


def test_missing_obligation_finding_is_synthesized(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """検査器が Finding を返さなかった義務は UNKNOWN（missing_finding）で補う（5.2）。"""
    monkeypatch.setattr(uml_obligations, "check_state_machine", lambda *a, **k: [])
    res = run_check(request(make_repo(tmp_path / "r"), knowledge(spec_revision("u", UML))))
    f = by_req(res.findings.findings)["status"]
    assert (f.verdict, f.category) == ("UNKNOWN", "missing_finding")
    assert "status" in res.manifest.expected_requirement_ids


def _policy(
    rule_id: str = "MAKE-001", level: str = "mandatory", on_missing: str = "unknown"
) -> PolicyRevision:
    rule = PolicyRule(
        id=rule_id,
        version="1.0.0",
        level=level,  # type: ignore[arg-type]
        title="Makefile の標準ターゲット",
        text="setup/test/lint を持つこと",
        applies_to=PolicyApplicability(paths=["Makefile"]),
        verifier=PolicyVerifierRef(id="makefile.required_targets", version="1.0.0"),
        on_missing_input=on_missing,  # type: ignore[arg-type]
    )
    package = PolicyPackage(
        id="team-core", version="1.0.0", status="active", owner="w", rules=[rule]
    )
    return PolicyRevision(team="w", revision=7, status="active", package=package, author="a")


def test_team_policy_comes_from_the_bundle(tmp_path: Path) -> None:
    root = make_repo(tmp_path / "r")
    (root / "Makefile").write_text("test:\n\techo ok\n")
    k = knowledge(spec_revision("u", UML), policy=_policy())
    other = _policy("OTHER-001")
    res = run_check(request(root, k, team_policy=other))
    ids = {f.requirement_id.split(":", 1)[0] for f in res.findings.findings}
    assert "MAKE-001" in ids and "OTHER-001" not in ids
    assert (res.manifest.policy_team, res.manifest.policy_revision) == ("w", 7)
    assert "MAKE-001" in res.manifest.expected_requirement_ids


def test_missing_policy_finding_is_unknown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from speclino.verifiers.registry import VerifierRegistry

    monkeypatch.setattr(VerifierRegistry, "run_package", lambda self, *a: [])
    root = make_repo(tmp_path / "r")
    res = run_check(request(root, knowledge(policy=_policy())))
    f = by_req(res.findings.findings)["MAKE-001"]
    assert (f.verdict, f.category) == ("UNKNOWN", "missing_finding")
    assert res.gate_levels["MAKE-001"] == "mandatory"


def test_policy_verifier_exception_is_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from speclino.verifiers.registry import VerifierRegistry

    def boom(self: object, *a: object) -> list[object]:
        raise LookupError("未登録の検証器")

    monkeypatch.setattr(VerifierRegistry, "run_package", boom)
    res = run_check(request(make_repo(tmp_path / "r"), knowledge(policy=_policy())))
    f = by_req(res.findings.findings)["MAKE-001"]
    assert f.verdict == "UNKNOWN" and "未登録の検証器" in f.message


def test_lock_without_repo_id_is_unknown(tmp_path: Path) -> None:
    res = run_check(request(make_repo(tmp_path / "r"), knowledge(), github_repo_id=None))
    f = by_req(res.findings.findings)["KNOWLEDGE-LOCK-001"]
    assert f.verdict == "UNKNOWN" and "リポジトリ ID" in f.message
    assert res.gate.status == "fail"


def test_lock_is_checked_against_the_pinned_bundle(tmp_path: Path) -> None:
    """lock が無い checkout は S68 の判定で UNKNOWN（必須）。"""
    res = run_check(request(make_repo(tmp_path / "r"), knowledge(), github_repo_id=42))
    f = by_req(res.findings.findings)["KNOWLEDGE-LOCK-001"]
    assert f.verdict == "UNKNOWN" and f.code_refs[0].path == ".speclino/lock.json"


def test_git_specs_not_in_bundle_are_unknown(tmp_path: Path) -> None:
    res = run_check(request(make_repo(tmp_path / "r"), knowledge()))
    f = by_req(res.findings.findings)["KNOWLEDGE-SPEC-001"]
    assert f.verdict == "UNKNOWN" and "import-specs" in f.next_steps[0]


def test_manifest_records_the_bundle(tmp_path: Path) -> None:
    k = knowledge(spec_revision("u", UML), generation=5)
    res = run_check(request(make_repo(tmp_path / "r"), k))
    m = res.manifest
    assert m.bundle_generation == 5 and m.bundle_hash == bundle_hash(k.bundle)
    assert m.uml_parser_version == PARSER_VERSION
    assert m.created_at == NOW
    assert m.expected_requirement_ids[:5] == [
        "vocab#OrderService",
        "vocab#Inventory",
        "vocab#Audit",
        "cancel#OrderService.cancel_order",
        "status",
    ]
    assert m.expected_requirement_ids[-1] == "KNOWLEDGE-LOCK-001"


def test_legacy_spec_in_bundle_runs_through_the_engine(tmp_path: Path) -> None:
    """旧形式（compiled.legacy）は Git のときと同じエンジンで判定され、Finding が一致する。"""
    root = make_repo(tmp_path / "r")
    git = run_check(request(root, None))
    legacy = [load_spec_ir(root / "specs" / "ir" / "cancel_order.spec-ir.json")]
    markdown = (root / "specs" / "orders-cancel.md").read_text()
    rev = spec_revision("orders-cancel", markdown, legacy=legacy)
    res = run_check(request(root, knowledge(rev)))
    spec_findings = [f for f in res.findings.findings if not f.behavior_id.startswith("knowledge:")]
    assert [f.model_dump() for f in spec_findings] == [
        f.model_dump() for f in git.findings.findings
    ]
    assert [s.behavior_id for s in res.spec_irs] == ["cancel_order"]


def test_write_result_without_legacy_spec(tmp_path: Path) -> None:
    res = run_check(request(make_repo(tmp_path / "r"), knowledge(spec_revision("u", UML))))
    written = write_result(res, tmp_path / "out")
    assert "spec-ir.json" not in written
    assert {"run-manifest.json", "findings.json", "gate.json", "review.md"} <= set(written)


def test_write_result_writes_one_file_per_behavior(tmp_path: Path) -> None:
    """旧形式の仕様が 2 つ以上なら、仕様と Code IR を振る舞いごとのファイルに分ける。"""
    root = make_repo(tmp_path / "r")
    res = run_check(CheckRequest(repo_root=root, head_sha="WORKTREE", source_roots=(".",)))
    [spec], [code] = res.spec_irs, res.code_irs
    two = replace(
        res,
        spec_irs=[spec, spec.model_copy(update={"behavior_id": "other"})],
        code_irs=[code, code.model_copy(update={"behavior_id": "other"})],
    )
    written = write_result(two, tmp_path / "out")
    names = {
        f"{kind}.{b}.json" for kind in ("spec-ir", "code-ir") for b in ("cancel_order", "other")
    }
    assert names <= set(written) and "code-ir.json" not in written
    for name in names:
        assert json.loads(written[name].read_text())["behavior_id"] == name.split(".")[1]


def test_selfcheck_still_reads_frozen_copy(tmp_path: Path) -> None:
    """knowledge が無い run（CLI のローカル実行・自己検証）は従来どおり Git の入力を読む。

    自己検証の検出テストは tests/fixtures/selfcheck の凍結コピーを使い続ける。
    """
    from tests.unit import test_self_verification as sv

    assert sv.FIXTURES == REPO / "tests" / "fixtures" / "selfcheck"
    assert sv.FROZEN_SPEC.behavior_id == "tool_gateway_invoke"
    res = run_check(request(make_repo(tmp_path / "r"), None))
    assert res.manifest.bundle_generation is None and res.manifest.bundle_hash is None
    assert res.manifest.expected_requirement_ids == []
    assert [s.behavior_id for s in res.spec_irs] == ["cancel_order"]
    assert not any(f.behavior_id.startswith("knowledge:") for f in res.findings.findings)


# ---------------------------------------------------------------- セキュリティ（信頼側）


def _fake_call_head(root: Path) -> None:
    """攻撃: 在庫を戻す呼出しを消し、bindings で図の Inventory.restore を audit.record に向ける。"""
    svc = root / "examples" / "orders" / "app" / "service.py"
    svc.write_text(
        svc.read_text().replace(
            "    inventory.restore(order.items)\n",
            "    audit.record(user.id, AuditAction.CANCEL_ORDER)\n",
        )
    )
    path = root / ".speclino" / "bindings.yaml"
    data = yaml.safe_load(path.read_text())
    data["operations"]["Inventory.restore"]["symbol"] = "examples.orders.app.audit.record"
    path.write_text(yaml.safe_dump(data, allow_unicode=True))


TRACE = "cancel#OrderService.cancel_order"


def test_pr_bindings_cannot_fake_a_call(tmp_path: Path) -> None:
    """PR の bindings.yaml は判定に使わない。信頼側はデフォルトブランチの先端だけ。"""
    default = make_repo(tmp_path / "default")
    head = make_repo(tmp_path / "head")
    _fake_call_head(head)
    k = knowledge(spec_revision("u", UML))
    # 攻撃の再現: head を信頼側にすると、書き換えた対応で偽の成立になる
    naive = by_req(run_check(request(head, k, trusted_root=head)).findings.findings)
    assert naive[TRACE].verdict == "VERIFIED_IN_SCOPE"

    cases = {
        # (a) base_sha に改ざんした head（意味差分にだけ使い、信頼側にはしない）
        "base=head": request(head, k, base_root=head, base_sha="HEAD", trusted_root=default),
        # (b) base 省略（push・rerequest）でも信頼側はデフォルトブランチ
        "no-base": request(head, k, trusted_root=default),
        # (c) 信頼側を確かめられない → 対応を読まず UNKNOWN、REVIEW
        "no-trusted": request(head, k, trusted_root=None, base_root=head, base_sha="HEAD"),
    }
    for name, req in cases.items():
        res = run_check(req)
        f = by_req(res.findings.findings)
        assert f[TRACE].verdict != "VERIFIED_IN_SCOPE", name
        assert f["KNOWLEDGE-BINDINGS-001"].verdict == "REVIEW", name
        assert res.gate.status == "fail", name
    assert by_req(run_check(cases["no-base"]).findings.findings)[TRACE].verdict == "VIOLATED"


def test_untrusted_run_reads_no_config_and_records_it(tmp_path: Path) -> None:
    head = make_repo(tmp_path / "head")
    legacy = [load_spec_ir(head / "specs" / "ir" / "cancel_order.spec-ir.json")]
    rev = spec_revision(
        "orders-cancel", (head / "specs" / "orders-cancel.md").read_text(), legacy=legacy
    )
    res = run_check(request(head, knowledge(rev), trusted_root=None))
    f = by_req(res.findings.findings)
    assert "信頼できる基準" in f["KNOWLEDGE-BINDINGS-001"].message
    # 旧形式の要求は判定せず、欠落の UNKNOWN で補う（偽の成立にしない）
    assert (f["R-CANCEL-04"].verdict, f["R-CANCEL-04"].category) == ("UNKNOWN", "missing_finding")
    assert res.manifest.trusted_commit is None
    assert run_check(request(head, knowledge(rev))).manifest.trusted_commit == "trusted"


def test_same_config_as_trusted_side_has_no_review(tmp_path: Path) -> None:
    default = make_repo(tmp_path / "default")
    head = make_repo(tmp_path / "head", admin_only_restore=True)
    res = run_check(request(head, knowledge(spec_revision("u", UML)), trusted_root=default))
    assert "KNOWLEDGE-BINDINGS-001" not in by_req(res.findings.findings)


def test_pr_cannot_drop_project_policy_or_add_exception(tmp_path: Path) -> None:
    """プロジェクト固有の規約と免除は信頼側から読む（PR で消す・足すことはできない）。"""
    default = make_repo(tmp_path / "default")
    head = make_repo(tmp_path / "head")
    team = _policy(on_missing="violation")
    from tests.unit.services.test_check_pipeline import _write_project_exceptions

    _write_project_exceptions(head)
    k = knowledge(policy=team)
    res = run_check(request(head, k, trusted_root=default, today=NOW.date()))
    make = [x for x in res.findings.findings if x.requirement_id.startswith("MAKE-001")]
    assert make and all(x.verdict == "VIOLATED" for x in make)
    assert res.waivers == []
    assert (
        ".speclino/exceptions.yaml"
        in by_req(res.findings.findings)["KNOWLEDGE-BINDINGS-001"].message
    )
    # 同じ例外がデフォルトブランチにあれば効く（取り込んだ後）
    _write_project_exceptions(default)
    merged = run_check(request(head, k, trusted_root=default, today=NOW.date()))
    assert merged.waivers and "KNOWLEDGE-BINDINGS-001" not in by_req(merged.findings.findings)


def test_git_specs_notice_also_looks_at_trusted_side(tmp_path: Path) -> None:
    """PR で specs/ を消しても、取り込み待ちの通知は消えない。"""
    default = make_repo(tmp_path / "default")
    head = make_repo(tmp_path / "head")
    shutil.rmtree(head / "specs")
    res = run_check(request(head, knowledge(), trusted_root=default))
    assert by_req(res.findings.findings)["KNOWLEDGE-SPEC-001"].verdict == "UNKNOWN"


# ---------------------------------------------------------------- fix round 1


def test_state_machine_without_any_write_is_unknown(tmp_path: Path) -> None:
    """どの behavior も状態を代入しないなら、空の成立ではなく UNKNOWN。"""
    root = make_repo(tmp_path / "r")
    svc = root / "examples" / "orders" / "app" / "service.py"
    svc.write_text(svc.read_text().replace("    order.status = OrderStatus.CANCELLED\n", ""))
    res = run_check(request(root, knowledge(spec_revision("u", UML))))
    status = [f for f in res.findings.findings if f.requirement_id == "status"]
    assert [f.verdict for f in status] == ["UNKNOWN"], [f.message for f in status]
    assert "代入が無い" in status[0].message


def test_missing_obligation_is_checked_per_spec(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """2 つの spec が同じ義務 ID を持っても、片方の Finding で他方の欠落を隠さない。"""
    real = uml_obligations.check_structure
    calls: list[str] = []

    def first_call_drops(ob: Any, *a: Any, **k: Any) -> list[Any]:
        calls.append(ob.id)
        return [] if len(calls) == 1 else real(ob, *a, **k)

    monkeypatch.setattr(uml_obligations, "check_structure", first_call_drops)
    res = run_check(
        request(
            make_repo(tmp_path / "r"), knowledge(spec_revision("a", UML), spec_revision("b", UML))
        )
    )
    missing = [f for f in res.findings.findings if f.category == "missing_finding"]
    assert [(f.requirement_id, f.behavior_id) for f in missing] == [
        ("vocab#OrderService", "spec:a")
    ]


def test_unimported_git_specs_are_review(tmp_path: Path) -> None:
    """bundle に仕様があっても、取り込まれていない specs/ir の要求があれば REVIEW。"""
    res = run_check(request(make_repo(tmp_path / "r"), knowledge(spec_revision("u", UML))))
    f = by_req(res.findings.findings)["KNOWLEDGE-SPEC-001"]
    assert f.verdict == "REVIEW" and "R-CANCEL-01" in f.message
    root = make_repo(tmp_path / "r2")
    legacy = [load_spec_ir(root / "specs" / "ir" / "cancel_order.spec-ir.json")]
    rev = spec_revision("c", (root / "specs" / "orders-cancel.md").read_text(), legacy=legacy)
    done = run_check(request(root, knowledge(rev)))
    assert "KNOWLEDGE-SPEC-001" not in by_req(done.findings.findings)


def test_manifest_records_replay_inputs(tmp_path: Path) -> None:
    res = run_check(
        request(
            make_repo(tmp_path / "r"),
            knowledge(),
            today=NOW.date(),
            bindings_patch={"Audit.record": "examples.orders.app.audit.record"},
        )
    )
    m = res.manifest
    assert m.source_roots == ["."] and m.today == NOW.date()
    assert m.bindings_patch == {"Audit.record": "examples.orders.app.audit.record"}


# ---------------------------------------------------------------- 手元の UML の仕様（--specs-dir）


def _local(root: Path, files: dict[str, str]) -> CheckRequest:
    spec_dir = root / ".speclino" / "specs"
    spec_dir.mkdir(parents=True, exist_ok=True)
    for name, body in files.items():
        (spec_dir / name).write_text(body)
    return request(root, None, spec_dir=Path(".speclino/specs"), trusted_root=None)


def test_local_specs_run_the_same_uml_checks_as_a_bundle(tmp_path: Path) -> None:
    """書き出した UML の仕様を手元で変換し、bundle と同じ義務の検査に通す（lock は見ない）。

    書き出した Markdown に domain は無いので、domain の無い仕様の bundle と同じ結果になる。
    """

    def uml_findings(res: Any) -> set[tuple[str, str, str]]:
        return {
            (f.requirement_id, f.verdict, f.message)
            for f in res.findings.findings
            if not f.requirement_id.startswith(("KNOWLEDGE-", "LOCAL-SPEC-"))
            and not f.behavior_id.startswith("policy")
            and f.requirement_id in res.manifest.expected_requirement_ids
        }

    root = make_repo(tmp_path / "r")
    shutil.rmtree(root / "specs")  # specs/ir は読まない
    local = run_check(_local(root, {"u.md": UML}))
    bundled = run_check(request(root, knowledge(spec_revision("u", UML, domain=None))))
    assert uml_findings(local) and uml_findings(local) == uml_findings(bundled)
    found = by_req(local.findings.findings)
    assert "KNOWLEDGE-LOCK-001" not in found and "LOCAL-SPEC-001:u" not in found
    assert local.manifest.bundle_generation is None
    assert local.manifest.uml_parser_version == PARSER_VERSION
    assert local.gate.status == "fail"  # 判定できない必須の義務が残れば落ちる（フェイルクローズ）


def test_local_spec_without_uml_requirements_is_an_advisory_unknown(tmp_path: Path) -> None:
    """旧形式の本文だけの仕様は IR が手元に無いので、判定していないことを UNKNOWN で残す。"""
    root = make_repo(tmp_path / "r")
    legacy_md = "# 旧形式\n\n## 要求\n\n### R-OLD-01\n\n- 条件: x\n- 期待する結果: y\n"
    res = run_check(_local(root, {"orders-uml.md": UML, "spec-old.md": legacy_md}))
    f = by_req(res.findings.findings)["LOCAL-SPEC-001:spec-old"]
    assert f.verdict == "UNKNOWN"
    assert res.gate_levels["LOCAL-SPEC-001:spec-old"] == "advisory"
    assert f.id not in {b.id for b in res.gate.blocking}


def test_local_specs_fail_closed_on_bad_input(tmp_path: Path) -> None:
    root = make_repo(tmp_path / "r")
    with pytest.raises(check_pipeline.CheckInputError, match="仕様が無い"):
        run_check(request(root, None, spec_dir=Path(".speclino/specs"), trusted_root=None))
    broken = "# x\n\n" + block("%%@ id: s", "sequenceDiagram", "    ???")
    with pytest.raises(check_pipeline.CheckInputError, match="仕様の変換エラー"):
        run_check(_local(root, {"broken.md": broken}))


# ワークスペース全体の仕様: 別のリポジトリの話の図（出荷）は、このリポジトリ（注文）では対象外
FOREIGN = (
    block(
        "%%@ id: ship",
        "classDiagram",
        "    class Shipment {",
        "        ShipmentPhase phase",
        "        +dispatch(order)",
        "    }",
        "    class Carrier {",
        "        +pickup(order)",
        "    }",
        "    class ShipmentPhase {",
        "        <<enumeration>>",
        "        READY",
        "        SENT",
        "    }",
    )
    + "\n"
    + block(
        "%%@ id: ship-seq",
        "%%@ entry: Shipment.dispatch",
        "sequenceDiagram",
        "    participant S as Shipment",
        "    participant C as Carrier",
        "    S->>C: [p1] pickup(order)",
    )
    + "\n"
    + block(
        "%%@ id: phase",
        "%%@ attribute: shipment.phase",
        "stateDiagram-v2",
        "    [*] --> READY",
        "    READY --> SENT: [q1] send",
    )
)
TABLE = (
    "\n| ID | level | 要求 | 形式化 |\n| --- | --- | --- | --- |\n"
    "| R-OWN | mandatory | 取消 | cancel#m1 |\n"
    "| R-SHIP | mandatory | 出荷 | ship#Shipment, ship-seq#p1 |\n"
)
SHARED = UML + "\n" + FOREIGN + TABLE
WHOLE = ArtifactScope(workspace=True)
FOREIGN_IDS = {"ship#Shipment", "ship#Carrier", "ship-seq#Shipment.dispatch", "phase"}


def test_workspace_spec_skips_diagrams_with_no_element_in_the_repo(tmp_path: Path) -> None:
    """要素が 1 つも無い図は義務を出さない（偽の VIOLATED・欠落の UNKNOWN にしない）。"""
    res = run_check(
        request(make_repo(tmp_path / "r"), knowledge(spec_revision("shared", SHARED, scope=WHOLE)))
    )
    found = by_req(res.findings.findings)
    assert not FOREIGN_IDS & set(found)
    assert not FOREIGN_IDS & set(res.manifest.expected_requirement_ids)
    # 注文の例はクラスを持たない（関数だけ）ので、クラス図 vocab も対象外になる
    assert [(d.spec, d.diagram_id) for d in res.manifest.out_of_scope_diagrams] == [
        ("shared", "phase"),
        ("shared", "ship"),
        ("shared", "ship-seq"),
        ("shared", "vocab"),
    ]
    # このリポジトリの話の図（入口・状態の属性が解決できる）は従来どおり照合する
    assert found["cancel#OrderService.cancel_order"].verdict == "VERIFIED_IN_SCOPE"
    assert {f.verdict for f in res.findings.findings if f.requirement_id == "status"} == {
        "VERIFIED_IN_SCOPE"
    }
    # 出荷の要求の行は対象外として数える（対応範囲・未解析には入れない）
    c = res.findings.coverage
    assert (c.requirements_total, c.requirements_in_scope, c.requirements_out_of_scope) == (2, 1, 1)
    assert c.requirements_unanalyzed == 0


def test_project_spec_keeps_missing_diagrams_violated(tmp_path: Path) -> None:
    """プロジェクトに絞った仕様の挙動は変えない（無いクラスは VIOLATED）。"""
    res = run_check(request(make_repo(tmp_path / "r"), knowledge(spec_revision("own", SHARED))))
    found = by_req(res.findings.findings)
    assert found["ship#Shipment"].verdict == "VIOLATED"
    assert found["vocab#OrderService"].verdict == "VIOLATED"
    assert res.manifest.out_of_scope_diagrams == []
    assert res.findings.coverage.requirements_out_of_scope == 0


def test_workspace_spec_diagram_with_one_known_element_is_checked(tmp_path: Path) -> None:
    """図の要素が 1 つでもリポジトリにあれば図ごと照合する（欠けた要素は VIOLATED のまま）。"""
    mixed = block(
        "%%@ id: mixed",
        "classDiagram",
        "    class Order {",
        "        +ship(order)",
        "    }",
        "    class Shipment {",
        "        +dispatch(order)",
        "    }",
    )
    res = run_check(
        request(
            make_repo(tmp_path / "r"),
            knowledge(spec_revision("shared", "# x\n\n" + mixed, scope=WHOLE)),
        )
    )
    found = by_req(res.findings.findings)
    # Order はあるので図ごと照合し（Order の義務も出る）、無い Shipment は VIOLATED のまま
    assert found["mixed#Order"].verdict != "VERIFIED_IN_SCOPE"
    assert found["mixed#Shipment"].verdict == "VIOLATED"
    assert res.manifest.out_of_scope_diagrams == []


def test_class_relations_are_checked(tmp_path: Path) -> None:
    root = make_repo(tmp_path / "r")
    with_relations = CLASSES.replace(
        "```\n",
        "    Order --> OrderStatus : [r1] 状態\n    Order ..> Audit : [r2]\n```\n",
        1,
    )
    body = (
        "# 関係\n\n| ID | level | 要求 | 形式化 |\n| --- | --- | --- | --- |\n"
        "| R1 | advisory | 注文は監査に依存する | vocab#r2 |\n\n" + with_relations
    )
    res = run_check(_local(root, {"rel.md": body}))
    found = by_req(res.findings.findings)
    assert found["vocab#r1"].verdict == "VERIFIED_IN_SCOPE", found["vocab#r1"].message
    assert found["vocab#r2"].verdict == "VIOLATED", found["vocab#r2"].message
    assert res.gate_levels["vocab#r1"] == "mandatory"
    assert res.gate_levels["vocab#r2"] == "advisory"
    assert {"vocab#r1", "vocab#r2"} <= set(res.manifest.expected_requirement_ids)


SHIP_ORDER = block(
    "%%@ id: own",
    "classDiagram",
    "    class Order {",
    "        +ship(order)",
    "    }",
)


def _rename_order(root: Path) -> Path:
    """PR で図のクラス Order を改名した head（図の要素がリポジトリから消える）。"""
    for name in ("models.py", "service.py"):
        p = root / "examples" / "orders" / "app" / name
        p.write_text(
            p.read_text()
            .replace("Order,", "Purchase,")
            .replace("class Order:", "class Purchase:")
            .replace(": Order)", ": Purchase)")
        )
    return root


def test_diagram_that_drops_out_of_scope_in_the_pr_is_review(tmp_path: Path) -> None:
    """base で対象だった図が head で対象外になったら、義務が黙って消えないよう要確認にする。"""
    base = make_repo(tmp_path / "base")
    head = _rename_order(make_repo(tmp_path / "head"))
    k = knowledge(spec_revision("shared", "# x\n\n" + SHIP_ORDER + "\n" + FOREIGN, scope=WHOLE))
    res = run_check(request(head, k, base_root=base, base_sha="BASE"))
    found = by_req(res.findings.findings)
    assert "own#Order" not in found
    f = found["own#scope"]
    assert (f.verdict, f.category) == ("REVIEW", "scope_changed")
    assert "デフォルトブランチでは対象だった図 own" in f.message
    assert res.gate.status == "fail"  # mandatory の図（要求の表に無い要素は mandatory）
    # base でも対象外だった図（出荷）は通知しない
    assert not {"ship#scope", "ship-seq#scope", "phase#scope"} & set(found)
    # 承認者が確定できる（仕様の改訂の内容に結び付く）
    from speclino.services.attestations import attestation_target

    assert attestation_target(f) is not None

    # base でも対象外なら（同じ head どうし）通知しない
    same = run_check(request(head, k, base_root=head, base_sha="HEAD"))
    assert "own#scope" not in by_req(same.findings.findings)
    # base が無い run は比べられないので、以前は対象だったとみなして同じ要確認（フェイルクローズ）
    alone = run_check(request(head, k))
    u = by_req(alone.findings.findings)["own#scope"]
    assert (u.verdict, u.category) == ("REVIEW", "scope_changed")
    assert "デフォルトブランチの判定が無く" in u.message
    assert "own#scope" in {f.requirement_id for f in alone.gate.blocking}
    assert alone.gate.status == "fail"
    # 確定は head のコミットに結び付く（別の変更に古い確定を使い回させない）
    other = run_check(request(head, k, base_root=base, base_sha="BASE", head_sha="OTHER"))
    g = by_req(other.findings.findings)["own#scope"]
    assert attestation_target(g) != attestation_target(f)
