import importlib.util
from pathlib import Path
import unittest
from unittest.mock import patch
from types import SimpleNamespace

spec = importlib.util.spec_from_file_location('sdk_helper', Path(__file__).with_name('sdk_playback_helper.py'))
helper = importlib.util.module_from_spec(spec)
spec.loader.exec_module(helper)
VID = '7710253370904169534'


class HelperTests(unittest.TestCase):
    def test_valid_identity_never_resets_after_model_failure(self):
        session = helper.Session()
        session.token = 'synthetic-token'
        session.context = {'fixture': True}
        with patch.object(session, '_bootstrap') as bootstrap, patch.object(session, '_resolve_many', side_effect=helper.SafeError('EMPTY_RESPONSE')) as resolve:
            for _ in range(2):
                with self.assertRaises(helper.SafeError):
                    session.resolve_many([VID])
            bootstrap.assert_not_called()
            self.assertEqual(resolve.call_count, 2)
            self.assertEqual(session.context, {'fixture': True})

    def test_denial_blocks_session_without_second_bootstrap(self):
        session = helper.Session()
        with patch.object(session, '_bootstrap', side_effect=helper.SafeError('HTTP_REJECTED', 403)) as bootstrap:
            for _ in range(2):
                with self.assertRaises(helper.SafeError):
                    session.resolve_many([VID])
            bootstrap.assert_called_once()

    def test_cooldown_survives_with_same_identity(self):
        session = helper.Session()
        session.token = 'synthetic'
        with patch.object(session, '_resolve_many', side_effect=helper.SafeError('HTTP_REJECTED', 429, 120, True)) as resolve:
            for _ in range(2):
                with self.assertRaises(helper.SafeError) as failure:
                    session.resolve_many([VID])
                self.assertGreaterEqual(failure.exception.retry_after, 119)
            resolve.assert_called_once()

    def test_bootstrap_protocol_denial_blocks_without_retry(self):
        session = helper.Session()
        session.materials = SimpleNamespace(exchange_key=b'fixture')
        session.image = SimpleNamespace(exchange_inner_key=b'fixture')
        prepared = SimpleNamespace(next_ladon=1)
        with patch.object(session, '_init_materials'), patch.object(session, '_reset_core_if_needed'), patch.object(helper.upstream, 'prepare_bootstrap', return_value=prepared) as prepare, patch.object(helper.upstream, 'send_prepared', return_value=b'fixture'), patch.object(helper.upstream, 'exchange_response', return_value=SimpleNamespace(status=403)):
            for _ in range(2):
                with self.assertRaises(helper.SafeError) as failure:
                    session.resolve_many([VID])
                self.assertEqual(failure.exception.code, 'BUSINESS_REJECTED')
            prepare.assert_called_once()

    def test_model_response_selects_only_requested_episode(self):
        session = helper.Session()
        prepared = SimpleNamespace(next_ladon=1, headers={'User-Agent': 'fixture'})
        with patch.object(session, '_reset_core_if_needed'), patch.object(helper.upstream, 'prepare_playback_batch_v5', return_value=prepared), patch.object(helper.upstream, 'send_prepared', return_value=b'{"code":0,"data":{"1004":{"999999999":{"video_model":{"video_list":{}}}}}}'):
            models, _ = session._resolve_many([VID], '1004')
            self.assertEqual(models, {})

    def test_partial_batch_keeps_matching_models_and_single_missing_is_error(self):
        other = '7710579073314999321'
        session = helper.Session()
        session.token = 'fixture'
        with patch.object(session, '_resolve_many', return_value=({VID: {'fixture': True}}, 'fixture-agent')):
            result = session.resolve_many([VID, other])
            self.assertEqual(list(result), [VID])
            with self.assertRaises(helper.SafeError) as failure:
                session.resolve(other)
            self.assertEqual(failure.exception.code, 'MISSING_MODEL')

    def test_pinned_protocol_cap_eight_is_not_relaxed(self):
        session = helper.Session()
        with patch.object(session, '_bootstrap') as bootstrap:
            with self.assertRaises(ValueError):
                session.resolve_many([str(7710253370904169534 + i) for i in range(9)])
            bootstrap.assert_not_called()

    def test_routes_auth_and_body_rejected_before_transport(self):
        with patch.object(helper.requests, 'Session') as transport:
            for url, headers in [('https://example.com/x', {}), ('https://mssdk.zijieapi.com/sdi/get_token', {'Authorization': 'synthetic'})]:
                with self.assertRaises(helper.SafeError):
                    helper.send(url, headers, b'x')
            transport.assert_not_called()

    def test_raw_exception_never_exposes_url_or_identity(self):
        error = helper.requests.exceptions.ConnectionError('https://secret.invalid/?signature=hidden')
        self.assertEqual(helper.safe_error(error), {'code': 'ERR_NETWORK', 'network_failure': 'CONNECTION'})
        self.assertEqual(helper.safe_error(RuntimeError('private')), {'code': 'INVALID_RESPONSE'})

    def test_verified_assets_never_download_at_runtime(self):
        with patch.object(helper.requests, 'Session') as transport:
            assets = helper.upstream.load_assets(helper.ASSETS, allow_download=False)
            self.assertEqual(len(assets.image), 4501136)
            self.assertEqual(len(assets.configuration), 304)
            transport.assert_not_called()


if __name__ == '__main__':
    unittest.main()
