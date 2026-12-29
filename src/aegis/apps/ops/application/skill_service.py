"""为运维事故验证业务 Skill 及其工具依赖。"""

from pathlib import Path

from aegis.harness.skills import load_skill
from aegis.harness.tools import ToolRegistry

from ..domain import Incident
from .errors import AgentSkillConfigurationError

_SKILL_DIRECTORY = Path(__file__).resolve().parents[1] / "skill_definitions"


def _validate_backlog_skills(
    incident: Incident,
    registry: ToolRegistry,
    *,
    supports_f03: bool,
) -> tuple[str, ...]:
    # F01 and F03 currently apply to inventory-worker incidents.
    if incident.affected_service != "inventory-worker":
        return ()

    skill_directory = _SKILL_DIRECTORY
    known_tools = {tool.name for tool in registry.model_tools()}
    skill_ids = ("f01", "f03") if supports_f03 else ("f01",)

    for skill_id in skill_ids:
        try:
            skill = load_skill(
                skill_directory / f"{skill_id}.toml",
                known_tools=known_tools,
            )
            if skill.skill_id != skill_id:
                raise ValueError(f"Expected skill id {skill_id}, got {skill.skill_id}")
            if skill.service != incident.affected_service:
                raise ValueError(
                    f"Skill {skill_id} does not apply to {incident.affected_service}"
                )
        except (OSError, ValueError) as exc:
            raise AgentSkillConfigurationError(
                f"Unable to use backlog skill {skill_id}"
            ) from exc
            
    return skill_ids


def _validate_order_skill(
    incident: Incident,
    registry: ToolRegistry,
) -> tuple[str, ...]:
    """校验 F02 Skill 与订单事故及工具能力是否匹配。"""

    if incident.affected_service != "order-api":
        raise AgentSkillConfigurationError(
            "F02 skill only supports order-api incidents"
        )

    skill_path = (
        _SKILL_DIRECTORY
        / "f02.toml"
    )

    known_tools = {
        tool.name
        for tool in registry.model_tools()
    }

    try:
        skill = load_skill(
            skill_path,
            known_tools=known_tools,
        )

        if skill.skill_id != "f02":
            raise ValueError(
                f"Expected skill id f02, got {skill.skill_id}"
            )

        if skill.service != incident.affected_service:
            raise ValueError(
                "F02 skill service does not match incident"
            )

    except (OSError, ValueError) as exc:
        raise AgentSkillConfigurationError(
            "Unable to use order skill f02"
        ) from exc

    return (skill.skill_id,)


def _validate_order_config_skill(
    incident: Incident,
    registry: ToolRegistry,
) -> tuple[str, ...]:
    """校验 F04 Skill 和本次调查的工具权限。"""

    if incident.affected_service != "order-api":
        raise AgentSkillConfigurationError(
            "F04 skill only supports order-api incidents"
        )

    expected_tools = {
        "read_order_config_history",
        "read_order_config_metrics",
        "read_connection_pool",
        "analyze_service_logs",
    }

    known_tools = {
        tool.name
        for tool in registry.model_tools()
    }

    try:
        skill = load_skill(
            _SKILL_DIRECTORY / "f04.toml",
            known_tools=known_tools,
        )

        if skill.skill_id != "f04":
            raise ValueError(
                "Unexpected F04 skill ID"
            )

        if skill.service != incident.affected_service:
            raise ValueError(
                "F04 skill service does not match incident"
            )

        if set(skill.required_tools) != expected_tools:
            raise ValueError(
                "Unexpected F04 required tools"
            )

        if known_tools != expected_tools:
            raise ValueError(
                "Unexpected F04 tool permissions"
            )

    except (OSError, ValueError) as exc:
        raise AgentSkillConfigurationError(
            "Unable to use order configuration skill f04"
        ) from exc

    return (skill.skill_id,)