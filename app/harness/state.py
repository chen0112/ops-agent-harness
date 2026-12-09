from enum import Enum


class RunStatus(str, Enum):
    RUNNING = "running"
    AWAITING_APPROVAL = "awaiting_approval"
    COMPLETED = "completed"
    FAILED = "failed"
    LIMIT_EXCEEDED = "limit_exceeded"


TERMINAL = {RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.LIMIT_EXCEEDED}


class RunNotFound(LookupError):
    pass


class InvalidRunState(RuntimeError):
    pass
