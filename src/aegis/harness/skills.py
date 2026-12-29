from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path
import tomllib

@dataclass(frozen=True)
class SkillDefinition:
    skill_id: str
    service: str
    required_tools: tuple[str, ...]
    
def load_skill(
    path: Path,
    *,
    known_tools: Collection[str],
) -> SkillDefinition:
    with path.open("rb") as file:
        data = tomllib.load(file)

    expected_fields = {"id", "service", "required_tools"}
    if data.keys() != expected_fields:
        raise ValueError(f"{path.name}: expected id, service and required_tools")

    skill_id = data["id"]
    service = data["service"]
    tools = data["required_tools"]

    if not isinstance(skill_id, str) or not skill_id.strip():
        raise ValueError(f"{path.name}: id must be a non-empty string")
    if not isinstance(service, str) or not service.strip():
        raise ValueError(f"{path.name}: service must be a non-empty string")
    if (
        not isinstance(tools, list)
        or not tools
        or any(not isinstance(tool, str) or not tool.strip() for tool in tools)
    ):
        raise ValueError(f"{path.name}: required_tools must list tool names")

    if len(set(tools)) != len(tools):
        raise ValueError(f"{path.name}: duplicate required tools")

    unknown_tools = sorted(set(tools).difference(known_tools))
    if unknown_tools:
        raise ValueError(f"{path.name}: unknown tools: {', '.join(unknown_tools)}")

    return SkillDefinition(skill_id, service, tuple(tools))