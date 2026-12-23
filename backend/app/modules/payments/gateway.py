"""Payment gateway abstraction, Paystack HTTP adapter, and kobo fee math."""

import hashlib
import hmac
import time
from dataclasses import dataclass
from typing import NotRequired, Protocol, TypedDict, TypeGuard
from urllib.parse import quote

import httpx
import structlog
from app.core.config import Settings, get_settings
from app.core.exceptions import (
    BankAccountVerificationError,
    ExternalServiceError,
    PaymentFailedError,
)

logger = structlog.get_logger(__name__)

_PAYSTACK_WAIVER_THRESHOLD_KOBO = 250_000  # ₦2,500
_PAYSTACK_FLAT_FEE_KOBO = 10_000  # ₦100
_PAYSTACK_FEE_CAP_KOBO = 200_000  # ₦2,000


@dataclass(frozen=True, slots=True)
class CheckoutAmounts:
    """Exact integer-kobo breakdown for a customer-borne-fee booking payment."""

    agreed_amount_kobo: int
    customer_fee_kobo: int
    total_charged_kobo: int
    platform_commission_kobo: int
    helper_payout_kobo: int


@dataclass(frozen=True, slots=True)
class BankInfo:
    name: str
    code: str
    slug: str


@dataclass(frozen=True, slots=True)
class ResolvedAccount:
    account_number: str
    account_name: str
    bank_code: str


@dataclass(frozen=True, slots=True)
class GatewayInitializeResult:
    authorization_url: str
    access_code: str
    reference: str


@dataclass(frozen=True, slots=True)
class GatewayTransferResult:
    transfer_code: str
    reference: str
    status: str


@dataclass(frozen=True, slots=True)
class GatewayRefundResult:
    reference: str
    status: str


@dataclass(frozen=True, slots=True)
class GatewayVerifyResult:
    reference: str
    status: str
    amount_kobo: int
    gateway_reference: str | None = None


@dataclass(frozen=True, slots=True)
class GatewayTransferVerifyResult:
    reference: str
    status: str
    transfer_code: str | None = None
    failure_reason: str | None = None


def paystack_checkout_fee_kobo(gross_kobo: int) -> int:
    """Compute Paystack Nigeria local collection fee (1.5% + ₦100, waived < ₦2,500, cap ₦2,000)."""
    if gross_kobo <= 0:
        return 0
    percentage_fee = (gross_kobo * 15 + 999) // 1000
    flat_fee = 0 if gross_kobo < _PAYSTACK_WAIVER_THRESHOLD_KOBO else _PAYSTACK_FLAT_FEE_KOBO
    return min(percentage_fee + flat_fee, _PAYSTACK_FEE_CAP_KOBO)


def _binary_search_gross(target_net: int, low: int, high: int) -> int | None:
    if high < low or high - paystack_checkout_fee_kobo(high) < target_net:
        return None
    while low < high:
        mid = (low + high) // 2
        if mid - paystack_checkout_fee_kobo(mid) >= target_net:
            high = mid
        else:
            low = mid + 1
    return low


def calculate_customer_checkout_amounts(
    agreed_amount_kobo: int,
    *,
    commission_rate: float = 0.10,
) -> CheckoutAmounts:
    """Gross up agreed job price so the customer bears Paystack's checkout fee."""
    if agreed_amount_kobo <= 0:
        raise ValueError("agreed_amount_kobo must be positive.")
    if not 0.0 <= commission_rate <= 1.0:
        raise ValueError("commission_rate must be between 0.0 and 1.0.")

    # Check under-₦2,500 tier first (monotonic on [agreed, 249_999]), else standard/capped tier.
    total_charged_kobo = _binary_search_gross(
        agreed_amount_kobo,
        agreed_amount_kobo,
        _PAYSTACK_WAIVER_THRESHOLD_KOBO - 1,
    )
    if total_charged_kobo is None:
        total_charged_kobo = _binary_search_gross(
            agreed_amount_kobo,
            max(agreed_amount_kobo, _PAYSTACK_WAIVER_THRESHOLD_KOBO),
            agreed_amount_kobo + _PAYSTACK_FEE_CAP_KOBO,
        )
    if total_charged_kobo is None:
        total_charged_kobo = agreed_amount_kobo + _PAYSTACK_FEE_CAP_KOBO

    customer_fee_kobo = total_charged_kobo - agreed_amount_kobo
    platform_commission_kobo = round(agreed_amount_kobo * commission_rate)
    helper_payout_kobo = agreed_amount_kobo - platform_commission_kobo

    return CheckoutAmounts(
        agreed_amount_kobo=agreed_amount_kobo,
        customer_fee_kobo=customer_fee_kobo,
        total_charged_kobo=total_charged_kobo,
        platform_commission_kobo=platform_commission_kobo,
        helper_payout_kobo=helper_payout_kobo,
    )


def verify_paystack_signature(payload: bytes, signature: str, secret: str) -> bool:
    """Verify legacy Paystack `x-paystack-signature` HMAC-SHA512 digest."""
    if not signature or not secret:
        return False
    computed = hmac.new(secret.encode("utf-8"), payload, hashlib.sha512).hexdigest()
    return hmac.compare_digest(computed, signature.strip())


def verify_paystack_v2_signature(
    payload: bytes,
    signature_header: str,
    webhook_secret: str,
    *,
    tolerance_seconds: int = 300,
    now: float | None = None,
) -> bool:
    """Verify Paystack v2 `Paystack-Signature` (`t=<ts>,v1=<key_id>:<hmac_sha512>`)."""
    if not signature_header or not webhook_secret:
        return False

    timestamp_str: str | None = None
    v1_signatures: list[str] = []
    for raw_part in signature_header.split(","):
        part = raw_part.strip()
        if part.startswith("t="):
            timestamp_str = part[2:].strip()
        elif part.startswith("v1="):
            val = part[3:].strip()
            sig_hex = val.split(":", 1)[1].strip() if ":" in val else val
            if sig_hex:
                v1_signatures.append(sig_hex)

    if not timestamp_str or not v1_signatures:
        return False

    try:
        timestamp = int(timestamp_str)
    except ValueError:
        return False

    current_time = time.time() if now is None else now
    if abs(current_time - timestamp) > tolerance_seconds:
        return False

    signed_payload = f"{timestamp_str}.".encode() + payload
    computed = hmac.new(
        webhook_secret.encode("utf-8"),
        signed_payload,
        hashlib.sha512,
    ).hexdigest()

    return any(hmac.compare_digest(computed, candidate) for candidate in v1_signatures)


class PaystackWebhookEvent(TypedDict):
    event: str
    data: dict[str, object]


class PaystackApiEnvelope(TypedDict):
    status: bool
    message: NotRequired[str]
    data: NotRequired[object]


def is_paystack_webhook_event(raw: object) -> TypeGuard[PaystackWebhookEvent]:
    """Narrow parsed JSON webhook payload without using Any."""
    if not isinstance(raw, dict):
        return False
    event_val = raw.get("event")
    data_val = raw.get("data")
    return isinstance(event_val, str) and bool(event_val) and isinstance(data_val, dict)


def _is_paystack_api_envelope(raw: object) -> TypeGuard[PaystackApiEnvelope]:
    if not isinstance(raw, dict):
        return False
    return isinstance(raw.get("status"), bool)


class PaymentGateway(Protocol):
    """Abstract payment processor protocol (Paystack in M2, Flutterwave-ready)."""

    async def list_banks(self) -> list[BankInfo]:
        """List supported Nigerian banks."""
        ...

    async def resolve_bank_account(self, account_number: str, bank_code: str) -> ResolvedAccount:
        """Resolve a 10-digit NUBAN bank account name."""
        ...

    async def create_transfer_recipient(
        self,
        *,
        name: str,
        account_number: str,
        bank_code: str,
    ) -> str:
        """Create a payout recipient and return the gateway recipient code."""
        ...

    async def initialize_transaction(
        self,
        *,
        email: str,
        amount_kobo: int,
        reference: str,
        metadata: dict[str, object],
    ) -> GatewayInitializeResult:
        """Initialize a checkout transaction and return authorization_url."""
        ...

    async def initiate_transfer(
        self,
        *,
        amount_kobo: int,
        recipient_code: str,
        reference: str,
        reason: str,
    ) -> GatewayTransferResult:
        """Initiate a bank transfer payout to a verified recipient."""
        ...

    async def refund_transaction(
        self,
        *,
        transaction_reference: str,
        amount_kobo: int | None = None,
    ) -> GatewayRefundResult:
        """Refund a paid transaction."""
        ...

    async def verify_transaction(self, reference: str) -> GatewayVerifyResult:
        """Actively verify a transaction's status and amount with the payment gateway."""
        ...

    async def verify_transfer(self, reference: str) -> GatewayTransferVerifyResult:
        """Actively verify an outbound transfer's settlement status with the gateway."""
        ...


class PaystackGateway:
    """Async Paystack REST API adapter using httpx and TypeGuard payload narrowing."""

    def __init__(
        self,
        *,
        secret_key: str,
        base_url: str = "https://api.paystack.co",
        timeout_seconds: float = 15.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._secret_key = secret_key
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout_seconds
        self._injected_client = client

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._secret_key}",
            "Content-Type": "application/json",
        }

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
        json_body: dict[str, object] | None = None,
    ) -> object:
        url = f"{self._base_url}{path}"
        try:
            if self._injected_client is not None:
                resp = await self._injected_client.request(
                    method,
                    url,
                    headers=self._headers(),
                    params=params,
                    json=json_body,
                    timeout=self._timeout,
                )
            else:
                async with httpx.AsyncClient(timeout=self._timeout) as client:
                    resp = await client.request(
                        method,
                        url,
                        headers=self._headers(),
                        params=params,
                        json=json_body,
                    )
        except httpx.HTTPError as exc:
            logger.error("paystack_http_error", method=method, path=path, error=str(exc))
            raise ExternalServiceError(
                detail="Payment gateway request failed. Please try again.",
                context={"path": path},
            ) from exc

        try:
            raw: object = resp.json()
        except ValueError as exc:
            logger.error("paystack_invalid_json", path=path, status_code=resp.status_code)
            raise ExternalServiceError(
                detail="Payment gateway returned an invalid response.",
                context={"path": path, "status_code": resp.status_code},
            ) from exc

        if not _is_paystack_api_envelope(raw):
            raise ExternalServiceError(
                detail="Unexpected response format from payment gateway.",
                context={"path": path, "status_code": resp.status_code},
            )

        if resp.status_code >= 400 or not raw["status"]:
            logger.warning(
                "paystack_api_rejected",
                path=path,
                status_code=resp.status_code,
                gateway_message=str(raw.get("message", "")),
            )
            raise ExternalServiceError(
                detail=str(raw.get("message") or "Payment gateway rejected the request."),
                context={"path": path, "status_code": resp.status_code},
            )

        if "data" not in raw:
            raise ExternalServiceError(
                detail="Unexpected response format from payment gateway.",
                context={"path": path, "status_code": resp.status_code},
            )

        return raw["data"]

    async def list_banks(self) -> list[BankInfo]:
        data = await self._request("GET", "/bank", params={"country": "nigeria", "perPage": "100"})
        if not isinstance(data, list):
            return []
        banks: list[BankInfo] = []
        for entry in data:
            if not isinstance(entry, dict):
                continue
            name = entry.get("name")
            code = entry.get("code")
            slug = entry.get("slug")
            if isinstance(name, str) and isinstance(code, str):
                banks.append(
                    BankInfo(
                        name=name,
                        code=code,
                        slug=slug if isinstance(slug, str) else code.lower(),
                    )
                )
        return banks

    async def resolve_bank_account(self, account_number: str, bank_code: str) -> ResolvedAccount:
        try:
            data = await self._request(
                "GET",
                "/bank/resolve",
                params={"account_number": account_number, "bank_code": bank_code},
            )
        except ExternalServiceError as exc:
            raise BankAccountVerificationError(
                detail=exc.detail,
                context={"bank_code": bank_code},
            ) from exc

        if not isinstance(data, dict) or not isinstance(data.get("account_name"), str):
            raise BankAccountVerificationError(context={"bank_code": bank_code})
        return ResolvedAccount(
            account_number=str(data.get("account_number") or account_number),
            account_name=data["account_name"],
            bank_code=bank_code,
        )

    async def create_transfer_recipient(
        self,
        *,
        name: str,
        account_number: str,
        bank_code: str,
    ) -> str:
        data = await self._request(
            "POST",
            "/transferrecipient",
            json_body={
                "type": "nuban",
                "name": name,
                "account_number": account_number,
                "bank_code": bank_code,
                "currency": "NGN",
            },
        )
        if not isinstance(data, dict):
            raise ExternalServiceError(detail="Payment gateway did not return a recipient code.")
        recipient_code: object = data.get("recipient_code")
        if not isinstance(recipient_code, str):
            raise ExternalServiceError(detail="Payment gateway did not return a recipient code.")
        return recipient_code

    async def initialize_transaction(
        self,
        *,
        email: str,
        amount_kobo: int,
        reference: str,
        metadata: dict[str, object],
    ) -> GatewayInitializeResult:
        try:
            data = await self._request(
                "POST",
                "/transaction/initialize",
                json_body={
                    "email": email,
                    "amount": amount_kobo,
                    "reference": reference,
                    "currency": "NGN",
                    "metadata": metadata,
                },
            )
        except ExternalServiceError as exc:
            raise PaymentFailedError(detail=exc.detail, context={"reference": reference}) from exc

        if (
            not isinstance(data, dict)
            or not isinstance(data.get("authorization_url"), str)
            or not isinstance(data.get("access_code"), str)
        ):
            raise PaymentFailedError(context={"reference": reference})

        return GatewayInitializeResult(
            authorization_url=data["authorization_url"],
            access_code=data["access_code"],
            reference=str(data.get("reference") or reference),
        )

    async def initiate_transfer(
        self,
        *,
        amount_kobo: int,
        recipient_code: str,
        reference: str,
        reason: str,
    ) -> GatewayTransferResult:
        data = await self._request(
            "POST",
            "/transfer",
            json_body={
                "source": "balance",
                "amount": amount_kobo,
                "recipient": recipient_code,
                "reference": reference,
                "reason": reason,
            },
        )
        if not isinstance(data, dict) or not isinstance(data.get("transfer_code"), str):
            raise ExternalServiceError(detail="Payment gateway did not return a transfer code.")
        return GatewayTransferResult(
            transfer_code=data["transfer_code"],
            reference=str(data.get("reference") or reference),
            status=str(data.get("status") or "pending"),
        )

    async def refund_transaction(
        self,
        *,
        transaction_reference: str,
        amount_kobo: int | None = None,
    ) -> GatewayRefundResult:
        body: dict[str, object] = {"transaction": transaction_reference}
        if amount_kobo is not None:
            body["amount"] = amount_kobo
        data = await self._request("POST", "/refund", json_body=body)
        status_str = "pending"
        if isinstance(data, dict) and isinstance(data.get("status"), str):
            status_str = data["status"]
        return GatewayRefundResult(reference=transaction_reference, status=status_str)

    async def verify_transaction(self, reference: str) -> GatewayVerifyResult:
        encoded_ref = quote(reference, safe="")
        data = await self._request("GET", f"/transaction/verify/{encoded_ref}")
        if not isinstance(data, dict):
            raise ExternalServiceError(detail="Payment gateway did not return verification data.")
        status_val = data.get("status")
        amount_val = data.get("amount")
        gateway_id = data.get("id")
        return GatewayVerifyResult(
            reference=str(data.get("reference") or reference),
            status=status_val.lower() if isinstance(status_val, str) else "pending",
            amount_kobo=amount_val if isinstance(amount_val, int) else 0,
            gateway_reference=str(gateway_id) if gateway_id is not None else None,
        )

    async def verify_transfer(self, reference: str) -> GatewayTransferVerifyResult:
        encoded_ref = quote(reference, safe="")
        data = await self._request("GET", f"/transfer/verify/{encoded_ref}")
        if not isinstance(data, dict):
            raise ExternalServiceError(detail="Payment gateway did not return transfer data.")
        status_val = data.get("status")
        code_val = data.get("transfer_code")
        failures_val = data.get("failures")
        failure_reason: str | None = None
        if isinstance(failures_val, str) and failures_val.strip():
            failure_reason = failures_val.strip()
        elif (
            isinstance(data.get("gateway_response"), str) and str(data["gateway_response"]).strip()
        ):
            failure_reason = str(data["gateway_response"]).strip()
        return GatewayTransferVerifyResult(
            reference=str(data.get("reference") or reference),
            status=status_val.lower() if isinstance(status_val, str) else "pending",
            transfer_code=code_val if isinstance(code_val, str) else None,
            failure_reason=failure_reason,
        )


_MOCK_BANKS: tuple[BankInfo, ...] = (
    BankInfo(name="Access Bank", code="044", slug="access-bank"),
    BankInfo(name="First Bank of Nigeria", code="011", slug="first-bank-of-nigeria"),
    BankInfo(name="Guaranty Trust Bank", code="058", slug="guaranty-trust-bank"),
    BankInfo(name="Kuda Bank", code="50211", slug="kuda-bank"),
    BankInfo(name="OPay Digital Services Limited", code="999992", slug="opay"),
    BankInfo(name="PalmPay", code="999991", slug="palmpay"),
    BankInfo(name="United Bank For Africa", code="033", slug="united-bank-for-africa"),
    BankInfo(name="Zenith Bank", code="057", slug="zenith-bank"),
)


class MockPaymentGateway:
    """Deterministic in-memory PaymentGateway for offline tests and local dev."""

    def __init__(
        self,
        *,
        fail_transfers: bool = False,
        verified_results: dict[str, GatewayVerifyResult] | None = None,
        verified_transfers: dict[str, GatewayTransferVerifyResult] | None = None,
    ) -> None:
        self.initialized: list[dict[str, object]] = []
        self.transfers: list[dict[str, object]] = []
        self.refunds: list[dict[str, object]] = []
        self.fail_transfers = fail_transfers
        self.verified_results: dict[str, GatewayVerifyResult] = dict(verified_results or {})
        self.verified_transfers: dict[str, GatewayTransferVerifyResult] = dict(
            verified_transfers or {}
        )

    async def list_banks(self) -> list[BankInfo]:
        return list(_MOCK_BANKS)

    async def resolve_bank_account(self, account_number: str, bank_code: str) -> ResolvedAccount:
        if (
            len(account_number) != 10
            or not account_number.isdigit()
            or account_number == "0000000000"
        ):
            raise BankAccountVerificationError(
                detail="Invalid Nigerian NUBAN account number.",
                context={"bank_code": bank_code},
            )
        if not any(b.code == bank_code for b in _MOCK_BANKS):
            raise BankAccountVerificationError(
                detail="Unsupported bank code.",
                context={"bank_code": bank_code},
            )
        return ResolvedAccount(
            account_number=account_number,
            account_name="VERIFIED HELPER ACCOUNT",
            bank_code=bank_code,
        )

    async def create_transfer_recipient(
        self,
        *,
        name: str,
        account_number: str,
        bank_code: str,
    ) -> str:
        return f"RCP_mock_{bank_code}_{account_number[-4:]}"

    async def initialize_transaction(
        self,
        *,
        email: str,
        amount_kobo: int,
        reference: str,
        metadata: dict[str, object],
    ) -> GatewayInitializeResult:
        self.initialized.append(
            {
                "email": email,
                "amount_kobo": amount_kobo,
                "reference": reference,
                "metadata": metadata,
            }
        )
        return GatewayInitializeResult(
            authorization_url=f"https://checkout.paystack.com/mock/{reference}",
            access_code=f"acc_{reference[:12]}",
            reference=reference,
        )

    async def initiate_transfer(
        self,
        *,
        amount_kobo: int,
        recipient_code: str,
        reference: str,
        reason: str,
    ) -> GatewayTransferResult:
        if self.fail_transfers:
            raise ExternalServiceError(detail="Simulated transfer failure.")
        self.transfers.append(
            {
                "amount_kobo": amount_kobo,
                "recipient_code": recipient_code,
                "reference": reference,
                "reason": reason,
            }
        )
        return GatewayTransferResult(
            transfer_code=f"TRF_mock_{reference[:12]}",
            reference=reference,
            status="pending",
        )

    async def refund_transaction(
        self,
        *,
        transaction_reference: str,
        amount_kobo: int | None = None,
    ) -> GatewayRefundResult:
        self.refunds.append(
            {
                "transaction_reference": transaction_reference,
                "amount_kobo": amount_kobo,
            }
        )
        return GatewayRefundResult(reference=transaction_reference, status="pending")

    async def verify_transaction(self, reference: str) -> GatewayVerifyResult:
        if reference in self.verified_results:
            return self.verified_results[reference]
        return GatewayVerifyResult(reference=reference, status="pending", amount_kobo=0)

    async def verify_transfer(self, reference: str) -> GatewayTransferVerifyResult:
        if reference in self.verified_transfers:
            return self.verified_transfers[reference]
        return GatewayTransferVerifyResult(
            reference=reference,
            status="success",
            transfer_code=f"TRF_mock_{reference[:12]}",
        )


def get_payment_gateway(settings: Settings | None = None) -> PaymentGateway:
    """Factory selecting MockPaymentGateway or PaystackGateway via PAYMENT_PROVIDER."""
    app_settings = settings or get_settings()
    key = app_settings.PAYSTACK_SECRET_KEY.strip()
    is_placeholder = not key or "CHANGE_ME" in key
    if app_settings.PAYMENT_PROVIDER == "paystack" and not is_placeholder:
        return PaystackGateway(
            secret_key=key,
            base_url=str(app_settings.PAYSTACK_BASE_URL),
        )
    return MockPaymentGateway()
