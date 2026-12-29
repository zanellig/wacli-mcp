"""Which digits an international phone number stands for.

A wrong digit is someone else's number, so this never adds, drops or guesses one. It refuses instead.

The rules of each country come from `phonenumberslite`, the Python version of Google's libphonenumber: the country
codes in use, how long a number can be, and which digits are dialled only inside the country.
"""

from __future__ import annotations

import re

from phonenumbers import (
    NumberParseException,
    PhoneNumberFormat,
    ValidationResult,
    format_number,
    is_possible_number_with_reason,
    parse,
)

# Digits with common separators, as in "+54 9 11 1234-5678" and "(555) 123-4567".
_SHAPE = re.compile(r"\+?[0-9(][0-9 ().-]*")


class PhoneNumberError(ValueError):
    """The text is not a complete international number. The message says what is wrong, for the agent."""


def international_digits(text: str) -> str:
    """The digits of a number written with `+` and its country code, all of them and in order.

    Raises:
        PhoneNumberError: for anything else, a number without `+` included. It could lack its country code:
            "(51) 91234-5678" is from Brazil, and +51 912 345 678 is someone in Peru.
    """
    if not _SHAPE.fullmatch(text):
        raise PhoneNumberError("This is not a phone number.")
    if not text.startswith("+"):
        raise PhoneNumberError("This number has no `+` and country code.")
    digits = re.sub(r"[^0-9]", "", text)
    try:
        number = parse(f"+{digits}")
    except NumberParseException as exc:
        if exc.error_type == NumberParseException.INVALID_COUNTRY_CODE:
            raise PhoneNumberError("This number doesn't start with a country code in use.") from exc
        raise PhoneNumberError("This number has too few or too many digits.") from exc
    length = is_possible_number_with_reason(number)
    if length == ValidationResult.IS_POSSIBLE_LOCAL_ONLY:
        raise PhoneNumberError(
            f"This number is not complete. After country code +{number.country_code}, it is as short as a number "
            "without its area code."
        )
    if length != ValidationResult.IS_POSSIBLE:
        raise PhoneNumberError(f"This number has too few or too many digits for country code +{number.country_code}.")
    # `parse` leaves out what is dialled only inside the country, such as the 0 in "+44 (0)20 7946 0958".
    if format_number(number, PhoneNumberFormat.E164) != f"+{digits}":
        raise PhoneNumberError(
            f"This number has digits that are dialled only inside the country, after country code +{number.country_code}."
        )
    return digits
