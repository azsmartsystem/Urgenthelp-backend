"""Shared OpenAPI error response schema and router response-map helper."""

from app.schemas.base import AppBaseModel
from pydantic import ConfigDict, Field

_DEFAULT_ERROR_DESCRIPTIONS: dict[int, str] = {
    400: "Bad request — invalid input or failed business precondition.",
    401: "Unauthorized — missing, expired, or invalid authentication credentials.",
    402: "Payment required — booking payment must be settled before this action.",
    403: "Forbidden — authenticated user lacks permission or account is inactive.",
    404: "Not found — requested resource does not exist.",
    409: "Conflict — duplicate record or invalid booking/resource state transition.",
    413: "Payload too large — uploaded file exceeds maximum allowed size.",
    415: "Unsupported media type — file type failed magic-byte validation.",
    422: "Validation error — request payload or query parameters failed schema validation.",
    429: "Too many requests — rate limit or cooldown window exceeded.",
    502: "Bad gateway — upstream provider (Paystack, Twilio, FCM, storage) failed.",
    503: "Service unavailable — dependent infrastructure is temporarily unreachable.",
}


class ErrorResponse(AppBaseModel):
    """Standard JSON error payload returned by all UrgentHelp domain exception handlers."""

    model_config = ConfigDict(
        from_attributes=True,
        strict=True,
        populate_by_name=True,
        json_schema_extra={
            "examples": [
                {
                    "code": "BOOKING_NOT_FOUND",
                    "detail": "Booking not found.",
                    "path": "/api/v1/bookings/00000000-0000-0000-0000-000000000000",
                }
            ]
        },
    )

    code: str = Field(description="Machine-readable uppercase error code.")
    detail: str = Field(description="Human-readable error explanation.")
    path: str = Field(description="Request URL path where the error occurred.")


def error_responses(
    *status_codes: int,
    overrides: dict[int, str] | None = None,
) -> dict[int | str, dict[str, object]]:
    """Build a FastAPI ``responses=`` dict referencing :class:`ErrorResponse`."""
    custom = overrides or {}
    result: dict[int | str, dict[str, object]] = {}
    for code in status_codes:
        description = custom.get(code, _DEFAULT_ERROR_DESCRIPTIONS.get(code, "Request error."))
        result[code] = {
            "model": ErrorResponse,
            "description": description,
        }
    return result
