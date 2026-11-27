from dataclasses import dataclass
from uuid import UUID

from aeo_platform.models import Job
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession


class JobLeaseLostError(RuntimeError):
    """Raised when a worker no longer owns the durable job lease."""


@dataclass(frozen=True)
class JobLease:
    job_id: UUID
    owner: str


async def assert_job_lease(session: AsyncSession, lease: JobLease | None) -> None:
    if lease is None:
        return
    owned_job_id = await session.scalar(
        select(Job.id)
        .where(
            Job.id == lease.job_id,
            Job.status == "running",
            Job.locked_by == lease.owner,
        )
        .with_for_update()
    )
    if owned_job_id is None:
        raise JobLeaseLostError("Worker no longer owns this job lease")
