#!/usr/bin/env python3
"""Veröffentlicht fällige Instagram-Beiträge aus dem Ordner queue/.

Jeder Auftrag ist eine JSON-Datei in queue/. Fällige Aufträge (Status "pending",
Zeitpunkt erreicht) werden über die Instagram-Schnittstelle veröffentlicht.
Der Zugangsschlüssel kommt aus dem GitHub-Secret IG_TOKEN und wird nie ausgegeben.
"""
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

API = "https://graph.facebook.com/v25.0"
TOKEN = os.environ.get("IG_TOKEN", "")
REPO = os.environ.get("GITHUB_REPOSITORY", "")
BRANCH = os.environ.get("QUEUE_BRANCH", "main")
MAX_ATTEMPTS = 3


def call(method, path, params):
    params = dict(params)
    params["access_token"] = TOKEN
    encoded = urllib.parse.urlencode(params)
    url = f"{API}/{path}"
    body = None
    if method == "GET":
        url += "?" + encoded
    else:
        body = encoded.encode()

    request = urllib.request.Request(url, data=body, method=method)
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        raw = error.read().decode(errors="replace")
        try:
            message = json.loads(raw)["error"]["message"]
        except Exception:
            message = raw[:300]
        raise RuntimeError(message)


def wait_ready(container_id, tries=12, delay=5):
    """Wartet, bis Instagram das Medium verarbeitet hat."""
    for _ in range(tries):
        status = call("GET", container_id, {"fields": "status_code"}).get("status_code")
        if status == "FINISHED":
            return
        if status in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"Instagram meldet den Status {status} für das Medium.")
        time.sleep(delay)
    raise RuntimeError("Instagram hat das Medium nicht rechtzeitig verarbeitet.")


def publish(job):
    account = job["igUserID"]
    caption = job.get("caption", "")
    urls = [f"https://raw.githubusercontent.com/{REPO}/{BRANCH}/{path}" for path in job["images"]]

    if job.get("kind") == "reel":
        container = call("POST", f"{account}/media", {
            "media_type": "REELS",
            "video_url": urls[0],
            "caption": caption,
            "share_to_feed": "true",
        })["id"]
        wait_ready(container, tries=60, delay=10)
        return call("POST", f"{account}/media_publish", {"creation_id": container})["id"]

    if len(urls) == 1:
        container = call("POST", f"{account}/media", {"image_url": urls[0], "caption": caption})["id"]
        wait_ready(container)
        return call("POST", f"{account}/media_publish", {"creation_id": container})["id"]

    children = []
    for url in urls:
        child = call("POST", f"{account}/media", {"image_url": url, "is_carousel_item": "true"})["id"]
        wait_ready(child)
        children.append(child)

    parent = call("POST", f"{account}/media", {
        "media_type": "CAROUSEL",
        "children": ",".join(children),
        "caption": caption,
    })["id"]
    wait_ready(parent)
    return call("POST", f"{account}/media_publish", {"creation_id": parent})["id"]


def parse_time(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def main():
    if not TOKEN:
        print("Das Secret IG_TOKEN fehlt.")
        return 1

    now = datetime.now(timezone.utc)
    published = 0

    for path in sorted(Path("queue").glob("*.json")):
        job = json.loads(path.read_text(encoding="utf-8"))
        if job.get("status") != "pending":
            continue
        if parse_time(job["publishAt"]) > now:
            continue

        print(f"Veröffentliche {path.name} …")
        try:
            media_id = publish(job)
            job["status"] = "published"
            job["mediaID"] = media_id
            job["publishedAt"] = now.strftime("%Y-%m-%dT%H:%M:%SZ")
            job.pop("error", None)
            for image in job["images"]:
                Path(image).unlink(missing_ok=True)
            published += 1
            print("  erledigt.")
        except Exception as error:  # noqa: BLE001
            job["attempts"] = job.get("attempts", 0) + 1
            job["error"] = str(error)[:500]
            if job["attempts"] >= MAX_ATTEMPTS:
                job["status"] = "failed"
            print(f"  Fehler (Versuch {job['attempts']}): {job['error']}")

        path.write_text(json.dumps(job, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"Fertig, {published} Beitrag/Beiträge veröffentlicht.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
