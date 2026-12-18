from pydantic import BaseModel, ConfigDict, Field


class _Search(BaseModel):
    model_config = ConfigDict(extra="ignore")
    query: str = Field(min_length=1, max_length=1000)


class _Account(BaseModel):
    model_config = ConfigDict(extra="ignore")


class _Status(BaseModel):
    model_config = ConfigDict(extra="ignore")
    service_id: str


class _Ticket(BaseModel):
    model_config = ConfigDict(extra="ignore")
    ticket_id: str = Field(pattern=r"^T[A-Za-z0-9-]{1,40}$")


class _Draft(BaseModel):
    model_config = ConfigDict(extra="ignore")
    service_id: str
    subject: str = Field(min_length=1, max_length=200)
    description: str = Field(min_length=1, max_length=4000)
    priority: str


TOOL_MODELS = {
    "search_knowledge": _Search,
    "get_account": _Account,
    "get_service_status": _Status,
    "get_ticket": _Ticket,
    "draft_ticket": _Draft,
}
