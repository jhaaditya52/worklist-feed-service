# Scaling to 5M records per tenant

Today: one app and one Postgres. An import runs inside the upload request, one row at a time, in one transaction. Each worklist request rebuilds the tenant's lists in memory. That suits 112 members, not 5M, and I have not load-tested it.

**Design**
1. Upload stores files in object storage, queues a job and returns 202 with a run ID.
2. Workers split files into chunks and bulk COPY them into staging. Re-running a chunk is safe because the source key includes a content hash.
3. When every chunk succeeds, one transaction accepts the run. Half a load is never visible.
4. Recompute only members whose rows, claims or calls changed, into an indexed worklist table.

**Backpressure:** fixed worker pool, one active import per tenant, and a queue limit that returns 429 with Retry-After.

**Retries:** exponential backoff with jitter. After five failures the chunk goes to a dead-letter queue, the run fails and the old list stays live.

**The source API** allows 10 requests a second at 50 rows each, so a full 5M pull takes about 2.8 hours. Frequent refreshes need incremental or bulk export.

**Store:** Postgres gives unique keys and transactions. It gives up easy horizontal write scaling, since there is one primary, and keeping every row version grows storage. Partition by tenant, add read replicas and archive old versions.

**Finding the bottleneck:** load 5M invented rows. Time each stage (read, validate, insert, recompute, rank), watch queue age and p95 read latency against a 200 ms target, inspect slow queries with pg_stat_statements and EXPLAIN ANALYZE, and check CPU, disk and lock waits before adding workers.
