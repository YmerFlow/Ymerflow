"""Log Manager - Unified log retrieval for Kubernetes jobs.

Keyed per Batch — one Batch is one Kubernetes Job/pod, and logs are per-pod. The batch owns the
log-retrieval tracking fields (log_retrieval_state / log_stream_position / log_last_timestamp /
log_checkpoint) and the k8s_job_name; the ProcessLog rows this writes stay attributed to the
batch's version (process_id, version), reached via batch.version.
"""

import asyncio
import hashlib
import logging
from datetime import datetime, timedelta
from typing import Optional, Set

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.database import async_session_maker
from backend.models.process import ProcessVersion, ProcessLog, Process, Batch
from backend.services.k8s_client import k8s_clients, API_REQUEST_TIMEOUT_SECONDS
from backend.models.cluster import get_cluster_for_process_version

logger = logging.getLogger(__name__)


class LogRetrievalState:
    """Log retrieval states"""
    NOT_STARTED = "not_started"
    STREAMING = "streaming"
    STREAM_ENDED = "stream_ended"
    HISTORICAL = "historical"
    COMPLETE = "complete"
    UNAVAILABLE = "unavailable"


class LogManager:
    """Manages log retrieval lifecycle for a single Batch (one k8s Job/pod)."""

    def __init__(self, batch_id: str):
        self.batch_id = batch_id
        self.stream_task: Optional[asyncio.Task] = None
        self.events_retrieved: Set[str] = set()
        self._checkpoint_counter = 0
        self._last_checkpoint_time = datetime.utcnow()
        self._k8s_client = None  # resolved lazily, cached — a job's cluster never changes

    async def _get_k8s_client(self, batch: Batch, db: AsyncSession):
        if self._k8s_client is None:
            cluster = await get_cluster_for_process_version(db, batch.version)
            self._k8s_client = k8s_clients.get(cluster)
        return self._k8s_client

    async def _get_batch(self, db: AsyncSession) -> Batch:
        """Fetch the batch with its version loaded (for process_id/version + cluster)."""
        from sqlalchemy.orm import selectinload

        stmt = select(Batch).options(
            selectinload(Batch.version)
        ).where(
            Batch.id == self.batch_id
        )
        result = await db.execute(stmt)
        return result.scalar_one()

    async def start_retrieval(self):
        """Main entry point - called once when pod is available"""
        async with async_session_maker() as db:
            batch = await self._get_batch(db)

            # Check current state
            if batch.log_retrieval_state == LogRetrievalState.COMPLETE:
                logger.info(f"Logs already complete for batch {self.batch_id}")
                return  # Already done

            if batch.log_retrieval_state == LogRetrievalState.STREAMING:
                # Resume from checkpoint (backend restart case)
                logger.info(f"Resuming log streaming for batch {self.batch_id}")
                await self._resume_streaming(batch, db)
            else:
                # Start fresh
                logger.info(f"Starting new log retrieval for batch {self.batch_id}")
                await self._start_new_retrieval(batch, db)

    async def _start_new_retrieval(self, batch: Batch, db: AsyncSession):
        """Start log retrieval for the first time"""
        if not batch.k8s_job_name:
            logger.warning(f"No K8s job name for batch {self.batch_id}")
            return

        client = await self._get_k8s_client(batch, db)
        # End the read transaction before the K8s call; writes below re-open and commit.
        await db.commit()
        pod = await client.get_pod_for_job(batch.k8s_job_name)

        if not pod:
            # No pod yet - wait for it
            batch.log_retrieval_state = LogRetrievalState.NOT_STARTED
            await db.commit()
            logger.info(f"No pod yet for job {batch.k8s_job_name}")
            return

        pod_name = pod.metadata.name
        logger.info(f"Found pod {pod_name} for job {batch.k8s_job_name}")

        # Retrieve job-level events FIRST (before pod starts)
        await self._retrieve_job_events(batch, db)

        # Check if container is running
        if await client.is_pod_container_running(pod_name):
            # Container running - start streaming
            logger.info(f"Container running, starting log stream for pod {pod_name}")
            await self._start_streaming(batch, pod_name, db)
        else:
            # Container not running yet or already terminated
            container_status = await self._get_container_status(pod_name, client)
            logger.info(f"Container status: {container_status}")

            if container_status == "waiting":
                # Waiting to start (image pull, etc.)
                await self._retrieve_pod_events(batch, pod_name, db)
                batch.log_retrieval_state = LogRetrievalState.NOT_STARTED
            elif container_status == "terminated":
                # Already finished - retrieve historical logs
                logger.info(f"Container already terminated, retrieving historical logs")
                await self._retrieve_historical_logs(batch, pod_name, db)

        await db.commit()

    async def _get_container_status(self, pod_name: str, client) -> str:
        """Get container status: waiting, running, or terminated"""
        try:
            pod = await client.core_api.read_namespaced_pod(pod_name, client.namespace, _request_timeout=API_REQUEST_TIMEOUT_SECONDS)
            if pod.status.container_statuses:
                for container_status in pod.status.container_statuses:
                    if container_status.state.waiting:
                        return "waiting"
                    elif container_status.state.running:
                        return "running"
                    elif container_status.state.terminated:
                        return "terminated"
            return "unknown"
        except Exception as e:
            logger.error(f"Error getting container status: {e}")
            return "unknown"

    async def _start_streaming(self, batch: Batch, pod_name: str, db: AsyncSession):
        """Start streaming logs from running container"""
        batch.log_retrieval_state = LogRetrievalState.STREAMING
        batch.log_stream_position = datetime.utcnow().isoformat()
        await db.commit()

        # Start streaming task (non-blocking)
        self.stream_task = asyncio.create_task(
            self._stream_logs(pod_name)
        )

    async def _stream_logs(self, pod_name: str):
        """Stream logs with checkpoint tracking"""
        pending = []  # (message, timestamp) buffered since the last checkpoint flush
        try:
            since_time = None
            async with async_session_maker() as db:
                batch = await self._get_batch(db)
                if batch.log_stream_position:
                    since_time = batch.log_stream_position
                client = await self._get_k8s_client(batch, db)

            logger.info(f"Starting log stream for pod {pod_name}, since_time={since_time}")

            # Stream with sinceTime for resume capability
            log_stream = await client.stream_pod_logs(
                pod_name,
                since_time=since_time
            )

            # The DB session object is held open for the whole stream, but — crucially — NO SQL is
            # emitted between checkpoints, so no transaction (and thus no pooled connection) is held
            # while the `async for` awaits the next line. Lines are buffered in a Python list and
            # persisted in a batch only at each checkpoint, where the transaction opens, commits,
            # and closes. Each line is still broadcast live as it arrives (broadcast needs no DB).
            # See docs/plans/done/db-pool-commit-before-k8s-io.md.
            from backend.services.websocket_service import ws_manager

            async with async_session_maker() as db:
                batch = await self._get_batch(db)
                # batch was just loaded; end that read transaction so nothing is held while buffering.
                await db.commit()

                async def _flush():
                    """Persist buffered lines + advance the checkpoint, in one short transaction."""
                    if not pending:
                        return
                    last_ts = None
                    for msg, ts in pending:
                        await self._add_log_deduplicated(batch, db, msg, ts, broadcast=False)
                        last_ts = ts
                    if last_ts is not None:
                        batch.log_stream_position = last_ts.isoformat()
                        batch.log_last_timestamp = last_ts
                    await db.commit()
                    pending.clear()

                async for line in log_stream.content:
                    log_line = line.decode('utf-8').strip()
                    if not log_line:
                        continue

                    timestamp = datetime.utcnow()

                    # Broadcast live (no DB); persistence is batched below.
                    await ws_manager.broadcast_log(
                        batch.version.process_id, {"timestamp": timestamp.isoformat(), "message": log_line}
                    )
                    pending.append((log_line, timestamp))
                    self._checkpoint_counter += 1

                    # Flush periodically (every N logs or time interval)
                    if self._should_checkpoint():
                        await _flush()
                        self._checkpoint_counter = 0
                        self._last_checkpoint_time = datetime.utcnow()

                # Stream ended naturally
                logger.info(f"Log stream ended for pod {pod_name}")
                await _flush()
                batch.log_retrieval_state = LogRetrievalState.STREAM_ENDED
                await db.commit()

        except asyncio.CancelledError:
            logger.info(f"Log stream cancelled for pod {pod_name}")
            raise
        except Exception as e:
            logger.error(f"Stream error for pod {pod_name}: {e}", exc_info=True)
            async with async_session_maker() as db:
                batch = await self._get_batch(db)
                # Persist whatever was buffered but not yet flushed (already broadcast live), then
                # the interruption warning. Keep state STREAMING so it can be resumed.
                for msg, ts in pending:
                    await self._add_log_deduplicated(batch, db, msg, ts, broadcast=False)
                await self._add_log_deduplicated(
                    batch, db, f"WARNING: Log stream interrupted: {e}", datetime.utcnow()
                )
                await db.commit()

    async def _resume_streaming(self, batch: Batch, db: AsyncSession):
        """Resume streaming after backend restart"""
        if not batch.k8s_job_name:
            logger.warning(f"No K8s job name for resuming batch {self.batch_id}")
            return

        client = await self._get_k8s_client(batch, db)
        # End the read transaction before the K8s call; writes below re-open and commit.
        await db.commit()
        pod = await client.get_pod_for_job(batch.k8s_job_name)

        if not pod:
            # Pod deleted - switch to historical or unavailable
            logger.warning(f"Pod deleted for job {batch.k8s_job_name}")
            await self._handle_pod_deleted(batch, db)
            return

        pod_name = pod.metadata.name

        # Check if container still running
        if await client.is_pod_container_running(pod_name):
            # Still running - resume stream from checkpoint
            logger.info(f"Resuming stream from checkpoint for pod {pod_name}")
            await self._start_streaming(batch, pod_name, db)
        else:
            # Container terminated - retrieve remaining logs
            logger.info(f"Container terminated, retrieving remaining logs for pod {pod_name}")
            await self._retrieve_historical_logs(batch, pod_name, db)

    async def finalize_logs(self):
        """Called when job reaches terminal state"""
        logger.info(f"Finalizing logs for batch {self.batch_id}")

        async with async_session_maker() as db:
            batch = await self._get_batch(db)

            # Stop streaming if active
            if self.stream_task and not self.stream_task.done():
                logger.info(f"Cancelling active stream task")
                self.stream_task.cancel()
                try:
                    await self.stream_task
                except asyncio.CancelledError:
                    pass

            # Retrieve any remaining logs
            if not batch.k8s_job_name:
                logger.warning(f"No K8s job name for finalization")
                batch.log_retrieval_state = LogRetrievalState.UNAVAILABLE
                await db.commit()
                return

            client = await self._get_k8s_client(batch, db)
            # End the read transaction (batch fetch + possible cluster SELECT) before the K8s calls
            # below; the sub-helpers and the COMPLETE-state write re-open and commit as needed.
            await db.commit()
            pod = await client.get_pod_for_job(batch.k8s_job_name)
            if pod:
                pod_name = pod.metadata.name
                logger.info(f"Retrieving final logs from pod {pod_name}")

                # Get final logs that came after stream ended
                await self._retrieve_historical_logs(
                    batch, pod_name, db,
                    since_time=batch.log_stream_position
                )

                # Get final pod events
                await self._retrieve_pod_events(batch, pod_name, db)
            else:
                logger.warning(f"Pod not found for job {batch.k8s_job_name}")
                await self._handle_pod_deleted(batch, db)

            batch.log_retrieval_state = LogRetrievalState.COMPLETE
            await db.commit()
            logger.info(f"Log retrieval complete for batch {self.batch_id}")

    async def _retrieve_historical_logs(self, batch: Batch, pod_name: str, db: AsyncSession, since_time: Optional[str] = None):
        """Retrieve logs from terminated/stopped container"""
        # Resolve the client (may SELECT the cluster on first use) and set state in one
        # transaction, then commit so nothing is held across the K8s log fetch below. See
        # docs/plans/done/db-pool-commit-before-k8s-io.md.
        client = await self._get_k8s_client(batch, db)
        batch.log_retrieval_state = LogRetrievalState.HISTORICAL
        await db.commit()

        logger.info(f"Retrieving historical logs from pod {pod_name}, since_time={since_time}")

        # Retry logic
        for attempt in range(3):
            try:
                if attempt > 0:
                    await asyncio.sleep(2.0)

                # Get logs with optional since_time
                logs = await client.get_pod_logs(
                    pod_name,
                    since_time=since_time
                )

                if logs:
                    lines = logs.split('\n')
                    logger.info(f"Retrieved {len(lines)} log lines from pod {pod_name}")

                    for line in lines:
                        if line.strip():
                            await self._add_log_deduplicated(
                                batch, db, line, datetime.utcnow()
                            )

                    await db.commit()
                    return True
                else:
                    logger.warning(f"No logs retrieved from pod {pod_name} on attempt {attempt + 1}")

            except Exception as e:
                logger.warning(f"Historical log retrieval attempt {attempt + 1} failed: {e}")

        # Failed to retrieve
        await self._add_log_deduplicated(
            batch, db,
            "WARNING: Could not retrieve historical logs after 3 attempts",
            datetime.utcnow()
        )
        await db.commit()
        return False

    async def _retrieve_job_events(self, batch: Batch, db: AsyncSession):
        """Retrieve job-level events (quota, scheduling, etc.)"""
        if not batch.k8s_job_name:
            return

        logger.info(f"Retrieving job events for {batch.k8s_job_name}")
        client = await self._get_k8s_client(batch, db)
        # End any read transaction (client resolution may SELECT the cluster) before the K8s fetch.
        await db.commit()
        events = await client.get_job_events(batch.k8s_job_name)

        for event in events:
            event_id = self._event_id(event)
            if event_id not in self.events_retrieved:
                await self._add_log_deduplicated(
                    batch, db, f"[JOB EVENT] {event}", datetime.utcnow()
                )
                self.events_retrieved.add(event_id)

        await db.commit()

    async def _retrieve_pod_events(self, batch: Batch, pod_name: str, db: AsyncSession):
        """Retrieve pod-level events (image pull, container errors, etc.)"""
        logger.info(f"Retrieving pod events for {pod_name}")
        client = await self._get_k8s_client(batch, db)
        # End any read transaction (client resolution may SELECT the cluster) before the K8s fetch.
        await db.commit()
        events = await client.get_pod_events(pod_name)

        for event in events:
            event_id = self._event_id(event)
            if event_id not in self.events_retrieved:
                await self._add_log_deduplicated(
                    batch, db, f"[POD EVENT] {event}", datetime.utcnow()
                )
                self.events_retrieved.add(event_id)

        await db.commit()

    async def _handle_pod_deleted(self, batch: Batch, db: AsyncSession):
        """Handle case where pod was deleted by TTL"""
        await self._add_log_deduplicated(
            batch, db,
            "WARNING: Pod deleted by TTL controller - logs may be incomplete",
            datetime.utcnow()
        )
        batch.log_retrieval_state = LogRetrievalState.UNAVAILABLE
        await db.commit()

    async def _add_log_deduplicated(self, batch: Batch, db: AsyncSession, message: str, timestamp: datetime, broadcast: bool = True):
        """Add log with deduplication.

        Logs stay attributed to the batch's version (process_id, version), reached via
        batch.version.

        broadcast=False suppresses the WebSocket fan-out — used by the streaming flush, which
        broadcasts each line live as it arrives and only persists (in batches) at checkpoints.
        """
        process_id = batch.version.process_id
        version = batch.version.version

        # Check if exact message already exists (within 1 second window)
        stmt = select(ProcessLog).where(
            ProcessLog.process_id == process_id,
            ProcessLog.version == version,
            ProcessLog.message == message,
            ProcessLog.timestamp >= timestamp - timedelta(seconds=1),
            ProcessLog.timestamp <= timestamp + timedelta(seconds=1)
        ).limit(1)

        result = await db.execute(stmt)
        existing = result.scalar_one_or_none()

        if existing:
            # Duplicate - skip
            return

        # Add new log
        log_entry = ProcessLog(
            process_id=process_id,
            version=version,
            timestamp=timestamp,
            message=message
        )
        db.add(log_entry)

        # Broadcast to WebSocket (existing code)
        if broadcast:
            from backend.services.websocket_service import ws_manager
            await ws_manager.broadcast_log(process_id, log_entry.to_dict())

    def _event_id(self, event_message: str) -> str:
        """Generate unique ID for event (for deduplication)"""
        return hashlib.md5(event_message.encode()).hexdigest()

    def _should_checkpoint(self) -> bool:
        """Decide when to commit checkpoint (every 10 logs or 5 seconds)"""
        time_elapsed = (datetime.utcnow() - self._last_checkpoint_time).total_seconds()
        return self._checkpoint_counter >= 10 or time_elapsed >= 5
