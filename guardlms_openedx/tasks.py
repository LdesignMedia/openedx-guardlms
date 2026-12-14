from contextlib import contextmanager
from datetime import timedelta
from celery import shared_task
from cryptography.fernet import InvalidToken
from django.conf import settings
from django.db import transaction
from django.utils import timezone
from .models import Connection
from .state import decrypt, encrypt
from .transport import DeliveryError, send, site_url


@contextmanager
def report_lock():
    # Held under a SQL row lock for the entire operation: safe across LMS/Studio/workers.
    # MySQL/PostgreSQL release this lock on process death; no lease can expire mid-report.
    with transaction.atomic():
        connection = Connection.objects.select_for_update().get(pk=Connection.current().pk)
        yield connection


def _request_sdk(payload, token):
    sdk = send("/api/integrations/sdk-key", payload, token).get("data")
    if not isinstance(sdk, dict):
        raise DeliveryError()
    return sdk


def refresh_sdk(credentials):
    """Authorize all configured browser origins independently of inventory delivery."""
    previous = credentials.get("sdk") or {}
    payload = {"siteurl": site_url(), "platform": "openedx", "origins": settings.GUARDLMS_BROWSER_ORIGINS,
               "action": "fetch" if previous.get("key") else "rotate"}
    sdk = _request_sdk(payload, credentials["token"])
    if (not sdk.get("key") and sdk.get("key_prefix") and previous.get("key")
            and sdk["key_prefix"] != previous["key"][:8]):
        sdk = _request_sdk(dict(payload, action="rotate"), credentials["token"])
    if not sdk.get("key") and previous.get("key"):
        sdk["key"] = previous["key"]
    credentials["sdk"] = sdk


def refresh_sdk_state(connection):
    """Update SDK state under the connection row lock."""
    try:
        credentials = decrypt(connection.credentials)
        refresh_sdk(credentials)
        connection.credentials = encrypt(credentials)
    except (DeliveryError, KeyError, ValueError, InvalidToken):
        connection.sdk_refresh_failed = True
        connection.sdk_next_attempt = timezone.now() + timedelta(minutes=5)
    else:
        connection.sdk_refresh_failed = False
        connection.sdk_next_attempt = timezone.now() + timedelta(days=1)


def push(force=False):
    from .inventory import collect
    with report_lock() as connection:
        if not connection.credentials or connection.site_url != site_url():
            return False
        if not force and connection.next_attempt and connection.next_attempt > timezone.now():
            return False
        try:
            credentials = decrypt(connection.credentials)
            payload = collect()
            result = send("/api/externalpush/openedx", payload, credentials["token"])
            receipt = result.get("data")
            if not isinstance(receipt, dict):
                raise DeliveryError()
            if receipt.get("stale") is True:
                raise DeliveryError(409)
            count = receipt.get("components_upserted")
            if receipt.get("stale") is not False or type(count) is not int or not 0 <= count <= 2147483647:
                raise DeliveryError()
            connection.last_success = timezone.now()
            connection.next_attempt = timezone.now() + timedelta(days=1)
            connection.failures = 0
            connection.last_error = ""
            connection.first_refused = None
            connection.component_count = count
            connection.save()
            return True
        except (DeliveryError, ValueError, RuntimeError, InvalidToken) as error:
            connection.failures += 1
            connection.next_attempt = timezone.now() + timedelta(seconds=min(3600, 60 * 2 ** min(connection.failures - 1, 6)))
            connection.last_error = str(error)[:255] if isinstance(error, DeliveryError) else "Inventory collection failed; inspect server configuration."
            if isinstance(error, DeliveryError) and error.status in (401, 403):
                connection.first_refused = connection.first_refused or timezone.now()
            connection.save()
            return False


@shared_task(name="guardlms_openedx.tasks.report_due", ignore_result=True)
def report_due():
    push()


@shared_task(name="guardlms_openedx.tasks.refresh_sdk_due", ignore_result=True)
def refresh_sdk_due(force=False):
    with report_lock() as connection:
        if not connection.credentials or connection.site_url != site_url():
            return
        if not force and connection.sdk_next_attempt and connection.sdk_next_attempt > timezone.now():
            return
        refresh_sdk_state(connection)
        connection.save(update_fields=["credentials", "sdk_next_attempt", "sdk_refresh_failed"])
