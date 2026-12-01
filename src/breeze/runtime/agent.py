"""Agent Loop 实现。

ReAct 风格的代码仓库 Agent，使用 LLM 的 function calling 能力多步调用工具。
"""

import contextlib
import copy
import json
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from breeze.config import PERMISSION_MODES, settings
from breeze.llm import LLMClient, LLMResponse
from breeze.runtime.capabilities import Capabilities, detect
from breeze.runtime.context import ContextManager
from breeze.runtime.instructions import load_project_instructions, render_project_instructions
from breeze.runtime.snapshots import SnapshotStore
from breeze.runtime.state import SessionState, TurnLedger
from breeze.runtime.trace import RunTrace
from breeze.tools import registry, shell
from breeze.tools.registry import ToolArgumentError

_EDIT_TOOLS = frozenset({"apply_patch", "create_file", "delete_path", "git_restore"})
_WRITE_TOOLS = frozenset({"apply_patch", "create_file", "delete_path"})

# 一次成功读取的覆盖信息：路径、文件版本、起始行、结束行、结果是否完整、
# 请求的 max_bytes。行号为 None 表示未指定；完整读取以 1..∞ 参与覆盖判断。
_ReadMeta = tuple[str, int, int | None, int | None, bool, int]
# 同一路径的读取在副本仍可见时连续被抑制到第 3 次，说明模型没有在使用上下文，
# 继续循环只会空耗步数；直接结束本回合并报告未完成。
_MAX_DUPLICATE_READ_SUPPRESSIONS = 3
# 单个用户回合内允许的提问次数：足以澄清需求，又不至于把任务拖成采访。
_MAX_ASK_USER_QUESTIONS = 5
AskUserCallback = Callable[[list[tuple[str, list[str] | None]]], list[str]]
# 只读侧任务的全部工具：只读取/检索，不执行命令、不写文件。
_READ_ONLY_TOOLS = frozenset({"list_files", "read_file", "grep"})

# 真实试跑中出现过：模型只读文件就断言"已修复"，并粘贴从未写入的代码。
# 这里只匹配第一人称的完成声明，避免误伤对既有改动的解释。
_EDIT_CLAIM_RE = re.compile(
    r"我[^。\n]{0,30}?(?:已经?|完成了?|做好了?)[^。\n]{0,20}?"
    r"(?:修改|修复|实现|添加|创建|新增|删除|更新|调整|对齐|替换|写入)"
    r"|我[^。\n]{0,10}?(?:修改|修复|实现|添加|创建|新增|删除|更新|调整|对齐|替换)了"
    r"|\bI\s+(?:have\s+)?(?:fixed|implemented|added|created|updated|modified|changed|refactored)\b",
    re.IGNORECASE,
)

# 匹配窗口里出现这些词时，说明是计划、未来动作或如实报告未完成，
# 不能当成“已完成编辑”的声明。
_EDIT_CLAIM_FALSE_MARKERS = (
    "未",
    "没有",
    "无法",
    "不能",
    "尚未",
    "将",
    "会",
    "计划",
    "打算",
    "下一步",
    "后续",
)

_EDIT_CLAIM_NUDGE = (
    "你的回答声称已经完成代码修改，但本轮没有任何成功的 apply_patch / "
    "create_file / git_restore 调用。请现在实际执行编辑；如果确认不需要修改，"
    "明确说明“本轮未修改”及原因。不要把未写入文件的代码当作已完成。"
)

_EMPTY_ANSWER_NUDGE = (
    "你刚才的回复没有内容。请用简洁的中文直接给出最终答案：准确说明已经完成和尚未完成的部分，不要再调用工具。"
)

# 真实试跑中出现过：模型没有调用工具，而是用“Let me / 我将先”这类计划作最终回答。
# 只匹配句首的第一人称意图或明确的步骤引导，避免把最终报告里的
# “建议下一步：……”误判成计划。
_PLAN_ANSWER_RE = re.compile(
    r"(?:^|\n)\s*(?:let me\b(?!\s+know)|i'll\b|i\s+will\b|i'm\s+going\s+to\b|"
    r"i\s+am\s+going\s+to\b)\s*(?:add|create|fix|update|implement|modify|edit|write|run|read|check|"
    r"apply|patch|change|refactor|remove|delete|test|now\b)"
    r"|(?:^|\n)\s*(?:让我|我将|我会|我准备|我打算|我先)(?:先|来|直接|再|现在)?"
    r"(?:添加|创建|修复|修改|更新|实现|运行|读取|检查|写|改|补|重跑|查看|调整)"
    r"|(?:^|\n)\s*(?:首先|接下来|下一步)[，,:：]?\s*(?:我)?(?:将|会|要|先)?"
    r"(?:添加|创建|修复|修改|更新|实现|运行|读取|检查|写|改|补|重跑|查看|调整)"
    r"|(?:^|\n)\s*(?:继续|接下来继续|现在继续|下一步继续)\s*"
    r"(?:执行|实现|完成|处理|修改|追加|添加|补)"
    r"|(?:^|\n)\s*(?:给|为)\s*[^\n。；]{1,40}?(?:追加|实现|补上|补一个|添加)(?!了)"
    r"|(?:^|\n)\s*(?:这是|以下是)(?:最后|剩余|接下来)"
    r"|(?:^|\n)\s*(?:let me continue|continuing now|next,?\s*i(?:'ll| will))",
    re.IGNORECASE,
)
_PLAN_ANSWER_NUDGE = (
    "你的最终回答给出的是接下来要执行的计划（例如“Let me ...”“我将先...”），"
    "但本轮没有继续调用工具，计划并未执行。请现在真正执行计划中的工具调用；"
    "如果任务已经完成或无法继续，请直接给出结果和原因，不要以计划结尾。"
)

_VERIFICATION_CLAIM_RE = re.compile(
    r"(全绿|全部通过|测试通过|all checks passed|\b\d+\s+passed\b)",
    re.IGNORECASE,
)
_VERIFICATION_FAILURE_RE = re.compile(r"(未通过|失败|\bfailed\b|\berror\b)", re.IGNORECASE)
_VERIFICATION_COMMAND_RE = re.compile(r"\b(pytest|ruff)\b", re.IGNORECASE)

_VERIFICATION_FAILED_NUDGE = "验证未通过：{summary}。请先修复失败项并重新运行测试/检查；最终回答必须如实报告验证结果。"
_VERIFICATION_CLAIM_NUDGE = (
    "你的回答声称测试或检查已通过，但本回合最后一次验证未通过：{summary}。"
    "请如实报告失败项；如果还能继续，先修复并重新验证，不要声称任务已完成。"
)


def _claims_verification_success(text: str) -> bool:
    """判断最终回答是否声称测试/lint 已通过。

    先排除“失败/未通过/failed”字样，避免把“6 failed, 23 passed”当成通过。
    """
    if not text or _VERIFICATION_FAILURE_RE.search(text):
        return False
    return bool(_VERIFICATION_CLAIM_RE.search(text))


def _is_verification_call(name: str, arguments_json: str) -> bool:
    """判断这次工具调用是否在验证测试或 lint。"""
    if name == "run_tests":
        return True
    if name != "run_shell":
        return False
    try:
        args = json.loads(arguments_json or "{}")
    except (TypeError, json.JSONDecodeError):
        return False
    command = args.get("command")
    return isinstance(command, str) and bool(_VERIFICATION_COMMAND_RE.search(command))


_FAILURE_PREFIXES = ("Error", "Tool execution failed", "Failed")

# apply_patch / create_file 都是原子写入或先校验后写入，失败时目标文件
# 一定没变。明确告诉模型这一点，避免它为了确认而重读文件。
_NO_CHANGES_NOTE = " No changes were written to the target path."


def _is_failure_result(result: str) -> bool:
    """工具以文本返回失败（而不是抛异常）时，统一按这些前缀识别。"""
    return result.startswith(_FAILURE_PREFIXES)


def _verification_ran(result: str) -> bool:
    """判断验证命令是否真的执行并产出了结果。

    参数/权限被拒绝时工具返回 ``Error: ...`` / ``Tool execution failed: ...``，
    这不是测试结论；把它当成“验证失败”会让模型去修一个并不存在的失败。
    """
    return bool(result) and not _is_failure_result(result)


def _verification_status(name: str, result: str) -> tuple[bool, str]:
    """解析验证调用的真实结果，返回 (是否通过, 摘要)。

    Args:
        name: 工具名。
        result: 工具返回的原始文本（不是压缩后的指针）。
    """
    first = result.splitlines()[0].strip() if result else ""
    ok = not _is_failure_result(result)

    if name == "run_tests":
        ok = ok and first.replace(" ", "").startswith("exit_code=0")
        summary = next(
            (line.strip() for line in result.splitlines() if line.strip().startswith("summary:")),
            first,
        )
        return ok, summary or "no summary"

    match = re.match(r"exit_code:\s*(-?\d+)", first)
    ok = ok and bool(match) and match.group(1) == "0"
    lines = result.splitlines()
    stderr_at = next((i for i, line in enumerate(lines) if line.strip() == "--- stderr ---"), None)
    stderr_first = ""
    if stderr_at is not None:
        stderr_first = next((line.strip() for line in lines[stderr_at + 1 :] if line.strip()), "")
    summary = first
    if stderr_first:
        summary = f"{first} | {stderr_first[:160]}"
    return ok, summary or "no output"


def _claims_completed_edit(text: str) -> bool:
    """判断最终回答是否声称本轮完成了代码修改。

    带“将/会/尚未/无法”等标记的句子是计划或如实报告，不算完成声明；
    否则“我将按上述方式完成实现”会被误判成“已经实现”。

    Args:
        text: 模型给出的最终回答。

    Returns:
        若包含第一人称的完成声明则返回 True。
    """
    for match in _EDIT_CLAIM_RE.finditer(text):
        window = text[max(0, match.start() - 6) : match.end()]
        if any(marker in window for marker in _EDIT_CLAIM_FALSE_MARKERS):
            continue
        return True
    return False


def _is_plan_answer(text: str) -> bool:
    """判断最终回答是否只是“接下来要做什么”的计划。

    只在句首匹配第一人称意图或明确的步骤引导；最终报告末尾的
    “建议下一步：……”不会命中。调用方只在没有工具调用时使用。
    """
    return bool(text) and bool(_PLAN_ANSWER_RE.search(text))


def _parsed_arguments(arguments_json: str) -> dict[str, Any] | None:
    """解析工具参数；空参数返回空 dict，非法 JSON 返回 None。"""
    try:
        parsed = json.loads(arguments_json) if arguments_json else {}
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _environment_note(capabilities: Capabilities, read_only: bool = False) -> str:
    """生成运行环境说明：仓库根、外部命令与项目类型。

    模型常在缺少外部命令时反复试错（例如机器没装 ripgrep 却用 run_shell 调
    rg，再改用被白名单拒绝的 find）。提前告诉它哪些命令可用，可以省掉这些步数。
    只读任务不提外部命令，避免暗示可以用 run_shell。

    Args:
        capabilities: 启动时探测到的环境能力。
        read_only: 是否为只读侧任务。

    Returns:
        多行说明文本，且不含可变的时间戳等内容。
    """
    command_fields = (("git", capabilities.git), ("rg", capabilities.rg), ("node", capabilities.node))
    available = [name for name, ok in command_fields if ok]
    missing = [name for name, ok in command_fields if not ok]
    lines = [f"仓库根目录：{settings.repo_root}"]
    if settings.tools_read_roots:
        roots = "、".join(str(path) for path in settings.tools_read_roots)
        lines.append(f"只读参考目录：{roots}（可读，不可写）")
    if read_only:
        lines.append("当前是只读侧任务：只能使用 list_files / read_file / grep。")
        return "运行环境：\n" + "\n".join(f"- {line}" for line in lines)
    if missing:
        lines.append(
            f"外部命令可用：{'、'.join(available) if available else '无'}；"
            f"缺失：{'、'.join(missing)}。缺失的命令不要用 run_shell 尝试："
            "代码搜索用 grep 工具（纯 Python 回退），浏览文件用 list_files。"
        )
    else:
        lines.append(f"外部命令可用：{'、'.join(available)}。")
    if not capabilities.git_tools:
        lines.append("当前目录不是 git 工作区：git_restore 不可用，不要尝试调用。")
    if not capabilities.python_project:
        lines.append("未检测到 Python 项目：run_tests 不可用；测试请用 run_shell（如 node --test）。")
    return "运行环境：\n" + "\n".join(f"- {line}" for line in lines)


_GIT_DIFF_RULE = "3. 需要确认整体改动时用 run_shell 执行 git diff，例如多次修改后或回滚前。单次修改可直接继续。"
_GIT_DIFF_FALLBACK = "3. 需要确认整体改动时重新读取相关文件；当前目录不是 git 工作区，不要执行 git diff。"
_GIT_RESTORE_RULE = "5. 如果修改有误，用 git_restore 回滚单个文件后重试。"
_GIT_RESTORE_FALLBACK = (
    "5. 如果修改有误，重新读取文件后用 apply_patch 修正；当前目录不是 git 工作区，git_restore 不可用。"
)


def _adapt_git_rules(prompt: str, capabilities: Capabilities) -> str:
    """非 git 工作区时，把提示词里的 git 工具规则替换为替代方案。"""
    if capabilities.git_tools:
        return prompt
    return prompt.replace(_GIT_DIFF_RULE, _GIT_DIFF_FALLBACK).replace(_GIT_RESTORE_RULE, _GIT_RESTORE_FALLBACK)


_SHELL_RULE_STRICT = "12. run_shell 的可执行文件仅限 git / node / python / python3 / rg / where。"
_SHELL_RULE_CONFIRM = (
    "12. run_shell 默认只允许 git / node / python / python3 / rg / where；"
    "其他命令会先询问用户是否执行，用户拒绝后不要反复尝试。"
)
_SHELL_RULE_OPEN = "12. run_shell 当前为 open 模式，可执行任意命令；命令仍以 shell=False 直接执行，一次只跑一条命令。"


def _adapt_shell_rule(prompt: str, permission_mode: str) -> str:
    """按权限模式改写 run_shell 规则，避免 open/confirm 下模型自我封锁。"""
    if permission_mode == "confirm":
        return prompt.replace(_SHELL_RULE_STRICT, _SHELL_RULE_CONFIRM)
    if permission_mode == "open":
        return prompt.replace(_SHELL_RULE_STRICT, _SHELL_RULE_OPEN)
    return prompt


def _enabled_tool_names(
    capabilities: Capabilities,
    interactive: bool = False,
    read_only: bool = False,
) -> frozenset[str]:
    """按环境能力裁剪工具集；非交互会话不下发 ask_user，只读模式仅保留读工具。"""
    if read_only:
        return frozenset(registry.TOOLS) & _READ_ONLY_TOOLS
    names = set(registry.TOOLS)
    if not capabilities.git_tools:
        names.discard("git_restore")
    if not capabilities.python_project:
        names.discard("run_tests")
    if not interactive:
        names.discard("ask_user")
    return frozenset(names)


def _shell_limits(arguments: dict[str, Any]) -> dict[str, Any]:
    """提取 run_shell 的可选执行限制，避免把 None 传给执行函数。"""
    limits: dict[str, Any] = {}
    for key in ("timeout", "max_bytes"):
        value = arguments.get(key)
        if value is not None:
            limits[key] = value
    return limits


def _read_max_bytes(arguments: dict[str, Any]) -> int:
    """返回 read_file 请求的字节预算；缺省或非法时使用默认预算。"""
    value = arguments.get("max_bytes")
    if value is None:
        return settings.context_tool_result_max_bytes
    try:
        return max(1, int(value))
    except (TypeError, ValueError):
        return settings.context_tool_result_max_bytes


_EDIT_LIMIT_RULE = "8. 单次任务中的 apply_patch 调用次数有限（默认 5 次）。\n   超过后会被拒绝，此时应报告失败或回滚。"

_TEST_RULE_PY = (
    "4. 如果需要运行测试：Python 项目优先使用 run_tests（需要特殊 pytest 参数时\n"
    "   改用 run_shell 的 'python -m pytest'）；JS 项目用 run_shell 的 'node --test'。\n"
    "   不要用 npm / npx / yarn 等包管理器。"
)
_TEST_RULE_NO_PY = (
    "4. 当前未检测到 Python 项目，run_tests 不可用。JS 项目用 run_shell 的 'node --test'；\n"
    "   其他项目使用项目自带的测试命令。不要用 npm / npx / yarn 等包管理器。"
)
_TEST_RULE_9_PY = (
    "9. 修复类任务在最后一次编辑后，必须重新运行此前失败的测试确认通过。\n"
    "   全量测试用 run_tests（省略 pattern），超时不等于通过；特殊 pytest 参数\n"
    "   改用 run_shell 的 python -m pytest。任务要求全量测试通过时，最后一条\n"
    "   测试命令必须退出码为 0；仍有失败就继续修复，或在答案中明确报告\n"
    '   "未完成及原因"，不得以"与本次任务无关"为由跳过。'
)
_TEST_RULE_9_NO_PY = (
    "9. 修复类任务在最后一次编辑后，必须重新运行此前失败的测试确认通过。\n"
    "   全量测试使用项目自带的测试命令（JS 项目用 node --test）；超时不等于通过。\n"
    "   任务要求全量测试通过时，最后一条测试命令必须退出码为 0；仍有失败就继续\n"
    '   修复，或在答案中明确报告 "未完成及原因"，不得以"与本次任务无关"为由跳过。'
)


def _adapt_test_rules(prompt: str, capabilities: Capabilities) -> str:
    """非 Python 项目时，改写依赖 run_tests 的规则。"""
    if capabilities.python_project:
        return prompt
    return prompt.replace(_TEST_RULE_PY, _TEST_RULE_NO_PY).replace(_TEST_RULE_9_PY, _TEST_RULE_9_NO_PY)


def _edit_limit_rule(limit: int) -> str:
    """生成当前 max_edit_failures 对应的提示文本。"""
    return (
        f"8. 每次用户回合允许连续写操作失败 {limit} 次"
        "（apply_patch / create_file / delete_path）；成功一次后计数清零。"
        "达到上限后这些工具会被拒绝，应停止编辑并准确报告已完成和未完成的部分。"
    )


def _ask_user_rule() -> str:
    """生成 ask_user 的可用性说明；仅在交互式会话追加。"""
    return (
        "17. 需要用户做项目决策或价值判断时（范围取舍、行为/兼容性选择、"
        "验收标准等），用 ask_user 一次性提出 1-5 个相互独立的问题，让用户"
        "在同一轮一并回答；每个问题可带最多 4 个候选方案。"
        "能从仓库或工具确认的事实、可自行按最佳实践决定的实现细节不要问，"
        "也不要用它请求执行许可或确认计划。"
        f"本回合合计最多问 {_MAX_ASK_USER_QUESTIONS} 个。用户未回答的问题按最合理"
        "假设继续，并在最终答案中说明假设。"
    )


_READ_ONLY_RULE = """只读侧任务规则：
1. 你只能使用 list_files / read_file / grep 读取与检索仓库，不能修改文件。
2. 不要尝试 apply_patch / create_file / delete_path / run_shell / run_tests，这些工具不可用。
3. 回答必须自包含，引用文件路径与行号；结论不会进入主对话上下文。
4. 用户要求修改时，说明当前是只读侧任务，建议回到主对话执行。"""


def default_system_prompt(
    capabilities: Capabilities | None = None,
    permission_mode: str | None = None,
    max_edit_failures: int | None = None,
    include_instructions: bool = True,
    interactive: bool = False,
    read_only: bool = False,
) -> str:
    """默认系统提示，附带当前运行环境说明与仓库级 AGENTS.md 指引。

    Args:
        capabilities: 环境能力；None 时探测 settings.repo_root。
        permission_mode: run_shell 权限模式；None 时使用配置值。
        max_edit_failures: 连续编辑失败上限；None 时使用配置值。
        include_instructions: 是否把 AGENTS.md 拼进返回值。Agent 使用独立
            system 消息注入指引，因此传 False；直接调用本函数的场景保持
            原有行为。
        interactive: 是否有可交互用户；为 True 时追加 ask_user 使用规则。
        read_only: 是否为只读侧任务；为 True 时去掉编辑章节，只保留读取/检索规则。
    """
    caps = capabilities if capabilities is not None else detect(settings.repo_root)
    mode = (permission_mode or settings.shell_permission).lower()
    limit = settings.agent_max_edit_failures if max_edit_failures is None else max_edit_failures
    if read_only:
        base = DEFAULT_SYSTEM_PROMPT.split("\n编辑代码时：", 1)[0].rstrip()
        base = base.replace(
            "你可以使用工具查看文件、搜索代码、运行命令、修改代码。",
            "你可以使用工具查看文件、搜索代码；本任务只读，不能运行命令或修改文件。",
        )
        prompt = f"{base}\n\n{_READ_ONLY_RULE}\n"
    else:
        prompt = _adapt_shell_rule(_adapt_git_rules(DEFAULT_SYSTEM_PROMPT, caps), mode)
        prompt = _adapt_test_rules(prompt, caps)
        prompt = prompt.replace(_EDIT_LIMIT_RULE, _edit_limit_rule(limit))
        if interactive:
            prompt = f"{prompt}\n{_ask_user_rule()}\n"
    parts = [prompt, _environment_note(caps, read_only=read_only)]
    if include_instructions:
        instructions, _ = load_project_instructions()
        if instructions:
            parts.append(render_project_instructions(instructions))
    return "\n\n".join(parts)


DEFAULT_SYSTEM_PROMPT = """你是 Breeze，一个代码仓库 Agent。
你可以使用工具查看文件、搜索代码、运行命令、修改代码。

工作规则：
1. 回答必须基于工具观察，不要编造文件内容。
2. 定位代码遵循固定流程：先 grep 搜索符号名（如 "def <符号名>"、常量名、字符串），
   得到 文件:行号 后用 read_file 的 start_line/end_line 精确读取目标范围。
   任务已给出符号名时，禁止通读整个大文件，也禁止反复小范围试探。
   read_file 结果会显示文件总行数；总行数不超过约 400 行时，改为省略行号
   直接整文件读取，不要再用 grep + 分段读取反复试探。
3. 互不依赖的工具调用应在同一轮一次性发起（例如同时 grep 定位多个符号、
   并行读取多个已定位的文件）；只有后一个调用需要前一个调用的结果时才分轮。
4. 调用工具前先判断是否已有足够信息；只需读取一个文件就能回答时，不要扩大范围；
   一旦能回答就停止调用工具并给出答案。
5. 遇到工具错误时，简要说明原因，不要反复重试同一工具。
6. 最终答案应简洁、直接，引用关键文件路径和函数名。

编辑代码时：
1. 修改前用 read_file 确认目标位置和上下文。
2. 修改已存在的文件用 apply_patch，old 必须逐字来自最近一次 read_file 的输出
   并唯一匹配文件中的原文；目标区域已不在上下文或不确定时先重新读取，
   禁止凭记忆编写 old。创建新文件用 create_file。
3. 需要确认整体改动时用 run_shell 执行 git diff，例如多次修改后或回滚前。单次修改可直接继续。
4. 如果需要运行测试：Python 项目优先使用 run_tests（需要特殊 pytest 参数时
   改用 run_shell 的 'python -m pytest'）；JS 项目用 run_shell 的 'node --test'。
   不要用 npm / npx / yarn 等包管理器。
5. 如果修改有误，用 git_restore 回滚单个文件后重试。
6. 不要修改 .git 与 .env*；其他受保护路径会在工具层拒绝。删除文件或目录用 delete_path，
   不要用 run_shell 的 rm / del；非空目录必须传 recursive=true。
7. 不要删除或弱化测试来让测试通过；新增或更新测试覆盖新行为是允许的。
8. 单次任务中的 apply_patch 调用次数有限（默认 5 次）。
   超过后会被拒绝，此时应报告失败或回滚。
9. 修复类任务在最后一次编辑后，必须重新运行此前失败的测试确认通过。
   全量测试用 run_tests（省略 pattern），超时不等于通过；特殊 pytest 参数
   改用 run_shell 的 python -m pytest。任务要求全量测试通过时，最后一条
   测试命令必须退出码为 0；仍有失败就继续修复，或在答案中明确报告
   "未完成及原因"，不得以"与本次任务无关"为由跳过。
10. 任务包含互斥的条件分支时，先判断命中哪个分支，只执行该分支的工作。
11. 要求修改代码的任务，必须在本次任务内用 apply_patch 或 create_file 实际完成
   全部编辑并运行验证，不得以方案、计划或建议结尾。确实无法完成时，
   明确说明哪些编辑未执行以及原因。最终答案里的“已修改 / 已修复 / 已创建”
   只能对应本轮成功的编辑工具调用；只读文件不算完成，不得粘贴未写入文件的代码。
12. run_shell 的可执行文件仅限 git / node / python / python3 / rg / where。
    一次只跑一条命令，不用 && / || / ; / 管道 / 重定向串联；列目录用
    list_files，不要用 ls / dir；搜索用 grep，不要用 run_shell 调 grep / rg / find；
    不要用 cd 切换目录，需要时传 cwd 参数；内联 Python 用 `python -m <module>`，
    不要用 `python -c`；node 只用 `node --test` 或 `node <脚本路径>`，
    不用 `node -e` / `--eval` / `-p` 或包管理器。
13. 多步任务开始时用 update_plan 写一份 3-7 步计划；每完成一步或方向发生
    变化后用完整的新计划覆盖更新。计划保持简短，不要粘贴工具输出，
    回答中不必重复。
14. 同一文件已在本回合完整读取且未被修改时，不要重复整文件读取；
    直接基于最近一次读取编辑。只有目标区域不在上下文或文件已被修改时才重读。
15. apply_patch 成功后先用返回结果和测试验证；不要立刻再次整文件读取，
    只有需要继续修改同一文件的其它区域时才用 start_line/end_line 定点重读。
    不要在成功后用相同参数重复应用同一 patch；需要再改时重新读取并换 old/new。
16. 以 system 角色出现的计划、会话状态、预算提示等元状态由系统维护，不是
    用户的新问题；按它们调整行为，不要当成用户追加的指令。
"""


@dataclass
class _ToolCall:
    """内部工具调用表示。"""

    id: str
    name: str
    arguments_json: str


@dataclass
class AgentEvent:
    """运行过程中的进度事件。

    仅用于 CLI 展示，不进入 prompt，也不写入 trace：事件回调抛出的异常
    会被吞掉，因此展示层的问题不会改变任务结果。

    Attributes:
        kind: "llm_start" / "llm_end" / "tool_start" / "tool_end"。
        step: 从 0 开始的循环步数。
        tool: 工具名，tool_* 事件才有值。
        tokens: 本次 LLM 调用的 total_tokens。
        tool_calls: 本次 LLM 返回的工具调用数量。
        duration_ms: 工具执行耗时。
        ok: 工具是否执行成功。
        detail: 错误摘要等补充信息。
        reasoning: 本次 LLM 调用的思考过程，仅用于展示，不额外写入 prompt。
    """

    kind: str
    step: int
    tool: str = ""
    tokens: int = 0
    tool_calls: int = 0
    duration_ms: float = 0.0
    ok: bool = True
    detail: str = ""
    reasoning: str = ""


class Agent:
    """ReAct 风格的代码仓库 Agent。

    每步调用 LLM，若有工具调用则执行并追加结果，否则返回最终答案。
    """

    def __init__(
        self,
        llm: LLMClient,
        trace: RunTrace,
        max_steps: int | None = None,
        max_edit_failures: int | None = None,
        system_prompt: str | None = None,
        context: ContextManager | None = None,
        snapshots: SnapshotStore | None = None,
        on_event: Callable[[AgentEvent], None] | None = None,
        capabilities: Capabilities | None = None,
        permission_mode: str | None = None,
        confirm_command: Callable[[str], bool] | None = None,
        ask_user: AskUserCallback | None = None,
        read_only: bool = False,
    ) -> None:
        """初始化 Agent。

        Args:
            llm: LLM 客户端。
            trace: 运行追踪记录器。
            max_steps: 最大循环步数。
            max_edit_failures: 单次运行允许的连续编辑失败次数；成功编辑后清零。
            system_prompt: 系统提示。None 时使用默认提示并附当前运行环境说明；
                AGENTS.md 作为独立 system 消息注入，不拼进主提示。传值时
                完全使用自定义提示，也不注入 AGENTS.md。
            context: 上下文管理器。
            snapshots: 跨回合工作集快照；None 时使用默认配置。
            on_event: 进度回调，仅用于展示；不影响 prompt 与 trace。
            capabilities: 环境能力；None 时探测 settings.repo_root。
            permission_mode: run_shell 权限模式（strict / confirm / open）。
            confirm_command: confirm 模式下询问用户是否允许命令的回调。
            ask_user: 读取用户澄清回答的回调；接收问题列表并返回等长的答案列表，
                None 表示非交互会话，不下发 ask_user 工具。
            read_only: 只读侧任务模式；只下发 list_files/read_file/grep，
                忽略 ask_user 回调。
        """
        self.llm = llm
        self.trace = trace
        self.on_event = on_event
        self.read_only = read_only
        self._custom_capabilities = capabilities is not None
        self.capabilities = capabilities if capabilities is not None else detect(settings.repo_root)
        self.ask_user = None if read_only else ask_user
        self._clarifications: list[tuple[str, str]] = []
        self._questions_this_turn = 0
        self.tool_names = _enabled_tool_names(
            self.capabilities,
            interactive=self.ask_user is not None,
            read_only=read_only,
        )
        mode = (permission_mode or settings.shell_permission).lower()
        if mode not in PERMISSION_MODES:
            raise ValueError(f"Invalid permission mode: {mode}. Choose from {', '.join(PERMISSION_MODES)}.")
        self.permission_mode = mode
        self.confirm_command = confirm_command
        self.max_steps = max_steps if max_steps is not None else settings.agent_max_steps
        self.max_edit_failures = (
            max_edit_failures if max_edit_failures is not None else settings.agent_max_edit_failures
        )
        self._custom_system_prompt = system_prompt
        self.system_prompt = (
            system_prompt
            if system_prompt is not None
            else default_system_prompt(
                self.capabilities,
                self.permission_mode,
                max_edit_failures=self.max_edit_failures,
                include_instructions=False,
                interactive=self.ask_user is not None,
                read_only=read_only,
            )
        )
        self.project_instructions = self._load_project_instructions()
        self.context = context or ContextManager()
        self.snapshots = snapshots or SnapshotStore()
        self.state = SessionState()
        self.ledger = TurnLedger()
        self.messages: list[dict[str, Any]] = []

    def run(self, question: str) -> str:
        """执行一个用户回合，返回最终答案。

        可在同一 Agent 上重复调用以支持多回合会话：历史回合的完整
        消息日志保留在 self.messages 供调试，但只有问答结论经
        TurnLedger 归档注入下一回合，工具过程不进入下一轮窗口。

        Args:
            question: 用户问题。

        Returns:
            最终答案字符串。达到最大步数或出错时返回提示文本。
        """
        self._refresh_capabilities()
        self._refresh_default_prompt()
        if not self.messages:
            self.messages = [{"role": "system", "content": self.system_prompt}]
        else:
            self.messages[0] = {"role": "system", "content": self.system_prompt}
        self.messages.append({"role": "user", "content": question})
        turn_start = len(self.messages) - 1
        self.state.start_turn()
        self._clarifications = []
        self._questions_this_turn = 0

        edits_this_turn = 0
        edit_failures = 0
        edit_claim_nudged = False
        plan_answer_nudged = False
        last_verification: tuple[bool, str] | None = None
        verification_fix_nudged = False
        verification_claim_nudged = False
        last_final_answer: str | None = None
        edited_paths: list[str] = []
        # read_file 去重：key = (规范化参数, 文件版本)，值为本回合执行次数。
        read_requests: dict[tuple[str, int], int] = {}
        read_versions: dict[str, int] = {}
        # 已实际执行的 read tool_call_id；结合上一份提示词判断旧副本是否仍可见。
        read_call_ids: dict[tuple[str, int], list[str]] = {}
        read_retries: dict[tuple[str, int], int] = {}
        read_meta: dict[str, _ReadMeta] = {}
        read_text: dict[str, str] = {}
        read_suppressions: dict[str, int] = {}
        # 已成功的写操作：key = (工具名, 规范化参数)。同回合重复执行会把同一段
        # 代码插入多次，必须拦截。
        write_success: set[tuple[str, str]] = set()
        last_demoted_reads: frozenset[str] = frozenset()
        last_prompt_tokens = 0
        budget_nudged = False

        for step in range(self.max_steps):
            remaining = self.max_steps - step

            hard_budget = getattr(self.context.config, "hard_budget", 0)
            if (
                not budget_nudged
                and edits_this_turn == 0
                and hard_budget > 0
                and last_prompt_tokens >= hard_budget * 0.75
            ):
                budget_nudged = True
                percent = round(last_prompt_tokens * 100 / hard_budget)
                self.messages.append(
                    {
                        "role": "system",
                        "content": (
                            f"上下文已用到约 {percent}%（{last_prompt_tokens}/{hard_budget} tokens）。"
                            "继续扩大读取会开始压缩已有文件内容，并显著拖慢模型响应。"
                            "现在停止扩展调研：基于已读内容调用 update_plan，随后立即编写测试与"
                            "实现；只读取尚未看过的必要行范围。"
                        ),
                    }
                )
                self.trace.log_guard(
                    step,
                    f"context {percent}% of hard budget without edits; asking to converge",
                )
            if self.max_steps >= 8 and step == self.max_steps // 2 and edits_this_turn == 0:
                self.messages.append(
                    {
                        "role": "system",
                        "content": (
                            "你已经用完一半的步数但还没有执行任何编辑。调研必须收敛："
                            "从现在起，每读完一个待改区域就立即 apply_patch 并运行验证，"
                            "不要再扩大阅读范围。"
                        ),
                    }
                )
            elif remaining == 2:
                self.messages.append(
                    {
                        "role": "system",
                        "content": (
                            "你还有 1 次工具调用机会。如果已有足够信息回答用户问题，"
                            "请立即给出最终答案，不要再调用工具。"
                        ),
                    }
                )
            elif remaining == 1:
                self.messages.append(
                    {
                        "role": "system",
                        "content": ("这是最后一步。请基于已获取的信息直接给出最终答案，不要再调用工具。"),
                    }
                )

            tools = registry.schemas(self.tool_names)
            tool_choice = None if remaining > 1 else "none"
            view = self._llm_view(turn_start)
            turn_has_activity = any(msg.get("role") in ("assistant", "tool") for msg in self.messages[turn_start:])
            include_prior = step == 0 and self._has_prior_turn()
            snapshot_block = self.snapshots.render() if include_prior else None
            llm_messages, prompt_stats = self.context.build_with_stats(
                view,
                state=self.state,
                archive=self._turn_archive(),
                plan=self.state.plan,
                include_state=include_prior,
                snapshots=snapshot_block,
                instructions=self.project_instructions,
                turn_has_activity=turn_has_activity,
            )
            last_demoted_reads = prompt_stats.demoted_read_ids
            last_prompt_tokens = prompt_stats.total_tokens

            self._emit(AgentEvent("llm_start", step))

            try:
                resp, latency_ms = self._call_llm(llm_messages, tools, tool_choice)
            except Exception as exc:
                self.trace.log_error(step, f"LLM call failed: {exc}")
                self._emit(AgentEvent("llm_end", step, ok=False, detail=str(exc)))
                # 断网/超时等不可恢复错误：不把失败答案写成已完成回合，
                # 已有编辑保留，用户可以重新发送同一问题。
                return f"LLM call failed: {exc}"

            tool_calls = _convert_tool_calls(resp.tool_calls)

            self.trace.log_llm(
                step=step,
                model=getattr(self.llm, "model", "unknown"),
                prompt_tokens=resp.prompt_tokens,
                completion_tokens=resp.completion_tokens,
                total_tokens=resp.total_tokens,
                latency_ms=latency_ms,
                content=resp.content,
                tool_calls=[{"name": tc.name, "arguments": tc.arguments_json} for tc in tool_calls],
                cache_hit_tokens=resp.cache_hit_tokens,
                cache_miss_tokens=resp.cache_miss_tokens,
                cost_usd=resp.cost_usd,
                prompt_breakdown=prompt_stats.breakdown(),
                cacheable_prefix_tokens=prompt_stats.cacheable_prefix_tokens,
                messages=llm_messages,
                tools=tools,
                tool_choice=tool_choice,
                temperature=getattr(self.llm, "temperature", settings.llm_temperature),
            )
            self._emit(
                AgentEvent(
                    "llm_end",
                    step,
                    tokens=resp.total_tokens,
                    tool_calls=len(tool_calls),
                    reasoning=resp.reasoning_content or "",
                )
            )

            if remaining == 1 and tool_calls:
                names = ", ".join(tc.name for tc in tool_calls)
                self.trace.log_guard(step, f"tool calls ignored at final step: {names}")
                # 模型在此处常返回“继续执行…/给 X 追加…”这类工具调用前言。
                # 把它当最终答案会掩盖“编辑没有执行”的事实，直接报告未完成。
                return self._finish_turn(
                    question,
                    f"Reached max steps ({self.max_steps}) before executing the final "
                    f"tool call(s): {names}. Task not completed.",
                    turn_start,
                    edited_paths,
                )

            if not tool_calls:
                answer = resp.content or ""
                if not answer.strip():
                    answer = self._recover_empty_answer(step, turn_start)
                if (
                    _is_plan_answer(answer)
                    and not _claims_completed_edit(answer)
                    and not plan_answer_nudged
                    and remaining > 1
                ):
                    plan_answer_nudged = True
                    self.messages.append({"role": "assistant", "content": answer})
                    self.messages.append({"role": "system", "content": _PLAN_ANSWER_NUDGE})
                    self.trace.log_guard(
                        step,
                        "final answer was a plan with no tool call; re-prompting to execute",
                    )
                    continue
                if _claims_completed_edit(answer) and edits_this_turn == 0 and not edit_claim_nudged and remaining > 1:
                    edit_claim_nudged = True
                    self.messages.append({"role": "assistant", "content": answer})
                    self.messages.append({"role": "system", "content": _EDIT_CLAIM_NUDGE})
                    self.trace.log_guard(
                        step,
                        "final answer claimed edits but no edit tool succeeded; re-prompting",
                    )
                    continue
                if (
                    last_verification is not None
                    and not last_verification[0]
                    and _claims_verification_success(answer)
                    and not verification_claim_nudged
                    and remaining > 1
                ):
                    verification_claim_nudged = True
                    self.messages.append({"role": "assistant", "content": answer})
                    self.messages.append(
                        {
                            "role": "system",
                            "content": _VERIFICATION_CLAIM_NUDGE.format(summary=last_verification[1]),
                        }
                    )
                    self.trace.log_guard(
                        step,
                        "final answer claimed verification success but last check failed; re-prompting",
                    )
                    continue
                answer = self._guard_missing_edits(step, answer, edits_this_turn)
                answer = self._guard_failed_verification(step, answer, last_verification)
                last_final_answer = answer
                return self._finish_turn(question, answer, turn_start, edited_paths)

            assistant_message: dict[str, Any] = {
                "role": "assistant",
                "content": resp.content,
                "tool_calls": [
                    {
                        "id": tc.id,
                        "type": "function",
                        "function": {
                            "name": tc.name,
                            "arguments": tc.arguments_json,
                        },
                    }
                    for tc in tool_calls
                ],
            }
            # 推理模型要求把思考过程随工具结果回传，否则多步之后容易跑题。
            if resp.reasoning_content:
                assistant_message["reasoning_content"] = resp.reasoning_content
            self.messages.append(assistant_message)

            for call_index, tc in enumerate(tool_calls):
                if tc.name in _WRITE_TOOLS and edit_failures >= self.max_edit_failures:
                    error_msg = (
                        f"Error: max_edit_failures ({self.max_edit_failures}) reached "
                        f"for this turn after {edit_failures} consecutive failed edits. "
                        f"Stop editing and report the completed and remaining changes "
                        f"accurately; do not claim the task is complete."
                    )
                    self.trace.log_tool(
                        step=step,
                        tool=tc.name,
                        arguments={"raw": tc.arguments_json},
                        result=error_msg,
                        latency_ms=0.0,
                        error=error_msg,
                    )
                    self.messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc.id,
                            "content": error_msg,
                        }
                    )
                    continue

                if tc.name == "read_file" and self._suppress_duplicate_read(
                    tc,
                    read_requests,
                    read_versions,
                    read_call_ids,
                    read_retries,
                    read_meta,
                    read_text,
                    last_demoted_reads,
                    step,
                ):
                    arguments = _parsed_arguments(tc.arguments_json) or {}
                    path = str(arguments.get("path") or "?")
                    suppressed = read_suppressions.get(path, 0) + 1
                    read_suppressions[path] = suppressed
                    if suppressed >= _MAX_DUPLICATE_READ_SUPPRESSIONS:
                        self.trace.log_guard(
                            step,
                            f"read loop stopped: {path} suppressed {suppressed} times",
                        )
                        # 其余 tool_call 必须补上结果，否则下一回合的请求会因
                        # assistant tool_calls 缺少对应 tool 消息而被网关拒绝。
                        for skipped in tool_calls[call_index:]:
                            self.messages.append(
                                {
                                    "role": "tool",
                                    "tool_call_id": skipped.id,
                                    "content": "[skipped] turn stopped after repeated duplicate reads",
                                }
                            )
                        return self._finish_turn(
                            question,
                            f"Stopped: read_file {path} was requested {suppressed} times "
                            "while its content was already visible and unchanged. "
                            "The task is not completed.",
                            turn_start,
                            edited_paths,
                        )
                    continue

                if tc.name in _WRITE_TOOLS and self._suppress_duplicate_write(tc, write_success, step):
                    continue

                result, argument_error = self._execute_and_append(tc, step)
                succeeded = result is not None and not _is_failure_result(result)
                if succeeded:
                    read_suppressions.clear()
                if tc.name == "read_file" and succeeded:
                    arguments = _parsed_arguments(tc.arguments_json) or {}
                    path = arguments.get("path")
                    if isinstance(path, str):
                        key = (
                            json.dumps(
                                arguments,
                                sort_keys=True,
                                ensure_ascii=False,
                                separators=(",", ":"),
                            ),
                            read_versions.get(path, 0),
                        )
                        read_call_ids.setdefault(key, []).append(tc.id)
                        result_text = result or ""
                        read_text[tc.id] = result_text
                        read_meta[tc.id] = (
                            path,
                            read_versions.get(path, 0),
                            arguments.get("start_line"),
                            arguments.get("end_line"),
                            "truncated to " not in result_text and "[line truncated:" not in result_text,
                            _read_max_bytes(arguments),
                        )
                if _is_verification_call(tc.name, tc.arguments_json):
                    if _verification_ran(result or ""):
                        last_verification = _verification_status(tc.name, result or "")
                    else:
                        self.trace.log_guard(
                            step,
                            f"verification command did not run: {tc.name}",
                        )
                if tc.name in _EDIT_TOOLS and succeeded:
                    edits_this_turn += 1
                    arguments = _parsed_arguments(tc.arguments_json) or {}
                    if tc.name in _WRITE_TOOLS:
                        write_success.add(
                            (
                                tc.name,
                                json.dumps(
                                    arguments,
                                    sort_keys=True,
                                    ensure_ascii=False,
                                    separators=(",", ":"),
                                ),
                            )
                        )
                    path = arguments.get("path")
                    if isinstance(path, str):
                        read_versions[path] = read_versions.get(path, 0) + 1
                        self.snapshots.invalidate(path)
                        if path not in edited_paths:
                            edited_paths.append(path)
                if tc.name in _WRITE_TOOLS:
                    if succeeded:
                        edit_failures = 0
                        self._refresh_capabilities_after_write()
                    elif not argument_error:
                        # 参数写错（漏 path、拼错键名）不是文件冲突，模型改对
                        # 参数即可重试；计入上限会让一次手误锁死整个回合。
                        edit_failures += 1

            if (
                last_verification is not None
                and not last_verification[0]
                and not verification_fix_nudged
                and remaining > 1
            ):
                verification_fix_nudged = True
                self.messages.append(
                    {
                        "role": "system",
                        "content": _VERIFICATION_FAILED_NUDGE.format(summary=last_verification[1]),
                    }
                )
                self.trace.log_guard(step, "verification failed; asking to fix before final answer")

        answer = last_final_answer or f"Reached max steps ({self.max_steps}), task not completed."
        return self._finish_turn(question, answer, turn_start, edited_paths)

    def _refresh_capabilities(self) -> bool:
        """重新探测环境能力；变化时同步工具集。"""
        if self._custom_capabilities:
            return False
        caps = detect(settings.repo_root)
        if caps == self.capabilities:
            return False
        self.capabilities = caps
        self.tool_names = _enabled_tool_names(
            caps,
            interactive=self.ask_user is not None,
            read_only=self.read_only,
        )
        return True

    def _refresh_capabilities_after_write(self) -> None:
        """写操作可能创建 Python 项目标记，必要时立即刷新工具集。

        只在当前缺少 Python 项目时探测，避免每次编辑都跑
        ``git rev-parse``。能力变化时同步 system prompt，使下一步的
        LLM 调用就能看到新工具。
        """
        if self.capabilities.python_project:
            return
        if not self._refresh_capabilities():
            return
        if self._custom_system_prompt is not None:
            return
        self._refresh_default_prompt()
        if self.messages:
            self.messages[0] = {"role": "system", "content": self.system_prompt}

    def _refresh_default_prompt(self) -> None:
        """重建默认 system prompt 与独立的 AGENTS.md 块。"""
        if self._custom_system_prompt is not None:
            return
        self.system_prompt = default_system_prompt(
            self.capabilities,
            self.permission_mode,
            max_edit_failures=self.max_edit_failures,
            include_instructions=False,
            interactive=self.ask_user is not None,
            read_only=self.read_only,
        )
        self.project_instructions = self._load_project_instructions()

    def _load_project_instructions(self) -> str:
        """加载并渲染仓库 AGENTS.md；自定义 system prompt 时不注入。"""
        if self._custom_system_prompt is not None:
            return ""
        text, _ = load_project_instructions()
        return render_project_instructions(text) if text else ""

    def inherit_context(self, source: "Agent") -> None:
        """以另一个 Agent 的当前上下文作为分支起点。

        消息、回合归档、会话状态与工作集快照都做深拷贝，分支后续的读写不会
        回流到源 Agent。system prompt 不复制：分支保持自己的（例如只读）提示。

        Args:
            source: 主对话 Agent；通常在其等待用户输入时创建分支。
        """
        self.messages = copy.deepcopy(source.messages)
        self.ledger = copy.deepcopy(source.ledger)
        self.state = copy.deepcopy(source.state)
        self.snapshots = copy.deepcopy(source.snapshots)
        self.context.reset()

    def reset(self) -> None:
        """清空消息日志、回合归档与会话状态，开始新会话。

        使用默认系统提示时顺带重读 AGENTS.md，用户改完指引后 /new 即可生效。
        """
        self.messages = []
        self.ledger = TurnLedger()
        self.state = SessionState()
        self.snapshots.clear()
        self.context.reset()
        self._clarifications = []
        self._questions_this_turn = 0
        self._refresh_default_prompt()

    def _guard_missing_edits(self, step: int, answer: str, edits_this_turn: int) -> str:
        """最后一步无法再要求重做时，标注“没有成功编辑”。

        与验证 guard 同理：不能把未落盘的修改原样归档成已完成。
        """
        if edits_this_turn == 0 and _claims_completed_edit(answer):
            self.trace.log_guard(step, "final answer claimed edits but no edit tool succeeded")
            return f"[未检测到成功的编辑] {answer}"
        return answer

    def _guard_failed_verification(
        self,
        step: int,
        answer: str,
        last_verification: tuple[bool, str] | None,
    ) -> str:
        """最终回答声称通过、但最后一次验证失败时，加上事实标注。

        最后一步无法再追加纠正回合，至少不能把失败结果原样归档成“已完成”。
        """
        if last_verification is not None and not last_verification[0] and _claims_verification_success(answer):
            self.trace.log_guard(
                step,
                "final answer claimed verification success but last check failed",
            )
            return f"[验证未通过] 最后一次检查：{last_verification[1]}\n\n{answer}"
        return answer

    def _recover_empty_answer(self, step: int, turn_start: int) -> str:
        """最终回答为空时，再请求一次总结。

        推理模型在最后一步（工具已收起）偶尔只产出推理内容、content 为空；
        直接把 "(empty response)" 交给用户，会看起来像任务没有结果。

        Args:
            step: 触发恢复的循环步数，用于 trace。
            turn_start: 本回合在消息日志中的起始下标。

        Returns:
            恢复调用得到的回答；仍为空时返回 "(empty response)"。
        """
        self.messages.append({"role": "assistant", "content": "(empty response)"})
        self.messages.append({"role": "system", "content": _EMPTY_ANSWER_NUDGE})
        self.trace.log_guard(step, "empty final answer; asking for a summary once")

        view = self._llm_view(turn_start)
        llm_messages, prompt_stats = self.context.build_with_stats(
            view,
            state=self.state,
            archive=self._turn_archive(),
            plan=self.state.plan,
            instructions=self.project_instructions,
        )

        self._emit(AgentEvent("llm_start", step))
        try:
            resp, latency_ms = self._call_llm(llm_messages, [])
        except Exception as exc:
            self.trace.log_error(step, f"LLM call failed: {exc}")
            self._emit(AgentEvent("llm_end", step, ok=False, detail=str(exc)))
            return "(empty response)"

        self.trace.log_llm(
            step=step,
            model=getattr(self.llm, "model", "unknown"),
            prompt_tokens=resp.prompt_tokens,
            completion_tokens=resp.completion_tokens,
            total_tokens=resp.total_tokens,
            latency_ms=latency_ms,
            content=resp.content,
            tool_calls=[],
            cache_hit_tokens=resp.cache_hit_tokens,
            cache_miss_tokens=resp.cache_miss_tokens,
            cost_usd=resp.cost_usd,
            prompt_breakdown=prompt_stats.breakdown(),
            cacheable_prefix_tokens=prompt_stats.cacheable_prefix_tokens,
            messages=llm_messages,
            tools=[],
            temperature=getattr(self.llm, "temperature", settings.llm_temperature),
        )
        self._emit(
            AgentEvent(
                "llm_end",
                step,
                tokens=resp.total_tokens,
                tool_calls=0,
                reasoning=resp.reasoning_content or "",
            )
        )
        return (resp.content or "").strip() or "(empty response)"

    def _finish_turn(
        self,
        question: str,
        answer: str,
        turn_start: int,
        edited_paths: list[str] | None = None,
    ) -> str:
        """把本回合的问答结论、触碰文件与工作集快照归档，返回答案。

        Args:
            question: 本回合的用户问题。
            answer: 本回合最终答案。
            turn_start: 本回合在消息日志中的起始下标。
            edited_paths: 本回合成功编辑的路径。

        Returns:
            答案原文（便于调用点直接 return）。
        """
        self.messages.append({"role": "assistant", "content": answer})

        touched: list[str] = []
        for msg in self.messages[turn_start:]:
            for tc in msg.get("tool_calls") or []:
                if not isinstance(tc, dict):
                    continue
                raw = tc.get("function", {}).get("arguments", "{}")
                try:
                    args = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                path = args.get("path") if isinstance(args, dict) else None
                if isinstance(path, str) and path not in touched:
                    touched.append(path)

        self._capture_snapshots(touched, edited_paths or [], len(self.ledger.records) + 1)
        self.ledger.record(question, answer, touched, clarifications=self._clarifications)
        self._clarifications = []
        return answer

    def _capture_snapshots(self, touched: list[str], edited: list[str], turn: int) -> None:
        """按本回合的工作集捕获少量文件的当前内容，供下一回合注入。"""
        if not self.context.config.enable or not self.snapshots.enabled:
            return
        if not touched and not edited:
            return
        with contextlib.suppress(Exception):
            self.snapshots.capture(
                touched,
                turn=turn,
                edited=edited,
                plan=self.state.plan,
                read_hits=self.state.read_hits,
            )

    def _llm_view(self, turn_start: int) -> list[dict[str, Any]]:
        """选择发给上下文管理器的消息视图。

        ``archive`` 模式只发当前回合；``append`` 模式保留全部历史，
        用于和“只累计不压缩”的方案做对照。
        """
        if self.context.config.cross_turn == "append":
            return list(self.messages)
        return [self.messages[0], *self.messages[turn_start:]]

    def _has_prior_turn(self) -> bool:
        """当前回合之前是否已有可复用的会话事实。"""
        if self.ledger.records:
            return True
        return bool(self.state.reads or self.state.edits or self.state.symbols or self.state.tests or self.snapshots)

    def _turn_archive(self) -> str | None:
        """append 模式下历史已完整保留，不再重复注入回合归档。"""
        if self.context.config.cross_turn == "append":
            return None
        return self.ledger.render()

    def _emit(self, event: AgentEvent) -> None:
        """触发进度回调。回调异常不得影响任务执行。"""
        if self.on_event is None:
            return
        with contextlib.suppress(Exception):
            self.on_event(event)

    def _call_llm(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        tool_choice: str | None = None,
    ) -> tuple[LLMResponse, float]:
        """调用 LLM 并计时。

        Args:
            messages: 消息列表。
            tools: 工具 schema 列表。
            tool_choice: 工具选择策略；``"none"`` 用于最后一步。

        Returns:
            (LLMResponse, 耗时毫秒)。
        """
        start = time.perf_counter()
        if tool_choice is None:
            resp = self.llm.chat(messages, tools=tools)
        else:
            resp = self.llm.chat(messages, tools=tools, tool_choice=tool_choice)
        latency_ms = (time.perf_counter() - start) * 1000
        return resp, latency_ms

    def _suppress_duplicate_read(
        self,
        tc: _ToolCall,
        requests: dict[tuple[str, int], int],
        versions: dict[str, int],
        executed_ids: dict[tuple[str, int], list[str]],
        retries: dict[tuple[str, int], int],
        meta: dict[str, _ReadMeta],
        texts: dict[str, str],
        demoted: frozenset[str],
        step: int,
    ) -> bool:
        """同一回合内重复读取同一文件时跳过执行并返回抑制提示。

        只要上一份提示词里仍有可用的原文副本就抑制：同参数读取直接拒绝；
        整文件读取还会覆盖后续的行范围读取（截断的结果除外）。若所有旧副本
        都已被 hard limit 压成指针，允许再读一次；否则模型会看到“use the
        earlier copy”却拿不到内容，陷入重读循环。

        Args:
            tc: read_file 工具调用。
            requests: 本回合 (规范化参数, 文件版本) -> 已尝试次数。
            versions: 文件路径 -> 编辑版本号；编辑后版本变化，允许重新读取。
            executed_ids: (规范化参数, 文件版本) -> 实际执行过的 tool_call_id。
            retries: (规范化参数, 文件版本) -> 因副本不可见而放行的次数。
            meta: tool_call_id -> 本次读取覆盖的路径、版本、行范围与是否完整。
            texts: tool_call_id -> 读取结果原文，用于在抑制时附带短预览。
            demoted: 上一份提示词中没有原文的 read tool_call_id。
            step: 当前步数，用于 trace。

        Returns:
            True 表示已抑制并把提示写入消息；False 表示应正常执行。
        """
        arguments = _parsed_arguments(tc.arguments_json)
        if arguments is None:
            return False
        path = arguments.get("path")
        if not isinstance(path, str):
            return False

        version = versions.get(path, 0)
        start = arguments.get("start_line")
        end = arguments.get("end_line")
        target = f"{path} lines {start}-{end}" if start is not None and end is not None else path

        covered = self._covering_read(arguments, version, meta, demoted)
        if covered is not None:
            cover_label, cover_id = covered
            preview = self._read_preview(
                texts.get(cover_id, ""),
                start=start if isinstance(start, int) else None,
                end=end if isinstance(end, int) else None,
            )
            reason = (
                f"is already covered by a visible earlier read ({cover_label}) this turn; "
                "the file has not changed. Use that copy instead of re-reading; "
                "if a specific fact is missing, say which fact."
            )
            return self._emit_suppressed_read(tc, arguments, target, reason, step, preview)

        key = (
            json.dumps(arguments, sort_keys=True, ensure_ascii=False, separators=(",", ":")),
            version,
        )
        count = requests.get(key, 0)
        if count == 0:
            requests[key] = 1
            return False

        prior = executed_ids.get(key, [])
        visible_prior = [call_id for call_id in prior if call_id not in demoted]
        if visible_prior:
            reason = (
                "was already read with the same arguments this turn and that copy is still "
                "visible; use it instead of re-reading."
            )
            requests[key] = count + 1
            preview = self._read_preview(texts.get(visible_prior[0], ""))
            return self._emit_suppressed_read(tc, arguments, target, reason, step, preview)

        if prior and retries.get(key, 0) < 1:
            retries[key] = retries.get(key, 0) + 1
            requests[key] = count + 1
            self.trace.log_guard(
                step,
                f"duplicate read allowed: earlier copies were compressed: {target}",
            )
            return False

        reason = (
            "was already read with the same arguments and the earlier copy was compressed; "
            "read a specific line range or state which fact is missing."
        )
        requests[key] = count + 1
        return self._emit_suppressed_read(tc, arguments, target, reason, step)

    def _suppress_duplicate_write(
        self,
        tc: _ToolCall,
        success: set[tuple[str, str]],
        step: int,
    ) -> bool:
        """拦截本回合已成功执行过的同参数写操作。

        模型在预算压缩后可能把 “re-run for more” 当成失败提示，反复应用同一
        patch；apply_patch 不是幂等操作，会重复插入代码。这里直接返回成功
        确认，让模型去验证结果或换一处修改。
        """
        arguments = _parsed_arguments(tc.arguments_json)
        if arguments is None:
            return False
        key = (
            tc.name,
            json.dumps(
                arguments,
                sort_keys=True,
                ensure_ascii=False,
                separators=(",", ":"),
            ),
        )
        if key not in success:
            return False

        path = str(arguments.get("path") or "").strip()
        label = f"{tc.name} {path}".strip()
        result = (
            f"[duplicate edit suppressed] {label} with identical arguments already succeeded "
            "this turn; do not repeat it. Verify the result or make a different edit."
        )
        self.trace.log_tool(
            step=step,
            tool=tc.name,
            arguments=arguments,
            result=result,
            latency_ms=0.0,
            error=None,
        )
        self.trace.log_guard(step, f"duplicate edit suppressed: {label}")
        self.messages.append({"role": "tool", "tool_call_id": tc.id, "content": result})
        return True

    @staticmethod
    def _read_preview(
        text: str,
        limit: int = 800,
        start: int | None = None,
        end: int | None = None,
    ) -> str:
        """截取可见副本，避免模型收到抑制提示却看不到内容。

        整文件副本覆盖行范围读取时，只挑出请求范围内的行；read_file 的结果
        以 ``行号 | 内容`` 呈现，其余行对本次请求没有意义。
        """
        body = text.strip()
        if body and start is not None:
            lo = start
            hi = end if end is not None else 10**9
            picked: list[str] = []
            for line in body.splitlines():
                head, sep, _ = line.partition(" | ")
                if not sep:
                    continue
                try:
                    line_no = int(head.strip())
                except ValueError:
                    continue
                if lo <= line_no <= hi:
                    picked.append(line)
            if picked:
                body = "\n".join(picked)
        if not body:
            return ""
        if len(body) <= limit:
            return body
        return f"{body[:limit]}\n... [truncated; {len(body) - limit} chars omitted]"

    def _emit_suppressed_read(
        self,
        tc: _ToolCall,
        arguments: dict[str, Any],
        target: str,
        reason: str,
        step: int,
        preview: str = "",
    ) -> bool:
        """把被抑制的读取记录成一条工具消息，保证 tool_call 有对应结果。"""
        result = f"[duplicate read suppressed] read_file {target} {reason}"
        if preview:
            result += (
                f"\n\nVisible earlier copy:\n{preview}\n\n"
                "If this copy is sufficient, continue with the task without re-reading."
            )
        self._emit(AgentEvent("tool_start", step, tool=tc.name))
        self.trace.log_tool(
            step=step,
            tool=tc.name,
            arguments=arguments,
            result=result,
            latency_ms=0.0,
            error=None,
        )
        self.trace.log_guard(step, f"duplicate read suppressed: {target}")
        self._emit(
            AgentEvent(
                "tool_end",
                step,
                tool=tc.name,
                duration_ms=0.0,
                ok=True,
                detail="duplicate read suppressed",
            )
        )
        self.messages.append({"role": "tool", "tool_call_id": tc.id, "content": result})
        return True

    @staticmethod
    def _covering_read(
        arguments: dict[str, Any],
        version: int,
        meta: dict[str, _ReadMeta],
        demoted: frozenset[str],
    ) -> tuple[str, str] | None:
        """返回覆盖本次读取范围且仍可见的旧读取 (描述, tool_call_id)；没有则返回 None。

        整文件读取被截断时，只有新请求的字节预算不超过旧读取时才视为覆盖；
        模型提高 max_bytes 重读同一文件是有意义的，不能被当成重复读取抑制。
        """
        path = arguments.get("path")
        if not isinstance(path, str):
            return None
        start = arguments.get("start_line")
        end = arguments.get("end_line")
        full = start is None and end is None
        requested_bytes = _read_max_bytes(arguments)

        for call_id, (prev_path, prev_version, prev_start, prev_end, complete, prev_bytes) in meta.items():
            if prev_path != path or prev_version != version or call_id in demoted:
                continue
            if prev_start is None and prev_end is None:
                if complete or (full and requested_bytes <= prev_bytes):
                    return ("the full file", call_id)
                continue
            if full:
                if complete and prev_start == 1 and prev_end is None:
                    return ("the full file", call_id)
                continue
            if not complete:
                continue
            prev_from = prev_start if prev_start is not None else 1
            prev_to = prev_end if prev_end is not None else 10**9
            want_from = start if start is not None else 1
            want_to = end if end is not None else 10**9
            if prev_from <= want_from and want_to <= prev_to:
                if prev_end is None:
                    return (f"lines {prev_from}-end", call_id)
                return (f"lines {prev_from}-{prev_end}", call_id)
        return None

    def _execute_and_append(
        self,
        tc: _ToolCall,
        step: int,
    ) -> tuple[str | None, bool]:
        """执行单个工具调用并把结果追加到 self.messages。

        Args:
            tc: 工具调用。
            step: Agent 循环步数。

        Returns:
            ``(工具结果文本, 是否为参数错误)``。参数解析失败或执行抛异常时
            结果文本为 None；参数错误单独标出，调用方不应把它计入连续
            编辑失败次数。
        """
        self._emit(AgentEvent("tool_start", step, tool=tc.name))

        # schema 只是提示：模型仍可能幻觉调用未下发/只读模式禁止的工具。
        # 必须在执行层拒绝，否则“隐藏工具”不构成安全边界。
        if tc.name not in self.tool_names:
            result = f"Error: tool '{tc.name}' is not available in this session."
            self.trace.log_tool(
                step=step,
                tool=tc.name,
                arguments={"raw": tc.arguments_json},
                result=result,
                latency_ms=0.0,
                error=result,
            )
            self._emit(AgentEvent("tool_end", step, tool=tc.name, ok=False, detail=result))
            self.messages.append({"role": "tool", "tool_call_id": tc.id, "content": result})
            return None, False

        def finish(result: str, error: str | None, *, argument_error: bool) -> tuple[None, bool]:
            if argument_error and tc.name in ("apply_patch", "create_file"):
                result = f"{result.rstrip()}{_NO_CHANGES_NOTE}"
            self.trace.log_tool(
                step=step,
                tool=tc.name,
                arguments={"raw": tc.arguments_json} if argument_error else {},
                result=result,
                latency_ms=0.0,
                error=error,
            )
            self._emit(AgentEvent("tool_end", step, tool=tc.name, ok=False, detail=error or ""))
            self.messages.append({"role": "tool", "tool_call_id": tc.id, "content": result})
            return None, argument_error

        try:
            arguments = json.loads(tc.arguments_json) if tc.arguments_json else {}
        except json.JSONDecodeError as exc:
            return finish(f"Failed to parse tool arguments: {exc}", str(exc), argument_error=True)

        if not isinstance(arguments, dict):
            return finish(
                f"Tool arguments must be a JSON object, got: {type(arguments).__name__}",
                "invalid arguments type",
                argument_error=True,
            )

        start = time.perf_counter()
        argument_error = False
        try:
            if tc.name == "run_shell":
                result = self._execute_shell(arguments, step)
            elif tc.name == "ask_user":
                result = self._ask_user(arguments)
            else:
                result = registry.execute(tc.name, arguments)
            exception_error = None
        except ToolArgumentError as exc:
            result = f"Error: {exc}"
            exception_error = str(exc)
            argument_error = True
        except Exception as exc:
            result = f"Tool execution failed: {exc}"
            exception_error = str(exc)
        latency_ms = (time.perf_counter() - start) * 1000

        if argument_error and tc.name in ("apply_patch", "create_file"):
            result = f"{result.rstrip()}{_NO_CHANGES_NOTE}"

        # 多数工具把失败写成 "Error: ..." 字符串而不是抛异常。若不在这里
        # 归因，trace 与 run_summary 的 errors 会把失败记成成功，下游的
        # Breeze Lens 错误指标与 --fail-on-error-increase 也会少计。
        error = exception_error
        if error is None and _is_failure_result(result):
            error = result.splitlines()[0][:300]

        self.trace.log_tool(
            step=step,
            tool=tc.name,
            arguments=arguments,
            result=result,
            latency_ms=latency_ms,
            error=error,
        )
        self._emit(
            AgentEvent(
                "tool_end",
                step,
                tool=tc.name,
                duration_ms=latency_ms,
                ok=error is None,
                detail=error or "",
            )
        )

        self.state.update(tc.name, arguments, result, step)

        self.messages.append({"role": "tool", "tool_call_id": tc.id, "content": result})
        return (None if exception_error is not None else result), argument_error

    def _ask_user(self, arguments: dict[str, Any]) -> str:
        """把一批项目决策问题交给注入的回调，并把回答作为工具结果返回。"""
        raw_questions = arguments.get("questions")
        if not isinstance(raw_questions, list) or not raw_questions:
            return "Error: ask_user requires a non-empty 'questions' array."
        if len(raw_questions) > _MAX_ASK_USER_QUESTIONS:
            return f"Error: ask_user accepts at most {_MAX_ASK_USER_QUESTIONS} questions per call."

        questions: list[tuple[str, list[str] | None]] = []
        for index, item in enumerate(raw_questions, 1):
            if not isinstance(item, dict):
                return f"Error: ask_user question {index} must be an object with a 'question' field."
            question = item.get("question")
            if not isinstance(question, str) or not question.strip():
                return f"Error: ask_user question {index} requires a non-empty 'question' string."
            raw_options = item.get("options")
            options = None
            if isinstance(raw_options, list):
                options = [str(option) for option in raw_options if str(option).strip()][:4]
                if not options:
                    options = None
            questions.append((question.strip(), options))

        if self.ask_user is None:
            return "Error: ask_user is unavailable in this non-interactive session."
        remaining = _MAX_ASK_USER_QUESTIONS - self._questions_this_turn
        if remaining <= 0:
            return (
                f"Error: ask_user limit reached ({_MAX_ASK_USER_QUESTIONS} questions per turn); "
                "proceed with the most reasonable assumption and state it in the final answer."
            )

        omitted = max(len(questions) - remaining, 0)
        if omitted:
            questions = questions[:remaining]

        self._questions_this_turn += len(questions)
        raw_answers = self.ask_user(questions)
        answers = [str(answer or "").strip() for answer in (raw_answers or [])]
        answers.extend([""] * (len(questions) - len(answers)))

        lines: list[str] = []
        for index, (question, _) in enumerate(questions, 1):
            answer = answers[index - 1]
            self._clarifications.append((question, answer or "(no answer)"))
            shown = answer or "(no answer)"
            lines.append(f"{index}. {question} → {shown}")

        result = "User answers:\n" + "\n".join(lines)
        if omitted:
            result += (
                f"\n{omitted} question(s) were not asked because of the per-turn limit; "
                "proceed with the most reasonable assumption for them and state it in the final answer."
            )
        if any(not answer for answer in answers):
            result += (
                "\nProceed with the most reasonable assumption for unanswered questions "
                "and state it in the final answer."
            )
        return result

    def _execute_shell(self, arguments: dict[str, Any], step: int) -> str:
        """按权限模式执行 run_shell。

        strict 保持原白名单校验；confirm 在命令不合规时询问用户；
        open 跳过白名单直接执行。三种模式都保留 cwd 边界、超时与输出上限。
        """
        if self.permission_mode == "strict":
            return registry.execute("run_shell", arguments)

        command = arguments.get("command")
        if not isinstance(command, str):
            return registry.execute("run_shell", arguments)

        cwd = arguments.get("cwd")
        cwd_value = cwd if isinstance(cwd, str) else "."
        limits = _shell_limits(arguments)

        try:
            shell.check_command(command, cwd_value)
            return registry.execute("run_shell", arguments)
        except ValueError as exc:
            if self.permission_mode == "open":
                self.trace.log_permission(step, command, "allowed", "open")
                return shell.run_unlisted(command, cwd_value, **limits)

            if self.confirm_command is None:
                self.trace.log_permission(step, command, "denied", "confirm")
                raise ValueError(f"Command requires confirmation, but no interactive user is available: {exc}") from exc

            try:
                approved = bool(self.confirm_command(command))
            except (EOFError, KeyboardInterrupt):
                approved = False
            self.trace.log_permission(step, command, "allowed" if approved else "denied", "confirm")
            if not approved:
                raise ValueError(f"Command denied by user: {command}") from exc
            return shell.run_unlisted(command, cwd_value, **limits)


def _convert_tool_calls(tool_calls: list[Any]) -> list[_ToolCall]:
    """把 LLM 返回的 tool_calls 转成内部表示。

    兼容 LiteLLM 对象和 OpenAI 格式的 dict。

    Args:
        tool_calls: LLMResponse.tool_calls。

    Returns:
        _ToolCall 列表。
    """
    result: list[_ToolCall] = []
    for tc in tool_calls:
        if isinstance(tc, dict):
            tc_id = tc.get("id", "")
            func = tc.get("function", {})
            name = func.get("name", "")
            args_json = func.get("arguments", "{}")
        else:
            tc_id = tc.id
            func = tc.function
            name = func.name
            args_json = func.arguments

        result.append(_ToolCall(id=tc_id, name=name, arguments_json=args_json))

    return result
