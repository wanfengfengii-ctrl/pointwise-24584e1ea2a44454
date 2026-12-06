import json
from dataclasses import asdict, dataclass

from translation.clarifications import get_clarification
from translation.inbox import get_received_answer, list_received_answers
from translation.rendering import BilingualEntry, SourceReference, render_clarified, render_direct
from translation.store import translation_transaction
from wire import ApiError, Pending, encode, same_request


@dataclass(frozen=True)
class Publication:
    session_id: str
    question_id: str
    publish_seq: int
    publication_id: str
    entry: BilingualEntry
    receipt_id: str
    cut_id: str | None = None


def install_publications(db):
    db.execute('''CREATE TABLE IF NOT EXISTS publications (
        session_id TEXT NOT NULL, question_id TEXT PRIMARY KEY,
        publish_seq INTEGER NOT NULL, publication_id TEXT NOT NULL UNIQUE,
        entry TEXT NOT NULL, receipt_id TEXT NOT NULL, request_id TEXT NOT NULL UNIQUE,
        answer_id TEXT NOT NULL REFERENCES received_answers(answer_id),
        UNIQUE (session_id, publish_seq)
    )''')
    columns = {row[1] for row in db.execute('PRAGMA table_info(publications)')}
    if 'cut_id' not in columns:
        db.execute('ALTER TABLE publications ADD COLUMN cut_id TEXT')
    columns = {row[1] for row in db.execute('PRAGMA table_info(received_answers)')}
    if 'intake_cut' not in columns:
        db.execute('ALTER TABLE received_answers ADD COLUMN intake_cut '
                   'INTEGER NOT NULL DEFAULT 0 CHECK (intake_cut IN (0, 1))')


def publication_dict(publication):
    value = asdict(publication)
    if value['cut_id'] is None:
        del value['cut_id']
    return value


def _publication(row):
    entry = json.loads(row['entry'])
    entry['sources'] = [SourceReference(**source) for source in entry['sources']]
    return Publication(row['session_id'], row['question_id'], row['publish_seq'],
                       row['publication_id'], BilingualEntry(**entry), row['receipt_id'],
                       row['cut_id'])


def find_publication(db, session_id, question_id):
    row = db.execute('SELECT * FROM publications WHERE session_id = ? AND question_id = ?',
                     (session_id, question_id)).fetchone()
    return _publication(row) if row is not None else None


def list_publications(db, session_id):
    rows = db.execute('SELECT * FROM publications WHERE session_id = ? ORDER BY publish_seq', (session_id,))
    return [_publication(row) for row in rows]


def _render_selected(db, session_id, question_id, answer_id, translated):
    selected = get_received_answer(db, answer_id)
    if selected is not None and (selected.session_id, selected.question_id) != (session_id, question_id):
        raise ApiError(409, 'wrong_source')
    answers = list_received_answers(db, session_id, question_id)
    if not answers:
        raise ApiError(404, 'unknown_answer')
    original = answers[0]
    clarification = get_clarification(db, session_id, question_id)
    if clarification is None:
        if selected != original:
            raise ApiError(409, 'wrong_source')
        return render_direct(original, translated)
    if len(answers) == 1:
        raise ApiError(409, 'awaiting_reply')
    reply = answers[1]
    if (selected != reply or reply.clarification_id != clarification.clarification_id
            or original.answer_id != clarification.original_answer_id):
        raise ApiError(409, 'wrong_source')
    return render_clarified(original, reply, translated)


def publish_answer(db, session_id, question_id, answer_id, request_id, translated,
                   placement_for=None):
    with translation_transaction(db):
        old = db.execute('SELECT * FROM publications WHERE request_id = ?', (request_id,)).fetchone()
        if old is not None:
            publication = _publication(old)
            same_request((old['session_id'], old['question_id'], old['answer_id'], publication.entry.translation),
                         (session_id, question_id, answer_id, translated))
            return publication
        if find_publication(db, session_id, question_id) is not None:
            raise ApiError(409, 'already_published')
        entry = _render_selected(db, session_id, question_id, answer_id, translated)
        seq = db.execute('SELECT COALESCE(MAX(publish_seq), 0) + 1 FROM publications WHERE session_id = ?',
                        (session_id,)).fetchone()[0]
        publication_id = f'{session_id}/P{seq}'
        cut_id = None
        original = get_received_answer(db, answer_id)
        if original is not None and original.intake_cut:
            placement = placement_for(session_id, question_id, publication_id) if placement_for else {}
            if placement.get('status') == 'pending':
                raise Pending({'status': 'pending'})
            if placement.get('mode') == 'after':
                cut_id = placement['cut_id']
        publication = Publication(session_id, question_id, seq, publication_id,
                                  entry, 'publish:' + request_id, cut_id)
        db.execute('INSERT INTO publications VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
                   (session_id, question_id, seq, publication.publication_id,
                    encode(publication_dict(publication)['entry']), publication.receipt_id,
                    request_id, answer_id, publication.cut_id))
        return publication


def list_ready_publications(db, session_id):
    rows = db.execute('''SELECT a.question_id, a.answer_id, a.turn FROM received_answers a
        LEFT JOIN translation_clarifications c ON c.question_id = a.question_id
        LEFT JOIN publications p ON p.question_id = a.question_id
        WHERE a.session_id = ? AND p.question_id IS NULL
          AND ((a.turn = 1 AND c.clarification_id IS NULL)
               OR (a.turn = 2 AND a.clarification_id = c.clarification_id))
        ORDER BY a.question_id''', (session_id,))
    return [dict(row) for row in rows]
