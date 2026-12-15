"""
Requests Table.

Define production request persistence and API schemas, coordinate parametric
job operations, and log request status transitions.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from operator import attrgetter
from typing import overload

from pydantic import BaseModel, ConfigDict, Field, field_serializer
from sqlalchemy import TEXT, TIMESTAMP, Enum, ForeignKey, Integer, event, inspect, select
from sqlalchemy.exc import MultipleResultsFound, NoResultFound
from sqlalchemy.orm import Mapped, joinedload, mapped_column, relationship

from productionsystem.git_client import GitAuthenticationError, GitUnavailableError
from productionsystem.utils import timestamp
from ..enums import LocalStatus
from ..registry import managed_session
from ..SQLTableBase import SQLTableBase
from . import ParametricJob, ParametricJobCreate, ParametricJobs
from .Users import User, Users


class Request(BaseModel):
    """
    JSON-serialisable schema for a Requests row.

    Attributes:
        id (int): Production request identifier.
        description (str): User-supplied request description.
        requester_id (int): Requesting user's identifier.
        request_date (datetime): Creation time, serialized in UTC.
        status (LocalStatus): Local state, serialized as a capitalized name.
        timestamp (datetime): Last update time, serialized in UTC.
        log (str): Timestamped client-visible messages.
        parametric_jobs (list[ParametricJob]): Nested job summaries.
        requester (User): Nested requester details.
    """
    model_config = ConfigDict(from_attributes=True, validate_assignment=True)

    id: int = Field(frozen=True)
    description: str = Field(frozen=True)
    requester_id: int = Field(frozen=True)
    request_date: datetime = Field(frozen=True)
    status: LocalStatus = Field(frozen=True)
    timestamp: datetime = Field(frozen=True)
    log: str = Field(frozen=True)
    parametric_jobs: list[ParametricJob] = Field(default_factory=list, frozen=True)
    requester: User = Field(frozen=True)

    @field_serializer("status")
    def _serialize_status(self, value: LocalStatus) -> str:
        """
        Serialize a local status enum using its display name.
        
        Args:
            value: Local status enum value from the model field.

        Returns:
            str: Capitalized local status name for API responses.
        """
        return value.name.capitalize()

    @field_serializer("request_date", "timestamp")
    def _serialize_datetime(self, value: datetime) -> str:
        """
        Serialize a request datetime in the API's string representation.
        
        Args:
            value: Request datetime or update timestamp from the model field.

        Returns:
            str: UTC ISO-like timestamp string for API responses.
        """
        if value.tzinfo is None:
            # Database returned a naive value as not all are timezone-aware; this assumes it was stored as UTC.
            value = value.replace(tzinfo=timezone.utc)
        else:
            value = value.astimezone(timezone.utc)

        return value.isoformat(" ")


class RequestCreate(BaseModel):
    """
    Input schema for creating a request and its parametric jobs.

    Attributes:
        description (str): User-supplied description. Defaults to an empty string.
        parametric_jobs (list[ParametricJobCreate]): Job definitions to create.
                                                     Defaults to an empty list.
    """
    description: str = ""
    parametric_jobs: list[ParametricJobCreate] = Field(default_factory=list)


class Requests(SQLTableBase):
    """
    Requests SQL Table.

    Own parametric jobs with delete-orphan cascading and associate each request
    with its requester. Coordinate submission and monitoring while storing
    lifecycle state, timestamps, and a client-visible log.
    """
    __tablename__ = 'requests'
    classtype: Mapped[str] = mapped_column(TEXT)
    __mapper_args__ = {'polymorphic_on': classtype,
                       'polymorphic_identity': 'requests',
                       'with_polymorphic': '*'}
    id: Mapped[int] = mapped_column(Integer, primary_key=True)  # pylint: disable=invalid-name
    description: Mapped[str] = mapped_column(TEXT, nullable=True)
    requester_id: Mapped[int] = mapped_column(Integer, ForeignKey('users.id'), nullable=False)
    request_date: Mapped[datetime] = mapped_column(TIMESTAMP, nullable=False, default=lambda: datetime.now(timezone.utc))
    status: Mapped[LocalStatus] = mapped_column(Enum(LocalStatus), nullable=False, default=LocalStatus.REQUESTED)
    timestamp: Mapped[datetime] = mapped_column(TIMESTAMP, nullable=False, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))
    log: Mapped[str] = mapped_column(TEXT, nullable=False, default="")
    parametric_jobs: Mapped[list[ParametricJobs]] = relationship("ParametricJobs", cascade="all, delete-orphan")
    requester: Mapped[Users] = relationship(Users)
    logger = logging.getLogger(__name__).getChild(__qualname__)


    def _clientlog(self, log: str):
        """
        Append a message to the request's client-visible log.
        
        Args:
            log: Message to append to the request log with a timestamp.
        """
        if self.log is None:
            self.log = ''  # default NULL sometimes
        self.log += "%s %s\n" % (timestamp(), log)

    def add(self):
        """
        Add self to the DB.

        Insert this request in a managed transaction, then flush and refresh it
        so database-generated identifiers and defaults are available locally.
        """
        with managed_session() as session:
            session.add(self)
            session.flush()
            session.refresh(self)

    def remove(self):
        """
        Remove self from the DB.

        Delete this request in a managed transaction. Its parametric jobs and
        their DIRAC job records follow the configured relationship cascades.
        """
        with managed_session() as session:
            session.delete(self)

    def update(self):
        """
        Update the DB with current values.

        Merge this request into a managed session. The transaction commits on
        success and rolls back and re-raises database failures.
        """
        with managed_session() as session:
            session.merge(self)

    def submit(self):
        """
        Submit Request.

        Submit each associated parametric job in order and append a client-log
        entry. Submission failures are logged and change the request state to
        ``FAILED``; this method does not persist the request itself.
        """
        self._clientlog("Submitting request %s" % self.id)
        self.logger.info("Submitting request %s", self.id)
        try:
            for job in self.parametric_jobs:  # pyright: ignore[reportGeneralTypeIssues]
                job.submit()
        except BaseException as err:
            self._clientlog("Unhandled exception while submitting request\n%s" % err)
            self.logger.exception("Unhandled exception while submitting request %s", self.id)
            self.status = LocalStatus.FAILED

    def monitor(self):
        """
        Update request status.

        Returns:
            None. Updates this request status from its parametric jobs.
        """
        self.logger.info("Monitoring request %s", self.id)
        if not self.parametric_jobs:
            self._clientlog("No parametric jobs present to monitor, changing status to Unknown")
            self.logger.warning("No parametric jobs associated with request: %d. "
                                "returning status unknown", self.id)
            self.status = LocalStatus.UNKNOWN
            return

        status = LocalStatus.UNKNOWN
        for job in self.parametric_jobs:  # pyright: ignore[reportGeneralTypeIssues]
            try:
                job.monitor()
            # get rid of this if parametricjob catches everything. Only when sure as it's complex
            except BaseException as err:
                self._clientlog("Unhandled exception monitoring ParametricJob %s\n%s" % (job.id, err))
                self.logger.exception("Unhandled exception monitoring ParametricJob %s", job.id)
                job.status = LocalStatus.UNKNOWN
            status = max(status, job.status)

        if status != self.status:
            self.status = status

    @classmethod
    def delete(cls, request_id: int):
        """
        Delete a requests from the DB.

        Args:
            request_id: Request ID to delete from the database.

        Raises:
            ValueError: If `request_id` cannot be converted to an integer.
            NoResultFound: If no request exists with the requested ID.
            MultipleResultsFound: If more than one request matches the ID.
        """
        try:
            request_id = int(request_id)
        except ValueError:
            cls.logger.error("Request id: %r should be of type int "
                             "(or convertable to int)", request_id)
            raise

        with managed_session() as session:
            try:
                request = session.scalars(
                    select(cls)
                    .where(cls.id == request_id)
                    ).one()
            except NoResultFound:
                cls.logger.warning("No result found for request id: %d", request_id)
                raise
            except MultipleResultsFound:
                cls.logger.error("Multiple results found for request id: %d", request_id)
                raise
            session.delete(request)
            cls.logger.info("Request %d deleted.", request_id)


    @classmethod
    def _create_parametric_jobs(cls, requester_id: int, validated_request_data: RequestCreate) -> list[ParametricJobs]:
        """Construct all jobs for one request; subclasses may share per-request state here."""
        return [
            ParametricJobs(id=job_id, requester_id=requester_id, **job_values.model_dump())
            for job_id, job_values in enumerate(validated_request_data.parametric_jobs, start=1)
        ]

    @classmethod
    def create(cls, *, requester_id: int, validated_request_data: RequestCreate) -> Requests:
        """
        Create new request in DB.

        Args:
            requester_id (int): The id of the requester.
            validated_request_data (RequestCreate): New request data.

        Raises:
            ValueError: If there is an error creating parametric jobs due to bad input.

        Returns:
            Requests: The newly created request object.
        """
        try:
            parametricjobs = cls._create_parametric_jobs(requester_id, validated_request_data)
        except (GitUnavailableError, GitAuthenticationError):
            raise
        except ValueError:
            raise
        except Exception as err:
            cls.logger.exception("Error creating parametric jobs, bad input: %s\n%s",
                                 err,
                                 validated_request_data.model_dump())
            raise ValueError("Error creating parametric jobs, bad input") from err 

        try:
            request = cls(
                requester_id=requester_id,
                **(validated_request_data.model_dump() | {"parametric_jobs": parametricjobs}),
            )
        except (GitUnavailableError, GitAuthenticationError):
            raise
        except Exception as err:
            cls.logger.exception("Error creating request, bad input: %s\n%s",
                                 err,
                                 validated_request_data.model_dump() | {"parametric_jobs": parametricjobs})
            raise ValueError("Error creating request, bad input") from err

        if not parametricjobs:
            request._clientlog("No parametricjobs associated with new request.")
            cls.logger.warning("No parametricjobs associated with new request.")

        with managed_session() as session:
            session.add(request)
            session.flush()
            session.refresh(request)

        return request


    @overload
    @classmethod
    def get(cls,
            *,
            load_user: bool = False,
            load_parametricjobs: bool = False) -> list[Requests]:
        """
        Retrieve all requests with optional eager-loaded relationships.

        Args:
            load_user (bool): Eager-load requesters. Defaults to False.
            load_parametricjobs (bool): Eager-load parametric and DIRAC jobs.
                Defaults to False.

        Returns:
            list[Requests]: Requests sorted by identifier.
        """
        ...

    @overload
    @classmethod
    def get(cls,
            *,
            request_id: list[int],
            load_user: bool = False, load_parametricjobs: bool = False) -> list[Requests]:
        """
        Retrieve requests whose identifiers occur in a list.

        Args:
            request_id (list[int]): Request identifiers to include.
            load_user (bool): Eager-load requesters. Defaults to False.
            load_parametricjobs (bool): Eager-load parametric and DIRAC jobs.
                Defaults to False.

        Returns:
            list[Requests]: Matching requests sorted by identifier.
        """
        ...

    @overload
    @classmethod
    def get(cls,
            *,
            request_id: int,
            load_user: bool = False,
            load_parametricjobs: bool = False) -> Requests:
        """
        Retrieve one request by identifier.

        Args:
            request_id (int): Request identifier to match.
            load_user (bool): Eager-load the requester. Defaults to False.
            load_parametricjobs (bool): Eager-load parametric and DIRAC jobs.
                Defaults to False.

        Returns:
            Requests: The uniquely matching request.

        Raises:
            NoResultFound: If no request matches.
            MultipleResultsFound: If multiple requests match.
        """
        ...

    @overload
    @classmethod
    def get(cls,
            *,
            user_id: int,
            load_user: bool = False,
            load_parametricjobs: bool = False) -> list[Requests]:
        """
        Retrieve requests belonging to one user.

        Args:
            user_id (int): Requesting user's identifier.
            load_user (bool): Eager-load requesters. Defaults to False.
            load_parametricjobs (bool): Eager-load parametric and DIRAC jobs.
                Defaults to False.

        Returns:
            list[Requests]: Matching requests sorted by identifier.
        """
        ...

    @overload
    @classmethod
    def get(cls,
            *,
            user_id: None,
            load_user: bool = False,
            load_parametricjobs: bool = False) -> list[Requests]:
        """
        Retrieve requests without applying a requester filter.

        Args:
            user_id (None): Explicitly disable the requester filter.
            load_user (bool): Eager-load requesters. Defaults to False.
            load_parametricjobs (bool): Eager-load parametric and DIRAC jobs.
                Defaults to False.

        Returns:
            list[Requests]: All requests sorted by identifier.
        """
        ...

    @overload
    @classmethod
    def get(cls,
            *,
            status: list[str],
            load_user: bool = False,
            load_parametricjobs: bool = False) -> list[Requests]:
        """
        Retrieve requests in selected lifecycle states.

        Args:
            status (list[str]): Status values to include in the query.
            load_user (bool): Eager-load requesters. Defaults to False.
            load_parametricjobs (bool): Eager-load parametric and DIRAC jobs.
                Defaults to False.

        Returns:
            list[Requests]: Matching requests sorted by identifier.
        """
        ...

    @overload
    @classmethod
    def get(cls,
            *,
            status: list[LocalStatus],
            load_user: bool = False,
            load_parametricjobs: bool = False) -> list[Requests]:
        """
        Retrieve requests in selected lifecycle states.

        Args:
            status (list[LocalStatus]): Status values to include in the query.
            load_user (bool): Eager-load requesters. Defaults to False.
            load_parametricjobs (bool): Eager-load parametric and DIRAC jobs.
                Defaults to False.

        Returns:
            list[Requests]: Matching requests sorted by identifier.
        """
        ...

    @overload
    @classmethod
    def get(cls,
            *,
            request_id: int,
            user_id: int,
            load_user: bool = False,
            load_parametricjobs: bool = False) -> Requests:
        """
        Retrieve one request constrained to a specific requester.

        Args:
            request_id (int): Request identifier to match.
            user_id (int): Requesting user's identifier.
            load_user (bool): Eager-load the requester. Defaults to False.
            load_parametricjobs (bool): Eager-load parametric and DIRAC jobs.
                Defaults to False.

        Returns:
            Requests: The uniquely matching request.

        Raises:
            NoResultFound: If no request matches both identifiers.
            MultipleResultsFound: If multiple requests match both identifiers.
        """
        ...

    @overload
    @classmethod
    def get(cls,
            *,
            request_id: int,
            user_id: None,
            load_user: bool = False,
            load_parametricjobs: bool = False) -> Requests:
        """
        Retrieve one request without applying a requester filter.

        Args:
            request_id (int): Request identifier to match.
            user_id (None): Explicitly disable the requester filter.
            load_user (bool): Eager-load the requester. Defaults to False.
            load_parametricjobs (bool): Eager-load parametric and DIRAC jobs.
                Defaults to False.

        Returns:
            Requests: The uniquely matching request.

        Raises:
            NoResultFound: If no request matches.
            MultipleResultsFound: If multiple requests match.
        """
        ...

    @overload
    @classmethod
    def get(cls,
            *,
            user_id: int,
            status: list[str],
            load_user: bool = False,
            load_parametricjobs: bool = False) -> list[Requests]:
        """
        Retrieve a user's requests in selected lifecycle states.

        Args:
            user_id (int): Requesting user's identifier.
            status (list[str]): Status values to include in the query.
            load_user (bool): Eager-load requesters. Defaults to False.
            load_parametricjobs (bool): Eager-load parametric and DIRAC jobs.
                Defaults to False.

        Returns:
            list[Requests]: Matching requests sorted by identifier.
        """
        ...

    @classmethod
    def get(cls,
            *,
            request_id: int | list[int] | None = None,
            user_id: int | None = None,
            status: list[str] | list[LocalStatus] | None = None,
            load_user: bool = False,
            load_parametricjobs: bool = False) -> Requests | list[Requests]:
        """
        Get requests from the database.

        Get all requests from the database or explicitly those with a given request_id, user_id or status.
       
        Args:
            request_id (int | list[int] | None): request id/ids to extract. Defaults to None.
            user_id (int | None): user id to extract. Defaults to None.
            status (list[str] | list[LocalStatus] | None): status values to filter by. Defaults to None.
            load_user (bool): whether to load the user information. Defaults to False.
            load_parametricjobs (bool): whether to load the parametric jobs. Defaults to False.

        Raises:
            TypeError: if the provided arguments are of incorrect type.
            NoResultFound: If no request matches the given criteria when integer request_id is provided.
            MultipleResultsFound: If multiple requests match the given criteria when integer request_id is provided.

        Returns:
            Requests | list[Requests]: the retrieved request(s) from the database.
        """
        if request_id is not None:
            try:
                if isinstance(request_id, (list, tuple)):
                    request_id = [int(i) for i in request_id]
                else:
                    request_id = int(request_id)
            except ValueError as err:
                cls.logger.error("Request id: %r should be of type int (or convertable to int)", request_id)
                raise TypeError(f"Request id: {request_id!r} should be of type int (or convertable to int).") from err

        if user_id is not None:
            try:
                user_id = int(user_id)
            except ValueError as err:
                cls.logger.error("User id: %r should be of type int (or convertable to int)", user_id)
                raise TypeError(f"User id: {user_id!r} should be of type int (or convertable to int).") from err

        if status is not None and not isinstance(status, (list, tuple)):
            cls.logger.error("Status: %r should be of type list/tuple", status)
            raise TypeError(f"Status: {status!r} should be of type list/tuple.")

        with managed_session() as session:
            stmt = select(cls)
            if load_user:
                stmt = stmt.options(joinedload(cls.requester, innerjoin=True))
            if load_parametricjobs:
                stmt = stmt.options(joinedload(cls.parametric_jobs.of_type(ParametricJobs))
                                    .joinedload(ParametricJobs.dirac_jobs))
            if user_id is not None:
                stmt = stmt.where(cls.requester_id == user_id)
            if status is not None:
                stmt = stmt.where(cls.status.in_(status))  # pyright: ignore[reportAttributeAccessIssue]

            if request_id is None:
                requests = session.execute(stmt).unique().scalars().all()
                requests.sort(key=attrgetter('id'))
                return requests

            if isinstance(request_id, (list, tuple)):
                requests = session.execute(
                    stmt.where(cls.id.in_(request_id))
                ).unique().scalars().all()
                requests.sort(key=attrgetter('id'))
                return requests

            try:
                request = session.execute(
                    stmt.where(cls.id == request_id)
                ).unique().scalar_one()
            except NoResultFound:
                cls.logger.warning("No result found for request id: %d", request_id)
                raise
            except MultipleResultsFound:
                cls.logger.error("Multiple results found for request id: %d", request_id)
                raise
            return request

    @classmethod
    def get_reschedules(cls):
        """
        Get Requests with ParametricJobs to reschedule.

        Returns:
            list[Requests]: Failed requests containing parametric jobs marked for reschedule.
        """
        with managed_session() as session:
            requests = session.execute(
                select(cls)
                .options(joinedload(cls.parametric_jobs.of_type(ParametricJobs)).joinedload(ParametricJobs.dirac_jobs))
                .where(cls.status == LocalStatus.FAILED)
                .join(cls.parametric_jobs.of_type(ParametricJobs))
                .where(ParametricJobs.reschedule == True)  # reschedule comes from joining the parametricjobs table.
            ).unique().scalars().all()
            return requests


@event.listens_for(Requests.status, "set", propagate=True)
def intercept_status_set(target, newvalue, oldvalue, _):
    """
    Intercept status transitions.

    Args:
        target: Request whose status is being changed.
        newvalue: New local status assigned to the request.
        oldvalue: Previous local status before the assignment.
        _: SQLAlchemy event initiator, unused.
    """
    # will catch updates in detached state and again when we merge it into session
    if not inspect(target).detached and oldvalue != newvalue:
        target._clientlog("Request %d transitioned from status %s to %s" % (target.id, oldvalue.name, newvalue.name))
        target.logger.info("Request %d transitioned from status %s to %s",
                           target.id, oldvalue.name, newvalue.name)
