"""Offline regression tests for campaigns.ai. No real LLM or HTTP calls."""
import json
import os
from types import SimpleNamespace
from unittest.mock import Mock, patch

import requests
from django.test import SimpleTestCase, override_settings

from campaigns.ai import (
    _apply_merge_tags,
    _fallback_classify_reply,
    _get_gemini_api_key,
    _is_safe_personalization,
    _normalize_placeholders,
    _ollama_chat,
    _parse_json_payload,
    _strip_code_fences,
    _strip_quoted_reply,
    ai_is_configured,
    analyze_reply,
    classify_reply,
    get_ai_provider,
    personalize_email,
    render_merge_tags,
)

FENCE = chr(96) * 3


def fake_gemini(text=None, error=None):
    response = Mock(status_code=200)
    response.json.return_value = {'candidates': [{'content': {'parts': [{'text': text}]}}]}
    return patch('campaigns.gemini.requests.post', return_value=response, side_effect=error)


def example_lead():
    return SimpleNamespace(
        first_name='Ava', last_name='', company='', email='ava@example.test',
        custom_variables={'Team Size': 0, 'Subscribed': False,
                          'Office Location': 'Delhi', 'Region': None},
        organization=None,
    )


@override_settings(AI_PROVIDER='none', GEMINI_API_KEY='')
class MergeTagTests(SimpleTestCase):
    def test_standard_values_and_fallback_variants(self):
        self.assertEqual(
            _apply_merge_tags(
                'Hi {{firstName || "friend"}} {{last_name | default: "Lee"}} '
                'from {{company | default: "your team"}} ({{email}})',
                example_lead(),
            ),
            'Hi Ava Lee from your team (ava@example.test)',
        )

    def test_blank_values_and_unknown_tokens_with_fallback(self):
        lead = example_lead()
        lead.first_name = '   '
        self.assertEqual(
            _apply_merge_tags(
                "{{first_name || 'there'}}/{{region || 'unknown'}}/"
                "{{missing || 'N/A'}}", lead,
            ),
            'there/unknown/N/A',
        )

    def test_custom_keys_zero_false_and_normalization(self):
        self.assertEqual(
            _apply_merge_tags('{{team_size}}/{{subscribed}}/{{office_location}}',
                              example_lead()),
            '0/False/Delhi',
        )

    def test_unknown_without_fallback_and_unquoted_fallback_remain_unmodified(self):
        template = '{{missing}} {{ invalid token }} {{firstName | default: unquoted}}'
        self.assertEqual(_apply_merge_tags(template, example_lead()), template)

    def test_escaped_quote_and_backslash_fallback(self):
        lead = example_lead()
        lead.first_name = ''
        self.assertEqual(
            _apply_merge_tags(r'{{first_name || "say \"hello\" \\ team"}}', lead),
            'say "hello" \\ team',
        )

    def test_render_merge_tags_and_known_placeholder_aliases(self):
        self.assertEqual(
            render_merge_tags('Hi {{firstName}}', 'At {{office_location}}',
                              example_lead()),
            ('Hi Ava', 'At Delhi'),
        )
        self.assertEqual(
            _normalize_placeholders('Hello [First Name] at [Company Name]'),
            'Hello {{firstName}} at {{company}}',
        )
        self.assertEqual(_normalize_placeholders('[Your Signature]'),
                         '[Your Signature]')

    def test_none_template_and_missing_custom_variables(self):
        lead = example_lead()
        lead.custom_variables = None
        self.assertEqual(_apply_merge_tags(None, lead), '')
        self.assertEqual(_apply_merge_tags('{{unknown}}', lead), '{{unknown}}')

    def test_disabled_ai_never_calls_llm(self):
        with patch('campaigns.ai._ollama_chat') as chat:
            actual = personalize_email(
                'Hello {{firstName || "there"}}',
                'Welcome {{firstName}}\nRegards,\nTaylor', example_lead(),
            )
        self.assertEqual(actual, ('Hello Ava', 'Welcome Ava\nRegards,\nTaylor'))
        chat.assert_not_called()


class JsonParsingTests(SimpleTestCase):
    def test_json_code_fence_plain_and_wrapped(self):
        obj = {'subject': 'Hello', 'body': 'Hi there'}
        self.assertEqual(_parse_json_payload(json.dumps(obj)), obj)
        self.assertEqual(_parse_json_payload(FENCE + 'json\n' + json.dumps(obj) +
                                             '\n' + FENCE), obj)
        self.assertEqual(
            _parse_json_payload('Here:\n{"category":"OTHER"}\nEnd.'),
            {'category': 'OTHER'},
        )

    def test_invalid_json_fails_to_none(self):
        for raw in ('', None, 'nothing here', FENCE + 'json\n{broken}\n' + FENCE,
                    '{"a":1,}'):
            with self.subTest(raw=raw):
                self.assertIsNone(_parse_json_payload(raw))

    def test_json_arrays_and_strip_fence(self):
        self.assertEqual(_parse_json_payload('[1,2]'), [1, 2])
        self.assertEqual(_strip_code_fences(FENCE + 'json\n{}\n' + FENCE), '{}')
        self.assertEqual(_strip_code_fences('  plain  '), 'plain')


class SafetyGuardTests(SimpleTestCase):
    def test_unresolved_brackets_in_subject_or_body_are_rejected(self):
        source = 'Hi there\nRegards,\nTaylor'
        self.assertFalse(_is_safe_personalization(
            source, 'Hi [Your Name]', 'Hello\nRegards,\nTaylor'))
        self.assertFalse(_is_safe_personalization(
            source, 'Hi', 'Hello [Your Company]\nRegards,\nTaylor'))

    def test_lost_signoff_is_rejected(self):
        self.assertFalse(_is_safe_personalization(
            'Hi\nRegards,\nTaylor', 'Hi', 'Hello\nRegards,'))

    def test_preserved_signoff_single_line_and_long_closing_line(self):
        self.assertTrue(_is_safe_personalization(
            'Hi\nRegards,\nTaylor', 'Hi', 'Hello\nRegards,\nTaylor'))
        self.assertTrue(_is_safe_personalization('Hi', 'Hey', 'Changed body'))
        self.assertTrue(_is_safe_personalization(
            'Hi\n' + 'x' * 41, 'Hey', 'Changed body'))


class ReplyFallbackTests(SimpleTestCase):
    def test_keyword_classifications(self):
        cases = {
            'Please unsubscribe': 'UNSUBSCRIBE',
            'Remove me': 'UNSUBSCRIBE',
            'Stop emailing me': 'UNSUBSCRIBE',
            'Please opt-out': 'UNSUBSCRIBE',
            'Not interested': 'NOT_INTERESTED',
            'No thank you': 'NOT_INTERESTED',
            'I will pass': 'NOT_INTERESTED',
            'Booked time on Calendly': 'MEETING_BOOKED',
            'We scheduled a meeting': 'MEETING_BOOKED',
            'Please tell me more': 'INTERESTED',
            '': 'INTERESTED',
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(_fallback_classify_reply(text), expected)

    def test_unsubscribe_precedence_and_quoted_text_ignored(self):
        self.assertEqual(
            _fallback_classify_reply('Booked a meeting but unsubscribe me'),
            'UNSUBSCRIBE',
        )
        self.assertEqual(
            _fallback_classify_reply('Yes please\n> unsubscribe\n> not interested'),
            'INTERESTED',
        )
        self.assertEqual(_strip_quoted_reply('Thanks\nOn Monday wrote:\nunsubscribe'),
                         'Thanks')

    def test_ooo_and_bounce_not_supported_by_fallback_classifier(self):
        self.assertEqual(_fallback_classify_reply('Out of office'), 'INTERESTED')
        self.assertEqual(_fallback_classify_reply('Mailbox unavailable'),
                         'INTERESTED')


@override_settings(AI_PROVIDER='none', GEMINI_API_KEY='')
class ProviderTests(SimpleTestCase):
    def test_tenant_key_precedence_and_auto_provider(self):
        org = SimpleNamespace(gemini_api_key=' tenant-key ',
                              enable_ai_personalization=True)
        with override_settings(GEMINI_API_KEY=' global-key '):
            self.assertEqual(_get_gemini_api_key(org), 'tenant-key')
            self.assertEqual(_get_gemini_api_key(None), 'global-key')
            self.assertEqual(get_ai_provider(org), 'gemini')

    def test_explicitly_disabled_organization_cannot_use_ai(self):
        org = SimpleNamespace(gemini_api_key='key',
                              enable_ai_personalization=False)
        self.assertFalse(ai_is_configured(org))

    def test_unconfigured_provider(self):
        self.assertEqual(get_ai_provider(), 'none')
        self.assertFalse(ai_is_configured())


class OllamaTests(SimpleTestCase):
    @override_settings(OLLAMA_BASE_URL='http://127.0.0.1:11434',
                       OLLAMA_TIMEOUT_SECONDS=3, OLLAMA_MODEL='test-model')
    def test_ollama_chat_sets_format_model_and_timeout(self):
        response = Mock()
        response.json.return_value = {'message': {'content': '{"category":"OTHER"}'}}
        with patch('campaigns.ai.requests.post', return_value=response) as post:
            self.assertEqual(_ollama_chat([{'role': 'user', 'content': 'Hi'}], 0),
                             '{"category":"OTHER"}')
        self.assertEqual(post.call_args.kwargs['timeout'], 3)
        self.assertEqual(post.call_args.kwargs['json']['format'], 'json')
        self.assertEqual(post.call_args.kwargs['json']['model'], 'test-model')
        response.raise_for_status.assert_called_once()

    def test_ollama_timeout_and_http_error_are_propagated(self):
        with patch('campaigns.ai.requests.post',
                   side_effect=requests.Timeout('timeout')):
            with self.assertRaises(requests.Timeout):
                _ollama_chat([])
        response = Mock()
        response.raise_for_status.side_effect = requests.HTTPError('503')
        with patch('campaigns.ai.requests.post', return_value=response):
            with self.assertRaises(requests.HTTPError):
                _ollama_chat([])

    @override_settings(AI_PROVIDER='ollama', GEMINI_API_KEY='',
                       OLLAMA_BASE_URL='http://127.0.0.1:11434')
    def test_personalization_timeout_falls_back(self):
        with patch('campaigns.ai.requests.post',
                   side_effect=requests.Timeout('deadline')) as post:
            actual = personalize_email(
                'Hi {{firstName}}', 'Hello Ava\nRegards,\nTaylor', example_lead(),
            )
        self.assertEqual(actual, ('Hi Ava', 'Hello Ava\nRegards,\nTaylor'))
        self.assertEqual(post.call_count, 1)

    @override_settings(AI_PROVIDER='ollama', GEMINI_API_KEY='',
                       OLLAMA_BASE_URL='http://127.0.0.1:11434')
    def test_unsafe_result_retries_then_accepts_valid_result(self):
        raw = [
            json.dumps({'subject': '[Your Name]',
                        'body': 'Hi Ava\nRegards,\nTaylor'}),
            json.dumps({'subject': 'Hi Ava',
                        'body': 'Great to meet you\nRegards,\nTaylor'}),
        ]
        with patch('campaigns.ai._ollama_chat', side_effect=raw) as chat:
            actual = personalize_email('Original',
                                       'Hello Ava\nRegards,\nTaylor',
                                       example_lead())
        self.assertEqual(actual, ('Hi Ava', 'Great to meet you\nRegards,\nTaylor'))
        self.assertEqual(chat.call_count, 2)

    @override_settings(AI_PROVIDER='ollama', GEMINI_API_KEY='',
                       OLLAMA_BASE_URL='http://127.0.0.1:11434')
    def test_missing_signoff_rejected_after_two_attempts(self):
        raw = json.dumps({'subject': 'New', 'body': 'No signoff'})
        with patch('campaigns.ai._ollama_chat', return_value=raw) as chat:
            actual = personalize_email('Original', 'Hi\nRegards,\nTaylor',
                                       example_lead())
        self.assertEqual(actual, ('Original', 'Hi\nRegards,\nTaylor'))
        self.assertEqual(chat.call_count, 2)

    @override_settings(AI_PROVIDER='ollama', GEMINI_API_KEY='',
                       OLLAMA_BASE_URL='http://127.0.0.1:11434')
    def test_analyze_reply_ooo_unsupported_category_and_timeout(self):
        with patch('campaigns.ai._ollama_chat',
                   return_value=FENCE + 'json\n{"category":"OUT_OF_OFFICE"}\n' + FENCE):
            self.assertEqual(analyze_reply('Away until Monday'),
                             {'category': 'OUT_OF_OFFICE'})
        with patch('campaigns.ai._ollama_chat',
                   return_value='{"category":"BOUNCE"}'):
            self.assertEqual(analyze_reply('Mailbox full'), {'category': 'OTHER'})
        with patch('campaigns.ai._ollama_chat',
                   side_effect=requests.Timeout('deadline')):
            self.assertEqual(analyze_reply('Hello'), {'category': 'OTHER'})


class GeminiTests(SimpleTestCase):
    @override_settings(AI_PROVIDER='gemini', GEMINI_API_KEY='mock-key',
                       GEMINI_MODEL='test-model')
    def test_analyze_reply_ooo_uses_mocked_gemini(self):
        with fake_gemini('{"category":"OUT_OF_OFFICE"}') as post:
            self.assertEqual(analyze_reply('Automatic reply: on vacation'),
                             {'category': 'OUT_OF_OFFICE'})
        post.assert_called_once()
        self.assertEqual(post.call_args.kwargs['headers']['x-goog-api-key'], 'mock-key')
        self.assertIn('/test-model:generateContent', post.call_args.args[0])

    @override_settings(AI_PROVIDER='gemini', GEMINI_API_KEY='mock-key')
    def test_analyze_reply_timeout_and_http_error_fall_back_to_other(self):
        for error in (requests.Timeout('timeout'), requests.HTTPError('503')):
            with self.subTest(error=type(error).__name__):
                with fake_gemini(error=error):
                    self.assertEqual(analyze_reply('Please advise'),
                                     {'category': 'OTHER'})

    @override_settings(AI_PROVIDER='gemini', GEMINI_API_KEY='mock-key')
    def test_gemini_personalization_timeout_falls_back(self):
        with fake_gemini(error=requests.Timeout('timeout')):
            actual = personalize_email(
                'Hi {{firstName}}', 'Hello Ava\nRegards,\nTaylor', example_lead())
        self.assertEqual(actual, ('Hi Ava', 'Hello Ava\nRegards,\nTaylor'))

    @override_settings(AI_PROVIDER='gemini', GEMINI_API_KEY='mock-key')
    def test_gemini_personalization_accepts_fenced_json(self):
        raw = FENCE + 'json\n' + json.dumps({
            'subject': 'Hi {{firstName}}',
            'body': 'A note for [FirstName].\nRegards,\nTaylor',
        }) + '\n' + FENCE
        with fake_gemini(raw) as post:
            actual = personalize_email('Original', 'Hi\nRegards,\nTaylor',
                                       example_lead())
        self.assertEqual(actual, ('Hi Ava', 'A note for Ava.\nRegards,\nTaylor'))
        post.assert_called_once()

    @override_settings(AI_PROVIDER='gemini', GEMINI_API_KEY='')
    def test_classify_reply_accepts_valid_and_embedded_labels(self):
        for raw, expected in (
            ('UNSUBSCRIBE', 'UNSUBSCRIBE'),
            ('Category: MEETING_BOOKED', 'MEETING_BOOKED'),
            ('NOT_INTERESTED', 'NOT_INTERESTED'),
        ):
            with self.subTest(raw=raw):
                with fake_gemini(raw) as post, patch.dict(
                    os.environ, {'GEMINI_API_KEY': ''},
                ):
                    self.assertEqual(classify_reply('Please advise',
                                                    api_key='mock-key'), expected)
                self.assertEqual(post.call_args.kwargs['headers']['x-goog-api-key'], 'mock-key')

    @override_settings(AI_PROVIDER='gemini', GEMINI_API_KEY='')
    def test_classify_reply_timeouts_http_errors_and_invalid_reply(self):
        scenarios = (
            ('Please unsubscribe', requests.Timeout('timeout'), None, 'UNSUBSCRIBE'),
            ('No thanks', requests.HTTPError('503'), None, 'NOT_INTERESTED'),
            ('Booked a slot', None, 'UNCERTAIN', 'MEETING_BOOKED'),
        )
        for reply, error, raw, expected in scenarios:
            with self.subTest(reply=reply):
                with fake_gemini(text=raw, error=error), patch.dict(
                    os.environ, {'GEMINI_API_KEY': ''},
                ):
                    self.assertEqual(classify_reply(reply, api_key='mock-key'),
                                     expected)

    @override_settings(AI_PROVIDER='ollama', GEMINI_API_KEY='')
    def test_classify_reply_ollama_uses_local_fallback_without_network(self):
        with fake_gemini('INTERESTED') as post, patch(
            'campaigns.ai._ollama_chat',
        ) as chat:
            self.assertEqual(classify_reply('Stop emailing me', api_key='key'),
                             'UNSUBSCRIBE')
        chat.assert_not_called()
        post.assert_not_called()

    @override_settings(AI_PROVIDER='ollama', GEMINI_API_KEY='')
    def test_classify_reply_respects_selected_provider(self):
        with fake_gemini('INTERESTED') as post:
            self.assertEqual(classify_reply('No thanks', api_key='mock-key'), 'NOT_INTERESTED')
        post.assert_not_called()

    @override_settings(AI_PROVIDER='none', GEMINI_API_KEY='')
    def test_reply_fallback_is_only_used_when_requested(self):
        self.assertEqual(analyze_reply('Please unsubscribe'), {'category': 'OTHER'})
        self.assertEqual(analyze_reply('Please unsubscribe', fallback_on_unavailable=True),
                         {'category': 'UNSUBSCRIBE'})

    @override_settings(AI_PROVIDER='ollama', OLLAMA_BASE_URL='http://localhost:11434')
    @patch('campaigns.ai._ollama_chat', return_value='{"category":"OTHER"}')
    def test_genuine_other_is_preserved_with_fallback_enabled(self, chat):
        self.assertEqual(analyze_reply('Please unsubscribe', fallback_on_unavailable=True),
                         {'category': 'OTHER'})
        chat.assert_called_once()

    @override_settings(AI_PROVIDER='gemini', GEMINI_API_KEY='')
    def test_no_key_disables_llm_classification(self):
        with fake_gemini('INTERESTED') as post, patch.dict(
            os.environ, {'GEMINI_API_KEY': ''},
        ):
            self.assertEqual(classify_reply('No thanks'), 'NOT_INTERESTED')
        post.assert_not_called()

    @override_settings(AI_PROVIDER='none', GEMINI_API_KEY='')
    def test_analyze_reply_unconfigured_does_not_attempt_network(self):
        with patch('campaigns.ai._ollama_chat') as chat:
            self.assertEqual(analyze_reply('Interested'), {'category': 'OTHER'})
            self.assertEqual(analyze_reply(''), {'category': 'OTHER'})
        chat.assert_not_called()

class GeminiIsolationTests(SimpleTestCase):
    def test_interleaved_keys_and_timeout(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        from campaigns.gemini import generate_text
        barrier = Barrier(2)

        def post(url, **kwargs):
            barrier.wait(timeout=5)
            self.assertEqual(kwargs['timeout'], (5, 60))
            self.assertFalse(kwargs['allow_redirects'])
            key = kwargs['headers']['x-goog-api-key']
            response = Mock(status_code=200)
            response.json.return_value = {'candidates': [{'content': {'parts': [{'text': key}]}}]}
            return response

        with patch('campaigns.gemini.requests.post', side_effect=post):
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(lambda key: generate_text(key, 'test-model', 'prompt'), ['key-a', 'key-b']))
        self.assertEqual(results, ['key-a', 'key-b'])

    def test_provider_error_redacted(self):
        from campaigns.gemini import generate_text
        with patch('campaigns.gemini.requests.post', side_effect=requests.Timeout('key-a')):
            with self.assertRaisesRegex(RuntimeError, '^Gemini request failed[.]$'):
                generate_text('key-a', 'test-model', 'prompt')

    def test_service_unavailable_retries_with_same_request(self):
        from campaigns.gemini import generate_text
        unavailable = Mock(status_code=503)
        success = Mock(status_code=200)
        success.json.return_value = {
            'candidates': [{'content': {'parts': [{'text': '[]'}]}}],
        }
        with patch('campaigns.gemini.requests.post', side_effect=[unavailable, success]) as post, patch('campaigns.gemini.sleep') as sleep:
            self.assertEqual(generate_text('tenant-key', 'test-model', 'prompt', json_response=True), '[]')
        self.assertEqual(post.call_count, 2)
        self.assertEqual(post.call_args_list[0], post.call_args_list[1])
        for call in post.call_args_list:
            self.assertEqual(call.kwargs['headers'], {'x-goog-api-key': 'tenant-key'})
            self.assertEqual(call.kwargs['timeout'], (5, 60))
            self.assertFalse(call.kwargs['allow_redirects'])
            self.assertEqual(call.kwargs['json']['generationConfig'], {'responseMimeType': 'application/json'})
        sleep.assert_called_once_with(1)

    def test_service_unavailable_retry_limit_and_permanent_errors(self):
        from campaigns.gemini import generate_text
        for status, attempts in ((503, 3), (401, 1), (403, 1), (302, 1)):
            with self.subTest(status=status):
                response = Mock(status_code=status, text='tenant-secret')
                with patch('campaigns.gemini.requests.post', return_value=response) as post, patch('campaigns.gemini.sleep') as sleep:
                    with self.assertRaisesRegex(RuntimeError, '^Gemini request failed[.]$'):
                        generate_text('tenant-secret', 'test-model', 'prompt')
                self.assertEqual(post.call_count, attempts)
                self.assertEqual([call.args[0] for call in sleep.call_args_list], [1, 2] if status == 503 else [])

    def test_slow_unavailable_response_reduces_next_timeout(self):
        from campaigns.gemini import generate_text
        unavailable = Mock(status_code=503)
        success = Mock(status_code=200)
        success.json.return_value = {
            'candidates': [{'content': {'parts': [{'text': '[]'}]}}],
        }
        with patch('campaigns.gemini.monotonic', side_effect=[0, 0, 64, 65]), patch('campaigns.gemini.sleep'), patch('campaigns.gemini.requests.post', side_effect=[unavailable, success]) as post:
            self.assertEqual(generate_text('key', 'model', 'prompt'), '[]')
        self.assertEqual(post.call_args_list[0].kwargs['timeout'], (5, 60))
        self.assertEqual(post.call_args_list[1].kwargs['timeout'], (5, 5))

    def test_retry_budget_exhausted(self):
        from campaigns.gemini import generate_text
        with patch('campaigns.gemini.monotonic', side_effect=[0, 0, 74]), patch('campaigns.gemini.sleep') as sleep, patch('campaigns.gemini.requests.post', return_value=Mock(status_code=503)) as post:
            with self.assertRaisesRegex(RuntimeError, '^Gemini request failed[.]$'):
                generate_text('key', 'model', 'prompt')
        post.assert_called_once()
        sleep.assert_not_called()

    def test_empty_candidate_text_is_failure(self):
        from campaigns.gemini import generate_text
        for parts in ([], [{'text': '   '}], [{'thought': True, 'text': 'reasoning'}]):
            with self.subTest(parts=parts):
                response = Mock(status_code=200)
                response.json.return_value = {'candidates': [{'content': {'parts': parts}}]}
                with patch('campaigns.gemini.requests.post', return_value=response):
                    with self.assertRaisesRegex(RuntimeError, '^Gemini request failed[.]$'):
                        generate_text('key', 'model', 'prompt')

    def test_blank_candidate_can_be_opted_into_for_extraction(self):
        from campaigns.gemini import generate_text
        for parts in ([], [{'text': '   '}], [{'thought': True, 'text': 'reasoning'}]):
            with self.subTest(parts=parts):
                response = Mock(status_code=200)
                response.json.return_value = {'candidates': [{'content': {'parts': parts}}]}
                with patch('campaigns.gemini.requests.post', return_value=response):
                    self.assertFalse(generate_text('key', 'model', 'prompt', json_response=True, allow_blank=True).strip())
        with patch('campaigns.gemini.requests.post', return_value=Mock(status_code=403)):
            with self.assertRaisesRegex(RuntimeError, '^Gemini request failed[.]$'):
                generate_text('key', 'model', 'prompt', allow_blank=True)

    def test_blocked_or_missing_candidates_are_empty_only_for_extraction(self):
        from campaigns.gemini import generate_text
        for body in (
            {'promptFeedback': {'blockReason': 'SAFETY'}},
            {'candidates': []},
            {'candidates': [{'finishReason': 'SAFETY'}]},
            {'candidates': [{'content': {}}]},
        ):
            with self.subTest(body=body):
                response = Mock(status_code=200)
                response.json.return_value = body
                with patch('campaigns.gemini.requests.post', return_value=response):
                    self.assertEqual(generate_text('key', 'model', 'prompt', allow_blank=True), '')
                    with self.assertRaisesRegex(RuntimeError, '^Gemini request failed[.]$'):
                        generate_text('key', 'model', 'prompt')

    def test_malformed_candidate_structure_remains_failure(self):
        from campaigns.gemini import generate_text
        for body in ({'candidates': 'invalid'}, {'candidates': [{'content': {'parts': 'invalid'}}]}):
            with self.subTest(body=body):
                response = Mock(status_code=200)
                response.json.return_value = body
                with patch('campaigns.gemini.requests.post', return_value=response):
                    with self.assertRaisesRegex(RuntimeError, '^Gemini request failed[.]$'):
                        generate_text('key', 'model', 'prompt', allow_blank=True)
