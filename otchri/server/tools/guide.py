"""The guide: the workflow (playbook), and the input mapper and output mapper contracts."""

from __future__ import annotations

from importlib import resources
from typing import Literal

from otchri.server.context import Tools


def text(name: str) -> str:
    """Read a packaged guide file.

    :param name: File name in ``otchri.server``.
    :return: Its text.
    """
    return resources.files("otchri.server").joinpath(name).read_text()


def topic_text(topic: str) -> str:
    """Assemble one guide topic.

    :param topic: workflow, input_mapper, or output_mapper.
    :return: The topic's text.
    """
    if topic == "workflow":
        return text("playbook.md")
    if topic == "input_mapper":
        import otchri.input_mapper as contract

        return (contract.__doc__ or "") + "\n\n" + text("input_mapper.md")
    if topic == "output_mapper":
        return text("output_mapper.md")
    raise ValueError("topic must be workflow, input_mapper or output_mapper")


def register(t: Tools) -> None:
    """Register the guide tool and the learning prompt.

    :param t: Shared tool context.
    :return: None.
    """

    @t.tool(
        "Otchri's guide. `workflow` (read first): the steps from interface to findings and which tools each "
        "step uses. `input_mapper`: how to write an input mapper, its rules and an example. `output_mapper`: "
        "how to write a "
        "output mapper (raw observation -> output symbol)."
    )
    def guide(topic: Literal["workflow", "input_mapper", "output_mapper"] = "workflow") -> str:
        """Read one topic of the guide.

        :param topic: workflow, input_mapper, or output_mapper.
        :return: The topic's text.
        """
        return topic_text(topic)

    @t.server.prompt(name="otchri_learn", description="Playbook: learn a target's state machine and find suspicious "
                                                       "behavior.")
    def otchri_learn(target: str = "") -> str:
        """Build a learning prompt for an optional target.

        :param target: Target description.
        :return: The playbook and target description.
        """
        return text("playbook.md") + (f"\n\nTarget: {target}\n" if target else "")
