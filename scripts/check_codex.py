"""Validate the Vantage Codex project settings, agent roles and model routing."""

import tomllib
from pathlib import Path


def read_config(path: Path) -> dict:
    try:
        with path.open("rb") as stream:
            return tomllib.load(stream)
    except (OSError, ValueError) as exc:
        raise SystemExit(f"Cannot load {path}: {exc}") from exc


def check(root: Path) -> None:
    directory = root / ".codex"
    config = read_config(directory / "config.toml")
    limit = config.get("project_doc_max_bytes")
    instructions = root / "AGENTS.md"
    size = instructions.stat().st_size
    if not isinstance(limit, int) or limit < size:
        raise SystemExit(f"project_doc_max_bytes must cover AGENTS.md ({size} bytes)")
    agents = config.get("agents")
    if not isinstance(agents, dict) or agents.get("enabled") is not True:
        raise SystemExit("Set agents.enabled to true")
    threads = agents.get("max_concurrent_threads_per_session")
    if not isinstance(threads, int) or threads < 2:
        raise SystemExit("Set agents.max_concurrent_threads_per_session to at least 2")

    for name in ("builder", "reviewer"):
        role = read_config(directory / "agents" / f"{name}.toml")
        if role.get("name") != name:
            raise SystemExit(f"{name}.toml must declare the name {name!r}")
        if {"model", "model_reasoning_effort"} & role.keys():
            raise SystemExit(f"{name}.toml must leave model and effort to each spawn")
        for field in ("description", "developer_instructions"):
            value = role.get(field)
            if not isinstance(value, str) or not value.strip():
                raise SystemExit(f"{name}.toml needs a nonempty {field}")

    routing = instructions.read_text(encoding="utf-8").partition("\n### Codex model routing\n")[2]
    rows = [
        tuple(cell.strip() for cell in line.strip("|").split("|"))
        for line in routing.partition("\n##")[0].splitlines()
        if line.startswith("|")
    ]
    expected = [
        ("Tier", "Builder model / effort", "Reviewer model / effort"),
        ("---", "---", "---"),
        ("Critical", "`gpt-6.3-astra` / `high`", "`gpt-6.3-astra` / `high`"),
        ("Standard", "`gpt-6.2-sol` / `medium`", "`gpt-6.2-sol` / `medium`"),
        ("Light", "`gpt-6-luna` / `low`", "`gpt-6.2-sol` / `low`"),
    ]
    if rows != expected:
        raise SystemExit("AGENTS.md must declare the approved Codex model and effort for each tier")


if __name__ == "__main__":
    check(Path(__file__).resolve().parents[1])
    print("Codex configuration checks passed.")
