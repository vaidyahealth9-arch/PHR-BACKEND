from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import json
import logging
import os
from typing import Optional

logger = logging.getLogger(__name__)


@dataclass
class OTPPolicy:
    otp_ttl_seconds: int = 300
    resend_cooldown_seconds: int = 30
    max_sends_per_hour: int = 5
    max_verify_attempts: int = 5
    verification_lock_minutes: int = 15


@dataclass
class OTPRecord:
    otp: Optional[str] = None
    expires_at: Optional[datetime] = None
    sent_at: Optional[datetime] = None
    send_timestamps: list[datetime] = field(default_factory=list)
    failed_attempts: int = 0
    locked_until: Optional[datetime] = None


class AuthLifecycleManager:
    _MAX_LOCAL_ENTRIES = 10_000

    def __init__(self, policy: OTPPolicy | None = None, redis_url: str | None = None):
        self.policy = policy or OTPPolicy()
        self.otp_records: dict[str, OTPRecord] = {}
        self._otp_evict_at: dict[str, float] = {}
        self.revoked_token_jti: set[str] = set()
        self._jti_evict_at: dict[str, float] = {}
        self._redis = None
        url = (redis_url if redis_url is not None else os.getenv("REDIS_URL", "")).strip()
        if url:
            try:
                import redis
                self._redis = redis.from_url(url, decode_responses=True, socket_timeout=2.0)
                logger.info("AuthLifecycleManager configured with Redis backend")
            except Exception as exc:
                logger.warning("Failed to initialize Redis client, using local/DB fallback: %s", exc)
                self._redis = None

    def _now(self) -> datetime:
        return datetime.now(timezone.utc)

    def _otp_key(self, phone_number: str) -> str:
        return f"phr:otp:{phone_number}"

    def _jti_key(self, jti: str) -> str:
        return f"phr:revoked_jti:{jti}"

    def _load_record(self, phone_number: str) -> OTPRecord:
        if self._redis is not None:
            try:
                raw = self._redis.get(self._otp_key(phone_number))
                if raw:
                    data = json.loads(raw)
                    return OTPRecord(
                        otp=data.get("otp"),
                        expires_at=datetime.fromisoformat(data["expires_at"]) if data.get("expires_at") else None,
                        sent_at=datetime.fromisoformat(data["sent_at"]) if data.get("sent_at") else None,
                        send_timestamps=[datetime.fromisoformat(ts) for ts in data.get("send_timestamps", [])],
                        failed_attempts=int(data.get("failed_attempts", 0)),
                        locked_until=datetime.fromisoformat(data["locked_until"]) if data.get("locked_until") else None,
                    )
            except Exception as exc:
                logger.warning("Redis OTP read failed, falling back to memory: %s", exc)

        if phone_number not in self.otp_records:
            self.otp_records[phone_number] = OTPRecord()
        return self.otp_records[phone_number]

    def _prune_local_caches(self) -> None:
        now_ts = self._now().timestamp()
        expired_phones = [k for k, exp in self._otp_evict_at.items() if exp <= now_ts]
        for k in expired_phones:
            self._otp_evict_at.pop(k, None)
            self.otp_records.pop(k, None)
        expired_jtis = [k for k, exp in self._jti_evict_at.items() if exp <= now_ts]
        for k in expired_jtis:
            self._jti_evict_at.pop(k, None)
            self.revoked_token_jti.discard(k)
        # Hard cap to avoid unbounded memory growth under spikes
        if len(self.otp_records) > self._MAX_LOCAL_ENTRIES:
            oldest = sorted(self._otp_evict_at.items(), key=lambda x: x[1])[: len(self.otp_records) - self._MAX_LOCAL_ENTRIES]
            for k, _ in oldest:
                self._otp_evict_at.pop(k, None)
                self.otp_records.pop(k, None)
        if len(self.revoked_token_jti) > self._MAX_LOCAL_ENTRIES:
            oldest = sorted(self._jti_evict_at.items(), key=lambda x: x[1])[: len(self.revoked_token_jti) - self._MAX_LOCAL_ENTRIES]
            for k, _ in oldest:
                self._jti_evict_at.pop(k, None)
                self.revoked_token_jti.discard(k)

    def _save_record(self, phone_number: str, record: OTPRecord) -> None:
        ttl = max(3600, self.policy.otp_ttl_seconds, self.policy.verification_lock_minutes * 60)
        if self._redis is not None:
            try:
                payload = {
                    "otp": record.otp,
                    "expires_at": record.expires_at.isoformat() if record.expires_at else None,
                    "sent_at": record.sent_at.isoformat() if record.sent_at else None,
                    "send_timestamps": [ts.isoformat() for ts in record.send_timestamps],
                    "failed_attempts": record.failed_attempts,
                    "locked_until": record.locked_until.isoformat() if record.locked_until else None,
                }
                self._redis.setex(self._otp_key(phone_number), ttl, json.dumps(payload))
                return
            except Exception as exc:
                logger.warning("Redis OTP write failed, falling back to memory: %s", exc)
        self._prune_local_caches()
        self.otp_records[phone_number] = record
        self._otp_evict_at[phone_number] = self._now().timestamp() + ttl

    def _record(self, phone_number: str) -> OTPRecord:
        return self._load_record(phone_number)

    def can_send_otp(self, phone_number: str, now: datetime | None = None) -> tuple[bool, dict | None]:
        current = now or self._now()
        record = self._record(phone_number)

        # enforce resend cooldown
        if record.sent_at is not None:
            retry_after = (record.sent_at + timedelta(seconds=self.policy.resend_cooldown_seconds) - current).total_seconds()
            if retry_after > 0:
                return (
                    False,
                    {
                        "code": "OTP_RESEND_COOLDOWN",
                        "message": "Please wait before requesting another OTP",
                        "details": {"retry_after_seconds": int(retry_after)},
                    },
                )

        # enforce sends-per-hour limit
        one_hour_ago = current - timedelta(hours=1)
        record.send_timestamps = [ts for ts in record.send_timestamps if ts >= one_hour_ago]
        if len(record.send_timestamps) >= self.policy.max_sends_per_hour:
            retry_after = (min(record.send_timestamps) + timedelta(hours=1) - current).total_seconds()
            return (
                False,
                {
                    "code": "OTP_RATE_LIMITED",
                    "message": "Too many OTP requests. Please try again later",
                    "details": {"retry_after_seconds": max(1, int(retry_after))},
                },
            )

        return True, None

    def issue_otp(self, phone_number: str, otp: str, now: datetime | None = None) -> OTPRecord:
        current = now or self._now()
        record = self._record(phone_number)

        record.otp = otp
        record.sent_at = current
        record.expires_at = current + timedelta(seconds=self.policy.otp_ttl_seconds)
        record.send_timestamps.append(current)
        record.failed_attempts = 0
        record.locked_until = None
        self._save_record(phone_number, record)

        return record

    def verify_otp(self, phone_number: str, otp_input: str, now: datetime | None = None) -> tuple[bool, dict | None]:
        current = now or self._now()
        record = self._record(phone_number)

        if not record.otp:
            return (
                False,
                {
                    "code": "OTP_NOT_REQUESTED",
                    "message": "No active OTP found. Please request a new OTP",
                },
            )

        if record.locked_until and current < record.locked_until:
            retry_after = int((record.locked_until - current).total_seconds())
            return (
                False,
                {
                    "code": "OTP_VERIFICATION_LOCKED",
                    "message": "Too many invalid attempts. Try again later",
                    "details": {"retry_after_seconds": max(1, retry_after)},
                },
            )

        if record.expires_at and current > record.expires_at:
            return (
                False,
                {
                    "code": "OTP_EXPIRED",
                    "message": "OTP has expired. Please request a new OTP",
                },
            )

        if otp_input != record.otp:
            record.failed_attempts += 1
            remaining_attempts = self.policy.max_verify_attempts - record.failed_attempts

            if record.failed_attempts >= self.policy.max_verify_attempts:
                record.locked_until = current + timedelta(minutes=self.policy.verification_lock_minutes)
                self._save_record(phone_number, record)
                return (
                    False,
                    {
                        "code": "OTP_VERIFICATION_LOCKED",
                        "message": "Too many invalid attempts. Try again later",
                        "details": {"retry_after_seconds": self.policy.verification_lock_minutes * 60},
                    },
                )

            self._save_record(phone_number, record)
            return (
                False,
                {
                    "code": "INVALID_OTP",
                    "message": "Invalid OTP",
                    "details": {"remaining_attempts": remaining_attempts},
                },
            )

        # Success: consume OTP
        record.otp = None
        record.expires_at = None
        record.failed_attempts = 0
        record.locked_until = None
        self._save_record(phone_number, record)

        return True, None

    def revoke_token_jti(self, jti: str | None, ttl_seconds: int = 7 * 24 * 3600) -> None:
        if not jti:
            return
        ttl = max(60, ttl_seconds)
        if self._redis is not None:
            try:
                self._redis.setex(self._jti_key(jti), ttl, "1")
                return
            except Exception as exc:
                logger.warning("Redis JTI revoke failed, falling back to memory: %s", exc)
        self._prune_local_caches()
        self.revoked_token_jti.add(jti)
        self._jti_evict_at[jti] = self._now().timestamp() + ttl

    def is_token_revoked(self, jti: str | None) -> bool:
        if not jti:
            return False
        self._prune_local_caches()
        if jti in self.revoked_token_jti:
            return True
        if self._redis is not None:
            try:
                return bool(self._redis.exists(self._jti_key(jti)))
            except Exception as exc:
                logger.warning("Redis JTI lookup failed: %s", exc)
        return False

    def reset(self) -> None:
        self.otp_records.clear()
        self._otp_evict_at.clear()
        self.revoked_token_jti.clear()
        self._jti_evict_at.clear()
