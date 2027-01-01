# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Domain errors that callers must handle explicitly."""

class BudgetUnmintableError(RuntimeError): pass
class PayloadTooLargeError(ValueError): pass
class ConfigValidationError(ValueError): pass
class LockHeldError(RuntimeError):
    """Another run holds the lock. The fields are empty when the caller did not learn them."""

    def __init__(self, message: str, *, folder: str = "", holder_run_id: str = "") -> None:
        super().__init__(message)
        self.folder = folder
        self.holder_run_id = holder_run_id


class EngineAckError(RuntimeError): pass
class SignerHorizonExceededError(RuntimeError): pass
class DeadlineExceededError(RuntimeError): pass
class TriggerMismatchError(RuntimeError): pass
class MalformedResultError(ValueError): pass
class DoneMarkerTooLargeError(ValueError): pass
class CredentialExpiredError(RuntimeError): pass
class ConfigResolutionError(ValueError): pass
class SsmEnvError(ValueError): pass
