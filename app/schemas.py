from pydantic import BaseModel, ConfigDict, Field


class GenerateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    prompt: str = Field(min_length=1, max_length=10000)


class CheckoutRequest(BaseModel):
    # plan_code is the only client input; status, price and tenant are never accepted.
    model_config = ConfigDict(extra="forbid")
    plan_code: str = Field(min_length=1, max_length=20)


class ErrorDetails(BaseModel):
    code: str
    message: str
    details: dict | None = None
