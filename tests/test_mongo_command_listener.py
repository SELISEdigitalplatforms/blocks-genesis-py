"""The Mongo command listener is registered once per process, however many providers are made."""
from unittest.mock import MagicMock, patch

import pytest

from blocks_genesis._database import mongo_context
from blocks_genesis._database.mongo_context import MongoDbContextProvider

P = "blocks_genesis._database.mongo_context."


@pytest.fixture
def not_yet_registered():
    previous = mongo_context._command_listener_registered
    mongo_context._command_listener_registered = False
    yield
    mongo_context._command_listener_registered = previous


@patch(P + "get_tenant_service", MagicMock())
def test_making_several_providers_registers_one_listener(not_yet_registered):
    with patch(P + "register") as register:
        MongoDbContextProvider()
        MongoDbContextProvider()
        MongoDbContextProvider()

    register.assert_called_once()


@patch(P + "get_tenant_service", MagicMock())
def test_the_registered_listener_is_the_event_subscriber(not_yet_registered):
    with patch(P + "register") as register:
        MongoDbContextProvider()

    listener = register.call_args.args[0]
    assert type(listener).__name__ == "MongoEventSubscriber"
