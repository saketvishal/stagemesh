"""Secret-free command provenance for independent review roles; no command execution."""
from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Sequence
from contextvars import ContextVar
from pathlib import Path

from .domain import ExecutionKind, ExecutionStatus
from .persistence import Store

IMPLEMENTATION_IDENTITY = "candidate.implementation_identity"
IMPLEMENTATION_DERIVATION = "candidate.implementation_identity_derived"
_DERIVATIONS = frozenset({"rebase", "reattribution", "reconstruction"})
_HEX = re.compile(r"[0-9a-f]{64}\Z")
_review_identity: ContextVar[dict | None] = ContextVar("review_command_identity", default=None)


def valid_command_snapshot(snapshot: object) -> bool:
    if not isinstance(snapshot, dict) or not isinstance(snapshot.get("provider"), str) or not snapshot["provider"].strip():
        return False
    digest, aliases = snapshot.get("command_digest"), snapshot.get("alias_digests")
    return bool(isinstance(digest, str) and _HEX.fullmatch(digest) and isinstance(aliases, list)
                and digest in aliases and all(isinstance(a, str) and _HEX.fullmatch(a) for a in aliases))


def command_digest(command: Sequence[str]) -> str:
    if isinstance(command, (str, bytes)) or not command or not all(isinstance(p, str) and p for p in command):
        raise ValueError("command identity requires nonempty argv")
    # Same conservative, case-insensitive alias policy as typed review policy; argv is never persisted.
    return hashlib.sha256(json.dumps([p.strip("\"'").casefold() for p in command], separators=(",", ":")).encode()).hexdigest()


def command_snapshot(provider: str, command: Sequence[str], aliases: Sequence[Sequence[str]] = ()) -> dict:
    digest = command_digest(command)
    return {"provider": provider, "command_digest": digest,
            "alias_digests": sorted({digest, *(command_digest(c) for c in aliases)})}


def attach_model_evidence(
    snapshot: dict,
    *,
    requested_model: str | None = None,
    verified_effective_model: str | None = None,
    model_policy: dict | None = None,
) -> dict:
    """Attach optional model-bound receipt fields without mutating the base command snapshot."""
    enriched = dict(snapshot)
    if requested_model is not None:
        enriched["requested_model"] = requested_model
    if verified_effective_model is not None:
        enriched["verified_effective_model"] = verified_effective_model
    if model_policy is not None:
        enriched["model_policy"] = model_policy
    return enriched


def note_review_identity(snapshot: dict) -> None:
    _review_identity.set(snapshot)


def take_review_identity() -> dict | None:
    value = _review_identity.get()
    _review_identity.set(None)
    return value


def record_implementation_identity(store: Store, task_id: str, candidate_sha: str, execution_id: str, snapshot: dict) -> None:
    if not valid_command_snapshot(snapshot):
        raise ValueError("invalid command identity snapshot")
    store.add_audit_event(IMPLEMENTATION_IDENTITY, {
        **snapshot, "task_id": task_id, "candidate_sha": candidate_sha, "execution_id": execution_id,
    })


def record_implementation_derivation(store: Store, task_id: str, source_sha: str, derived_sha: str, kind: str) -> bool:
    """Called only after a trusted mechanical transform succeeds and its owned workspace is sealed."""
    if not isinstance(kind, str) or kind not in _DERIVATIONS or source_sha == derived_sha:
        return False
    parent = implementation_identity(store, task_id, source_sha)
    candidate = store.conn.execute("SELECT produced_by FROM candidates WHERE task_id=? AND sha=?", (task_id, derived_sha)).fetchone()
    if parent is None or candidate is None or candidate["produced_by"] != parent["provider"]:
        return False
    store.add_audit_event(IMPLEMENTATION_DERIVATION, {
        "task_id": task_id, "from_candidate": source_sha, "candidate_sha": derived_sha,
        "kind": kind, "command_digest": parent["command_digest"],
    })
    return True


def implementation_identity(store: Store, task_id: str, candidate_sha: str) -> dict | None:
    memo: dict[str, dict | None] = {}
    resolving: set[str] = set()
    invalid_graph = False

    def resolve(sha: str) -> dict | None:
        nonlocal invalid_graph
        if invalid_graph:
            return None
        if sha in resolving or len(resolving) >= 32:
            invalid_graph = True
            return None
        if sha in memo:
            return memo[sha]
        resolving.add(sha)
        try:
            candidate = store.conn.execute("SELECT produced_by FROM candidates WHERE task_id=? AND sha=?", (task_id, sha)).fetchone()
            if candidate is None:
                memo[sha] = None
                return None

            def rows(event_type):
                return store.conn.execute(
                    "SELECT payload FROM audit_events WHERE event_type=? "
                    "AND json_extract(CASE WHEN json_valid(payload) THEN payload ELSE '{}' END, '$.task_id')=? "
                    "AND json_extract(CASE WHEN json_valid(payload) THEN payload ELSE '{}' END, '$.candidate_sha')=? ORDER BY created_at,rowid",
                    (event_type, task_id, sha),
                )

            identities = []
            for row in rows(IMPLEMENTATION_IDENTITY):
                payload = json.loads(row["payload"])
                if not valid_command_snapshot(payload) or payload.get("provider") != candidate["produced_by"]:
                    continue
                execution_id = payload.get("execution_id")
                if not isinstance(execution_id, str):
                    continue
                execution = store.conn.execute("SELECT * FROM executions WHERE id=?", (execution_id,)).fetchone()
                if (execution is not None and execution["kind"] == ExecutionKind.IMPLEMENTATION
                        and execution["status"] == ExecutionStatus.SUCCEEDED and execution["task_id"] == task_id
                        and execution["candidate_sha"] == sha and execution["actor"] == candidate["produced_by"]):
                    identities.append({**payload, "origins": [{"execution_id": execution_id, "candidate_sha": sha}]})
            parents = set()
            for row in rows(IMPLEMENTATION_DERIVATION):
                payload = json.loads(row["payload"])
                if not isinstance(payload, dict) or not isinstance(payload.get("kind"), str) or payload["kind"] not in _DERIVATIONS:
                    continue
                parent_sha, digest = payload.get("from_candidate"), payload.get("command_digest")
                if not isinstance(parent_sha, str) or not parent_sha or not isinstance(digest, str) or not _HEX.fullmatch(digest):
                    continue
                edge = (parent_sha, payload["kind"], digest)
                if edge in parents:
                    continue
                parents.add(edge)
                parent = resolve(parent_sha)
                if invalid_graph:
                    memo[sha] = None
                    return None
                if (parent is not None and parent["provider"] == candidate["produced_by"]
                        and parent["command_digest"] == digest):
                    identities.append(parent)
            result = None
            if identities and len({r["command_digest"] for r in identities}) == 1:
                origins = sorted({(o["execution_id"], o["candidate_sha"]) for r in identities for o in r["origins"]})
                req_models = [r.get("requested_model") for r in identities if isinstance(r.get("requested_model"), str) and r.get("requested_model")]
                eff_models = [r.get("verified_effective_model") for r in identities if isinstance(r.get("verified_effective_model"), str) and r.get("verified_effective_model")]
                policies = [r.get("model_policy") for r in identities if isinstance(r.get("model_policy"), dict)]
                result = {"provider": candidate["produced_by"], "command_digest": identities[0]["command_digest"],
                          "alias_digests": sorted({a for r in identities for a in r["alias_digests"]}),
                          "execution_ids": [execution for execution, _ in origins],
                          "origins": [{"execution_id": execution, "candidate_sha": origin} for execution, origin in origins]}
                if len(req_models) == len(identities) and len(set(req_models)) == 1:
                    result["requested_model"] = req_models[0]
                if len(eff_models) == len(identities) and len(set(eff_models)) == 1:
                    result["verified_effective_model"] = eff_models[0]
                if len(policies) == len(identities) and len({json.dumps(p, sort_keys=True) for p in policies}) == 1:
                    result["model_policy"] = policies[0]
            memo[sha] = result
            return result
        finally:
            resolving.discard(sha)

    result = resolve(candidate_sha)
    return None if invalid_graph else result


class _ImplementationLineage:
    """Project verified operation ancestry without inferring provider accounts."""

    def __init__(self, store: Store, task: str, *, root_candidate: str | None = None):
        from . import provider_operations as operations
        self.store, self.task, self.operations = store, task, operations
        self.root_candidate = root_candidate
        self.history = operations._history(store)
        self.origins: dict[str, dict] = {}
        self.visiting: set[str] = set()
        self.visited: set[str] = set()

    def candidate(self, sha: str) -> dict:
        if sha in self.visiting or len(self.visiting) >= 32:
            raise ValueError("cyclic implementation lineage")
        identity = implementation_identity(self.store, self.task, sha)
        if identity is None:
            raise ValueError("missing implementation identity")
        if sha in self.visited:
            return identity
        self.visiting.add(sha)
        self._check_records(sha)
        for origin in identity["origins"]:
            self.execution(origin, identity)
        self.visiting.remove(sha)
        self.visited.add(sha)
        return identity

    def _check_records(self, sha: str) -> None:
        seen = set()
        for row in self.store.conn.execute(
            "SELECT event_type,payload FROM audit_events WHERE event_type IN (?,?)",
            (IMPLEMENTATION_IDENTITY, IMPLEMENTATION_DERIVATION),
        ):
            value = json.loads(row["payload"], object_pairs_hook=self.operations._unique)
            if not isinstance(value, dict):
                raise TypeError("invalid identity record")
            if value.get("task_id") != self.task or value.get("candidate_sha") != sha:
                continue
            digest = self.operations._digest(value)
            if digest in seen:
                raise ValueError("duplicate identity record")
            seen.add(digest)
            if row["event_type"] == IMPLEMENTATION_IDENTITY:
                self._check_direct(value, sha)
            else:
                self._check_derivation(value, sha)

    def _check_direct(self, value: dict, sha: str) -> None:
        expected = {"provider", "command_digest", "alias_digests", "task_id", "candidate_sha", "execution_id"}
        optional = {"requested_model", "verified_effective_model", "model_policy"}
        if not expected <= set(value) or (set(value) - expected) - optional or not valid_command_snapshot(value):
            raise ValueError("invalid direct identity")
        for key in ("requested_model", "verified_effective_model"):
            if key in value and (not isinstance(value[key], str) or not value[key].strip()):
                raise ValueError("invalid direct model identity")
        if "model_policy" in value and not isinstance(value["model_policy"], dict):
            raise ValueError("invalid direct model policy")
        candidate = self.store.conn.execute("SELECT produced_by FROM candidates WHERE task_id=? AND sha=?", (self.task, sha)).fetchone()
        if candidate is None or candidate["produced_by"] != value["provider"]:
            raise ValueError("candidate producer mismatch")
        execution = self.store.conn.execute("SELECT * FROM executions WHERE id=?", (value["execution_id"],)).fetchone()
        if execution is None or (
            execution["task_id"], execution["candidate_sha"], execution["actor"], execution["kind"], execution["status"]
        ) != (self.task, sha, value["provider"], ExecutionKind.IMPLEMENTATION, ExecutionStatus.SUCCEEDED):
            raise ValueError("unproven direct identity")

    def _check_derivation(self, value: dict, sha: str) -> None:
        if (set(value) != {"task_id", "from_candidate", "candidate_sha", "kind", "command_digest"}
                or value["kind"] not in _DERIVATIONS or not isinstance(value["from_candidate"], str)):
            raise ValueError("invalid derivation")
        parent = self.candidate(value["from_candidate"])
        child = implementation_identity(self.store, self.task, sha)
        if (child is None or parent["provider"] != child["provider"]
                or parent["command_digest"] != value["command_digest"]):
            raise ValueError("unproven derivation")

    def execution(self, origin: dict, identity: dict) -> None:
        matches = [row for row in self.history if row["event"] == "intent"
                   and row["execution_id"] == origin["execution_id"]]
        if not matches:
            if self._has_governed_or_repair_history() and not self._is_superseded_legacy_origin(origin):
                raise ValueError("incomplete governed implementation history")
            self.origins[origin["execution_id"]] = {
                **origin, "provider": identity["provider"], "command_digest": identity["command_digest"],
                "alias_digests": identity["alias_digests"], "operation_digest": None, "status": "SUCCEEDED",
            }
            return
        intent = matches[0]
        terminal = self._terminal(intent)
        if (intent["task_id"] != self.task or intent["inputs"]["role"] != "IMPLEMENT"
                or terminal["status"] != "SUCCEEDED" or terminal["candidate_sha"] != origin["candidate_sha"]
                or intent["command"]["provider"] != identity["provider"]
                or intent["command"]["command_digest"] != identity["command_digest"]):
            raise ValueError("implementation origin mismatch")
        self._operation(intent)

    def executable_origins(self, origins: list[dict]) -> list[dict]:
        result = []
        for origin in origins:
            execution = self.store.conn.execute("SELECT * FROM executions WHERE id=?", (origin["execution_id"],)).fetchone()
            values = set()
            if execution["executable"] is not None:
                values.update(_launch_executables(execution["executable"])[1])
            intent = next((row for row in self.history if row["event"] == "intent"
                           and row["execution_id"] == origin["execution_id"]), None)
            for row in self.store.conn.execute("SELECT payload FROM audit_events WHERE event_type='provider.dispatch_qualification'"):
                proof = json.loads(row["payload"], object_pairs_hook=self.operations._unique)
                if not isinstance(proof, dict):
                    raise TypeError("invalid executable qualification")
                if proof.get("execution_id") != origin["execution_id"]:
                    continue
                self._check_executable_qualification(proof, intent)
                values.update(_launch_executables(
                    proof.get("executable"), proof.get("launch_executable"),
                    linux_script_interpreter=proof.get("linux_script_interpreter"),
                )[1])
            if not values:
                raise ValueError("missing implementation executable provenance")
            result.append({"execution_id": origin["execution_id"], "executables": sorted(values)})
        return result

    def _check_executable_qualification(self, proof: dict, intent: dict | None) -> None:
        if intent is None or (
            proof.get("task_id"), proof.get("intent_digest"), proof.get("operation_digest"),
            proof.get("inputs"), proof.get("command"), proof.get("provider"), proof.get("capability"),
            proof.get("status"), proof.get("version"),
        ) != (self.task, intent["digest"], intent["operation_digest"], intent["inputs"],
              intent["command"], intent["command"]["provider"], "code", "PASS", 1):
            raise ValueError("unbound implementation executable qualification")
        if type(proof.get("version")) is not int or proof.get("receipt_digest") != self.operations._digest(
            {key: value for key, value in proof.items() if key != "receipt_digest"}
        ):
            raise ValueError("invalid implementation executable qualification digest")

    def _is_superseded_legacy_origin(self, origin: dict) -> bool:
        """Allow a pre-governed ancestor explicitly superseded before governed IMPLEMENT began while keeping it in origins."""
        from .recovery import _candidate_superseded

        sha = origin.get("candidate_sha")
        execution_id = origin.get("execution_id")
        if not isinstance(sha, str) or not isinstance(execution_id, str):
            return False
        if self.root_candidate is None or _candidate_superseded(self.store, self.task, self.root_candidate):
            return False
        if not _candidate_superseded(self.store, self.task, sha):
            return False
        qual = self.store.conn.execute(
            "SELECT 1 FROM audit_events WHERE event_type='provider.dispatch_qualification' "
            "AND json_extract(CASE WHEN json_valid(payload) THEN payload ELSE '{}' END, '$.execution_id')=? LIMIT 1",
            (execution_id,),
        ).fetchone()
        if qual is not None:
            return False
        gov_row = self.store.conn.execute(
            "SELECT MIN(rowid) AS earliest_rowid, MIN(created_at) AS earliest_ts FROM audit_events "
            "WHERE json_extract(CASE WHEN json_valid(payload) THEN payload ELSE '{}' END, '$.task_id')=? "
            "AND ("
            "  (event_type=? AND json_extract(CASE WHEN json_valid(payload) THEN payload ELSE '{}' END, '$.event')='intent' "
            "   AND json_extract(CASE WHEN json_valid(payload) THEN payload ELSE '{}' END, '$.inputs.role')='IMPLEMENT') "
            "  OR event_type=? "
            "  OR (event_type='provider.dispatch_qualification' "
            "      AND json_extract(CASE WHEN json_valid(payload) THEN payload ELSE '{}' END, '$.inputs.role')='IMPLEMENT')"
            ")",
            (self.task, self.operations.EVENT, self.operations.AUTH_EVENT),
        ).fetchone()
        if gov_row is None or gov_row["earliest_rowid"] is None or gov_row["earliest_ts"] is None:
            return False
        earliest_rowid = int(gov_row["earliest_rowid"])
        earliest_ts = float(gov_row["earliest_ts"])
        superseded_before = False
        for row in self.store.conn.execute(
            "SELECT payload FROM audit_events WHERE event_type='task.baseline_advanced' "
            "AND json_extract(CASE WHEN json_valid(payload) THEN payload ELSE '{}' END, '$.task_id')=? "
            "AND rowid < ?",
            (self.task, earliest_rowid),
        ).fetchall():
            try:
                payload = json.loads(row["payload"])
            except (TypeError, ValueError):
                continue
            items = payload.get("superseded_candidates") if isinstance(payload, dict) else None
            if isinstance(items, list) and sha in items:
                superseded_before = True
                break
        if not superseded_before:
            return False
        exec_row = self.store.conn.execute(
            "SELECT started_at FROM executions WHERE id=? AND task_id=?",
            (execution_id, self.task),
        ).fetchone()
        if exec_row is None or exec_row["started_at"] is None:
            return False
        return float(exec_row["started_at"]) < earliest_ts

    def _has_governed_or_repair_history(self) -> bool:
        if any(row["event"] == "intent" and row["task_id"] == self.task
               and row["inputs"]["role"] == "IMPLEMENT" for row in self.history):
            return True
        for row in self.store.conn.execute(
            "SELECT event_type,payload FROM audit_events WHERE event_type IN (?,?)",
            (self.operations.AUTH_EVENT, "provider.dispatch_qualification"),
        ):
            value = json.loads(row["payload"], object_pairs_hook=self.operations._unique)
            if not isinstance(value, dict):
                raise TypeError("invalid governed identity marker")
            if value.get("task_id") != self.task:
                continue
            if row["event_type"] == self.operations.AUTH_EVENT:
                return True
            inputs = value.get("inputs")
            if not isinstance(inputs, dict) or inputs.get("role") not in {"IMPLEMENT", "REVIEW_NORMAL", "REVIEW_ADVERSE"}:
                raise TypeError("invalid qualification inputs")
            if inputs.get("role") == "IMPLEMENT":
                return True
        return self.store.conn.execute(
            "SELECT 1 FROM task_remediations WHERE task_id=? LIMIT 1", (self.task,),
        ).fetchone() is not None

    def _terminal(self, intent: dict) -> dict:
        terminal = [row for row in self.history if row["event"] == "terminal"
                    and row["intent_digest"] == intent["digest"]]
        if len(terminal) != 1 or terminal[0]["status"] == "UNKNOWN":
            raise ValueError("unknown implementation outcome")
        return terminal[0]

    def _operation(self, producer: dict) -> None:
        from .provider_infrastructure_recovery import CHECKPOINT_REASON, REASON

        digests = {producer["operation_digest"]}
        authorization = producer["inputs"]["authorization_digest"]
        if authorization is not None:
            for row in self.operations._authorizations(self.store):
                if row["receipt_digest"] != authorization:
                    continue
                if row["reason"] in {REASON, CHECKPOINT_REASON}:
                    digests.add(row["predecessor_operation"])
                if row["reason"] == CHECKPOINT_REASON:
                    digests.add(row["allowance"]["original_operation"])
        attempts = [row for row in self.history if row["event"] == "intent"
                    and row["operation_digest"] in digests]
        for intent in attempts:
            terminal = self._terminal(intent)
            if terminal["status"] == "NOT_STARTED":
                if any(row["event"] == "process" and row["intent_digest"] == intent["digest"] for row in self.history):
                    raise ValueError("contradictory no-start proof")
                continue
            self.origins[intent["execution_id"]] = {
                **intent["command"], "execution_id": intent["execution_id"],
                "candidate_sha": terminal["candidate_sha"], "operation_digest": intent["operation_digest"],
                "status": terminal["status"],
            }
        parent = producer["inputs"]["candidate_sha"]
        if parent is not None:
            self.candidate(parent)


def _canonical_executable(value: object) -> str:
    if not isinstance(value, str) or not value or not Path(value).is_absolute():
        raise ValueError("executable identity must be an absolute recorded path")
    return os.path.normcase(os.path.normpath(value))


def _launch_executables(
    executable: object, launch_executable: object = None, *, linux_script_interpreter: object = None,
) -> tuple[str, set[str]]:
    primary = _canonical_executable(executable)
    paths = {primary}
    launch = primary if launch_executable is None else _canonical_executable(launch_executable)
    if os.name == "nt" and any(Path(path).suffix.lower() in {".bat", ".cmd"} for path in (primary, launch)):
        paths.add(_windows_batch_host())
    if linux_script_interpreter is not None:
        paths.add(_canonical_executable(linux_script_interpreter))
    return primary, paths


def _windows_batch_host() -> str:
    """Resolve the OS image used by CreateProcess for Windows batch files."""
    import ctypes

    directory = ctypes.create_unicode_buffer(32768)
    try:
        length = ctypes.WinDLL("kernel32", use_last_error=True).GetSystemDirectoryW(directory, len(directory))
        if not 0 < length < len(directory):
            raise ValueError("Windows batch host identity unavailable")
        host = (Path(directory.value) / "cmd.exe").resolve(strict=True)
        if not host.is_file():
            raise ValueError("Windows batch host identity unavailable")
        return _canonical_executable(str(host))
    except (OSError, RuntimeError, AttributeError) as exc:
        raise ValueError("Windows batch host identity unavailable") from exc


def require_independent_implementation_lineage(
    store: Store, task: str, candidate: str, reviewer: dict, *,
    executable: str | None = None, launch_executable: str | None = None,
    linux_script_interpreter: str | None = None, require_executable: bool = False,
) -> dict:
    """Governed review rejects every recorded contributor, including failed attempts."""
    from .provider_operations import OperationRefusal
    try:
        from .recovery import _candidate_superseded

        if not valid_command_snapshot(reviewer):
            raise ValueError("invalid reviewer")
        if _candidate_superseded(store, task, candidate):
            raise ValueError("superseded candidate")
        lineage = _ImplementationLineage(store, task, root_candidate=candidate)
        identity = lineage.candidate(candidate)
        origins = sorted(lineage.origins.values(), key=lambda row: row["execution_id"])
        providers = sorted({row["provider"].casefold() for row in origins})
        aliases = sorted({alias for row in origins for alias in row["alias_digests"]})
        executable_origins = lineage.executable_origins(origins) if require_executable else None
        selected = _launch_executables(
            executable, launch_executable, linux_script_interpreter=linux_script_interpreter,
        ) if require_executable else None
    except (ValueError, TypeError, KeyError, OverflowError, RecursionError) as exc:
        raise OperationRefusal("operation_review_identity_unverified") from exc
    if set(reviewer["alias_digests"]) & set(aliases):
        raise OperationRefusal("operation_review_not_independent")
    result = {**identity, "providers": providers, "alias_digests": aliases, "lineage_origins": origins}
    if executable_origins is not None and selected is not None:
        primary, reviewer_paths = selected
        result.update(executable_origins=executable_origins, reviewer_executable=primary,
                      reviewer_executables=sorted(reviewer_paths),
                      account_identity="NOT_VERIFIED", publisher_identity="NOT_VERIFIED")
    return result
