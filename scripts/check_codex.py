"""Validate the Vantage Codex project settings and agent definitions."""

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
    size = (root / "AGENTS.md").stat().st_size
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
        for field in ("description", "developer_instructions"):
            value = role.get(field)
            if not isinstance(value, str) or not value.strip():
                raise SystemExit(f"{name}.toml needs a nonempty {field}")


if __name__ == "__main__":
    check(Path(__file__).resolve().parents[1])
    print("Codex configuration checks passed.")
