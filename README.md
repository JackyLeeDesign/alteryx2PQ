# alteryx2PQ

Alteryx workflow to Power Query migration assistant.

This project should not aim for a pure 1:1 tool translation. A better target is:

1. Parse Alteryx `.yxmd` deterministically.
2. Convert workflow XML into a graph and semantic IR.
3. Use rules for stable operations.
4. Use AI only for narrow semantic tasks such as Formula translation or final Power Query refactoring.
5. Produce a conversion report with confidence and manual-review notes.

## Step-by-step approach

### 1. Parse `.yxmd`

Python parses the Alteryx XML, extracts tools, connections, tool ids, plugin names, and basic config.

Output:

```text
tools
connections
workflow graph
```

AI should not own this step. The graph structure must be deterministic.

### 2. Convert tools into semantic operations

Rules convert common tools:

- Input Data
- Select
- Filter
- Formula
- Join
- Union
- Summarize
- Output Data

Do not generate final Power Query too early. In a larger version, insert an IR layer first:

```json
{
  "operation": "projection",
  "keep": ["CustomerID", "Amount"],
  "rename": {
    "Cust_ID": "CustomerID"
  },
  "types": {
    "Amount": "number"
  }
}
```

### 3. Apply optimization passes

Recommended optimizer passes:

- Merge consecutive Select/Rename/Type operations.
- Push filters earlier when dependencies allow.
- Remove unused columns before joins.
- Expand only required columns after joins.
- Split major Alteryx branches into helper queries.
- Rename generated steps with business-friendly names.

### 4. Use AI for Formula translation

Prompt:

```text
You are translating one Alteryx Formula expression into Power Query M.

Return only a valid Power Query M expression. Do not include markdown.

Target column:
{target_column}

Alteryx expression:
{alteryx_expression}

Requirements:
- Use Power Query M syntax.
- Use row field references like [ColumnName].
- Preserve null behavior as closely as possible.
- If an Alteryx function has no exact equivalent, use the closest M expression and add a short inline M comment.
```

### 5. Use AI for unsupported tools

Prompt:

```text
You are helping migrate one Alteryx tool to Power Query M.

Return:
1. A short explanation of the tool semantics.
2. A Power Query M draft for equivalent behavior.
3. Any manual review risks.

Tool id: {tool_id}
Tool kind: {tool_kind}
Plugin: {plugin}
Parsed config:
{parsed_config_json}
```

### 6. Use AI for final Power Query refactor

Prompt:

```text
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
{generated_m_code}
```

### 7. Validate

The report should show:

- Converted by rules
- Converted partially
- Manual-review tools
- AI prompts generated
- Semantic risks

For production migration, compare Alteryx output CSV and Power Query output CSV:

- Row count
- Column names
- Data types
- Null counts
- Numeric tolerance
- Sample mismatches

## Usage

```powershell
python .\alteryx2pq.py .\workflow.yxmd --out .\workflow.pq --report .\conversion_report.md
```

The generated Power Query is a starting point. The report explains which parts are safe and which parts need AI or manual review.
