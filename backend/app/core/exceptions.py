"""Custom exception hierarchy for UrgentHelp.

Every domain error is a typed exception — never raise raw Exception or
generic HTTPException with a plain string. This makes error handling
consistent, searchable, and safe to expose to clients.

Exception code format: DOMAIN_REASON (e.g. AUTH_INVALID_TOKEN, BOOKING_NOT_FOUND)
"""

from dataclasses import dataclass, field

import structlog
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from starlette import status

logger = structlog.get_logger(__name__)


# ─── Base ─────────────────────────────────────────────────────────────────────


@dataclass
class UrgentHelpError(Exception):
    """Base exception for all domain errors."""

    code: str  # machine-readable
    detail: str  # human-readable, safe for UI
    status_code: int = status.HTTP_500_INTERNAL_SERVER_ERROR
    context: dict[str, object] = field(default_factory=lambda: {})

    def __str__(self) -> str:
        return f"[{self.code}] {self.detail}"


# ─── Auth ─────────────────────────────────────────────────────────────────────


@dataclass
class InvalidTokenError(UrgentHelpError):
    code: str = "AUTH_INVALID_TOKEN"
    detail: str = "The provided token is invalid or has expired."
    status_code: int = status.HTTP_401_UNAUTHORIZED


@dataclass
class InvalidCredentialsError(UrgentHelpError):
    code: str = "AUTH_INVALID_CREDENTIALS"
    detail: str = "Phone number or password is incorrect."
    status_code: int = status.HTTP_401_UNAUTHORIZED


@dataclass
class OTPExpiredError(UrgentHelpError):
    code: str = "AUTH_OTP_EXPIRED"
    detail: str = "The OTP has expired. Please request a new one."
    status_code: int = status.HTTP_401_UNAUTHORIZED


@dataclass
class OTPCooldownError(UrgentHelpError):
    code: str = "AUTH_OTP_COOLDOWN"
    detail: str = "Please wait before requesting another OTP."
    status_code: int = status.HTTP_429_TOO_MANY_REQUESTS


@dataclass
class OTPRateLimitError(UrgentHelpError):
    code: str = "AUTH_OTP_RATE_LIMITED"
    detail: str = "Too many OTP requests. Please try again later."
    status_code: int = status.HTTP_429_TOO_MANY_REQUESTS


@dataclass
class InvalidOTPError(UrgentHelpError):
    code: str = "AUTH_INVALID_OTP"
    detail: str = "The OTP entered is incorrect."
    status_code: int = status.HTTP_400_BAD_REQUEST


@dataclass
class PhoneAlreadyRegisteredError(UrgentHelpError):
    code: str = "AUTH_PHONE_TAKEN"
    detail: str = "An account with this phone number already exists."
    status_code: int = status.HTTP_409_CONFLICT


@dataclass
class EmailAlreadyRegisteredError(UrgentHelpError):
    code: str = "AUTH_EMAIL_TAKEN"
    detail: str = "An account with this email address already exists."
    status_code: int = status.HTTP_409_CONFLICT


@dataclass
class EmailOTPExpiredError(UrgentHelpError):
    code: str = "AUTH_EMAIL_OTP_EXPIRED"
    detail: str = "The email verification code has expired. Please request a new one."
    status_code: int = status.HTTP_401_UNAUTHORIZED


@dataclass
class InvalidEmailOTPError(UrgentHelpError):
    code: str = "AUTH_INVALID_EMAIL_OTP"
    detail: str = "The email verification code is incorrect."
    status_code: int = status.HTTP_400_BAD_REQUEST


@dataclass
class EmailCooldownError(UrgentHelpError):
    code: str = "AUTH_EMAIL_COOLDOWN"
    detail: str = "Please wait before requesting another email verification code."
    status_code: int = status.HTTP_429_TOO_MANY_REQUESTS


@dataclass
class EmailRateLimitError(UrgentHelpError):
    code: str = "AUTH_EMAIL_RATE_LIMITED"
    detail: str = "Too many email verification requests. Please try again later."
    status_code: int = status.HTTP_429_TOO_MANY_REQUESTS


@dataclass
class InactiveUserError(UrgentHelpError):
    code: str = "AUTH_USER_INACTIVE"
    detail: str = "This account has been deactivated or suspended."
    status_code: int = status.HTTP_403_FORBIDDEN


@dataclass
class PhoneNotVerifiedError(UrgentHelpError):
    code: str = "AUTH_PHONE_NOT_VERIFIED"
    detail: str = "Phone number is not verified. Please verify your phone number via OTP."
    status_code: int = status.HTTP_403_FORBIDDEN


@dataclass
class PhoneAlreadyVerifiedError(UrgentHelpError):
    code: str = "AUTH_PHONE_ALREADY_VERIFIED"
    detail: str = "Phone number is already verified. Please log in."
    status_code: int = status.HTTP_400_BAD_REQUEST


@dataclass
class EmailNotVerifiedError(UrgentHelpError):
    code: str = "AUTH_EMAIL_NOT_VERIFIED"
    detail: str = "Email address is not verified. Please verify your email address via OTP."
    status_code: int = status.HTTP_403_FORBIDDEN


@dataclass
class InvalidPasswordResetTokenError(UrgentHelpError):
    code: str = "AUTH_INVALID_RESET_TOKEN"
    detail: str = "The password reset token is invalid or has expired."
    status_code: int = status.HTTP_400_BAD_REQUEST


@dataclass
class PasswordResetCooldownError(UrgentHelpError):
    code: str = "AUTH_PASSWORD_RESET_COOLDOWN"
    detail: str = "Please wait before requesting another password reset."
    status_code: int = status.HTTP_429_TOO_MANY_REQUESTS


@dataclass
class PasswordResetRateLimitError(UrgentHelpError):
    code: str = "AUTH_PASSWORD_RESET_RATE_LIMITED"
    detail: str = "Too many password reset requests. Please try again later."
    status_code: int = status.HTTP_429_TOO_MANY_REQUESTS


@dataclass
class PhoneCheckRateLimitError(UrgentHelpError):
    code: str = "AUTH_PHONE_CHECK_RATE_LIMITED"
    detail: str = "Too many phone check requests. Please try again later."
    status_code: int = status.HTTP_429_TOO_MANY_REQUESTS


# ─── Users / Helpers ──────────────────────────────────────────────────────────


@dataclass
class UserNotFoundError(UrgentHelpError):
    code: str = "USER_NOT_FOUND"
    detail: str = "User not found."
    status_code: int = status.HTTP_404_NOT_FOUND


@dataclass
class VerificationNotFoundError(UrgentHelpError):
    code: str = "VERIFICATION_NOT_FOUND"
    detail: str = "Identity verification record not found."
    status_code: int = status.HTTP_404_NOT_FOUND


@dataclass
class VerificationAlreadyReviewedError(UrgentHelpError):
    code: str = "VERIFICATION_ALREADY_REVIEWED"
    detail: str = "This identity verification has already been reviewed."
    status_code: int = status.HTTP_409_CONFLICT


@dataclass
class HelperNotFoundError(UrgentHelpError):
    code: str = "HELPER_NOT_FOUND"
    detail: str = "Helper not found."
    status_code: int = status.HTTP_404_NOT_FOUND


@dataclass
class HelperNotVerifiedError(UrgentHelpError):
    code: str = "HELPER_NOT_VERIFIED"
    detail: str = "Helper identity verification is pending or incomplete."
    status_code: int = status.HTTP_403_FORBIDDEN


@dataclass
class ForbiddenError(UrgentHelpError):
    code: str = "FORBIDDEN"
    detail: str = "You do not have permission to perform this action."
    status_code: int = status.HTTP_403_FORBIDDEN


# ─── Bookings ─────────────────────────────────────────────────────────────────


@dataclass
class BookingNotFoundError(UrgentHelpError):
    code: str = "BOOKING_NOT_FOUND"
    detail: str = "Booking not found."
    status_code: int = status.HTTP_404_NOT_FOUND


@dataclass
class BookingStateError(UrgentHelpError):
    """Raised when a state transition is invalid (e.g. completing a cancelled booking)."""

    code: str = "BOOKING_INVALID_STATE_TRANSITION"
    detail: str = "This action cannot be performed in the booking's current state."
    status_code: int = status.HTTP_422_UNPROCESSABLE_CONTENT


@dataclass
class NoAvailableHelpersError(UrgentHelpError):
    code: str = "BOOKING_NO_HELPERS_AVAILABLE"
    detail: str = "No verified helpers are available in your area for this service."
    status_code: int = status.HTTP_404_NOT_FOUND


@dataclass
class BookingOfferNotFoundError(UrgentHelpError):
    code: str = "BOOKING_OFFER_NOT_FOUND"
    detail: str = "No pending booking offer was found for this helper."
    status_code: int = status.HTTP_404_NOT_FOUND


@dataclass
class BookingAlreadyAcceptedError(UrgentHelpError):
    code: str = "BOOKING_ALREADY_ACCEPTED"
    detail: str = "This booking has already been accepted by another helper."
    status_code: int = status.HTTP_409_CONFLICT


@dataclass
class HelperBusyError(UrgentHelpError):
    code: str = "HELPER_BUSY"
    detail: str = "Helper is currently committed to another active booking."
    status_code: int = status.HTTP_409_CONFLICT


@dataclass
class PriceOutOfRangeError(UrgentHelpError):
    code: str = "BOOKING_PRICE_OUT_OF_RANGE"
    detail: str = "Proposed price must be within ±30% of the recommended price."
    status_code: int = status.HTTP_422_UNPROCESSABLE_CONTENT


@dataclass
class BookingPriceLockedError(UrgentHelpError):
    code: str = "BOOKING_PRICE_LOCKED"
    detail: str = "Price cannot be negotiated because this booking has already been paid in escrow."
    status_code: int = status.HTTP_409_CONFLICT


@dataclass
class NoShowGraceNotElapsedError(UrgentHelpError):
    code: str = "BOOKING_NO_SHOW_GRACE_ACTIVE"
    detail: str = "Helper still has time to head over before a no-show rematch is available."
    status_code: int = status.HTTP_409_CONFLICT


# ─── Disputes ─────────────────────────────────────────────────────────────────


@dataclass
class DisputeNotFoundError(UrgentHelpError):
    code: str = "DISPUTE_NOT_FOUND"
    detail: str = "Dispute not found."
    status_code: int = status.HTTP_404_NOT_FOUND


@dataclass
class DisputeAlreadyExistsError(UrgentHelpError):
    code: str = "DISPUTE_ALREADY_EXISTS"
    detail: str = "A dispute has already been opened for this booking."
    status_code: int = status.HTTP_409_CONFLICT


@dataclass
class DisputeAlreadyResolvedError(UrgentHelpError):
    code: str = "DISPUTE_ALREADY_RESOLVED"
    detail: str = "This dispute has already been resolved."
    status_code: int = status.HTTP_409_CONFLICT


# ─── Payments ─────────────────────────────────────────────────────────────────


@dataclass
class PaymentFailedError(UrgentHelpError):
    code: str = "PAYMENT_FAILED"
    detail: str = "Payment could not be processed. Please try again."
    status_code: int = status.HTTP_402_PAYMENT_REQUIRED


@dataclass
class PaymentNotFoundError(UrgentHelpError):
    code: str = "PAYMENT_NOT_FOUND"
    detail: str = "Payment record not found."
    status_code: int = status.HTTP_404_NOT_FOUND


@dataclass
class PaymentRequiredError(UrgentHelpError):
    code: str = "PAYMENT_REQUIRED"
    detail: str = "Booking payment must be secured in escrow before proceeding."
    status_code: int = status.HTTP_402_PAYMENT_REQUIRED


@dataclass
class PaymentAlreadyCompletedError(UrgentHelpError):
    code: str = "PAYMENT_ALREADY_COMPLETED"
    detail: str = "This booking has already been paid for."
    status_code: int = status.HTTP_409_CONFLICT


@dataclass
class InvalidWebhookSignatureError(UrgentHelpError):
    code: str = "PAYMENT_INVALID_WEBHOOK_SIGNATURE"
    detail: str = "Invalid payment webhook signature."
    status_code: int = status.HTTP_401_UNAUTHORIZED


@dataclass
class HelperPayoutAccountRequiredError(UrgentHelpError):
    code: str = "HELPER_PAYOUT_ACCOUNT_REQUIRED"
    detail: str = "Please add and verify your Nigerian bank account before accepting bookings."
    status_code: int = status.HTTP_422_UNPROCESSABLE_CONTENT


@dataclass
class BankAccountVerificationError(UrgentHelpError):
    code: str = "BANK_ACCOUNT_VERIFICATION_FAILED"
    detail: str = "Unable to verify the provided bank account details."
    status_code: int = status.HTTP_400_BAD_REQUEST


# ─── Categories ───────────────────────────────────────────────────────────────


@dataclass
class CategoryNotFoundError(UrgentHelpError):
    code: str = "CATEGORY_NOT_FOUND"
    detail: str = "Service category not found."
    status_code: int = status.HTTP_404_NOT_FOUND


@dataclass
class CategoryAlreadyExistsError(UrgentHelpError):
    code: str = "CATEGORY_ALREADY_EXISTS"
    detail: str = "A service category with this name or slug already exists."
    status_code: int = status.HTTP_409_CONFLICT


# ─── External Services ────────────────────────────────────────────────────────


@dataclass
class ExternalServiceError(UrgentHelpError):
    """Raised when a third-party API call fails."""

    code: str = "EXTERNAL_SERVICE_ERROR"
    detail: str = "An external service is temporarily unavailable."
    status_code: int = status.HTTP_502_BAD_GATEWAY


@dataclass
class SMSDispatchError(ExternalServiceError):
    code: str = "SMS_DISPATCH_FAILED"
    detail: str = "Failed to dispatch SMS notification. Please try again."
    status_code: int = status.HTTP_502_BAD_GATEWAY


@dataclass
class EmailDispatchError(ExternalServiceError):
    code: str = "EMAIL_DISPATCH_FAILED"
    detail: str = "Failed to dispatch verification email. Please try again."
    status_code: int = status.HTTP_502_BAD_GATEWAY


@dataclass
class PushDispatchError(ExternalServiceError):
    code: str = "PUSH_DISPATCH_FAILED"
    detail: str = "Failed to dispatch push notification. Please try again."
    status_code: int = status.HTTP_502_BAD_GATEWAY


# ─── Storage / Media Uploads ──────────────────────────────────────────────────


@dataclass
class FileTooLargeError(UrgentHelpError):
    code: str = "STORAGE_FILE_TOO_LARGE"
    detail: str = "Uploaded file exceeds the maximum allowed size."
    status_code: int = status.HTTP_413_CONTENT_TOO_LARGE


@dataclass
class UnsupportedMediaTypeError(UrgentHelpError):
    code: str = "STORAGE_UNSUPPORTED_MEDIA_TYPE"
    detail: str = "Unsupported file type. Allowed image formats: JPEG, PNG, WebP."
    status_code: int = status.HTTP_415_UNSUPPORTED_MEDIA_TYPE


@dataclass
class StorageError(ExternalServiceError):
    code: str = "STORAGE_OPERATION_FAILED"
    detail: str = "Object storage operation failed. Please try again."
    status_code: int = status.HTTP_502_BAD_GATEWAY


# ─── Notifications ────────────────────────────────────────────────────────────


@dataclass
class InvalidNotificationChannelError(UrgentHelpError):
    code: str = "NOTIFICATION_INVALID_CHANNEL"
    detail: str = "Invalid notification channel."
    status_code: int = status.HTTP_400_BAD_REQUEST


@dataclass
class InvalidNotificationEventError(UrgentHelpError):
    code: str = "NOTIFICATION_INVALID_EVENT"
    detail: str = "Unknown notification event type."
    status_code: int = status.HTTP_400_BAD_REQUEST


@dataclass
class TransactionalOptOutError(UrgentHelpError):
    code: str = "NOTIFICATION_TRANSACTIONAL_OPTOUT"
    detail: str = "Transactional and system-critical notifications cannot be disabled."
    status_code: int = status.HTTP_409_CONFLICT


@dataclass
class NotificationNotFoundError(UrgentHelpError):
    code: str = "NOTIFICATION_NOT_FOUND"
    detail: str = "Notification not found."
    status_code: int = status.HTTP_404_NOT_FOUND


@dataclass
class InvalidNotificationStreamTicketError(UrgentHelpError):
    code: str = "NOTIFICATION_INVALID_STREAM_TICKET"
    detail: str = "Notification stream ticket is invalid or has expired."
    status_code: int = status.HTTP_401_UNAUTHORIZED


@dataclass
class PushTokenNotFoundError(UrgentHelpError):
    code: str = "PUSH_TOKEN_NOT_FOUND"
    detail: str = "Push token not found for this user."
    status_code: int = status.HTTP_404_NOT_FOUND


# ─── Reviews ──────────────────────────────────────────────────────────────────


@dataclass
class ReviewNotAllowedError(UrgentHelpError):
    code: str = "REVIEW_NOT_ALLOWED"
    detail: str = "Only the booking customer can review the assigned helper."
    status_code: int = status.HTTP_403_FORBIDDEN


@dataclass
class ReviewBookingNotCompletedError(UrgentHelpError):
    code: str = "REVIEW_BOOKING_NOT_COMPLETED"
    detail: str = "A booking can only be reviewed after it is completed."
    status_code: int = status.HTTP_409_CONFLICT


@dataclass
class ReviewAlreadyExistsError(UrgentHelpError):
    code: str = "REVIEW_ALREADY_EXISTS"
    detail: str = "You have already submitted a review for this booking."
    status_code: int = status.HTTP_409_CONFLICT


@dataclass
class ReviewWindowExpiredError(UrgentHelpError):
    code: str = "REVIEW_WINDOW_EXPIRED"
    detail: str = "The review window for this booking has expired."
    status_code: int = status.HTTP_409_CONFLICT


# ─── Geocoding ────────────────────────────────────────────────────────────────


@dataclass
class InvalidCoordinatesError(UrgentHelpError):
    code: str = "GEO_INVALID_COORDINATES"
    detail: str = "Coordinates (0.0, 0.0) are not allowed."
    status_code: int = status.HTTP_422_UNPROCESSABLE_CONTENT


@dataclass
class GeocodingRateLimitError(UrgentHelpError):
    code: str = "GEO_RATE_LIMITED"
    detail: str = "Too many reverse-geocoding requests. Please try again later."
    status_code: int = status.HTTP_429_TOO_MANY_REQUESTS


@dataclass
class RoutingRateLimitError(UrgentHelpError):
    code: str = "GEO_ROUTE_RATE_LIMITED"
    detail: str = "Too many routing requests. Please try again later."
    status_code: int = status.HTTP_429_TOO_MANY_REQUESTS


# ─── Messaging ────────────────────────────────────────────────────────────────


@dataclass
class ConversationNotFoundError(UrgentHelpError):
    code: str = "MESSAGING_CONVERSATION_NOT_FOUND"
    detail: str = "Conversation or booking not found."
    status_code: int = status.HTTP_404_NOT_FOUND


@dataclass
class ConversationUnavailableError(UrgentHelpError):
    code: str = "MESSAGING_CONVERSATION_UNAVAILABLE"
    detail: str = "Messaging is unavailable until a helper accepts the booking."
    status_code: int = status.HTTP_409_CONFLICT


@dataclass
class ConversationReadOnlyError(UrgentHelpError):
    code: str = "MESSAGING_CONVERSATION_READ_ONLY"
    detail: str = "This conversation is read-only and no longer accepts new messages."
    status_code: int = status.HTTP_403_FORBIDDEN


@dataclass
class InvalidWebSocketTicketError(UrgentHelpError):
    code: str = "MESSAGING_INVALID_WS_TICKET"
    detail: str = "WebSocket ticket is invalid or has expired."
    status_code: int = status.HTTP_401_UNAUTHORIZED


@dataclass
class EmptyMessageError(UrgentHelpError):
    code: str = "MESSAGING_EMPTY_MESSAGE"
    detail: str = "Message content cannot be empty."
    status_code: int = status.HTTP_422_UNPROCESSABLE_CONTENT


# ─── Tracking ─────────────────────────────────────────────────────────────────


@dataclass
class TrackingNotFoundError(UrgentHelpError):
    code: str = "TRACKING_NOT_FOUND"
    detail: str = "Booking not found."
    status_code: int = status.HTTP_404_NOT_FOUND


@dataclass
class TrackingUnavailableError(UrgentHelpError):
    code: str = "TRACKING_UNAVAILABLE"
    detail: str = "Live tracking is only available while the helper is en route."
    status_code: int = status.HTTP_409_CONFLICT


@dataclass
class InvalidTrackingTicketError(UrgentHelpError):
    code: str = "TRACKING_INVALID_WS_TICKET"
    detail: str = "Tracking WebSocket ticket is invalid or has expired."
    status_code: int = status.HTTP_401_UNAUTHORIZED


@dataclass
class TrackingRateLimitError(UrgentHelpError):
    code: str = "TRACKING_RATE_LIMITED"
    detail: str = "GPS updates are limited to at most 1 ping every 2 seconds."
    status_code: int = status.HTTP_429_TOO_MANY_REQUESTS


@dataclass
class TrackingForbiddenFrameError(UrgentHelpError):
    code: str = "TRACKING_FORBIDDEN_FRAME"
    detail: str = "Only the assigned helper may publish GPS coordinates."
    status_code: int = status.HTTP_403_FORBIDDEN


# ─── Global Exception Handler Registration ────────────────────────────────────


def register_exception_handlers(app: FastAPI) -> None:
    """Register all exception handlers on the FastAPI app."""

    @app.exception_handler(UrgentHelpError)
    async def urgent_help_error_handler(request: Request, exc: UrgentHelpError) -> JSONResponse:
        logger.warning(
            "domain_error",
            code=exc.code,
            detail=exc.detail,
            path=str(request.url),
            context=exc.context,
        )
        headers: dict[str, str] = {}
        if exc.status_code == status.HTTP_429_TOO_MANY_REQUESTS and "retry_after" in exc.context:
            headers["Retry-After"] = str(exc.context["retry_after"])

        return JSONResponse(
            status_code=exc.status_code,
            content={
                "code": exc.code,
                "detail": exc.detail,
                "path": str(request.url.path),
            },
            headers=headers if headers else None,
        )

    @app.exception_handler(Exception)
    async def unhandled_error_handler(request: Request, exc: Exception) -> JSONResponse:
        logger.error(
            "unhandled_exception",
            error=str(exc),
            exc_info=True,
            path=str(request.url),
        )
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={
                "code": "INTERNAL_ERROR",
                "detail": "An unexpected error occurred. Please try again later.",
                "path": str(request.url.path),
            },
        )
