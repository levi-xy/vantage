"""Check that Codex routing stays explicit per spawn."""

import runpy
import shutil
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
check = runpy.run_path(str(REPO / "scripts" / "check_codex.py"))["check"]


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    paths = (
        "AGENTS.md",
        ".codex/config.toml",
        ".codex/agents/builder.toml",
        ".codex/agents/reviewer.toml",
    )
    for path in paths:
        target = tmp_path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(REPO / path, target)
    return tmp_path


def test_checkout_has_valid_codex_routing() -> None:
    check(REPO)


@pytest.mark.parametrize(
    ("role_name", "setting"),
    [("builder", 'model = "gpt-6-luna"'), ("reviewer", 'model_reasoning_effort = "low"')],
)
def test_role_cannot_pin_model_or_effort(checkout: Path, role_name: str, setting: str) -> None:
    role = checkout / ".codex" / "agents" / f"{role_name}.toml"
    with role.open("a", encoding="utf-8") as stream:
        stream.write(f"\n{setting}\n")

    with pytest.raises(SystemExit, match="must leave model and effort to each spawn"):
        check(checkout)


def test_light_reviewer_uses_approved_model(checkout: Path) -> None:
    instructions = checkout / "AGENTS.md"
    content = instructions.read_text(encoding="utf-8")
    instructions.write_text(
        content.replace("`gpt-6.2-sol` / `low` |", "`gpt-6-luna` / `low` |"),
        encoding="utf-8",
    )

    with pytest.raises(SystemExit, match="approved Codex model and effort for each tier"):
        check(checkout)
