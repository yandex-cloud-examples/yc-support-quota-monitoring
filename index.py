import os
import time
from typing import Dict, List, Optional

import requests
from google.protobuf.message import DecodeError
from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import (
    ExportMetricsServiceRequest,
    ExportMetricsServiceResponse,
)

# Конфигурация
FOLDER_ID = os.environ['FOLDER_ID']
MONIUM_PROJECT = f"folder__{FOLDER_ID}"
MONIUM_CLUSTER = os.environ.get("MONIUM_CLUSTER", "default")
MONIUM_SERVICE = os.environ.get("MONIUM_SERVICE", "quota-monitor")
METRICS_BATCH_SIZE = 1000
METADATA_URL = "http://169.254.169.254/computeMetadata/v1/instance/service-accounts/default/token"
API_ENDPOINTS = {
    "organizations": "https://organization-manager.api.cloud.yandex.net/organization-manager/v1/organizations",
    "billing_accounts": "https://billing.api.cloud.yandex.net/billing/v1/billingAccounts",
    "clouds": "https://resource-manager.api.cloud.yandex.net/resource-manager/v1/clouds",
    "quota_services": "https://quota-manager.api.cloud.yandex.net/quota-manager/v1/quotaLimits/services",
    "quota_limits": "https://quota-manager.api.cloud.yandex.net/quota-manager/v1/quotaLimits",
    "monium": "https://ingest.monium.yandex.cloud/otlp/v1/metrics"
}


def get_iam_token() -> Optional[str]:
    """Получение IAM-токена из метаданных"""
    try:
        response = requests.get(METADATA_URL, headers={"Metadata-Flavor": "Google"}, timeout=5)
        response.raise_for_status()
        return response.json().get("access_token")
    except requests.exceptions.RequestException as e:
        print(f"Ошибка получения токена: {e}")
        return None


def api_request(url: str, headers: Dict, params: Optional[Dict] = None) -> Optional[Dict]:
    """Универсальный метод для API-запросов"""
    try:
        response = requests.get(url, headers=headers, params=params, timeout=10)
        response.raise_for_status()
        return response.json()
    except requests.exceptions.RequestException as e:
        if (
            url == API_ENDPOINTS["quota_limits"]
            and e.response is not None
            and e.response.status_code == 404
            and params
            and "pageToken" not in params
        ):
            print(
                f"Пропускаем квоты: {params.get('resource.type')} "
                f"{params.get('resource.id')}, service={params.get('service')}: HTTP 404"
            )
            return {"quotaLimits": []}
        error_message = f"API ошибка ({url}): {e}"
        if hasattr(e, 'response') and e.response is not None:
            try:
                error_message += f" {e.response.json()}"
            except Exception:
                error_message += f" {e.response.text}"
        print(error_message)
        return None


def list_api_items(url: str, key: str, headers: Dict, params: Optional[Dict] = None) -> List[Dict]:
    """Получение всех страниц ресурсов, сервисов или квот."""
    items = []
    params = dict(params or {})
    while True:
        data = api_request(url, headers, params)
        if data is None:
            raise RuntimeError(f"Не удалось получить {key} из {url}")
        items.extend(data.get(key, []))
        if not data.get("nextPageToken"):
            return items
        params["pageToken"] = data["nextPageToken"]


def list_quota_services(resource_type: str, headers: Dict) -> List[str]:
    return [service["id"] for service in list_api_items(
        API_ENDPOINTS["quota_services"], "services", headers,
        {"resourceType": resource_type},
    )]


def process_quotas(resources: List[Dict], resource_type: str, service_list: List[str], metrics: List[Dict], headers: Dict):
    """Обработка квот для ресурсов"""
    for resource in resources:
        resource_id = resource.get("id")
        for service in service_list:
            params = {
                "resource.id": resource_id,
                "service": service,
                "resource.type": resource_type
            }
            quotas = list_api_items(API_ENDPOINTS["quota_limits"], "quotaLimits", headers, params)

            for quota in quotas:
                if quota.get("usage") is None or quota.get("limit") is None:
                    continue
                # Выбор корректного ключа для метки
                if resource_type == "resource-manager.cloud":
                    label_key = "cloud_id"
                elif resource_type == "organization-manager.organization":
                    label_key = "org_id"
                elif resource_type == "billing.account":
                    label_key = "billing_account_id"
                else:
                    label_key = "resource_id"  # fallback

                metric_labels = {
                    label_key: resource_id,
                    "_service": service,
                    "_quota_name": quota['quotaId']
                }
                # значения метрик отправляются с заданными префиксами для удобства выборки
                metrics.extend([
                    {
                        "name": f"quota.{quota['quotaId']}_value",
                        "labels": {
                            **metric_labels,
                            "_quota_type": "value"
                        },
                        "value": quota["usage"]
                    },
                    {
                        "name": f"quota.{quota['quotaId']}_limit",
                        "labels": {
                            **metric_labels,
                            "_quota_type": "limit"
                        },
                        "value": quota["limit"]
                    }
                ])


def build_otlp_request(metrics: List[Dict], timestamp_ns: int) -> ExportMetricsServiceRequest:
    """Квоты — Gauge; пользовательские метки сохраняются в атрибутах точек."""
    request = ExportMetricsServiceRequest()
    scope_metrics = request.resource_metrics.add().scope_metrics.add()
    scope_metrics.scope.name = "yc-support-quota-monitoring"
    metrics_by_name = {}
    for metric in metrics:
        name = metric["name"]
        if name not in metrics_by_name:
            metrics_by_name[name] = scope_metrics.metrics.add(name=name)
        point = metrics_by_name[name].gauge.data_points.add(
            time_unix_nano=timestamp_ns,
            as_double=float(metric["value"]),
        )
        for key, value in metric["labels"].items():
            attribute = point.attributes.add(key=key)
            attribute.value.string_value = str(value)
    return request


def send_monium_data(metrics: List[Dict], headers: Dict):
    """Синхронная отправка OTLP/HTTP Protobuf до завершения вызова функции."""
    if not metrics:
        print("Нет метрик для отправки")
        return

    timestamp_ns = time.time_ns()
    for offset in range(0, len(metrics), METRICS_BATCH_SIZE):
        batch = metrics[offset:offset + METRICS_BATCH_SIZE]
        payload = build_otlp_request(batch, timestamp_ns)
        response = requests.post(
            API_ENDPOINTS["monium"],
            headers={
                "Authorization": f"Api-Key {os.environ['MONIUM_API_KEY']}",
                "Content-Type": "application/x-protobuf",
                "Accept": "application/x-protobuf",
                "x-monium-project": MONIUM_PROJECT,
                "x-monium-cluster": MONIUM_CLUSTER,
                "x-monium-service": MONIUM_SERVICE,
            },
            data=payload.SerializeToString(),
            timeout=30,
        )

        response.raise_for_status()
        result = ExportMetricsServiceResponse.FromString(response.content)
        if result.partial_success.rejected_data_points:
            raise RuntimeError(
                f"Monium отклонил {result.partial_success.rejected_data_points} точек: "
                f"{result.partial_success.error_message}"
            )
        if result.partial_success.error_message:
            print(f"Предупреждение Monium: {result.partial_success.error_message}")
    print(f"Метрики успешно отправлены в Monium: {len(metrics)}")


def collect_metrics(headers: Dict) -> List[Dict]:
    metrics = []

    # Обработка organizations
    organizations = list_api_items(API_ENDPOINTS["organizations"], "organizations", headers)

    # Получаем сервисы для организаций
    org_services = list_quota_services("organization-manager.organization", headers)

    process_quotas(organizations, "organization-manager.organization", org_services, metrics, headers)

    # Обработка clouds
    clouds = list_api_items(API_ENDPOINTS["clouds"], "clouds", headers)

    cloud_services = list_quota_services("resource-manager.cloud", headers)

    process_quotas(clouds, "resource-manager.cloud", cloud_services, metrics, headers)

    # Обработка billing accounts
    if 'BILLING_ID' in os.environ:
        # Получаем значения из переменной окружения и разбиваем по запятым
        billing_accounts = [bid.strip() for bid in os.environ['BILLING_ID'].split(',') if bid.strip()]
    else:
        # Если переменной нет, получаем данные через API
        billing_accounts = [acc["id"] for acc in list_api_items(
            API_ENDPOINTS["billing_accounts"], "billingAccounts", headers,
        )]
    billing_services = list_quota_services("billing.account", headers) if billing_accounts else []
    for acc_id in billing_accounts:
        process_quotas(
            [{"id": acc_id}],
            "billing.account",
            billing_services,
            metrics,
            headers
        )

    return metrics


def handler(event, context):
    """Точка входа в Cloud Functions."""
    iam_token = get_iam_token()
    if not iam_token:
        return {
            'statusCode': 500,
            'body': 'Ошибка получения IAM-токена'
        }

    headers = {"Authorization": f"Bearer {iam_token}"}
    try:
        metrics = collect_metrics(headers)
        send_monium_data(metrics, headers)
    except (requests.exceptions.RequestException, RuntimeError, DecodeError) as error:
        print(f"Ошибка сбора или отправки метрик в Monium: {error}")
        return {'statusCode': 500, 'body': str(error)}

    return {
        'statusCode': 200,
        'body': f'Метрики отправлены в Monium: {len(metrics)}'
    }
