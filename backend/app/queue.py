import os
from redis import Redis
from rq import Queue

REDIS_URL = os.getenv("REDIS_URL", "redis://redis:6379/0")

redis_conn = Redis.from_url(REDIS_URL)
# RQ kills jobs after 180s by default. Allow the full build timeout
# plus time for image pull, log flushing and cleanup.
BUILD_TIMEOUT_SECONDS = int(os.getenv("BUILD_TIMEOUT_SECONDS", "300"))

job_queue = Queue(
    "default",
    connection=redis_conn,
    default_timeout=BUILD_TIMEOUT_SECONDS + 300,
)