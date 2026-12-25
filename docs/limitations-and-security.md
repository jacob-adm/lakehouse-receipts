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

## Limitations of `test`

- **Only pytest, Python and serverless jobs.** Notebooks, pipelines and classic clusters are not covered.
- **A green run speaks for its environment version.** Name the one your job uses.
- **It tests files, not a deployed job.** Job parameters, permissions of another run-as identity and
  the job's own dependency list are not part of the run.
- **7.5 MB is the most it uploads**, after compression. Name a smaller folder with `--project`.
- **Tests run one after the other**, in one process, and write where they write: data that a test
  creates in your catalog stays there.
- **A test can lie.** The results come from the process that ran the project's code.

## Security

- `repair`, `sweep` and `access` send only GET requests and SQL statements that start with SELECT, and
  the tests check every request. Queries run as you, and appear in the query history.
- It stores no credentials. The Databricks CLI holds the sign-in.
- Names from the workspace are quoted in SQL and printed without control characters.
- `test` creates and deletes one folder in your workspace home, and starts and can cancel one run. It
  uploads only files that git tracks. A secret that is committed is uploaded with them.
- A user name or password inside an address given to `--install` is left out of the receipt and the
  messages. It is in the uploaded folder until that is deleted, and other forms of secret are not
  recognised, so prefer an index that needs none.
- What a test prints stays in the output of the run on Databricks. Its failure message, which can hold
  data, is also in the receipt.
- Receipts name jobs, owners and tables. Keep them out of public places.
