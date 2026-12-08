#!/usr/bin/env python3
"""Tespit Adventskalender 2026: the door message (app 1.1.25, Esat 08.12.2026: „ca 15 min nach Adventstür da eine
benachrichtung kommt mit das ein neues tür offen ist und man sich beeilen soll bevor es ein anderer einlöst“).

About 15 minutes after today's door was published, one message per app language goes through Firebase Cloud Messaging
(project `tespit-social`) to the topic `advent-2026-<language>`; the app listens to its language's topic only while its
switch is on. No device list here: Google keeps who listens to a topic. The text is advent/push_texts.json, the message
carries `tespit_open = advent`, which opens the calendar.

advent/push/2026-12-DD.json remembers when the door was first seen here and which topics got their message, so a run
every 4 minutes sends each message once. A door first seen more than two hours after it opened gets no message any more
(its code is most likely gone).

  advent_push.py              send today's message when due (Actions, after advent_publish.py)
  advent_push.py --test de    send a test message to `advent-test-de` now (debug builds listen to it), no marker
  advent_push.py --dry-run    print what would be sent for German, send nothing (no secret needed)

Secret FCM_SERVICE_ACCOUNT: the JSON key of a service account of the Firebase project with the right to send messages.
Without it nothing is sent.
"""
import base64, datetime, json, os, sys, time, urllib.error, urllib.parse, urllib.request
from zoneinfo import ZoneInfo

YEAR = 2026
BERLIN = ZoneInfo("Europe/Berlin")
ROOT = os.path.dirname(os.path.abspath(__file__))
DELAY = datetime.timedelta(minutes=15)
# The run sees a door at most 4 minutes after publishing it (one loop); a door seen later was published late.
LOOP = datetime.timedelta(minutes=4)
TOO_LATE = datetime.timedelta(hours=2)
TTL_SECONDS = 6 * 3600
MAX_ATTEMPTS = 5
SCOPE = "https://www.googleapis.com/auth/firebase.messaging"


def texts() -> dict:
    with open(f"{ROOT}/advent/push_texts.json") as f:
        return json.load(f)["texts"]


def topic(language: str, test: bool = False) -> str:
    return (f"advent-test-{language}" if test else f"advent-{YEAR}-{language}")


def message(language: str, text: dict, day: int, test: bool = False) -> dict:
    """One FCM HTTP v1 message: a notification both platforms show themselves in the background, and the data that
    opens the calendar on a tap."""
    return {
        "topic": topic(language, test),
        "notification": {"title": text["title"].replace("{n}", str(day)), "body": text["body"]},
        "data": {"tespit_open": "advent", "day": str(day)},
        "android": {
            "priority": "high",
            "ttl": f"{TTL_SECONDS}s",
            "notification": {"channel_id": "tespit.advent", "tag": "advent", "icon": "notice_glyph_star"},
        },
        "apns": {
            "headers": {"apns-priority": "10", "apns-expiration": str(int(time.time()) + TTL_SECONDS)},
            "payload": {"aps": {"sound": "default", "thread-id": "advent"}},
        },
    }


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def access_token(account: dict) -> str:
    """OAuth 2.0 for a service account: a JWT signed with its key, exchanged at Google for an hour's token."""
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding

    now = int(time.time())
    header = b64url(json.dumps({"alg": "RS256", "typ": "JWT"}).encode())
    claims = b64url(json.dumps({
        "iss": account["client_email"], "scope": SCOPE, "aud": account.get("token_uri", "https://oauth2.googleapis.com/token"),
        "iat": now, "exp": now + 3600,
    }).encode())
    key = serialization.load_pem_private_key(account["private_key"].encode(), password=None)
    signature = key.sign(f"{header}.{claims}".encode(), padding.PKCS1v15(), hashes.SHA256())
    assertion = f"{header}.{claims}.{b64url(signature)}"
    body = urllib.parse.urlencode({"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": assertion}).encode()
    request = urllib.request.Request(account.get("token_uri", "https://oauth2.googleapis.com/token"), data=body,
                                     headers={"Content-Type": "application/x-www-form-urlencoded"})
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)["access_token"]


def send(project: str, token: str, payload: dict) -> bool:
    request = urllib.request.Request(
        f"https://fcm.googleapis.com/v1/projects/{project}/messages:send",
        data=json.dumps({"message": payload}).encode(),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json; charset=utf-8"},
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return 200 <= response.status < 300
    except urllib.error.HTTPError as error:
        detail = error.read().decode(errors="replace")[:300]
        print(f"::warning::{payload['topic']}: HTTP {error.code} {detail}")
    except urllib.error.URLError as error:
        print(f"::warning::{payload['topic']}: {error.reason}")
    return False


def account() -> dict | None:
    raw = (os.environ.get("FCM_SERVICE_ACCOUNT") or "").strip()
    if not raw:
        return None
    data = json.loads(raw)
    if not data.get("client_email") or not data.get("private_key") or not data.get("project_id"):
        raise SystemExit("::error::FCM_SERVICE_ACCOUNT is not a service account key")
    return data


def due(opened: datetime.datetime, first_seen: datetime.datetime) -> datetime.datetime:
    """15 minutes after the door opened; after a late publication 15 minutes after it was published."""
    return max(opened, first_seen - LOOP) + DELAY


def read(path: str) -> dict:
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def write(path: str, data: dict) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        json.dump(data, f, indent=1, sort_keys=True)
        f.write("\n")


def run(now: datetime.datetime, root: str = ROOT, sender=None) -> int:
    """Today's message when due. [sender] (topic payloads -> bool) stands in for FCM in checks."""
    if not (now.year == YEAR and now.month == 12 and 1 <= now.day <= 24):
        print("outside the calendar")
        return 0
    day = now.day
    door = read(f"{root}/advent/{YEAR}/door-{day:02d}.json")
    if not door.get("openedAt"):
        print(f"door {day} not open yet")
        return 0
    opened = datetime.datetime.fromisoformat(door["openedAt"])
    marker_path = f"{root}/advent/push/{YEAR}-12-{day:02d}.json"
    marker = read(marker_path)
    if not marker.get("firstSeen"):
        marker = {"day": day, "firstSeen": now.isoformat(timespec="seconds"), "sent": [], "attempts": 0}
        write(marker_path, marker)
    if marker.get("done") or marker.get("skipped"):
        print(f"door {day}: message already handled")
        return 0
    first_seen = datetime.datetime.fromisoformat(marker["firstSeen"])
    when = due(opened, first_seen)
    if now < when:
        print(f"door {day}: message not due yet")
        return 0
    if now > max(opened, first_seen) + TOO_LATE:
        marker["skipped"] = "late"
        write(marker_path, marker)
        print(f"door {day}: too late for a message")
        return 0
    if sender is None:
        service = account()
        if service is None:
            print("no FCM_SERVICE_ACCOUNT: no door message")
            return 0
        token = access_token(service)
        sender = lambda payload: send(service["project_id"], token, payload)
    done = set(marker.get("sent", []))
    for language, text in sorted(texts().items()):
        payload = message(language, text, day)
        if payload["topic"] in done:
            continue
        if sender(payload):
            done.add(payload["topic"])
    marker["sent"] = sorted(done)
    marker["attempts"] = marker.get("attempts", 0) + 1
    if len(done) == len(texts()) or marker["attempts"] >= MAX_ATTEMPTS:
        marker["done"] = now.isoformat(timespec="seconds")
    write(marker_path, marker)
    print(f"door {day}: message to {len(done)} of {len(texts())} languages")
    return 0


def main() -> int:
    now = datetime.datetime.now(BERLIN).replace(microsecond=0)
    if "--dry-run" in sys.argv:
        print(json.dumps(message("de", texts()["de"], now.day if now.month == 12 else 1), ensure_ascii=False, indent=1))
        return 0
    if "--test" in sys.argv:
        language = sys.argv[sys.argv.index("--test") + 1] if len(sys.argv) > sys.argv.index("--test") + 1 else "de"
        language = language if language in texts() else "de"
        service = account()
        if service is None:
            print("::error::no FCM_SERVICE_ACCOUNT")
            return 1
        token = access_token(service)
        ok = send(service["project_id"], token, message(language, texts()[language], now.day if now.month == 12 else 1, test=True))
        print(f"test message to {topic(language, True)}: {'sent' if ok else 'FAILED'}")
        return 0 if ok else 1
    return run(now)


if __name__ == "__main__":
    sys.exit(main())
