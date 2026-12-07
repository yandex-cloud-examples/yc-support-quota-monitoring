import os
import unittest
from unittest.mock import Mock, patch

import requests
from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import (
    ExportMetricsServiceRequest,
    ExportMetricsServiceResponse,
)

with patch.dict(os.environ, {
    "FOLDER_ID": "test-folder",
    "MONIUM_CLUSTER": "default",
    "MONIUM_SERVICE": "quota-monitor",
}):
    import index


def response(payload=None, content=b"", status=200):
    result = Mock()
    result.status_code = status
    result.json.return_value = payload
    result.content = content
    result.text = str(payload)
    if status >= 400:
        result.raise_for_status.side_effect = requests.HTTPError(str(status), response=result)
    return result


def metric(value=0, cloud_id="cloud-1"):
    return {
        "name": "quota.compute.instances.count_value",
        "labels": {
            "cloud_id": cloud_id,
            "_service": "compute",
            "_quota_name": "compute.instances.count",
            "_quota_type": "value",
        },
        "value": value,
    }


def decode_points(body):
    request = ExportMetricsServiceRequest.FromString(body)
    return [
        (metric.name, point)
        for resource in request.resource_metrics
        for scope in resource.scope_metrics
        for metric in scope.metrics
        for point in metric.gauge.data_points
    ]


@patch.dict(os.environ, {"MONIUM_API_KEY": "test-monium-key"})
class MoniumExportTests(unittest.TestCase):
    @patch.object(index.requests, "post", return_value=response())
    def test_sends_protobuf_gauges_with_routing_and_point_labels(self, post):
        samples = [metric(0), metric(1.5, "cloud-2")]
        with patch.object(index.time, "time_ns", return_value=1234567890000000000):
            index.send_monium_data(samples, {"Authorization": "Bearer test-token"})

        url = post.call_args.args[0]
        kwargs = post.call_args.kwargs
        self.assertEqual(url, "https://ingest.monium.yandex.cloud/otlp/v1/metrics")
        self.assertEqual(kwargs["headers"], {
            "Authorization": "Api-Key test-monium-key",
            "Content-Type": "application/x-protobuf",
            "Accept": "application/x-protobuf",
            "x-monium-project": "folder__test-folder",
            "x-monium-cluster": "default",
            "x-monium-service": "quota-monitor",
        })
        self.assertNotIn("params", kwargs)
        self.assertNotIn("json", kwargs)
        request = ExportMetricsServiceRequest.FromString(kwargs["data"])
        exported = request.resource_metrics[0].scope_metrics[0].metrics
        self.assertEqual(len(exported), 1)  # Same name, distinct labelled series.
        self.assertEqual(exported[0].WhichOneof("data"), "gauge")
        for sample, (name, point) in zip(samples, decode_points(kwargs["data"]), strict=True):
            self.assertEqual(name, sample["name"])
            self.assertEqual(point.WhichOneof("value"), "as_double")
            self.assertEqual(point.as_double, sample["value"])
            self.assertEqual(point.time_unix_nano, 1234567890000000000)
            self.assertEqual(
                {attr.key: attr.value.string_value for attr in point.attributes},
                sample["labels"],
            )

    @patch.object(index.requests, "post", return_value=response())
    def test_custom_cluster_and_service(self, post):
        with patch.object(index, "MONIUM_CLUSTER", "production"), patch.object(
            index, "MONIUM_SERVICE", "quotas"
        ):
            index.send_monium_data([metric()], {})
        headers = post.call_args.kwargs["headers"]
        self.assertEqual(headers["x-monium-cluster"], "production")
        self.assertEqual(headers["x-monium-service"], "quotas")

    @patch.object(index.requests, "post", return_value=response())
    def test_batches_do_not_drop_points_or_change_timestamp(self, post):
        samples = [metric(i, f"cloud-{i}") for i in range(1001)]
        index.send_monium_data(samples, {})
        batches = [decode_points(call.kwargs["data"]) for call in post.call_args_list]
        self.assertEqual([len(batch) for batch in batches], [1000, 1])
        points = [point for batch in batches for _, point in batch]
        self.assertEqual([point.as_double for point in points], list(range(1001)))
        self.assertEqual(len({point.time_unix_nano for point in points}), 1)

    @patch.object(index.requests, "post")
    def test_empty_collection_does_not_send_request(self, post):
        index.send_monium_data([], {})
        post.assert_not_called()

    @patch.object(index.requests, "post")
    def test_stops_after_rejected_batch(self, post):
        result = ExportMetricsServiceResponse()
        result.partial_success.rejected_data_points = 1
        result.partial_success.error_message = "write quota exceeded"
        post.return_value = response(content=result.SerializeToString())
        with self.assertRaisesRegex(RuntimeError, "write quota exceeded"):
            index.send_monium_data([metric()] * 1001, {})
        self.assertEqual(post.call_count, 1)

    @patch.object(index.requests, "post")
    def test_partial_success_warning_without_rejection_is_success(self, post):
        result = ExportMetricsServiceResponse()
        result.partial_success.error_message = "warning only"
        post.return_value = response(content=result.SerializeToString())
        with patch("builtins.print") as log:
            index.send_monium_data([metric()], {})
        self.assertTrue(any("warning only" in str(call) for call in log.call_args_list))


class CollectionTests(unittest.TestCase):
    @patch.object(index.requests, "get")
    def test_pagination_for_resources_services_and_limits(self, get):
        for key in ("organizations", "clouds", "billingAccounts", "services", "quotaLimits"):
            with self.subTest(key=key):
                calls = []

                def paginated(url, headers, params, timeout):
                    calls.append(dict(params))
                    if params.get("pageToken") == "next-page":
                        return response({key: [{"id": "second"}]})
                    return response({key: [{"id": "first"}], "nextPageToken": "next-page"})

                get.side_effect = paginated
                params = {"resourceType": "resource-manager.cloud"}
                items = index.list_api_items("https://example.test", key, {}, params)
                self.assertEqual(items, [{"id": "first"}, {"id": "second"}])
                self.assertEqual(calls, [params, {**params, "pageToken": "next-page"}])
                self.assertNotIn("pageToken", params)

    @patch.object(index.requests, "get")
    def test_quota_pairs_keep_zero_values_and_skip_incomplete_quotas(self, get):
        get.return_value = response({"quotaLimits": [
            {"quotaId": "test.count", "usage": 0, "limit": 0},
            {"quotaId": "no.usage", "limit": 10},
            {"quotaId": "no.limit", "usage": 1},
        ]})
        for resource_type, label in (
            ("resource-manager.cloud", "cloud_id"),
            ("organization-manager.organization", "org_id"),
            ("billing.account", "billing_account_id"),
        ):
            with self.subTest(resource_type=resource_type):
                samples = []
                index.process_quotas([{"id": "resource-1"}], resource_type, ["test"], samples, {})
                self.assertEqual([m["name"] for m in samples], ["quota.test.count_value", "quota.test.count_limit"])
                self.assertEqual([m["value"] for m in samples], [0, 0])
                self.assertTrue(all(m["labels"][label] == "resource-1" for m in samples))
                self.assertEqual(get.call_args.kwargs["params"]["resource.type"], resource_type)

    @patch.object(index.requests, "get")
    def test_missing_billing_service_is_not_queried(self, get):
        calls = []

        def empty_services(url, **kwargs):
            calls.append((url, kwargs.get("params")))
            return response({})

        get.side_effect = empty_services
        with patch.dict(os.environ, {"BILLING_ID": "billing-1, billing-2"}):
            self.assertEqual(index.collect_metrics({}), [])
        service_params = [params for url, params in calls if url == index.API_ENDPOINTS["quota_services"]]
        self.assertEqual(service_params, [
            {"resourceType": "organization-manager.organization"},
            {"resourceType": "resource-manager.cloud"},
            {"resourceType": "billing.account"},
        ])
        self.assertFalse(any(url == index.API_ENDPOINTS["quota_limits"] for url, _ in calls))

    @patch.object(index.requests, "get")
    def test_handler_collects_and_exports_all_resource_types(self, get):
        def cloud_api(url, **kwargs):
            params = kwargs.get("params", {})
            if url == index.METADATA_URL:
                return response({"access_token": "test-token"})
            self.assertEqual(kwargs["headers"]["Authorization"], "Bearer test-token")
            if url == index.API_ENDPOINTS["organizations"]:
                return response({"organizations": [{"id": "org-1"}]})
            if url == index.API_ENDPOINTS["clouds"]:
                return response({"clouds": [{"id": "cloud-1"}]})
            if url == index.API_ENDPOINTS["quota_services"]:
                if params["resourceType"] == "organization-manager.organization":
                    return response({"services": [{"id": "video"}, {"id": "test-service"}]})
                return response({"services": [{"id": "test-service"}]})
            if url == index.API_ENDPOINTS["quota_limits"]:
                if params["service"] == "video":
                    return response(status=404)
                self.assertEqual(params["service"], "test-service")
                return response({"quotaLimits": [{"quotaId": "test.count", "usage": 3, "limit": 10}]})
            self.fail(f"Unexpected API request: {url}")

        get.side_effect = cloud_api
        with patch.dict(os.environ, {"BILLING_ID": " billing-1, ", "MONIUM_API_KEY": "test-monium-key"}), patch.object(
            index.requests, "post", return_value=response()
        ) as post:
            result = index.handler({}, None)
        self.assertEqual(result["statusCode"], 200)
        self.assertEqual(post.call_args.kwargs["headers"]["Authorization"], "Api-Key test-monium-key")
        points = decode_points(post.call_args.kwargs["data"])
        self.assertEqual(len(points), 6)
        identities = set()
        for _, point in points:
            labels = {attr.key: attr.value.string_value for attr in point.attributes}
            identities.update((key, value) for key, value in labels.items() if key.endswith("_id"))
        self.assertEqual(identities, {("org_id", "org-1"), ("cloud_id", "cloud-1"), ("billing_account_id", "billing-1")})


class HandlerFailureTests(unittest.TestCase):
    @patch.object(index, "get_iam_token", return_value="test-token")
    @patch.object(index, "collect_metrics", return_value=[metric()])
    @patch.object(index.requests, "post")
    @patch.dict(os.environ, {"MONIUM_API_KEY": "test-monium-key"})
    def test_transport_protocol_and_partial_failures_return_500(self, post, collect, token):
        partial = ExportMetricsServiceResponse()
        partial.partial_success.rejected_data_points = 1
        cases = [
            response(status=403),
            response(content=b"not protobuf"),
            response(content=partial.SerializeToString()),
        ]
        for reply in cases:
            with self.subTest(reply=reply):
                post.reset_mock()
                post.return_value = reply
                self.assertEqual(index.handler({}, None)["statusCode"], 500)
                post.assert_called_once()
        post.reset_mock()
        post.side_effect = requests.Timeout("write timed out")
        self.assertEqual(index.handler({}, None)["statusCode"], 500)
        post.assert_called_once()

    @patch.object(index, "get_iam_token", return_value="test-token")
    @patch.object(index.requests, "get", return_value=response(status=403))
    @patch.object(index.requests, "post")
    def test_collection_error_does_not_report_success(self, post, get, token):
        self.assertEqual(index.handler({}, None)["statusCode"], 500)
        post.assert_not_called()

    @patch.object(index, "get_iam_token", return_value=None)
    @patch.object(index, "collect_metrics")
    def test_missing_token_stops_collection(self, collect, token):
        self.assertEqual(index.handler({}, None)["statusCode"], 500)
        collect.assert_not_called()


if __name__ == "__main__":
    unittest.main()
