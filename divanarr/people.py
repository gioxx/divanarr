from __future__ import annotations

from dataclasses import dataclass

from divanarr.db import Repo
from divanarr.models import SourceAccount

MONITORED_KEY = "watched_by_all.people"
MAX_NAME_LENGTH = 60


@dataclass(frozen=True)
class Person:
    id: int
    name: str
    accounts: tuple[SourceAccount, ...]

    @property
    def household(self) -> bool:
        return any(a.direct for a in self.accounts)


def propose_people(accounts: list[SourceAccount]) -> list[tuple[str, list[str]]]:
    groups: dict[str, list[SourceAccount]] = {}
    for account in accounts:
        groups.setdefault(account.username.casefold(), []).append(account)
    proposals: list[tuple[str, list[str]]] = []
    for key in sorted(groups):
        members = groups[key]
        direct = [a for a in members if a.direct]
        name = (direct or members)[0].username
        proposals.append((name, sorted(a.id for a in members)))
    return proposals


class PeopleService:
    def __init__(self, repo: Repo) -> None:
        self._repo = repo

    def sync_new_accounts(self) -> None:
        with self._repo.transaction():
            self._sync_new_accounts()

    def _sync_new_accounts(self) -> None:
        assigned = self._repo.person_accounts()
        person_by_name: dict[str, int] = {}
        for person_id, name in self._repo.list_people():
            person_by_name.setdefault(name.casefold(), person_id)
        for account in self._repo.list_accounts():
            if account.id in assigned:
                continue
            key = account.username.casefold()
            person_id = person_by_name.get(key)
            if person_id is None:
                person_id = self._repo.create_person(account.username)
                person_by_name[key] = person_id
            self._repo.assign_account(account.id, person_id)
            assigned[account.id] = person_id

    def rename(self, person_id: int, name: str) -> None:
        cleaned = name.strip()
        if not cleaned or len(cleaned) > MAX_NAME_LENGTH:
            raise ValueError(f"name must be 1 to {MAX_NAME_LENGTH} characters")
        if not self._repo.rename_person(person_id, cleaned):
            raise ValueError(f"unknown person: {person_id}")

    def move_account(self, account_id: str, person_id: int | None) -> None:
        with self._repo.transaction():
            self._move_account(account_id, person_id)

    def _move_account(self, account_id: str, person_id: int | None) -> None:
        accounts = {a.id: a for a in self._repo.list_accounts()}
        if account_id not in accounts:
            raise ValueError(f"unknown account: {account_id}")
        if person_id is None:
            person_id = self._repo.create_person(accounts[account_id].username)
        elif person_id not in {pid for pid, _ in self._repo.list_people()}:
            raise ValueError(f"unknown person: {person_id}")
        self._repo.assign_account(account_id, person_id)
        self._delete_empty_people()

    def monitored(self) -> list[int]:
        existing = {pid for pid, _ in self._repo.list_people()}
        stored = self._repo.kv_get(MONITORED_KEY, [])
        selected = [pid for pid in stored if pid in existing]
        if selected:
            return selected
        return [p.id for p in self.list() if p.household]

    def set_monitored(self, ids: list[int]) -> None:
        with self._repo.transaction():
            existing = {pid for pid, _ in self._repo.list_people()}
            kept = list(dict.fromkeys(pid for pid in ids if pid in existing))
            self._repo.kv_set(MONITORED_KEY, kept)

    def _delete_empty_people(self) -> None:
        used = set(self._repo.person_accounts().values())
        for person_id, _ in self._repo.list_people():
            if person_id not in used:
                self._repo.delete_person(person_id)

    def list(self) -> list[Person]:
        owner = self._repo.person_accounts()
        accounts_by_person: dict[int, list[SourceAccount]] = {}
        for account in self._repo.list_accounts():
            person_id = owner.get(account.id)
            if person_id is not None:
                accounts_by_person.setdefault(person_id, []).append(account)
        people = [
            Person(
                id=person_id,
                name=name,
                accounts=tuple(sorted(accounts_by_person.get(person_id, []), key=lambda a: a.id)),
            )
            for person_id, name in self._repo.list_people()
        ]
        return sorted(people, key=lambda p: (not p.household, p.name.casefold()))
