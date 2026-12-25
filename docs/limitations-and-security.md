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

## Security

- It sends only GET requests and SQL statements that start with SELECT, and the tests check every
  request. Queries run as you, and appear in the query history.
- It stores no credentials. The Databricks CLI holds the sign-in.
- Names from the workspace are quoted in SQL and printed without control characters.
- Receipts name jobs, owners and tables. Keep them out of public places.
