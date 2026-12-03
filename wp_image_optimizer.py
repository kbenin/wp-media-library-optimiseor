#!/usr/bin/env python3
"""
WordPress Media Library optimizer
---------------------------------
Converts every image in your WordPress Media Library to WebP and gives it an
AI-written title and alt text.

It works in two steps so nothing changes on your site until you've checked it:

  1. plan   - downloads each image, converts it to WebP on your computer,
              asks AI for a title + alt text, and writes everything to
              review.csv. NOTHING is changed on your site.
  2. apply  - reads review.csv (including any edits you made) and uploads
              the WebP files with their title + alt text.

Both steps can be stopped and re-run safely. Finished images are skipped.

Usage:
  python wp_image_optimizer.py plan --limit 5     # try 5 images first
  python wp_image_optimizer.py plan               # all images
  python wp_image_optimizer.py apply --limit 5    # upload 5 first, check site
  python wp_image_optimizer.py apply              # upload the rest

Settings are read from a .env file next to this script (see README.md).
"""

import argparse
import base64
import csv
import io
import json
import os
import re
import sys
import time
from pathlib import Path

import requests
from PIL import Image, ImageOps

# --------------------------------------------------------------------------
# Settings
# --------------------------------------------------------------------------

HERE = Path(__file__).resolve().parent
WORK_DIR = HERE / "work"            # converted .webp files go here
REVIEW_CSV = HERE / "review.csv"    # the plan you review / edit

CSV_FIELDS = [
    "id", "status", "action", "original_url", "original_mime",
    "new_filename", "title", "alt_text", "webp_file",
    "original_kb", "webp_kb", "new_id", "new_url", "note",
]

# Formats we can't (or shouldn't) convert to WebP.
SKIP_MIMES = {"image/svg+xml", "image/gif"}  # SVG = vector, GIF = may be animated


def load_env():
    """Read KEY=VALUE lines from .env into os.environ (no extra library)."""
    # Windows often saves ".env" as ".env.txt" without showing it - accept both.
    env_file = next((p for p in (HERE / ".env", HERE / ".env.txt", HERE / "env.txt",
                                 HERE / "env") if p.is_file()), None)
    if env_file is None:
        found = ", ".join(sorted(p.name for p in HERE.iterdir())) or "(nothing)"
        sys.exit(
            f"Can't find the settings file. It must be called .env and be in:\n  {HERE}\n"
            f"Files in that folder right now: {found}\n"
            "Make a copy of .env.example, rename the copy to .env, and fill it in."
        )
    print(f"Using settings from: {env_file.name}")
    # utf-8-sig ignores the invisible marker some editors add to the start of a file
    for line in env_file.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip()
        if value[:1] in ('"', "'") and value[0] in value[1:]:
            value = value[1:value.index(value[0], 1)]       # "quoted value"  # note
        else:
            value = re.split(r"\s+#", value, maxsplit=1)[0].strip()  # value   # note
        os.environ.setdefault(key.strip(), value)


def setting(name, default=None, required=False):
    value = os.environ.get(name, default)
    if required and not value:
        sys.exit(f"Missing setting {name}. Add it to your .env file (see README.md).")
    return value


# --------------------------------------------------------------------------
# WordPress REST API
# --------------------------------------------------------------------------

def explain_login_error(r):
    """Turn WordPress's login error into a plain-English fix."""
    try:
        code = r.json().get("code", "")
        message = re.sub(r"<[^>]+>", "", r.json().get("message", ""))
    except ValueError:
        code, message = "", ""
    header = f"WordPress refused the login ({r.status_code}"
    header += f", code: {code})." if code else ")."
    if not code and "basic" in r.headers.get("WWW-Authenticate", "").lower():
        return (header + "\n\nYour staging site has an extra password box in front of it "
                "(server-level protection), which blocks the script.\n"
                "Fix: ask your host or developer to turn off that password protection while "
                "you run this, or to allow /wp-json/ through it.")
    tips = {
        "incorrect_password": "The Application Password is wrong. Make sure you used the "
            "Application Password from Users > Profile (not your normal login password), "
            "copied in full. If unsure, create a new one and paste it again.",
        "invalid_username": "WordPress doesn't recognise WP_USER. Use your login username "
            "exactly as shown in Users > Profile > Username.",
        "invalid_email": "WordPress doesn't recognise that email. Try your login username in WP_USER instead.",
        "application_passwords_disabled": "Application Passwords are turned off on this site, "
            "usually by a security plugin (Wordfence, iThemes/Solid Security, etc.) or the host. "
            "Enable them in that plugin's settings.",
        "rest_not_logged_in": "Your login details never reached WordPress. The web server is "
            "removing them. Fix: add this line at the top of the .htaccess file in the site's "
            "root folder (or ask your host to 'pass the Authorization header to PHP'):\n"
            "  SetEnvIf Authorization \"(.*)\" HTTP_AUTHORIZATION=$1\n"
            "A security plugin blocking the REST API can also cause this.",
    }
    tip = tips.get(code, "Check WP_USER and WP_APP_PASSWORD in .env. See README > Troubleshooting.")
    extra = f"\nWordPress's message: {message}" if message else ""
    return f"{header}{extra}\n\n{tip}"


class WordPress:
    def __init__(self, site_url, user, app_password):
        self.api = site_url.rstrip("/") + "/wp-json/wp/v2"
        self.session = requests.Session()
        pw = app_password.replace(" ", "")
        self.session.auth = (user, pw)
        self.session.headers["User-Agent"] = "wp-image-optimizer/1.0"
        # Backup copy of the login in a custom header, for hosts that strip the
        # normal Authorization header. Read by the small helper plugin in README.
        self.session.headers["X-WP-Auth"] = base64.b64encode(f"{user}:{pw}".encode()).decode()

    def _request(self, method, url, **kwargs):
        for attempt in range(4):
            try:
                r = self.session.request(method, url, timeout=120, **kwargs)
            except requests.RequestException as e:
                if attempt == 3:
                    raise
                print(f"    network error ({e}), retrying...")
                time.sleep(2 ** attempt)
                continue
            if r.status_code in (429, 500, 502, 503, 504) and attempt < 3:
                time.sleep(2 ** attempt)
                continue
            if r.status_code in (401, 403) and "/users/me" in url:
                sys.exit(explain_login_error(r))
            if not r.ok:
                raise RuntimeError(f"{method} {url} -> {r.status_code}: {r.text[:300]}")
            return r

    def check_login(self):
        r = self._request("GET", f"{self.api}/users/me",
                          params={"context": "edit", "_nocache": int(time.time())},
                          headers={"Cache-Control": "no-cache"})
        return r.json().get("name", "?")

    def list_images(self):
        page = 1
        while True:
            r = self._request("GET", f"{self.api}/media", params={
                "media_type": "image", "per_page": 100, "page": page,
                "context": "edit", "orderby": "id", "order": "asc",
            })
            for item in r.json():
                yield item
            if page >= int(r.headers.get("X-WP-TotalPages", 1)):
                break
            page += 1

    def download(self, url):
        r = self._request("GET", url)
        return r.content

    def upload(self, filename, data, mime):
        r = self._request("POST", f"{self.api}/media", data=data, headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Content-Type": mime,
        })
        return r.json()

    def update(self, media_id, title, alt_text):
        r = self._request("POST", f"{self.api}/media/{media_id}",
                          json={"title": title, "alt_text": alt_text})
        return r.json()


# --------------------------------------------------------------------------
# Image conversion
# --------------------------------------------------------------------------

def to_webp(raw, quality, max_width):
    img = Image.open(io.BytesIO(raw))
    img = ImageOps.exif_transpose(img)  # keep phone photos the right way up
    if img.mode not in ("RGB", "RGBA"):
        img = img.convert("RGBA" if "transparency" in img.info or img.mode in ("LA", "P") else "RGB")
    if max_width and img.width > max_width:
        h = round(img.height * max_width / img.width)
        img = img.resize((max_width, h), Image.LANCZOS)
    out = io.BytesIO()
    img.save(out, "WEBP", quality=quality, method=6)
    return out.getvalue(), img


def preview_for_ai(img):
    """Small JPEG copy for the AI (cheaper and faster than the full image)."""
    small = img.copy()
    small.thumbnail((1024, 1024))
    if small.mode != "RGB":
        bg = Image.new("RGB", small.size, (255, 255, 255))
        bg.paste(small, mask=small.split()[-1] if small.mode == "RGBA" else None)
        small = bg
    out = io.BytesIO()
    small.save(out, "JPEG", quality=80)
    return base64.b64encode(out.getvalue()).decode()


def slugify(text, max_len=60):
    text = text.lower()
    text = re.sub(r"[^a-z0-9]+", "-", text).strip("-")
    if len(text) > max_len and "-in-" in text:    # too long: drop "in <location>" first
        shorter = text[:text.rfind("-in-")]
        if len(shorter) <= max_len:
            return shorter
    if len(text) > max_len:                       # cut at a whole word, not mid-word
        cut = text[:max_len + 1]
        text = cut[:cut.rfind("-")] if "-" in cut else text[:max_len]
        text = re.sub(r"-(in|and|with|of|the|on|for|at)$", "", text)
    return text.strip("-") or "image"


# --------------------------------------------------------------------------
# AI title + alt text
# --------------------------------------------------------------------------

PROMPT = """You are an SEO and web-accessibility specialist writing image metadata
for a WordPress website. Follow Google's image SEO guidelines and WCAG alt text
best practice.

About the website: {context}
Main SEO keywords for this site: {keywords}
Location for local SEO: {location}
Original file name: {filename}
(The file name is only a weak hint and is often meaningless, e.g. "placeholder",
"IMG_1234", "image-2", "scaled". Describe what you actually SEE in the image.)

Look at the image and return ONLY a JSON object, no other text:
{{"title": "...", "alt_text": "..."}}

TITLE rules (used for the media title and the SEO-friendly file name):
- 3 to 8 words, max 60 characters, Title Case.
- Lead with the most relevant keyword phrase that truly matches the image
  (e.g. "Bespoke Oak Media Wall", "Composite Decking Installation").
- Location: {location_rule}
- Must be unique and specific to THIS image, not a generic label.
- These titles are ALREADY USED on other images. Do not repeat them or make
  near-copies; pick different wording that fits this image's details:
{used_titles}

ALT TEXT rules (read aloud by screen readers and used by Google):
- One natural sentence, 80 to 125 characters, describing exactly what is shown:
  the main subject, material, colour, style and setting.
- Include ONE relevant keyword phrase from the list only if it truly describes
  the image. Never list or repeat keywords (no keyword stuffing).
- Never mention a specific town, and don't claim facts you can't see. Only
  mention the location in the alt text if the location rule above allows it.
- Don't start with "Image of", "Picture of", "Photo of" or "A photo showing".
- No marketing fluff ("stunning", "amazing", "best"). Describe, don't sell.
- If the image contains important readable text (like a sign or logo), include it.

General:
- The title and the alt text must describe the SAME thing. If the image is a
  logo or badge of another company or organisation (e.g. Google, a council
  scheme), name THAT brand - never call it this website's logo.
- Never use the words "placeholder", "image", "photo", "picture" or file-name
  words like "scaled" or "IMG".
- Write in {language}, with correct spelling for that language.
"""


_JUNK_START = re.compile(
    r"^\s*(?:(?:placeholder|image|photo|picture|img)\b(?:\s+(?:of|showing))?[\s:,\-–—]*)+",
    re.I)


def clean_text(text):
    """Remove junk like 'Placeholder:' or 'Image of' from the start."""
    cleaned = _JUNK_START.sub("", text).strip()
    if not cleaned:
        return text.strip()
    return cleaned[0].upper() + cleaned[1:]


class DailyLimitReached(Exception):
    """The free AI quota for today is used up. Progress is saved; run again later."""


class AltTextWriter:
    """
    Two free AI options:
      ollama - runs on your own computer. 100% free, no account, no limits.
      gemini - Google's free tier (API key from aistudio.google.com, no card).
               Has daily limits; the script stops cleanly and you re-run later.
    """

    def __init__(self, provider, model, context, language, api_key=None,
                 ollama_url="http://localhost:11434", delay=0.0,
                 keywords="", location=""):
        self.provider = provider
        self.model = model
        self.context = context
        self.language = language
        self.keywords = keywords or "(none given - use words that match the site)"
        self.location = location or "(none given - don't mention a location)"
        self.api_key = api_key
        self.ollama_url = ollama_url.rstrip("/")
        self.delay = delay
        self.gemini_api = os.environ.get(
            "GEMINI_API_BASE", "https://generativelanguage.googleapis.com/v1beta")

    def _ask_ollama(self, prompt, image_b64):
        r = requests.post(f"{self.ollama_url}/api/chat", timeout=600, json={
            "model": self.model,
            "stream": False,
            "format": "json",
            "options": {"temperature": 0.3},
            "messages": [{"role": "user", "content": prompt, "images": [image_b64]}],
        })
        if r.status_code == 404:
            sys.exit(f"Ollama doesn't have the model '{self.model}'. Run:  ollama pull {self.model}")
        r.raise_for_status()
        return r.json()["message"]["content"]

    def _ask_gemini(self, prompt, image_b64):
        url = f"{self.gemini_api}/models/{self.model}:generateContent"
        body = {
            "contents": [{"parts": [
                {"inline_data": {"mime_type": "image/jpeg", "data": image_b64}},
                {"text": prompt},
            ]}],
            "generationConfig": {"temperature": 0.3, "responseMimeType": "application/json"},
        }
        for wait in (65, 65, None):  # per-minute limit: wait and retry twice
            r = requests.post(url, params={"key": self.api_key}, json=body, timeout=120)
            if r.status_code != 429:
                break
            if wait is None:
                raise DailyLimitReached()
            print(f"    Gemini rate limit hit, waiting {wait}s...")
            time.sleep(wait)
        if r.status_code in (400, 403) and "API key" in r.text:
            sys.exit("Gemini rejected the API key. Check GEMINI_API_KEY in .env.")
        if r.status_code == 404:
            sys.exit(f"Gemini model '{self.model}' not found. Check GEMINI_MODEL in .env "
                     "(see the free models list in Google AI Studio).")
        r.raise_for_status()
        parts = r.json()["candidates"][0]["content"]["parts"]
        return "".join(p.get("text", "") for p in parts)

    def write(self, img, filename, used_titles=(), allow_location=False):
        if allow_location and not self.location.startswith("("):
            rule = f'you may end the title with "in {self.location}" if it reads naturally.'
        else:
            rule = "do NOT mention any location in the title or alt text for this image."
        used = "\n".join(f"  - {t}" for t in list(used_titles)[-40:]) or "  (none yet)"
        prompt = PROMPT.format(context=self.context, filename=filename, language=self.language,
                               keywords=self.keywords, location=self.location,
                               location_rule=rule, used_titles=used)
        image_b64 = preview_for_ai(img)
        taken = {t.strip().lower() for t in used_titles}
        last_error = None
        dup_tries = 0
        for attempt in range(5):
            try:
                if self.delay:
                    time.sleep(self.delay)
                if self.provider == "gemini":
                    text = self._ask_gemini(prompt, image_b64)
                else:
                    text = self._ask_ollama(prompt, image_b64)
                data = json.loads(re.search(r"\{.*\}", text, re.S).group(0))
                title = str(data.get("title", "")).strip().strip(".")
                alt = str(data.get("alt_text", "")).strip()
                if title and alt:
                    title, alt = clean_text(title), clean_text(alt)[:200]
                    if title.lower() not in taken or dup_tries >= 2:
                        return title, alt, title.lower() in taken
                    dup_tries += 1
                    prompt += (f'\n\nIMPORTANT: the title "{title}" is already used on another '
                               "image. Write a different, more specific title based on details "
                               "only this image has.")
                    continue
                last_error = "AI returned an empty title or alt text"
            except DailyLimitReached:
                raise
            except requests.ConnectionError:
                if self.provider == "ollama":
                    sys.exit("Can't reach Ollama. Make sure the Ollama app is running "
                             f"(it should be listening on {self.ollama_url}).")
                last_error = "network error"
            except Exception as e:  # bad JSON, temporary server error, etc.
                last_error = e
            time.sleep(3 * (attempt + 1))
        raise RuntimeError(f"AI failed: {last_error}")


# --------------------------------------------------------------------------
# CSV helpers (saved after every image, so you can stop any time)
# --------------------------------------------------------------------------

def read_rows():
    if not REVIEW_CSV.exists():
        return []
    with REVIEW_CSV.open(newline="", encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def save_rows(rows):
    tmp = REVIEW_CSV.with_suffix(".tmp")
    with tmp.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=CSV_FIELDS, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    for attempt in range(60):
        try:
            tmp.replace(REVIEW_CSV)
            return
        except PermissionError:   # usually: review.csv is open in Excel
            if attempt == 0:
                print("    !! review.csv is open in another program (Excel?). "
                      "Close it - the script will continue automatically...")
            time.sleep(5)
    sys.exit("Couldn't save review.csv because it's still open in another program. "
             "Close it and run the same command again (your progress up to here is kept).")


# --------------------------------------------------------------------------
# Step 1: plan
# --------------------------------------------------------------------------

def cmd_plan(args):
    wp = WordPress(setting("WP_URL", required=True), setting("WP_USER", required=True),
                   setting("WP_APP_PASSWORD", required=True))
    print(f"Connected to WordPress as: {wp.check_login()}")

    provider = setting("AI_PROVIDER", "ollama").lower()
    common = dict(context=setting("SITE_CONTEXT", "A general website."),
                  language=setting("ALT_LANGUAGE", "English"),
                  keywords=setting("SEO_KEYWORDS", ""),
                  location=setting("SEO_LOCATION", ""))
    if provider == "gemini":
        writer = AltTextWriter("gemini", setting("GEMINI_MODEL", "gemini-flash-lite-latest"),
                               api_key=setting("GEMINI_API_KEY", required=True),
                               delay=float(setting("GEMINI_DELAY", "5")), **common)
    elif provider == "ollama":
        writer = AltTextWriter("ollama", setting("OLLAMA_MODEL", "gemma3:4b"),
                               ollama_url=setting("OLLAMA_URL", "http://localhost:11434"), **common)
    else:
        sys.exit("AI_PROVIDER must be 'ollama' or 'gemini'.")
    print(f"AI: {provider} ({writer.model})")
    quality = int(setting("WEBP_QUALITY", "82"))
    max_width = int(setting("MAX_WIDTH", "2560"))
    WORK_DIR.mkdir(exist_ok=True)

    rows = read_rows()
    by_id = {r["id"]: r for r in rows}
    used_names = {r["new_filename"] for r in rows if r.get("new_filename")}
    processed = 0
    every = max(1, int(setting("LOCATION_EVERY", "3")))
    skip_words = [w.strip().lower() for w in setting(
        "SKIP_NAMES", "placeholder,pattern,bg,background,texture,watermark,404,christmas"
    ).split(",") if w.strip()]

    print("Reading your Media Library...")
    items = list(wp.list_images())
    print(f"Found {len(items)} images.\n")

    for item in items:
        mid = str(item["id"])
        existing = by_id.get(mid)
        # Skip anything already planned/uploaded. Re-try only previous errors.
        redo_ok = ("error", "ready") if args.redo else ("error",)
        if existing and existing["status"] not in redo_ok:
            continue
        if args.limit and processed >= args.limit:
            break

        url = item["source_url"]
        mime = item.get("mime_type", "")
        orig_name = url.rsplit("/", 1)[-1]
        row = existing or {"id": mid}
        row.update({"original_url": url, "original_mime": mime, "note": ""})
        if not existing:
            rows.append(row)
            by_id[mid] = row

        print(f"[{mid}] {orig_name}")
        try:
            skip_word = next((w for w in skip_words if w in orig_name.lower()), None)
            if skip_word and mime not in SKIP_MIMES:
                row.update(status="skipped", action="",
                           note=f'decorative (file name contains "{skip_word}")')
                print(f'    skipped (decorative: "{skip_word}")')
                save_rows(rows)
                continue
            if mime in SKIP_MIMES:
                row.update(status="skipped", action="", note=f"{mime} is not converted")
                print("    skipped (SVG/GIF)")
                save_rows(rows)
                continue

            raw = wp.download(url)
            webp, img = to_webp(raw, quality, max_width)
            used_titles = [r["title"] for r in rows
                           if r.get("title") and r is not row and r["status"] != "skipped"]
            with_loc = sum(1 for t in used_titles if writer.location.lower() in t.lower())
            allow_loc = with_loc < (len(used_titles) + 1) / every
            title, alt, is_dup = writer.write(img, orig_name, used_titles, allow_loc)

            already_webp = mime == "image/webp"
            not_smaller = not already_webp and len(webp) >= len(raw) * 0.95
            if not_smaller:
                already_webp = True   # treat like a WebP: keep original, just set text
            if existing and existing.get("new_filename"):   # redo: free up old name
                used_names.discard(existing["new_filename"])
            name = slugify(title)
            filename, n = f"{name}.webp", 2
            while filename in used_names:
                filename, n = f"{name}-{n}.webp", n + 1
            used_names.add(filename)

            local = WORK_DIR / filename
            if not already_webp:
                local.write_bytes(webp)

            row.update(
                status="ready",
                action="update_only" if already_webp else "upload_webp",
                new_filename="" if already_webp else filename,
                title=title, alt_text=alt,
                webp_file="" if already_webp else str(local.relative_to(HERE)),
                original_kb=round(len(raw) / 1024),
                webp_kb="" if already_webp else round(len(webp) / 1024),
                note="; ".join(n for n in (
                    f"kept original: WebP was not smaller ({round(len(webp)/1024)} KB)" if not_smaller else "",
                    "DUPLICATE TITLE - please edit" if is_dup else "") if n),
            )
            print(f"    title: {title}\n    alt:   {alt}")
            if not already_webp:
                print(f"    size:  {row['original_kb']} KB -> {row['webp_kb']} KB")
        except DailyLimitReached:
            row.update(status="error", note="Gemini daily free limit reached")
            save_rows(rows)
            print("\nGemini's free daily limit is used up. Your progress is saved.\n"
                  "Run the same 'plan' command again tomorrow and it will continue "
                  "where it stopped. (Nothing is charged.)")
            return
        except Exception as e:
            row.update(status="error", note=str(e)[:300])
            print(f"    ERROR: {e}")
        save_rows(rows)
        processed += 1

    counts = {}
    for r in rows:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    print(f"\nDone. review.csv now has: {counts}")
    print("Open review.csv, fix any titles/alt text you don't like, then run:  "
          "python wp_image_optimizer.py apply --limit 5")


# --------------------------------------------------------------------------
# Step 2: apply
# --------------------------------------------------------------------------

def cmd_apply(args):
    rows = read_rows()
    if not rows:
        sys.exit("No review.csv found. Run the 'plan' step first.")
    wp = WordPress(setting("WP_URL", required=True), setting("WP_USER", required=True),
                   setting("WP_APP_PASSWORD", required=True))
    print(f"Connected to WordPress as: {wp.check_login()}\n")
    also_original = setting("ALSO_UPDATE_ORIGINAL", "yes").lower() in ("yes", "true", "1")

    done = 0
    for row in rows:
        if row["status"] != "ready":
            continue
        if args.limit and done >= args.limit:
            break
        title, alt = row["title"].strip(), row["alt_text"].strip()
        print(f"[{row['id']}] {title}")
        try:
            if row["action"] == "update_only":
                wp.update(row["id"], title, alt)
                row.update(status="done", new_id=row["id"], new_url=row["original_url"])
                print("    updated title + alt (already WebP)")
            else:
                data = (HERE / row["webp_file"]).read_bytes()
                media = wp.upload(row["new_filename"], data, "image/webp")
                wp.update(media["id"], title, alt)
                if also_original:
                    wp.update(row["id"], title, alt)
                row.update(status="done", new_id=media["id"], new_url=media["source_url"])
                print(f"    uploaded -> {media['source_url']}")
        except Exception as e:
            row.update(status="error", note=str(e)[:300])
            print(f"    ERROR: {e}")
        save_rows(rows)
        done += 1

    left = sum(1 for r in rows if r["status"] == "ready")
    errors = sum(1 for r in rows if r["status"] == "error")
    print(f"\nUploaded {done} this run. Still to do: {left}. Errors: {errors}.")
    if errors:
        print("Rows marked 'error' have the reason in the 'note' column.")


# --------------------------------------------------------------------------

def cmd_diagnose(args):
    site = setting("WP_URL", required=True).rstrip("/")
    user = setting("WP_USER", required=True)
    pw = setting("WP_APP_PASSWORD", required=True).replace(" ", "")
    print(f"Site:     {site}\nUser:     {user}")
    ok_pw = len(pw) == 24 and pw.isalnum()
    print(f"Password: {len(pw)} characters (without spaces) - "
          + ("looks like an Application Password" if ok_pw else
             "DOESN'T look like an Application Password (should be 24 letters/numbers)"))
    s = requests.Session()
    s.headers["User-Agent"] = "wp-image-optimizer/1.0"
    s.headers["X-WP-Auth"] = base64.b64encode(f"{user}:{pw}".encode()).decode()
    problems = []

    print("\n1) Checking the REST API...")
    # Ask without any login, so a wrong password can't hide the answer.
    r = s.get(f"{site}/wp-json/", timeout=60,
              params={"_nocache": int(time.time())}, headers={"X-WP-Auth": None})
    for h in r.history:
        print(f"   redirect: {h.status_code} {h.url} -> {h.headers.get('Location')}")
    final = r.url.split("/wp-json")[0]
    if r.history and final.rstrip("/") != site:
        problems.append(f"The site redirects to {final}. Set WP_URL={final} in .env "
                        "(logins are dropped on redirects).")
    try:
        index = r.json()
        print(f"   OK - REST API answered (site name: {index.get('name')!r})")
        if "application-passwords" in (index.get("authentication") or {}):
            print("   OK - Application Passwords are enabled on this site")
        else:
            print("   PROBLEM - Application Passwords are NOT enabled on this site")
            problems.append(
                "Application Passwords are switched off. Usual causes: a security plugin "
                "(check SiteGround Security, Wordfence, Solid Security, etc. for an option like "
                "'Disable Application Passwords' or 'Disable REST API'), or WordPress thinks the "
                "site isn't on HTTPS (check Settings > General: both URLs should start with https://).")
    except ValueError:
        print(f"   PROBLEM - got a non-JSON reply ({r.status_code}). First part:\n   {r.text[:200]!r}")
        problems.append("The REST API isn't answering normally (a security plugin or the host is blocking /wp-json/).")

    print("\n2) Trying to log in...")
    r = s.get(f"{site}/wp-json/wp/v2/users/me", auth=(user, pw),
              params={"context": "edit", "_nocache": int(time.time())},
              headers={"Cache-Control": "no-cache"}, timeout=60, allow_redirects=False)
    fix = r.headers.get("X-WP-Auth-Fix")
    cache = {k: v for k, v in r.headers.items()
             if k.lower() in ("x-proxy-cache", "x-cache", "cf-cache-status", "x-sg-cache", "age")}
    print(f"   helper file status: {fix or 'NOT DETECTED'}")
    if cache:
        print(f"   cache headers: {cache}")
    if r.is_redirect:
        print(f"   PROBLEM - redirected to {r.headers.get('Location')}")
        problems.append("The login request gets redirected, which drops the login. "
                        "Use the exact final address as WP_URL.")
    elif r.ok:
        print(f"   OK - logged in as {r.json().get('name')}")
    else:
        try:
            code = r.json().get("code")
        except ValueError:
            code = None
        print(f"   PROBLEM - {r.status_code} {code or r.text[:150]!r}")
        if code == "rest_not_logged_in":
            if fix is None:
                problems.append(
                    "The helper file isn't running. Check it's at exactly "
                    "public_html/wp-content/mu-plugins/wp-auth-header-fix.php on the STAGING site "
                    "(not inside another folder, not on the live site, and the folder is named "
                    "mu-plugins with a hyphen). If it is there, a cache may be answering: purge "
                    "SiteGround's cache (Site Tools > Speed > Caching > Flush, and SiteGround "
                    "Optimizer > Purge Cache) and run diagnose again.")
            elif fix == "loaded-no-header":
                problems.append(
                    "The helper file runs, but the server strips BOTH login headers. "
                    "Contact SiteGround support (message in README).")
            else:
                problems.append(
                    f"The login reached WordPress (helper: {fix}) but WordPress still didn't log "
                    "you in. A plugin is probably interfering. Try temporarily deactivating "
                    "security/login plugins on staging one at a time, running diagnose after each.")
        elif code == "incorrect_password":
            problems.append("The Application Password is wrong. Create a new one on the STAGING "
                            "site (Users > Profile) and paste it into WP_APP_PASSWORD.")
        elif code in ("invalid_username", "invalid_email"):
            problems.append("WP_USER isn't recognised. Use the username shown in Users > Profile.")
        else:
            problems.append(f"Login failed ({r.status_code} {code}).")

    print("\n" + ("Everything looks fine - try the plan step again." if not problems
                  else "What to fix:\n- " + "\n- ".join(problems)))


def main():
    load_env()
    parser = argparse.ArgumentParser(description="Optimize WordPress images to WebP with AI titles and alt text.")
    sub = parser.add_subparsers(dest="command", required=True)
    for name, help_text in (("plan", "Convert + write titles/alt text into review.csv (no site changes)"),
                            ("apply", "Upload the reviewed WebP images to WordPress")):
        p = sub.add_parser(name, help=help_text)
        p.add_argument("--limit", type=int, default=0, help="Only process this many images (good for testing)")
        if name == "plan":
            p.add_argument("--redo", action="store_true",
                           help="Re-write titles/alt text for rows not uploaded yet")
    sub.add_parser("diagnose", help="Check the connection to WordPress and explain any login problem")
    args = parser.parse_args()
    {"plan": cmd_plan, "apply": cmd_apply, "diagnose": cmd_diagnose}[args.command](args)


if __name__ == "__main__":
    main()
