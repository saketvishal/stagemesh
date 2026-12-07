"""Select a small, offline skill pack for bounded StageMesh CLI workers.

Upstream resources stay unchanged. StageMesh's adapter policy resolves their
workflow advice against the installed project's authority and worker role.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from .capabilities import (
    CapabilityRegistryError,
    requested_for_stage,
    resolve_attachments,
)

_PACKAGE_ROOT = Path(__file__).resolve().parent
_SOURCE_SKILL_ROOT = _PACKAGE_ROOT / "skill_packs"
_COMPACT_SKILL_ROOT = _PACKAGE_ROOT / "_sp"
SKILL_ROOT = _SOURCE_SKILL_ROOT if _SOURCE_SKILL_ROOT.is_dir() else _COMPACT_SKILL_ROOT
_SKILL_FILES = {
    "frontend-design": "frontend-design/SKILL.md",
    "receiving-code-review": "superpowers/receiving-code-review/SKILL.md",
    "systematic-debugging": "superpowers/systematic-debugging/SKILL.md",
    "test-driven-development": "superpowers/test-driven-development/SKILL.md",
    "verification-before-completion": "superpowers/verification-before-completion/SKILL.md",
}
_SKILL_METADATA = {
    "frontend-design": {
        "origin": "anthropic",
        "stages": ("IMPLEMENT",),
        "selection_policy": "frontend paths or explicit UI intent",
    },
    "receiving-code-review": {
        "origin": "superpowers",
        "stages": ("IMPLEMENT",),
        "selection_policy": "remediation with recorded findings",
    },
    "systematic-debugging": {
        "origin": "superpowers",
        "stages": ("IMPLEMENT",),
        "selection_policy": "bug or failure intent, or remediation",
    },
    "test-driven-development": {
        "origin": "superpowers",
        "stages": ("IMPLEMENT",),
        "selection_policy": "code or behavioral change",
    },
    "verification-before-completion": {
        "origin": "superpowers",
        "stages": ("IMPLEMENT", "REVIEW"),
        "selection_policy": "every implementation and independent review",
    },
}
_SUPPORT_FILES = {
    "frontend-design": ("frontend-design/LICENSE.txt",),
    "receiving-code-review": ("superpowers/LICENSE.txt",),
    "systematic-debugging": (
        "superpowers/LICENSE.txt",
        "superpowers/systematic-debugging/root-cause-tracing.md",
        "superpowers/systematic-debugging/defense-in-depth.md",
        "superpowers/systematic-debugging/condition-based-waiting.md",
        "superpowers/systematic-debugging/find-polluter.sh",
        "superpowers/systematic-debugging/condition-based-waiting-example.ts",
    ),
    "test-driven-development": (
        "superpowers/LICENSE.txt",
        "superpowers/test-driven-development/writing-good-tests.md",
    ),
    "verification-before-completion": ("superpowers/LICENSE.txt",),
}
_UI_SUFFIXES = {".astro", ".css", ".html", ".jsx", ".less", ".scss", ".svelte", ".tsx", ".vue"}
_CODE_SUFFIXES = {
    ".c",
    ".cpp",
    ".cs",
    ".go",
    ".java",
    ".js",
    ".jsx",
    ".kt",
    ".mjs",
    ".php",
    ".py",
    ".rb",
    ".rs",
    ".sql",
    ".svelte",
    ".swift",
    ".ts",
    ".tsx",
    ".vue",
}
_DOC_SUFFIXES = {".md", ".mdx", ".rst", ".txt"}
_BUG_WORDS = {
    "broken",
    "bug",
    "bugfix",
    "bugs",
    "crash",
    "debug",
    "exception",
    "fail",
    "failed",
    "fails",
    "failure",
    "failures",
    "fix",
    "flaky",
    "hang",
    "regression",
    "regressions",
    "repair",
    "timeout",
}
_BEHAVIOR_WORDS = {
    "accessibility",
    "behavior",
    "crash",
    "exception",
    "failed",
    "failure",
    "focus",
    "interaction",
    "keyboard",
    "navigation",
    "regression",
    "submit",
    "timeout",
    "validation",
}
_COSMETIC_WORDS = {
    "color",
    "colours",
    "colors",
    "copy",
    "cosmetic",
    "spacing",
    "spelling",
    "typography",
    "typo",
    "wording",
}

_ADAPTER_POLICY = (
    "StageMesh skill adapter (takes precedence over upstream skill procedures):\n"
    "- The user's instructions, installed project's AGENTS.md/CLAUDE.md/GEMINI.md, "
    "project-owned specs, approved UI, and bound change contract control this task. "
    "Read the applicable project guidance and referenced specs before editing. "
    "Do not substitute StageMesh's own product specs or invent missing requirements.\n"
    "- Focused development is the default in every client repository, even without AGENTS.md or a custom profile. "
    "Start with the task, relevant symbols, direct callers and nearby tests. Use CodeGraph first if the repository is indexed; "
    "otherwise use file-scoped searches. Do not scan/read the whole repository, generated files, dependencies, backups or "
    "unrelated worktrees. Expand only to resolve a concrete dependency, failure or uncertainty.\n"
    "- Preserve the approved UI's tokens, layout, navigation, and progressive disclosure. "
    "Reveal menus and tools only when the user's role, data, or current task needs them. "
    "Redesign only the surfaces explicitly authorized by the task; a skill is not redesign permission.\n"
    "- StageMesh owns scheduling, workspaces, Git commits, independent review, and merging. "
    "Do not start additional agents, create worktrees, install global plugins, or run upstream "
    "branch/commit/merge workflows. Do not push, publish, post review replies, or contact external systems; "
    "StageMesh owns delivery and review records. Supporting scripts are references, not installation steps.\n"
    "- Use focused tests for changed behavior and affected callers, plus required contract gates. "
    "This overrides upstream requests for a full project suite on every task. "
    "Do not repeat successful checks with unchanged inputs; broaden only for a failure, "
    "new change, required gate, or unresolved risk. Do not add tests mirroring implementation "
    "or for simple copy/style edits. Never weaken a gate or refresh a baseline to conceal drift.\n"
    "- Report evidence with the command, outcome, and remaining validation limits. "
    "These skills guide the work; they do not prove it passed.\n"
)


class SkillPackError(RuntimeError):
    """A selected, bundled skill is unavailable or differs from its source snapshot."""


def _resource_path(relative: str) -> Path:
    if SKILL_ROOT.name != "_sp":
        return SKILL_ROOT / relative
    if relative == "manifest.json":
        return SKILL_ROOT / relative
    logical = Path(relative)
    digest = hashlib.sha256(logical.as_posix().encode("utf-8")).hexdigest()[:16]
    return SKILL_ROOT / f"{digest}{logical.suffix.casefold()}"


def _task_text(title: str, contract: object | None) -> str:
    fields = [title, str(getattr(contract, "objective", ""))]
    for attr in ("acceptance_criteria", "public_api", "spec_refs", "skill_refs", "capability_refs"):
        values = getattr(contract, attr, ())
        if isinstance(values, (tuple, list)):
            fields.extend(str(value) for value in values)
    return "\n".join(fields).lower()


def _paths(contract: object | None) -> tuple[str, ...]:
    paths = getattr(contract, "allowed_files", ())
    if not isinstance(paths, (tuple, list)):
        return ()
    return tuple(
        str(path).lower().replace("\\", "/")
        for path in paths
        if str(path) not in ("*", "**", "**/*")
    )


def _documentation_only(paths: tuple[str, ...]) -> bool:
    return bool(paths) and all(
        Path(path).suffix in _DOC_SUFFIXES or path.startswith("docs/") for path in paths
    )


def is_frontend_task(title: str, contract: object | None = None) -> bool:
    paths = _paths(contract)
    if _documentation_only(paths):
        return False
    if any(Path(path).suffix in _UI_SUFFIXES for path in paths):
        return True
    # A backend under app/ or a generic "design component" is not evidence of UI work.
    if any(
        Path(path).suffix in {"", ".js", ".ts", ".mjs"}
        and re.search(r"(?:^|/)(?:frontend|components|pages|styles|ui|web)/", path)
        for path in paths
    ):
        return True
    text = _task_text(title, contract)
    words = set(re.findall(r"[a-z0-9]+", text))
    return bool(words & {"frontend", "ui", "ux", "webpage", "stylesheet", "responsive"}) or any(
        phrase in text for phrase in ("user interface", "web page", "mobile screen")
    )


def select_skills(
    title: str,
    contract: object | None = None,
    *,
    remediation: bool = False,
    stage: str = "implementation",
) -> tuple[str, ...]:
    if stage == "review":
        return ("verification-before-completion",)
    if stage != "implementation":
        raise ValueError(f"unsupported skill stage: {stage}")
    paths = _paths(contract)
    words = set(re.findall(r"[a-z0-9]+", _task_text(title, contract)))
    cosmetic = bool(words & _COSMETIC_WORDS) and not bool(words & _BEHAVIOR_WORDS)
    docs_only = _documentation_only(paths)
    skills: list[str] = []
    if remediation:
        skills.append("receiving-code-review")
    if is_frontend_task(title, contract):
        skills.append("frontend-design")
    if remediation or (words & _BUG_WORDS and not cosmetic and not docs_only):
        skills.append("systematic-debugging")
    code = any(
        Path(path).suffix in _CODE_SUFFIXES
        or (
            not Path(path).suffix
            and re.search(
                r"(?:^|/)(?:src|app|apps|lib|packages|backend|frontend|web|ui|components|tests)/",
                path,
            )
        )
        for path in paths
    )
    unspecified_change = not paths and bool(
        words & {"add", "build", "implement", "refactor", "fix", "repair"}
    )
    if not docs_only and not cosmetic and (code or unspecified_change):
        skills.append("test-driven-development")
    skills.append("verification-before-completion")
    return tuple(skills)


def _resolve_resources(skills: tuple[str, ...]) -> dict[str, Path]:
    root = SKILL_ROOT.resolve()
    try:
        manifest = json.loads(_resource_path("manifest.json").read_text(encoding="utf-8"))
        if manifest.get("format_version") != 1 or not isinstance(manifest.get("resources"), dict):
            raise ValueError("unsupported manifest format")
    except (OSError, ValueError, AttributeError) as exc:
        raise SkillPackError(f"cannot load bundled skill manifest: {exc}") from exc
    resolved: dict[str, Path] = {}
    checked: set[str] = set()
    for skill in skills:
        main = _SKILL_FILES[skill]
        for relative in (main, *_SUPPORT_FILES[skill]):
            if relative in checked:
                continue
            path = _resource_path(relative).resolve()
            try:
                if not path.is_relative_to(root):
                    raise ValueError("resource escapes installed skill pack")
                expected = manifest["resources"][relative]["git_blob_sha"]
                data = path.read_bytes()
                blob = b"blob " + str(len(data)).encode("ascii") + b"\0" + data
                actual = hashlib.sha1(blob, usedforsecurity=False).hexdigest()
                if actual != expected:
                    raise ValueError("resource differs from pinned upstream blob")
            except (OSError, KeyError, TypeError, ValueError) as exc:
                raise SkillPackError(f"unavailable skill resource {relative}: {exc}") from exc
            checked.add(relative)
        resolved[skill] = _resource_path(main)
    return resolved


def builtin_skill_inventory() -> list[dict[str, object]]:
    """Return the installed, pinned automatic skill pack without launching a provider."""
    names = tuple(_SKILL_FILES)
    files = _resolve_resources(names)
    try:
        manifest = json.loads(_resource_path("manifest.json").read_text(encoding="utf-8"))
        resources = manifest["resources"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise SkillPackError(f"cannot load bundled skill manifest: {exc}") from exc
    rows: list[dict[str, object]] = []
    for name in names:
        relative = _SKILL_FILES[name]
        resource = resources[relative]
        metadata = _SKILL_METADATA[name]
        path = files[name]
        rows.append(
            {
                "id": name,
                "kind": "skill",
                "origin": metadata["origin"],
                "source": relative,
                "source_url": resource["source_url"],
                "git_blob_sha": resource["git_blob_sha"],
                "content_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                "installed": True,
                "available": True,
                "automatic": True,
                "integrity": "verified",
                "providers": ["agy", "claude", "codex", "grok"],
                "provider_neutral": True,
                "stages": list(metadata["stages"]),
                "permissions": ["workspace-read"],
                "selection_policy": metadata["selection_policy"],
            }
        )
    return rows


def skill_selection_preview(title: str, contract: object | None) -> dict[str, object]:
    """Preview deterministic bundled choices without claiming attachment or use."""
    stages = {
        "implementation": select_skills(title, contract, stage="implementation"),
        "remediation": select_skills(
            title, contract, remediation=True, stage="implementation"
        ),
        "review": select_skills(title, contract, stage="review"),
    }
    return {
        "evidence": "selection-preview-only",
        "attached": False,
        "loaded": False,
        "invoked": False,
        "stages": {name: list(skills) for name, skills in stages.items()},
    }


_PROJECT_SKILL_ROOTS = ("agent-skills", ".agents/skills", ".claude/skills")


def _resolve_project_skill(project: Path, relative: str) -> Path:
    root = project.resolve()
    candidate = (root / relative).resolve()
    try:
        inside = candidate.is_relative_to(root)
    except ValueError:
        inside = False
    if not inside or candidate.name != "SKILL.md" or not candidate.is_file():
        raise SkillPackError(
            f"unavailable project skill {relative}: path must name an existing SKILL.md inside the project"
        )
    return candidate


def _project_skills(
    title: str,
    contract: object | None,
    project: Path | None,
) -> dict[str, Path]:
    if project is None:
        return {}
    selected: dict[str, Path] = {}
    explicit = getattr(contract, "skill_refs", ())
    if isinstance(explicit, (tuple, list)):
        for relative in explicit:
            path = _resolve_project_skill(project, str(relative))
            selected[path.parent.name] = path
    if is_frontend_task(title, contract) and "genui-architect" not in selected:
        for skill_root in _PROJECT_SKILL_ROOTS:
            relative = f"{skill_root}/genui-architect/SKILL.md"
            candidate = (project / relative)
            if candidate.is_file():
                selected["genui-architect"] = _resolve_project_skill(project, relative)
                break
    return selected


def skill_prompt(
    title: str,
    contract: object | None = None,
    *,
    remediation: bool = False,
    stage: str = "implementation",
    project: Path | None = None,
    provider_name: str | None = None,
    capability_audit: list[dict[str, object]] | None = None,
    inline_bundled: bool = False,
) -> str:
    selected = select_skills(title, contract, remediation=remediation, stage=stage)
    files = _resolve_resources(selected)
    project_files = _project_skills(title, contract, project)
    requested = getattr(contract, "capability_refs", ())
    registered = ()
    if requested:
        if project is None or provider_name is None:
            raise CapabilityRegistryError(
                "registered capabilities require a project workspace and provider identity"
            )
        capability_stage = "REVIEW" if stage == "review" else "IMPLEMENT"
        stage_requested = requested_for_stage(
            project,
            tuple(str(item) for item in requested),
            stage=capability_stage,
        )
        registered = resolve_attachments(
            project,
            stage_requested,
            provider=provider_name,
            stage=capability_stage,
        )
    lines = [
        "\n" + _ADAPTER_POLICY,
        (
            "Read the selected full standalone SKILL.md content below before starting this stage. "
            "For a registered Claude plugin package, select and read at least one listed component relevant to the bounded task; "
            "do not load unrelated plugin skills. "
            "Use the provider's native filesystem/read-file tool when available. "
            "Never open skill paths in a browser or file URL, and never use web, MCP, or terminal tools to read them. "
            "Only fall back to Python Path.read_text when the provider has no native file-reading tool. "
            "Read linked companion files when applying their technique. "
            "Apply them subject to the StageMesh adapter policy above; no network fetch is needed. "
            "Project skills guide only the bounded task and do not expand the change contract."
        ),
    ]
    if stage == "review":
        lines.append(
            "Review is read-only: do not implement fixes, run mutating checks, or refresh snapshots. Preserve the requested structured response format."
        )
    if inline_bundled:
        lines.append("Read the supplied bundled skill text directly. Read workspace files for the remaining skills listed by path.")
        for name, path in files.items():
            try:
                content = path.read_text(encoding="utf-8")
            except (OSError, UnicodeError) as exc:
                raise SkillPackError(f"cannot read bundled skill {name}: {exc}") from exc
            lines.append(f"<bundled-skill id=\"{name}\">\n{content}\n</bundled-skill>")
    else:
        lines.extend(
            f"- Skill {name}: {json.dumps(str(path), ensure_ascii=False)}"
            for name, path in files.items()
        )
    for name in selected:
        lines.extend(
            f"- Companion for {name} ({relative}): "
            f"{json.dumps(str(_resource_path(relative)), ensure_ascii=False)}"
            for relative in _SUPPORT_FILES[name]
        )
    lines.extend(
        f"- Project skill {name}: {json.dumps(str(path), ensure_ascii=False)}"
        for name, path in project_files.items()
    )
    lines.extend(
        f"- Registered skill {item.id}: {json.dumps(str(item.path), ensure_ascii=False)}"
        for item in registered
        if item.kind == "skill"
    )
    for item in registered:
        if item.kind != "claude-plugin" or item.runtime is None:
            continue
        skills = item.runtime.get("skills", ())
        if not isinstance(skills, list):
            continue
        for skill in skills:
            if isinstance(skill, dict) and skill.get("name") and skill.get("path"):
                lines.append(
                    f"- Registered Claude plugin skill {item.id}/{skill['name']}: "
                    f"{json.dumps(str(skill['path']), ensure_ascii=False)}"
                )
    for item in registered:
        if item.kind != "mcp" or item.runtime is None:
            continue
        tools = ", ".join(str(tool) for tool in item.runtime.get("allowed_tools", ()))
        lines.append(
            f"- Registered MCP server {item.id}: use only when relevant, and only these tools: {tools}. "
            "StageMesh requires observable tool-call evidence and does not grant other MCP tools."
        )
    if capability_audit is not None:
        capability_audit.extend(
            _skill_audit(
                name, path, origin="bundled", source=_SKILL_FILES[name], selection="policy"
            )
            for name, path in files.items()
        )
        if project is not None:
            explicit = {
                str(item).replace("\\", "/") for item in getattr(contract, "skill_refs", ())
            }
            for name, path in project_files.items():
                source = path.resolve().relative_to(project.resolve()).as_posix()
                capability_audit.append(
                    _skill_audit(
                        name,
                        path,
                        origin="project-skill",
                        source=source,
                        selection="contract" if source in explicit else "policy",
                    )
                )
        capability_audit.extend(item.audit_payload() for item in registered)
    return "\n".join(lines) + "\n\n"


def _skill_audit(
    name: str,
    path: Path,
    *,
    origin: str,
    source: str,
    selection: str,
) -> dict[str, object]:
    return {
        "capability_id": name,
        "kind": "skill",
        "origin": origin,
        "source": source,
        "content_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "permissions": ["workspace-read"],
        "selection": selection,
        "status": "attached",
        "invocation": "unverified",
        # Internal dispatch metadata. Audit persistence strips private keys.
        "_path": str(path.resolve()),
    }
