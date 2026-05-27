#!/usr/bin/env python3
"""
MVP Alteryx .yxmd to Power Query converter.

This is intentionally conservative:
- Parse the .yxmd XML into tools and connections.
- Convert common tools with deterministic rules.
- Emit TODO comments and AI prompts for tools/expressions that need review.

Usage:
    python alteryx2pq.py input.yxmd --out output.pq --report report.md
"""

from __future__ import annotations

import argparse
import html
import json
import re
import textwrap
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass
class Tool:
    id: str
    plugin: str
    kind: str
    xml: ET.Element
    config: dict[str, Any] = field(default_factory=dict)


@dataclass
class Connection:
    source_tool_id: str
    source_anchor: str
    target_tool_id: str
    target_anchor: str


@dataclass
class ConversionResult:
    step_name: str
    m_code: str
    status: str
    notes: list[str] = field(default_factory=list)
    ai_prompts: list[str] = field(default_factory=list)


def local_name(tag: str) -> str:
    return tag.split("}", 1)[-1]


def find_first_text(root: ET.Element, names: list[str]) -> str | None:
    wanted = set(names)
    for elem in root.iter():
        if local_name(elem.tag) in wanted and elem.text:
            return elem.text.strip()
    return None


def extract_tool_kind(plugin: str) -> str:
    raw = plugin.split(".")[-1]
    raw = raw.replace("Gui", "").replace("Plugin", "")
    return raw


def parse_yxmd(path: Path) -> tuple[dict[str, Tool], list[Connection]]:
    tree = ET.parse(path)
    root = tree.getroot()

    tools: dict[str, Tool] = {}
    for node in root.iter():
        if local_name(node.tag) != "Node":
            continue
        tool_id = node.attrib.get("ToolID") or node.attrib.get("ToolId")
        plugin = node.attrib.get("Plugin", "")
        if not tool_id:
            continue
        kind = extract_tool_kind(plugin)
        tools[tool_id] = Tool(
            id=tool_id,
            plugin=plugin,
            kind=kind,
            xml=node,
            config=extract_config(node),
        )

    connections: list[Connection] = []
    for conn in root.iter():
        if local_name(conn.tag) != "Connection":
            continue
        origin = None
        destination = None
        for child in conn:
            child_name = local_name(child.tag)
            if child_name == "Origin":
                origin = child
            elif child_name == "Destination":
                destination = child
        if origin is None or destination is None:
            continue
        source_tool_id = origin.attrib.get("ToolID") or origin.attrib.get("ToolId")
        target_tool_id = destination.attrib.get("ToolID") or destination.attrib.get("ToolId")
        if source_tool_id and target_tool_id:
            connections.append(
                Connection(
                    source_tool_id=source_tool_id,
                    source_anchor=origin.attrib.get("Connection", "Output"),
                    target_tool_id=target_tool_id,
                    target_anchor=destination.attrib.get("Connection", "Input"),
                )
            )

    return tools, connections


def extract_config(node: ET.Element) -> dict[str, Any]:
    config: dict[str, Any] = {}

    file_text = find_first_text(node, ["File", "FileName", "ConnectionString"])
    if file_text:
        config["source"] = file_text

    query_text = find_first_text(node, ["Query"])
    if query_text:
        config["query"] = query_text

    expressions: list[dict[str, str]] = []
    for elem in node.iter():
        if local_name(elem.tag) not in {"Expression", "Formula"}:
            continue
        expression = (elem.text or elem.attrib.get("expression") or "").strip()
        if not expression:
            continue
        field_name = (
            elem.attrib.get("field")
            or elem.attrib.get("Field")
            or elem.attrib.get("fieldName")
            or elem.attrib.get("OutputField")
            or "NewColumn"
        )
        expressions.append({"field": field_name, "expression": expression})
    if expressions:
        config["expressions"] = expressions

    selected_columns: list[str] = []
    renamed_columns: dict[str, str] = {}
    typed_columns: dict[str, str] = {}
    for elem in node.iter():
        if local_name(elem.tag) not in {"SelectField", "Field"}:
            continue
        name = elem.attrib.get("field") or elem.attrib.get("name") or elem.attrib.get("Name")
        if not name:
            continue
        selected = elem.attrib.get("selected") or elem.attrib.get("Selected")
        if selected is None or selected.lower() == "true":
            selected_columns.append(name)
        rename = elem.attrib.get("rename") or elem.attrib.get("Rename")
        if rename and rename != name:
            renamed_columns[name] = rename
        field_type = elem.attrib.get("type") or elem.attrib.get("Type")
        if field_type:
            typed_columns[rename or name] = field_type
    if selected_columns:
        config["selected_columns"] = selected_columns
    if renamed_columns:
        config["renamed_columns"] = renamed_columns
    if typed_columns:
        config["typed_columns"] = typed_columns

    return config


def sanitize_step_name(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_]+", "_", value).strip("_")
    if not cleaned:
        cleaned = "Step"
    if cleaned[0].isdigit():
        cleaned = f"Step_{cleaned}"
    return cleaned


def m_string(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


def m_identifier(column_name: str) -> str:
    escaped = column_name.replace('"', '""')
    return f'#{m_string(escaped)}'


def step_ref(step_name: str) -> str:
    return f'#{m_string(step_name)}'


def get_input_step(tool: Tool, incoming: dict[str, list[Connection]], step_names: dict[str, str]) -> str:
    conns = incoming.get(tool.id, [])
    if not conns:
        return "Source"
    return step_ref(step_names.get(conns[0].source_tool_id, f"Tool_{conns[0].source_tool_id}"))


def convert_alteryx_expression_basic(expr: str) -> tuple[str, list[str]]:
    notes: list[str] = []
    converted = html.unescape(expr).strip()

    replacements = [
        (r"\bAND\b", "and"),
        (r"\bOR\b", "or"),
        (r"\bNOT\b", "not"),
        (r"\bENDIF\b", ""),
        (r"\bTHEN\b", "then"),
        (r"\bELSE\b", "else"),
        (r"\bIF\b", "if"),
        (r"(?<![<>=!])=(?!=)", "="),
        (r"\bIsNull\s*\(", "Value.IsNull("),
        (r"\bToNumber\s*\(", "Number.From("),
        (r"\bToString\s*\(", "Text.From("),
        (r"\bContains\s*\(", "Text.Contains("),
    ]
    for pattern, repl in replacements:
        converted = re.sub(pattern, repl, converted, flags=re.IGNORECASE)

    converted = re.sub(r"\[([^\]]+)\]", lambda m: f"[{m.group(1)}]", converted)

    unsupported_markers = ["REGEX_", "DateTimeParse", "DateTimeFormat", "MultiRow", "FindString"]
    if any(marker.lower() in expr.lower() for marker in unsupported_markers):
        notes.append("Expression uses functions that should be translated or reviewed by AI.")

    return converted, notes


def formula_prompt(tool: Tool, expression: str, target_column: str) -> str:
    return textwrap.dedent(
        f"""
        You are translating one Alteryx Formula expression into Power Query M.

        Return only a valid Power Query M expression. Do not include markdown.

        Target column:
        {target_column}

        Alteryx expression:
        {expression}

        Requirements:
        - Use Power Query M syntax.
        - Use row field references like [ColumnName].
        - Preserve null behavior as closely as possible.
        - If an Alteryx function has no exact equivalent, use the closest M expression and add a short inline M comment.
        """
    ).strip()


def refactor_prompt(m_code: str) -> str:
    return textwrap.dedent(
        f"""
        You are refactoring Power Query M generated from an Alteryx workflow.

        Improve readability and Power Query style without changing behavior.
        Return only valid Power Query M code.

        Goals:
        - Merge redundant SelectColumns, RenameColumns, and TransformColumnTypes steps when safe.
        - Move filters earlier only when they do not depend on later calculated columns or joins.
        - Use clear step names.
        - Preserve query folding where possible.
        - Keep TODO comments for uncertain or unsupported Alteryx logic.

        M code:
        {m_code}
        """
    ).strip()


def convert_tool(
    tool: Tool,
    incoming: dict[str, list[Connection]],
    step_names: dict[str, str],
) -> ConversionResult:
    step_name = sanitize_step_name(f"{tool.kind}_{tool.id}")
    input_step = get_input_step(tool, incoming, step_names)
    kind_lower = tool.kind.lower()

    if "input" in kind_lower:
        source = tool.config.get("source", "")
        if source.lower().endswith(".csv"):
            code = f'{step_ref(step_name)} = Csv.Document(File.Contents({m_string(source)}), [Delimiter=",", Encoding=65001, QuoteStyle=QuoteStyle.Csv])'
        elif source.lower().endswith((".xlsx", ".xlsm", ".xls")):
            code = f"{step_ref(step_name)} = Excel.Workbook(File.Contents({m_string(source)}), null, true)"
        elif tool.config.get("query"):
            code = f"{step_ref(step_name)} = Value.NativeQuery(Source, {m_string(tool.config['query'])})"
        else:
            code = f"{step_ref(step_name)} = /* TODO: configure input source */ Source"
        return ConversionResult(step_name, code, "converted")

    if "select" in kind_lower:
        lines = []
        current = input_step
        cols = tool.config.get("selected_columns", [])
        renames = tool.config.get("renamed_columns", {})
        types = tool.config.get("typed_columns", {})
        if cols:
            col_list = "{" + ", ".join(m_string(c) for c in cols) + "}"
            lines.append(f"{step_ref(step_name + '_Columns')} = Table.SelectColumns({current}, {col_list}, MissingField.Ignore)")
            current = step_ref(step_name + "_Columns")
        if renames:
            pairs = "{" + ", ".join("{" + f"{m_string(k)}, {m_string(v)}" + "}" for k, v in renames.items()) + "}"
            lines.append(f"{step_ref(step_name + '_Renamed')} = Table.RenameColumns({current}, {pairs}, MissingField.Ignore)")
            current = step_ref(step_name + "_Renamed")
        if types:
            type_pairs = []
            for col, alteryx_type in types.items():
                pq_type = map_alteryx_type(alteryx_type)
                type_pairs.append("{" + f"{m_string(col)}, {pq_type}" + "}")
            lines.append(f"{step_ref(step_name)} = Table.TransformColumnTypes({current}, {{{', '.join(type_pairs)}}})")
        elif lines:
            lines.append(f"{step_ref(step_name)} = {current}")
        else:
            lines.append(f"{step_ref(step_name)} = {input_step}")
        return ConversionResult(step_name, ",\n    ".join(lines), "converted")

    if "filter" in kind_lower:
        expression = find_first_text(tool.xml, ["Expression", "CustomFilter", "FilterExpression"]) or "true"
        converted, notes = convert_alteryx_expression_basic(expression)
        code = f"{step_ref(step_name)} = Table.SelectRows({input_step}, each {converted})"
        prompts = [formula_prompt(tool, expression, "filter predicate")] if notes else []
        return ConversionResult(step_name, code, "partial" if notes else "converted", notes, prompts)

    if "formula" in kind_lower:
        expressions = tool.config.get("expressions", [])
        if not expressions:
            prompt = formula_prompt(tool, "/* expression not found in parser */", "NewColumn")
            code = f"{step_ref(step_name)} = /* TODO: Formula expression not parsed. Use AI prompt in report. */ {input_step}"
            return ConversionResult(step_name, code, "manual_review", ["Formula expression not found."], [prompt])

        current = input_step
        lines = []
        notes: list[str] = []
        prompts: list[str] = []
        for idx, item in enumerate(expressions, start=1):
            target = item["field"]
            expression = item["expression"]
            converted, expression_notes = convert_alteryx_expression_basic(expression)
            out_step = step_name if idx == len(expressions) else f"{step_name}_{idx}"
            lines.append(f"{step_ref(out_step)} = Table.AddColumn({current}, {m_string(target)}, each {converted})")
            current = step_ref(out_step)
            if expression_notes:
                notes.extend(expression_notes)
                prompts.append(formula_prompt(tool, expression, target))
        return ConversionResult(step_name, ",\n    ".join(lines), "partial" if notes else "converted", notes, prompts)

    if "join" in kind_lower:
        conns = incoming.get(tool.id, [])
        left = step_ref(step_names.get(conns[0].source_tool_id, f"Tool_{conns[0].source_tool_id}")) if len(conns) > 0 else "LeftTable"
        right = step_ref(step_names.get(conns[1].source_tool_id, f"Tool_{conns[1].source_tool_id}")) if len(conns) > 1 else "RightTable"
        code = f"{step_ref(step_name)} = /* TODO: fill join keys from Alteryx config */ Table.NestedJoin({left}, {{\"Key\"}}, {right}, {{\"Key\"}}, \"Joined\", JoinKind.Inner)"
        return ConversionResult(step_name, code, "manual_review", ["Join keys require parser enhancement or manual review."])

    if "union" in kind_lower:
        conns = incoming.get(tool.id, [])
        tables = [step_ref(step_names.get(c.source_tool_id, f"Tool_{c.source_tool_id}")) for c in conns]
        code = f"{step_ref(step_name)} = Table.Combine({{{', '.join(tables)}}})"
        return ConversionResult(step_name, code, "converted")

    if "summarize" in kind_lower:
        code = f"{step_ref(step_name)} = /* TODO: map Summarize group-by/actions */ Table.Group({input_step}, {{\"GroupKey\"}}, {{}})"
        return ConversionResult(step_name, code, "manual_review", ["Summarize config mapping is not implemented yet."])

    if "output" in kind_lower:
        code = f"{step_ref(step_name)} = {input_step}"
        return ConversionResult(step_name, code, "converted", ["Output Data converted as final query reference."])

    code = f"{step_ref(step_name)} = /* TODO: unsupported Alteryx tool {tool.kind} */ {input_step}"
    prompt = unsupported_tool_prompt(tool)
    return ConversionResult(step_name, code, "manual_review", [f"Unsupported tool: {tool.kind}"], [prompt])


def map_alteryx_type(alteryx_type: str) -> str:
    normalized = alteryx_type.lower()
    if normalized in {"string", "v_string", "v_wstring", "wstring"}:
        return "type text"
    if normalized in {"double", "float", "fixeddecimal"}:
        return "type number"
    if normalized in {"int16", "int32", "int64", "byte"}:
        return "Int64.Type"
    if normalized in {"bool", "boolean"}:
        return "type logical"
    if normalized in {"date"}:
        return "type date"
    if normalized in {"datetime", "datetime_local"}:
        return "type datetime"
    return "type any"


def unsupported_tool_prompt(tool: Tool) -> str:
    config_preview = json.dumps(tool.config, ensure_ascii=False, indent=2)
    return textwrap.dedent(
        f"""
        You are helping migrate one Alteryx tool to Power Query M.

        Return:
        1. A short explanation of the tool semantics.
        2. A Power Query M draft for equivalent behavior.
        3. Any manual review risks.

        Tool id: {tool.id}
        Tool kind: {tool.kind}
        Plugin: {tool.plugin}
        Parsed config:
        {config_preview}
        """
    ).strip()


def topo_sort_tools(tools: dict[str, Tool], connections: list[Connection]) -> list[Tool]:
    incoming_count = {tool_id: 0 for tool_id in tools}
    outgoing: dict[str, list[str]] = {tool_id: [] for tool_id in tools}
    for conn in connections:
        if conn.source_tool_id in tools and conn.target_tool_id in tools:
            incoming_count[conn.target_tool_id] += 1
            outgoing[conn.source_tool_id].append(conn.target_tool_id)

    queue = sorted([tool_id for tool_id, count in incoming_count.items() if count == 0], key=int_safe)
    ordered_ids: list[str] = []
    while queue:
        current = queue.pop(0)
        ordered_ids.append(current)
        for child in sorted(outgoing[current], key=int_safe):
            incoming_count[child] -= 1
            if incoming_count[child] == 0:
                queue.append(child)

    remaining = [tool_id for tool_id in tools if tool_id not in set(ordered_ids)]
    ordered_ids.extend(sorted(remaining, key=int_safe))
    return [tools[tool_id] for tool_id in ordered_ids]


def int_safe(value: str) -> int:
    try:
        return int(value)
    except ValueError:
        return 10**9


def build_incoming(connections: list[Connection]) -> dict[str, list[Connection]]:
    incoming: dict[str, list[Connection]] = {}
    for conn in connections:
        incoming.setdefault(conn.target_tool_id, []).append(conn)
    return incoming


def generate_power_query(results: list[ConversionResult]) -> str:
    if not results:
        return "let\n    Source = null\nin\n    Source\n"
    body = ",\n    ".join(result.m_code for result in results)
    final_step = step_ref(results[-1].step_name)
    return f"let\n    {body}\nin\n    {final_step}\n"


def generate_report(
    source_path: Path,
    tools: dict[str, Tool],
    connections: list[Connection],
    results: list[ConversionResult],
    optimized_prompt: str,
) -> str:
    counts: dict[str, int] = {}
    for result in results:
        counts[result.status] = counts.get(result.status, 0) + 1

    lines = [
        f"# Conversion report: {source_path.name}",
        "",
        "## Summary",
        "",
        f"- Tools: {len(tools)}",
        f"- Connections: {len(connections)}",
        f"- Converted: {counts.get('converted', 0)}",
        f"- Partial: {counts.get('partial', 0)}",
        f"- Manual review: {counts.get('manual_review', 0)}",
        "",
        "## Tool results",
        "",
    ]
    for result in results:
        lines.append(f"### {result.step_name}")
        lines.append("")
        lines.append(f"- Status: `{result.status}`")
        for note in result.notes:
            lines.append(f"- Note: {note}")
        if result.ai_prompts:
            lines.append("- AI prompt available below.")
        lines.append("")
        for prompt in result.ai_prompts:
            lines.append("```text")
            lines.append(prompt)
            lines.append("```")
            lines.append("")

    lines.extend(
        [
            "## AI prompt for optimized rewrite",
            "",
            "```text",
            optimized_prompt,
            "```",
            "",
        ]
    )
    return "\n".join(lines)


def convert(path: Path, out_path: Path, report_path: Path) -> None:
    tools, connections = parse_yxmd(path)
    incoming = build_incoming(connections)
    step_names: dict[str, str] = {}
    results: list[ConversionResult] = []

    for tool in topo_sort_tools(tools, connections):
        result = convert_tool(tool, incoming, step_names)
        step_names[tool.id] = result.step_name
        results.append(result)

    m_code = generate_power_query(results)
    out_path.write_text(m_code, encoding="utf-8")
    report_path.write_text(
        generate_report(path, tools, connections, results, refactor_prompt(m_code)),
        encoding="utf-8",
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Convert Alteryx .yxmd to Power Query M.")
    parser.add_argument("input", type=Path, help="Path to .yxmd file.")
    parser.add_argument("--out", type=Path, default=Path("output.pq"), help="Output .pq/.m file.")
    parser.add_argument("--report", type=Path, default=Path("conversion_report.md"), help="Markdown report path.")
    args = parser.parse_args()

    convert(args.input, args.out, args.report)
    print(f"Wrote {args.out}")
    print(f"Wrote {args.report}")


if __name__ == "__main__":
    main()
