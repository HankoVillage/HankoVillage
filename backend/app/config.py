from typing import Literal

from pydantic import SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import URL

MIN_SECRET_LENGTH = 43
PLACEHOLDER_PREFIX = "change-me"
GOOGLE_CLIENT_ID_SUFFIX = ".apps.googleusercontent.com"
# Paper A test environment only (branch feat/paper-a-withdrawal): this branch runs on the same
# server and instance principal as production, so IAM cannot keep it away from production buckets.
# Remove this check if any of this code is ever merged into main.
TEST_BUCKET_PREFIX = "hanko-test-"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(hide_input_in_errors=True)

    postgres_user: str
    postgres_password: SecretStr
    postgres_db: str
    db_host: str = "db"
    db_port: int = 5432

    jwt_access_secret: SecretStr
    jwt_signup_secret: SecretStr

    kakao_native_app_key: str
    google_web_client_id: str

    # Photo storage: "local" keeps files in a folder (laptop), "oci" uses Object Storage (server).
    storage_backend: Literal["local", "oci"] = "local"
    local_storage_dir: str = "/app/storage"
    oci_region: str = "ap-tokyo-1"
    oci_private_bucket: str = "hanko-private"

    # Daily DB backup (deploy/backup.sh). The server may only create and list objects in this bucket.
    oci_backup_bucket: str = "hanko-backup"
    # OCI Notifications topic for backup failure emails. Empty on laptops: alerts are skipped.
    backup_alert_topic_id: str | None = None

    # Withdrawal records (paper A): one object per withdrawn account, used to delete the account
    # again after a restore from backup. Kept in their own bucket, not the backup bucket, because
    # the server must read and delete them, while backups stay create-and-list only.
    oci_records_bucket: str = "hanko-records"
    # How long a record is kept (retention rule and lifecycle rule of the records bucket):
    # backups 14 days + lifecycle day rounding 1 + lifecycle runs once a day 1 + margin 1 = 17 days.
    # The re-purge refuses a backup older than this minus DELTA minus clock skew. Tests set minutes.
    withdrawal_record_retention_seconds: int = 17 * 24 * 60 * 60
    # DELTA: an attempt still pending this long after requested_at is cancelled by the cleanup
    # script, and a backup whose snapshot holds such an attempt is thrown away (paper: 5 minutes).
    withdrawal_delta_seconds: int = 5 * 60
    # Done attempts whose photos are still not deleted after this long are reported to a person,
    # before the intent record (the only place with the photo keys) expires.
    withdrawal_photo_report_seconds: int = 15 * 24 * 60 * 60
    # epsilon: allowed clock difference between this server and OCI (record expiry). Measured
    # 2026-12-17: NTP synchronized, 0 s difference at 1 s resolution. The re-purge refuses a backup
    # older than retention - DELTA - epsilon.
    withdrawal_clock_skew_seconds: int = 10 * 60
    # Time budget of the withdrawal answer (design section 7): the app's HTTP client gives up after
    # 10 s (OkHttp default read timeout), the target is 8 s. Each budget is split evenly over the
    # statements of its part (PostgreSQL 16 limits each statement, not a whole transaction).
    withdrawal_before_record_budget_ms: int = 1000  # T1 and the read before the record
    withdrawal_t2_budget_ms: int = 3000
    oci_records_connect_timeout_seconds: float = 1.0
    oci_records_read_timeout_seconds: float = 2.0
    # Server-side Kakao unlink after a withdrawal (POST /v1/user/unlink with the Admin key).
    # Secret: only in .env. Empty = not configured; the unlink is then left for the cleanup script.
    kakao_admin_key: str = ""
    kakao_api_base: str = "https://kapi.kakao.com"
    kakao_unlink_timeout_seconds: float = 3.0

    @property
    def database_url(self) -> URL:
        # URL.create escapes special characters (@ : / #) in the password,
        # and str() of the result hides the password as ***.
        return URL.create(
            drivername="postgresql+psycopg",
            username=self.postgres_user,
            password=self.postgres_password.get_secret_value(),
            host=self.db_host,
            port=self.db_port,
            database=self.postgres_db,
        )

    @model_validator(mode="after")
    def check_postgres_password(self) -> "Settings":
        value = self.postgres_password.get_secret_value()
        if not value or value.startswith(PLACEHOLDER_PREFIX):
            raise ValueError("POSTGRES_PASSWORD is still empty or the placeholder value from .env.example. Replace it with a random value.")
        return self

    @model_validator(mode="after")
    def check_jwt_secrets(self) -> "Settings":
        access = self.jwt_access_secret.get_secret_value()
        signup = self.jwt_signup_secret.get_secret_value()
        for name, value in (("JWT_ACCESS_SECRET", access), ("JWT_SIGNUP_SECRET", signup)):
            if value.startswith(PLACEHOLDER_PREFIX):
                raise ValueError(f"{name} is still the placeholder value from .env.example. Replace it with a random value.")
            if len(value) < MIN_SECRET_LENGTH:
                raise ValueError(f"{name} is too short (minimum {MIN_SECRET_LENGTH} characters). Generate one with: python3 -c 'import secrets; print(secrets.token_urlsafe(48))'")
        if access == signup:
            raise ValueError("JWT_ACCESS_SECRET and JWT_SIGNUP_SECRET must be different. Replace one of them with a new random value.")
        return self

    @model_validator(mode="after")
    def check_kakao_native_app_key(self) -> "Settings":
        if not self.kakao_native_app_key or self.kakao_native_app_key.startswith(PLACEHOLDER_PREFIX):
            raise ValueError("KAKAO_NATIVE_APP_KEY is not set. Copy the native app key from Kakao Developers into .env.")
        return self

    @model_validator(mode="after")
    def check_google_web_client_id(self) -> "Settings":
        value = self.google_web_client_id
        if not value or value.startswith(PLACEHOLDER_PREFIX) or not value.endswith(GOOGLE_CLIENT_ID_SUFFIX):
            raise ValueError(f"GOOGLE_WEB_CLIENT_ID is not set. Copy the Web application client ID (ends with {GOOGLE_CLIENT_ID_SUFFIX}) from Google Cloud Console into .env.")
        return self

    @model_validator(mode="after")
    def check_test_buckets_only(self) -> "Settings":
        if self.storage_backend != "oci":
            return self
        for name, value in (
            ("OCI_PRIVATE_BUCKET", self.oci_private_bucket),
            ("OCI_BACKUP_BUCKET", self.oci_backup_bucket),
            ("OCI_RECORDS_BUCKET", self.oci_records_bucket),
        ):
            if not value.startswith(TEST_BUCKET_PREFIX):
                raise ValueError(f"{name} must be a test bucket ({TEST_BUCKET_PREFIX}*) on this branch. It is for the paper test environment only and must never use production buckets.")
        return self


settings = Settings()