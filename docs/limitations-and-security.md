# Limitations and security

- **Tested on one serverless trial workspace** on AWS with small tables. Classic clusters, Azure and
  Google Cloud were not tried.
- **Only Unity Catalog tables with a Delta history are checked.** Files, streaming tables, external
  systems and messages sent by a task are not. REPEATABLE speaks for the writes that were found.
- **Tables are found by lineage and by time of last change.** Lineage can be hours behind, and the
  list of changed tables holds only those you have a privilege on. A write to a table that neither
  names is missed, and nothing tells the tool that it is missing. Name such a table with `--table`.
- **Known gaps count.** A table that cannot be read, more than 200 changed tables, or a history that
  no longer reaches back to the run makes the result UNKNOWN instead of REPEATABLE.
- **Not every version names a job.** On a table that lineage links to the job, such a write during
  the run makes the result UNKNOWN. On other tables it is not reported.
- **An append is not always a duplicate**, and a MERGE is not always repeatable. The tool does not
  read your code or compare rows.
- **An overwrite is called REPEATABLE from its operation alone.** One that reads the table it
  replaces, such as `INSERT OVERWRITE t SELECT * FROM t UNION ALL ...`, adds rows each time.
- **An append that a later overwrite or DELETE removed is still reported.** Only RESTORE to a
  version, TRUNCATE and replacing the table without a query count as removal.
- **For-each loops.** A repair ran only the failed iterations again when this was tried, so the
  writes of successful iterations are not counted. Databricks does not record which iteration a retry belongs to. A repeat is
  reported when more failed attempts left rows than iterations ended failed.
- **A job started by a Run Job task** is its own run. Check that run.
- **On Windows only the tests were run**, with a stand-in for the Databricks CLI. The real CLI was not
  tried there. It must be installed as `databricks.exe`.

## Limitations of `test`

- **Only pytest, Python and serverless jobs.** Notebooks, pipelines and classic clusters are not covered.
- **A green run speaks for its environment version.** Name the one your job uses.
- **It tests files, not a deployed job.** Job parameters, permissions of another run-as identity and
  the job's own dependency list are not part of the run.
- **7.5 MB is the most it uploads**, after compression. Name a smaller folder with `--project`.
- **Tests run one after the other**, in one process, and write where they write: data that a test
  creates in your catalog stays there.
- **A test can lie.** The results come from the process that ran the project's code.

## Limitations of `plan` and `deploy`

- **The code ties an approval to a plan. It does not prove who approved.** Anyone who can read the
  output can use it. Who may deploy is decided by the permissions in Databricks.
- **A short gap remains** between the last comparison and the deployment. What changes in it is found
  by the check afterwards, not prevented.
- **A wheel must be the same when it is built again.** Dates do not matter. A version number that
  changes with every build does, so such a bundle is refused.
- **Files over 10 MB** cannot be read back. They are reported as not checked. So are built files
  that go to a volume.
- It reads each uploaded file with one request, so a bundle with hundreds of files takes a while.
- Files in the workspace folder that no deployment uploaded are not looked at.
- `deploy` first removes two cache files of the Databricks CLI, `sync-snapshots` and `deployment.json` in
  `.databricks/bundle/TARGET`. With them, the CLI skips a file that was edited in the workspace only.
- **A dashboard is tested as you**, with your permissions and its default parameter values. A viewer
  can have others. A dataset whose table is made by the same bundle is reported until that table exists.
- **Wrong numbers are not found.** A chart is tested with its fields and filters, not its totals.
- **Not tested in a dashboard**, and listed as not checked: datasets with a range or several values
  in a parameter, or without a query of their own, charts on calculations kept in the dashboard, and
  queries that take more than 50 seconds.
- With `--force`, an edit of a dashboard in the seconds between the last comparison and the
  deployment is overwritten.
- Tested with CLI 1.33.0, jobs, schemas and dashboards, on one trial workspace.

## Limitations of `impact`

- **Notebooks, files and pipelines are counted, not read.** Search them for the column yourself.
- **Saved queries and dashboards come from one workspace**, views and functions from every catalog you
  can see. Databricks lists only what you may see and says nothing about the rest, so run it as an admin.
- **It finds what stops working**, not what gives other results. A `select *` with one column less still
  works. Of a dashboard it tests the draft, not an older published version.
- A query with the table's name in a text value, or one that builds a name while it runs, as with
  `identifier(:name)`, is listed as not checked.
- Row filters and column masks are found if they are set on a table, not if a policy (`CREATE POLICY`) sets them.
- Alerts with a query of their own, Genie spaces and tools outside Databricks are not looked at.
- Tried on one trial workspace with about 30 objects.

## Limitations of `masks`

- **It compares what is set, not what a person can read.** Grants are not looked at. To be certain, read the
  table as a user without admin rights.
- **Run it as an admin.** Databricks lists only tables and functions that you may see, and says nothing about the rest.
- **A copy is found by its column names.** One with other names, with few of a filtered table's columns, or in a
  schema or catalog that was not compared, is not found. A new column of another type is not either. Nor are
  new rows in a table that had the same columns without protection before, or that keeps a filter of its own.
- **A copy with another mask or filter is compared with the protected table whose columns it resembles most.**
  If that is not the table it was made from, a weaker mask or filter can pass.
- **A changed function is named, not judged.** Tables and functions that it reads are not compared.
- **Policies are counted, not compared** (`CREATE POLICY`). If there are or were any, the exit status is not 0.
- It knows two moments. A table that was open in between is not noticed.
- Tried on one trial workspace with 14 small tables. DataFrame writes, materialized views and streaming
  tables were not tried.

## Security

- `repair`, `sweep`, `plan`, `impact`, `masks` and `access` send only GET requests and SQL statements that start with SELECT
  or EXPLAIN, and
  the tests check every request. Queries run as you, and appear in the query history.
- It stores no credentials. The Databricks CLI holds the sign-in.
- Names from the workspace are quoted in SQL and printed without control characters.
- `test` creates and deletes one folder in your workspace home, and starts and can cancel one run. It
  uploads only files that git tracks. A secret that is committed is uploaded with them.
- A user name or password inside an address given to `--install` is left out of the receipt and the
  messages. It is in the uploaded folder until that is deleted, and other forms of secret are not
  recognised, so prefer an index that needs none.
- `deploy` runs `databricks bundle deploy --plan` and sends nothing else that writes.
- A saved plan holds the settings of the resources. If a variable in them is a secret, so is the file:
  keep it out of git and out of public artifacts. Receipts hold the old and new value of each change.
- `plan` runs the first row of each dashboard query as you, with whatever functions it calls. Do not
  run it on a bundle from someone you do not trust.
- `plan` and `deploy` run the build commands in `databricks.yml`, as the Databricks CLI does.
- What a test prints stays in the output of the run on Databricks. Its failure message, which can hold
  data, is also in the receipt.
- Receipts name jobs, owners and tables. Keep them out of public places.
- On macOS and Linux only you can read a new receipt or saved plan. On Windows it has the rights of the
  folder it is in.
- On Windows, git and the Databricks CLI are started only from a folder on PATH, not from the current one.
