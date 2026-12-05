"""Private integration-specific recovery admission. See the versioned review
records in docs/ha-integration-profiles.json. Source review is not commissioning.
Unknown queues, retries or observation provenance keep a binding unbound.
"""

from dataclasses import dataclass
import math


@dataclass(frozen=True, repr=False)
class HARecoveryProfile:
    integration: str
    version: str
    core_release: str
    admission_seconds: float
    attempts: int
    attempt_seconds: float
    backoff_seconds: float
    deferred_seconds: float
    device_seconds: float
    report_seconds: float
    reviewed: bool = False

    @property
    def eligible(self):
        return (self.reviewed is True
                and all(isinstance(v, str) and 1 <= len(v) <= 128
                        for v in (self.integration, self.version, self.core_release))
                and type(self.attempts) is int and 1 <= self.attempts <= 100
                and all(type(v) in (int, float) and math.isfinite(v) and 0 <= v <= 86400
                        for v in (self.admission_seconds, self.attempt_seconds, self.backoff_seconds,
                                  self.deferred_seconds, self.device_seconds, self.report_seconds))
                # The bounded history also covers a 3600-second transition.
                and self.report_seconds <= 300 and self.attempt_seconds > 0 and self.device_seconds > 0)

    @property
    def window(self):
        # Intentionally conservative: the complete allowance follows closure,
        # including attempts that might already have executed during D.
        return (self.admission_seconds + self.attempts * self.attempt_seconds
                + self.backoff_seconds + self.deferred_seconds + self.device_seconds)


def eligible_profile(profile):
    return isinstance(profile, HARecoveryProfile) and profile.eligible
