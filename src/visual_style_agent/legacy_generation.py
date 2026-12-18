"""旧出图流程（LangGraph 的 set_* / generate 节点）的停用开关。

新任务只走流水线出图：验收 Worker 的效果验收出图和流水线工作台出图（pipeline_generation）。
旧入口默认拒绝新开出图；历史结果照常查看和下载。旧节点计划以后删除，删除前存量测试在
VSA_LEGACY_GENERATION=1 下继续运行，确需临时恢复时也用这个开关。
"""
import os

from .domain import AgentError

ENV = 'VSA_LEGACY_GENERATION'
MESSAGE = '旧出图流程已停用，新任务请走流水线出图；历史结果仍可查看和下载。'


class LegacyGenerationDisabled(AgentError):
    pass


def enabled():
    return os.environ.get(ENV) == '1'


def refuse():
    if not enabled():
        raise LegacyGenerationDisabled(MESSAGE)
