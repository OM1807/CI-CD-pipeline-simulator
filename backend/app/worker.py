import json
import os
import socket

from sqlalchemy import func, update

from .models import (
    SessionLocal,
    Build,
    get_utc_now,
)

from .docker_runner import run_in_docker
from .queue import redis_conn, job_queue


MAX_RETRIES = int(
    os.getenv("MAX_RETRIES", "2")
)


def append_log(
    build_id,
    line,
):
    """
    Save logs to PostgreSQL and publish them
    through Redis for WebSocket clients.

    Uses its own session because it is also called
    from the Docker log streaming thread.
    """

    with SessionLocal() as db:

        new_length = db.execute(
            update(Build)
            .where(Build.id == build_id)
            .values(logs=Build.logs + line)
            .returning(func.length(Build.logs))
        ).scalar()

        db.commit()

    if new_length is None:
        return

    # "offset" is where this text starts in the full log,
    # so the browser never shows the same text twice.
    redis_conn.publish(
        f"build-logs:{build_id}",
        json.dumps({
            "offset": new_length - len(line),
            "text": line,
        })
    )


def run_build(build_id: str):

    db = SessionLocal()

    try:

        build = (
            db.query(Build)
            .filter(Build.id == build_id)
            .first()
        )

        if not build:
            return

        worker_name = socket.gethostname()

        # -----------------------------------------------------
        # Mark running
        # -----------------------------------------------------

        build.status = "running"
        build.started_at = get_utc_now()

        db.commit()

        append_log(
            build_id,
            (
                "\n========================================\n"
                f"BUILD {build_id}\n"
                "========================================\n"
                f"Worker: {worker_name}\n"
                "Execution mode: distributed RQ worker\n"
                f"Repository: {build.repo_url}\n"
                f"Branch: {build.branch}\n"
                f"Attempt: {build.retry_count + 1}/"
                f"{MAX_RETRIES + 1}\n"
                "========================================\n\n"
            ),
        )

        append_log(
            build_id,
            (
                f"Worker {worker_name} "
                "is starting Docker execution...\n"
            ),
        )

        # -----------------------------------------------------
        # Docker log callback
        # -----------------------------------------------------

        def log_cb(line):

            append_log(
                build_id,
                line,
            )

        # -----------------------------------------------------
        # Execute build/test pipeline
        # -----------------------------------------------------

        exit_code = run_in_docker(
            image=build.image,
            repo_url=build.repo_url,
            branch=build.branch,
            steps=build.steps,
            log_callback=log_cb,
        )

        # Refresh database object.
        build = (
            db.query(Build)
            .filter(Build.id == build_id)
            .first()
        )

        build.exit_code = exit_code

        # -----------------------------------------------------
        # SUCCESS
        #
        # This means:
        #
        # - build succeeded
        # - and if tests existed, tests succeeded
        #
        # If there were no tests, build-only success is also
        # represented as "passed".
        # -----------------------------------------------------

        if exit_code == 0:

            build.status = "passed"
            build.finished_at = get_utc_now()

            db.commit()

            append_log(
                build_id,
                (
                    "\n========================================\n"
                    "BUILD PIPELINE PASSED\n"
                    "========================================\n"
                ),
            )

        # -----------------------------------------------------
        # FAILURE + RETRY AVAILABLE
        # -----------------------------------------------------

        elif build.retry_count < MAX_RETRIES:

            build.retry_count += 1
            build.status = "queued"

            db.commit()

            append_log(
                build_id,
                (
                    "\n========================================\n"
                    f"BUILD PIPELINE FAILED "
                    f"(exit code {exit_code})\n"
                    "Re-queuing build...\n"
                    f"Retry {build.retry_count}/{MAX_RETRIES}\n"
                    "========================================\n"
                ),
            )

            job_queue.enqueue(
                "app.worker.run_build",
                build_id,
            )

            return

        # -----------------------------------------------------
        # FAILURE + NO RETRIES LEFT
        # -----------------------------------------------------

        else:

            build.status = "failed"
            build.finished_at = get_utc_now()

            db.commit()

            append_log(
                build_id,
                (
                    "\n========================================\n"
                    "BUILD PIPELINE FAILED\n"
                    f"Maximum retries ({MAX_RETRIES}) reached.\n"
                    "========================================\n"
                ),
            )

        redis_conn.publish(
            f"build-logs:{build_id}",
            "__EOF__"
        )

    except Exception as exc:

        db.rollback()

        build = (
            db.query(Build)
            .filter(Build.id == build_id)
            .first()
        )

        if build:

            append_log(
                build_id,
                f"\nInternal Error: {exc}\n",
            )

            # Internal errors (Docker daemon, image pull, etc.)
            # get the same automatic retries as failed builds.
            if (
                build.status == "running"
                and build.retry_count < MAX_RETRIES
            ):

                build.retry_count += 1
                build.status = "queued"
                db.commit()

                append_log(
                    build_id,
                    f"Re-queuing build... "
                    f"Retry {build.retry_count}/{MAX_RETRIES}\n",
                )

                job_queue.enqueue(
                    "app.worker.run_build",
                    build_id,
                )

                return

            build.status = "failed"
            build.finished_at = get_utc_now()
            db.commit()

            redis_conn.publish(
                f"build-logs:{build_id}",
                "__EOF__"
            )

    finally:

        db.close()