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


def media_url(path):
    return f"https://raw.githubusercontent.com/{REPO}/{BRANCH}/{path}"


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
    urls = [media_url(path) for path in job["images"]]

    if job.get("kind") == "story":
        # Stories: ein Foto oder Video, ohne Text und Aufkleber. Erwähnungen gehen, ohne Position.
        is_video = bool(job.get("isVideo"))
        params = {"media_type": "STORIES", ("video_url" if is_video else "image_url"): urls[0]}
        mentions = tags_for(job, 0, with_position=False)
        if mentions:
            params["user_tags"] = mentions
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


def probe(job, extra):
    """Legt testweise ein Medium an (wird nie veröffentlicht). Gibt die Fehlermeldung zurück oder None."""
    url = media_url(job["images"][0])
    if job.get("kind") == "reel":
        params = {"media_type": "REELS", "video_url": url, **extra}
    else:
        params = {"image_url": url, **extra}
    try:
        call("POST", f"{job['igUserID']}/media", params)
        return None
    except Exception as error:  # noqa: BLE001
        return str(error)


def find_rejected(job):
    """Prüft jedes markierte Konto und jede Collab-Einladung einzeln.

    Gibt (abgelehnte Markierungen, abgelehnte Collab-Konten) zurück.
    """
    # Klappt schon der Versuch ohne jedes Konto nicht, liegt das Problem woanders.
    if job.get("kind") == "story" or probe(job, {}) is not None:
        return [], []

    def rejected(extra):
        error = probe(job, extra)
        if error is None:
            return False
        if "limit" in error.lower():
            raise RuntimeError(error)
        time.sleep(2)  # zweiter Versuch, damit ein kurzer Aussetzer niemanden aussortiert
        return probe(job, extra) is not None

    bad_tags, bad_collaborators = [], []
    reel = job.get("kind") == "reel"
    names = dict.fromkeys(t["username"] for t in job.get("userTags", []) if t.get("username"))
    try:
        for name in names:
            tag = {"username": name} if reel else {"username": name, "x": 0.5, "y": 0.5}
            if rejected({"user_tags": json.dumps([tag])}):
                bad_tags.append(name)
                print(f"  @{name} lässt sich nicht markieren.")
        for name in job.get("collaborators", [])[:3]:
            if rejected({"collaborators": json.dumps([name])}):
                bad_collaborators.append(name)
                print(f"  @{name} lässt sich nicht als Collab einladen.")
    except RuntimeError as error:
        print(f"  Prüfung abgebrochen: {error}")
    return bad_tags, bad_collaborators


def without(job, bad_tags, bad_collaborators):
    """Der Auftrag ohne die abgelehnten Konten."""
    copy = dict(job)
    copy["userTags"] = [t for t in job.get("userTags", []) if t.get("username") not in bad_tags]
    copy["collaborators"] = [n for n in job.get("collaborators", []) if n not in bad_collaborators]
    return copy


def rejection_text(bad_tags, bad_collaborators):
    parts = []
    if bad_tags:
        parts.append("Nicht markiert: " + ", ".join("@" + n for n in bad_tags) + ".")
    if bad_collaborators:
        parts.append("Nicht als Collab eingeladen: " + ", ".join("@" + n for n in bad_collaborators) + ".")
    parts.append("Instagram hat diese Konten abgelehnt (privat, umbenannt, falsch geschrieben oder Markieren nicht erlaubt).")
    return " ".join(parts)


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


def publish_with_fallback(job):
    """Veröffentlicht den Beitrag; lehnt Instagram etwas ab, wird nur so viel weggelassen wie nötig."""
    try:
        return publish(job)
    except Exception as error:  # noqa: BLE001
        if not has_tags(job):
            raise
        first_error = str(error)

    print(f"  Mit allen Angaben fehlgeschlagen ({first_error}), prüfe die Konten einzeln …")
    notes = ""
    reduced = job
    bad_tags, bad_collaborators = find_rejected(job)
    if bad_tags or bad_collaborators:
        reduced = without(job, bad_tags, bad_collaborators)
        notes = rejection_text(bad_tags, bad_collaborators)
        job["rejectedUsers"] = list(dict.fromkeys(bad_tags + bad_collaborators))
        try:
            media_id = publish(reduced)
            job["warning"] = notes
            return media_id
        except Exception as error:  # noqa: BLE001
            print(f"  Ohne diese Konten: {error}")

    # Liegt es nicht (nur) an einzelnen Konten, wird Schritt für Schritt weniger mitgeschickt:
    # lieber mit dem Teil veröffentlichen, der geht, als gar nicht.
    last_error = None
    for dropped, label in fallback_steps(reduced):
        try:
            media_id = publish(dropped)
            job["warning"] = f"{label} veröffentlicht. Instagram meldete: {first_error[:300]} {notes}".strip()
            print(f"  geklappt: {label}")
            return media_id
        except Exception as error:  # noqa: BLE001
            last_error = error
            print(f"  {label}: {error}")
    raise last_error or RuntimeError(first_error)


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
            media_id = publish_with_fallback(job)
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
