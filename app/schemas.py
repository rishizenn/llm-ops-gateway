from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class Message(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    role: Literal["system", "user", "assistant"]
    content: str = Field(min_length=1, max_length=8000)


class CompletionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model: str = Field(min_length=1, max_length=100)
    messages: list[Message] = Field(min_length=1, max_length=20)
    max_tokens: int = Field(default=256, ge=1, le=4096)
    allow_fallback: bool = True
    cache: bool = False
    simulate: Literal["timeout", "rate_limit", "unavailable", "bad_request", "outage"] | None = None

    @field_validator("messages")
    @classmethod
    def validate_conversation(cls, messages: list[Message]) -> list[Message]:
        conversation = [message.role for message in messages if message.role != "system"]
        if any(role != ("user" if i % 2 == 0 else "assistant") for i, role in enumerate(conversation)):
            raise ValueError("Conversation must alternate user and assistant turns")
        if not conversation or conversation[-1] != "user":
            raise ValueError("Conversation must end with a user turn")
        if any(message.role == "system" for message in messages[len(messages) - len(conversation):]):
            raise ValueError("System instructions must precede the conversation")
        if sum(len(message.content) for message in messages) > 24000:
            raise ValueError("Conversation exceeds 24000 characters")
        return messages

    @model_validator(mode="after")
    def validate_cache(self):
        if self.simulate and self.cache:
            raise ValueError("Simulated failures cannot use the cache")
        return self


class KeyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str = Field(min_length=1, max_length=60)


class Usage(BaseModel):
    prompt_tokens: int = Field(ge=0)
    completion_tokens: int = Field(ge=0)
    total_tokens: int = Field(ge=0)


class Attempt(BaseModel):
    model: str
    status: str
    latency_ms: int


class AssistantMessage(BaseModel):
    role: Literal["assistant"]
    content: str


class Choice(BaseModel):
    index: int
    message: AssistantMessage
    finish_reason: Literal["stop", "length"]


class Completion(BaseModel):
    id: str
    mode: Literal["mock", "live"]
    requested_model: str
    model: str
    provider: str
    upstream_model: str
    choices: list[Choice]
    usage: Usage | None
    estimated_cost_usd: str | None
    latency_ms: int
    fallback: bool
    cached: bool
    attempts: list[Attempt]


class CompletionError(BaseModel):
    error: str
    id: str
    mode: Literal["mock", "live"]
    requested_model: str
    model: None = None
    latency_ms: int
    fallback: bool
    cached: bool
    attempts: list[Attempt]
