# WP Media Library Optimiseor

Bulk-optimise a WordPress Media Library with **free** tools:

- Converts JPG and PNG images to **WebP** (only when it's actually smaller)
- Writes an **SEO-friendly title, alt text and file name** for every image using free AI (Ollama on your computer, or Google Gemini's free tier)
- Skips SVGs and decorative images (backgrounds, patterns, placeholders)
- Lets you **review everything in a spreadsheet** before anything changes on your site

It replaces the manual routine of downloading each image, converting it, re-uploading it and typing a title and alt text.

## How it works

The script works in two steps, so nothing changes on your site until you've checked it:

1. **`plan`** downloads each image, converts it to WebP on your computer, asks AI for a title and alt text, and writes everything to `review.csv`. **Nothing on your site changes in this step.**
2. **`apply`** uploads the WebP images and sets their titles and alt text, using whatever is in `review.csv`, including any edits you made.

Both steps save progress after every image, so you can stop them and run them again at any time.

**Alt text rules the AI follows:** one natural sentence of 80–125 characters describing what's actually shown, at most one keyword and only when it fits, no "Image of…", no marketing fluff and no keyword stuffing. Titles must be unique, and the location is added to only about one title in three so it doesn't look spammy.

---

## Setup

### 1. Install Python and the libraries
Install Python 3 from https://www.python.org/downloads/. On Windows, tick **"Add Python to PATH"**. Then, in this folder, run:
```
pip install -r requirements.txt
```

### 2. Create a WordPress Application Password
In WordPress, go to **Users → Profile → Application Passwords**, add one, and copy it. Use the profile of the user you'll put in `WP_USER`, on the same site you're optimising.

### 3. Choose a free AI
**Option A: Gemini (fast, needs a Google account)**
Get a key at https://aistudio.google.com (**Get API key**). No card is needed. **Don't enable billing**, so it stays on the free tier and can never charge you. The Flash-Lite models allow a few hundred images a day. If you hit the daily limit, the script stops and saves its progress; run it again after the quota resets (midnight Pacific time).

**Option B: Ollama (100% local, no limits)**
Install it from https://ollama.com, then run `ollama pull gemma3:4b` and keep Ollama open while the script runs. It's slower on laptops without a graphics card.

### 4. Settings
Copy `.env.example` to a new file named **`.env`** and fill it in. Describe your site in `SITE_CONTEXT` and list your keywords in `SEO_KEYWORDS`. These make the biggest difference to the alt text.

> On Windows, make sure the file isn't saved as `.env.txt` by accident. The script accepts that too, but it's tidier without the extension.

### 5. Back up your site.

---

## Usage

```
python wp_image_optimizer.py diagnose            # check the connection (changes nothing)
python wp_image_optimizer.py plan --limit 5      # try 5 images
python wp_image_optimizer.py plan                # all images -> review.csv
python wp_image_optimizer.py plan --redo         # rewrite text for rows not uploaded yet
python wp_image_optimizer.py apply --limit 5     # upload 5, check them in WordPress
python wp_image_optimizer.py apply               # upload the rest
```

### Reviewing `review.csv`
- Edit `title`, `alt_text` or `new_filename` freely.
- To leave an image out, change its `status` to `skipped`.
- Rows marked **DUPLICATE TITLE** in the `note` column need a unique title.
- **Close the file before running the script.** If you edit it in Excel, save it as CSV.

### What happens to each image
| Image | Result |
|---|---|
| JPG / PNG where WebP is smaller | New WebP uploaded with an SEO file name, title and alt text |
| JPG / PNG where WebP isn't smaller | Original kept; title and alt text updated |
| Already WebP | Title and alt text updated |
| SVG / GIF / decorative file names | Skipped |

Originals are **never deleted**. New WebP files are added next to them. With `ALSO_UPDATE_ORIGINAL=yes`, the originals also get the new title and alt text.

### After uploading: swap the images on your pages
The new WebP files are separate uploads, and your pages keep showing the old files until you swap them. `review.csv` lists `original_url` → `new_url` for each one. Use a search-and-replace plugin such as **Better Search Replace** for images inside content. Featured images and gallery images are linked by ID, so swap those by hand.

---

## Troubleshooting

Run `python wp_image_optimizer.py diagnose` first. It explains most problems.

- **`incorrect_password`**: the Application Password is wrong, or belongs to a different user than `WP_USER`. Create a new one on the right site and user.
- **`rest_not_logged_in`**: the login isn't reaching WordPress. Try these in order:
  1. **Clear your host's cache** (on SiteGround: Site Tools → Speed → Caching → Flush). A cached "not logged in" reply can be served even when the login is correct.
  2. Add this line at the top of the `.htaccess` file in the site's **root** folder (the one containing `wp-config.php`):
     `SetEnvIf Authorization "(.*)" HTTP_AUTHORIZATION=$1`
  3. Upload `wordpress-helper/wp-auth-header-fix.php` to `wp-content/mu-plugins/` (create the folder if it doesn't exist). It lets the login through by another route, and WordPress still checks the password. Delete it when you're finished.
- **Application Passwords not enabled**: check security plugins for "Disable Application Passwords" or "Disable REST API", and make sure the site URL uses `https://`.
- **"Can't reach Ollama"**: open the Ollama app.
- **"Gemini model not found"**: check which Flash-Lite model is free in Google AI Studio and set `GEMINI_MODEL`.

## Security

- Your `.env` file holds your WordPress password and API key. It's listed in `.gitignore`, so **never force-add it to Git**.
- Application Passwords can be revoked any time from **Users → Profile**. Revoke the one you used when you've finished.
- `review.csv` and `work/` contain site-specific data and are ignored by Git too.

## License

MIT. See [LICENSE](LICENSE).
