# With other tools

## suite-gate

`--audit-json` prints the format that [suite-gate](https://github.com/jacob-adm/suite-gate) reads,
and suite-gate can check it:

```sh
lakehouse-receipts repair RUN_ID --audit-json > result.json
suite-gate validate result.json
```

suite-gate's gate and MCP server do not run lakehouse-receipts.

## Databricks CLI

Check first, and repair only when nothing was found:

```sh
lakehouse-receipts repair RUN_ID && databricks jobs repair-run RUN_ID --rerun-all-failed-tasks
```

Exit status 0 means that every failed task only replaces data or had its rows removed, and that
nothing was left unchecked. See
[Limitations](limitations-and-security.md) for what the tool cannot know.
