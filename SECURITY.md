# Security

lakehouse-receipts uses the sign-in of the Databricks CLI. `repair`, `sweep`, `plan`, `impact` and `access`
only read. `test` uploads the project, runs it as one job and deletes the upload. `deploy` deploys a
bundle through the Databricks CLI.
What it does not protect against is in
[Limitations and security](docs/limitations-and-security.md).

## Reporting a vulnerability

Please report security problems privately, through GitHub's "Report a vulnerability" button on the
repository's Security tab. Please do not open a public issue.
