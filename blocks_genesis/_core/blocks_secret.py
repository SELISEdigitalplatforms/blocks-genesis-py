from pydantic import BaseModel, Field


class BlocksSecret(BaseModel):
    CacheConnectionString: str = ""
    MessageConnectionString: str = ""
    LogConnectionString: str = ""
    MetricConnectionString: str = ""
    TraceConnectionString: str = ""
    LogDatabaseName: str = ""
    MetricDatabaseName: str = ""
    TraceDatabaseName: str = ""
    ServiceName: str = ""
    DatabaseConnectionString: str = ""
    # Optional placement connections, read only when a process provisions or probes a
    # cluster. Runtime routing follows the tenant record, never these. A blank value
    # means the tenant was placed on DatabaseConnectionString.
    DevDatabaseConnectionString: str = ""
    OtherDatabaseConnectionString: str = ""
    RootDatabaseName: str = ""
    # Optional key ring for an encrypted Tenants.DbConnectionString:
    # "<version>:<base64 32-byte key>" entries joined by ";", first = current.
    # Blank means stored values are plain. See _tenant/tenant_db_connection_protector.py.
    TenantDbEncryptionKeys: str = Field(default="", repr=False)

