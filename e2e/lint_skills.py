#!/usr/bin/env python3
"""Static lint for the methodic skills — the cheap, no-secret CI tier.

Runs on every push. Three checks, no LLM and no network:

1. Every SKILL.md (chronicle plugin: `skills/*/SKILL.md`; research plugin:
   `research-plugin/skills/*/SKILL.md`) has YAML frontmatter with `name` +
   `description`.
2. The plugin mirrors are in sync: `plugins/chronicle` mirrors the root
   `skills/`, `mcp/`, `.antigravity-plugin/plugin.json`, and `mcp_config.json`
   (the chronicle plugin lives at the repo root), and `plugins/research`
   mirrors `research-plugin/skills/` and
   `research-plugin/.antigravity-plugin/plugin.json` (the research plugin ships
   no MCP server of its own — it relies on the chronicle plugin's).
3. Antigravity manifests and `mcp_config.json` are valid, match the Claude Code
   and Codex plugin versions, and do not pass literal `${HOME}` in MCP `env`.
4. No **stale API surface** in any SKILL.md — the retired scope/auth
   mechanisms must not creep back into what an agent executes (see
   `runes/chronicle/designs/auth.md` "API key authorization" + ui-scope.md).
   Forbidden: the ambient active-scope override (`active_org`,
   `X-Chronicle-Active-Owner`), the abandoned per-key "default org", and the
   removed `<capability>:<verb>` pseudo-actions (`session_search:read`,
   `report_writes:write`).

Exit non-zero on any violation, printing each with its file:line.
"""

from __future__ import annotations

import json
import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent

# Canonical skill sources: the chronicle plugin is the repo root; the research
# plugin lives under research-plugin/.
SKILLS_DIR = ROOT / "skills"
RESEARCH_SKILLS_DIR = ROOT / "research-plugin" / "skills"

CODEX_PLUGIN_DIR = ROOT / "plugins" / "chronicle"
CODEX_SKILLS_DIR = CODEX_PLUGIN_DIR / "skills"
CODEX_MCP_DIR = CODEX_PLUGIN_DIR / "mcp"

CODEX_RESEARCH_PLUGIN_DIR = ROOT / "plugins" / "research"
CODEX_RESEARCH_SKILLS_DIR = CODEX_RESEARCH_PLUGIN_DIR / "skills"

# (pattern, why) — regex per line, case-sensitive where it matters. Patterns
# are word-bounded where a *sanctioned* phrase shares a prefix with a retired
# one: the recorded `organization_id:` in ~/.methodic/config.yaml is
# legitimately described as a "default organization" (README "Organization
# scope" convention), and must not trip the rule for the retired per-key
# "default org".
FORBIDDEN: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"active_org"), "ambient active-scope override was retired; org is an explicit request field"),
    (re.compile(r"X-Chronicle-Active-Owner"), "the active-owner header was retired (require_active_scope removed)"),
    (re.compile(r"session_search:read"), "capability pseudo-actions were removed; searching is plain read"),
    (re.compile(r"report_writes:write"), "capability pseudo-actions were removed; use a type-qualified write"),
    (re.compile(r"\bdefault org\b"), "per-key 'default org' was abandoned; name the org on the call (the recorded config.yaml organization_id is the one sanctioned default)"),
    (re.compile(r"default_scope"), "per-key default_scope was abandoned"),
    (re.compile(r"\b(methodic|user)_reviewed\b"), "the review booleans became reviewer classes; filter with reviewed_by= / awaiting= over user | agent | methodic_agent | methodic_human"),
]

# Scan only the SKILL.md files for stale surface — these are what an agent
# actually executes, so a forbidden string here means a skill would *use* the
# retired API. The top-level README is deliberately NOT scanned: its "Active
# scope" convention legitimately *names* the retired mechanisms to forbid them,
# which would be a false positive.
def _canonical_skill_mds() -> list[pathlib.Path]:
    return sorted(SKILLS_DIR.glob("*/SKILL.md")) + sorted(
        RESEARCH_SKILLS_DIR.glob("*/SKILL.md")
    )


def _scan_targets() -> list[pathlib.Path]:
    return _canonical_skill_mds()


def _check_frontmatter(skill_md: pathlib.Path, errors: list[str]) -> None:
    text = skill_md.read_text(encoding="utf-8")
    if not text.startswith("---"):
        errors.append(f"{skill_md.relative_to(ROOT)}: missing YAML frontmatter (no leading '---')")
        return
    # Frontmatter is between the first two '---' fences.
    parts = text.split("---", 2)
    if len(parts) < 3:
        errors.append(f"{skill_md.relative_to(ROOT)}: unterminated frontmatter")
        return
    fm = parts[1]
    for field in ("name", "description"):
        if not re.search(rf"^{field}\s*:", fm, re.MULTILINE):
            errors.append(f"{skill_md.relative_to(ROOT)}: frontmatter missing '{field}:'")


def _check_stale_surface(path: pathlib.Path, errors: list[str]) -> None:
    for i, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        for pat, why in FORBIDDEN:
            if pat.search(line):
                errors.append(
                    f"{path.relative_to(ROOT)}:{i}: stale API surface '{pat.pattern}' — {why}"
                )


def _check_skills_mirror(
    canonical_skills_dir: pathlib.Path,
    mirror_skills_dir: pathlib.Path,
    mirror_label: str,
    errors: list[str],
) -> None:
    """Byte-for-byte skill parity between a canonical skills dir and its mirror."""
    for skill_md in sorted(canonical_skills_dir.glob("*/SKILL.md")):
        mirrored = mirror_skills_dir / skill_md.parent.name / "SKILL.md"
        if not mirrored.is_file():
            errors.append(f"codex mirror missing {mirrored.relative_to(ROOT)}")
            continue
        if skill_md.read_bytes() != mirrored.read_bytes():
            errors.append(
                "codex mirror drift: "
                f"{skill_md.relative_to(ROOT)} != {mirrored.relative_to(ROOT)}"
            )

    canonical_names = {p.parent.name for p in canonical_skills_dir.glob("*/SKILL.md")}
    mirror_names = {p.parent.name for p in mirror_skills_dir.glob("*/SKILL.md")}
    for extra in sorted(mirror_names - canonical_names):
        errors.append(f"codex mirror has extra skill {mirror_label}/skills/{extra}")


def _check_codex_mirror(errors: list[str]) -> None:
    """The Codex marketplace requires a plugin subdirectory with real files.

    Keep `plugins/chronicle` byte-for-byte mirrored from the canonical root
    `skills/` and `mcp/` directories, and `plugins/research` mirrored from
    `research-plugin/skills/`, so Claude Code and Codex execute the same
    instructions/tools. The research mirror carries no `mcp/` — the research
    plugin ships no MCP server of its own.
    """
    if not CODEX_PLUGIN_DIR.is_dir():
        errors.append("codex mirror missing: plugins/chronicle")
        return
    if not CODEX_SKILLS_DIR.is_dir():
        errors.append("codex mirror missing: plugins/chronicle/skills")
        return
    if not CODEX_MCP_DIR.is_dir():
        errors.append("codex mirror missing: plugins/chronicle/mcp")
        return

    _check_skills_mirror(SKILLS_DIR, CODEX_SKILLS_DIR, "plugins/chronicle", errors)

    for rel in (
        "server.js",
        "server.py",
        "server.test.js",
        "server_test.py",
        "launch.sh",
        "PLAN.md",
    ):
        canonical = ROOT / "mcp" / rel
        mirrored = CODEX_MCP_DIR / rel
        if not mirrored.is_file():
            errors.append(f"codex mirror missing {mirrored.relative_to(ROOT)}")
            continue
        if canonical.read_bytes() != mirrored.read_bytes():
            errors.append(
                "codex mirror drift: "
                f"{canonical.relative_to(ROOT)} != {mirrored.relative_to(ROOT)}"
            )

    if not CODEX_RESEARCH_PLUGIN_DIR.is_dir():
        errors.append("codex mirror missing: plugins/research")
        return
    if not CODEX_RESEARCH_SKILLS_DIR.is_dir():
        errors.append("codex mirror missing: plugins/research/skills")
        return
    _check_skills_mirror(
        RESEARCH_SKILLS_DIR, CODEX_RESEARCH_SKILLS_DIR, "plugins/research", errors
    )


def _load_json(path: pathlib.Path, errors: list[str]) -> dict | None:
    if not path.is_file():
        errors.append(f"missing manifest: {path.relative_to(ROOT)}")
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        errors.append(f"{path.relative_to(ROOT)}: invalid JSON ({exc})")
        return None
    if not isinstance(data, dict):
        errors.append(f"{path.relative_to(ROOT)}: expected top-level JSON object")
        return None
    return data


def _check_antigravity_manifests(errors: list[str]) -> None:
    """Validate Antigravity manifests, MCP configs, and cross-harness parity.

    Antigravity shares the existing skills/ and mcp/ trees via
    `.antigravity-plugin/plugin.json` and `mcp_config.json` at both the
    canonical roots (`.` and `research-plugin/`) and the self-contained
    `plugins/{chronicle,research}` mirrors.
    """
    mirror_pairs = (
        (
            ROOT / ".antigravity-plugin" / "plugin.json",
            CODEX_PLUGIN_DIR / ".antigravity-plugin" / "plugin.json",
        ),
        (
            ROOT / "mcp_config.json",
            CODEX_PLUGIN_DIR / "mcp_config.json",
        ),
        (
            ROOT / "research-plugin" / ".antigravity-plugin" / "plugin.json",
            CODEX_RESEARCH_PLUGIN_DIR / ".antigravity-plugin" / "plugin.json",
        ),
    )

    for canonical, mirrored in mirror_pairs:
        c_data = _load_json(canonical, errors)
        m_data = _load_json(mirrored, errors)
        if c_data is not None and m_data is not None:
            if canonical.read_bytes() != mirrored.read_bytes():
                errors.append(
                    "antigravity mirror drift: "
                    f"{canonical.relative_to(ROOT)} != {mirrored.relative_to(ROOT)}"
                )

    # Version parity across Claude Code, Codex, and Antigravity manifests.
    version_groups = (
        (
            "chronicle",
            (
                ROOT / ".claude-plugin" / "plugin.json",
                CODEX_PLUGIN_DIR / "plugin.json",
                CODEX_PLUGIN_DIR / ".codex-plugin" / "plugin.json",
                ROOT / ".antigravity-plugin" / "plugin.json",
                CODEX_PLUGIN_DIR / ".antigravity-plugin" / "plugin.json",
            ),
        ),
        (
            "research",
            (
                ROOT / "research-plugin" / ".claude-plugin" / "plugin.json",
                CODEX_RESEARCH_PLUGIN_DIR / "plugin.json",
                CODEX_RESEARCH_PLUGIN_DIR / ".codex-plugin" / "plugin.json",
                ROOT / "research-plugin" / ".antigravity-plugin" / "plugin.json",
                CODEX_RESEARCH_PLUGIN_DIR / ".antigravity-plugin" / "plugin.json",
            ),
        ),
    )
    for plugin_name, paths in version_groups:
        versions: dict[str, list[str]] = {}
        for path in paths:
            data = _load_json(path, errors)
            if data is None:
                continue
            ver = data.get("version")
            if not isinstance(ver, str) or not ver.strip():
                errors.append(f"{path.relative_to(ROOT)}: missing 'version'")
                continue
            versions.setdefault(ver, []).append(str(path.relative_to(ROOT)))
        if len(versions) > 1:
            detail = ", ".join(f"{v} ({', '.join(ps)})" for v, ps in sorted(versions.items()))
            errors.append(f"{plugin_name} plugin version mismatch across harnesses: {detail}")

    # Validate Antigravity mcp_config.json specifics.
    for mcp_cfg_path in (ROOT / "mcp_config.json", CODEX_PLUGIN_DIR / "mcp_config.json"):
        data = _load_json(mcp_cfg_path, errors)
        if data is None:
            continue
        servers = data.get("mcpServers")
        if not isinstance(servers, dict) or not isinstance(servers.get("chronicle"), dict):
            errors.append(f"{mcp_cfg_path.relative_to(ROOT)}: missing mcpServers.chronicle")
            continue
        chronicle = servers["chronicle"]
        args = chronicle.get("args")
        if not isinstance(args, list) or "${PLUGIN_ROOT}/mcp/launch.sh" not in args:
            errors.append(
                f"{mcp_cfg_path.relative_to(ROOT)}: expected '${{PLUGIN_ROOT}}/mcp/launch.sh' in args"
            )
        env = chronicle.get("env")
        if isinstance(env, dict) and any(
            isinstance(v, str) and "${HOME}" in v for v in env.values()
        ):
            errors.append(
                f"{mcp_cfg_path.relative_to(ROOT)}: do not pass literal '${{HOME}}' in env; "
                "Antigravity inherits the agent environment and treats undeclared ${VAR} as literal text"
            )


def main() -> int:
    if not SKILLS_DIR.is_dir():
        print(f"lint: no skills/ dir at {SKILLS_DIR}", file=sys.stderr)
        return 1
    if not RESEARCH_SKILLS_DIR.is_dir():
        print(f"lint: no research-plugin skills dir at {RESEARCH_SKILLS_DIR}", file=sys.stderr)
        return 1

    errors: list[str] = []
    skill_mds = _canonical_skill_mds()
    if not skill_mds:
        errors.append("lint: no skills/*/SKILL.md found")
    for skill_md in skill_mds:
        _check_frontmatter(skill_md, errors)
    _check_codex_mirror(errors)
    _check_antigravity_manifests(errors)
    for target in _scan_targets():
        _check_stale_surface(target, errors)

    if errors:
        print("Skill lint FAILED:\n", file=sys.stderr)
        for e in errors:
            print(f"  - {e}", file=sys.stderr)
        return 1

    n_chronicle = len(list(SKILLS_DIR.glob("*/SKILL.md")))
    n_research = len(list(RESEARCH_SKILLS_DIR.glob("*/SKILL.md")))
    print(
        f"Skill lint OK — {n_chronicle} chronicle + {n_research} research skills, "
        "no stale API surface."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
