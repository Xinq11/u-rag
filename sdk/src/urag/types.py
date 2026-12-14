from datetime import datetime
from typing import Annotated, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from croniter import croniter
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, model_validator

# Wire identifiers are part of the client contract. The model service is a separate distribution.
GTE = "gte-zh-cls-1ee1866e-v1"
BGE = "bge-v2-m3-d9e3e081-v1"
BGE_INT8 = BGE + "-ort-int8-v4"

Name = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=256, pattern=r"^[^\x00-\x1f]+$"),
]
Grant = Annotated[str, StringConstraints(pattern=r"^(\*|(u|d):[^\x00-\x1f]{1,256})$")]
Grants = Annotated[list[Grant], Field(max_length=1000)]
Version = Annotated[int, Field(gt=0, le=9223372036854775807, strict=True)]
Format = Literal["txt", "md", "pdf", "docx", "xlsx", "structured"]
Value = Annotated[str, StringConstraints(pattern=r"^[^\x00]*$")]
Metadata = dict[Name, Value | bool | int | float]
Limit = Annotated[int, Field(ge=1, le=100)]
Probability = Annotated[float, Field(ge=0, le=1)]


class Error(Exception):
    def __init__(self, code, status=400):
        self.code = code
        self.status = status
        super().__init__(code)


class DocumentError(Error):
    """The same input cannot be indexed unchanged. A connector may signal this explicitly."""


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, hide_input_in_errors=True)


class Identity(Input):
    tenant: Name
    user: Name
    departments: list[Name] = Field(default_factory=list, max_length=500)
    admin: bool = False
    search: bool = True
    revision: str = "1"

    def principals(self):
        if not self.search:
            raise Error("forbidden", 403)
        return ["*", "u:" + self.user, *sorted("d:" + v for v in self.departments)]

    def manage(self):
        if not self.admin:
            raise Error("forbidden", 403)
        return self.tenant


class Split(Input):
    segmenter: Literal["bigram", "jieba"] = "bigram"
    parent: int = Field(default=900, ge=32, le=8192)
    child: int = Field(default=210, ge=16, le=448)
    overlap: int = Field(default=32, ge=0)

    @model_validator(mode="after")
    def bounds(self):
        if not self.overlap <= self.child // 2 or self.child > self.parent:
            raise ValueError("require 2*overlap <= child <= parent")
        return self


class Retrieval(Input):
    recall: int = Field(default=40, ge=1, le=500)
    rerank: Limit = 15
    per_doc: Limit = 3
    top_k: Limit = 5
    min_evidence: Probability | None = None
    min_score: Probability | None = None
    max_chars: int = Field(default=3500, ge=1, le=50000)
    neighbors: int = Field(default=0, ge=0, le=2)


class Retention(Input):
    history_days: int = Field(default=14, ge=0)
    index_days: int = Field(default=1, ge=0)
    original_days: int = Field(default=30, ge=0)
    task_days: int = Field(default=30, ge=0)
    failed_days: int = Field(default=60, ge=0)


class Config(Input):
    split: Split = Split()
    retrieval: Retrieval = Retrieval()
    retention: Retention = Retention()


class Knowledge(Input):
    name: Name
    acl: Grants = []
    config: Config = Config()
    model: Name = GTE


class Patch(Input):
    name: Name | None = None
    acl: Grants | None = None
    enabled: bool | None = None
    retrieval: Retrieval | None = None
    retention: Retention | None = None


class Rebuild(Input):
    split: Split | None = None
    model: Name | None = None


class Section(Input):
    table: Name | None = None
    text: str
    heading: list[Name] = []
    page: int | None = Field(default=None, ge=1)
    sheet: Name | None = None
    row: int | None = Field(default=None, ge=1)
    header: str | None = None


class Revision(Input):
    external_id: Name
    version: Version
    changed_at: AwareDatetime | None = None


class Document(Revision):
    title: Name
    link: Value | None = Field(default=None, max_length=2048)
    acl: Grants | None = None
    metadata: Metadata = {}
    format: Format = "txt"


class Text(Document):
    text: str | list[Section]
    format: Literal["txt", "md", "structured"] = "txt"

    @model_validator(mode="after")
    def match_format(self):
        if (self.format == "structured") != isinstance(self.text, list):
            raise ValueError("structured format requires a list of sections")
        return self


class Access(Revision):
    acl: Grants


class Change(Document):
    deleted: bool = False
    digest: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")


class Schedule(Input):
    mode: Literal["manual", "interval", "cron", "webhook"] = "manual"
    seconds: int = Field(default=3600, ge=1, le=31536000)
    cron: str = "0 0 * * *"
    timezone: Name = "Asia/Shanghai"

    @model_validator(mode="after")
    def rule(self):
        try:
            tz = ZoneInfo(self.timezone)
        except ZoneInfoNotFoundError:
            raise ValueError("invalid timezone") from None
        if self.mode == "cron":
            if len(self.cron.split()) != 5 or not croniter.is_valid(self.cron):
                raise ValueError("invalid cron")
            croniter(self.cron, datetime.now(tz)).get_next(datetime)
        return self


class Source(Input):
    name: Name
    connector: Name = "sample"
    options: dict = {}
    scope: Value = Field(default="", max_length=512)
    schedule: Schedule = Schedule()
    enabled: bool = True


class Sync(Input):
    retry_isolated: bool = False
    full: bool = False
    external_id: Name | None = None


class Query(Input):
    kbs: list[Name] = Field(min_length=1, max_length=16)
    query: str = Field(min_length=1, max_length=1024, pattern=r"\S")
    filters: Metadata = {}
    top_k: Limit | None = None
    min_evidence: Probability | None = None
    min_score: Probability | None = None
    max_chars: int | None = Field(default=None, ge=1, le=50000)
    strict_codes: bool | None = None
    required_terms: list[Name] = Field(default_factory=list, max_length=16)
    check_table_rows: bool = False
    mode: Literal["keyword", "vector", "hybrid", "rerank"] = "rerank"


class Options(Input):
    workers: int = Field(default=2, ge=0, le=32)
    pool_size: int = Field(default=12, ge=3, le=128)
    queue_size: int = Field(default=256, ge=1)
    search_concurrency: int = Field(default=4, ge=1)
    http_queue_seconds: float = Field(default=0.2, ge=0, le=5)
    http_concurrency: int = Field(default=64, ge=1)
    max_bytes: int = Field(default=16 * 1024**2, ge=1)
    max_request: int = Field(default=20 * 1024**2, ge=1)
    max_chars: int = Field(default=1_000_000, ge=1)
    max_pages: int = Field(default=800, ge=1)
    max_chunks: int = Field(default=5000, ge=1)
    max_batch: int = Field(default=100, ge=1)
    max_sync_items: int = Field(default=100000, ge=1)
    quota_bytes: int = Field(default=5 * 1024**3, ge=1)
    min_free_bytes: int = Field(default=128 * 1024**2, ge=0)
    parse_concurrency: int = Field(default=2, ge=1, le=16)
    parse_seconds: float = Field(default=30, gt=0)
    parse_mb: int = Field(default=768, ge=128)
    model_seconds: float = Field(default=15, gt=0)
    search_sql_seconds: float = Field(default=8, gt=0)
    request_seconds: float = Field(default=30, gt=0)
    lease_seconds: float = Field(default=60, ge=1)
    retries: int = Field(default=2, ge=0, le=6)
    embed_batch: int = Field(default=32, ge=1, le=128)
    ingest_parallel: int = Field(default=8, ge=1, le=32)
    scheduler: bool = True
    tick: float = Field(default=0.5, ge=0.01)
    cache_size: int = Field(default=512, ge=0)
    cache_ttl: int = Field(default=300, ge=1)
    result_cache: bool = True
    score_cache: bool = True
    pair_cache: bool = True
    adaptive_rerank: bool = False
    tmp_hours: int = Field(default=24, ge=1)
    log_days: int = Field(default=7, ge=1)
    log_file: bool = False
    vector_reuse: bool = True
    # A full ANN candidate list may still miss the best passage. Opt in after
    # measuring the corpus, with 0 forcing ANN for any size.
    partition_on_create: bool | None = None
    exact_max_chunks: int | None = Field(default=None, ge=0)
    hnsw_ef_search: int = Field(default=256, ge=1, le=1000)
