"""One-state target and mapper for the inner Otchri instance."""

from otchri.adapter import Adapter, action


class Ping(Adapter):
    """Provide one deterministic observation."""

    def reset(self) -> None:
        """Reset the fixture.

        :return: None.
        """

    @action()
    def ping(self) -> dict[str, str]:
        """Send a ping.

        :return: The fixture response.
        """
        return {"reply": "pong"}


def abstract(raw: dict[str, str]) -> str:
    """Map the fixture's reply to an output symbol.

    :param raw: Fixture observation.
    :return: The reply symbol.
    """
    return raw["reply"]
