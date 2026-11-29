"""Property tests for _get_provider.

The rule under test: a connection string that starts with amqp:// or amqps:// (any case,
surrounding whitespace ignored) means RabbitMQ, and any other string means Azure.
"""

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from blocks_genesis._message.message_configuration import _get_provider


def _is_amqp(text: str) -> bool:
    return text.strip().lower().startswith(("amqp://", "amqps://"))


@settings(max_examples=300, deadline=None)
@given(
    lead=st.sampled_from(["", " ", "\t", "\n "]),
    scheme=st.sampled_from(["amqp", "amqps", "AMQP", "Amqps"]),
    rest=st.text(),
)
def test_every_amqp_or_amqps_string_is_rabbitmq(lead, scheme, rest):
    assert _get_provider(f"{lead}{scheme}://{rest}") == "rabbitmq"


@settings(max_examples=300, deadline=None)
@given(text=st.text().filter(lambda s: not _is_amqp(s)))
def test_every_other_string_is_azure(text):
    assert _get_provider(text) == "azure"


@pytest.mark.parametrize(
    "connection_string",
    [
        " amqp://guest:guest@rabbit:5672/",
        "amqp://user:pa[ss@rabbit:5672/",
        "amqp://user:pa%5Bss@rabbit:5672/",
    ],
)
def test_pinned_rabbitmq_cases(connection_string):
    assert _get_provider(connection_string) == "rabbitmq"


def test_pinned_azure_service_bus_case():
    connection_string = (
        "Endpoint=sb://example.servicebus.windows.net/;"
        "SharedAccessKeyName=RootManageSharedAccessKey;SharedAccessKey=placeholder"
    )
    assert _get_provider(connection_string) == "azure"
