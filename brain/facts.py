"""Ядро знаний: темы и факты с жизненным циклом.

Факт — одно утверждение по одной теме. Он никогда не удаляется, только меняет статус:
active → replaced (заменён более новым), done (выполнен), cancelled (отменён), wrong (ошибка).
Спека: docs/superpowers/specs/2026-11-28-knowledge-core-design.md.
"""
from __future__ import annotations

import re
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Iterable, List, Optional

from .search import query_terms
from .vault_edits import new_id
from .timeutil import now_iso

TYPES = ("state", "decision", "task", "agreement", "priority", "idea")
KINDS = ("project", "person", "area", "self")
STATUSES = ("active", "replaced", "done", "cancelled", "wrong", "dropped")
DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


REPO = re.compile(r"^[\w.-]+/([\w.-]+)$")


def normalize(name) -> str:
    """Ключ синонима: без регистра, пробелов, дефисов и кавычек, у репозитория owner/name — только name.
    Так «Simple Claw» и «SimpleClaw», «club-landing» и «vladilenm/club_landing» — одна тема."""
    text = str(name or "").strip().lower().replace("ё", "е")
    repo = REPO.match(text)
    if repo:
        text = repo.group(1)
    return re.sub(r"[\W_]+", "", text)


def add_alias(conn: sqlite3.Connection, topic_id: int, alias: str) -> None:
    key = normalize(alias)
    if key:
        conn.execute("INSERT OR IGNORE INTO topic_aliases (alias, topic_id) VALUES (?, ?)", (key, topic_id))


def find_topic(conn: sqlite3.Connection, name: str) -> Optional[sqlite3.Row]:
    return conn.execute(
        "SELECT t.* FROM topic_aliases a JOIN topics t ON t.id = a.topic_id WHERE a.alias = ?",
        (normalize(name),)).fetchone()


def similar_topics(conn: sqlite3.Connection, name: str, limit: int = 10) -> List[sqlite3.Row]:
    key = normalize(name)
    if not key:
        return []
    return conn.execute(
        """SELECT DISTINCT t.* FROM topic_aliases a JOIN topics t ON t.id = a.topic_id
           WHERE a.alias LIKE ? ORDER BY t.name LIMIT ?""", (f"%{key}%", limit)).fetchall()


def get_or_create_topic(conn: sqlite3.Connection, name: str, kind: str = "area",
                        now: Optional[str] = None, parent: Optional[str] = None) -> sqlite3.Row:
    """Тема по имени или синониму; не нашлась — создаётся. Тема «я» (self) на базу одна:
    новое имя для неё становится синонимом. parent — тема, частью которой новая является
    (лендинг — часть клуба); нет такой — заводится проектом. У существующей темы родитель не меняется."""
    kind = kind if kind in KINDS else "area"
    if kind == "self":
        row = conn.execute("SELECT * FROM topics WHERE kind = 'self' ORDER BY id LIMIT 1").fetchone()
        if row:
            add_alias(conn, row["id"], name)
            return row
    row = find_topic(conn, name)
    if row:
        return row
    title = " ".join(str(name or "").split()) or "Без темы"
    parent_id = None
    if parent and kind != "self" and normalize(parent) not in (normalize(title), "", *TYPES, *KINDS):
        parent_id = get_or_create_topic(conn, parent, "project", now)["id"]
    cur = conn.execute("INSERT INTO topics (id, name, kind, created_at, parent_id) VALUES (?, ?, ?, ?, ?)",
                       (new_id(conn), title, kind, now or now_iso(), parent_id))
    add_alias(conn, cur.lastrowid, title)
    return conn.execute("SELECT * FROM topics WHERE id = ?", (cur.lastrowid,)).fetchone()


def get_topic(conn: sqlite3.Connection, topic_id: int) -> Optional[sqlite3.Row]:
    return conn.execute("SELECT * FROM topics WHERE id = ?", (topic_id,)).fetchone()


def root_of(conn: sqlite3.Connection, topic_id: int) -> int:
    """Верхняя тема дерева: у «Black Friday 2026» → «Клуб»."""
    seen = set()
    row = get_topic(conn, topic_id)
    while row is not None and row["parent_id"] and row["id"] not in seen:
        seen.add(row["id"])
        parent = get_topic(conn, row["parent_id"])
        if parent is None:
            break
        row = parent
    return row["id"] if row is not None else topic_id


def subtree_ids(conn: sqlite3.Connection, topic_id: int) -> List[int]:
    """Тема и все её части на любую глубину."""
    out: List[int] = []
    queue = [topic_id]
    while queue:
        tid = queue.pop(0)
        if tid in out:
            continue
        out.append(tid)
        queue += [r[0] for r in conn.execute("SELECT id FROM topics WHERE parent_id = ? ORDER BY name", (tid,))]
    return out


def family_ids(conn: sqlite3.Connection, topic_id: int) -> List[int]:
    """Всё дерево, в которое входит тема: факт о лендинге может закрыть задачу акции того же клуба."""
    return subtree_ids(conn, root_of(conn, topic_id))


def set_parent(conn: sqlite3.Connection, name: str, parent: Optional[str]) -> str:
    """Сделать тему частью другой; parent пустой или «-» — снова самостоятельная тема."""
    topic = find_topic(conn, name)
    if topic is None:
        raise ValueError(f"тема не найдена: {name}")
    if not parent or parent.strip() == "-":
        conn.execute("UPDATE topics SET parent_id = NULL WHERE id = ?", (topic["id"],))
        conn.commit()
        return f"«{topic['name']}» теперь самостоятельная тема"
    dst = find_topic(conn, parent)
    if dst is None:
        raise ValueError(f"тема не найдена: {parent}")
    if dst["id"] in subtree_ids(conn, topic["id"]):
        raise ValueError(f"«{dst['name']}» — это сама «{topic['name']}» или её часть")
    conn.execute("UPDATE topics SET parent_id = ? WHERE id = ?", (dst["id"], topic["id"]))
    conn.commit()
    return f"«{topic['name']}» теперь часть «{dst['name']}»"


def set_kind(conn: sqlite3.Connection, name: str, kind: str) -> str:
    """Сменить вид темы. Тема «я» на базу одна: вторую не завести, их можно слить."""
    topic = find_topic(conn, name)
    if topic is None:
        raise ValueError(f"тема не найдена: {name}")
    if kind not in KINDS:
        raise ValueError("вид: одно из " + ", ".join(KINDS))
    if kind == "self":
        me = conn.execute("SELECT * FROM topics WHERE kind = 'self' AND id != ?", (topic["id"],)).fetchone()
        if me is not None:
            raise ValueError(f"тема «я» уже есть — «{me['name']}»; слей их: brain topics merge \"{topic['name']}\" "
                             f"\"{me['name']}\"")
    # «Я» ни в чью тему не входит.
    conn.execute("UPDATE topics SET kind = ?, parent_id = CASE WHEN ? = 'self' THEN NULL ELSE parent_id END "
                 "WHERE id = ?", (kind, kind, topic["id"]))
    conn.commit()
    return f"«{topic['name']}» теперь {kind}"


def ensure_owner(conn: sqlite3.Connection, owner: str) -> Optional[sqlite3.Row]:
    """Владелец базы — это тема «я»: его имя становится её синонимом, и факты о нём не уходят в тему
    «человек». Если тема с его именем уже заведена как человек, она становится темой «я»."""
    owner = " ".join(str(owner or "").split())
    if not normalize(owner):
        return None
    me = conn.execute("SELECT * FROM topics WHERE kind = 'self' ORDER BY id LIMIT 1").fetchone()
    named = find_topic(conn, owner)
    if me is None and named is not None:
        conn.execute("UPDATE topics SET kind = 'self', parent_id = NULL WHERE id = ?", (named["id"],))
        me = get_topic(conn, named["id"])
    elif me is None:
        me = get_or_create_topic(conn, owner, "self")
    elif named is None:
        add_alias(conn, me["id"], owner)
    add_alias(conn, me["id"], "я")
    return me


def move_fact(conn: sqlite3.Connection, fact_id, topic: str, kind: Optional[str] = None) -> str:
    """Перенести факт в другую тему, если модель положила его не туда. Нет темы — заводится."""
    try:
        row = get_fact(conn, int(fact_id))
    except (TypeError, ValueError):
        row = None
    if row is None:
        raise ValueError(f"№{fact_id} нет")
    if not normalize(topic):
        raise ValueError("нужна тема, куда перенести")
    old = get_topic(conn, row["topic_id"])
    dst = get_or_create_topic(conn, topic, kind or "area")
    conn.execute("UPDATE facts SET topic_id = ?, updated_at = ? WHERE id = ?", (dst["id"], now_iso(), row["id"]))
    reindex_fact(conn, row["id"])
    conn.commit()
    return f"№{row['id']} ({row['text']}) перенесён из «{old['name'] if old else '?'}» в «{dst['name']}»"


def rename_topic(conn: sqlite3.Connection, name: str, new_name: str) -> str:
    """Новое имя темы; старое остаётся синонимом."""
    topic = find_topic(conn, name)
    title = " ".join(str(new_name or "").split())
    if topic is None:
        raise ValueError(f"тема не найдена: {name}")
    if not normalize(title):
        raise ValueError("нужно новое имя")
    other = find_topic(conn, title)
    if other is not None and other["id"] != topic["id"]:
        raise ValueError(f"имя «{title}» уже у темы «{other['name']}» — их можно слить: brain topics merge")
    conn.execute("UPDATE topics SET name = ? WHERE id = ?", (title, topic["id"]))
    add_alias(conn, topic["id"], title)
    for (fact_id,) in conn.execute("SELECT id FROM facts WHERE topic_id = ?", (topic["id"],)).fetchall():
        reindex_fact(conn, fact_id)
    conn.commit()
    return f"«{topic['name']}» переименована в «{title}», старое имя осталось синонимом"


def list_topics(conn: sqlite3.Connection) -> List[dict]:
    """Темы деревом: верхние по имени, под каждой — её части; depth — глубина вложенности."""
    rows = [dict(r) for r in conn.execute(
        """SELECT t.id, t.name, t.kind, t.parent_id,
                  (SELECT COUNT(*) FROM facts f WHERE f.topic_id = t.id AND f.status = 'active') AS active,
                  (SELECT GROUP_CONCAT(alias, ', ') FROM topic_aliases a WHERE a.topic_id = t.id) AS aliases
           FROM topics t ORDER BY t.name""").fetchall()]
    ids = {r["id"] for r in rows}
    children: dict = {}
    for r in rows:
        children.setdefault(r["parent_id"] if r["parent_id"] in ids else None, []).append(r)
    out: List[dict] = []
    placed = set()

    def walk(parent, depth):
        for r in children.get(parent, []):
            if r["id"] not in placed:
                placed.add(r["id"])
                out.append(dict(r, depth=depth))
                walk(r["id"], depth + 1)

    walk(None, 0)
    out += [dict(r, depth=0) for r in rows if r["id"] not in placed]  # кольцо родителей не теряет темы
    return out


def topics_prompt(conn: sqlite3.Connection, owner: str = "") -> str:
    """Список тем для промпта извлечения деревом: модель берёт имя из него или называет новую тему.
    owner — чья это база: факты о нём самом идут в тему «я», а не в тему-человека."""
    lines = [f"{'  ' * t['depth']}- {t['name']} ({t['kind']}; синонимы: {t['aliases']})" for t in list_topics(conn)]
    head = ""
    owner = " ".join(str(owner or "").split())
    if owner:
        head = (f"Владелец базы — {owner}. Всё о нём самом (кто он, его позиции, привычки, личные решения) — "
                f"тема self «я», а не person. Другие люди с похожими именами — это другие люди.\n")
    if not lines:
        return head + "Известных тем пока нет."
    return head + "Известные темы (с отступом — части темы выше):\n" + "\n".join(lines)


def get_fact(conn: sqlite3.Connection, fact_id: int) -> Optional[sqlite3.Row]:
    return conn.execute("SELECT * FROM facts WHERE id = ?", (fact_id,)).fetchone()


def current(conn: sqlite3.Connection, fact_id: int) -> Optional[sqlite3.Row]:
    """Факт по номеру; если его заменили — тот, что действует сейчас."""
    row, seen = get_fact(conn, fact_id), set()
    while row is not None and row["status"] == "replaced" and row["replaced_by"] and row["id"] not in seen:
        seen.add(row["id"])
        row = get_fact(conn, row["replaced_by"])
    return row


def reindex_fact(conn: sqlite3.Connection, fact_id: int) -> None:
    """В поиск попадают только актуальные факты."""
    conn.execute("DELETE FROM facts_fts WHERE rowid = ?", (fact_id,))
    row = conn.execute(
        "SELECT f.text, f.status, t.name FROM facts f JOIN topics t ON t.id = f.topic_id WHERE f.id = ?",
        (fact_id,)).fetchone()
    if row and row["status"] == "active":
        conn.execute("INSERT INTO facts_fts (rowid, text, topic) VALUES (?, ?, ?)",
                     (fact_id, row["text"], row["name"]))


def add_source(conn: sqlite3.Connection, fact_id: int, record_id: int, mentioned_at: str) -> None:
    conn.execute("INSERT OR IGNORE INTO fact_sources (fact_id, record_id) VALUES (?, ?)", (fact_id, record_id))
    conn.execute("UPDATE facts SET last_mentioned_at = MAX(last_mentioned_at, ?) WHERE id = ?",
                 (mentioned_at, fact_id))


def add_fact(conn: sqlite3.Connection, topic_id: int, type_: str, text: str, valid_from: str, author: str,
             status: str = "active", replaced_by: Optional[int] = None, client: Optional[str] = None,
             due: Optional[str] = None, record_id: Optional[int] = None, now: Optional[str] = None) -> int:
    now = now or now_iso()
    cur = conn.execute(
        """INSERT INTO facts (id, topic_id, type, text, status, replaced_by, valid_from, last_mentioned_at,
               due, author, client, created_at, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (new_id(conn), topic_id, type_, text, status, replaced_by, valid_from, valid_from, due, author, client, now, now))
    fact_id = cur.lastrowid
    if record_id is not None:
        add_source(conn, fact_id, record_id, valid_from)
    reindex_fact(conn, fact_id)
    return fact_id


def change_status(conn: sqlite3.Connection, fact_id: int, status: str, replaced_by: Optional[int] = None,
                  closed_at: Optional[str] = None, now: Optional[str] = None) -> None:
    now = now or now_iso()
    conn.execute(
        """UPDATE facts SET status = ?, replaced_by = COALESCE(?, replaced_by), closed_at = ?, updated_at = ?
           WHERE id = ?""",
        (status, replaced_by, closed_at or now, now, fact_id))
    reindex_fact(conn, fact_id)


def set_conflict(conn: sqlite3.Connection, fact_id: int, note: str, now: Optional[str] = None) -> None:
    conn.execute("UPDATE facts SET conflict_note = ?, updated_at = ? WHERE id = ?", (note, now or now_iso(), fact_id))


def merge_topics(conn: sqlite3.Connection, source: str, target: str) -> str:
    """Факты темы source переезжают в target, её имя и синонимы становятся синонимами target."""
    src, dst = find_topic(conn, source), find_topic(conn, target)
    if src is None or dst is None:
        raise ValueError(f"тема не найдена: {source if src is None else target}")
    if src["id"] == dst["id"]:
        raise ValueError("это одна и та же тема")
    moved = conn.execute("UPDATE facts SET topic_id = ? WHERE topic_id = ?", (dst["id"], src["id"])).rowcount
    conn.execute("UPDATE topic_aliases SET topic_id = ? WHERE topic_id = ?", (dst["id"], src["id"]))
    # Части source становятся частями target; если target сам был частью source — встаёт на её место.
    if dst["parent_id"] == src["id"]:
        conn.execute("UPDATE topics SET parent_id = ? WHERE id = ?", (src["parent_id"], dst["id"]))
    conn.execute("UPDATE topics SET parent_id = ? WHERE parent_id = ? AND id != ?", (dst["id"], src["id"], dst["id"]))
    # Ручные привязки папок к source переходят к target: иначе ссылались бы на удалённую тему.
    conn.execute("UPDATE topic_folders SET topic_id = ? WHERE topic_id = ?", (dst["id"], src["id"]))
    conn.execute("DELETE FROM topics WHERE id = ?", (src["id"],))
    for (fact_id,) in conn.execute("SELECT id FROM facts WHERE topic_id = ?", (dst["id"],)).fetchall():
        reindex_fact(conn, fact_id)
    conn.commit()
    return f"«{src['name']}» влита в «{dst['name']}»: фактов перенесено {moved}, имя стало синонимом"


def clean_candidates(raw) -> List[dict]:
    """Кандидаты из ответа модели. Без текста, без темы или с неизвестным типом — отбрасываются.
    Решение или приоритет другого человека — не решение пользователя: такой кандидат становится состоянием."""
    out = []
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            continue
        text = " ".join(str(item.get("text") or "").split())
        topic = " ".join(str(item.get("topic") or "").split())
        type_ = str(item.get("type") or "").strip()
        # Модель иногда пишет в тему название типа или вида («state», «project») — это не тема.
        if not text or not topic or type_ not in TYPES or normalize(topic) in TYPES + KINDS:
            continue
        said_by = "other" if str(item.get("said_by") or "").strip() == "other" else "me"
        if said_by == "other" and type_ in ("decision", "priority"):
            type_ = "state"
        kind = str(item.get("topic_kind") or "").strip()
        due = str(item.get("due") or "").strip()
        parent = " ".join(str(item.get("parent") or "").split())
        if normalize(parent) in (normalize(topic), "", *TYPES, *KINDS):
            parent = ""
        out.append({"text": text[:500], "topic": topic[:120], "topic_kind": kind if kind in KINDS else "area",
                    "type": type_, "said_by": said_by, "due": due if DATE.match(due) else None,
                    "parent": parent[:120] or None})
    return out


def queue_candidates(conn: sqlite3.Connection, record_id: int, valid_from: str, items: Iterable[dict]) -> int:
    """Кандидаты записи в очередь сведения. Несведённые кандидаты прошлой версии записи заменяются:
    модель пересказала запись заново целиком."""
    conn.execute("DELETE FROM fact_candidates WHERE record_id = ? AND status = 'pending'", (record_id,))
    count = 0
    for c in items:
        conn.execute(
            """INSERT INTO fact_candidates (id, record_id, topic, topic_kind, type, text, said_by, due, valid_from,
                   topic_parent)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (new_id(conn), record_id, c["topic"], c["topic_kind"], c["type"], c["text"], c["said_by"], c["due"], valid_from,
             c.get("parent")))
        count += 1
    return count


def mark_for_extraction(conn: sqlite3.Connection, days: Optional[int] = None, ids: Optional[List[int]] = None,
                        now: Optional[datetime] = None) -> int:
    """Отправить уже пересказанные записи на пересказ заново, чтобы извлечь из них факты:
    извлечение идёт в том же вызове модели, что карточка."""
    if ids:
        marks = ", ".join("?" * len(ids))
        cur = conn.execute(f"UPDATE records SET summarized_hash = NULL WHERE id IN ({marks})", [int(i) for i in ids])
    else:
        since = ((now or datetime.now(timezone.utc)) - timedelta(days=int(days or 0))).strftime("%Y-%m-%dT%H:%M:%SZ")
        cur = conn.execute("UPDATE records SET summarized_hash = NULL WHERE updated_at > ? AND summarized_at IS NOT NULL",
                           (since,))
    conn.commit()
    return cur.rowcount


def search_facts(conn: sqlite3.Connection, query: str, limit: int = 5) -> List[sqlite3.Row]:
    """Актуальные факты под запрос — то же усечение слов, что у поиска по записям."""
    terms = query_terms(query)
    if not terms:
        return []
    match = " OR ".join('"' + t.replace('"', '""') + '"' for t in terms)
    return conn.execute(
        """SELECT f.*, t.name AS topic_name FROM facts_fts JOIN facts f ON f.id = facts_fts.rowid
           JOIN topics t ON t.id = f.topic_id
           WHERE facts_fts MATCH ? AND f.status = 'active'
           ORDER BY bm25(facts_fts), f.valid_from DESC LIMIT ?""", (match, limit)).fetchall()


STATUS_DONE_WORDS = {"done": "выполнено", "cancelled": "отменено", "wrong": "помечено как ошибка",
                     "dropped": "убрано как шум"}


def remember(conn: sqlite3.Connection, text, topic: str, type_: str, topic_kind: Optional[str] = None,
             due: Optional[str] = None, replaces: Iterable[int] = (), closes: Iterable[int] = (),
             client: Optional[str] = None, now: Optional[str] = None, parent: Optional[str] = None) -> str:
    """Факт со слов человека. Главнее вывода модели: фоновое сведение его не меняет.
    Заменяемые и закрываемые номера выбирает ИИ, с которым человек говорит. Всё проверяется до записи.
    Заменить и закрыть можно только факты того же дерева тем: запись о клубе не закрывает задачу Simple Claw."""
    text = " ".join(str(text or "").split())
    if len(text.split()) < 2:
        raise ValueError("text: нужен факт целой фразой, хотя бы два слова: «Цена подписки — 990 ₽ в месяц»")
    if not " ".join(str(topic or "").split()):
        raise ValueError("topic: нужна тема — проект, человек, область или «я»")
    if type_ not in TYPES:
        raise ValueError("type: одно из " + ", ".join(TYPES))
    due = str(due or "").strip() or None
    if due and not DATE.match(due):
        raise ValueError("due: дата в виде ГГГГ-ММ-ДД")
    replaces, closes = [int(x) for x in replaces or []], [int(x) for x in closes or []]
    targets = {}
    for fact_id in replaces + closes:
        row = get_fact(conn, fact_id)
        if row is None or row["status"] != "active":
            raise ValueError(f"№{fact_id} нет или он уже не актуален — открой topic и возьми номер оттуда")
        targets[fact_id] = row
    known = find_topic(conn, topic)
    base = known if known is not None else (find_topic(conn, parent) if parent else None)
    family = set(family_ids(conn, base["id"])) if base is not None else set()
    for fact_id, row in targets.items():
        if row["topic_id"] not in family:
            owner = get_topic(conn, row["topic_id"])
            raise ValueError(f"№{fact_id} из темы «{owner['name'] if owner else '?'}», а запись идёт в «{topic}». "
                             f"Запиши факт в ту тему или закрой №{fact_id} через set_status")
    now = now or now_iso()
    t = get_or_create_topic(conn, topic, topic_kind or "area", now, parent=parent)
    new_id = add_fact(conn, t["id"], type_, text, now, "human", client=client, due=due, now=now)
    notes = [f"Записал №{new_id} в тему «{t['name']}»."]
    for fact_id in replaces:
        old = targets[fact_id]
        change_status(conn, fact_id, "replaced", replaced_by=new_id, closed_at=now, now=now)
        notes.append(f"Заменил №{fact_id} ({old['text']}, от {old['valid_from'][:10]}).")
    for fact_id in closes:
        change_status(conn, fact_id, "done", closed_at=now, now=now)
        notes.append(f"Закрыл №{fact_id} ({targets[fact_id]['text']}).")
    conn.commit()
    return " ".join(notes)


def set_status(conn: sqlite3.Connection, fact_id, status: str, now: Optional[str] = None) -> str:
    if status not in STATUS_DONE_WORDS:
        raise ValueError("status: одно из " + ", ".join(STATUS_DONE_WORDS))
    try:
        row = get_fact(conn, int(fact_id))
    except (TypeError, ValueError):
        row = None
    if row is None:
        raise ValueError(f"№{fact_id} нет")
    change_status(conn, row["id"], status, now=now)
    # Шум (хеш коммита, id формы, тестовая задача) не нужен и в истории темы, но из базы не удаляется.
    tail = "Не показывается ни в обзоре, ни в истории." if status == "dropped" else "Факт остаётся в истории."
    notes = [f"№{row['id']} ({row['text']}) — {STATUS_DONE_WORDS[status]}. {tail}"]
    if status == "wrong":
        # Ошибочный факт не мог ничего заменить: то, что он вытеснил, снова актуально.
        for old in conn.execute("SELECT * FROM facts WHERE replaced_by = ? AND status = 'replaced'",
                                (row["id"],)).fetchall():
            conn.execute("""UPDATE facts SET status = 'active', replaced_by = NULL, closed_at = NULL, updated_at = ?
                            WHERE id = ?""", (now or now_iso(), old["id"]))
            reindex_fact(conn, old["id"])
            notes.append(f"Снова актуален №{old['id']} ({old['text']}).")
    conn.commit()
    return " ".join(notes)


REOPENABLE = ("done", "cancelled", "dropped")


def reopen(conn: sqlite3.Connection, fact_id, now: Optional[str] = None) -> str:
    """Вернуть закрытый факт в актуальные: отмена случайного «Готово» в панели.
    «Ошибку» так не вернуть: set_status уже оживил то, что она заменяла."""
    try:
        row = get_fact(conn, int(fact_id))
    except (TypeError, ValueError):
        row = None
    if row is None:
        raise ValueError(f"№{fact_id} нет")
    if row["status"] not in REOPENABLE:
        raise ValueError(f"№{row['id']} нельзя открыть заново: статус {row['status']}")
    conn.execute("UPDATE facts SET status = 'active', closed_at = NULL, updated_at = ? WHERE id = ?",
                 (now or now_iso(), row["id"]))
    reindex_fact(conn, row["id"])
    conn.commit()
    return f"№{row['id']} ({row['text']}) — снова актуален."
