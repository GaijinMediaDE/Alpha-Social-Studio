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


def tags_for(job, image_index, with_position=True):
    """Markierte Personen für ein Foto als JSON-Text (Instagram `user_tags`)."""
    result = []
    for tag in job.get("userTags", []):
        if tag.get("image", 0) != image_index or not tag.get("username"):
            continue
        entry = {"username": tag["username"]}
        if with_position:
            entry["x"] = float(tag.get("x", 0.5))
            entry["y"] = float(tag.get("y", 0.9))
        result.append(entry)
    return json.dumps(result[:20]) if result else None


def extras(job, use_tags):
    """Ort und Collab-Konten, wenn vorhanden."""
    params = {}
    if use_tags and job.get("locationID"):
        params["location_id"] = job["locationID"]
    if use_tags and job.get("collaborators"):
        params["collaborators"] = json.dumps(job["collaborators"][:3])
    return params


def publish(job, use_tags=True):
    account = job["igUserID"]
    caption = job.get("caption", "")
    urls = [f"https://raw.githubusercontent.com/{REPO}/{BRANCH}/{path}" for path in job["images"]]

    if job.get("kind") == "story":
        # Stories: ein Foto oder Video, ohne Text und Aufkleber (Instagram erlaubt sie nicht per Schnittstelle).
        is_video = bool(job.get("isVideo"))
        params = {"media_type": "STORIES", ("video_url" if is_video else "image_url"): urls[0]}
        container = call("POST", f"{account}/media", params)["id"]
        if is_video:
            wait_ready(container, tries=60, delay=10)
        else:
            wait_ready(container)
        return call("POST", f"{account}/media_publish", {"creation_id": container})["id"]

    if job.get("kind") == "reel":
        params = {
            "media_type": "REELS",
            "video_url": urls[0],
            "caption": caption,
            "share_to_feed": "true",
            **extras(job, use_tags),
        }
        tags = tags_for(job, 0, with_position=False) if use_tags else None
        if tags:
            params["user_tags"] = tags
        container = call("POST", f"{account}/media", params)["id"]
        wait_ready(container, tries=60, delay=10)
        return call("POST", f"{account}/media_publish", {"creation_id": container})["id"]

    if len(urls) == 1:
        params = {"image_url": urls[0], "caption": caption, **extras(job, use_tags)}
        tags = tags_for(job, 0) if use_tags else None
        if tags:
            params["user_tags"] = tags
        container = call("POST", f"{account}/media", params)["id"]
        wait_ready(container)
        return call("POST", f"{account}/media_publish", {"creation_id": container})["id"]

    children = []
    for index, url in enumerate(urls):
        params = {"image_url": url, "is_carousel_item": "true"}
        tags = tags_for(job, index) if use_tags else None
        if tags:
            params["user_tags"] = tags
        child = call("POST", f"{account}/media", params)["id"]
        wait_ready(child)
        children.append(child)

    parent = call("POST", f"{account}/media", {
        "media_type": "CAROUSEL",
        "children": ",".join(children),
        "caption": caption,
        **extras(job, use_tags),
    })["id"]
    wait_ready(parent)
    return call("POST", f"{account}/media_publish", {"creation_id": parent})["id"]


def has_tags(job):
    return bool(job.get("userTags") or job.get("locationID") or job.get("collaborators"))


def fallback_steps(job):
    """Abgespeckte Fassungen des Auftrags, von „fast alles“ bis „nichts“."""
    def variant(**keep):
        copy = dict(job)
        for key in ("userTags", "locationID", "collaborators"):
            if not keep.get(key):
                copy.pop(key, None)
        return copy

    steps = []
    has = lambda key: bool(job.get(key))
    if has("collaborators"):
        steps.append((variant(userTags=True, locationID=True), "Ohne Collab-Einladung"))
    if has("userTags"):
        steps.append((variant(locationID=True, collaborators=True), "Ohne Markierungen"))
    if has("userTags") and has("collaborators"):
        steps.append((variant(locationID=True), "Nur mit Ort"))
    if has("locationID"):
        steps.append((variant(userTags=True, collaborators=True), "Ohne Ort"))
    steps.append((variant(), "Ohne Ort und Markierungen"))
    return steps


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
            try:
                media_id = publish(job)
            except Exception as error:  # noqa: BLE001
                # Lehnt Instagram Ort, Markierungen oder Collab ab (z. B. „Invalid user id“), wird Schritt für
                # Schritt weniger mitgeschickt: lieber mit dem Teil veröffentlichen, der geht, als gar nicht.
                if not has_tags(job):
                    raise
                first_error = str(error)
                print(f"  Mit allen Angaben fehlgeschlagen ({first_error}), versuche es abgespeckt …")
                media_id = None
                for dropped, label in fallback_steps(job):
                    try:
                        media_id = publish(dropped)
                        job["warning"] = f"{label} veröffentlicht. Instagram meldete: {first_error[:300]}"
                        print(f"  geklappt: {label}")
                        break
                    except Exception as inner:  # noqa: BLE001
                        print(f"  {label}: {inner}")
                if media_id is None:
                    raise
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
