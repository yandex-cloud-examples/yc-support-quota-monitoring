# Мониторинг квот ресурсов в Monium

Cloud Function собирает лимиты и использование квот через Quota Manager и отправляет их напрямую в [Monium](https://yandex.cloud/ru/docs/monium/) по **OTLP/HTTP Protobuf**. Terraform создаёт функцию, таймер, сервисный аккаунт, права доступа и три дашборда.

## Как работает решение

1. Таймер вызывает функцию `quotamonitor` каждые 30 минут.
2. Для сбора квот функция получает IAM-токен из сервиса метаданных. Для отправки в Monium она использует `MONIUM_API_KEY` из Lockbox. По умолчанию Terraform выпускает ключ со scope `yc.monium.metrics.write` и через `output_to_lockbox` сохраняет его сразу в секрете.
3. Функция получает все страницы списка организаций, облаков, доступных сервисов и квот. Новые доступные облака попадают в мониторинг автоматически.
4. Использование и лимит каждой квоты отправляются как OTLP Gauge на `https://ingest.monium.yandex.cloud/otlp/v1/metrics`.
5. Метрики доступны в проекте `folder__<monitoring_folder_id>`, кластере `default`, сервисе `quota-monitor`. Проект каталога и шард создаются автоматически. Кластер и сервис можно изменить переменными Terraform.

Сохраняются имена `quota.<quotaId>_value` и `quota.<quotaId>_limit`, метки `_service`, `_quota_name`, `_quota_type` и идентификатор ресурса (`cloud_id`, `org_id` или `billing_account_id`). Метки передаются в атрибутах **точек данных**: произвольные ресурсные атрибуты Monium отбрасывает.

Отправка синхронная, пакетами до 1000 точек с общей временной меткой. Функция проверяет HTTP-ошибки и `partial_success.rejected_data_points` в ответе OTLP. Ошибка сбора или записи возвращает `statusCode: 500`, а не сообщение об успешной отправке. Пустая выборка не отправляется.

### Квоты платёжных аккаунтов

`monitoring_billing_account_id` принимает идентификаторы через запятую. Пустая строка отключает сбор этих квот. Функция запрашивает доступные сервисы для `billing.account`: если Quota Manager не возвращает их, дашборд Billing остаётся пустым, запрос к неподдерживаемому сервису `billing` не выполняется. Доступ сервисного аккаунта к нужным платёжным аккаунтам необходимо настроить отдельно.

При запуске Python-кода без переменной `BILLING_ID` аккаунты обнаруживаются через Billing API. Terraform всегда задаёт эту переменную.

## Требования

- [YC CLI](https://yandex.cloud/ru/docs/cli/quickstart), настроенный для нужной организации.
- Terraform 1.5 или новее (до 2.0) и [настройка провайдера Yandex Cloud](https://yandex.cloud/ru/docs/tutorials/infrastructure-management/terraform-quickstart).
- Учётная запись для Terraform с правами на создание сервисного аккаунта и Cloud Functions, назначение ролей в каталоге и организации, создание дашбордов. Для автоматического выпуска ключа нужны также права на создание API-ключа сервисного аккаунта, создание секрета и его версии в Lockbox и назначение прав на секрет. Для управления дашбордами используется `monium.dashboards.editor`; для их просмотра вместе с метриками — `monium.dashboards.viewer` и `monium.metrics.reader`.
- Python 3.12 для локальных проверок; Cloud Function использует среду `python312`.

Сервисный аккаунт функции получает:

| Роль | Область | Назначение |
| --- | --- | --- |
| `monium.metrics.writer` | Каталог размещения | Запись метрик в Monium |
| `lockbox.payloadViewer` | Секрет Monium в Lockbox | Получение API-ключа функцией |
| `quota-manager.viewer` | Организация | Чтение квот |
| `serverless.functions.invoker` | Функция | Вызов функции таймером |

Рекомендуется отдельный каталог для проекта. IAM bindings в примере управляют списками участников соответствующих ролей: учитывайте существующие назначения при проверке плана.

## Развёртывание

```sh
git clone https://github.com/yandex-cloud-examples/yc-support-quota-monitoring.git
cd yc-support-quota-monitoring
cp terraform.tfvars.example terraform.tfvars
```

Заполните `terraform.tfvars`:

```hcl
monitoring_folder_id          = "<идентификатор_каталога>"
monitoring_organization_id    = "<идентификатор_организации>"
monitoring_billing_account_id = "" # либо "<billing_id_1>,<billing_id_2>"
monium_cluster               = "default"
monium_service               = "quota-monitor"
```

Один экземпляр решения предназначен для одной организации. При необходимости увеличьте `execution_timeout` в `main.tf`: начальный ориентир — 60 секунд на 10 облаков; фактическое время зависит от числа сервисов, квот и страниц API.

Передайте авторизацию провайдеру через окружение:

```sh
export YC_TOKEN="$(yc iam create-token)"
terraform init
terraform fmt -check
terraform validate
terraform plan
terraform apply
```

Вместо IAM-токена можно использовать `YC_SERVICE_ACCOUNT_KEY_FILE` согласно документации провайдера. Не записывайте секреты в `provider.tf` или Git.

Terraform автоматически создаёт `quota-monitor.zip` с `index.py` и `requirements.txt`. Сборщик Cloud Functions устанавливает зависимости из `requirements.txt`. Хеш архива используется в `user_hash`, поэтому изменение кода или зависимостей создаёт новую версию функции. Ручная архивация не требуется.

После первого срабатывания таймера откройте [Monium](https://monium.yandex.cloud/), выберите проект `folder__<monitoring_folder_id>` и раздел **Дашборды**. Создаются:

- **Quota monitor (Clouds)** — выбор облака и сервиса Quota Manager.
- **Quota monitor (Billing)** — выбор платёжного аккаунта.
- **Quota monitor (Organization Manager)** — квоты Resource Manager и Organization Manager.

Пример запроса использования квот облака в Monium (подставьте свои идентификаторы и настройки кластера/сервиса):

```text
{project="folder__<monitoring_folder_id>", cluster="default", service="quota-monitor", name="quota.*", cloud_id="<cloud_id>", _quota_type="value"}
```

Для лимитов используйте `_quota_type="limit"`. `_service` обозначает исходный сервис Quota Manager, а `service` — сервис хранения метрик в Monium.

Инструкции по [созданию алертов](https://yandex.cloud/ru/docs/monium/operations/alert/create-alert) и [работе с дашбордами](https://yandex.cloud/ru/docs/monium/operations/dashboard/create) находятся в документации Monium. Расписание таймера меняется в `cron_expression` в `main.tf`.

### Логи и стоимость

Логи функции пишутся в `stdout`/`stderr`. Их доставку выполняет среда Cloud Functions через стандартную лог-группу каталога, как описано в [документации Cloud Functions](https://yandex.cloud/ru/docs/functions/concepts/logs). Они доступны в [Monium](https://monium.yandex.cloud/) в разделе **Логи** с селектором:

```text
{project="folder__<monitoring_folder_id>", cluster="default", service="default"}
```

Отдельного экспортёра логов в этом примере нет. Доступность логов в Monium сама по себе не означает смену канала доставки или тарификации: см. [миграцию логов](https://yandex.cloud/ru/docs/monium/logs/logging-migration).

Ресурсы тарифицируются по правилам [Cloud Functions](https://yandex.cloud/ru/docs/functions/pricing), [Monium](https://yandex.cloud/ru/docs/monium/pricing) и, при доставке логов через него, [Cloud Logging](https://yandex.cloud/ru/docs/logging/pricing).

## Обновление существующей установки

1. Сохраните существующий Terraform state и значения `monitoring_*`. Имена этих переменных и адреса ресурсов Terraform сохранены.
2. Обновите код и выполните `terraform init -upgrade`, затем `terraform plan`. Проверьте замену роли `monitoring.editor` на `monium.metrics.writer`, новую версию функции и обновление запросов дашбордов.
3. Примените план и проверьте поступление метрик после следующего вызова функции.
4. Перенесите собственные запросы и алерты на `project="folder__<folder_id>"`, `cluster="default"`, `service="quota-monitor"`, `name="quota.*"` (или выбранные значения кластера/сервиса).

Новые точки записываются в сервис `quota-monitor`; исторические точки старого сервиса `custom` автоматически не переносятся. Для просмотра старой истории используйте прежние запросы и соответствующий временной интервал. Изменение кластера или сервиса также меняет место записи новых точек.

Ресурс **`yandex_monitoring_dashboard` сохранён намеренно**: это поддерживаемый ресурс в [справочнике Terraform для Monium](https://yandex.cloud/ru/docs/monium/tf-ref). Переименовывать его в несуществующий `yandex_monium_dashboard` не нужно.

## Проверки

```sh
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m unittest discover -s tests -v
terraform init -backend=false
terraform fmt -check
terraform validate
```

Тесты без облачных учётных данных проверяют сбор страниц Quota Manager, формат OTLP Protobuf, сохранение имён и меток, пакетную отправку и обработку ошибок. Они не заменяют проверку `terraform plan` и поступления данных в целевом облаке.

## Документация, использованная при миграции

- [Особенности OTLP в Monium](https://yandex.cloud/ru/docs/monium/collector/otlp-protocol): endpoint, обязательные заголовки, Gauge и атрибуты точек. Метрики принимаются в **Protobuf**; OTLP JSON поддерживается только для логов и трейсов.
- [Аутентификация](https://yandex.cloud/ru/docs/monium/api-ref/authentication) и [роли](https://yandex.cloud/ru/docs/monium/security/).
- [Проекты, кластеры, сервисы и шарды](https://yandex.cloud/ru/docs/monium/concepts/configuration-model).
- [Язык запросов](https://yandex.cloud/ru/docs/monium/concepts/querying) и [справочник Terraform](https://yandex.cloud/ru/docs/monium/tf-ref).
- [QuotaLimit.ListServices](https://yandex.cloud/ru/docs/quota-manager/api-ref/QuotaLimit/listServices): параметр `resourceType` и пагинация.
