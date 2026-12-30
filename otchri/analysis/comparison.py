"""Compare the learned models of any number of implementations, completely.

``find_differences`` runs all models on the same words, breadth first, through every combination of states they reach
together. Every input that two of them answer differently there is a difference, with a shortest word. The combinations
are finite, so the search ends, and no difference between any two models is left out.

It also goes on behind differences. What follows one is often its consequence, since the implementations have done
different things by then, but another bug can hide there. So the differences come in two parts: first those between
implementations that had answered alike until then, and after them those that come only after an earlier difference.

``compare`` lists all of the first, and of the later ones those that show an answer no listed place shows. It counts the
rest. ``compare`` also confirms every difference on the implementations, see ``otchri.analysis.confirming.confirm``.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from itertools import combinations
from typing import Any

from aalpy.automata import MealyState

from otchri.analysis.confirming.confirm import Found, Prediction, confirm_places
from otchri.analysis.confirming.predictor import Predictor
from otchri.analysis.model import _backtrack, _state, model_from_dict
from otchri.core.project.project import Project


@dataclass(frozen=True)
class Learned:
    """A model to compare, with the experiment it comes from."""

    model: dict[str, Any]
    params: dict[str, Any]
    implementation: str  # a name for titles


@dataclass
class Difference:
    """A word whose last input models answer differently."""

    word: list[str]
    answers: dict[str, str]  # the output to the last input, by model name
    first: bool  # models that differ here have answered alike until then
    # whose answer it shows, in which state and to which input: (model name, state ID, input)
    shows: frozenset[tuple[str, str, str]] = field(default=frozenset(), compare=False)


@dataclass(frozen=True)
class _Reached:
    """What one word reaches: a node of the search."""

    states: tuple[MealyState, ...]  # the state of each model
    histories: tuple[int, ...]  # per model a number, equal for models that answered the whole word alike


@dataclass(frozen=True)
class _Pair:
    """Two models, each in a state, that answer an input differently. Another word that shows it shows nothing new."""

    model_a: int
    state_a: MealyState
    model_b: int
    state_b: MealyState
    letter: str


@dataclass
class _Disagreement:
    """A word whose last input some models answer differently, with the pairs that do."""

    word: list[str]
    answers: dict[str, str]
    shows: frozenset[tuple[str, str, str]]  # see Difference
    first: set[_Pair]  # the pairs that had answered alike until then
    later: set[_Pair]  # the pairs that had differed before


def find_differences(models: dict[str, dict[str, Any]], starts: dict[str, str] | None = None) -> list[Difference]:
    """Find every input that two models answer differently, in every combination of states the two reach by one word.

    :param models: Model snapshots by name; only the inputs they share are compared.
    :param starts: State to start from by model name; default the initial states.
    :return: The differences, each with a shortest word: first those between models that had answered alike until
        then. One that only repeats what two models answer in the same states, while a third is in another, is left out.
    """
    starts = starts or {}
    states = tuple(_state(model_from_dict(model), starts.get(name)) for name, model in models.items())
    disagreements = _disagreements(list(models), states, shared_inputs(models))
    return _without_repeats(disagreements)


def _disagreements(names: list[str], start: tuple[MealyState, ...], inputs: list[str]) -> list[_Disagreement]:
    """Run all models on the same words, breadth first, through every combination of states they reach together.

    :param names: Name of each model.
    :param start: State each starts from.
    :param inputs: The inputs to use.
    :return: Every input that some answer differently, shorter words first.
    """
    origin = _Reached(start, (0,) * len(start))
    came_from: dict[_Reached, tuple[_Reached, str] | None] = {origin: None}
    queue = deque([origin])
    found = []
    while queue:
        here = queue.popleft()
        for letter in inputs:
            outputs = [state.output_fun[letter] for state in here.states]
            if len(set(outputs)) > 1:
                first, later = _differing_pairs(here, letter, outputs)
                word = [*_backtrack(came_from, here), letter]
                shows = frozenset((name, state.state_id, letter)
                                  for name, state in zip(names, here.states, strict=True))
                found.append(_Disagreement(word, dict(zip(names, outputs, strict=True)), shows, first, later))
            following = _Reached(tuple(state.transitions[letter] for state in here.states),
                                 _numbered(list(zip(here.histories, outputs, strict=True))))
            if following not in came_from:
                came_from[following] = (here, letter)
                queue.append(following)
    return found


def _differing_pairs(here: _Reached, letter: str, outputs: list[str]) -> tuple[set[_Pair], set[_Pair]]:
    """Find the pairs of models that answer an input differently.

    :param here: Where the models are.
    :param letter: The input.
    :param outputs: The answer of each.
    :return: The pairs that had answered alike until then, and the others.
    """
    first, later = set(), set()
    for a, b in combinations(range(len(outputs)), 2):
        if outputs[a] == outputs[b]:
            continue
        pair = _Pair(a, here.states[a], b, here.states[b], letter)
        if here.histories[a] == here.histories[b]:
            first.add(pair)
        else:
            later.add(pair)
    return first, later


def _without_repeats(disagreements: list[_Disagreement]) -> list[Difference]:
    """Keep a word only when it shows a pair that no word before it shows.

    :param disagreements: Everything found, shorter words first.
    :return: The first differences, and then those that only show up after an earlier one.
    """
    listed, rest, shown = [], [], set()
    for one in disagreements:
        if one.first - shown:
            listed.append(Difference(one.word, one.answers, first=True, shows=one.shows))
            shown |= one.first
        else:
            rest.append(one)
    # a listed word shows its later pairs as well
    words = {tuple(difference.word) for difference in listed}
    for one in disagreements:
        if tuple(one.word) in words:
            shown |= one.later
    for one in rest:
        pairs = one.first | one.later
        if pairs - shown:
            listed.append(Difference(one.word, one.answers, first=False, shows=one.shows))
            shown |= pairs
    return listed


def _numbered(keys: list[Any]) -> tuple[int, ...]:
    """Number equal keys alike, in the order they appear: ``[x, y, x]`` gives ``(0, 1, 0)``."""
    numbers: dict[Any, int] = {}
    for key in keys:
        numbers.setdefault(key, len(numbers))
    return tuple(numbers[key] for key in keys)


def shared_inputs(models: dict[str, dict[str, Any]]) -> list[str]:
    """The inputs every model has.

    :param models: Model snapshots by name.
    :return: Input names, sorted.
    """
    return sorted(set.intersection(*(set(model["inputs"]) for model in models.values())))


def distinguish(model: dict[str, Any], start_a: str, start_b: str, limit: int) -> dict[str, Any]:
    """Find words that two states of a model answer differently.

    :param model: Model snapshot.
    :param start_a: First state ID.
    :param start_b: Second state ID.
    :param limit: Most words to return.
    :return: Whether the states behave the same, the shortest words that tell them apart, with both outputs, and how
        many ``more`` there are.
    """
    machine = model_from_dict(model)
    state_a, state_b = _state(machine, start_a), _state(machine, start_b)
    found = [difference for difference in find_differences({"a": model, "b": model}, {"a": start_a, "b": start_b})
             if difference.first]
    listed = []
    for difference in found[:limit]:
        outputs_a = machine.compute_output_seq(state_a, difference.word)
        outputs_b = machine.compute_output_seq(state_b, difference.word)
        listed.append({"word": difference.word, "input": difference.word[-1], "output_a": outputs_a[-1],
                       "output_b": outputs_b[-1], "outputs_a": outputs_a, "outputs_b": outputs_b})
    result = {"equivalent": not found, "differences": listed}
    if len(found) > limit:
        result["more"] = len(found) - limit
    return result


# -- on the implementations -------------------------------------------------------------------------------------------
def compare(project: Project, learned: dict[str, Learned], limit: int) -> dict[str, Any]:
    """Compare learned models and confirm their differences on the implementations.

    :param project: The project.
    :param learned: The models by experiment ID.
    :param limit: Most differences to confirm and to list.
    :return: Whether the models are equivalent on their shared inputs, the differences to judge, see
        ``confirm_places``, and how many ``only_repeat_answers``, see ``_with_new_answers``.
    """
    models = {experiment_id: one.model for experiment_id, one in learned.items()}
    predictors = {experiment_id: Predictor(project, one.params, one.model) for experiment_id, one in learned.items()}
    differences = find_differences(models)
    places = _with_new_answers([(difference, _place(learned, predictors, difference)) for difference in differences])
    shared = shared_inputs(models)
    result = {"equivalent": not places,
              "implementations": {experiment_id: one.implementation for experiment_id, one in learned.items()},
              "shared_inputs": shared}
    not_shared = {letter for model in models.values() for letter in model["inputs"]} - set(shared)
    if not_shared:
        result["inputs_not_compared"] = sorted(not_shared)
    if len(places) < len(differences):
        result["only_repeat_answers"] = len(differences) - len(places)
    return result | confirm_places(project, places, limit)


def _with_new_answers(differences: list[tuple[Difference, Found]]) -> list[Found]:
    """Leave out the later differences that show nothing new.

    Once implementations have answered differently, they are in states that need not correspond, and nearly every
    combination of these states differs in something. An answer is one implementation, in one state, to one input. A
    later difference is listed when it shows an answer that no listed place shows.

    :param differences: Every difference with its place, the first ones in front.
    :return: The places of all first differences, and of the later ones with a new answer.
    """
    listed, shown = [], set()
    for difference, place in differences:
        if difference.first or difference.shows - shown:
            listed.append(place)
            if not place.unsendable:  # what cannot be sent shows nothing
                shown |= difference.shows
    return listed


def _place(learned: dict[str, Learned], predictors: dict[str, Predictor], difference: Difference) -> Found:
    """Say which queries would show a difference.

    :param learned: The models by experiment ID.
    :param predictors: What asks for a word on each, by experiment ID.
    :param difference: The difference.
    :return: One query per implementation.
    """
    word, last = difference.word, difference.word[-1]
    outputs = {experiment_id: predictor.outputs(word) for experiment_id, predictor in predictors.items()}
    answers: dict[str, list[str]] = {}
    for experiment_id, output in difference.answers.items():
        answers.setdefault(output, []).append(experiment_id)
    who_answers_what = []
    for output, experiment_ids in answers.items():
        names = ", ".join(learned[experiment_id].implementation for experiment_id in experiment_ids)
        who_answers_what.append(f"{output} on {names}")
    place: dict[str, Any] = {"word": word}
    before = [steps[:-1] for steps in outputs.values()]
    if before[0] and all(steps == before[0] for steps in before):
        place["outputs_before"] = before[0]
    if not difference.first:
        place["after_a_difference"] = True
    return Found("comparison", f"{last}: {'; '.join(who_answers_what)}",
                 [Prediction(predictor.query(word, outputs[experiment_id]), experiment_id)
                  for experiment_id, predictor in predictors.items()],
                 group={"input": last, "answers": answers}, place=place,
                 unsendable=_why_unsendable(predictors, word, outputs), compares_implementations=True)


def _why_unsendable(predictors: dict[str, Predictor], word: list[str], outputs: dict[str, list[str]]) -> str | None:
    """Say why sending a word to every implementation could not show a difference.

    :param predictors: What knows each experiment's bounds and input mapper version, by experiment ID.
    :param word: The word.
    :param outputs: What each model answers to it.
    :return: The reason, or None when the word can be sent.
    """
    if len({predictor.params["input_mapper_id"] for predictor in predictors.values()}) == 1:
        return ("these models are of the same input mapper version: one of them is wrong here, or they use different "
                "output mappers or input groups. query_sul(inputs=[...]) shows what the system does")
    blocked = [predictor.blocked(word, outputs[experiment_id]) for experiment_id, predictor in predictors.items()]
    if blocked[0][-1] or any(steps != blocked[0] for steps in blocked):
        return "the bounds of these experiments block different steps of this word"
    return None
