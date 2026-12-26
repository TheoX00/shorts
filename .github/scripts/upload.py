"""Uploads every queue/*.json that has no results/<name>.json yet.

Safety rules: only to the channel named in the job, never twice, never prints a secret.
"""
import glob, json, os, sys, time, urllib.error, urllib.parse, urllib.request

TOKEN = os.environ.get("TOKEN_URL", "https://oauth2.googleapis.com/token")
API = os.environ.get("API_BASE", "https://www.googleapis.com")
WAIT = float(os.environ.get("RETRY_WAIT", "5"))
CHUNK = 8 * 1024 * 1024
PRIVACY = ("private", "unlisted", "public")


class Fail(Exception):
    pass


def call(req, timeout=120):
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()


def reason(body):
    try:
        e = json.loads(body)
        if isinstance(e.get("error"), dict):
            d = e["error"].get("errors") or [{}]
            return f'{d[0].get("reason", "")}: {e["error"].get("message", "")}'
        return f'{e.get("error")}: {e.get("error_description", "")}'
    except ValueError:
        return "unreadable answer"


def access_token():
    raw = os.environ.get("YT_AUTH", "").strip()
    if not raw:
        raise Fail("The YT_AUTH secret is missing")
    try:
        a = json.loads(raw)
        form = {k: a[k] for k in ("client_id", "client_secret", "refresh_token")}
    except (ValueError, KeyError, TypeError):
        raise Fail("The YT_AUTH secret is not in the expected format")
    form["grant_type"] = "refresh_token"
    s, _, b = call(urllib.request.Request(TOKEN, urllib.parse.urlencode(form).encode()))
    if s != 200:
        raise Fail(f"Google refused the key ({s}) {reason(b)}")
    return json.loads(b)["access_token"]


def check_channel(tok, want):
    s, _, b = call(urllib.request.Request(API + "/youtube/v3/channels?part=snippet&mine=true", headers={"Authorization": "Bearer " + tok}))
    if s != 200:
        raise Fail(f"Could not read the channel ({s}) {reason(b)}")
    have = [(c["id"], c["snippet"]["title"]) for c in json.loads(b).get("items", [])]
    if want not in [c[0] for c in have]:
        raise Fail(f"Wrong channel: the key is for {have}, the job wants {want}")


def validate(job):
    for k in ("video", "title", "description", "channel_id", "privacy"):
        if not isinstance(job.get(k), str) or not job[k]:
            raise Fail(f"Job is missing {k}")
    if job["privacy"] not in PRIVACY:
        raise Fail("privacy must be private, unlisted or public")
    if len(job["title"]) > 100 or any(c in job["title"] + job["description"] for c in "<>"):
        raise Fail("Title is over 100 characters, or text has < or >")
    if len(job["description"].encode()) > 5000:
        raise Fail("Description is over 5000 bytes")
    root = os.path.realpath(".")
    p = os.path.realpath(job["video"])
    if not p.startswith(root + os.sep) or not p.endswith(".mp4") or not os.path.isfile(p):
        raise Fail("Video file not found")
    if job.get("publish_at") and job["privacy"] != "private":
        raise Fail("A scheduled video must be private")
    return p


def upload(tok, job, path):
    size = os.path.getsize(path)
    status = {"privacyStatus": job["privacy"], "selfDeclaredMadeForKids": False}
    if job.get("publish_at"):
        status["publishAt"] = job["publish_at"]
    body = {"snippet": {"title": job["title"], "description": job["description"], "tags": job.get("tags", []),
                        "categoryId": job.get("category", "20"), "defaultLanguage": "en", "defaultAudioLanguage": "en"},
            "status": status}
    parts = "snippet,status"
    if job.get("paid_promotion"):
        body["paidProductPlacementDetails"] = {"hasPaidProductPlacement": True}
        parts += ",paidProductPlacementDetails"
    s, h, b = call(urllib.request.Request(
        f"{API}/upload/youtube/v3/videos?uploadType=resumable&part={parts}", json.dumps(body).encode(),
        {"Authorization": "Bearer " + tok, "Content-Type": "application/json; charset=UTF-8",
         "X-Upload-Content-Length": str(size), "X-Upload-Content-Type": "video/mp4"}))
    if s != 200:
        raise Fail(f"YouTube refused the upload ({s}) {reason(b)}")
    url = {k.lower(): v for k, v in h.items()}["location"]
    pos = fails = 0
    ask = False
    with open(path, "rb") as f:
        while True:
            if ask:
                req = urllib.request.Request(url, b"", {"Content-Range": f"bytes */{size}"}, method="PUT")
            else:
                f.seek(pos)
                d = f.read(CHUNK)
                req = urllib.request.Request(url, d, {"Content-Type": "video/mp4", "Content-Range": f"bytes {pos}-{pos + len(d) - 1}/{size}"}, method="PUT")
            try:
                s, h, b = call(req, 300)
            except (urllib.error.URLError, OSError):
                s, h, b = 599, {}, b""
            if s in (200, 201):
                return json.loads(b)
            if s == 308:
                r = {k.lower(): v for k, v in h.items()}.get("range")
                new = int(r.rsplit("-", 1)[1]) + 1 if r else 0
                if new > pos:
                    fails = 0
                pos, ask = new, False
                if pos >= size:
                    ask = True
                    fails += 1
            elif s >= 500 or s == 429:
                fails += 1
                ask = True
            else:
                raise Fail(f"Upload stopped ({s}) {reason(b)}")
            if fails > 6:
                raise Fail("Upload kept failing. Check the channel before trying again")
            if fails:
                time.sleep(WAIT * 2 ** (fails - 1))


def main():
    os.makedirs("results", exist_ok=True)
    todo = [q for q in sorted(glob.glob("queue/*.json")) if not os.path.exists("results/" + os.path.basename(q))]
    if not todo:
        print("Nothing to upload")
        return 0
    bad = 0
    tok = None
    for q in todo:
        out = {"time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
        try:
            with open(q, encoding="utf-8") as f:
                job = json.load(f)
            path = validate(job)
            tok = tok or access_token()
            check_channel(tok, job["channel_id"])
            v = upload(tok, job, path)
            out.update(ok=True, id=v["id"], url="https://www.youtube.com/shorts/" + v["id"], privacy=v.get("status", {}).get("privacyStatus"))
        except Fail as e:
            bad += 1
            out.update(ok=False, error=str(e))
        except Exception as e:  # keep going with the next video
            bad += 1
            out.update(ok=False, error="Unexpected " + type(e).__name__)
        print(q, out)
        with open("results/" + os.path.basename(q), "w", encoding="utf-8") as f:
            json.dump(out, f, indent=1)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
