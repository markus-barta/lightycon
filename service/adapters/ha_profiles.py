"""Private integration-specific recovery admission. See the versioned review
records in docs/ha-integration-profiles.json. Source review is not commissioning.
Unknown queues, retries or observation provenance keep a binding unbound.
"""

from dataclasses import dataclass
import json
import math
from pathlib import Path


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
    fetch_seconds: float = 0
    observation_rule: str = "attested"

    @property
    def eligible(self):
        return (self.reviewed is True
                and all(isinstance(v, str) and 1 <= len(v) <= 128
                        for v in (self.integration, self.version, self.core_release))
                and type(self.attempts) is int and 1 <= self.attempts <= 100
                and all(type(v) in (int, float) and math.isfinite(v) and 0 <= v <= 86400
                        for v in (self.admission_seconds, self.attempt_seconds, self.backoff_seconds,
                                  self.deferred_seconds, self.device_seconds, self.report_seconds))
                and type(self.fetch_seconds) in (int, float)
                and math.isfinite(self.fetch_seconds) and 0 <= self.fetch_seconds <= 86400
                and self.observation_rule in ("attested", "reported", "continuous-events", "direct-hue")
                and self.report_seconds <= 300 and self.attempt_seconds > 0 and self.device_seconds > 0)

    @property
    def window(self):
        return self.window_for(0)

    def window_for(self, transition):
        if type(transition) not in (int, float) or not math.isfinite(transition) or not 0 <= transition <= 3600:
            raise ValueError()
        # Intentionally conservative: the complete allowance follows closure,
        # including attempts that might already have executed during D.
        allowance = (self.admission_seconds + self.attempts * self.attempt_seconds
                     + self.backoff_seconds + self.deferred_seconds + transition + self.device_seconds)
        return math.ceil(2 * allowance / 10) * 10

    @property
    def commissioning_review(self):
        return self.window > 300

    @staticmethod
    def backed_off_window(normal, k):
        # Saturate before exponentiation: an unbounded incident counter cannot
        # allocate a huge integer. The cap never shortens a long normal window.
        return max(normal, min((2 ** min(k, 10)) * normal, 600))


def eligible_profile(profile):
    return isinstance(profile, HARecoveryProfile) and profile.eligible


def reviewed_profile(integration):
    """Select by the privately reviewed providing integration, never by brand.

    No discovery, registry requests or best-effort profile substitution. The
    versioned review file is shipped alongside the service source tree.
    """
    try:
        review = json.loads((Path(__file__).resolve().parents[2]
                             / "docs/ha-integration-profiles.json").read_text())
        row = review["integrations"][integration]
        profile = HARecoveryProfile(integration, row["profile_version"], review["core_release"],
            **{name: row[name] for name in (
                "admission_seconds", "attempts", "attempt_seconds", "backoff_seconds",
                "deferred_seconds", "device_seconds", "report_seconds", "fetch_seconds", "observation_rule")},
            reviewed=review["status"] == "reviewed-assumptions" and row["eligible"] is True)
        return profile if profile.eligible and profile.window == row["S_seconds"] else None
    except (OSError, ValueError, KeyError, TypeError):
        return None
