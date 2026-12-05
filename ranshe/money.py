"""Money. The deposit rate belongs to the business. Nothing here is a fixed fee."""

from decimal import Decimal, ROUND_HALF_UP

from ranshe.errors import PrecheckError


def money_string(amount: Decimal) -> str:
    quantized = amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return f"{quantized:.2f}"


def rate_label(rate: Decimal) -> str:
    percent = rate * Decimal(100)
    integral = percent.quantize(Decimal("1"))
    if percent != integral:
        return f"{percent.quantize(Decimal('0.01'))}%"
    return f"{integral}%"


def deposit_amount(price: Decimal, rate: Decimal) -> Decimal:
    if not isinstance(price, Decimal) or not isinstance(rate, Decimal):
        raise PrecheckError("Цена и доля аванса считаются как Decimal.")
    if price <= 0:
        raise PrecheckError("Цена услуги должна быть больше нуля.")
    if rate <= 0 or rate > Decimal("0.5"):
        raise PrecheckError("Доля аванса должна быть больше нуля и не больше половины цены.")
    return (price * rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
