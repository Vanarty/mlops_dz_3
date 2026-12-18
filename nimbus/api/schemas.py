from pydantic import BaseModel, Field


class ChatIn(BaseModel):
    session: str = Field(min_length=1, max_length=120, pattern=r"^[^:]+$")
    text: str = Field(min_length=1)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=200)


class MemoryIn(BaseModel):
    key: str = Field(min_length=1, max_length=120)
    value: str = Field(min_length=1, max_length=2000)


class ConfirmIn(BaseModel):
    idempotency_key: str = Field(min_length=1, max_length=200)


class TicketIn(BaseModel):
    service_id: str
    subject: str = Field(min_length=1, max_length=200)
    description: str = Field(min_length=1, max_length=4000)
    priority: str
    idempotency_key: str = Field(min_length=1, max_length=200)
