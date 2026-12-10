"""App settings from environment / .env. Passwords are required (fail closed) and never printed."""

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    log_level: str = "INFO"

    # App database.
    postgres_host: str = "127.0.0.1"
    postgres_port: int = 5433
    postgres_db: str = "assurance"
    postgres_user: str = "assurance"
    postgres_password: SecretStr
    app_db_password: SecretStr  # least-privilege role the API and MCP server use (RLS applies to it)
    app_db_user: str = "assurance_app"  # Supabase pooler: assurance_app.<project-ref>
    postgres_sslmode: str = "prefer"    # require for a hosted database (Supabase)
    db_connect_timeout_s: int = 5
    db_statement_timeout_ms: int = 15_000
    db_connect_retries: int = 3  # connecting is safe to retry; queries are not retried

    # Optional live ERP (WWI on SQL Server). Not needed to run: tenants use the ERP snapshot by default.
    mssql_host: str = "127.0.0.1"
    mssql_port: int = 1433
    mssql_ro_user: str = "assurance_ro"
    mssql_ro_password: SecretStr | None = None

    # Reference data (not documents): see data/reference/manifest.yaml for sources and as_of dates.
    reference_manifest: str = "data/reference/manifest.yaml"
    sdn_path: str = "data/reference/ofac_sdn.csv"
    tenants_dir: str = "config/tenants"

    # Ingestion pipeline.
    parser_plugins: list[str] = ["parsers.pdf", "parsers.image", "parsers.audio", "parsers.tabular", "parsers.text"]
    retriever: str = "keyword"
    store_root: str = "data/store"      # original files, by tenant and sha256
    cache_dir: str = "data/cache/parse"  # parsed documents (OCR is slow), by sha256 + parser version
    ingest_dir: str = "data/inbox"      # the only folder the MCP ingest tool may read from
    max_upload_mb: float = 20
    max_pages: int = 50
    ocr_timeout_s: float = 300          # per document, all scanned pages together (cloud OCR with fallbacks)
    rate_limit_per_min: int = 60
    cookie_secure: bool = False         # set true behind HTTPS; localhost runs plain HTTP
    demo_tenant: str | None = None  # company the public "Try the demo" button signs into, without a password; off when unset
    demo_password: SecretStr | None = None  # demo users' password (set by scripts/start.sh); no demo users when unset
    app_secret_key: SecretStr | None = None  # encrypts customer-tool secrets (Fernet key); tools with secrets need it
    # A company's own systems (services/sources.py): https hosts on these domains only (and their subdomains).
    source_allowed_domains: list[str] = ["odoo.com", "zohoapis.com", "zohoapis.in", "zohoapis.eu", "zohoapis.com.au",
                                         "zohoapis.jp", "zohoapis.ca", "zohoapis.sa"]
    crm_standin_url: str = "http://127.0.0.1:8070"
    crm_standin_token: SecretStr | None = None  # the bundled stand-in CRM; no CRM when unset
    connector_allowed_hosts: list[str] = ["127.0.0.1", "localhost", "crm-standin", "supplier-tool"]
    # Files: local folders (store_root, cache_dir) or Cloudflare R2 (S3 API) when R2_* are set in .env.
    file_store: str = "local"           # local | r2
    r2_account_id: str = ""
    r2_access_key_id: SecretStr | None = None
    r2_secret_access_key: SecretStr | None = None
    r2_bucket: str = ""
    # AI (models, fallbacks, agents, OCR, transcription, embeddings): config/ai.yaml; keys by name from .env.
    llm_provider: str = "none"              # none (no model: cited facts only) | cloud (config/ai.yaml tiers)
    vector_store: str = "pgvector"          # pgvector (Postgres) | pinecone (config/ai.yaml services.vectors)
    embedding_provider: str = "none"        # none (keyword search) | cloud (config/ai.yaml services.embeddings)
    # Agents: the public URL other agents use to reach this server's A2A endpoints (put in the Agent Cards).
    public_base_url: str = "http://127.0.0.1:8000"
    # Scheduled freshness jobs (python -m jobs). Off unless configured.
    sanctions_refresh_url: str = ""         # OFAC SDN CSV export URL; empty = never download
    masterdata_inbox: str = "data/inbox/masterdata"  # drop Excel master files here -> import preview for a person

    @property
    def postgres_dsn(self) -> str:
        pw = self.postgres_password.get_secret_value()
        return f"postgresql://{self.postgres_user}:{pw}@{self.postgres_host}:{self.postgres_port}/{self.postgres_db}?sslmode={self.postgres_sslmode}"

    @property
    def app_dsn(self) -> str:
        pw = self.app_db_password.get_secret_value()
        return f"postgresql://{self.app_db_user}:{pw}@{self.postgres_host}:{self.postgres_port}/{self.postgres_db}?sslmode={self.postgres_sslmode}"
