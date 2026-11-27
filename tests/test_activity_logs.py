"""Audit regression checks with isolated storage; never contact a live database."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from fastapi import Depends, FastAPI, HTTPException
from fastapi.testclient import TestClient
from core.dependencies import get_current_user
from core.security import create_access_token
from routers import activity_logs, auth
from services import audit_service


class ActivityLogTests(unittest.TestCase):
    def setUp(self):
        self.events = []
        self.persist = patch.object(audit_service, 'persist_event', side_effect=lambda event: self.events.append(event.copy()))
        self.persist.start()
        self.addCleanup(self.persist.stop)
        self.app = FastAPI()
        self.app.add_middleware(audit_service.AuditMiddleware)
        self.app.include_router(activity_logs.router)
        self.app.include_router(auth.router)

        @self.app.put('/api/things/{thing_id}', name='update_user')
        def update_thing(thing_id: str, user=Depends(get_current_user)):
            return {'success': True}

        @self.app.delete('/api/failure', name='delete_user')
        def fail():
            raise RuntimeError('private database details')

        @self.app.get('/api/public-data')
        def public_data():
            return {'data': []}

        self.client = TestClient(self.app, raise_server_exceptions=False)
        self.actor = {'id': 'user-123', 'username': 'resident_one', 'role': 'resident', 'is_active': True}
        self.db = Mock()
        self.db.table.return_value.select.return_value.eq.return_value.limit.return_value.execute.return_value.data = [self.actor]
        self.db_patch = patch('core.dependencies.get_supabase', return_value=self.db)
        self.db_patch.start()
        self.addCleanup(self.db_patch.stop)
        self.headers = {'Authorization': 'Bearer ' + create_access_token({'sub': 'user-123'})}

    def test_authenticated_action_captures_identity_target_and_not_secrets(self):
        response = self.client.put('/api/things/item-456?token=QUERY_SECRET', headers=self.headers,
                                   json={'password': 'BODY_SECRET'})
        self.assertEqual(response.status_code, 200)
        event = self.events[-1]
        self.assertEqual(event['actor_id'], 'user-123')
        self.assertEqual(event['actor_username'], 'resident_one')
        self.assertEqual(event['target'], {'thing_id': 'item-456'})
        self.assertEqual(event['id'], response.headers['x-request-id'])
        self.assertEqual(event['outcome'], 'success')
        serialized = json.dumps(event)
        for secret in ('QUERY_SECRET', 'BODY_SECRET', self.headers['Authorization']):
            self.assertNotIn(secret, serialized)

    def test_nonadmin_cannot_read_logs_and_reads_are_not_logged(self):
        self.assertEqual(self.client.get('/api/activity-logs', headers=self.headers).status_code, 403)
        self.assertEqual(self.events, [])

    def test_denied_mutation_still_records_failed_attempt(self):
        self.assertIn(self.client.put('/api/things/item-456').status_code, (401, 403))
        self.assertIsNone(self.events[-1]['actor_id'])
        self.assertEqual(self.events[-1]['outcome'], 'denied')

    def test_unknown_routes_are_not_logged(self):
        self.client.post('/api/SECRET_IN_UNKNOWN_PATH')
        self.assertEqual(self.events, [])

    def test_server_error_recorded_without_exception_contents(self):
        self.assertEqual(self.client.delete('/api/failure').status_code, 500)
        self.assertEqual(self.events[-1]['status_code'], 500)
        self.assertNotIn('private database details', json.dumps(self.events[-1]))

    def test_login_is_logged_for_success_and_failure(self):
        self.db.table.return_value.select.return_value.eq.return_value.execute.return_value.data = [{**self.actor, 'password_hash': 'HASH'}]
        with patch('routers.auth.get_supabase', return_value=self.db), patch('routers.auth.verify_password', return_value=True):
            self.assertEqual(self.client.post('/api/auth/login', json={'username': 'resident_one', 'password': 'SECRET'}).status_code, 200)
        self.assertEqual(len(self.events), 1)
        self.assertEqual(self.events[-1]['action'], 'login')
        self.assertEqual(self.events[-1]['actor_id'], 'user-123')
        self.assertEqual(self.events[-1]['actor_username'], 'resident_one')
        self.assertEqual(self.events[-1]['outcome'], 'success')
        self.assertNotIn('SECRET', json.dumps(self.events[-1]))

        with patch('routers.auth.get_supabase', return_value=self.db), patch('routers.auth.verify_password', return_value=False):
            self.assertEqual(self.client.post('/api/auth/login', json={'username': 'resident_one', 'password': 'WRONG'}).status_code, 401)
        self.assertEqual(self.events[-1]['action'], 'login')
        self.assertIsNone(self.events[-1]['actor_id'])
        self.assertEqual(self.events[-1]['attempted_username'], 'resident_one')
        self.assertEqual(self.events[-1]['outcome'], 'denied')

    def test_admin_filters_pagination_validation_and_outage(self):
        self.actor['role'] = 'admin'
        query = Mock()
        for method in ('select', 'eq', 'ilike', 'gte', 'lte', 'order', 'range', 'in_'):
            getattr(query, method).return_value = query
        query.execute.return_value = SimpleNamespace(data=[{'id': 'event'}], count=101)
        db = Mock()
        db.table.return_value = query
        with patch('routers.activity_logs.get_supabase', return_value=db):
            response = self.client.get('/api/activity-logs', params={'username': 'resident_one', 'actor_id': 'user-123', 'page': 2}, headers=self.headers)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()['total'], 101)
            query.range.assert_called_once_with(25, 49)
            self.assertIn('login', query.in_.call_args.args[1])
            self.assertIn('logout', query.in_.call_args.args[1])
            self.assertNotIn('list_activity_logs', query.in_.call_args.args[1])
            response = self.client.get('/api/activity-logs?action=add', headers=self.headers)
            self.assertEqual(response.status_code, 200)
            self.assertTrue(all(audit_service.AUDIT_OPERATIONS[name] == 'add' for name in query.in_.call_args.args[1]))
            response = self.client.get('/api/activity-logs?action=login', headers=self.headers)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(query.in_.call_args.args[1], ['login'])
            response = self.client.get('/api/activity-logs?action=logout', headers=self.headers)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(query.in_.call_args.args[1], ['logout'])
            query.ilike.assert_called_once_with('actor_username', '*resident\\_one*')
            self.assertEqual(self.client.get('/api/activity-logs?page_size=1000', headers=self.headers).status_code, 422)
            self.assertEqual(self.client.get('/api/activity-logs?start=2026-11-25T00:00:00Z&end=2026-11-24T00:00:00Z', headers=self.headers).status_code, 422)
            query.execute.side_effect = RuntimeError('secret')
            response = self.client.get('/api/activity-logs', headers=self.headers)
            self.assertEqual(response.status_code, 503)
            self.assertNotIn('secret', response.text)

    def test_logout_is_logged_and_public_reads_are_not_logged(self):
        self.assertEqual(self.client.post('/api/auth/logout', headers=self.headers).status_code, 200)
        self.assertEqual(len(self.events), 1)
        self.assertEqual(self.events[-1]['action'], 'logout')
        self.assertEqual(self.events[-1]['actor_id'], 'user-123')
        self.assertEqual(self.events[-1]['actor_username'], 'resident_one')
        self.assertEqual(self.events[-1]['outcome'], 'success')
        self.client.get('/api/public-data', headers=self.headers)
        self.client.get('/api/public-data')
        self.assertEqual(len(self.events), 1)

    def test_operation_policy_excludes_background_and_preview_actions(self):
        for action in ('preview_report', 'mark_read', 'mark_all_read', 'subscribe_device',
                       'refresh_heatmaps_endpoint', 'run_batch_predictions'):
            self.assertNotIn(action, audit_service.AUDIT_OPERATIONS)
        for action, operation in [('create_user', 'add'), ('submit_resident_report', 'add'),
                                  ('update_water_location', 'update'), ('delete_hazard', 'delete'),
                                  ('send_report', 'update')]:
            self.assertEqual(audit_service.AUDIT_OPERATIONS[action], operation)


class OutboxTests(unittest.TestCase):
    def test_delivery_failure_retained_then_replayed_with_same_id(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(audit_service, 'OUTBOX_PATH', Path(directory) / 'outbox.sqlite3'):
            event = {'id': 'event-id', 'action': 'test'}
            with patch.object(audit_service, 'get_supabase', side_effect=RuntimeError('offline')):
                audit_service.persist_event(event)
            with audit_service.outbox_connection() as db:
                self.assertEqual(db.execute('SELECT count(*) FROM audit_outbox').fetchone()[0], 1)
            remote = Mock()
            with patch.object(audit_service, 'get_supabase', return_value=remote):
                audit_service.flush_outbox()
            remote.table.return_value.upsert.assert_called_once_with([event], on_conflict='id', ignore_duplicates=True)
            with audit_service.outbox_connection() as db:
                self.assertEqual(db.execute('SELECT count(*) FROM audit_outbox').fetchone()[0], 0)


if __name__ == '__main__':
    unittest.main()
