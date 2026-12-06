import json
from dataclasses import dataclass

from host.store import host_transaction
from intake.questions import list_accepted_questions
from intake.session import close_intake, get_session
from wire import ApiError, Pending, encode


@dataclass(frozen=True)
class Cut:
    session_id: str
    cut_id: str
    request_id: str
    items: list[dict]
    before_publication_ids: list[str]
    result: dict


def install_cuts(db):
    db.execute('''CREATE TABLE IF NOT EXISTS session_cuts (
        session_id TEXT PRIMARY KEY REFERENCES sessions(session_id),
        cut_id TEXT NOT NULL UNIQUE, request_id TEXT NOT NULL,
        items TEXT NOT NULL, before_publications TEXT NOT NULL,
        result TEXT NOT NULL
    )''')
    db.execute('''CREATE TABLE IF NOT EXISTS intake_cut_requests (
        request_id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES sessions(session_id),
        state TEXT NOT NULL CHECK (state IN ('pending', 'fixed'))
    )''')


def get_cut(db, session_id):
    row = db.execute('SELECT * FROM session_cuts WHERE session_id = ?', (session_id,)).fetchone()
    if row is None:
        return None
    return Cut(row['session_id'], row['cut_id'], row['request_id'],
               json.loads(row['items']), json.loads(row['before_publications']),
               json.loads(row['result']))


def _cut_request(db, request_id):
    return db.execute('SELECT * FROM intake_cut_requests WHERE request_id = ?',
                      (request_id,)).fetchone()


def _pending_cut_request(db, session_id):
    return db.execute('SELECT 1 FROM intake_cut_requests WHERE session_id = ? AND state = ?',
                      (session_id, 'pending')).fetchone()


def has_pending_cut(db, session_id):
    return _pending_cut_request(db, session_id) is not None


def _snapshot(session_id, accepted, publications):
    """Map every accepted question to the publication standing at the cut-point."""
    accepted_by_id = {question.question_id: question for question in accepted}
    by_question = {}
    publication_ids = set()
    for item in publications:
        question_id = item['question_id']
        publication_id = item['publication_id']
        if (item['session_id'] != session_id or question_id not in accepted_by_id
                or question_id in by_question or publication_id in publication_ids):
            raise ApiError(502, 'invalid_publication_set')
        by_question[question_id] = publication_id
        publication_ids.add(publication_id)
    items = [{'question_id': question.question_id, 'accepted_seq': question.accepted_seq,
              'publication_id': by_question.get(question.question_id)} for question in accepted]
    before = [row['publication_id'] for row in items if row['publication_id'] is not None]
    return items, before


def request_cut(db, session_id, request_id, publications_for):
    with host_transaction(db):
        session = get_session(db, session_id)
        if not session.intake_cut:
            raise ApiError(409, 'cut_not_enabled')
        cut = get_cut(db, session_id)
        if cut is not None:
            if cut.request_id != request_id:
                raise ApiError(409, 'cut_conflict')
            return cut.result
        old = _cut_request(db, request_id)
        if old is not None:
            if old['session_id'] != session_id or old['state'] != 'pending':
                raise ApiError(409, 'cut_conflict')
        elif _pending_cut_request(db, session_id) is not None:
            # Another request number is already settling this session's one cut.
            raise ApiError(409, 'cut_conflict')
        else:
            db.execute('INSERT INTO intake_cut_requests VALUES (?, ?, ?)',
                       (request_id, session_id, 'pending'))

    try:
        publications = publications_for(session_id)
    except ApiError as exc:
        if exc.status != 503:
            raise
        raise Pending({'status': 'pending'}) from exc

    with host_transaction(db):
        cut = get_cut(db, session_id)
        if cut is not None:
            if cut.request_id != request_id:
                raise ApiError(409, 'cut_conflict')
            return cut.result
        accepted = list_accepted_questions(db, session_id)
        items, before = _snapshot(session_id, accepted, publications)
        cut_id = f'{session_id}/CUT1'
        result = {'status': 'issued', 'session_id': session_id, 'request_id': request_id,
                  'cut_id': cut_id, 'items': items}
        db.execute('INSERT INTO session_cuts VALUES (?, ?, ?, ?, ?, ?)',
                   (session_id, cut_id, request_id, encode(items), encode(before),
                    encode(result)))
        db.execute('UPDATE intake_cut_requests SET state = ? WHERE request_id = ?',
                   ('fixed', request_id))
        close_intake(db, session_id)
        return result


def lookup_cut(db, session_id, request_id):
    with host_transaction(db, write=False):
        get_session(db, session_id)
        cut = get_cut(db, session_id)
        if cut is not None:
            if cut.request_id != request_id:
                raise ApiError(409, 'cut_conflict')
            return cut.result
        old = _cut_request(db, request_id)
        if old is None:
            raise ApiError(404, 'unknown_cut')
        if old['session_id'] != session_id:
            raise ApiError(409, 'cut_conflict')
        raise Pending({'status': 'pending'})


def place_publication(db, session_id, question_id, publication_id):
    """Decide whether a just-committed translation publication precedes the cut."""
    with host_transaction(db):
        session = get_session(db, session_id)
        if not session.intake_cut:
            return {'mode': None, 'cut_id': None}
        cut = get_cut(db, session_id)
        if cut is not None:
            standing = next((row for row in cut.items if row['question_id'] == question_id), None)
            if (standing is not None and standing['publication_id'] == publication_id):
                return {'mode': 'before', 'cut_id': None}
            return {'mode': 'after', 'cut_id': cut.cut_id}
        if has_pending_cut(db, session_id):
            raise Pending({'status': 'pending'})
        return {'mode': 'before', 'cut_id': None}
