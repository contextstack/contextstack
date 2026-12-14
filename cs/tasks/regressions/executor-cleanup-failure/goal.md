# executor-cleanup-failure

A job-process cleanup or tracking failure must produce a finalized row with the cleanup error in
its note. After a CLI finishes, the executor keeps its output in `cli.log` and records a retryable
`interrupted` result. After a deadline expires, it records `timeout` and preserves the unmetered
cost in the row and transcript.
