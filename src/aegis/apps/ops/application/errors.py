"""应用层业务异常，由 API 转换为对外错误响应。"""


class IncidentNotFoundError(Exception):
    """指定编号的事故不存在。"""


class AgentCheckpointNotFoundError(Exception):
    """该事故和运行编号没有可续跑的检查点。"""


class AgentMetricsUnavailableError(Exception):
    """无法打开诊断所需的 MCP 指标会话。"""


class AgentSkillConfigurationError(Exception):
    """当 Skill 配置无效，或与 Agent 当前注册的工具不匹配时抛出。"""


class RecoveryNotNeededError(Exception):
    """当前诊断未命中恢复条件。"""


class RecoveryPlanNotFoundError(Exception):
    """指定的恢复计划不存在。"""


class RecoveryPlanNotPendingError(Exception):
    """该计划当前不处于待审批状态。"""


class RecoveryPlanNotExecutableError(Exception):
    """当前计划的状态、动作或目标不允许执行。"""


class RecoveryExecutionUnknownError(Exception):
    """Worker 的恢复结果暂时无法确认。"""


class RecoveryPlanNotVerifiableError(Exception):
    """计划尚未执行完成，暂时无法验证。"""
    

class InvestigationNotFoundError(Exception):
    """指定事故下不存在该调查记录。"""