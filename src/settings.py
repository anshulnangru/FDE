"""App settings from environment / .env. Passwords are required (fail closed) and never printed."""

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    log_level: str = "INFO"

    # Customer ERP (WWI on SQL Server), read-only use.
    mssql_host: str = "127.0.0.1"
    mssql_port: int = 1433
    mssql_sa_password: SecretStr  # shortcut: SA login until the read-only ERP role lands in M1

    # App database.
    postgres_host: str = "127.0.0.1"
    postgres_port: int = 5433
    postgres_db: str = "assurance"
    postgres_user: str = "assurance"
    postgres_password: SecretStr

    # Simulated AP mailbox.
    mailpit_smtp_port: int = 1025

    @property
    def postgres_dsn(self) -> str:
        pw = self.postgres_password.get_secret_value()
        return f"postgresql://{self.postgres_user}:{pw}@{self.postgres_host}:{self.postgres_port}/{self.postgres_db}"
