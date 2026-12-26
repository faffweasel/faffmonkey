#!/usr/bin/env python3
"""Language-scoped vocabulary questions, recall grades and SM-2 schedules."""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
from copy import deepcopy
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo


# Too soon for the user to have read a new question and replied.
MIN_ANSWER_SECONDS = 5

DEFAULT_PHRASES = {
    "question": "What does it mean?",
    "next_review": "Next review {date}.",
    "tomorrow": "Next review tomorrow.",
    "later_today": "Back later today.",
    "skipped": "Skipped until tomorrow.",
    "known": "marked known. It won't come back.",
    "undone": "Undone. {word} is open again.",
    "done": "Nothing else is waiting.",
    "stopped": "That's all for now.",
    "example": "Example: ",
    "note": "Note: ",
    "date": "%-d %b",
}


@dataclass
class Example:
    sentence: str
    meaning: str


@dataclass
class Word:
    id: str
    word: str
    meaning: str
    phonetic: str | None = None
    transliteration: str | None = None
    example: Example | None = None
    notes: str | None = None


@dataclass
class Schedule:
    status: str = "learning"
    ease: float = 2.5
    reps: int = 0
    interval: int = 0
    next_review: str | None = None


@dataclass
class Settings:
    review_limit: int = 25
    new_limit: int = 5
    phonetic: bool = True
    transliteration: bool = True
    phrases: dict[str, str] = field(default_factory=lambda: DEFAULT_PHRASES.copy())


@dataclass
class Question:
    id: str
    kind: str
    date: str
    shown: list[str] = field(default_factory=list)
    hints: list[str] = field(default_factory=list)
    opened: float = 0.0


@dataclass
class Answer:
    id: str
    verdict: str
    text: str
    date: str


@dataclass
class Daily:
    date: str = ""
    introduced: list[str] = field(default_factory=list)
    reasks: list[str] = field(default_factory=list)
    reasked: list[str] = field(default_factory=list)
    reviewed: int = 0
    remaining: int | None = None


@dataclass
class Checkpoint:
    question: Question
    schedule: Schedule | None
    daily: Daily
    skipped: dict[str, str]
    history_length: int


@dataclass
class State:
    words: dict[str, Schedule] = field(default_factory=dict)
    open: Question | None = None
    history: list[Answer] = field(default_factory=list)
    daily: Daily = field(default_factory=Daily)
    skipped: dict[str, str] = field(default_factory=dict)
    last_answer: Checkpoint | None = None


class Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise ValueError(message)


def parse_args() -> argparse.Namespace:
    parser = Parser(description=__doc__)
    parser.add_argument("--language", required=True)
    commands = parser.add_subparsers(dest="command", required=True, parser_class=Parser)
    ask_command = commands.add_parser("ask")
    ask_command.add_argument("--count", type=int)
    answer = commands.add_parser("answer")
    answer.add_argument("id")
    answer.add_argument("verdict", choices=("right", "close", "wrong", "skip", "know"))
    answer.add_argument("--text", required=True)
    commands.add_parser("undo")
    regrade = commands.add_parser("regrade")
    regrade.add_argument("verdict", choices=("right", "close", "wrong"))
    commands.add_parser("hint")
    settings = commands.add_parser("settings")
    settings.add_argument("--review-limit", type=int)
    settings.add_argument("--new-limit", type=int)
    layers = settings.add_mutually_exclusive_group()
    layers.add_argument("--hide", choices=("phonetic", "transliteration"))
    layers.add_argument("--show", choices=("phonetic", "transliteration"))
    commands.add_parser("progress")
    history = commands.add_parser("history")
    history.add_argument("--limit", type=int, default=10)
    reset = commands.add_parser("reset")
    reset.add_argument("--confirm", action="store_true")
    args = parser.parse_args()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", args.language):
        parser.error("language must be a single identifier, such as ja or es")
    if args.command == "settings":
        for name in ("review_limit", "new_limit"):
            value = getattr(args, name)
            if value is not None and value < 0:
                parser.error(f"{name.replace('_', '-')} must be non-negative")
    if args.command == "history" and args.limit < 0:
        parser.error("limit must be non-negative")
    return args


def load_words(path: Path) -> dict[str, Word]:
    if not path.exists():
        raise ValueError(
            "No word list yet. Ask the user which language they are learning, "
            "which language they learn from, their level and what words they want; "
            f"write {path} using the schema in SKILL.md."
        )
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("words"), list):
        raise ValueError("words.json must contain an object with a words list")
    words = {}
    for entry in data["words"]:
        if not isinstance(entry, dict):
            print("skipping entry: missing id, word and meaning", file=sys.stderr)
            continue
        missing = [key for key in ("id", "word", "meaning")
                   if not isinstance(entry.get(key), str) or not entry[key].strip()]
        if missing:
            print(f"skipping {entry.get('id', '(no id)')}: missing {', '.join(missing)}",
                  file=sys.stderr)
            continue
        optional = {key: entry[key] for key in ("phonetic", "transliteration", "notes")
                    if isinstance(entry.get(key), str)}
        example = entry.get("example")
        if isinstance(example, dict) and all(
            isinstance(example.get(key), str) for key in ("sentence", "meaning")
        ):
            optional["example"] = Example(example["sentence"], example["meaning"])
        words[entry["id"]] = Word(entry["id"], entry["word"], entry["meaning"], **optional)
    return words


def load_state(path: Path, today: str) -> State:
    if not path.exists():
        return State(daily=Daily(today))
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("state.json must contain an object")
    state = State(
        words={wid: Schedule(**saved) for wid, saved in data.get("words", {}).items()},
        open=Question(**data["open"]) if data.get("open") else None,
        history=[Answer(**item) for item in data.get("history", [])],
        daily=Daily(**data.get("daily", {})),
        skipped=data.get("skipped", {}),
    )
    saved = data.get("last_answer")
    if saved:
        state.last_answer = Checkpoint(
            question=Question(**saved["question"]),
            schedule=Schedule(**saved["schedule"]) if saved["schedule"] else None,
            daily=Daily(**saved["daily"]), skipped=saved["skipped"],
            history_length=saved["history_length"],
        )
    if state.daily.date != today:
        state.daily = Daily(today)
    return state


def load_settings(path: Path) -> Settings:
    config = Settings(**json.loads(path.read_text(encoding="utf-8"))) if path.exists() else Settings()
    config.phrases = DEFAULT_PHRASES | config.phrases
    return config


def save_json(path: Path, data: dict) -> None:
    """Replace only after the complete JSON has been written successfully."""
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=f".{path.stem}-", suffix=".tmp", delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def add_days(today: str, days: int) -> str:
    return (datetime.fromisoformat(today) + timedelta(days=days)).date().isoformat()


def queues(words: dict[str, Word], state: State, today: str) -> tuple[list[str], list[str]]:
    reviews, new = [], []
    for wid in words:
        if state.skipped.get(wid) == today:
            continue
        schedule = state.words.get(wid)
        if schedule is None:
            new.append(wid)
        elif schedule.status != "known" and (
            not schedule.next_review or schedule.next_review <= today or wid in state.skipped
        ):
            reviews.append(wid)
    reviews.sort(key=lambda wid: state.words[wid].next_review or "")
    return reviews, new


def progress(words: dict[str, Word], state: State, config: Settings, today: str) -> dict:
    counts = {"new": 0, "learning": 0, "known": 0}
    for wid in words:
        schedule = state.words.get(wid)
        counts[schedule.status if schedule else "new"] += 1
    return {**counts, "due": len(queues(words, state, today)[0]),
            "new_remaining": counts["new"], "new_today": len(state.daily.introduced),
            "new_limit": config.new_limit}


def ask(words: dict[str, Word], state: State, config: Settings, today: str,
        now: float, exclude: str | None = None) -> dict:
    reviews, new = queues(words, state, today)
    reviews = reviews[:max(0, config.review_limit - state.daily.reviewed)]
    if state.open and state.open.id not in words:
        raise ValueError("The open question is missing from words.json; restore its entry")
    reasks = [wid for wid in state.daily.reasks if wid in words
              and wid not in state.daily.reasked and wid not in state.skipped
              and state.words[wid].status != "known"]
    if state.open is None and state.daily.remaining != 0:
        candidates, kind = [wid for wid in reviews if wid != exclude], "review"
        if not candidates and len(state.daily.introduced) < config.new_limit:
            candidates, kind = new, "new"
        if not candidates:
            candidates = [wid for wid in reasks if wid != exclude]
            kind = "reask"
        if candidates:
            wid = candidates[0]
            shown = [layer for layer in ("phonetic", "transliteration")
                     if getattr(config, layer) and getattr(words[wid], layer)]
            state.open = Question(wid, kind, today, shown, opened=now)
    return practice_message(words, state, config)


def practice_message(words: dict[str, Word], state: State, config: Settings,
                     prefix: str = "") -> dict:
    question = state.open
    message = config.phrases["stopped" if state.daily.remaining == 0 else "done"]
    if question:
        word = words[question.id]
        readings = [getattr(word, layer) for layer in ("phonetic", "transliteration")
                    if (layer in question.shown or layer in question.hints) and getattr(word, layer)]
        message = word.word
        if readings:
            message += f" ({' / '.join(readings)})"
        message += f'\n\n{config.phrases["question"]}'
    return {"kind": question.kind if question else "done", "id": question.id if question else None,
            "message": f"{prefix}\n\n{message}" if prefix else message}


def schedule_review(schedule: Schedule, verdict: str, today: str) -> None:
    if verdict == "wrong":
        schedule.reps, schedule.interval = 0, 1
    else:
        schedule.reps += 1
        schedule.interval = (1 if schedule.reps == 1 else 6 if schedule.reps == 2
                             else round(schedule.interval * schedule.ease))
        schedule.ease = round(max(1.3, schedule.ease + (0.1 if verdict == "right" else -0.14)), 2)
    schedule.next_review = add_days(today, schedule.interval)


def answer(state: State, wid: str, verdict: str, text: str, today: str) -> dict:
    question = state.open
    if question is None or question.id != wid:
        reason = "No question is open" if question is None else f"{wid} is not the open question"
        raise ValueError(
            f"{reason}; answer refused and nothing saved. "
            "If the agent already has a message from this turn, it must send that message."
        )
    state.last_answer = Checkpoint(
        deepcopy(question), deepcopy(state.words.get(question.id)),
        deepcopy(state.daily), state.skipped.copy(), len(state.history),
    )
    if state.daily.remaining:
        state.daily.remaining -= 1
    reask_today = False
    kind ="review" if question.kind == "reask" and question.date < today else question.kind
    if question.hints and verdict == "right":
        verdict = "close"
    if verdict == "skip":
        state.skipped[question.id] = today
    else:
        state.skipped.pop(question.id, None)
        schedule = state.words.setdefault(question.id, Schedule())
        if verdict == "know":
            schedule.status = "known"
        elif kind != "reask":
            schedule_review(schedule, verdict, today)
            if kind == "review":
                state.daily.reviewed += 1
            if kind == "new":
                state.daily.introduced.append(question.id)
            if kind == "new" or verdict in ("close", "wrong"):
                state.daily.reasks.append(question.id)
                reask_today = True
    if kind == "reask":
        state.daily.reasked.append(question.id)
    record = Answer(question.id, verdict, text, today)
    state.history.append(record)
    state.open = None
    result = asdict(record)
    if reask_today:
        result["reask_today"] = True
    if verdict in ("right", "close", "wrong"):
        result["next_review"] = state.words[question.id].next_review
    return result


def return_time(result: dict, today: str, phrases: dict[str, str]) -> str:
    if result.get("reask_today"):
        return phrases["later_today"]
    if result["next_review"] == add_days(today, 1):
        return phrases["tomorrow"]
    date = datetime.fromisoformat(result["next_review"])
    return phrases["next_review"].replace("{date}", date.strftime(phrases["date"]))


def feedback(word: Word, result: dict, today: str, phrases: dict[str, str]) -> str:
    verdict = result["verdict"]
    if verdict == "know":
        return f'{word.word} - {phrases["known"]}'
    mark = {"right": "✓ ", "close": "≈ ", "wrong": "✗ ", "skip": ""}[verdict]
    returns = phrases["skipped"] if verdict == "skip" else return_time(result, today, phrases)
    message = f"{mark}{word.word} - {word.meaning}. {returns}"
    if verdict != "right":
        if word.example:
            message += f'\n{phrases["example"]}{word.example.sentence} ({word.example.meaning})'
        if word.notes:
            message += f'\n{phrases["note"]}{word.notes}'
    return message


def restore_answer(state: State, today: str) -> Answer:
    checkpoint = state.last_answer
    if checkpoint is None or not state.history or state.history[-1].date != today:
        raise ValueError("No answer from today to repair")
    record = state.history[-1]
    if checkpoint.schedule is None:
        state.words.pop(checkpoint.question.id, None)
    else:
        state.words[checkpoint.question.id] = deepcopy(checkpoint.schedule)
    state.open = deepcopy(checkpoint.question)
    state.daily = deepcopy(checkpoint.daily)
    state.skipped = checkpoint.skipped.copy()
    state.history = state.history[:checkpoint.history_length]
    state.last_answer = None
    return record


def replace_answer(state: State, verdict: str, text: str | None, today: str) -> dict:
    """Grade the last answer again, keeping its text if none is given.

    The open question and the number left in the session stay as they are."""
    open_question, remaining = state.open, state.daily.remaining
    record = restore_answer(state, today)
    graded = answer(state, record.id, verdict, record.text if text is None else text, today)
    state.open, state.daily.remaining = open_question, remaining
    return graded


def hint(words: dict[str, Word], state: State) -> dict:
    question = state.open
    if question is None:
        raise ValueError("No open question for this language; run ask first")
    if question.id not in words:
        raise ValueError("The open question is missing from words.json; restore its entry")
    for layer in ("phonetic", "transliteration", "example"):
        if layer in question.shown or layer in question.hints:
            continue
        value = getattr(words[question.id], layer)
        if value:
            question.hints.append(layer)
            return {"layer": layer, "value": asdict(value) if isinstance(value, Example) else value}
    raise ValueError("No more hints for this word")


def settings(words: dict[str, Word], state: State, config: Settings,
             args: argparse.Namespace, today: str) -> dict:
    for name in ("review_limit", "new_limit"):
        if getattr(args, name) is not None:
            setattr(config, name, getattr(args, name))
    if args.hide and getattr(config, args.hide):
        distant = [wid for wid, word in words.items() if getattr(word, args.hide)
                   and wid in state.words and state.words[wid].status == "learning"
                   and state.words[wid].next_review
                   and state.words[wid].next_review > add_days(today, 7)]
        for index, wid in enumerate(distant):
            schedule = state.words[wid]
            schedule.next_review = min(schedule.next_review, add_days(today, 1 + index % 14))
        setattr(config, args.hide, False)
    if args.show:
        setattr(config, args.show, True)
    return asdict(config)


def main() -> int:
    try:
        args = parse_args()
        workspace = Path(os.environ.get("WORKSPACE") or Path(__file__).absolute().parents[3])
        root = Path(os.environ.get("SKILL_DATA") or workspace / "skills-data/vocab-practice")
        directory = root / args.language
        if not directory.resolve().is_relative_to(root.resolve()):
            raise ValueError("language directory must stay inside SKILL_DATA")
        clock = datetime.now(ZoneInfo(os.environ.get("TZ") or "UTC"))
        today, now = clock.date().isoformat(), clock.timestamp()
        words = load_words(directory / "words.json")
        path = directory / "state.json"
        state = load_state(path, today)
        config_path = directory / "config.json"
        config = load_settings(config_path)
        match args.command:
            case "ask":
                state.daily.remaining = args.count
                result = ask(words, state, config, today, now)
            case "answer":
                question = state.open
                if question and question.id == args.id and question.id not in words:
                    raise ValueError("The open question is missing from words.json; restore its entry")
                # The agent can answer a word before the user has replied, which opens
                # the next one. The user's own reply then arrives for the last word.
                last = state.last_answer
                if (last and last.question.id == args.id and state.history[-1].date == today
                        and not (question and question.id == args.id)):
                    graded = replace_answer(state, args.verdict, args.text, today)
                    message = feedback(words[graded["id"]], graded, today, config.phrases)
                    result = practice_message(words, state, config, message)
                else:
                    if (question and question.id == args.id
                            and 0 <= now - question.opened < MIN_ANSWER_SECONDS):
                        raise ValueError(
                            f"{args.id} was only just asked, so the user cannot have answered it; "
                            "answer refused and nothing saved. If the agent already has a message "
                            "from this turn, it must send that message."
                        )
                    graded = answer(state, args.id, args.verdict, args.text, today)
                    message = feedback(words[graded["id"]], graded, today, config.phrases)
                    result = ask(words, state, config, today, now, exclude=graded["id"])
                    result["message"] = f'{message}\n\n{result["message"]}'
            case "undo":
                record = restore_answer(state, today)
                word = words[record.id].word
                message = config.phrases["undone"].replace("{word}", word)
                result = practice_message(words, state, config, message)
            case "regrade":
                graded = replace_answer(state, args.verdict, None, today)
                message = feedback(words[graded["id"]], graded, today, config.phrases)
                result = practice_message(words, state, config, message)
            case "hint":
                result = hint(words, state)
            case "settings":
                result = settings(words, state, config, args, today)
                save_json(config_path, result)
            case "progress":
                result = progress(words, state, config, today)
            case "history":
                result = [asdict(record) for record in reversed(state.history[-args.limit:])] if args.limit else []
            case "reset":
                if not args.confirm:
                    raise ValueError("Reset requires --confirm")
                state = State(daily=Daily(today))
                result = {"reset": args.language}
        if args.command not in ("progress", "history"):
            save_json(path, asdict(state))
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except (OSError, ValueError, TypeError, KeyError) as error:
        print(json.dumps({"error": str(error)}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    sys.exit(main())
