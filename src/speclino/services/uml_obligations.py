"""UML の義務（構造・関係・順序・遷移）を検査器に通し、Finding にまとめる。"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from speclino.analysis.path_analyzer import analyze_repo
from speclino.analysis.reachability import attribute_writes
from speclino.analysis.relation_check import RelationChecker
from speclino.analysis.structure_check import SymbolLocator, check_structure
from speclino.conformance.engine import EngineConfig
from speclino.conformance.expected import obligation_levels
from speclino.conformance.obligation import ObligationContext
from speclino.conformance.state_check import check_state_machine
from speclino.conformance.trace_check import check_trace
from speclino.domain.bindings import Bindings, OperationContract
from speclino.domain.code_ir import AnalysisLimits, CodeIR
from speclino.domain.common import SnapshotRef
from speclino.domain.domain_spec import DomainSpec
from speclino.domain.finding import Finding
from speclino.domain.spec_ir import RuleLevel
from speclino.domain.uml import CallLabel, CompiledSpec
from speclino.frontend.python.index import RepoIndex
from speclino.services.content_hashes import canonical_json
from speclino.services.knowledge_inputs import OperationResolver, SpecUnit
from speclino.spec import content_hash
from speclino.spec.uml.compile import check_domain


@dataclass(frozen=True)
class UmlTarget:
    """図の義務を検査する対象のコードと、解析の条件。"""

    repo_root: Path
    source_roots: tuple[str, ...]
    bindings: Bindings
    contracts: dict[str, OperationContract]
    limits: AnalysisLimits
    snapshot: SnapshotRef
    config: EngineConfig


@dataclass(frozen=True)
class _Diagrams:
    """1 つの仕様の図と、その操作・変数をコードに写す対応。"""

    compiled: CompiledSpec
    domain: DomainSpec
    resolver: OperationResolver
    bindings: Bindings
    # 名前の一致で見つけた操作。解析で中まで展開する
    expand: frozenset[str]
    # Code IR を使い回すキー（domain と名前の一致の対応が同じなら、同じ解析結果になる）
    cache_key: str
    # クラス図のクラス名 → ステレオタイプ
    stereotypes: Mapping[str, str]

    def bound(self, behavior_id: str) -> frozenset[str]:
        """behavior が対応を持つ変数のうち、型環境にあるもの。"""
        variables = self.bindings.behaviors[behavior_id].variables
        return frozenset(v for v in variables if v in self.domain.variables)


def uml_findings(
    target: UmlTarget, spec_units: list[SpecUnit], codes: Mapping[tuple[str, str], CodeIR]
) -> tuple[dict[str, list[Finding]], dict[str, RuleLevel]]:
    """UML の義務（構造・関係・順序・遷移）を検査に通す。戻り値は spec（artifact 名）ごと。

    - 型環境は仕様の domain にクラス図の列挙・属性の変数を足したもの（`check_domain`）
    - 図の操作・入口は bindings、無ければ名前の一致で見つけたコードの関数（`implicit_names`）に写す
    - 解析・検査器の例外は、その義務の UNKNOWN にする（黙って落とさない。偽の VERIFIED にしない）

    `codes` は解析済みの Code IR（旧形式の仕様の解析結果）。同じ振る舞いは解析し直さない。
    """
    checker = _UmlChecker(target, codes)
    by_unit: dict[str, list[Finding]] = {}
    levels: dict[str, RuleLevel] = {}
    for unit in spec_units:
        findings = by_unit.setdefault(unit.name, [])
        if unit.compiled is None:
            ctx = ObligationContext(
                f"spec:{unit.name}", f"spec:{unit.name}", "mandatory", "command_invocation"
            )
            findings.append(
                ctx.unknown(
                    f"承認済みの仕様 {unit.name}@{unit.revision} に変換結果（compiled）が無い",
                    ["仕様を承認し直す"],
                )
            )
            continue
        levels.update(obligation_levels(unit.compiled))
        findings.extend(checker.check(unit.compiled, unit.domain))
    return by_unit, levels


class _UmlChecker:
    """1 つの対象に対する図の検査。リポジトリの索引と解析結果を、仕様をまたいで使い回す。"""

    def __init__(self, target: UmlTarget, codes: Mapping[tuple[str, str], CodeIR]) -> None:
        self.target = target
        self.codes = dict(codes)
        self.failures: dict[tuple[str, str], str] = {}
        self.writers: dict[str, list[str]] = {}
        modules = target.bindings.modules
        self.locator = SymbolLocator(target.repo_root, target.source_roots, modules)
        self.relation_checker = RelationChecker(target.repo_root, target.source_roots, modules)
        self.index = RepoIndex(target.repo_root, target.source_roots)

    def check(self, compiled: CompiledSpec, unit_domain: DomainSpec | None) -> list[Finding]:
        """仕様 1 つの義務を、構造 → 関係 → 順序 → 遷移の順に検査する。"""
        spec = self._diagrams(compiled, unit_domain)
        return [
            *self._structure(spec),
            *self._relations(spec),
            *self._traces(spec),
            *self._state_machines(spec),
        ]

    def _diagrams(self, compiled: CompiledSpec, unit_domain: DomainSpec | None) -> _Diagrams:
        domain = check_domain(compiled, unit_domain)
        implicit = implicit_names(compiled, self.target.bindings, self.locator, self.index)
        resolver = OperationResolver(self.target.bindings, implicit)
        bindings = resolver.analysis_bindings()
        expand = resolver.implicit_operations()
        # 旧形式の解析（codes の初期値）と同じ domain・対応なら同じキーで再利用する
        cache_key = content_hash(canonical_json(domain.model_dump(mode="json")))
        if implicit:
            cache_key += "|" + content_hash(canonical_json(dict(sorted(implicit.items()))))
        stereotypes = {c.name: c.stereotype for c in compiled.classes}
        return _Diagrams(compiled, domain, resolver, bindings, expand, cache_key, stereotypes)

    def _code_for(self, spec: _Diagrams, behavior_id: str) -> CodeIR | str:
        """behavior の Code IR。解析できなければ理由。(behavior, キー) ごとに 1 回だけ解析する。"""
        key = (behavior_id, spec.cache_key)
        if key in self.codes:
            return self.codes[key]
        if key in self.failures:
            return self.failures[key]
        try:
            code = analyze_repo(
                self.target.repo_root,
                behavior_id,
                spec.domain,
                spec.bindings,
                self.target.contracts,
                self.target.limits,
                self.target.snapshot,
                self.target.source_roots,
                spec.expand,
            )
        except Exception as e:  # noqa: BLE001 - 解析できないものは UNKNOWN にする
            self.failures[key] = f"{type(e).__name__}: {e}"
            return self.failures[key]
        self.codes[key] = code
        return code

    def _writers_of(self, attr: str) -> list[str]:
        """同じ名前の属性に代入する場所。"""
        if attr not in self.writers:
            self.writers[attr] = attribute_writes(
                self.target.repo_root, attr, self.target.source_roots
            )
        return self.writers[attr]

    def _structure(self, spec: _Diagrams) -> list[Finding]:
        findings: list[Finding] = []
        for st in spec.compiled.structure:
            ctx = ObligationContext(st.id, st.id.split("#", 1)[0], st.level, "command_invocation")
            findings.extend(
                _guarded(
                    ctx,
                    partial(
                        check_structure,
                        st,
                        self.target.repo_root,
                        self.target.source_roots,
                        module=spec.stereotypes.get(st.class_name) == "module",
                        modules=self.target.bindings.modules,
                    ),
                )
            )
        return findings

    def _relations(self, spec: _Diagrams) -> list[Finding]:
        findings: list[Finding] = []
        for rel in spec.compiled.relations:
            ctx = ObligationContext(
                rel.id, rel.id.split("#", 1)[0], rel.level, "command_invocation"
            )
            findings.extend(
                _guarded(ctx, partial(self.relation_checker.check, rel, spec.stereotypes))
            )
        return findings

    def _traces(self, spec: _Diagrams) -> list[Finding]:
        """順序・包含: 入口の操作 → behavior。無ければ UNKNOWN。

        ガードの変数がその behavior の対応（variables）に無ければ UNKNOWN。
        """
        findings: list[Finding] = []
        for tr in spec.compiled.traces:
            behavior_id = spec.resolver.behavior(tr.entry_operation)
            ctx = ObligationContext(
                tr.id, behavior_id or tr.id.split("#", 1)[0], tr.level, "command_invocation"
            )
            if behavior_id is None:
                findings.append(
                    ctx.unknown(
                        f"入口の操作 {tr.entry_operation} に対応する振る舞いが無い（bindings.yaml"
                        " の behaviors に同名のキーも、entrypoint の名前の一致も、名前の一致する"
                        "コードの関数も無い）",
                        ["bindings.yaml の behaviors に入口の操作名をキーにした対応を書く"],
                    )
                )
                continue
            code = self._code_for(spec, behavior_id)
            if isinstance(code, str):
                findings.append(ctx.unknown(f"振る舞い {behavior_id} を解析できない（{code}）"))
                continue
            findings.extend(
                _guarded(
                    ctx,
                    partial(
                        check_trace,
                        tr,
                        code,
                        self.target.config,
                        domain=spec.domain,
                        resolve_operation=spec.resolver.operation,
                        known_operations=spec.resolver.known_operations([code]),
                        bound_variables=spec.bound(behavior_id),
                    ),
                )
            )
        return findings

    def _state_machines(self, spec: _Diagrams) -> list[Finding]:
        """遷移: 入口を持たないので、状態の属性を対応に持つ behavior ごとに検査する。

        属性への代入が無い behavior の VERIFIED は数えない。どの behavior にも代入が無ければ
        UNKNOWN。
        """
        findings: list[Finding] = []
        for sm in spec.compiled.state_machines:
            writers = 0
            for behavior_id in sorted(spec.bindings.behaviors):
                ctx = ObligationContext(sm.id, behavior_id, sm.level, "memory_state")
                if sm.attribute not in spec.bound(behavior_id):
                    # 状態の変数の対応が無い振る舞いは、その属性への代入をイベントにできない。
                    # 同じ名前の属性に代入し得るなら、図に無い遷移を見逃さないよう UNKNOWN にする
                    where = self._writers_of(sm.attribute.rsplit(".", 1)[-1])
                    if where:
                        findings.append(
                            ctx.unknown(
                                f"リポジトリに {sm.attribute} に当たり得る属性への代入があるが"
                                f"（{', '.join(where[:5])}{' ほか' if len(where) > 5 else ''}）、"
                                f"振る舞い {behavior_id} に状態の変数の対応が無い"
                                "（その代入を検査できない）",
                                [
                                    f"bindings.yaml の behaviors.{behavior_id}.variables に"
                                    f" {sm.attribute} の対応を書く"
                                ],
                            )
                        )
                    continue
                code = self._code_for(spec, behavior_id)
                if isinstance(code, str):
                    findings.append(ctx.unknown(f"振る舞い {behavior_id} を解析できない（{code}）"))
                    continue
                result = _guarded(
                    ctx,
                    partial(
                        check_state_machine,
                        sm,
                        code,
                        self.target.config,
                        domain=spec.domain,
                        bound_variables=spec.bound(behavior_id),
                    ),
                )
                if _writes_attribute(code, sm.attribute):
                    writers += 1
                else:
                    # 代入しない behavior の「成立」は遷移の判定にならない（空の主張）
                    result = [f for f in result if f.verdict != "VERIFIED_IN_SCOPE"]
                findings.extend(result)
            if writers == 0:
                ctx = ObligationContext(sm.id, sm.id, sm.level, "memory_state")
                findings.append(
                    ctx.unknown(
                        f"図の遷移を行うコードが対応に無い（bindings のどの振る舞いの解析経路にも"
                        f" {sm.attribute} への代入が無い）",
                        ["状態を変える処理を bindings.yaml の behaviors に対応づける"],
                    )
                )
        return findings


def _guarded(ctx: ObligationContext, check: Callable[[], list[Finding]]) -> list[Finding]:
    try:
        return check()
    except Exception as e:  # noqa: BLE001 - 検査器の例外は UNKNOWN
        return [ctx.unknown(f"検査器の例外で判定できない（{type(e).__name__}: {e}）")]


def implicit_names(
    compiled: CompiledSpec, bindings: Bindings, locator: SymbolLocator, index: RepoIndex
) -> dict[str, str]:
    """bindings に対応の無い図の操作・入口（`<Class>.<method>`）を、名前の一致でコードに写す。

    `<Class>` をクラス図のステレオタイプに従って一意なクラス（`<<module>>` なら一意なモジュール）
    として探し、そこに `<method>` が定義されていれば完全修飾名にする（名前の一致が既定）。
    見つからない・一意でないものは写さない（その要素は UNKNOWN になる）。
    """
    stereotypes = {c.name: c.stereotype for c in compiled.classes}
    base = OperationResolver(bindings)
    names: set[str] = set()
    for tr in compiled.traces:
        if base.explicit_behavior(tr.entry_operation) is None:
            names.add(tr.entry_operation)
        for t in tr.automaton.transitions:
            if (
                isinstance(t.label, CallLabel)
                and base.explicit_operation(t.label.operation) is None
            ):
                names.add(t.label.operation)
    out: dict[str, str] = {}
    for name in sorted(names):
        owner, _, method = name.rpartition(".")
        kind = stereotypes.get(owner)
        if kind not in ("class", "module"):
            continue
        located = locator.locate(owner, module=kind == "module")
        if located.qualname is None or located.problem is not None:
            continue
        symbol = f"{located.qualname}.{method}"
        if index.is_function(symbol):
            out[name] = symbol
    return out


def _writes_attribute(code: CodeIR, attribute: str) -> bool:
    """解析経路のどこかに attribute への代入（write イベントか state_updates）があるか。"""
    return any(
        (e.kind == "write" and e.target == attribute) for path in code.paths for e in path.events
    ) or any(su.target == attribute for path in code.paths for su in path.state_updates)


__all__ = ["UmlTarget", "implicit_names", "uml_findings"]
