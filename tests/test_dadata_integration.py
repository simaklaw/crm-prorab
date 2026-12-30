"""Offline tests for the Dadata integration routes."""
import json
import os
import unittest
from unittest.mock import patch

import server


class FakeHandler:
    def __init__(self, body=None, require_user_error=None):
        self.body = body
        self.require_user_error = require_user_error
        self.require_user_calls = []
        self.responses = []

    def require_user(self, conn, role=None):
        self.require_user_calls.append((conn, role))
        if self.require_user_error is not None:
            raise self.require_user_error
        return {"role": role}

    def json_body(self):
        return self.body

    def send_json(self, payload, status=200, **kwargs):
        self.responses.append((payload, status, kwargs))


class FakeUrlopenResponse:
    def __init__(self, payload):
        self.payload = json.dumps(payload).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        return False

    def read(self, limit=-1):
        return self.payload if limit is None or limit < 0 else self.payload[:limit]


class DadataIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.conn = object()

    def assert_owner_required(self, handler):
        self.assertEqual(handler.require_user_calls, [(self.conn, "owner")])

    def assert_api_error_status(self, expected_status, function, *args):
        with self.assertRaises(server.ApiError) as raised:
            function(*args)
        self.assertEqual(raised.exception.status, expected_status)

    def test_status_reports_unconfigured_when_token_is_missing(self):
        handler = FakeHandler()
        with patch.dict(os.environ, {}, clear=True):
            server.dadata_status(handler, self.conn)

        self.assert_owner_required(handler)
        self.assertEqual(handler.responses[0][0], {"configured": False})
        self.assertEqual(handler.responses[0][1], 200)

    def test_status_reports_configured_when_token_is_present(self):
        handler = FakeHandler()
        with patch.dict(os.environ, {"DADATA_API_TOKEN": "secret-token"}, clear=True):
            server.dadata_status(handler, self.conn)

        self.assert_owner_required(handler)
        self.assertEqual(handler.responses[0][0], {"configured": True})
        self.assertEqual(handler.responses[0][1], 200)

    def test_both_routes_require_owner(self):
        for route in (server.dadata_status, server.dadata_suggest_party):
            with self.subTest(route=route.__name__):
                denied = server.ApiError(403, "owner only")
                handler = FakeHandler(body={"query": "ООО Пример"}, require_user_error=denied)
                with patch.dict(os.environ, {"DADATA_API_TOKEN": "secret-token"}, clear=True):
                    with patch.object(server.urllib.request, "urlopen") as upstream:
                        with self.assertRaises(server.ApiError) as raised:
                            route(handler, self.conn)

                self.assertIs(raised.exception, denied)
                self.assert_owner_required(handler)
                upstream.assert_not_called()
                self.assertEqual(handler.responses, [])

    def test_suggest_without_token_returns_503_without_upstream_call(self):
        handler = FakeHandler(body={"query": "ООО Пример"})
        with patch.dict(os.environ, {}, clear=True):
            with patch.object(server.urllib.request, "urlopen") as upstream:
                self.assert_api_error_status(
                    503, server.dadata_suggest_party, handler, self.conn
                )

        self.assert_owner_required(handler)
        upstream.assert_not_called()
        self.assertEqual(handler.responses, [])

    def test_invalid_queries_return_400_before_upstream_call(self):
        invalid_bodies = (
            [],
            {},
            {"query": None},
            {"query": 123},
            {"query": ""},
            {"query": "x"},
            {"query": "x" * 301},
        )
        for body in invalid_bodies:
            with self.subTest(body=body if len(str(body)) < 100 else "overlong"):
                handler = FakeHandler(body=body)
                with patch.dict(os.environ, {"DADATA_API_TOKEN": "secret-token"}, clear=True):
                    with patch.object(server.urllib.request, "urlopen") as upstream:
                        self.assert_api_error_status(
                            400, server.dadata_suggest_party, handler, self.conn
                        )

                self.assert_owner_required(handler)
                upstream.assert_not_called()
                self.assertEqual(handler.responses, [])

    def test_successful_proxy_uses_official_endpoint_and_returns_only_allowed_fields(self):
        upstream_suggestions = []
        for index in range(6):
            upstream_suggestions.append({
                "value": f"ООО Компания {index}",
                "data": {
                    "name": {"short_with_opf": f"ООО Компания {index}"},
                    "inn": f"770000000{index}",
                    "kpp": f"77000{index}001",
                    "management": {"name": f"Руководитель {index}"},
                    "extra_field": "must not escape",
                },
                "unrelated_upstream_field": "must not escape",
            })
        upstream_body = {"suggestions": upstream_suggestions}
        handler = FakeHandler(body={"query": "ООО Компания"})
        response = FakeUrlopenResponse(upstream_body)

        with patch.dict(os.environ, {"DADATA_API_TOKEN": "test-secret"}, clear=True):
            with patch.object(server.urllib.request, "urlopen", return_value=response) as upstream:
                server.dadata_suggest_party(handler, self.conn)

        self.assert_owner_required(handler)
        upstream.assert_called_once()
        request = upstream.call_args.args[0]
        self.assertEqual(
            request.full_url,
            "https://suggestions.dadata.ru/suggestions/api/4_1/rs/suggest/party",
        )
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.get_header("Content-type"), "application/json")
        self.assertEqual(request.get_header("Accept"), "application/json")
        self.assertEqual(request.get_header("Authorization"), "Token test-secret")
        self.assertGreater(upstream.call_args.kwargs.get("timeout", 0), 0)

        request_body = json.loads(request.data.decode("utf-8"))
        self.assertEqual(request_body.get("query"), "ООО Компания")
        self.assertIsInstance(request_body.get("count"), int)
        self.assertLessEqual(request_body["count"], 5)

        self.assertEqual(len(handler.responses), 1)
        payload, status, _kwargs = handler.responses[0]
        self.assertEqual(status, 200)
        self.assertEqual(set(payload), {"suggestions"})
        self.assertEqual(len(payload["suggestions"]), 5)
        for index, suggestion in enumerate(payload["suggestions"]):
            self.assertEqual(set(suggestion), {"value", "name", "inn"})
            self.assertEqual(suggestion["value"], f"ООО Компания {index}")
            self.assertEqual(suggestion["name"], f"ООО Компания {index}")
            self.assertEqual(suggestion["inn"], f"770000000{index}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
