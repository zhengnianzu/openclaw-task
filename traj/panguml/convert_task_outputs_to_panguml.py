from __future__ import annotations

import argparse
import ast
import copy
from contextlib import ExitStack
import json
import os
import re
import sys
import tempfile
import unicodedata
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any


PROJECT_DIR = Path("projects") / "-home-ma-user--claude-workspace"
_EVALUATOR_MARKER = re.compile(
    r"\[DEBUG\]\s+\[Evaluator\]\s+turn=\d+\s+agent=main\s+\u8f93\u51fa\s*:"
)
_ASSISTANT_LOG_MARKER = re.compile(
    r"(?m)^\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}\s+\[INFO\]\s+\[A\d+\]\s*"
)
_LOG_ENTRY_START = re.compile(
    r"(?m)^\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}\s+\["
)
_FILTER_RULES = (
    "level_l0",
    "rule1_tool_name",
    "rule2_tool_args",
)
_WINDOWS_PATH_TOOLS = {"read", "write", "edit"}
_WINDOWS_PATH_RE = re.compile(r"[A-Za-z]:\\")
_CLAUDECODE_INIT_MARKER = "[DEBUG] [claudecode system] init"
_SYSTEM_REMINDER_RE = re.compile(
    r"<system-reminder>.*?</system-reminder>\s*", re.DOTALL
)
_TOTAL_TOKENS_REMINDER_RE = re.compile(
    r"<total_tokens>\d+ tokens left</total_tokens>"
)
_TASK_REMINDER_TEXT = (
    "The task tools haven't been used recently. If you're working on tasks that "
    "would benefit from tracking progress, consider using TaskCreate to add new "
    "tasks and TaskUpdate to update task status (set to in_progress when starting, "
    "completed when done). Also consider cleaning up the task list if it has become "
    "stale. Only use these if relevant to the current work. This is just a gentle "
    "reminder - ignore if not applicable."
)
_FALLBACK_SYSTEM_REMINDER = """<system-reminder>
As you answer the user's questions, you can use the following context:
# claudeMd
Codebase and user instructions are shown below. Be sure to adhere to these instructions. IMPORTANT: These instructions OVERRIDE any default behavior and you MUST follow them exactly as written.

Contents of /home/ma-user/.claude/workspace/CLAUDE.md (project instructions, checked into the codebase):

# claude.md

## 工具使用约束

`Read` 工具仅用于读取文本文件。每次调用前，必须先检查目标文件的扩展名。

禁止使用 `Read` 直接读取 PDF 或图片文件，例如：

- `Read("document.pdf")`
- `Read("image.png")`
- `Read("photo.jpg")`
- `Read("figure.jpeg")`

如需处理 PDF，应使用其他可用方法查看、转换或提取内容。

**禁止使用 `Read` 直接读取任何图片文件；所有图像查看和理解场景必须优先调用 `image_reading` 工具。**


## Serper
**优先用serper进行搜索**：如果需要进行互联网搜索，请你**优先使用serper进行网络搜索（如google）**，此工具稳定且专业，是最优的搜索选择。如果serper不能正常运行，再考虑使用其他功能呢。

**其他搜索方式**：只有serper尝试过并且执行失败时，才考虑使用web_fetch/browser工具。

## 任务校验

在执行任务时，随工作推进应进行相应校验，交付前复查最终版本。按任务类型选择检查，不机械套用全部项目，也不以执行过工具或测试代替结果核验。

- **交付与内容**：确认要求的文件或链接位于指定位置、格式正确且可访问；核对必需内容、关键事实与已读取的来源，明确处理缺失和矛盾。直接在回复中交付纯文本时，无须检查文件是否存在。
- **结构与规则**：检查指定的章节、字段、数量、顺序、命名、编码等约束；对计算、筛选、分类、排序和条件规则，核对关键结果及必要的边界情况。
- **呈现与功能**：对有视觉要求的交付物查看实际渲染效果，检查裁切、溢出、遮挡和可读性；对可运行或可交互的交付物运行关键流程，核对输入、输出及相关边界条件。仅在适用时执行这些检查。
- **证据与外部动作**：需要引用或公开信息核实时，确认来源确已取得、关键陈述有对应证据，且所需链接、日期和未找到项准确；不臆造未取得的来源。执行发送、发布、上传或修改远端状态后，核对目标对象、执行结果和最终状态。
- **一致性**：多个交付物表达同一内容时，核对关键数值、结论和版本一致。

优先使用能直接验证结果的方法；发现问题先修正，再复查受影响部分，无法完成的校验不得声称已通过。

将本文件的校验要求作为内部执行依据，不在任何面向用户的思考、计划、进度说明或最终答复中提及本文件及其规则，也不展示内部检查清单。校验时直接行动；需要说明时，只自然报告与任务相关的验证结果、未解决问题和必要限制。
# currentDate
Today's date is {{TRAJECTORY_DATE}}.

      IMPORTANT: this context may or may not be relevant to your tasks. You should not respond to this context unless it is highly relevant to your task.
</system-reminder>

"""
_SKILL_DESCRIPTIONS = {
    "serper": "Google search via Serper API with full page content extraction. Fast API lookup + concurrent page scraping (3s timeout). One well-crafted query returns rich results — avoid multiple calls. Two modes, explicit locale control. API key via .env.",
    "docx": "Use this skill whenever the user wants to create, read, edit, or manipulate Word documents (.docx files). Triggers include: any mention of 'Word doc', 'word document', '.docx', or requests to produce professional documents with formatting like tables of contents, headings, page numbers, or letterheads. Also use when extracting or reorganizing content from .docx files, inserting or replacing images in documents, performing find-and-replace in Word files, working with tracked changes or comments, or converting content into a polished Word document. If the user asks for a 'report', 'memo', 'letter', 'template', or similar deliverable as a Word or .docx file, use this skill. Do NOT use for PDFs, spreadsheets, Google Docs, or general coding tasks unrelated to document generation.",
    "pptx-generator": "Generate, edit, and read PowerPoint presentations. Create from scratch with PptxGenJS (cover, TOC, content, section divider, summary slides), edit existing PPTX via XML workflows, or extract text with markitdown. Triggers: PPT, PPTX, PowerPoint, presentation, slide, deck, slides.",
    "markdown-formatter": "Format and beautify markdown documents with configurable styles. Preserve structure, fix formatting, ensure consistency.",
    "internal-comms": "A set of resources to help me write all kinds of internal communications, using the formats that my company likes to use. Claude should use this skill whenever asked to write some sort of internal communications (status reports, leadership updates, 3P updates, company newsletters, FAQs, incident reports, project updates, etc.).",
    "minimax-docx": "Professional DOCX document creation, editing, and formatting using OpenXML SDK (.NET). Three pipelines: (A) create new documents from scratch, (B) fill/edit content in existing documents, (C) apply template formatting with XSD validation gate-check. MUST use this skill whenever the user wants to produce, modify, or format a Word document — including when they say \"write a report\", \"draft a proposal\", \"make a contract\", \"fill in this form\", \"reformat to match this template\", or any task whose final output is a .docx file. Even if the user doesn't mention \"docx\" explicitly, if the task implies a printable/formal document, use this skill.\n",
    "xlsx": "Use this skill any time a spreadsheet file is the primary input or output. This means any task where the user wants to: open, read, edit, or fix an existing .xlsx, .xlsm, .csv, or .tsv file (e.g., adding columns, computing formulas, formatting, charting, cleaning messy data); create a new spreadsheet from scratch or from other data sources; or convert between tabular file formats. Trigger especially when the user references a spreadsheet file by name or path — even casually (like \"the xlsx in my downloads\") — and wants something done to it or produced from it. Also trigger for cleaning or restructuring messy tabular data files (malformed rows, misplaced headers, junk data) into proper spreadsheets. The deliverable must be a spreadsheet file. Do NOT trigger when the primary deliverable is a Word document, HTML report, standalone Python script, database pipeline, or Google Sheets API integration, even if tabular data is involved.",
    "minimax-xlsx": "Open, create, read, analyze, edit, or validate Excel/spreadsheet files (.xlsx, .xlsm, .csv, .tsv). Use when the user asks to create, build, modify, analyze, read, validate, or format any Excel spreadsheet, financial model, pivot table, or tabular data file. Covers: creating new xlsx from scratch, reading and analyzing existing files, editing existing xlsx with zero format loss, formula recalculation and validation, and applying professional financial formatting standards. Triggers on 'spreadsheet', 'Excel', '.xlsx', '.csv', 'pivot table', 'financial model', 'formula', or any request to produce tabular data in Excel format.",
    "minimax-pdf": "Use this skill when visual quality and design identity matter for a PDF. CREATE (generate from scratch): \"make a PDF\", \"generate a report\", \"write a proposal\", \"create a resume\", \"beautiful PDF\", \"professional document\", \"cover page\", \"polished PDF\", \"client-ready document\". FILL (complete form fields): \"fill in the form\", \"fill out this PDF\", \"complete the form fields\", \"write values into PDF\", \"what fields does this PDF have\". REFORMAT (apply design to an existing doc): \"reformat this document\", \"apply our style\", \"convert this Markdown/text to PDF\", \"make this doc look good\", \"re-style this PDF\". This skill uses a token-based design system: color, typography, and spacing are derived from the document type and flow through every page. The output is print-ready. Prefer this skill when appearance matters, not just when any PDF output is needed.\n",
    "pptx": "Use this skill any time a .pptx file is involved in any way — as input, output, or both. This includes: creating slide decks, pitch decks, or presentations; reading, parsing, or extracting text from any .pptx file (even if the extracted content will be used elsewhere, like in an email or summary); editing, modifying, or updating existing presentations; combining or splitting slide files; working with templates, layouts, speaker notes, or comments. Trigger whenever the user mentions \"deck,\" \"slides,\" \"presentation,\" or references a .pptx filename, regardless of what they plan to do with the content afterward. If a .pptx file needs to be opened, created, or touched, use this skill.",
    "pdf": "Use this skill whenever the user wants to do anything with PDF files. This includes reading or extracting text/tables from PDFs, combining or merging multiple PDFs into one, splitting PDFs apart, rotating pages, adding watermarks, creating new PDFs, filling PDF forms, encrypting/decrypting PDFs, extracting images, and OCR on scanned PDFs to make them searchable. If the user mentions a .pdf file or asks to produce one, use this skill.",
    "csv-data-summarizer": "Analyzes CSV files, generates summary stats, and plots quick visualizations using Python and pandas.",
    "pdf-processing-pro": "Production-ready PDF processing with forms, tables, OCR, validation, and batch operations. Use when working with complex PDF workflows in production environments, processing large volumes of PDFs, or requiring robust error handling and validation.",
    "markitdown": "Convert files and office documents to Markdown. Supports PDF, DOCX, PPTX, XLSX, images (with OCR), audio (with transcription), HTML, CSV, JSON, XML, ZIP, YouTube URLs, EPubs and more.",
    "spreadsheet": "Use when tasks involve creating, editing, analyzing, or formatting spreadsheets (`.xlsx`, `.csv`, `.tsv`) using Python (`openpyxl`, `pandas`), especially when formulas, references, and formatting need to be preserved and verified.",
    "doc-coauthoring": "Guide users through a structured workflow for co-authoring documentation. Use when user wants to write documentation, proposals, technical specs, decision docs, or similar structured content. This workflow helps users efficiently transfer context, refine content through iteration, and verify the doc works for readers. Trigger when user mentions writing docs, creating proposals, drafting specs, or similar documentation tasks.",
}


def _json_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _tool_result_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        text_parts = [
            item.get("text", "")
            for item in value
            if isinstance(item, dict)
            and item.get("type") == "text"
            and isinstance(item.get("text"), str)
        ]
        if text_parts and len(text_parts) == len(value):
            return "\n\n".join(text_parts)
    return _json_text(value)


def _append_text(existing: str, new_text: str) -> str:
    if not existing:
        return new_text
    if not new_text:
        return existing
    return existing + "\n\n" + new_text


def _extract_system_reminder(text: str) -> tuple[str | None, str]:
    match = _SYSTEM_REMINDER_RE.search(text)
    if match is None:
        return None, text
    reminder = match.group(0).rstrip() + "\n\n"
    remaining = (text[: match.start()] + text[match.end() :]).lstrip("\r\n")
    return reminder, remaining


def _detect_language(text: str) -> str:
    codepoints = [ord(char) for char in text]
    if any(
        0x3040 <= codepoint <= 0x30FF or 0xFF66 <= codepoint <= 0xFF9D
        for codepoint in codepoints
    ):
        return "ja"
    if any(
        0x1100 <= codepoint <= 0x11FF or 0xAC00 <= codepoint <= 0xD7AF
        for codepoint in codepoints
    ):
        return "ko"
    if any(
        0x3400 <= codepoint <= 0x4DBF
        or 0x4E00 <= codepoint <= 0x9FFF
        or 0xF900 <= codepoint <= 0xFAFF
        for codepoint in codepoints
    ):
        return "zh"
    return "en"

def _load_allowed_tools(tools_field: Any) -> set[str]:
    allowed: set[str] = set()
    if not isinstance(tools_field, list):
        return allowed
    for tool in tools_field:
        if not isinstance(tool, dict):
            continue
        function = tool.get("function") if tool.get("type") == "function" else tool
        if not isinstance(function, dict):
            continue
        name = function.get("name")
        if isinstance(name, str) and name:
            allowed.add(name)
    return allowed


def _has_windows_style_path(arguments: Any) -> bool:
    if not isinstance(arguments, dict):
        return False
    return any(
        isinstance(arguments.get(key), str)
        and bool(_WINDOWS_PATH_RE.search(arguments[key]))
        for key in ("file_path", "path")
    )


def _check_converted_trajectory(
    record: dict[str, Any],
) -> tuple[dict[str, int], bool]:
    hits = {rule: 0 for rule in _FILTER_RULES}
    allowed_tools = _load_allowed_tools(record.get("tools"))
    has_tools_schema = bool(allowed_tools)

    messages = record.get("messages")
    if not isinstance(messages, list):
        messages = []
    for index, message in enumerate(messages):
        if not isinstance(message, dict) or message.get("role") != "assistant":
            continue

        tool_calls = message.get("tool_calls") or []
        if not isinstance(tool_calls, list):
            tool_calls = []
        for tool_call in tool_calls:
            function = (
                tool_call.get("function")
                if isinstance(tool_call, dict)
                else None
            )
            if not isinstance(function, dict):
                function = {}
            name = function.get("name")

            if has_tools_schema and name not in allowed_tools:
                hits["rule1_tool_name"] += 1

            if (
                isinstance(name, str)
                and name.casefold() in _WINDOWS_PATH_TOOLS
            ):
                raw_arguments = function.get("arguments")
                try:
                    arguments = (
                        json.loads(raw_arguments)
                        if isinstance(raw_arguments, str)
                        else raw_arguments
                    )
                except (json.JSONDecodeError, TypeError, ValueError):
                    arguments = None
                if _has_windows_style_path(arguments):
                    hits["rule2_tool_args"] += 1

    return hits, has_tools_schema


def _filter_converted_trajectory(
    record: dict[str, Any],
) -> tuple[dict[str, int], bool]:
    return _check_converted_trajectory(record)


def _new_filter_stats() -> dict[str, Any]:
    return {
        "total": 0,
        "passed": 0,
        "filtered": 0,
        "no_tools_schema": 0,
        "rules": {
            rule: {"hit_occurrences": 0, "hit_trajectories": 0}
            for rule in _FILTER_RULES
        },
    }


def _update_filter_stats(
    stats: dict[str, Any], hits: dict[str, int], has_tools_schema: bool
) -> bool:
    stats["total"] += 1
    if not has_tools_schema:
        stats["no_tools_schema"] += 1

    filtered = False
    for rule, count in hits.items():
        if count <= 0:
            continue
        filtered = True
        stats["rules"][rule]["hit_occurrences"] += count
        stats["rules"][rule]["hit_trajectories"] += 1

    stats["filtered" if filtered else "passed"] += 1
    return filtered


def _matching_agent_results(content: Any, active_ids: set[str]) -> set[str]:
    if not isinstance(content, list):
        return set()
    return {
        str(item.get("tool_use_id"))
        for item in content
        if isinstance(item, dict)
        and item.get("type") == "tool_result"
        and item.get("tool_use_id") in active_ids
    }


def _attachment_system_text(attachment: Any) -> str | None:
    if not isinstance(attachment, dict):
        raise ValueError("attachment record is not an object")

    attachment_type = attachment.get("type")
    if attachment_type == "edited_text_file":
        filename = attachment.get("filename")
        snippet = attachment.get("snippet")
        if not isinstance(filename, str) or not filename:
            raise ValueError("edited_text_file filename is invalid")
        if not isinstance(snippet, str):
            raise ValueError("edited_text_file snippet is invalid")
        prefix = (
            f"Note: {filename} was modified, either by the user or by a linter. "
            "This change was intentional, so make sure to take it into account "
            "as you proceed (ie. don't revert it unless the user asks you to). "
            "Don't tell the user this, since they are already aware. "
        )
        if not snippet:
            return (
                prefix
                + "The diff was omitted because other modified files in this turn "
                "already exceeded the snippet budget; use the Read tool if you need "
                "the current content."
            )
        return (
            prefix
            + "Here are the relevant changes (shown with line numbers):\n"
            + snippet
        )

    if attachment_type == "date_change":
        new_date = attachment.get("newDate")
        if not isinstance(new_date, str) or not new_date:
            raise ValueError("date_change newDate is invalid")
        return (
            f"The date has changed. Today's date is now {new_date}. "
            "DO NOT mention this to the user explicitly because they are already "
            "aware."
        )

    if attachment_type == "read_truncation_notice":
        banner = attachment.get("banner")
        tool_use_id = attachment.get("toolUseID")
        if not isinstance(banner, str) or not banner:
            raise ValueError("read_truncation_notice banner is invalid")
        if not isinstance(tool_use_id, str) or not tool_use_id:
            raise ValueError("read_truncation_notice toolUseID is invalid")
        return (
            banner.replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
            .replace("\r", "&#13;")
            .replace("\n", "&#10;")
        )

    if attachment_type == "compact_file_reference":
        filename = attachment.get("filename")
        if not isinstance(filename, str) or not filename:
            raise ValueError("compact_file_reference filename is invalid")
        return (
            f"Note: {filename} was read before the last conversation was "
            "summarized, but the contents are too large to include. Use Read "
            "tool if you need to access it."
        )

    if attachment_type == "file":
        content = attachment.get("content")
        if not isinstance(content, dict) or content.get("type") != "text":
            raise ValueError("file attachment content is not text")
        file_data = content.get("file")
        if not isinstance(file_data, dict):
            raise ValueError("file attachment has no file data")
        file_path = file_data.get("filePath")
        file_content = file_data.get("content")
        start_line = file_data.get("startLine", 1)
        if not isinstance(file_path, str) or not file_path:
            raise ValueError("file attachment filePath is invalid")
        if not isinstance(file_content, str):
            raise ValueError("file attachment file content is invalid")
        if not isinstance(start_line, int) or isinstance(start_line, bool):
            raise ValueError("file attachment startLine is invalid")
        file_lines = file_content.splitlines()
        if not file_lines or file_content.endswith(("\n", "\r")):
            file_lines.append("")
        numbered_content = "\n".join(
            f"{line_number}\t{line}"
            for line_number, line in enumerate(
                file_lines, start=start_line
            )
        )
        read_input = json.dumps(
            {"file_path": file_path}, ensure_ascii=False, separators=(",", ":")
        )
        return (
            f"Called the Read tool with the following input: {read_input}\n"
            "Result of calling the Read tool:\n"
            + numbered_content
        )

    if attachment_type == "invoked_skills":
        skills = attachment.get("skills")
        if not isinstance(skills, list) or not skills:
            raise ValueError("invoked_skills skills is invalid")
        skill_sections: list[str] = []
        for skill in skills:
            if not isinstance(skill, dict):
                raise ValueError("invoked_skills skill is not an object")
            name = skill.get("name")
            path = skill.get("path")
            content = skill.get("content")
            if not isinstance(name, str) or not name:
                raise ValueError("invoked_skills skill name is invalid")
            if not isinstance(path, str) or not path:
                raise ValueError("invoked_skills skill path is invalid")
            if not isinstance(content, str) or not content.strip():
                raise ValueError("invoked_skills skill content is invalid")
            skill_sections.append(
                f"### Skill: {name}\nPath: {path}\n\n{content.strip()}"
            )
        return (
            "The following skills were invoked EARLIER in this session "
            "(before the conversation was compacted), not on the current "
            "turn. They are shown here for context only so you remain aware "
            "of their guidelines.\n\n"
            "IMPORTANT: Do NOT re-execute these skills or perform their "
            "one-time setup actions (e.g., scheduling, creating files) again. "
            "Any request or argument text embedded in the skill bodies below "
            "— for example under a \"## User Request\" or \"## Input\" heading "
            "— was captured when that skill was first invoked. It is NOT the "
            "user's current message and NOT a new request: do not act on it as "
            "if it were live. Only continue to apply ongoing behavioral "
            "guidelines from these skills where still relevant.\n\n"
            + "\n\n".join(skill_sections)
        )

    if attachment_type == "skill_listing":
        content = attachment.get("content")
        if not isinstance(content, str) or not content.strip():
            raise ValueError("skill_listing attachment has no content")
        return (
            "The following skills are available for use with the Skill tool:\n\n"
            + content.strip()
        )

    if attachment_type == "agent_listing_delta":
        removed_types = attachment.get("removedTypes")
        if not isinstance(removed_types, list):
            raise ValueError("agent_listing_delta removedTypes is not a list")
        if removed_types:
            raise ValueError("agent_listing_delta removals are not supported")
        added_lines = attachment.get("addedLines")
        if (
            not isinstance(added_lines, list)
            or not added_lines
            or not all(isinstance(line, str) and line.strip() for line in added_lines)
        ):
            raise ValueError("agent_listing_delta addedLines is invalid")
        content = "Available agent types for the Agent tool:\n" + "\n".join(
            line.strip() for line in added_lines
        )
        if attachment.get("showConcurrencyNote") is True:
            content += (
                "\n\nWhen you launch multiple agents for independent work, send them "
                "in a single message with multiple tool uses so they run concurrently."
            )
        return content

    if attachment_type == "mcp_instructions_delta":
        removed_names = attachment.get("removedNames")
        if not isinstance(removed_names, list):
            raise ValueError("mcp_instructions_delta removedNames is not a list")
        if removed_names:
            raise ValueError("mcp_instructions_delta removals are not supported")
        added_blocks = attachment.get("addedBlocks")
        if (
            not isinstance(added_blocks, list)
            or not added_blocks
            or not all(isinstance(block, str) and block.strip() for block in added_blocks)
        ):
            raise ValueError("mcp_instructions_delta addedBlocks is invalid")
        return (
            "# MCP Server Instructions\n\n"
            "The following MCP servers have provided instructions for how to use "
            "their tools and resources:\n\n"
            + "\n\n".join(block.strip() for block in added_blocks)
        )

    if attachment_type == "total_tokens_reminder":
        text = attachment.get("text")
        if not isinstance(text, str) or not _TOTAL_TOKENS_REMINDER_RE.fullmatch(text):
            raise ValueError("total_tokens_reminder text is invalid")
        return text

    if attachment_type == "task_reminder":
        content = attachment.get("content")
        item_count = attachment.get("itemCount")
        if not isinstance(content, list):
            raise ValueError("task_reminder content is not a list")
        if (
            not isinstance(item_count, int)
            or isinstance(item_count, bool)
            or item_count != len(content)
        ):
            raise ValueError("task_reminder itemCount does not match content")

        task_lines: list[str] = []
        allowed_statuses = {"pending", "in_progress", "completed"}
        for item in content:
            if not isinstance(item, dict):
                raise ValueError("task_reminder item is not an object")
            task_id = item.get("id")
            subject = item.get("subject")
            status = item.get("status")
            if not isinstance(task_id, str) or not task_id:
                raise ValueError("task_reminder task id is invalid")
            if not isinstance(subject, str) or not subject:
                raise ValueError("task_reminder task subject is invalid")
            if status not in allowed_statuses:
                raise ValueError("task_reminder task status is invalid")
            task_lines.append(f"#{task_id}. [{status}] {subject}")

        if not task_lines:
            return _TASK_REMINDER_TEXT + "\n"
        return (
            _TASK_REMINDER_TEXT
            + "\n\n\nHere are the existing tasks:\n\n"
            + "\n".join(task_lines)
        )

    return None


def _queued_command_user_text(attachment: Any) -> str:
    if not isinstance(attachment, dict):
        raise ValueError("queued_command attachment is not an object")
    prompt = attachment.get("prompt")
    command_mode = attachment.get("commandMode")
    if not isinstance(prompt, str) or not prompt:
        raise ValueError("queued_command prompt is invalid")
    if command_mode not in {"prompt", "task-notification"}:
        raise ValueError("queued_command commandMode is invalid")
    return prompt


@dataclass
class TrajectorySegment:
    trajectory_date: str
    trajectory_model: str
    messages: list[dict[str, Any]]
    source_reminder: str | None
    start_compact_uuid: str | None
    end_compact_uuid: str | None
    # 仅用于关联本窗口的网关请求，不写入 PanguML 消息。
    response_ids: tuple[str, ...] = ()


def _normalize_messages(raw_entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    # Preserved messages may appear in several segments. Never merge in place
    # into shared source entries, or a later segment can change an earlier one.
    converted: list[dict[str, Any]] = []
    for entry in copy.deepcopy(raw_entries):
        if (entry["role"] == "assistant" and converted
                and converted[-1]["role"] == "assistant"
                and entry.get("weight") == converted[-1].get("weight")):
            previous = converted[-1]
            previous["reasoning_content"] = _append_text(
                previous["reasoning_content"], entry["reasoning_content"]
            )
            previous["content"] = _append_text(previous["content"], entry["content"])
            previous["tool_calls"].extend(entry["tool_calls"])
        elif entry["role"] == "system" and converted and converted[-1]["role"] == "system":
            converted[-1]["content"] += "\n\n" + entry["content"]
        else:
            converted.append(entry)

    for entry in converted:
        entry.pop("_source_uuid", None)
        if entry.get("role") == "assistant" and not entry.get("tool_calls"):
            entry.pop("tool_calls", None)
    return converted


def convert_trajectory(input_path: Path) -> list[TrajectorySegment]:
    """Return one independent context segment per compact boundary, plus the tail."""
    segments: list[TrajectorySegment] = []
    start_compact_uuid: str | None = None
    raw_entries: list[dict[str, Any]] = []
    response_ids: list[str] = []
    entries_by_source_uuid: dict[str, list[dict[str, Any]]] = {}
    seen_source_uuids: set[str] = set()
    agent_tool_ids: set[str] = set()
    active_agent_ids: set[str] = set()
    pending_compaction_boundary: str | None = None
    pending_preserved_entries: list[dict[str, Any]] = []
    preserved_entries_after_summary: list[dict[str, Any]] = []
    source_reminder: str | None = None
    trajectory_date = "N/A"
    trajectory_model = "N/A"

    def append_raw_entry(entry: dict[str, Any], source_uuid: Any) -> None:
        if isinstance(source_uuid, str) and source_uuid:
            entry["_source_uuid"] = source_uuid
            entries_by_source_uuid.setdefault(source_uuid, []).append(entry)
        raw_entries.append(entry)

    def append_preserved_entries() -> None:
        nonlocal preserved_entries_after_summary
        if not preserved_entries_after_summary:
            return
        preserved_entries = copy.deepcopy(preserved_entries_after_summary)
        for entry in preserved_entries:
            if entry["role"] == "assistant":
                entry["weight"] = 0
        raw_entries.extend(preserved_entries)

        preserved_agent_ids: set[str] = set()
        preserved_result_ids: set[str] = set()
        for entry in preserved_entries_after_summary:
            if entry.get("role") == "assistant":
                for tool_call in entry.get("tool_calls", []):
                    function = tool_call.get("function")
                    if (
                        isinstance(function, dict)
                        and function.get("name") == "Agent"
                        and tool_call.get("id")
                    ):
                        preserved_agent_ids.add(str(tool_call["id"]))
            elif entry.get("role") == "tool" and entry.get("tool_call_id"):
                preserved_result_ids.add(str(entry["tool_call_id"]))

        agent_tool_ids.update(preserved_agent_ids)
        active_agent_ids.update(preserved_agent_ids - preserved_result_ids)
        preserved_entries_after_summary = []

    def save_segment(end_compact_uuid: str | None) -> None:
        segments.append(TrajectorySegment(
            trajectory_date=trajectory_date,
            trajectory_model=trajectory_model,
            messages=_normalize_messages(raw_entries),
            source_reminder=source_reminder,
            start_compact_uuid=start_compact_uuid,
            end_compact_uuid=end_compact_uuid,
            response_ids=tuple(response_ids),
        ))
        response_ids.clear()

    with input_path.open("r", encoding="utf-8-sig", errors="replace") as source:
        for line_number, raw_line in enumerate(source, 1):
            line = raw_line.strip()
            if not line or line.startswith("Warning:"):
                continue

            try:
                data = json.loads(line)
            except json.JSONDecodeError as exc:
                print(
                    f"Warning: skipping invalid JSON in {input_path}, "
                    f"line {line_number}: {exc}",
                    file=sys.stderr,
                )
                continue

            if not isinstance(data, dict):
                continue

            source_uuid = data.get("uuid")
            if isinstance(source_uuid, str) and source_uuid:
                seen_source_uuids.add(source_uuid)

            if trajectory_date == "N/A":
                timestamp = data.get("timestamp")
                if isinstance(timestamp, str) and timestamp:
                    trajectory_date = timestamp.split("T", 1)[0]

            message_type = data.get("type")
            if message_type == "system":
                if data.get("subtype") == "compact_boundary":
                    if pending_compaction_boundary:
                        raise ValueError("compact boundary has no summary before the next boundary")
                    if not data.get("uuid"):
                        raise ValueError("compact boundary has no UUID")
                    pending_compaction_boundary = str(data["uuid"])
                    pending_preserved_entries = []
                    compact_metadata = data.get("compactMetadata")
                    preserved_messages = (
                        compact_metadata.get("preservedMessages")
                        if isinstance(compact_metadata, dict)
                        else None
                    )
                    preserved_uuids = (
                        preserved_messages.get("uuids")
                        if isinstance(preserved_messages, dict)
                        else None
                    )
                    if isinstance(preserved_uuids, list):
                        for preserved_uuid in preserved_uuids:
                            if not isinstance(preserved_uuid, str):
                                continue
                            matched_entries = entries_by_source_uuid.get(
                                preserved_uuid
                            )
                            if matched_entries:
                                pending_preserved_entries.extend(matched_entries)
                            elif preserved_uuid not in seen_source_uuids:
                                print(
                                    "Warning: compact preserved message UUID "
                                    f"was not converted in {input_path}, line "
                                    f"{line_number}: {preserved_uuid}",
                                    file=sys.stderr,
                                )
                    save_segment(pending_compaction_boundary)
                    raw_entries.clear()
                    agent_tool_ids.clear()
                    active_agent_ids.clear()
                    source_reminder = None
                    start_compact_uuid = pending_compaction_boundary
                continue

            message = data.get("message")
            # 只排除客户端标记的错误和合成回复，正常回答也可能在解释 API Error。
            if message_type == "assistant" and isinstance(message, dict) and (
                data.get("isApiErrorMessage") or message.get("model") == "<synthetic>"
            ):
                continue
            if (
                pending_compaction_boundary
                and message_type == "user"
                and data.get("parentUuid") == pending_compaction_boundary
                and isinstance(message, dict)
            ):
                summary_content = message.get("content")
                has_summary = (
                    isinstance(summary_content, str)
                    and bool(summary_content.strip())
                ) or (
                    isinstance(summary_content, list)
                    and any(
                        isinstance(item, dict)
                        and item.get("type") == "text"
                        and isinstance(item.get("text"), str)
                        and bool(item["text"].strip())
                        for item in summary_content
                    )
                )
                if not has_summary:
                    raise ValueError("compact summary contains no text")
                preserved_entries_after_summary = pending_preserved_entries
                pending_compaction_boundary = None
                pending_preserved_entries = []

            if message_type == "attachment":
                attachment = data.get("attachment")
                if (
                    isinstance(attachment, dict)
                    and attachment.get("type") == "queued_command"
                ):
                    append_raw_entry(
                        {
                            "role": "user",
                            "content": _queued_command_user_text(attachment),
                        },
                        data.get("uuid"),
                    )
                    continue
                system_content = _attachment_system_text(attachment)
                if system_content is not None:
                    append_raw_entry(
                        {"role": "system", "content": system_content},
                        data.get("uuid"),
                    )
                continue

            if (
                trajectory_model == "N/A"
                and message_type == "assistant"
                and isinstance(message, dict)
            ):
                model = message.get("model")
                if isinstance(model, str) and model.strip():
                    trajectory_model = model.strip()

            if active_agent_ids:
                message = data.get("message") or {}
                matched_ids = (
                    _matching_agent_results(message.get("content"), active_agent_ids)
                    if message_type == "user"
                    else set()
                )
                if not matched_ids:
                    continue
                active_agent_ids.difference_update(matched_ids)

            if message_type == "assistant":
                message = data.get("message") or {}
                if message.get("id") and (not response_ids or message["id"] != response_ids[-1]):
                    response_ids.append(message["id"])
                content = message.get("content")
                if not isinstance(content, list):
                    content = []

                reasoning_parts: list[str] = []
                text_parts: list[str] = []
                tool_calls: list[dict[str, Any]] = []

                for item in content:
                    if not isinstance(item, dict):
                        continue
                    item_type = item.get("type")
                    if item_type == "thinking":
                        thinking = item.get("thinking")
                        if isinstance(thinking, str) and thinking:
                            reasoning_parts.append(thinking)
                    elif item_type == "text":
                        text = item.get("text")
                        if isinstance(text, str) and text:
                            text_parts.append(text)
                    elif item_type == "tool_use":
                        tool_id = item.get("id")
                        tool_name = item.get("name")
                        tool_calls.append(
                            {
                                "id": tool_id,
                                "type": "function",
                                "function": {
                                    "name": tool_name,
                                    "arguments": _json_text(item.get("input")),
                                },
                            }
                        )
                        if tool_name == "Agent" and tool_id:
                            tool_id = str(tool_id)
                            agent_tool_ids.add(tool_id)
                            active_agent_ids.add(tool_id)

                append_raw_entry(
                    {
                        "role": "assistant",
                        "reasoning_content": "\n\n".join(reasoning_parts),
                        "content": "\n\n".join(text_parts),
                        "tool_calls": tool_calls,
                    },
                    data.get("uuid"),
                )

            elif message_type == "user":
                message = data.get("message") or {}
                content = message.get("content")
                if isinstance(content, str):
                    if not raw_entries and source_reminder is None:
                        source_reminder, content = _extract_system_reminder(content)
                    if content:
                        append_raw_entry(
                            {"role": "user", "content": content},
                            data.get("uuid"),
                        )
                    append_preserved_entries()
                    continue
                if not isinstance(content, list):
                    continue

                user_text_parts: list[str] = []

                def flush_user_text() -> None:
                    if user_text_parts:
                        append_raw_entry(
                            {
                                "role": "user",
                                "content": "\n\n".join(user_text_parts),
                            },
                            data.get("uuid"),
                        )
                        user_text_parts.clear()

                for item in content:
                    if not isinstance(item, dict):
                        continue
                    item_type = item.get("type")
                    if item_type == "text":
                        text = item.get("text")
                        if isinstance(text, str) and text:
                            if (
                                not raw_entries
                                and not user_text_parts
                                and source_reminder is None
                            ):
                                source_reminder, text = _extract_system_reminder(text)
                            if text:
                                user_text_parts.append(text)
                    elif item_type == "tool_result":
                        flush_user_text()
                        append_raw_entry(
                            {
                                "role": "tool",
                                "tool_call_id": item.get("tool_use_id"),
                                "content": _tool_result_text(item.get("content", "")),
                            },
                            data.get("uuid"),
                        )
                flush_user_text()
                append_preserved_entries()

    if pending_compaction_boundary:
        raise ValueError("compact boundary has no matching user summary")
    save_segment(None)
    # The first assistant may occur after an early boundary.
    for segment in segments:
        segment.trajectory_date = trajectory_date
        segment.trajectory_model = trajectory_model
    return segments


_TOOL_RESULT_TRUNCATED_MARKER = "more characters truncated; rerun with narrower args if need"


def ensure_record_uuid(record: dict[str, Any]) -> None:
    meta = record["meta_info"]
    unique = meta["unique_info"]
    if "uuid" not in unique:
        key = "cc|" + "|".join(str(meta[name]) for name in (
            "task_id", "session_id", "branch", "context_window"))
        unique["uuid"] = str(uuid.uuid5(uuid.NAMESPACE_URL, key))


def _is_substantive_text(text: str) -> bool:
    return any(unicodedata.category(char)[0] not in "PZSC" for char in text)


def classify_segments(segments: list[TrajectorySegment]) -> list[str | None]:
    valid = [any(m["role"] == "assistant" for m in segment.messages) for segment in segments]
    complete = [any(
        message["role"] == "assistant" and (message.get("content") or "").strip()
        and not message.get("tool_calls") for message in segment.messages
    ) for segment in segments]
    any_complete = any(ok and finished for ok, finished in zip(valid, complete))
    tool_truncated = any(
        message["role"] == "tool" and _TOOL_RESULT_TRUNCATED_MARKER in (message.get("content") or "")
        for segment in segments for message in segment.messages
    )
    compacted = len(segments) > 1
    tracks = []
    for index, segment in enumerate(segments):
        if not valid[index]:
            tracks.append(None)
            continue
        assistants = [message for message in segment.messages if message["role"] == "assistant"]
        all_masked = all(message.get("weight") == 0 for message in assistants)
        incomplete = not (any_complete if compacted else complete[index])
        last = assistants[-1]
        last_incomplete = bool(last.get("tool_calls")) or not _is_substantive_text(last.get("content") or "")
        substantive = any(not message.get("tool_calls") and message.get("weight") != 0
                          and _is_substantive_text(message.get("content") or "") for message in assistants)
        tracks.append("truncated" if tool_truncated or incomplete or all_masked
                      else "l1" if last_incomplete and substantive
                      else "fold" if compacted else "main")
    return tracks


def find_trajectories(task_dir: Path) -> list[Path]:
    project_dir = task_dir / PROJECT_DIR
    if not project_dir.is_dir():
        return []

    return sorted(path for path in project_dir.glob("*.jsonl") if path.is_file())


def select_trajectory(
    candidates: list[Path],
    evaluator_results: list[tuple[str, dict[str, Any]]],
    evaluator_root: Path | None = None,
) -> Path:
    if evaluator_root is not None:
        return _select_trajectory_by_evaluation(candidates, evaluator_results)

    task_dir = candidates[0].parents[2]
    stats_path = task_dir / "logs" / "traj_stats_result.json"
    stats_session = None
    if stats_path.is_file():
        stats = json.loads(stats_path.read_text(encoding="utf-8"))
        main_sessions = {
            Path(agent["trajectory"]).stem
            for agent in stats["agents"]
            if agent.get("agent") == "main" and agent.get("trajectory")
        }
        if len(main_sessions) > 1:
            raise ValueError(f"Multiple main sessions in {stats_path}")
        stats_session = next(iter(main_sessions), None)

    log_path = task_dir / "logs" / f"{task_dir.name}.log"
    log_session = None
    if log_path.is_file():
        current_agent = None
        for line in log_path.read_text(encoding="utf-8").splitlines():
            if "ClaudeSDKClient connected:" in line:
                match = re.search(r"\bagent=(\S+)", line)
                current_agent = match.group(1) if match else None
            elif current_agent == "main" and _CLAUDECODE_INIT_MARKER in line:
                init = ast.literal_eval(line.partition(_CLAUDECODE_INIT_MARKER)[2].strip())
                log_session = init["session_id"]

    if stats_session and log_session and stats_session != log_session:
        raise ValueError(f"Main session mismatch between {stats_path} and {log_path}")
    main_session = log_session or stats_session
    if main_session:
        matches = [path for path in candidates if path.stem == main_session]
        if len(matches) != 1:
            raise ValueError(f"Main session {main_session} missing or ambiguous in {task_dir}")
        return matches[0]

    return _select_trajectory_by_evaluation(candidates, evaluator_results)


def _select_trajectory_by_evaluation(
    candidates: list[Path],
    evaluator_results: list[tuple[str, dict[str, Any]]],
) -> Path:
    def selection_key(path: Path) -> tuple[int, int, int, str]:
        matched_indices: list[int] = []
        if evaluator_results:
            segments = convert_trajectory(path)
            assistant_contents = [
                _normalize_match_text(str(item.get("content", "")))
                for segment in segments
                for item in segment.messages
                if item.get("role") == "assistant" and not item.get("tool_calls")
            ]
            for index, (logged_reply, _) in enumerate(evaluator_results):
                normalized_reply = _normalize_match_text(logged_reply)
                if any(
                    content and content in normalized_reply
                    for content in assistant_contents
                ):
                    matched_indices.append(index)

        return (
            len(matched_indices),
            max(matched_indices, default=-1),
            path.stat().st_size,
            path.name,
        )

    return max(candidates, key=selection_key)


def find_run_log(task_dir: Path) -> Path | None:
    for relative_path in (Path("workdir") / "run.log", Path("run.log")):
        candidate = task_dir / relative_path
        if candidate.is_file():
            return candidate
    return None


def find_evaluator_log(evaluator_root: Path, task_name: str) -> Path | None:
    return find_run_log(evaluator_root / task_name)


def _parse_evaluator_mapping(text: str) -> dict[str, Any] | None:
    start = text.find("{")
    if start < 0:
        return None

    depth = 0
    quote: str | None = None
    escaped = False
    end = None
    for index in range(start, len(text)):
        char = text[index]
        if quote is not None:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                quote = None
            continue
        if char in {'"', "'"}:
            quote = char
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                end = index + 1
                break

    if end is None:
        return None
    block = text[start:end]
    for parser in (json.loads, ast.literal_eval):
        try:
            parsed = parser(block)
        except (ValueError, SyntaxError, json.JSONDecodeError):
            continue
        if isinstance(parsed, dict):
            return parsed
    return None


def _normalize_skills(value: Any) -> list[str]:
    if not isinstance(value, (list, tuple)):
        return []
    normalized: list[str] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, str):
            continue
        name = item.strip()
        if not name or name in seen:
            continue
        seen.add(name)
        normalized.append(name)
    return normalized


def extract_task_skills(log_path: Path | None, session_id: str) -> list[str]:
    if log_path is None:
        return []

    fallback: list[str] | None = None
    try:
        with log_path.open("r", encoding="utf-8", errors="replace") as log:
            for line in log:
                marker_index = line.find(_CLAUDECODE_INIT_MARKER)
                if marker_index < 0:
                    continue
                init_data = _parse_evaluator_mapping(
                    line[marker_index + len(_CLAUDECODE_INIT_MARKER):]
                )
                if not isinstance(init_data, dict) or "skills" not in init_data:
                    continue
                skills = _normalize_skills(init_data.get("skills"))
                if str(init_data.get("session_id", "")) == session_id:
                    return skills

                cwd = str(init_data.get("cwd", "")).replace("\\", "/").rstrip("/")
                if fallback is None and cwd.endswith("/.claude/workspace"):
                    fallback = skills
    except OSError:
        return []
    return fallback if fallback is not None else []


def _extract_logged_assistant_reply(
    text: str,
    assistant_match: re.Match[str],
    evaluator_start: int,
) -> str:
    start = assistant_match.end()
    next_log_entry = _LOG_ENTRY_START.search(text, start, evaluator_start)
    end = next_log_entry.start() if next_log_entry else evaluator_start
    return text[start:end].strip()


def _normalize_match_text(text: str) -> str:
    normalized = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    return "\n".join(line.rstrip() for line in normalized.split("\n"))


def extract_evaluator_results(
    log_path: Path,
) -> tuple[list[tuple[str, dict[str, Any]]], int, int]:
    try:
        text = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return [], 1, 0

    evaluator_matches = list(_EVALUATOR_MARKER.finditer(text))
    assistant_matches = list(_ASSISTANT_LOG_MARKER.finditer(text))
    results: list[tuple[str, dict[str, Any]]] = []
    parse_errors = 0
    assistant_reply_errors = 0
    for index, evaluator_match in enumerate(evaluator_matches):
        segment_end = (
            evaluator_matches[index + 1].start()
            if index + 1 < len(evaluator_matches)
            else len(text)
        )
        parsed = _parse_evaluator_mapping(text[evaluator_match.end():segment_end])
        if parsed is None:
            parse_errors += 1
            continue

        assistant_match = next(
            (
                candidate
                for candidate in reversed(assistant_matches)
                if candidate.start() < evaluator_match.start()
            ),
            None,
        )
        if assistant_match is None:
            assistant_reply_errors += 1
            continue
        assistant_reply = _extract_logged_assistant_reply(
            text, assistant_match, evaluator_match.start()
        )
        if not assistant_reply:
            assistant_reply_errors += 1
            continue
        results.append((assistant_reply, parsed))
    return results, parse_errors, assistant_reply_errors


def _build_eval_rubrics_list(
    trajectory: list[dict[str, Any]],
    evaluator_results: list[tuple[str, dict[str, Any]]],
) -> list[dict[str, Any] | None]:
    assistant_contents = [
        _normalize_match_text(str(item.get("content", "")))
        for item in trajectory
        if item.get("role") == "assistant" and not item.get("tool_calls")
    ]
    eval_rubrics_list: list[dict[str, Any] | None] = [None] * len(
        assistant_contents
    )

    for logged_reply, result in evaluator_results:
        normalized_reply = _normalize_match_text(logged_reply)
        matching_indices = [
            index
            for index, content in enumerate(assistant_contents)
            if content and content in normalized_reply
        ]
        if not matching_indices:
            continue
        target_index = max(
            matching_indices,
            key=lambda index: (
                eval_rubrics_list[index] is None,
                normalized_reply == assistant_contents[index],
                normalized_reply.endswith(assistant_contents[index]),
                len(assistant_contents[index]),
                -index,
            ),
        )
        eval_rubrics_list[target_index] = result
    return eval_rubrics_list


def _determine_eval_level(
    trajectory: list[dict[str, Any]],
    eval_rubrics_list: list[dict[str, Any] | None],
) -> str:
    available_results = [
        result for result in eval_rubrics_list if result is not None
    ]
    if available_results:
        last_score = available_results[-1].get("completion")
        if (
            isinstance(last_score, (int, float))
            and not isinstance(last_score, bool)
            and last_score == 1.0
        ):
            return "L3"
        if (
            isinstance(last_score, (int, float))
            and not isinstance(last_score, bool)
            and last_score >= 0.5
        ):
            return "L2"
        return "L1.5"

    tool_call_count = sum(
        len(item.get("tool_calls") or [])
        for item in trajectory
        if item.get("role") == "assistant"
    )
    last_message = trajectory[-1] if trajectory else {}
    last_content = last_message.get("content")
    if (
        tool_call_count >= 3
        and last_message.get("role") == "assistant"
        and not last_message.get("tool_calls")
        and isinstance(last_content, str)
        and bool(last_content.strip())
    ):
        return "L1"
    return "L0"

def build_record(
    task_name: str,
    trajectory_path: Path,
    system_prompt: str,
    tool_definitions: list[dict[str, Any]],
    skills: list[str],
    evaluator_results: list[tuple[str, dict[str, Any]]],
    args: argparse.Namespace,
    segment: TrajectorySegment,
    segment_index: int,
    segment_count: int,
) -> tuple[dict[str, Any], dict[str, int]]:
    trajectory_date = segment.trajectory_date
    trajectory_model = segment.trajectory_model
    trajectory = segment.messages
    source_reminder = segment.source_reminder
    if not trajectory:
        raise ValueError("trajectory contains no convertible messages")
    if trajectory[0].get("role") != "user":
        raise ValueError("first convertible message is not a user message")

    assistant_count = sum(item.get("role") == "assistant" for item in trajectory)
    user_rounds = sum(item.get("role") == "user" for item in trajectory)
    tool_count = sum(item.get("role") == "tool" for item in trajectory)
    eval_rubrics_list = _build_eval_rubrics_list(trajectory, evaluator_results)
    level = _determine_eval_level(trajectory, eval_rubrics_list)
    if assistant_count < args.min_assistant_rounds:
        raise ValueError(
            f"assistant rounds {assistant_count} < minimum {args.min_assistant_rounds}"
        )

    original_query = _json_text(trajectory[0].get("content", ""))
    reminder = source_reminder or (
        ""
        if segment.start_compact_uuid is not None
        else _FALLBACK_SYSTEM_REMINDER.replace(
            "{{TRAJECTORY_DATE}}", trajectory_date
        )
    )
    messages = [
        {
            "role": "system",
            "content": system_prompt.replace(
                "{{TRAJECTORY_DATE}}", trajectory_date
            ).replace("{{TRAJECTORY_MODEL}}", trajectory_model),
        },
        {
            "role": "user",
            "content": reminder + original_query,
        },
        *trajectory[1:],
    ]

    info = {
        "number_of_turns": len(trajectory),
        "rounds": user_rounds,
        "tool_num": tool_count,
        "assistant_num": assistant_count,
    }
    metadata = {
        "task_id": str(task_name),
        "session_id": trajectory_path.stem,
        "branch": 1,
        "context_window": segment_index,
        "context_windows": segment_count,
        "teacher": args.teacher or trajectory_model,
        "query_source": args.query_source,
        "response_generate_time": args.response_generate_time or trajectory_date,
        "response_update_time": args.response_update_time or trajectory_date,
        "owner": args.owner,
        "language": args.language or _detect_language(original_query),
        "category": args.category,
        "rounds": user_rounds or 1,
        "unique_info": {
            "task": task_name,
            "path": str(trajectory_path.resolve()),
            "is_skill": True,
            "compact_segment": {
                "index": segment_index,
                "count": segment_count,
                "start_compact_uuid": segment.start_compact_uuid,
                "end_compact_uuid": segment.end_compact_uuid,
            },
            "eval_result": {
                "eval_rubrics_list": eval_rubrics_list,
                "level": level,
            },
            "info": info,
        },
    }
    if segment.end_compact_uuid is not None:
        metadata["unique_info"]["is_compact"] = True
    record = {
        "meta_info": metadata,
        "messages": messages,
        "tools": build_tools_for_skills(tool_definitions, skills),
        "version": "2.1.0",
    }
    ensure_record_uuid(record)
    return record, info


def load_system_prompt(path: str | None) -> str:
    if not path:
        path = str(Path(__file__).with_name("claudecode_system_prompt.txt"))
    return Path(path).read_text(encoding="utf-8-sig")


def load_tools() -> list[dict[str, Any]]:
    path = Path(__file__).with_name("claudecode_tools.json")
    tool_definitions = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(tool_definitions, list):
        raise ValueError(f"tools file must contain a JSON array: {path}")
    return tool_definitions


def build_tools_for_skills(
    base_tool_definitions: list[dict[str, Any]], _skills: list[str]
) -> list[dict[str, Any]]:
    return copy.deepcopy(base_tool_definitions)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Convert Claude Code task output folders to one PanguML 2.1 JSONL."
    )
    parser.add_argument("input_root", help="Root whose immediate children are task folders")
    parser.add_argument("output_jsonl", help="Combined output JSONL path")
    parser.add_argument(
        "--evaluator-root",
        help="Root whose task folders contain workdir/run.log or run.log",
    )
    parser.add_argument(
        "--system-prompt-file",
        help="UTF-8 prompt template; supports {{TRAJECTORY_DATE}} and {{TRAJECTORY_MODEL}}",
    )
    parser.add_argument(
        "--teacher",
        default=None,
        help="Default: model extracted from the assistant trajectory message",
    )
    parser.add_argument("--query-source", default="synthesized")
    parser.add_argument("--owner", default="00809874")
    parser.add_argument(
        "--language",
        help="Language code override (default: inferred from the first user message)",
    )
    parser.add_argument("--category", default="agent")
    parser.add_argument(
        "--response-generate-time",
        default=None,
        help="Default: date extracted from the trajectory timestamp",
    )
    parser.add_argument(
        "--response-update-time",
        default=None,
        help="Default: date extracted from the trajectory timestamp",
    )
    parser.add_argument(
        "--min-assistant-rounds",
        type=int,
        default=0,
        help="Reject segments below this assistant count (default: 0)",
    )

    parser.add_argument(
        "--rules-dir",
        help="Rejected trajectories root (default: <output parent>/rules)",
    )
    parser.add_argument(
        "--filter-stats-json",
        help="Filter statistics JSON (default: <output stem>_filter_stats.json)",
    )

    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Replace output_jsonl if it already exists",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    input_root = Path(args.input_root).resolve()
    output_path = Path(args.output_jsonl).resolve()
    track_paths = {
        "fold": output_path.with_name(output_path.stem + "_fold.jsonl"),
        "l1": output_path.with_name(output_path.stem + "_l1.jsonl"),
        "truncated": output_path.with_name(output_path.stem + "_truncated.jsonl"),
    }
    evaluator_root = (
        Path(args.evaluator_root).resolve() if args.evaluator_root else None
    )

    rules_dir = (
        Path(args.rules_dir).resolve()
        if args.rules_dir
        else output_path.parent / "rules"
    )
    filter_stats_path = (
        Path(args.filter_stats_json).resolve()
        if args.filter_stats_json
        else output_path.with_name(f"{output_path.stem}_filter_stats.json")
    )

    if not input_root.is_dir():
        print(f"Input root does not exist: {input_root}", file=sys.stderr)
        return 2
    if evaluator_root is not None and not evaluator_root.is_dir():
        print(f"Evaluator root does not exist: {evaluator_root}", file=sys.stderr)
        return 2
    if any(path.exists() for path in [output_path, *track_paths.values()]) and not args.overwrite:
        print(f"Output already exists; use --overwrite: {output_path}", file=sys.stderr)
        return 2
    if args.min_assistant_rounds < 0:
        print("--min-assistant-rounds must be >= 0", file=sys.stderr)
        return 2
    output_paths = {output_path, *track_paths.values()}
    if filter_stats_path in output_paths:
        print("--filter-stats-json must differ from trajectory outputs", file=sys.stderr)
        return 2
    if rules_dir in output_paths | {filter_stats_path}:
        print("--rules-dir must be a directory distinct from output files", file=sys.stderr)
        return 2

    system_prompt = load_system_prompt(args.system_prompt_file)
    tool_definitions = load_tools()
    task_dirs = sorted(path for path in input_root.iterdir() if path.is_dir())
    output_path.parent.mkdir(parents=True, exist_ok=True)
    filter_stats = _new_filter_stats()

    summary = {
        "task_directories": len(task_dirs),
        "converted": 0,
        "converted_tasks": 0,
        "compact_boundaries": 0,
        "written": 0,
        "filtered": 0,
        "missing_trajectory": 0,
        "multiple_sessions": 0,
        "conversion_errors": 0,
        "evaluator_logs_found": 0,
        "missing_evaluator_logs": 0,
        "evaluator_parse_errors": 0,
        "evaluator_reply_extraction_errors": 0,
        "evaluator_results": 0,
        "missing_evaluator_results": 0,
        "unmatched_evaluator_results": 0,
        "assistant_rounds": 0,
        "tool_results": 0,
        "filter": filter_stats,
        "tracks": {"main": 0, "fold": 0, "l1": 0, "truncated": 0},
        "dropped_segments": 0,
    }
    errors: list[tuple[str, str]] = []
    error_details: list[dict[str, Any]] = []
    task_statuses: dict[str, str] = {}
    track_temporary_paths: dict[str, Path] = {}
    temporary_path: Path | None = None
    filter_stats_temporary_path: Path | None = None
    rule_output_paths = {
        rule: rules_dir / rule / output_path.name for rule in _FILTER_RULES
    }
    rule_writers: dict[str, Any] = {}
    rule_temporary_paths: dict[str, Path] = {}

    def get_rule_writer(rule: str) -> Any:
        writer = rule_writers.get(rule)
        if writer is not None:
            return writer

        target = rule_output_paths[rule]
        target.parent.mkdir(parents=True, exist_ok=True)
        writer = tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            dir=target.parent,
            prefix=target.name + ".",
            suffix=".tmp",
            delete=False,
        )
        rule_writers[rule] = writer
        rule_temporary_paths[rule] = Path(writer.name)
        return writer


    try:
        with ExitStack() as stack, tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            dir=output_path.parent,
            prefix=output_path.name + ".",
            suffix=".tmp",
            delete=False,
        ) as output:
            temporary_path = Path(output.name)
            track_outputs = {"main": output}
            for track, target in track_paths.items():
                writer = stack.enter_context(tempfile.NamedTemporaryFile(
                    "w", encoding="utf-8", dir=target.parent,
                    prefix=target.name + ".", suffix=".tmp", delete=False,
                ))
                track_outputs[track] = writer
                track_temporary_paths[track] = Path(writer.name)
            for task_dir in task_dirs:
                task_statuses[task_dir.name] = "processed"
                trajectory_candidates = find_trajectories(task_dir)
                if not trajectory_candidates:
                    summary["missing_trajectory"] += 1
                    task_statuses[task_dir.name] = "missing"
                    continue
                if len(trajectory_candidates) > 1:
                    summary["multiple_sessions"] += 1

                evaluator_results: list[tuple[str, dict[str, Any]]] = []
                evaluator_log: Path | None = None
                if evaluator_root is not None:
                    evaluator_log = find_evaluator_log(evaluator_root, task_dir.name)
                    if evaluator_log is None:
                        summary["missing_evaluator_logs"] += 1
                    else:
                        summary["evaluator_logs_found"] += 1
                        (
                            evaluator_results,
                            parse_errors,
                            assistant_reply_errors,
                        ) = extract_evaluator_results(evaluator_log)
                        summary["evaluator_parse_errors"] += parse_errors
                        summary["evaluator_reply_extraction_errors"] += (
                            assistant_reply_errors
                        )
                try:
                    trajectory_path = select_trajectory(
                        trajectory_candidates, evaluator_results, evaluator_root
                    )
                except Exception as exc:
                    summary["conversion_errors"] += 1
                    errors.append((task_dir.name, str(exc)))
                    error_details.append({"task": task_dir.name, "segment": None, "message": str(exc)})
                    continue
                skill_log = find_run_log(task_dir) or evaluator_log
                task_skills = extract_task_skills(skill_log, trajectory_path.stem)
                try:
                    segments = convert_trajectory(trajectory_path)
                except Exception as exc:
                    summary["conversion_errors"] += 1
                    errors.append((task_dir.name, str(exc)))
                    error_details.append({"task": task_dir.name, "segment": None, "message": str(exc)})
                    continue

                summary["compact_boundaries"] += len(segments) - 1
                segment_tracks = classify_segments(segments)
                successful_segments = 0
                task_trajectory = [item for segment in segments for item in segment.messages]
                # Match each logged evaluation independently across the whole task,
                # so a result in the tail is not counted as unmatched in every prefix.
                summary["unmatched_evaluator_results"] += sum(
                    not any(item is not None for item in _build_eval_rubrics_list(
                        task_trajectory, [evaluation]
                    ))
                    for evaluation in evaluator_results
                )
                for segment_index, segment in enumerate(segments, 1):
                    track = segment_tracks[segment_index - 1]
                    if track is None:
                        summary["dropped_segments"] += 1
                        continue
                    try:
                        record, info = build_record(
                            task_dir.name,
                            trajectory_path,
                            system_prompt,
                            tool_definitions,
                            task_skills,
                            evaluator_results,
                            args,
                            segment,
                            segment_index,
                            len(segments),
                        )
                    except Exception as exc:
                        summary["conversion_errors"] += 1
                        errors.append((f"{task_dir.name} segment {segment_index}", str(exc)))
                        error_details.append({"task": task_dir.name, "segment": segment_index, "message": str(exc)})
                        continue
                    successful_segments += 1
                    summary["converted"] += 1
                    summary["assistant_rounds"] += info["assistant_num"]
                    summary["tool_results"] += info["tool_num"]
                    eval_list = record["meta_info"]["unique_info"]["eval_result"][
                        "eval_rubrics_list"
                    ]
                    filled_eval_results = sum(
                        item is not None for item in eval_list
                    )
                    summary["evaluator_results"] += filled_eval_results
                    summary["missing_evaluator_results"] += sum(
                        item is None for item in eval_list
                    )

                    hits, has_tools_schema = _filter_converted_trajectory(record)
                    filtered = False
                    if track != "truncated":
                        filtered = _update_filter_stats(filter_stats, hits, has_tools_schema)
                    serialized_record = json.dumps(
                        record, ensure_ascii=False, separators=(",", ":")
                    )
                    for rule, count in hits.items():
                        if count <= 0 or track == "truncated":
                            continue
                        get_rule_writer(rule).write(serialized_record + "\n")

                    if filtered:
                        summary["filtered"] += 1
                        continue

                    track_outputs[track].write(serialized_record + "\n")
                    summary["tracks"][track] += 1
                    if track != "truncated":
                        summary["written"] += 1

                if successful_segments == sum(track is not None for track in segment_tracks):
                    summary["converted_tasks"] += 1

        for writer in rule_writers.values():
            writer.close()

        filter_summary = {
            "input_root": str(input_root),
            "output_jsonl": str(output_path),
            "rules_dir": str(rules_dir),
            "filter": filter_stats,
            "summary": summary,
            "errors": error_details,
            "tasks": task_statuses,
            "rule_outputs": {
                rule: (
                    str(path)
                    if filter_stats["rules"][rule]["hit_trajectories"] > 0
                    else None
                )
                for rule, path in rule_output_paths.items()
            },
        }
        filter_stats_path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            dir=filter_stats_path.parent,
            prefix=filter_stats_path.name + ".",
            suffix=".tmp",
            delete=False,
        ) as stats_output:
            filter_stats_temporary_path = Path(stats_output.name)
            json.dump(filter_summary, stats_output, ensure_ascii=False, indent=2)
            stats_output.write("\n")

        os.replace(temporary_path, output_path)
        temporary_path = None
        for track, target in track_paths.items():
            os.replace(track_temporary_paths[track], target)
        track_temporary_paths.clear()
        for rule, target in rule_output_paths.items():
            rule_temporary_path = rule_temporary_paths.get(rule)
            if rule_temporary_path is not None:
                os.replace(rule_temporary_path, target)
            elif target.exists():
                target.unlink()
        os.replace(filter_stats_temporary_path, filter_stats_path)
        filter_stats_temporary_path = None
    finally:
        for path in track_temporary_paths.values():
            if path.exists():
                path.unlink()
        for writer in rule_writers.values():
            if not writer.closed:
                writer.close()
        if temporary_path is not None and temporary_path.exists():
            temporary_path.unlink()
        for path in rule_temporary_paths.values():
            if path.exists():
                path.unlink()
        if (
            filter_stats_temporary_path is not None
            and filter_stats_temporary_path.exists()
        ):
            filter_stats_temporary_path.unlink()

    print(f"Output: {output_path}")
    print(f"Rules: {rules_dir}")
    print(f"Filter stats: {filter_stats_path}")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    for task_name, message in errors:
        print(f"ERROR {task_name}: {message}", file=sys.stderr)

    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
