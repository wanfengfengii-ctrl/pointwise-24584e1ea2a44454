"""Public HTTP scenarios for intake-cut handover and the ordinary reference flow."""
import http.client
import json
import sys
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from urllib.parse import urlsplit

from tests.support import ServiceTest


class CutFixture(ServiceTest):
    def call(self, side, path, **data):
        url = self.desks.host_url if side == 'host' else self.desks.translation_url
        address = urlsplit(url)
        connection = http.client.HTTPConnection(address.hostname, address.port, timeout=15)
        try:
            body = json.dumps(data, ensure_ascii=False).encode('utf-8')
            connection.request('POST', path, body=body,
                               headers={'Content-Type': 'application/json', 'Connection': 'close'})
            response = connection.getresponse()
            return response.status, json.loads(response.read().decode('utf-8'))
        finally:
            connection.close()

    def open_cut(self, name):
        status, result = self.call('host', '/open', request_id=name, title='西厅讲座',
                                   source_language='zh', target_language='en', intake_cut=True)
        self.assertEqual(status, 200)
        return result['session']['session_id']

    def prepare_pair(self, session):
        q1 = self.ask(session, session + ':q1', '签到在哪')['question']
        q2 = self.ask(session, session + ':q2', '资料何时发')['question']
        a1 = self.answer(q1, session + ':a1', '西厅入口')['answer']
        a2 = self.answer(q2, session + ':a2', '四点发')['answer']
        p1 = self.publish(a1, session + ':p1', 'West hall entrance')
        return q1, q2, a1, a2, p1

    def publish_args(self, answer, request_id, translation):
        return {key: answer[key] for key in ('session_id', 'question_id', 'answer_id')} | {
            'request_id': request_id, 'translation': translation}

    def complete(self, side, path, **data):
        # Bound the scenario's waiting time. The business assertions concern the
        # completed result and the handling of a genuine HTTP 202.
        for _ in range(60):
            status, result = self.call(side, path, **data)
            if status != 202:
                self.assertEqual(status, 200, result)
                return result
            time.sleep(0.1)
        self.fail(f'{path} remained pending with both desks reachable')

    def cut_args(self, session):
        return {'session_id': session, 'request_id': session + ':handover'}

    def finish_cut(self, args):
        result = self.complete('host', '/intake-cut', **args)
        self.assertEqual(result['status'], 'issued')
        self.assertEqual(result['session_id'], args['session_id'])
        self.assertEqual(result['request_id'], args['request_id'])
        self.assertIsInstance(result['cut_id'], str)
        self.assertTrue(result['cut_id'].strip())
        return result

    def rows(self, cut):
        return [(row['question_id'], row['accepted_seq'], row['publication_id'])
                for row in cut['items']]

    def assert_formal_entries(self, booklet, *publications):
        keys = ('publication_id', 'question_id', 'publish_seq', 'receipt_id', 'entry')
        project = lambda items: [{key: item[key] for key in keys} for item in items]
        self.assertEqual(project(booklet['entries']), project(publications))

    def assert_publication_side(self, cut, publication):
        row = next(row for row in cut['items'] if row['question_id'] == publication['question_id'])
        if row['publication_id'] is None:
            self.assertEqual(publication.get('cut_id'), cut['cut_id'])
        else:
            self.assertEqual(row['publication_id'], publication['publication_id'])
            self.assertIsNone(publication.get('cut_id'))


class V1Probe(CutFixture):
    def test_ordinary_close_and_later_publication(self):
        session = self.open('ordinary-reference')['session']['session_id']
        q1, q2, a1, a2, p1 = self.prepare_pair(session)
        before = self.h('/feed', session_id=session, reader_id='observer')['entries']
        self.assertEqual(before, [p1])
        pending = self.h('/close', session_id=session, request_id='reference-close')
        self.assertEqual(pending, {'status': 'pending', 'booklet': None})
        p2 = self.publish(a2, session + ':p2', 'At four')
        self.assertNotIn('cut_id', p2)
        final = self.h('/close', session_id=session, request_id='reference-close')
        self.assertEqual(final['status'], 'issued')
        self.assertEqual(final['booklet']['entries'], [p1, p2])
        self.assertEqual(self.publish(a1, session + ':p1', 'West hall entrance'), p1)
        print(json.dumps({'before_close': [p1['publication_id']], 'first_close': pending,
                          'later_publication': p2, 'final_publication_ids': [
                              item['publication_id'] for item in final['booklet']['entries']]},
                         ensure_ascii=False, sort_keys=True))


class CutScenarios(CutFixture):
    def test_fixed_cut_after_success_reply_loss(self):
        session = self.open_cut('fixed')
        first = self.ask(session, 'fixed-q1', '签到在哪')
        q1 = first['question']
        a1 = self.answer(q1, 'fixed-a1', '西厅入口')['answer']
        p1 = self.publish(a1, 'fixed-p1', 'West hall entrance')
        self.assertIsNone(p1.get('cut_id'))
        close_args = {'session_id': session, 'request_id': 'fixed-close'}
        self.assertEqual(self.h('/close', **close_args), {'status': 'pending', 'booklet': None})
        q2 = self.ask(session, 'fixed-q2', '资料何时发')['question']
        args = self.cut_args(session)

        dropped = Event()
        original_handler = self.desks.host.RequestHandlerClass

        class DropCutReply(original_handler):
            def respond(handler, status, value):
                if handler.path == '/intake-cut' and status == 200 and not dropped.is_set():
                    dropped.set()
                    handler.close_connection = True
                    return
                super().respond(status, value)

        self.desks.host.RequestHandlerClass = DropCutReply
        try:
            with self.assertRaises(http.client.RemoteDisconnected):
                self.finish_cut(args)
            self.assertTrue(dropped.is_set())
        finally:
            self.desks.host.RequestHandlerClass = original_handler

        self.desks.reopen()
        status, original = self.call('host', '/intake-cut/lookup', **args)
        self.assertEqual(status, 200)
        self.assertEqual(original, self.finish_cut(args))
        self.assertEqual(self.rows(original), [(q1['question_id'], 1, p1['publication_id']),
                                               (q2['question_id'], 2, None)])
        self.assertEqual(self.ask(session, 'fixed-q1', '签到在哪'), first)
        self.assertEqual(self.call('host', '/ask', session_id=session,
                                   request_id='fixed-late', question='新问题')[0], 409)
        self.assertEqual(self.h('/close', **close_args), {'status': 'pending', 'booklet': None})
        a2 = self.answer(q2, 'fixed-a2', '四点发')['answer']
        pub_args = self.publish_args(a2, 'fixed-p2', 'At four')
        p2 = self.complete('translation', '/publish', **pub_args)
        self.assertEqual(p2['cut_id'], original['cut_id'])
        self.assertEqual(p2['publish_seq'], 2)
        self.assertEqual(p2['entry']['original'], '四点发')
        self.assertEqual(p2['entry']['translation'], 'At four')
        self.assertEqual(p2['entry']['sources'], [{'kind': 'question', 'id': q2['question_id']},
                                                  {'kind': 'answer', 'id': a2['answer_id']}])
        self.assertEqual(self.publish(a1, 'fixed-p1', 'West hall entrance'), p1)
        fixed = self.h('/close', **close_args)
        self.assertEqual(fixed['status'], 'issued')
        self.assert_formal_entries(fixed['booklet'], p1, p2)
        self.desks.reopen()
        self.assertEqual(self.call('host', '/intake-cut/lookup', **args), (200, original))
        self.assertEqual(self.finish_cut(args), original)
        self.assertEqual(self.complete('translation', '/publish', **pub_args), p2)
        self.assertEqual(self.h('/booklet', request_id=close_args['request_id']), fixed)
        self.assertEqual(self.call('host', '/intake-cut', session_id=session,
                                   request_id='fixed-other-cut')[0], 409)
        other = self.open_cut('fixed-other')
        self.assertEqual(self.call('host', '/intake-cut', **(args | {'session_id': other}))[0], 409)
        self.assertEqual(self.call('host', '/intake-cut/lookup', **(args | {'session_id': other}))[0], 409)
        print(json.dumps({'handover': original, 'supplement': p2, 'booklet': fixed['booklet']},
                         ensure_ascii=False, sort_keys=True))

    def test_cut_interleaves_with_admission_and_publication(self):
        session = self.open_cut('race')
        q1, q2, a1, a2, p1 = self.prepare_pair(session)
        args = self.cut_args(session)
        ask_args = {'session_id': session, 'request_id': 'race-q3', 'question': '出口在哪'}
        pub_args = self.publish_args(a2, 'race-p2', 'At four')
        gate = Barrier(3)

        def concurrent(side, path, data):
            gate.wait(timeout=10)
            return self.call(side, path, **data)

        with ThreadPoolExecutor(max_workers=3) as pool:
            cutting = pool.submit(concurrent, 'host', '/intake-cut', args)
            asking = pool.submit(concurrent, 'host', '/ask', ask_args)
            publishing = pool.submit(concurrent, 'translation', '/publish', pub_args)
            cut_status, first_cut = cutting.result()
            ask_status, third = asking.result()
            pub_status, second_pub = publishing.result()
        self.assertIn(cut_status, (200, 202))
        self.assertIn(ask_status, (200, 202, 409))
        self.assertIn(pub_status, (200, 202))
        fixed = self.finish_cut(args)
        if cut_status == 200:
            self.assertEqual(fixed, first_cut)
        second_row = next(row for row in fixed['items'] if row['question_id'] == q2['question_id'])
        expected = [(q1['question_id'], 1, p1['publication_id']),
                    (q2['question_id'], 2, second_row['publication_id'])]
        if ask_status == 200:
            q3 = third['question']
            self.assertEqual(q3['accepted_seq'], 3)
            expected.append((q3['question_id'], 3, None))
            self.assertEqual(self.call('host', '/ask', **ask_args), (200, third))
        else:
            self.assertEqual(self.call('host', '/ask', **ask_args)[0], 409)
        self.assertEqual(self.rows(fixed), expected)
        if pub_status == 202:
            self.assertIsNone(second_row['publication_id'])
            second_pub = self.complete('translation', '/publish', **pub_args)
        self.assert_publication_side(fixed, second_pub)
        self.assertEqual(second_pub['publish_seq'], 2)
        self.assertEqual(self.complete('translation', '/publish', **pub_args), second_pub)
        self.assertEqual(self.publish(a1, session + ':p1', 'West hall entrance'), p1)
        self.assertEqual(self.call('host', '/intake-cut/lookup', **args), (200, fixed))

    def test_disconnection_and_independent_scene(self):
        session = self.open_cut('partition')
        q1, q2, a1, a2, p1 = self.prepare_pair(session)
        args = self.cut_args(session)
        other = self.open('partition-other')['session']['session_id']
        other_q = self.ask(other, 'partition-other-q', '别场问题')['question']
        other_a = self.answer(other_q, 'partition-other-a', '明天')['answer']
        self.desks.host.peer = ''
        self.desks.translation.peer = ''
        pub_args = self.publish_args(a2, 'partition-p2', 'At four')
        try:
            status, initial = self.call('host', '/intake-cut', **args)
            self.assertIn(status, (200, 202))
            lookup_status, lookup = self.call('host', '/intake-cut/lookup', **args)
            if status == 200:
                self.assertEqual((lookup_status, lookup), (200, initial))
            else:
                self.assertEqual(initial['status'], 'pending')
                self.assertIn(lookup_status, (200, 202))
                if lookup_status == 202:
                    self.assertEqual(lookup['status'], 'pending')
            self.assertEqual(self.publish(a1, session + ':p1', 'West hall entrance'), p1)
            self.assertEqual(self.ask(other, 'partition-other-next', '另一题')['question']['accepted_seq'], 2)
            unrelated = self.publish(other_a, 'partition-other-p', 'Tomorrow')
            self.assertEqual(unrelated['entry']['translation'], 'Tomorrow')
            pub_status, second = self.call('translation', '/publish', **pub_args)
            self.assertIn(pub_status, (200, 202))
        finally:
            self.desks.host.peer = self.desks.translation_url
            self.desks.translation.peer = self.desks.host_url
        self.desks.reopen()
        fixed = self.finish_cut(args)
        if status == 200:
            self.assertEqual(fixed, initial)
        if lookup_status == 200:
            self.assertEqual(fixed, lookup)
        self.assertEqual([row[0] for row in self.rows(fixed)], [q1['question_id'], q2['question_id']])
        self.assertEqual(self.rows(fixed)[0][2], p1['publication_id'])
        if pub_status == 202:
            self.assertIsNone(self.rows(fixed)[1][2])
            second = self.complete('translation', '/publish', **pub_args)
        self.assert_publication_side(fixed, second)
        self.assertEqual(self.complete('translation', '/publish', **pub_args), second)
        self.assertEqual(self.call('host', '/intake-cut/lookup', **args), (200, fixed))

    def test_empty_and_invalid_requests(self):
        session = self.open_cut('empty-cut')
        args = self.cut_args(session)
        self.assertEqual(self.call('host', '/intake-cut/lookup', **args)[0], 404)
        self.assertEqual(self.call('host', '/intake-cut', session_id=session)[0], 400)
        self.assertEqual(self.call('host', '/intake-cut', session_id='missing', request_id='missing-cut')[0], 404)
        close_args = {'session_id': session, 'request_id': 'empty-close'}
        self.assertEqual(self.h('/close', **close_args), {'status': 'pending', 'booklet': None})
        cut = self.finish_cut(args)
        self.assertEqual(cut['items'], [])
        final = self.h('/close', **close_args)
        self.assertEqual(final['status'], 'issued')
        self.assertEqual(final['booklet']['entries'], [])
        ordinary = self.open('plain-empty')['session']['session_id']
        self.assertEqual(self.call('host', '/intake-cut', **self.cut_args(ordinary))[0], 409)


if __name__ == '__main__':
    selected = 'V1Probe' if '--baseline' in sys.argv[1:] else 'CutScenarios'
    unittest.main(argv=[sys.argv[0]], defaultTest=selected, verbosity=2)
